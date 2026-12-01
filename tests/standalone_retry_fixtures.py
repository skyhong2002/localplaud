"""Child process for the guarded Web-only retry tests."""

import hashlib
import importlib
import os
import re
import sys
import time
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi.testclient import TestClient
from sqlalchemy import select

from localplaud import cli
from localplaud.asr.base import Segment, Transcript, Word
from localplaud.config import get_settings
from localplaud.db.models import ExecutionProfile, FileStatus, PlaudFile, StageAttempt, StageName
from localplaud.db.session import init_db, session_scope
from localplaud.poller import poll
from localplaud.preferences import (
    DEFAULT_WORKSPACE_PREFERENCES,
    get_workspace_preferences,
    save_workspace_preferences,
)
from localplaud.providers.service import resolve_recording_profile
from localplaud.worker import claims, pipeline

api = importlib.import_module("localplaud.api.app")
FILE_ID = "synthetic-retry"
FILE_PATH = f"/file/{FILE_ID}"
RETRY_PATH = f"{FILE_PATH}/transcription-retry"
MODEL_A, MODEL_B, MODEL_C = ("synthetic-a", "synthetic-b", "synthetic-c")
CORRECTION = "Manually corrected fixture transcript"
WAV_FRAMES = bytes(32_000)


def wait_for_file(path):
    deadline = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path.name}"
        time.sleep(0.02)


def stage_attempts(session, stage):
    return list(session.scalars(
        select(StageAttempt)
        .where(StageAttempt.file_id == FILE_ID, StageAttempt.stage == stage)
        .order_by(StageAttempt.attempt)
    ))


def snapshot():
    with session_scope() as session:
        row = session.get(PlaudFile, FILE_ID)
        raw = row.local_transcript
        corrected = row.corrected_transcript_for_source("local")
        return {
            "status": row.status.value,
            "token": row.processing_token,
            "lease": row.processing_lease_until,
            "intent": row.transcription_retry,
            "retry_count": row.pipeline_retry_count,
            "retry_due": row.pipeline_next_retry_at,
            "raw": (raw.id, raw.model, raw.text),
            "corrected": (corrected.id, corrected.text),
            "sources": {item.source for item in row.transcripts},
            "speech": [(a.model, a.status.value) for a in stage_attempts(session, StageName.transcribe)],
            "align": [a.status.value for a in stage_attempts(session, StageName.align)],
        }


def select_default_model(model):
    with session_scope() as session:
        profile = session.scalar(select(ExecutionProfile).where(ExecutionProfile.is_system_default))
        selection = next(s for s in profile.stage_selections if s.stage == "transcribe")
        selection.model_entry.model_key = model


def transcript(model):
    raw = f"Raw fixture from {model}"
    return Transcript(
        segments=[Segment(raw, 0, 1, words=[Word(raw, 0, 1)])],
        provider="mlx-whisper",
        model=model,
    )


def write_wav(audio):
    with wave.open(str(audio), "wb") as wav:
        wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        wav.writeframes(WAV_FRAMES)


class DeferredThread:
    """Hold an admitted job without starting its worker."""

    def __init__(self, **_job):
        self.started = False

    def start(self):
        self.started = True


def web_process(root, checkpoint):
    audio = root / "fixture.wav"
    reached_asr = Event()
    late_return = Event()
    calls = []
    real_align = pipeline.align.run_alignment

    def park():
        ready = root / "checkpoint-pid"
        ready.write_text(str(os.getpid()))
        ready.replace(root / "checkpoint")
        assert Event().wait(60), "driver never killed the initial Web process"

    def fake_asr(wav, settings):
        assert wav == audio
        model = settings.asr.mlx_whisper.model
        calls.append(model)
        if calls == [MODEL_A, MODEL_B]:
            raise RuntimeError("synthetic first B failure")
        if calls == [MODEL_A, MODEL_B, MODEL_B]:
            if checkpoint == "during-asr":
                reached_asr.set()
                assert Event().wait(60), "driver never killed ASR"
            if checkpoint == "late-result":
                reached_asr.set()
                wait_for_file(root / "release-late")
                late_return.set()
                return transcript("expired-worker-result")
        return transcript(model)

    def align_at_checkpoint(wav, raw, **kwargs):
        if checkpoint == "after-publication" and raw.model == MODEL_B:
            reached_asr.set()
            assert Event().wait(60), "driver never killed downstream alignment"
        return real_align(wav, raw, **kwargs)

    init_db()
    write_wav(audio)
    with session_scope() as session:
        session.add(PlaudFile(
            id=FILE_ID, filename="Synthetic recording", origin="local",
            generated_title="Synthetic recording", audio_path=str(audio),
            status=FileStatus.downloaded,
        ))
        save_workspace_preferences(
            session, dict(DEFAULT_WORKSPACE_PREFERENCES, auto_process_new_recordings=False, locale="en"),
        )

    with TestClient(api.app) as client:
        assert poll.current_daemon_owner() is None
        with patch.object(pipeline.transcribe, "run_asr", fake_asr), patch.object(
            pipeline.align, "run_alignment", align_at_checkpoint
        ):
            pipeline.process_file(FILE_ID)
            response = client.post(f"{FILE_PATH}/transcript/segments/0", data={
                "text": CORRECTION, "base_revision": 0,
            })
            assert response.status_code == 200, response.text
            select_default_model(MODEL_B)
            try:
                pipeline.process_file(FILE_ID, force=True)
            except RuntimeError as exc:
                assert str(exc) == "synthetic first B failure"
            else:
                raise AssertionError("failed B attempt is required to show the Web retry form")

            deferred = []

            def defer(**job):
                thread = DeferredThread(**job)
                deferred.append(thread)
                return thread

            threads = []
            rejected_late_results = []
            real_thread = api.tracked_thread

            def track_late_result(*, target, **kwargs):
                def work(*args, **kw):
                    try:
                        target(*args, **kw)
                    except pipeline.PipelineAlreadyRunning as exc:
                        rejected_late_results.append(str(exc))
                thread = real_thread(target=work, **kwargs)
                threads.append(thread)
                return thread

            thread_factory = real_thread
            if checkpoint == "after-admission":
                thread_factory = defer
            elif checkpoint == "late-result":
                thread_factory = track_late_result

            selection_page = client.get(RETRY_PATH)
            assert selection_page.status_code == 200, selection_page.text
            selection = re.search(r'name="selection" value="([a-f0-9]{64})"', selection_page.text)
            assert selection and MODEL_B in selection_page.text, selection_page.text
            with patch.object(api, "tracked_thread", thread_factory):
                accepted = client.post(RETRY_PATH, data={"selection": selection[1]})
            assert accepted.status_code == 202, accepted.text
            assert accepted.json()["status"] == "accepted"

            if checkpoint == "after-admission":
                assert len(deferred) == 1 and deferred[0].started
            else:
                assert reached_asr.wait(10), snapshot()
            if checkpoint != "late-result":
                park()
            (root / "checkpoint").touch()
            assert len(threads) == 1
            threads[0].join(35)
            assert not threads[0].is_alive()
            assert late_return.is_set() and len(rejected_late_results) == 1
            assert_complete(client, snapshot())


def assert_complete(client, result):
    assert result["status"] == "done" and result["intent"] is None, result
    assert result["token"] is None and result["lease"] is None, result
    assert result["sources"] == {"local"}, result
    assert result["raw"][1:] == (MODEL_B, f"Raw fixture from {MODEL_B}"), result
    assert result["corrected"][1] == CORRECTION, result
    assert result["align"][-1] == "completed", result
    assert result["speech"][-1] == (MODEL_B, "completed"), result
    status = client.get(RETRY_PATH)
    assert status.status_code == 200 and "Transcription completed" in status.text, status.text
    assert 'data-active="false"' in status.text, status.text
    for view, visible in (("raw", result["raw"][2]), ("corrected", CORRECTION)):
        response = client.get(f"{FILE_PATH}/transcript-page?source=local&view={view}")
        assert response.status_code == 200 and visible in response.text, response.text


def assert_open_lease(result):
    assert result["token"] and not result["token"].startswith("daemon:"), result
    assert result["lease"].replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(hours=1), result
    assert result["intent"]["snapshot"]["stages"]["transcribe"]["model"] == MODEL_B, result
    assert not result["retry_count"] and result["retry_due"] is None, result


def managed_startup(expected_reset, expected_drain):
    """Run real managed startup and one worker tick, with no listening socket."""
    recoveries = []
    original_reset = poll.reset_inflight
    original_start = BackgroundScheduler.start

    def recover(*, force, previous_owner):
        assert force
        count = original_reset(force=force, previous_owner=previous_owner)
        recoveries.append(count)
        return count

    def one_worker_tick(settings, *, database_initialized, managed_daemon, service_stop):
        assert database_initialized and managed_daemon
        assert recoveries == [expected_reset], (
            f"managed startup recovered {recoveries}, expected {expected_reset}"
        )
        assert settings.pipeline.retry_max_attempts == 0
        assert settings.pipeline.retry_exhausted_interval_seconds == 0
        with session_scope() as session:
            assert not get_workspace_preferences(session)["auto_process_new_recordings"]
        assert api.app.state.daemon_jobs.work() == expected_drain, snapshot()
        assert api.app.state.daemon_jobs.work() == 0, snapshot()

    def start_paused(scheduler):
        original_start(scheduler, paused=True)

    with (
        patch.object(BackgroundScheduler, "start", start_paused),
        patch.object(poll, "reset_inflight", recover),
        patch.object(cli, "_serve", one_worker_tick),
    ):
        cli.run()


def replacement_process(root, checkpoint):
    calls = []
    alignments = []
    real_align = pipeline.align.run_alignment

    def fake_asr(wav, settings):
        assert wav == root / "fixture.wav"
        model = settings.asr.mlx_whisper.model
        calls.append(model)
        return transcript(model)

    def record_alignment(wav, raw, **kwargs):
        alignments.append(raw.model)
        return real_align(wav, raw, **kwargs)

    with patch.object(pipeline.transcribe, "run_asr", fake_asr), patch.object(
        pipeline.align, "run_alignment", record_alignment
    ):
        before = snapshot()
        assert_open_lease(before)
        select_default_model(MODEL_C)
        with session_scope() as session:
            current = resolve_recording_profile(session, FILE_ID).to_dict()
            assert current["stages"]["transcribe"]["model"] == MODEL_C
        startup_jobs = []
        real_thread = api.tracked_thread

        def record_startup_thread(**job):
            startup_jobs.append(job["target"].__name__)
            return real_thread(**job)

        # Standalone lifespan leaves this queue untouched. Reopening is a read,
        # so it must not clear a lease, start ASR or consume the durable intent.
        with patch.object(api, "tracked_thread", record_startup_thread), TestClient(api.app) as client:
            assert poll.current_daemon_owner() is None
            response = client.get(RETRY_PATH)
            assert response.status_code == 200, response.text
            (root / "cold-status.html").write_text(response.text)
            if checkpoint != "late-result":
                retry_id = before["intent"]["id"]
                premature = client.post(f"{FILE_PATH}/reprocess", params={"retry_id": retry_id})
                assert premature.status_code == 409, premature.text
        assert snapshot() == before
        assert not startup_jobs and not calls and not alignments

        published = checkpoint == "after-publication"
        assert bool(before["intent"].get("asr_published")) == published, before
        assert before["raw"][1] == (MODEL_B if published else MODEL_A), before
        stages_at_kill = {
            "after-admission": [],
            "during-asr": [(MODEL_B, "running")],
            "after-publication": [(MODEL_B, "completed")],
            "late-result": [(MODEL_B, "running")],
        }
        initial_attempts = [(MODEL_A, "completed"), (MODEL_B, "failed")]
        assert before["speech"] == initial_attempts + stages_at_kill[checkpoint], before
        if published:
            assert before["align"][-1] == "running", before

        if checkpoint == "late-result":
            # A genuinely live standalone process cannot be reclaimed early.
            assert 'data-active="true"' in response.text, response.text
            assert "Transcription in progress" in response.text, response.text
            managed_startup(expected_reset=0, expected_drain=0)
            assert snapshot() == before and not calls
            with session_scope() as session:
                session.get(PlaudFile, FILE_ID).processing_lease_until = datetime.now(UTC) - timedelta(seconds=1)

        managed_startup(expected_reset=1, expected_drain=1)
        if checkpoint != "late-result":
            owner = before["intent"]["standalone_owner"]
            assert owner["token_sha256"] == hashlib.sha256(before["token"].encode()).hexdigest()
            assert owner["pid"] == int((root / "checkpoint").read_text())
        result = snapshot()
        assert_complete(TestClient(api.app), result)
        assert result["corrected"] == before["corrected"], result
        assert calls == ([] if published else [MODEL_B]), calls
        assert alignments == [MODEL_B], alignments
        if published:
            assert result["raw"] == before["raw"], result
            assert result["speech"] == before["speech"], result
            assert result["align"] == before["align"][:-1] + ["failed", "completed"], result
        else:
            abandoned = [(MODEL_B, "failed")] if checkpoint != "after-admission" else []
            assert result["speech"] == initial_attempts + abandoned + [(MODEL_B, "completed")], result
        with wave.open(str(root / "fixture.wav"), "rb") as wav:
            assert wav.readframes(16_000) == WAV_FRAMES


def owner_guards(root):
    """Exercise conservative recovery with scoped, token-bound kernel identities."""
    init_db()
    token = uuid4().hex
    owner = claims.standalone_retry_owner(token)
    assert owner is not None and owner["pid"] == os.getpid(), owner
    with claims.processing_owner("fixture-daemon"):
        assert claims.standalone_retry_owner(claims.new_processing_token()) is None

    # Keep this PID genuinely alive. A different birth is a controlled stand-in
    # for reuse, without changing the host's PID allocation or signaling a peer.
    os.kill(owner["pid"], 0)
    def claim_with_identity(**overrides):
        claim_token = uuid4().hex
        identity = claims.standalone_retry_owner(claim_token)
        assert identity is not None
        return claim_token, identity | overrides

    other_token, _ = claim_with_identity()
    _, mismatched = claim_with_identity(birth=owner["birth"] + 1)
    lease = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=12)
    cases = {
        "live": (*claim_with_identity(), "live"),
        "foreign": (*claim_with_identity(scope="foreign-fixture", birth=owner["birth"] + 1), "unknown"),
        "legacy": (uuid4().hex, None, "unknown"),
        "mismatch": (other_token, mismatched, "unknown"),
        "reused": (*claim_with_identity(birth=owner["birth"] + 1), "dead"),
    }
    with session_scope() as session:
        for name, (claim_token, identity, _) in cases.items():
            intent = {"id": name}
            if identity is not None:
                intent["standalone_owner"] = identity
            session.add(PlaudFile(
                id=name, filename=name, status=FileStatus.processing,
                processing_token=claim_token, processing_lease_until=lease,
                transcription_retry=intent,
            ))

    def assert_owner_status(name, expected):
        with session_scope() as session:
            row = session.get(PlaudFile, name)
            assert claims.standalone_retry_owner_status(row) == expected, name

    for name, (_, _, expected) in cases.items():
        assert_owner_status(name, expected)
    # A failed birth probe is ambiguous for a PID that still exists. It must
    # protect a stale birth until a definitive lookup is possible.
    with patch.object(claims, "process_birth", return_value=None):
        assert_owner_status("live", "unknown")
        assert_owner_status("reused", "unknown")
        assert poll.reset_inflight(force=True) == 0
    assert poll.reset_inflight(force=True) == 1
    with session_scope() as session:
        for name, (claim_token, identity, _) in cases.items():
            row = session.get(PlaudFile, name)
            if name == "reused":
                assert row.processing_token is None and row.processing_lease_until is None
                assert row.transcription_retry["id"] == name
                continue
            assert row.status == FileStatus.processing, name
            assert row.processing_token == claim_token, name
            assert row.processing_lease_until.replace(tzinfo=UTC) == lease, name
            assert row.transcription_retry.get("standalone_owner") == identity, name
            session.delete(row)

    # Web never competes for a recorded retry lease. Once managed recovery
    # clears it, the next admission must bind the intent to its new claim.
    audio = root / "fixture.wav"
    write_wav(audio)
    with session_scope() as session:
        session.add(PlaudFile(
            id=FILE_ID, filename="Saved retry", origin="local", audio_path=str(audio),
            status=FileStatus.error, processing_token=token,
            processing_lease_until=datetime.now(UTC) - timedelta(seconds=1),
            transcription_retry={"id": "saved-retry", "standalone_owner": owner},
        ))
    with patch.object(api, "tracked_thread", DeferredThread):
        client = TestClient(api.app)
        assert client.post(f"{FILE_PATH}/reprocess?retry_id=saved-retry").status_code == 409
        assert poll.reset_inflight(force=True) == 1
        response = client.post(f"{FILE_PATH}/reprocess?retry_id=saved-retry")
    assert response.is_success, response.text
    with session_scope() as session:
        row = session.get(PlaudFile, FILE_ID)
        assert row.processing_token != token
        assert row.transcription_retry["id"] == "saved-retry"
        assert row.transcription_retry["standalone_owner"] == claims.standalone_retry_owner(
            row.processing_token
        )
        assert claims.standalone_retry_owner_status(row) == "live"


def main():
    assert getattr(sys, "_localplaud_runtime_guard", False), "use tests/run_runtime_offline.sh"
    phase, checkpoint = sys.argv[1:]
    root = Path.cwd()
    assert get_settings().store.database_url == f"sqlite:///{root / 'retry.db'}"
    if phase == "web":
        web_process(root, checkpoint)
    elif phase == "owner-guards":
        owner_guards(root)
    else:
        assert phase == "replacement"
        replacement_process(root, checkpoint)


if __name__ == "__main__":
    main()
