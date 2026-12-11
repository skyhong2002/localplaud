import json

import pytest

from localplaud.processing_repair import (
    check_service_user,
    priority_work_pending,
    recovery_action,
    save_manifest,
)


@pytest.fixture(autouse=True)
def isolated_priority_check(monkeypatch):
    # Queue contract tests must never read the operator's production queue.
    monkeypatch.setattr("localplaud.processing_repair.priority_work_pending", lambda _: False)
    monkeypatch.setattr("localplaud.processing_repair.check_service_user", lambda _: None)


def state(**kw):
    return {"status": "partial", "active": False, "stages": {"summarize": "failed"}, **kw}


def test_quota_defers_text_without_faking_completion():
    assert recovery_action({}, state(), False) == "waiting_for_provider"
    assert recovery_action({}, state(), True) == "resume"
    assert recovery_action({}, state(active=True), False) == "running"
    assert recovery_action({}, state(status="done"), False) == "completed"


def test_finished_recording_with_stale_notes_regenerates_them():
    stale = state(status="done", derived_stale=True, stages={"summarize": "pending"})
    assert recovery_action({}, stale, False) == "waiting_for_provider"
    assert recovery_action({}, stale, True) == "resume"


def test_one_speech_retry_can_run_while_text_is_paused():
    failed = state(stages={"transcribe": "failed"})
    assert recovery_action({}, failed, False) == "resume"
    assert recovery_action({"speech_attempted": True}, failed, False) == "waiting_for_provider"
    assert recovery_action({"attempts": 3}, failed, True) == "needs_attention"
    assert recovery_action({}, {"missing": True}, True) == "skipped"
    assert recovery_action({}, state(trash=True), True) == "skipped"


def test_explicit_model_migration_does_not_reuse_old_asr():
    from localplaud.processing_repair import needs_model_upgrade

    item = {"target_asr_model": "new-model"}
    old = state(status="done", transcribe_model="old-model")
    assert needs_model_upgrade(item, old)
    assert recovery_action(item, old, False) == "resume"
    assert not needs_model_upgrade(item, state(transcribe_model="new-model"))
    assert not needs_model_upgrade(item, state())


def test_manifest_is_atomic_and_private(tmp_path):
    path = tmp_path / "private" / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one", "outcome": "pending"}]})
    assert json.loads(path.read_text())["recordings"][0]["id"] == "one"
    assert path.stat().st_mode & 0o777 == 0o600
    assert not path.with_suffix(".tmp").exists()


def _runs(monkeypatch, repair, *, fail=None):
    """Record in-process recoveries instead of running the pipeline."""
    runs = []

    def run(file_id, kind):
        runs.append((file_id, kind))
        if fail is not None:
            error = fail(len(runs))
            if error is not None:
                raise error

    monkeypatch.setattr(repair, "run_recovery", run)
    return runs


def test_queue_waits_for_quota_then_resumes_exact_recording(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair

    path = tmp_path / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one", "outcome": "pending"}]})
    turns = []
    runs = _runs(monkeypatch, repair)
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (bool(turns), "quota"))
    monkeypatch.setattr(
        repair, "recording_state", lambda _: state(status="done") if runs else state()
    )
    monkeypatch.setattr(repair.time, "sleep", lambda seconds: turns.append(seconds))
    repair.run_repair_queue(path)
    assert runs == [("one", "reprocess")]
    result = json.loads(path.read_text())
    assert result["recordings"][0]["outcome"] == "completed"
    assert result["recordings"][0]["attempts"] == 1
    # One wait for quota; a recovery that ran is followed by an immediate re-check.
    assert turns == [60]


def test_queue_migrates_model_once_then_resumes_without_force(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair

    path = tmp_path / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one", "target_asr_model": "new"}]})
    runs = _runs(monkeypatch, repair)
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (True, ""))
    monkeypatch.setattr(
        repair,
        "recording_state",
        lambda _: state(
            status="done" if len(runs) > 1 else "partial",
            transcribe_model="new" if runs else "old",
        ),
    )
    monkeypatch.setattr(repair.time, "sleep", lambda seconds: None)
    repair.run_repair_queue(path)
    assert runs == [("one", "reprocess-force"), ("one", "reprocess")]


def test_queue_does_not_run_a_changed_profile(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair

    path = tmp_path / "queue.json"
    save_manifest(
        path, {"recordings": [{"id": "one"}], "required_stages": {"transcribe": {"model": "new"}}}
    )
    runs = _runs(monkeypatch, repair)
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (True, ""))
    monkeypatch.setattr(repair, "recording_state", lambda _: state())
    monkeypatch.setattr(repair, "profile_matches", lambda *_: False)
    repair.run_repair_queue(path)
    assert runs == []
    assert json.loads(path.read_text())["recordings"][0]["outcome"] == "needs_attention"


def test_completed_speech_recovery_only_requests_derived_artifacts():
    from localplaud.processing_repair import recovery_kind

    item = {"id": "one"}
    completed = state(
        has_local_transcript=True,
        stages={
            "transcribe": "completed",
            "align": "completed",
            "diarize": "completed",
            "summarize": "failed",
        },
    )
    assert recovery_kind(item, completed) == "generate-notes"
    completed["stages"]["diarize"] = "degraded"
    assert recovery_kind(item, completed) == "reprocess"
    completed["stages"]["diarize"] = "completed"
    completed["has_local_transcript"] = False
    assert recovery_kind(item, completed) == "reprocess"
    completed["transcribe_model"] = "old"
    assert recovery_kind({**item, "target_asr_model": "new"}, completed) == "reprocess-force"


def test_paused_maintenance_and_busy_capacity_do_not_spend_attempts(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.maintenance import MaintenancePaused
    from localplaud.worker.recovery import RecoveryRefused

    path = tmp_path / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one"}]})
    turns = []
    refusals = [MaintenancePaused("paused"), RecoveryRefused("capacity busy"), None]
    runs = _runs(monkeypatch, repair, fail=lambda n: refusals[n - 1])
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (True, ""))
    monkeypatch.setattr(
        repair, "recording_state", lambda _: state(status="done") if len(runs) > 2 else state()
    )
    monkeypatch.setattr(repair.time, "sleep", lambda seconds: turns.append(seconds))
    repair.run_repair_queue(path)
    item = json.loads(path.read_text())["recordings"][0]
    assert len(runs) == 3
    assert item["attempts"] == 1
    assert item["outcome"] == "completed"
    assert turns == [60, 60]


def test_a_hard_refusal_spends_its_attempt(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.worker.recovery import RecoveryRefused

    path = tmp_path / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one"}]})
    _runs(
        monkeypatch,
        repair,
        fail=lambda n: RecoveryRefused("could not restore Plaud audio", status_code=502),
    )
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (True, ""))
    monkeypatch.setattr(repair, "recording_state", lambda _: state())
    turns = []
    monkeypatch.setattr(repair.time, "sleep", lambda seconds: turns.append(seconds))
    repair.run_repair_queue(path, max_attempts=2)
    item = json.loads(path.read_text())["recordings"][0]
    assert item["attempts"] == 2
    assert item["outcome"] == "needs_attention"
    assert "Plaud audio" in item["last_error"]
    assert turns == [10, 10]


def test_one_attempt_limit_hands_back_an_unfinished_recording(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair

    path = tmp_path / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one"}]})
    runs = _runs(monkeypatch, repair)
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (True, ""))
    monkeypatch.setattr(repair, "recording_state", lambda _: state())
    repair.run_repair_queue(path, max_attempts=1)
    assert runs == [("one", "reprocess")]
    assert json.loads(path.read_text())["recordings"][0]["outcome"] == "needs_attention"


def test_an_unexpected_failure_pauses_before_looking_again(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair

    path = tmp_path / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one"}]})
    turns = []
    _runs(monkeypatch, repair, fail=lambda n: RuntimeError("boom"))
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (True, ""))
    monkeypatch.setattr(repair, "recording_state", lambda _: state())
    monkeypatch.setattr(repair.time, "sleep", lambda seconds: turns.append(seconds))
    repair.run_repair_queue(path, max_attempts=2)
    item = json.loads(path.read_text())["recordings"][0]
    assert item["attempts"] == 2
    assert item["last_error"] == "RuntimeError: boom"
    assert turns == [10, 10]


def test_dry_run_reports_without_claiming_or_saving(monkeypatch, tmp_path, capsys):
    from localplaud import processing_repair as repair

    path = tmp_path / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one"}, {"id": "two", "outcome": "completed"}]})
    before = path.read_text()
    runs = _runs(monkeypatch, repair)
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (True, ""))
    monkeypatch.setattr(repair, "recording_state", lambda _: state())
    repair.run_repair_queue(path, dry_run=True)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[0]["id"] == "one"
    assert lines[0]["action"] == "resume"
    assert lines[0]["would_run"] == "reprocess"
    assert lines[1] == {"id": "two", "outcome": "completed"}
    assert runs == []
    assert path.read_text() == before
    assert not path.with_suffix(".lock").exists()


def test_runner_refuses_another_user_than_the_database_owner(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from localplaud import processing_repair as repair

    database = tmp_path / "localplaud.db"
    database.write_bytes(b"")
    settings = SimpleNamespace(store=SimpleNamespace(database_url=f"sqlite:///{database}"))
    # The autouse fixture stubs the module attribute; test the real function.
    check_service_user(settings)
    monkeypatch.setattr(repair.os, "geteuid", lambda: database.stat().st_uid + 1)
    with pytest.raises(SystemExit, match="service user"):
        check_service_user(settings)


def test_repair_queue_yields_before_submission_without_spending_attempt(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair

    path = tmp_path / "queue.json"
    save_manifest(path, {"recordings": [{"id": "one"}]})
    turns = []
    monkeypatch.setattr(
        repair, "recording_state", lambda _: state(status="done") if turns else state()
    )
    monkeypatch.setattr(repair, "text_provider_health", lambda *_: (True, ""))
    monkeypatch.setattr(repair, "priority_work_pending", lambda _: True)
    monkeypatch.setattr(repair.time, "sleep", lambda seconds: turns.append(seconds))
    repair.run_repair_queue(path)
    item = json.loads(path.read_text())["recordings"][0]
    assert item.get("attempts", 0) == 0
    assert turns == [60]


def _database(monkeypatch, tmp_path):
    import localplaud.db.session as db_session
    from localplaud.config import get_settings
    from localplaud.db.session import init_db

    monkeypatch.setenv("LOCALPLAUD_STORE__DATABASE_URL", f"sqlite:///{tmp_path / 'repair.db'}")
    monkeypatch.setenv("LOCALPLAUD_POLLER__DOWNLOAD_DIR", str(tmp_path / "audio"))
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_Session", None)
    settings = get_settings(reload=True)
    init_db()
    return settings


def _seed(tmp_path, file_id="one"):
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import session_scope

    audio = tmp_path / f"{file_id}.wav"
    audio.write_bytes(b"RIFF")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id=file_id,
                filename="Repair",
                status=FileStatus.partial,
                audio_path=str(audio),
                duration_ms=10_000,
                pipeline_retry_count=5,
            )
        )


def test_in_process_recovery_runs_the_pipeline_under_its_own_claim(monkeypatch, tmp_path):
    import os

    from localplaud import processing_repair as repair
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope
    from localplaud.worker import pipeline

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    seen = []

    control = settings.poller.download_dir.parent / ".maintenance"

    def registered():
        return sorted(
            name.rsplit(".", 1)[1] for name in os.listdir(control) if name.startswith("runner-")
        )

    def process_file(file_id, *, force=False, claim_token=None, **_):
        with session_scope() as session:
            row = session.get(PlaudFile, file_id)
            seen.append((file_id, force, claim_token, row.processing_token,
                         row.pipeline_retry_count, registered()))
        pipeline.release_processing_claim(file_id, claim_token)

    monkeypatch.setattr(pipeline, "process_file", process_file)
    repair.run_recovery("one", "reprocess-force")
    ((file_id, force, token, held, retries, runners),) = seen
    assert file_id == "one" and force is True
    # The pipeline ran under the claim this runner took, with a fresh retry budget.
    assert token and held == token
    assert retries == 0
    # Maintenance could see this runner (record and held lock) while it worked.
    assert runners == ["json", "lock"]
    assert registered() == []


def test_in_process_recovery_never_takes_a_claimed_recording(monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta

    from localplaud import processing_repair as repair
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope
    from localplaud.worker import pipeline
    from localplaud.worker.recovery import RecoveryRefused

    _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    with session_scope() as session:
        row = session.get(PlaudFile, "one")
        row.processing_token = "daemon:other:" + "a" * 32
        row.processing_lease_until = datetime.now(UTC) + timedelta(minutes=10)
    monkeypatch.setattr(
        pipeline, "process_file", lambda *a, **k: pytest.fail("ran a claimed recording")
    )
    with pytest.raises(RecoveryRefused, match="already processing") as refused:
        repair.run_recovery("one", "reprocess")
    assert refused.value.status_code == 409 and not refused.value.hard
    with session_scope() as session:
        assert session.get(PlaudFile, "one").processing_token == "daemon:other:" + "a" * 32


def test_in_process_recovery_waits_while_maintenance_is_paused(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope
    from localplaud.maintenance import MaintenancePaused
    from localplaud.worker import pipeline

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    control.mkdir(mode=0o700)
    (control / "request.json").write_text(json.dumps({"request_id": "b" * 32}))
    (control / "request.json").chmod(0o600)
    monkeypatch.setattr(
        pipeline, "process_file", lambda *a, **k: pytest.fail("ran during maintenance")
    )
    with pytest.raises(MaintenancePaused):
        repair.run_recovery("one", "reprocess")
    with session_scope() as session:
        assert session.get(PlaudFile, "one").processing_token is None


def test_notes_recovery_requires_a_local_transcript(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.worker import pipeline
    from localplaud.worker.recovery import RecoveryRefused

    _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    monkeypatch.setattr(
        pipeline, "process_derived_artifacts", lambda *a, **k: pytest.fail("ran without text")
    )
    with pytest.raises(RecoveryRefused, match="local transcript"):
        repair.run_recovery("one", "generate-notes")


def _runner_record(control, *, token=None, lock="free", file_id="one"):
    """A runner record as a runner leaves it; ``lock`` free/held/missing/unknown."""
    import fcntl
    import hashlib
    import os
    import uuid

    from localplaud import maintenance as m

    nonce = uuid.uuid4().hex
    record = {"role": "runner", "pid": 4_000_000, "file_id": file_id}
    if token is not None:
        record["claim_sha256"] = hashlib.sha256(token.encode()).hexdigest()
    held = None
    with m.directory(control, create=True) as fd:
        lock_path = control / f"runner-{nonce}.lock"
        if lock in ("free", "held"):
            held = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            if lock == "held":
                fcntl.flock(held, fcntl.LOCK_EX)
            else:
                os.close(held)
                held = None
        elif lock == "unknown":
            # Not a regular file the runner could own: liveness cannot be established.
            os.symlink("/dev/null", lock_path)
        m.write_json(fd, f"runner-{nonce}.json", record)
    return held


def _hold_claim(token, *, status=None):
    from datetime import UTC, datetime, timedelta

    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageRun, StageStatus
    from localplaud.db.session import session_scope

    with session_scope() as session:
        row = session.get(PlaudFile, "one")
        row.processing_token = token
        row.processing_lease_until = datetime.now(UTC) + timedelta(hours=24)
        row.status = status or FileStatus.processing
        session.add(StageRun(file_id="one", stage=StageName.correct,
                             status=StageStatus.running, attempts=1, detail={}))


def _row_and_stage():
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope

    with session_scope() as session:
        row = session.get(PlaudFile, "one")
        run = next((r for r in row.stage_runs if str(r.stage) == "correct"), None)
        return (str(row.status), row.processing_token,
                str(run.status) if run else None, run.error if run else None)


def _runner_files(control):
    import os

    return sorted(n for n in os.listdir(control) if n.startswith("runner-"))


def test_a_killed_runners_claim_is_released_by_the_daemon(monkeypatch, tmp_path):
    from localplaud.poller.poll import recover_dead_runner_claims

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    token = "c" * 32
    _hold_claim(token)
    _runner_record(control, token=token, lock="free")
    assert recover_dead_runner_claims() == 1
    status, held, stage, error = _row_and_stage()
    assert (status, held, stage) == ("downloaded", None, "failed")
    assert error == "Repair runner stopped; queued for retry."
    assert _runner_files(control) == []


def test_a_live_runners_claim_is_never_released(monkeypatch, tmp_path):
    import os

    from localplaud.poller.poll import recover_dead_runner_claims

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    token = "c" * 32
    _hold_claim(token)
    held = _runner_record(control, token=token, lock="held")
    try:
        assert recover_dead_runner_claims() == 0
        assert _row_and_stage()[:3] == ("processing", token, "running")
        assert len(_runner_files(control)) == 2
    finally:
        os.close(held)


def test_dead_runner_recovery_never_touches_a_claim_it_does_not_own(monkeypatch, tmp_path):
    from localplaud.poller.poll import recover_dead_runner_claims

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    _hold_claim("d" * 32)
    # Dead runner, but the recording has since been claimed by someone else.
    _runner_record(control, token="c" * 32, lock="missing")
    assert recover_dead_runner_claims() == 0
    assert _row_and_stage()[:3] == ("processing", "d" * 32, "running")
    # The dead runner's record is cleared even though it owned nothing anymore.
    assert _runner_files(control) == []


def test_a_runner_of_unknown_liveness_keeps_its_claim(monkeypatch, tmp_path):
    from localplaud.poller.poll import recover_dead_runner_claims

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    token = "c" * 32
    _hold_claim(token)
    _runner_record(control, token=token, lock="unknown")
    assert recover_dead_runner_claims() == 0
    assert _row_and_stage()[:3] == ("processing", token, "running")
    assert len(_runner_files(control)) == 2


def test_a_stopped_runner_requeues_its_recording_before_exiting(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.db.models import PlaudFile, StageName, StageRun, StageStatus
    from localplaud.db.session import session_scope
    from localplaud.worker import pipeline

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    records = []

    def process_file(file_id, *, claim_token=None, **_):
        with session_scope() as session:
            session.add(StageRun(file_id=file_id, stage=StageName.correct,
                                 status=StageStatus.running, attempts=1, detail={}))
        (record,) = [n for n in _runner_files(control) if n.endswith(".json")]
        records.append(json.loads((control / record).read_text()))
        # As the pipeline does on the way out of a SIGTERM-raised SystemExit.
        pipeline._release_processing(file_id, claim_token)
        raise SystemExit(143)

    monkeypatch.setattr(pipeline, "process_file", process_file)
    with pytest.raises(SystemExit):
        repair.run_recovery("one", "reprocess")
    # The registration recorded the claim the daemon would need to release.
    assert len(records[0]["claim_sha256"]) == 64
    status, held, stage, _ = _row_and_stage()
    assert (status, held, stage) == ("downloaded", None, "failed")
    with session_scope() as session:
        assert session.get(PlaudFile, "one").processing_lease_until is None
    assert _runner_files(control) == []


def test_a_stop_right_after_claiming_releases_the_claim(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.worker import pipeline, recovery

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    real_claim = recovery._claim

    def claim_then_stop(*args, **kwargs):
        real_claim(*args, **kwargs)  # committed
        raise SystemExit(143)  # SIGTERM before the claim function sees its token

    monkeypatch.setattr(recovery, "_claim", claim_then_stop)
    monkeypatch.setattr(pipeline, "process_file", lambda *a, **k: pytest.fail("ran"))
    with pytest.raises(SystemExit):
        repair.run_recovery("one", "reprocess")
    status, held, _, _ = _row_and_stage()
    # The digest was recorded before claiming, so the runner released it itself.
    assert (status, held) == ("downloaded", None)
    assert _runner_files(control) == []


def test_a_killed_runner_before_its_claim_function_returned_is_recoverable(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.poller.poll import recover_dead_runner_claims
    from localplaud.worker import recovery

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    real_claim = recovery._claim

    def claim_then_die(*args, **kwargs):
        real_claim(*args, **kwargs)
        raise SystemExit(137)

    def killed(*_args):
        # SIGKILL: no cleanup of any kind runs in the dying process.
        raise SystemExit(137)

    monkeypatch.setattr(recovery, "_claim", claim_then_die)
    monkeypatch.setattr(repair, "_close_interrupted", killed)
    with pytest.raises(SystemExit):
        repair.run_recovery("one", "reprocess")
    assert _row_and_stage()[1] is not None
    assert recover_dead_runner_claims() == 1
    assert _row_and_stage()[:2] == ("downloaded", None)
    assert _runner_files(control) == []


def test_a_pipeline_failure_that_kept_the_claim_closes_it(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.worker import pipeline

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"

    def fails_before_releasing(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(pipeline, "process_file", fails_before_releasing)
    with pytest.raises(RuntimeError):
        repair.run_recovery("one", "reprocess")
    assert _row_and_stage()[:2] == ("downloaded", None)
    assert _runner_files(control) == []


def test_a_stop_inside_the_claim_function_releases_the_claim(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope
    from localplaud.worker import pipeline

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"

    def stop(row):
        raise KeyboardInterrupt

    monkeypatch.setattr(pipeline, "reset_pipeline_retry", stop)
    with pytest.raises(KeyboardInterrupt):
        repair.run_recovery("one", "reprocess")
    with session_scope() as session:
        row = session.get(PlaudFile, "one")
        assert row.processing_token is None
        assert str(row.status) == "partial"  # previous status restored
    assert _runner_files(control) == []


def test_a_claim_left_open_by_a_second_stop_stays_recoverable(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.poller.poll import recover_dead_runner_claims
    from localplaud.worker import pipeline

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"

    def stop(*_a, **_k):
        raise SystemExit(143)

    monkeypatch.setattr(pipeline, "process_file", stop)
    # A second signal interrupts the runner's own cleanup.
    monkeypatch.setattr(repair, "_close_interrupted", stop)
    with pytest.raises(SystemExit):
        repair.run_recovery("one", "reprocess")
    status, held, _, _ = _row_and_stage()
    assert status == "processing" and held is not None
    # The record stays, its lock is free: the daemon releases exactly that claim.
    assert len(_runner_files(control)) == 2
    assert recover_dead_runner_claims() == 1
    assert _row_and_stage()[:2] == ("downloaded", None)
    assert _runner_files(control) == []


def test_runner_adopts_each_recordings_workspace(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.db.models import FileStatus, PlaudFile, Workspace
    from localplaud.db.session import session_scope
    from localplaud.db.tenancy import system_scope, workspace_scope
    from localplaud.worker import pipeline

    _database(monkeypatch, tmp_path)
    audio = tmp_path / "theirs.wav"
    audio.write_bytes(b"RIFF")
    with system_scope(), session_scope() as session:
        session.add(Workspace(id=2, name="member"))
    with workspace_scope(2), session_scope() as session:
        session.add(PlaudFile(id="theirs", filename="Member", status=FileStatus.partial,
                              audio_path=str(audio), duration_ms=1000))
    assert repair.recording_state("theirs").get("missing") is None
    ran = []

    def process_file(file_id, *, claim_token=None, **_):
        ran.append(file_id)
        pipeline._release_processing(file_id, claim_token)

    monkeypatch.setattr(pipeline, "process_file", process_file)
    repair.run_recovery("theirs", "reprocess")
    assert ran == ["theirs"]


def test_endpoints_keep_500_before_a_claim_and_503_after_it(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from localplaud.api.app import app
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope
    from localplaud.worker import pipeline, recovery

    _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    client = TestClient(app, raise_server_exceptions=False)

    def unexpected(*_a, **_k):
        raise ValueError("unknown file one")

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "_claim", unexpected)
        assert client.post("/file/one/reprocess").status_code == 500

    def broken(row):
        raise RuntimeError("database hiccup")

    monkeypatch.setattr(pipeline, "reset_pipeline_retry", broken)
    assert client.post("/file/one/reprocess").status_code == 503
    with session_scope() as session:
        assert session.get(PlaudFile, "one").processing_token is None


def test_an_unsafe_control_directory_pauses_instead_of_spending_attempts(monkeypatch, tmp_path):
    from localplaud import processing_repair as repair
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope
    from localplaud.maintenance import MaintenancePaused

    settings = _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    control = settings.poller.download_dir.parent / ".maintenance"
    control.mkdir(mode=0o700)
    control.chmod(0o755)
    with pytest.raises(MaintenancePaused, match="control directory"):
        repair.run_recovery("one", "reprocess")
    with session_scope() as session:
        assert session.get(PlaudFile, "one").processing_token is None


def test_service_user_check_refuses_a_missing_database_and_checks_other_stores(tmp_path):
    from types import SimpleNamespace

    missing = SimpleNamespace(
        store=SimpleNamespace(database_url=f"sqlite:///{tmp_path / 'absent.db'}"),
        poller=SimpleNamespace(download_dir=tmp_path),
    )
    with pytest.raises(SystemExit, match="not found"):
        check_service_user(missing)
    other = SimpleNamespace(
        store=SimpleNamespace(database_url="postgresql://db.invalid/localplaud"),
        poller=SimpleNamespace(download_dir=tmp_path),
    )
    check_service_user(other)  # the download directory is ours
    other.poller.download_dir = tmp_path / "absent"
    with pytest.raises(SystemExit, match="download directory"):
        check_service_user(other)


def test_generate_notes_keeps_its_error_order_with_a_profile(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from localplaud.api.app import app
    from localplaud.db.models import PlaudFile, Transcript
    from localplaud.db.session import session_scope

    _database(monkeypatch, tmp_path)
    _seed(tmp_path)
    client = TestClient(app)
    missing_profile = {"profile_id": "987654"}
    assert client.post("/file/absent/generate-notes", data=missing_profile).status_code == 404
    # No local transcript is reported before an unknown profile, as before.
    assert client.post("/file/one/generate-notes", data=missing_profile).status_code == 409
    with session_scope() as session:
        row = session.get(PlaudFile, "one")
        row.transcripts.append(
            Transcript(provider="faster-whisper", language="en", source="local", text="hi",
                       segments=[{"text": "hi", "start": 0.0, "end": 1.0}])
        )
    assert client.post("/file/one/generate-notes", data=missing_profile).status_code == 422


def test_priority_work_counts_every_workspace(monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta

    from localplaud.db.models import FileStatus, PlaudFile, Workspace
    from localplaud.db.session import session_scope
    from localplaud.db.tenancy import system_scope, workspace_scope

    settings = _database(monkeypatch, tmp_path)
    # The autouse fixture stubs the module attribute; this is the real check.
    assert priority_work_pending(settings) is False
    with system_scope(), session_scope() as session:
        session.add(Workspace(id=2, name="member"))
    with workspace_scope(2), session_scope() as session:
        session.add(PlaudFile(id="theirs", filename="Member", status=FileStatus.processing,
                              processing_token="e" * 32,
                              processing_lease_until=datetime.now(UTC) + timedelta(hours=1)))
    assert priority_work_pending(settings) is True
