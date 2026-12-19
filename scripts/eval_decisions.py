"""Evaluate decision tracking on synthetic transcripts only. See docs/decision-evaluation.md."""

from __future__ import annotations

import json
import math
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from statistics import mean
from threading import Event
from time import perf_counter
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zlib import crc32

import numpy as np
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from localplaud import config
from localplaud.db import session as db
from localplaud.db.models import (
    Base,
    Chunk,
    PlaudFile,
    Speaker,
    Transcript,
    TranscriptRevision,
    Workspace,
)
from localplaud.db.tenancy import workspace_scope
from localplaud.worker import decisions, qa

FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/decisions/meetings.json"
PROFILE = {
    "stages": {
        "embed": {
            "connection": "mock:local",
            "model": "synthetic-bigrams",
            "execution_target": "local",
        }
    }
}


def _vector(text: str) -> np.ndarray:
    """A deterministic mock embedding independent of the answer key."""
    vector = np.zeros(4096, dtype=np.float32)
    normalized = "".join(text.casefold().split())
    for i in range(len(normalized) - 1):
        vector[crc32(normalized[i : i + 2].encode()) % len(vector)] += 1
    return vector


def _recorded_at(meeting: dict) -> str:
    return meeting["date"] + "T04:00:00+00:00"


def _seed(meeting: dict) -> None:
    fid = meeting["id"]
    speaker = "SPEAKER_00"
    with workspace_scope(meeting.get("workspace", 1)), db.session_scope() as session:
        recording = PlaudFile(
            id=fid,
            filename=fid,
            origin="local",
            start_time_ms=int(datetime.fromisoformat(_recorded_at(meeting)).timestamp() * 1000),
            is_trash=meeting.get("trashed", False),
        )
        session.add(recording)
        session.add(Speaker(file_id=fid, key=speaker, display_name=meeting.get("display_name")))
        raw_id = None
        for version, key in enumerate(("segments", "revision")):
            if key not in meeting:
                continue
            parts = [
                {"text": text, "start": float(start), "end": start + 3.0, "speaker": speaker}
                for start, text in meeting[key]
            ]
            content = dict(
                file_id=fid,
                text=" ".join(p["text"] for p in parts),
                segments=parts,
                has_speakers=True,
                source="local",
            )
            if version == 0:
                raw = Transcript(provider="synthetic", **content)
                session.add(raw)
                session.flush()
                raw_id = raw.id
            else:
                session.add(TranscriptRevision(base_transcript_id=raw_id, revision=1, **content))
            if version != int("revision" in meeting and not meeting.get("index_stale")):
                continue
            for idx, part in enumerate(parts):
                vector = _vector(part["text"])
                session.add(
                    Chunk(
                        file_id=fid,
                        idx=idx,
                        **part,
                        dim=len(vector),
                        embedding=vector.tobytes(),
                        input_transcript_id=raw_id,
                        input_transcript_revision=version,
                        input_transcript_source="local",
                        resolved_profile_snapshot=PROFILE,
                    )
                )


@contextmanager
def _library(case: dict):
    # Never load operator settings, resolve a configured provider or open a disk DB.
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with (
            workspace_scope(1),
            patch.object(db, "_engine", engine),
            patch.object(db, "_Session", sessionmaker(engine, expire_on_commit=False)),
            patch.object(config, "_settings", config.Settings.model_construct()),
            patch.object(qa, "preview_resolution") as profile,
            patch.object(qa, "build_embedder") as embedder,
            patch.object(qa, "build_llm", side_effect=AssertionError("unexpected model call")),
            patch.object(qa, "_remote_query_vector", side_effect=AssertionError("remote query")),
        ):
            profile.return_value.to_dict.return_value = PROFILE
            embedder.return_value.embed.side_effect = lambda texts: [_vector(t) for t in texts]
            with db.session_scope() as session:
                session.add(Workspace(id=2, name="Synthetic second workspace"))
            for meeting in case["meetings"]:
                _seed(meeting)
                if meeting.get("deleted"):
                    with db.session_scope() as session:
                        session.delete(session.get(PlaudFile, meeting["id"]))
            yield
    finally:
        engine.dispose()


def _baseline(case: dict) -> tuple[list, list]:
    # Isolate the effect of the default Ask top-six window, without asking a model.
    hits = qa.retrieve(
        case["query"], retrieval_scope=case.get("scope"), include_evidence_fingerprints=True
    )
    dates = {m["id"]: _recorded_at(m) for m in case["meetings"]}
    for hit in hits:
        hit["recorded_at"] = dates[hit["file_id"]]
    return hits, decisions.track_decisions(case["query"], hits, case.get("history"))


def _candidate(case: dict) -> tuple[list, list]:
    with patch.object(decisions, "track_decisions", wraps=decisions.track_decisions) as tracker:
        result = qa.answer(
            case["query"],
            history=case.get("history"),
            retrieval_scope=case.get("scope"),
            decision_tracking=True,
        )
    return tracker.call_args.args[1], result["sources"]


def _cancel(case: dict) -> bool:
    cancel = Event()
    deltas = []
    received = []

    def stop(hits):
        received.extend(hits)
        cancel.set()

    with qa.ask_stream_hooks(on_sources=stop, on_delta=deltas.append, cancel=cancel):
        try:
            _candidate(case)
        except qa.AskCancelled:
            return cancel.is_set() and bool(received) and not deltas
    return False


def _in_window(source: dict, label: dict) -> bool:
    low, high = label["window"]
    start = source.get("start")
    return isinstance(start, int | float) and low <= start <= high


def score(case: dict, candidates: list[dict], sources: list[dict]) -> dict:
    """Match citations one-to-one against annotated spans, independent of output order."""
    expected = case["expect"]
    meetings = {m["id"]: m for m in case["meetings"]}
    failures = []
    retrieved = 0
    for label in expected:
        if any(
            hit["file_id"] == label["file"]
            and _in_window(hit, label)
            and label["quote"] in hit["text"]
            for hit in candidates
        ):
            retrieved += 1
        else:
            failures.append(f"not retrieved: {label['file']} {label['window']}")

    for hit in candidates:
        meeting = meetings.get(hit.get("file_id"))
        if (
            meeting is None
            or meeting.get("workspace", 1) != 1
            or meeting.get("trashed")
            or meeting.get("deleted")
            or (case.get("scope") and hit["file_id"] not in case["scope"]["file_ids"])
        ):
            failures.append(f"out-of-scope candidate: {hit.get('file_id')}")

    matched = []
    errors = []
    in_range = supported = 0
    for source in sources:
        decision = source.get("decision", {})
        quote = decision.get("quote") or ""
        fid = source.get("file_id")
        index = next(
            (
                i
                for i, label in enumerate(expected)
                if i not in matched and label["file"] == fid and label["quote"] in quote
            ),
            None,
        )
        if index is None:
            failures.append(f"unexpected or duplicate citation: {fid} {quote!r}")
            continue
        matched.append(index)
        label = expected[index]
        meeting = meetings[fid]
        parts = meeting.get("revision", meeting["segments"])
        canonical = next(
            (
                (start, text)
                for start, text in parts
                if _in_window({"start": start}, label) and label["quote"] in text
            ),
            None,
        )
        if not canonical:
            raise ValueError(f"invalid canonical reference: {case['id']} {label}")
        start, text = canonical
        # Check the actual Ask link as well as the structured offset. The
        # browser's media clock is covered by separate playback tests.
        url = urlsplit(source.get("url") or "")
        offsets = parse_qs(url.query).get("t", [])
        try:
            offset = float(offsets[0]) if len(offsets) == 1 else None
        except ValueError:
            offset = None
        if offset is not None and math.isfinite(offset):
            errors.append(abs(offset - start))
        valid_time = _in_window(source, label) and _in_window({"start": offset}, label)
        issues = []
        if not valid_time:
            issues.append(f"seek {offset}, start {source.get('start')}, expected {label['window']}")
        if url.scheme or url.netloc or url.path != f"/file/{fid}":
            issues.append("link does not target the recording")
        in_range += not issues
        if (
            quote not in text
            or quote not in source.get("text", "")
            or source.get("target") != "transcript"
        ):
            issues.append("quote is not verbatim in the annotated transcript")
        if source.get("recorded_at") != _recorded_at(meeting):
            issues.append("wrong meeting time")
        for field in ("status", "relation", "owner", "deadline", "mentioned_date"):
            if field not in decision or decision[field] != label.get(field):
                issues.append(f"{field} expected {label.get(field)!r}, got {decision.get(field)!r}")
        for field in ("context_quote", "context_start", "possible_conflict"):
            if decision.get(field) != label.get(field):
                issues.append(f"{field} expected {label.get(field)!r}, got {decision.get(field)!r}")
        if issues:
            failures.append(f"{fid}: " + ", ".join(issues))
        else:
            supported += 1
    for i, label in enumerate(expected):
        if i not in matched:
            failures.append(f"missing: {label['file']} {label['status']} {label['quote']!r}")
    if matched != sorted(matched):
        failures.append("wrong chronological order")
    return {
        "id": case["id"],
        "expected": len(expected),
        "retrieved": retrieved,
        "cited": len(sources),
        "supported": supported,
        "in_range": in_range,
        "seek_errors_s": errors,
        "refusal": not sources if case.get("refuse") else None,
        "failures": failures,
    }


def _summary(rows: list[dict]) -> dict:
    def total(key):
        return sum(row[key] for row in rows)

    times = sorted(row["latency_ms"] for row in rows)
    errors = [e for row in rows for e in row["seek_errors_s"]]
    refusals = [row["refusal"] for row in rows if row["refusal"] is not None]
    return {
        "cases_passed": [sum(not row["failures"] for row in rows), len(rows)],
        "retrieved": [total("retrieved"), total("expected")],
        "supported": [total("supported"), total("cited")],
        "in_window": [total("in_range"), total("expected")],
        "seek_error_s": {
            "n": len(errors),
            "mean": mean(errors) if errors else None,
            "max": max(errors, default=None),
        },
        "refused": [sum(refusals), len(refusals)],
        "latency_ms": {
            "n": len(times),
            "mean": round(mean(times), 3),
            "p95": times[math.ceil(len(times) * 0.95) - 1],
        },
        "failures": [row for row in rows if row["failures"]],
    }


def evaluate() -> dict:
    cases = json.loads(FIXTURES.read_text(encoding="utf-8"))
    baseline, candidate, interrupted = [], [], []
    for case in cases:
        with _library(case):
            if case.get("interrupt_after_sources"):
                interrupted.append((case["id"], _cancel(case)))
            for runner, rows in ((_baseline, baseline), (_candidate, candidate)):
                start = perf_counter()
                try:
                    hits, sources = runner(case)
                except Exception as exc:
                    # A crashed or timed-out request is never a correct refusal.
                    row = score(case, [], [])
                    row["failures"].append(f"request raised {type(exc).__name__}")
                    if case.get("refuse"):
                        row["refusal"] = False
                    rows.append(row | {"latency_ms": round((perf_counter() - start) * 1000, 3)})
                else:
                    latency = (perf_counter() - start) * 1000
                    rows.append(score(case, hits, sources) | {"latency_ms": round(latency, 3)})
    return {
        "fixture": "synthetic decisions v1",
        "embedding": "mock character bigrams",
        "real_model": "not evaluated",
        "baseline_top6_rules": _summary(baseline),
        "candidate_ask_rules": _summary(candidate),
        "mock_interruptions": {
            "cancelled": [sum(ok for _, ok in interrupted), len(interrupted)],
            "failures": [name for name, ok in interrupted if not ok],
        },
    }


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    raise SystemExit(
        int(
            bool(
                report["candidate_ask_rules"]["failures"]
                or report["mock_interruptions"]["failures"]
            )
        )
    )
