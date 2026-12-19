"""Decision benchmark and negative controls for its citation scorer."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from localplaud.worker.decisions import track_decisions
from scripts.eval_decisions import FIXTURES, evaluate, score

CASES = json.loads(FIXTURES.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_rules_on_visible_canonical_text(case):
    """Isolate rule behavior from the vector index, candidate limits and DB."""
    hits = []
    for meeting in case["meetings"]:
        fid = meeting["id"]
        if (
            meeting.get("workspace", 1) != 1
            or meeting.get("trashed")
            or meeting.get("deleted")
            or (case.get("scope") and fid not in case["scope"]["file_ids"])
        ):
            continue
        for start, text in meeting.get("revision", meeting["segments"]):
            hits.append(
                {
                    "file_id": fid,
                    "start": start,
                    "end": start + 3,
                    "text": text,
                    "recorded_at": meeting["date"] + "T04:00:00+00:00",
                    "url": f"/file/{fid}?t={start}",
                    "target": "transcript",
                    "speaker_key": "SPEAKER_00",
                    "speaker": meeting.get("display_name") or "SPEAKER_00",
                }
            )
    events = track_decisions(case["query"], hits, case.get("history"))
    report = score(case, hits, events)
    assert not report["failures"], report["failures"]


def test_offline_cross_meeting_regression():
    assert len({case["id"] for case in CASES}) == len(CASES) >= 12
    for case in CASES:
        assert len({m["id"] for m in case["meetings"]}) >= 2
        assert bool(case.get("refuse")) != bool(case["expect"])
    result = evaluate()
    assert result["real_model"] == "not evaluated"
    assert result["mock_interruptions"]["cancelled"] == [1, 1]
    candidate = result["candidate_ask_rules"]
    assert not candidate["failures"], candidate["failures"]
    n = sum(len(case["expect"]) for case in CASES)
    refused = sum("refuse" in case for case in CASES)
    assert candidate["retrieved"] == candidate["supported"] == candidate["in_window"] == [n, n]
    assert candidate["refused"] == [refused, refused]
    assert candidate["seek_error_s"]["n"] == n
    assert candidate["latency_ms"]["n"] == len(CASES)
    # A default six-hit window loses evidence behind the noisy meeting.
    baseline = result["baseline_top6_rules"]
    assert baseline["retrieved"][0] < n
    assert any(row["id"] == "ranking-and-context" for row in baseline["failures"])


@pytest.fixture
def example():
    case = next(c for c in CASES if c["id"] == "recording-local-speaker")
    hits = []
    for meeting, label in zip(case["meetings"], case["expect"], strict=True):
        start, text = meeting["segments"][0]
        hits.append(
            dict(
                file_id=meeting["id"],
                recorded_at=meeting["date"] + "T04:00:00+00:00",
                text=text,
                start=start,
                target="transcript",
                url=f"/file/{meeting['id']}?t={start}",
                decision=dict(
                    status=label["status"],
                    relation=label["relation"],
                    quote=text,
                    owner=None,
                    deadline=None,
                    mentioned_date=None,
                ),
            )
        )
    assert not score(case, hits, hits)["failures"]
    return case, hits, deepcopy(hits)


@pytest.mark.parametrize(
    "field, value",
    [
        ("owner", "Vera"),
        ("quote", "我負責。額外捏造"),
        ("relation", "refutes"),
        ("status", "cancelled"),
        ("deadline", "七月"),
    ],
)
def test_unsupported_claim_is_not_a_correct_citation(example, field, value):
    case, hits, sources = example
    sources[1]["decision"][field] = value
    report = score(case, hits, sources)
    assert report["failures"]
    assert report["supported"] == 1
    assert report["retrieved"] == 2


def test_scores_playback_target_and_timestamp_separately_from_text(example):
    case, hits, sources = example
    sources[1]["url"] = "/file/anonymous?t=17.5"
    report = score(case, hits, sources)
    assert report["seek_errors_s"] == [0, 4]
    assert report["supported"] == report["in_range"] == 1
    sources[1]["url"] = "/file/named?t=13.5"
    assert score(case, hits, sources)["in_range"] == 1
    sources[1]["url"] = "/file/anonymous?t=13.5"
    sources[1]["start"] = 1
    assert score(case, hits, sources)["in_range"] == 1


def test_missing_duplicate_or_out_of_order_citations_do_not_pass(example):
    case, hits, sources = example
    assert score(case, hits, sources[::-1])["failures"] == ["wrong chronological order"]
    report = score(case, hits[:1], sources[:1] * 2)
    assert report["retrieved"] == report["supported"] == 1
    assert report["cited"] == 2
    assert any("duplicate" in reason for reason in report["failures"])
    assert any("missing" in reason for reason in report["failures"])


def test_out_of_scope_retrieval_fails_even_when_not_cited():
    case = next(c for c in CASES if c["id"] == "other-account")
    assert score(case, [{"file_id": "w2-private"}], [])["failures"]
