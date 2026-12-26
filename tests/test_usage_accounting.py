"""Stage attempts form an append-only, catalog-priced usage ledger."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect, select, text


def _reset(monkeypatch, tmp_path, *, asr_provider="faster-whisper"):
    import localplaud.db.session as db_session
    from localplaud.config import get_settings

    monkeypatch.setenv("LOCALPLAUD_STORE__DATABASE_URL", f"sqlite:///{tmp_path / 'usage.db'}")
    monkeypatch.setenv("LOCALPLAUD_ASR__PROVIDER", asr_provider)
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__CONVERT", "false")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__DIARIZE", "false")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__POLISH", "false")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__SUMMARIZE", "false")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__MIND_MAP", "false")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__INDEX", "false")
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_Session", None)
    settings = get_settings(reload=True)
    from localplaud.db.session import init_db

    init_db()
    return settings


def test_usage_normalization_and_catalog_pricing():
    from localplaud.providers.usage import estimate_cost, normalize_usage

    usage = normalize_usage({"input_chars": 4000, "output_chars": 2000, "audio_seconds": 120})
    assert usage["input_tokens"] == 1000
    assert usage["output_tokens"] == 500
    assert usage["tokens_estimated"] is True
    cost = estimate_cost(
        usage,
        {
            "input_per_million_tokens_usd": 10,
            "output_per_million_tokens_usd": 20,
            "audio_per_minute_usd": 0.006,
            "per_request_usd": 0.001,
        },
    )
    assert cost == pytest.approx(0.033)


def test_process_peak_memory_normalizes_macos_and_linux_units(monkeypatch):
    import resource

    import localplaud.providers.usage as usage_module

    monkeypatch.setattr(
        resource,
        "getrusage",
        lambda _scope: SimpleNamespace(ru_maxrss=100 * 1024 * 1024),
    )
    monkeypatch.setattr(usage_module.sys, "platform", "darwin")
    assert usage_module.process_peak_memory_mb() == 100.0


def test_postgresql_recording_budget_uses_library_first_lock_order():
    from localplaud.providers.usage import lock_cost_budget

    events: list[str] = []

    class Bind:
        class dialect:
            name = "postgresql"

    class Session:
        def get_bind(self):
            return Bind()

        def execute(self, statement):
            events.append(str(statement))

        def scalar(self, statement):
            events.append(str(statement))
            return "recording"

    lock_cost_budget(Session(), "recording")
    assert events[0] == "SELECT pg_advisory_xact_lock_shared(1280330574)"
    assert "plaud_files.id = :id_1" in events[1]
    assert "FOR UPDATE" in events[1]


def test_zero_cost_external_call_creates_recoverable_dispatch_lease(
    monkeypatch, tmp_path
):
    import resource

    import localplaud.providers.usage as usage_module

    _reset(monkeypatch, tmp_path)
    from localplaud.db.models import ProviderCostReservation
    from localplaud.db.session import session_scope
    from localplaud.providers.usage import (
        provider_dispatch_fingerprint,
        recover_provider_dispatch_reservations,
        reserve_provider_cost,
    )

    monkeypatch.setattr(
        "localplaud.poller.poll.current_daemon_owner", lambda: "old-daemon"
    )
    snapshot = {
        "policy": {"no_egress": False},
        "stages": {
            "ask": {
                "connection": "llm:external",
                "model": "external-model",
                "execution_target": "cloud",
                "data_egress": True,
                "configuration": {"base_url": "https://example.invalid/v1"},
            }
        },
    }
    with session_scope() as session:
        projected, pricing = reserve_provider_cost(
            session,
            reservation_id="zero-cost:ask",
            file_id=None,
            operation="ask",
            snapshot=snapshot,
            usage={"input_chars": 10, "requests": 1},
        )
        assert projected == 0
        assert pricing == {}

    with session_scope() as session:
        row = session.get(ProviderCostReservation, "zero-cost:ask")
        assert row.status == "active"
        assert row.owner == "old-daemon"
        assert row.lease_until is not None
        assert row.profile_fingerprint == provider_dispatch_fingerprint(
            snapshot, "ask"
        )

    assert recover_provider_dispatch_reservations("old-daemon") == 1
    with session_scope() as session:
        row = session.get(ProviderCostReservation, "zero-cost:ask")
        assert row.status == "failed"
        assert row.lease_until is None
        assert row.completed_at is not None

    monkeypatch.setattr(
        resource,
        "getrusage",
        lambda _scope: SimpleNamespace(ru_maxrss=100 * 1024),
    )
    monkeypatch.setattr(usage_module.sys, "platform", "linux")
    assert usage_module.process_peak_memory_mb() == 100.0


def test_expired_dispatch_lease_is_recovered_without_matching_owner(
    monkeypatch, tmp_path
):
    _reset(monkeypatch, tmp_path)
    from datetime import UTC, datetime, timedelta

    from localplaud.db.models import ProviderCostReservation
    from localplaud.db.session import session_scope
    from localplaud.providers.usage import recover_provider_dispatch_reservations

    with session_scope() as session:
        session.add(
            ProviderCostReservation(
                id="expired:dispatch",
                scope_key="library",
                operation="ask",
                status="active",
                owner="unrelated-owner",
                lease_until=datetime.now(UTC) - timedelta(seconds=1),
                profile_fingerprint="f" * 64,
            )
        )
    assert recover_provider_dispatch_reservations(None) == 1
    with session_scope() as session:
        row = session.get(ProviderCostReservation, "expired:dispatch")
        assert row.status == "failed"
        assert row.lease_until is None


def test_recovery_settles_stage_reservation_without_double_counting(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    from datetime import UTC, datetime, timedelta

    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        ProviderCostReservation,
        StageAttempt,
        StageName,
        StageStatus,
    )
    from localplaud.db.session import session_scope
    from localplaud.providers.usage import (
        cost_budget_status,
        recover_provider_dispatch_reservations,
    )

    with session_scope() as session:
        session.add(PlaudFile(id="recovered-cost", status=FileStatus.done))
        attempt = StageAttempt(
            file_id="recovered-cost",
            stage=StageName.index,
            attempt=1,
            status=StageStatus.failed,
            usage={"dispatch_reservation_ids": ["stage:recovered"]},
            estimated_cost_usd=0.25,
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
        )
        session.add(attempt)
        session.add(
            ProviderCostReservation(
                id="stage:recovered",
                scope_key="file:recovered-cost",
                file_id="recovered-cost",
                operation="embed",
                status="active",
                owner="old-daemon",
                lease_until=datetime.now(UTC) + timedelta(hours=1),
                estimated_cost_usd=0.25,
            )
        )

    assert recover_provider_dispatch_reservations("old-daemon") == 1
    with session_scope() as session:
        assert session.get(ProviderCostReservation, "stage:recovered") is None
        attempt = session.scalar(select(StageAttempt))
        assert attempt.estimated_cost_usd == 0.25
        budget = cost_budget_status(session, "recovered-cost", {"policy": {}})
        assert budget["stage_spent_usd"] == 0.25
        assert budget["reserved_usd"] == 0
        assert budget["spent_usd"] == 0.25


def test_recovery_locks_library_then_file_budgets_in_deterministic_order(
    monkeypatch, tmp_path
):
    _reset(monkeypatch, tmp_path)
    from datetime import UTC, datetime, timedelta

    import localplaud.providers.usage as usage_module
    from localplaud.db.models import FileStatus, PlaudFile, ProviderCostReservation
    from localplaud.db.session import session_scope

    with session_scope() as session:
        for file_id in ("z-file", "a-file"):
            session.add(PlaudFile(id=file_id, status=FileStatus.done))
            session.add(
                ProviderCostReservation(
                    id=f"dispatch:{file_id}",
                    scope_key=f"file:{file_id}",
                    file_id=file_id,
                    operation="embed",
                    status="active",
                    owner="old-daemon",
                    lease_until=datetime.now(UTC) + timedelta(hours=1),
                )
            )

    real_lock = usage_module.lock_cost_budget
    locked_scopes: list[str | None] = []

    def observe_lock(session, file_id):
        locked_scopes.append(file_id)
        real_lock(session, file_id)

    monkeypatch.setattr(usage_module, "lock_cost_budget", observe_lock)
    assert usage_module.recover_provider_dispatch_reservations("old-daemon") == 2
    assert locked_scopes == [None, "a-file", "z-file"]


def test_zero_cost_external_pipeline_call_has_active_dispatch_reservation(
    monkeypatch, tmp_path
):
    settings = _reset(monkeypatch, tmp_path)
    import localplaud.worker.pipeline as pipeline
    from localplaud.asr.base import Segment, Transcript
    from localplaud.db.models import (
        ExecutionProfile,
        FileStatus,
        ModelCatalogEntry,
        PlaudFile,
        ProviderConnection,
        ProviderCostReservation,
    )
    from localplaud.db.session import session_scope

    audio = tmp_path / "free-external.wav"
    audio.write_bytes(b"RIFF")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="free-external",
                status=FileStatus.downloaded,
                audio_path=str(audio),
            )
        )
        profile = session.scalar(select(ExecutionProfile).where(ExecutionProfile.is_system_default))
        profile.no_egress = False
        profile.privacy_policy = "allow-egress"
        profile.cost_ceiling = None
        connection = session.scalar(
            select(ProviderConnection).where(ProviderConnection.key == "asr:faster-whisper")
        )
        connection.execution_target = "cloud"
        connection.data_egress = True
        model = session.scalar(
            select(ModelCatalogEntry).where(
                ModelCatalogEntry.connection_id == connection.id,
                ModelCatalogEntry.model_key == settings.asr.faster_whisper.model,
            )
        )
        capability = dict(model.capabilities)
        capability["execution_target"] = "cloud"
        capability["data_egress"] = True
        capability["metadata"] = {}
        model.capabilities = capability

    observed = []

    def external_asr(*_args, **_kwargs):
        with session_scope() as session:
            row = session.scalar(
                select(ProviderCostReservation).where(
                    ProviderCostReservation.file_id == "free-external",
                    ProviderCostReservation.operation == "transcribe",
                    ProviderCostReservation.status == "active",
                )
            )
            observed.append((row.owner, row.lease_until, row.profile_fingerprint))
        return Transcript(
            segments=[Segment(text="done", start=0, end=1)],
            provider="faster-whisper",
            model=settings.asr.faster_whisper.model,
        )

    monkeypatch.setattr(pipeline.transcribe, "run_asr", external_asr)
    pipeline.process_file("free-external", settings)
    assert observed and observed[0][0] and observed[0][1] and observed[0][2]
    with session_scope() as session:
        assert session.scalar(
            select(ProviderCostReservation).where(
                ProviderCostReservation.file_id == "free-external"
            )
        ) is None


def test_pipeline_persists_priced_attempt_and_usage_api(monkeypatch, tmp_path):
    settings = _reset(monkeypatch, tmp_path)
    from fastapi.testclient import TestClient

    import localplaud.worker.pipeline as pipeline
    from localplaud.asr.base import Segment, Transcript
    from localplaud.db.models import (
        FileStatus,
        ModelCatalogEntry,
        PlaudFile,
        ProviderConnection,
        StageAttempt,
    )
    from localplaud.db.session import session_scope

    audio = tmp_path / "priced.wav"
    audio.write_bytes(b"RIFF")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="priced",
                filename="Priced recording",
                status=FileStatus.downloaded,
                audio_path=str(audio),
                duration_ms=60_000,
            )
        )
        connection = session.scalar(
            select(ProviderConnection).where(ProviderConnection.key == "asr:faster-whisper")
        )
        model = session.scalar(
            select(ModelCatalogEntry).where(
                ModelCatalogEntry.connection_id == connection.id,
                ModelCatalogEntry.model_key == settings.asr.faster_whisper.model,
            )
        )
        model.capabilities = dict(model.capabilities) | {
            "metadata": {"pricing": {"audio_per_minute_usd": 0.006}}
        }
    monkeypatch.setattr(
        pipeline.transcribe,
        "run_asr",
        lambda *_args, **_kwargs: Transcript(
            segments=[Segment(text="hello measured world", start=0, end=60)],
            language="en",
            duration=60,
            provider="faster-whisper",
            model=settings.asr.faster_whisper.model,
        ),
    )
    monkeypatch.setattr(pipeline, "process_peak_memory_mb", lambda: 256.5)
    pipeline.process_file("priced", settings)
    with session_scope() as session:
        attempt = session.scalar(
            select(StageAttempt).where(
                StageAttempt.file_id == "priced", StageAttempt.stage == "transcribe"
            )
        )
        assert attempt.status == "completed"
        assert attempt.usage["audio_seconds"] == 60
        assert attempt.usage["output_tokens"] > 0
        assert attempt.usage["process_peak_memory_mb"] == 256.5
        assert attempt.estimated_cost_usd == pytest.approx(0.006)
        assert attempt.latency_ms is not None and attempt.latency_ms >= 0
        assert attempt.resolved_profile_snapshot["stages"]["transcribe"]["model"]

    from localplaud.api.app import app

    client = TestClient(app)
    response = client.get("/api/files/priced/usage")
    assert response.status_code == 200
    assert response.json()["totals"]["estimated_cost_usd"] == pytest.approx(0.006)
    page = client.get("/file/priced")
    assert "Attempt usage ledger" in page.text
    assert "60.0 audio s" in page.text


def test_forced_asr_failure_attributes_selected_model_and_preserves_prior_artifact(
    monkeypatch, tmp_path
):
    from fastapi.testclient import TestClient

    import localplaud.worker.pipeline as pipeline
    from localplaud.api.app import app
    from localplaud.asr.base import Segment, Transcript
    from localplaud.db.models import (
        ExecutionProfile,
        FileStatus,
        ModelCatalogEntry,
        PlaudFile,
        StageAttempt,
        StageName,
        StageRun,
    )
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import session_scope

    model_a, model_b = "synthetic-model-a", "synthetic-model-b"
    monkeypatch.setenv("LOCALPLAUD_ASR__MLX_WHISPER__MODEL", model_a)
    settings = _reset(monkeypatch, tmp_path, asr_provider="mlx-whisper")
    file_id = "asr-retry"
    audio = tmp_path / "retry.wav"
    audio.write_bytes(b"RIFF")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id=file_id,
                filename="Synthetic recording",
                generated_title="Synthetic transcript",
                status=FileStatus.downloaded,
                audio_path=str(audio),
                duration_ms=60_000,
            )
        )
        profile = session.scalar(select(ExecutionProfile).where(ExecutionProfile.is_system_default))
        profile.cost_ceiling = 0.10
        selection = next(item for item in profile.stage_selections if item.stage == "transcribe")
        selection.model_entry.capabilities = selection.model_entry.capabilities | {
            "metadata": {"pricing": {"audio_per_minute_usd": 0.006}}
        }
        session.add(
            ModelCatalogEntry(
                connection_id=selection.connection_id,
                model_key=model_b,
                display_name=model_b,
                capabilities=selection.model_entry.capabilities | {
                    "metadata": {"pricing": {"audio_per_minute_usd": 0.012}}
                },
            )
        )

    calls = []
    run_query = select(StageRun).where(
        StageRun.file_id == file_id, StageRun.stage == StageName.transcribe
    )
    attempt_query = select(StageAttempt).where(
        StageAttempt.file_id == file_id, StageAttempt.stage == StageName.transcribe
    ).order_by(StageAttempt.attempt)
    raw_query = select(TranscriptRow).where(TranscriptRow.file_id == file_id)

    def fake_asr(_wav, candidate_settings):
        model = candidate_settings.asr.mlx_whisper.model
        with session_scope() as session:
            calls.append((model, session.scalar(run_query).model))
        if len(calls) == 2:
            raise RuntimeError("synthetic ASR failure")
        return Transcript(
            segments=[Segment(text=f"Transcript from {model}", start=0, end=60)],
            language="en",
            duration=60,
            provider="mlx-whisper",
            model=model,
        )

    monkeypatch.setattr(pipeline.transcribe, "run_asr", fake_asr)
    pipeline.process_file(file_id, settings)
    with session_scope() as session:
        original = session.scalar(raw_query)
        selection = session.scalar(
            select(ExecutionProfile).where(ExecutionProfile.is_system_default)
        ).stage_selections
        transcribe = next(item for item in selection if item.stage == "transcribe")
        transcribe.model_entry = session.scalar(
            select(ModelCatalogEntry).where(
                ModelCatalogEntry.connection_id == transcribe.connection_id,
                ModelCatalogEntry.model_key == model_b,
            )
        )

    with pytest.raises(RuntimeError, match="synthetic ASR failure"):
        pipeline.process_file(file_id, settings, force=True)

    response = TestClient(app).get(f"/api/files/{file_id}/usage")
    assert response.status_code == 200
    usage = response.json()
    asr_usage = [attempt for attempt in usage["attempts"] if attempt["stage"] == "transcribe"]
    with session_scope() as session:
        run = session.scalar(run_query)
        first, failed = session.scalars(attempt_query).all()
        raw = session.scalar(raw_query)
        assert (raw.id, raw.text, raw.model, raw.resolved_profile_snapshot) == (
            original.id, original.text, model_a, original.resolved_profile_snapshot
        )
        assert first.resolved_profile_snapshot == raw.resolved_profile_snapshot
        assert run.status == failed.status == "failed"
        assert run.resolved_profile_snapshot == failed.resolved_profile_snapshot
        assert failed.resolved_profile_snapshot["stages"]["transcribe"]["model"] == model_b
        assert [first.estimated_cost_usd, failed.estimated_cost_usd] == pytest.approx([0.006, 0.012])
        assert {
            "invoked and running": calls,
            "attempts": [first.model, failed.model],
            "failed run": run.model,
            "usage API": [attempt["model"] for attempt in asr_usage],
        } == {
            "invoked and running": [(model_a, model_a), (model_b, model_b)],
            "attempts": [model_a, model_b],
            "failed run": model_b,
            "usage API": [model_a, model_b],
        }
    assert [attempt["estimated_cost_usd"] for attempt in asr_usage] == pytest.approx([0.006, 0.012])
    assert usage["totals"]["estimated_cost_usd"] == pytest.approx(0.018)

    pipeline.process_file(file_id, settings, force=True)
    with session_scope() as session:
        attempts = session.scalars(attempt_query).all()
        assert [(attempt.status.value, attempt.model) for attempt in attempts] == [
            ("completed", model_a), ("failed", model_b), ("completed", model_b)
        ]
        assert attempts[-1].estimated_cost_usd == pytest.approx(0.012)
        assert session.scalar(raw_query).model == session.scalar(run_query).model == model_b


def test_failed_then_successful_stage_keeps_both_attempts(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    from localplaud.db.models import PlaudFile, StageAttempt, StageName, StageRun
    from localplaud.db.session import session_scope
    from localplaud.worker.pipeline import _begin_stage, _fail_stage, _finish_stage

    with session_scope() as session:
        session.add(PlaudFile(id="history", filename="History"))
    _begin_stage("history", StageName.transcribe)
    _fail_stage("history", StageName.transcribe, RuntimeError("temporary"))
    _begin_stage("history", StageName.transcribe)
    with session_scope() as session:
        running = session.scalar(
            select(StageRun).where(StageRun.file_id == "history")
        )
        assert running.detail == {}
        assert running.error is None
    _finish_stage(
        "history",
        StageName.transcribe,
        provider="fake",
        model="model",
        usage={"audio_seconds": 12, "output_chars": 40},
    )
    with session_scope() as session:
        rows = list(
            session.scalars(
                select(StageAttempt)
                .where(StageAttempt.file_id == "history")
                .order_by(StageAttempt.attempt)
            )
        )
        assert [(row.attempt, row.status.value) for row in rows] == [
            (1, "failed"),
            (2, "completed"),
        ]
        assert rows[0].error == "temporary"
        assert rows[1].usage["audio_seconds"] == 12


def test_running_stage_progress_is_durable_on_run_and_attempt(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    from localplaud.db.models import PlaudFile, StageAttempt, StageName, StageRun
    from localplaud.db.session import session_scope
    from localplaud.worker.pipeline import _begin_stage, _update_stage_progress

    with session_scope() as session:
        session.add(PlaudFile(id="progress", filename="Progress"))
    _begin_stage("progress", StageName.correct)
    value = {
        "chunks_completed": 2,
        "chunks_total": 5,
        "target_segments_completed": 30,
        "target_segments_total": 80,
    }

    _update_stage_progress("progress", StageName.correct, value)

    with session_scope() as session:
        run = session.scalar(
            select(StageRun).where(StageRun.file_id == "progress")
        )
        attempt = session.scalar(
            select(StageAttempt).where(StageAttempt.file_id == "progress")
        )
        assert run.detail["progress"] == value
        assert attempt.usage["progress"] == value


def test_stage_attempt_migration_is_idempotent(tmp_path):
    from localplaud.db.migrations import migrate_stage_attempt_schema

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE plaud_files (id VARCHAR(64) PRIMARY KEY)"))
    assert migrate_stage_attempt_schema(engine) == ["stage_attempts"]
    assert migrate_stage_attempt_schema(engine) == []


def test_stage_attempt_migration_rebuilds_legacy_deployed_schema(tmp_path):
    from localplaud.db.migrations import migrate_stage_attempt_schema

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE plaud_files (id VARCHAR(64) PRIMARY KEY)"))
        connection.execute(text("INSERT INTO plaud_files (id) VALUES ('recording')"))
        connection.execute(text("""
            CREATE TABLE stage_attempts (
                id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                file_id VARCHAR(64) NOT NULL,
                stage VARCHAR(32) NOT NULL,
                attempt INTEGER NOT NULL,
                status VARCHAR(20) NOT NULL,
                provider VARCHAR(64), model VARCHAR(128),
                artifact_source VARCHAR(32),
                profile_snapshot JSON NOT NULL,
                detail JSON NOT NULL,
                error TEXT, started_at DATETIME NOT NULL,
                completed_at DATETIME, latency_ms BIGINT,
                usage JSON NOT NULL, estimated_cost FLOAT, actual_cost FLOAT
            )
        """))
        connection.execute(text("""
            INSERT INTO stage_attempts (
                file_id, stage, attempt, status, profile_snapshot, detail,
                started_at, usage, estimated_cost
            ) VALUES (
                'recording', 'transcribe', 1, 'completed', '{"version": 1}', '{}',
                CURRENT_TIMESTAMP, '{"audio_seconds": 12}', 0.25
            )
        """))

    assert migrate_stage_attempt_schema(engine) == ["stage_attempts"]
    assert migrate_stage_attempt_schema(engine) == []
    columns = {column["name"] for column in inspect(engine).get_columns("stage_attempts")}
    assert "resolved_profile_snapshot" in columns
    assert "profile_snapshot" not in columns
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT resolved_profile_snapshot, usage, estimated_cost_usd
            FROM stage_attempts
        """)).one()
    assert '"version": 1' in row.resolved_profile_snapshot
    assert '"audio_seconds": 12' in row.usage
    assert row.estimated_cost_usd == 0.25


def test_legacy_stage_run_schema_is_rebuilt_without_losing_state(tmp_path):
    from localplaud.db.migrations import migrate_legacy_stage_run_schema

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy-stage-runs.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE plaud_files (id VARCHAR(64) PRIMARY KEY)"))
        connection.execute(text("INSERT INTO plaud_files (id) VALUES ('r1')"))
        connection.execute(text("""
            CREATE TABLE stage_runs (
                id INTEGER PRIMARY KEY, file_id VARCHAR(64) NOT NULL,
                stage VARCHAR(32) NOT NULL, status VARCHAR(20) NOT NULL,
                attempts INTEGER NOT NULL, provider VARCHAR(64), model VARCHAR(128),
                artifact_source VARCHAR(32), detail JSON NOT NULL, error TEXT,
                started_at DATETIME, completed_at DATETIME, updated_at DATETIME NOT NULL,
                profile_snapshot JSON NOT NULL, latency_ms BIGINT, usage JSON NOT NULL,
                estimated_cost FLOAT, actual_cost FLOAT,
                resolved_profile_snapshot JSON
            )
        """))
        connection.exec_driver_sql("""
            INSERT INTO stage_runs (
                id,file_id,stage,status,attempts,detail,updated_at,
                profile_snapshot,usage
            ) VALUES (7,'r1','transcribe','completed',2,'{"reused":true}',
                      CURRENT_TIMESTAMP,'{"version":3}','{}')
        """)
    assert migrate_legacy_stage_run_schema(engine) == ["stage_runs"]
    assert migrate_legacy_stage_run_schema(engine) == []
    columns = {column["name"] for column in inspect(engine).get_columns("stage_runs")}
    assert not {
        "profile_snapshot",
        "latency_ms",
        "usage",
        "estimated_cost",
        "actual_cost",
    } & columns
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT id,status,attempts,detail,resolved_profile_snapshot
            FROM stage_runs WHERE file_id='r1'
        """)).one()
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    assert (row.id, row.status, row.attempts) == (7, "completed", 2)
    assert '"reused":true' in row.detail
    assert '"version":3' in row.resolved_profile_snapshot


def test_external_cost_ceiling_requires_pricing_and_reserves_budget(tmp_path):
    from sqlalchemy.orm import Session

    from localplaud.db.models import (
        Base,
        ModelCatalogEntry,
        PlaudFile,
        ProviderConnection,
        StageAttempt,
        StageName,
        StageStatus,
    )
    from localplaud.providers.usage import CostPolicyError, enforce_cost_ceiling

    engine = create_engine(f"sqlite:///{tmp_path / 'policy.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(PlaudFile(id="budget", filename="Budget"))
        connection = ProviderConnection(
            key="asr:priced-cloud",
            name="Priced cloud",
            provider_type="openai",
            execution_target="cloud",
            data_egress=True,
        )
        session.add(connection)
        session.flush()
        model = ModelCatalogEntry(
            connection_id=connection.id,
            model_key="audio-model",
            display_name="Audio model",
            capabilities={"metadata": {}},
        )
        session.add(model)
        session.add(
            StageAttempt(
                file_id="budget",
                stage=StageName.summarize,
                attempt=1,
                status=StageStatus.completed,
                estimated_cost_usd=0.005,
                usage={},
            )
        )
        session.commit()
        snapshot = {
            "policy": {"cost_ceiling": 0.02},
            "stages": {
                "transcribe": {
                    "connection": connection.key,
                    "model": model.model_key,
                    "execution_target": "cloud",
                }
            },
        }
        with pytest.raises(CostPolicyError, match="cost is unknown"):
            enforce_cost_ceiling(session, "budget", "transcribe", snapshot, {"audio_seconds": 60})

        snapshot["stages"]["transcribe"]["execution_target"] = "local"
        local = enforce_cost_ceiling(
            session, "budget", "transcribe", snapshot, {"audio_seconds": 60}
        )
        assert local["projected_usd"] == 0
        snapshot["stages"]["transcribe"]["execution_target"] = "cloud"
        model.capabilities = {"metadata": {"pricing": {"free": True}}}
        session.flush()
        free = enforce_cost_ceiling(
            session, "budget", "transcribe", snapshot, {"audio_seconds": 60}
        )
        assert free["projected_usd"] == 0

        model.capabilities = {"metadata": {"pricing": {"audio_per_minute_usd": 0.01}}}
        session.flush()
        allowed = enforce_cost_ceiling(
            session, "budget", "transcribe", snapshot, {"audio_seconds": 60}
        )
        assert allowed["spent_usd"] == pytest.approx(0.005)
        assert allowed["projected_usd"] == pytest.approx(0.01)
        assert allowed["after_projection_usd"] == pytest.approx(0.015)
        snapshot["policy"]["cost_ceiling"] = 0.014
        with pytest.raises(CostPolicyError, match="would exceed"):
            enforce_cost_ceiling(session, "budget", "transcribe", snapshot, {"audio_seconds": 60})


def test_pipeline_blocks_provider_call_then_resumes_under_new_ceiling(monkeypatch, tmp_path):
    settings = _reset(monkeypatch, tmp_path)
    import localplaud.worker.pipeline as pipeline
    from localplaud.asr.base import Segment, Transcript
    from localplaud.db.models import (
        ExecutionProfile,
        FileStatus,
        ModelCatalogEntry,
        PlaudFile,
        ProviderConnection,
        StageAttempt,
        StageName,
    )
    from localplaud.db.session import session_scope
    from localplaud.providers.usage import CostPolicyError

    audio = tmp_path / "ceiling.wav"
    audio.write_bytes(b"RIFF")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="ceiling",
                filename="Ceiling",
                status=FileStatus.downloaded,
                audio_path=str(audio),
                duration_ms=60_000,
            )
        )
        profile = session.scalar(select(ExecutionProfile).where(ExecutionProfile.is_system_default))
        profile.no_egress = False
        profile.privacy_policy = "allow-egress"
        profile.cost_ceiling = 0.01
        connection = session.scalar(
            select(ProviderConnection).where(ProviderConnection.key == "asr:faster-whisper")
        )
        connection.execution_target = "cloud"
        connection.data_egress = True
        model = session.scalar(
            select(ModelCatalogEntry).where(
                ModelCatalogEntry.connection_id == connection.id,
                ModelCatalogEntry.model_key == settings.asr.faster_whisper.model,
            )
        )
        capability = dict(model.capabilities)
        capability["execution_target"] = "cloud"
        capability["data_egress"] = True
        capability["metadata"] = {"pricing": {"audio_per_minute_usd": 0.02}}
        model.capabilities = capability

    calls = 0

    def fake_asr(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return Transcript(
            segments=[Segment(text="allowed", start=0, end=60)],
            duration=60,
            language="en",
            provider="faster-whisper",
            model=settings.asr.faster_whisper.model,
        )

    monkeypatch.setattr(pipeline.transcribe, "run_asr", fake_asr)
    with pytest.raises(CostPolicyError, match="would exceed"):
        pipeline.process_file("ceiling", settings)
    assert calls == 0
    from fastapi.testclient import TestClient

    from localplaud.api.app import app

    client = TestClient(app)
    blocked_page = client.get("/file/ceiling")
    assert blocked_page.status_code == 200
    assert "Cost boundary" in blocked_page.text
    assert "would exceed" in blocked_page.text
    budget = client.get("/api/files/ceiling/usage").json()["budget"]
    assert budget["ceiling_usd"] == pytest.approx(0.01)
    assert budget["remaining_usd"] == pytest.approx(0.01)
    with session_scope() as session:
        attempts = list(
            session.scalars(select(StageAttempt).where(StageAttempt.file_id == "ceiling"))
        )
        assert len(attempts) == 1 and attempts[0].status == "failed"
        assert "would exceed" in attempts[0].error
        session.scalar(
            select(ExecutionProfile).where(ExecutionProfile.is_system_default)
        ).cost_ceiling = 0.03
    pipeline.process_file("ceiling", settings)
    assert calls == 1
    with session_scope() as session:
        attempts = list(
            session.scalars(
                select(StageAttempt)
                .where(
                    StageAttempt.file_id == "ceiling",
                    StageAttempt.stage == StageName.transcribe,
                )
                .order_by(StageAttempt.attempt)
            )
        )
        assert [item.status.value for item in attempts] == ["failed", "completed"]
        assert attempts[1].estimated_cost_usd == pytest.approx(0.02)


def test_degraded_stage_keeps_preflight_cost_reservation(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    from localplaud.db.models import (
        PlaudFile,
        StageAttempt,
        StageName,
        StageRun,
        StageStatus,
    )
    from localplaud.db.session import session_scope
    from localplaud.worker.pipeline import _set_stage_in_session

    with session_scope() as session:
        session.add(PlaudFile(id="degraded-cost", filename="Degraded"))
        session.add(
            StageRun(
                file_id="degraded-cost",
                stage=StageName.diarize,
                status=StageStatus.running,
                attempts=1,
                detail={},
            )
        )
        session.add(
            StageAttempt(
                file_id="degraded-cost",
                stage=StageName.diarize,
                attempt=1,
                status=StageStatus.running,
                usage={"projection": True},
                estimated_cost_usd=0.06,
            )
        )
    with session_scope() as session:
        _set_stage_in_session(
            session,
            "degraded-cost",
            StageName.diarize,
            StageStatus.degraded,
            error="provider unavailable",
        )
    with session_scope() as session:
        attempt = session.scalar(
            select(StageAttempt).where(StageAttempt.file_id == "degraded-cost")
        )
        assert attempt.estimated_cost_usd == pytest.approx(0.06)


def test_summary_cost_projection_accounts_for_bounded_ollama_sections(monkeypatch):
    from localplaud.asr.base import Segment, Transcript
    from localplaud.config import Settings
    from localplaud.worker.pipeline import _llm_projected_usage
    from localplaud.worker.summary_templates import get_template

    monkeypatch.setattr('localplaud.worker.summary_templates.get_effective_template', get_template)
    transcript = Transcript(segments=[Segment(text='x' * 5000, start=0, end=1)])
    settings = Settings()
    settings.pipeline.note_quality = 'legacy'
    autopilot = _llm_projected_usage(transcript, settings)
    settings.pipeline.summary_template = 'plaud-meeting-minutes'
    specialist = _llm_projected_usage(transcript, settings)
    mind_map = _llm_projected_usage(transcript, settings, stage='mind_map')
    assert specialist['output_tokens'] - mind_map['output_tokens'] == 1500
    assert autopilot['requests'] == 4  # Two 3k chunks, one reduction, one overview.
    assert autopilot['output_tokens'] >= 2 * 2400 + 800
    assert specialist['output_tokens'] >= 2 * 1200 + 3000


@pytest.mark.parametrize(
    "scenario", ["direct", "queued", "published", "conversion", "backoff", "stale", "historical"]
)
def test_workspace_retries_actual_asr_without_discarding_saved_transcript(
    monkeypatch, tmp_path, scenario
):
    import importlib
    import re

    from fastapi.testclient import TestClient

    from localplaud.asr.base import Segment, Transcript
    from localplaud.db.models import (
        ExecutionProfile,
        PlaudFile,
        StageAttempt,
        StageName,
        TranscriptRevision,
    )
    from localplaud.db.session import session_scope
    from localplaud.poller.poll import reset_inflight
    from localplaud.worker import pipeline

    api = importlib.import_module("localplaud.api.app")
    model_a, model_b = "old-model", "retry-model"
    monkeypatch.setenv("LOCALPLAUD_ASR__MLX_WHISPER__MODEL", model_a)
    settings = _reset(monkeypatch, tmp_path, asr_provider="mlx-whisper")
    audio = tmp_path / "synthetic.wav"
    audio.write_bytes(b"RIFF")
    file_id = "workspace-retry"
    path = f"/file/{file_id}"
    retry_path = f"{path}/transcription-retry"
    client = TestClient(api.app)
    calls = []

    def fake_asr(_wav, settings):
        model = settings.asr.mlx_whisper.model
        calls.append(model)
        if len(calls) == 1:
            page = client.get(f"{path}?tab=transcript").text
            assert "data-generation-progress" in page
            assert "data-transcription-retry " not in page
            assert not client.get(f"/api/imports/plaud/files/{file_id}/audio/status").json()[
                "has_local_transcript"
            ]
        if len(calls) >= 2:
            body = client.get(retry_path).text
            assert "Transcription in progress" in body and model_b in body
            assert "Open saved raw transcript" in body
            assert "Open corrected transcript" in body
            assert "Retry transcription" not in body
            assert f"raw from {model_a}" in client.get(
                f"{path}/transcript-page?source=local&view=raw"
            ).text
        if len(calls) == 2:
            raise RuntimeError("synthetic worker disconnected")
        return Transcript(
            segments=[Segment(start=0, end=1, text=f"raw from {model}")],
            provider="mlx-whisper",
            model=model,
        )

    monkeypatch.setattr(pipeline.transcribe, "run_asr", fake_asr)
    with session_scope() as session:
        session.add(PlaudFile(
            id=file_id, filename="Synthetic", generated_title="Synthetic", audio_path=str(audio)
        ))
    pipeline.process_file(file_id, settings)
    assert client.get(f"/api/imports/plaud/files/{file_id}/audio/status").json()[
        "has_local_transcript"
    ]
    with session_scope() as session:
        raw = session.get(PlaudFile, file_id).local_transcript
        session.add(TranscriptRevision(
            file_id=file_id, base_transcript_id=raw.id, revision=1, kind="user_edit",
            text="Saved human correction",
            segments=[{"start": 0, "end": 1, "text": "Saved human correction"}],
        ))
    with pytest.raises(RuntimeError, match="synthetic worker disconnected"):
        # The second invocation fails under a different resolved model.
        with session_scope() as session:
            profile = session.scalar(select(ExecutionProfile).where(ExecutionProfile.is_system_default))
            stage = next(item for item in profile.stage_selections if item.stage == "transcribe")
            stage.model_entry.model_key = model_b
        pipeline.process_file(file_id, settings, force=True)
    pipeline.process_file(file_id, settings)  # A general Resume reuses the saved result.
    if scenario in {"queued", "published", "conversion"}:
        settings.pipeline.retry_max_attempts = 0
        settings.pipeline.retry_exhausted_interval_seconds = 0

    page = client.get(f"{path}?tab=transcript").text
    assert "Transcription failed" in page
    assert "Saved human correction" in client.get(f"{path}/transcript-page").text
    assert model_a in page and model_b in page
    assert f"raw from {model_a}" in client.get(f"{path}/transcript-page?source=local&view=raw").text
    selection = re.search(r'name="selection" value="([a-f0-9]+)"', page)[1]

    class DeferredWorker:
        def __init__(self, *, target, args, kwargs, daemon):
            self.work = (target, args, kwargs)

        def start(self):
            started.append(self.work)

    started = []
    monkeypatch.setattr(api, "tracked_thread", DeferredWorker)
    monkeypatch.setattr("localplaud.poller.poll.current_daemon_owner", lambda: "retry-owner")
    if scenario == "historical":
        from localplaud.db.models import StageStatus

        with session_scope() as session:
            legacy = session.scalar(select(StageAttempt).where(
                StageAttempt.file_id == file_id, StageAttempt.stage == StageName.transcribe,
                StageAttempt.attempt == 2,
            ))
            legacy.status = StageStatus.running
            legacy.model = "historical-model"
        assert "Transcription interrupted" in client.get(retry_path).text
    assert client.post(retry_path, data={"selection": "stale"}).status_code == 409
    assert not started
    assert client.post(retry_path, data={"selection": selection}).status_code == 202
    assert client.post(retry_path, data={"selection": selection}).status_code == 409
    assert len(started) == 1
    during = client.get(retry_path).text
    assert 'data-active="true"' in during and "Retry transcription" not in during
    assert "Transcription completed" not in during
    assert "Transcription retry queued" in during and model_b in during
    assert "historical-model" not in during
    if scenario == "historical":
        # An older standalone lease can match an attempt but lack process
        # identity. It must neither be reclaimed nor be described as live.
        import hashlib
        from uuid import uuid4

        with session_scope() as session:
            recording = session.get(PlaudFile, file_id)
            claim = recording.processing_token
            intent = recording.transcription_retry
            old_token = uuid4().hex
            recording.processing_token = old_token
            recording.transcription_retry = {
                **intent, "attempt": 2, "attempt_claim": hashlib.sha256(old_token.encode()).hexdigest(),
            }
        unverified = client.get(retry_path).text
        assert "Worker status unverified" in unverified
        assert 'data-active="false"' in unverified and 'data-poll="true"' in unverified
        assert "Resume accepted retry" not in unverified and "Transcription in progress" not in unverified
        with session_scope() as session:
            recording = session.get(PlaudFile, file_id)
            recording.processing_token = claim
            recording.transcription_retry = intent
    target, args, kwargs = started[0]
    if scenario in {"conversion", "backoff"}:
        def unavailable(*args, **kwargs):
            raise RuntimeError("Synthetic converter unavailable")

        with monkeypatch.context() as convert_patch:
            convert_patch.setattr(pipeline.convert, "to_wav", unavailable)
            convert_patch.setattr(settings.pipeline, "convert", True)
            with pytest.raises(RuntimeError, match="Synthetic converter unavailable"):
                target(*args, **kwargs)
        failed = client.get(retry_path).text
        assert "Synthetic converter unavailable" in failed
        assert "Open saved raw transcript" in failed and "Open corrected transcript" in failed
        assert pipeline.process_pending(settings, explicit_transcription_only=True) == 0
        if scenario == "backoff":
            from datetime import UTC, datetime, timedelta

            assert "Preparation failed. The accepted retry is saved." in failed
            assert "Resume accepted retry" in failed
            monkeypatch.setattr(api.app.state, "managed_daemon", True, raising=False)
            failed = client.get(retry_path).text
            assert "Preparation failed. Another attempt is scheduled." in failed
            assert 'data-active="false"' in failed and 'data-poll="true"' in failed
            assert "Retry transcription" not in failed
            with session_scope() as session:
                recording = session.get(PlaudFile, file_id)
                assert recording.pipeline_retry_count == 1
                assert recording.pipeline_next_retry_at is not None
                recording.pipeline_next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
            assert pipeline.process_pending(settings, explicit_transcription_only=True) == 1
        else:
            assert "Retry stopped before speech recognition" in failed
            assert 'data-active="false"' in failed and "Start new transcription retry" in failed
            with session_scope() as session:
                recording = session.get(PlaudFile, file_id)
                retry_id = recording.transcription_retry["id"]
                profile = session.scalar(select(ExecutionProfile).where(ExecutionProfile.is_system_default))
                stage = next(item for item in profile.stage_selections if item.stage == "transcribe")
                stage.model_entry.model_key = "current-model"
            page = client.get(f"{path}?tab=transcript").text
            assert "Resume with the active AI profile" not in page
            assert f"Continue with the accepted model</strong> mlx-whisper · {model_b}" in page
            assert "Retry with</strong> mlx-whisper · current-model" in page
            assert client.post(f"{path}/reprocess?retry_id=incorrect").status_code == 409
            assert len(started) == 1
            assert "Synthetic converter unavailable" in client.get(retry_path).text
            assert client.post(f"{path}/reprocess?retry_id={retry_id}").is_success
            target, args, kwargs = started[-1]

    if scenario == "published":
        class Shutdown(BaseException):
            pass

        def before_followup(*args, **kwargs):
            raise Shutdown()

        with monkeypatch.context() as restart_patch:
            restart_patch.setattr(pipeline, "_ensure_generated_title", before_followup)
            with pytest.raises(Shutdown):
                target(*args, **kwargs)
        with session_scope() as session:
            recording = session.get(PlaudFile, file_id)
            assert recording.transcription_retry["asr_published"]
            assert recording.local_transcript.model == model_b
        assert "Transcription completed" in client.get(retry_path).text

    if scenario in {"queued", "published"}:
        assert reset_inflight(force=True, previous_owner="retry-owner") == 1
        if scenario == "queued":
            assert "Transcription retry queued" in client.get(retry_path).text
        with session_scope() as session:
            profile = session.scalar(select(ExecutionProfile).where(ExecutionProfile.is_system_default))
            stage = next(item for item in profile.stage_selections if item.stage == "transcribe")
            stage.model_entry.model_key = "different-active-model"
        settings.pipeline.auto_process_untranscribed_only = True
        settings.pipeline.untranscribed_only_retry_hours = 0
        assert pipeline.process_pending(settings, explicit_transcription_only=True) == 1
    elif scenario != "backoff":
        with session_scope() as session:
            accepted_id = session.get(PlaudFile, file_id).transcription_retry["id"]
        target(*args, **kwargs)
        if scenario == "stale":
            with pytest.raises(pipeline.PipelineAlreadyRunning, match="retry .* changed"):
                pipeline.process_file(file_id, settings, expected_retry_id=accepted_id)
    assert calls == [model_a, model_b, model_b]

    attempts = select(StageAttempt).where(
        StageAttempt.file_id == file_id, StageAttempt.stage == StageName.transcribe
    ).order_by(StageAttempt.attempt)
    with session_scope() as session:
        assert [(row.model, row.status.value) for row in session.scalars(attempts)] == [
            (model_a, "completed"),
            (("historical-model", "running") if scenario == "historical" else (model_b, "failed")),
            (model_b, "completed"),
        ]
        recording = session.get(PlaudFile, file_id)
        assert recording.local_transcript.model == model_b
        assert recording.status.value == "done"
        assert recording.transcription_retry is None
        assert audio.read_bytes() == b"RIFF"
    final = client.get(retry_path).text
    assert "Transcription completed" in final and model_b in final
    assert "Open latest raw transcript" in final
    assert "Saved human correction" in client.get(f"{path}/transcript-page?source=local&view=corrected").text
    assert f"raw from {model_b}" in client.get(f"{path}/transcript-page?source=local&view=raw").text
