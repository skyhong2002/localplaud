"""Serial, resumable operator-requested recovery, run inside this process.

Each recovery takes the same durable claim and runs the same pipeline entry
point as the Web App's Resume or Generate notes (``worker.recovery``), so no
web credential is involved. It never takes a recording another process holds,
never starts while maintenance is paused, and yields to new downloads.

This never changes providers, quota floors, artifact contents, or completion flags.
The private manifest limits recovery to the explicitly selected recordings.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from .config import get_settings
from .db.models import FileStatus, PlaudFile
from .db.session import session_scope
from .llm.ai_gateway import AiGatewayLLM
from .providers.service import resolve_recording_profile
from .worker.pipeline import _settings_for_stage, new_recordings_waiting, processing_claim_active

SPEECH_STAGES = {"convert", "transcribe", "align", "diarize"}


def in_recording_workspace(function):
    """Run ``function(file_id, ...)`` inside the recording's own workspace.

    With accounts enabled each recording belongs to one account's workspace;
    the runner is not bound to any, so it adopts each recording's in turn.
    """
    import functools

    @functools.wraps(function)
    def wrapper(file_id, *args, **kwargs):
        from .db.tenancy import system_scope, workspace_of_file, workspace_scope

        with system_scope(), session_scope() as session:
            owner = workspace_of_file(session, file_id)
        if owner is None:
            return function(file_id, *args, **kwargs)
        with workspace_scope(owner):
            return function(file_id, *args, **kwargs)

    return wrapper


def needs_model_upgrade(item: dict, state: dict) -> bool:
    """An explicit migration must not silently reuse the previous ASR model."""
    return bool(
        item.get("target_asr_model")
        and state.get("transcribe_model")
        and state["transcribe_model"] != item["target_asr_model"]
    )


def recovery_action(
    item: dict, state: dict, text_available: bool, *, max_attempts: int = 3
) -> str:
    if state.get("missing") or state.get("trash"):
        return "skipped"
    if state["active"]:
        return "running"
    if (
        state["status"] == "done"
        and not state.get("derived_stale")
        and not needs_model_upgrade(item, state)
    ):
        return "completed"
    if item.get("attempts", 0) >= max_attempts:
        return "needs_attention"
    # One acoustic recovery is useful even while the text provider is paused.
    # Do not repeatedly run the same speech failure while waiting for quota.
    speech_failed = needs_model_upgrade(item, state) or any(
        name in SPEECH_STAGES and status in {"failed", "degraded", "pending"}
        for name, status in state["stages"].items()
    )
    if not text_available and not (speech_failed and not item.get("speech_attempted")):
        return "waiting_for_provider"
    return "resume"


def save_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    temp.replace(path)


def recovery_kind(item: dict, state: dict) -> str:
    """Which Web App action this recovery is: forced reprocess, notes, or Resume."""
    if needs_model_upgrade(item, state):
        return "reprocess-force"
    stages = state["stages"]
    if (
        state.get("has_local_transcript")
        and stages.get("transcribe") == "completed"
        and all(stages.get(stage, "skipped") in {"completed", "skipped"} for stage in SPEECH_STAGES)
    ):
        return "generate-notes"
    return "reprocess"


@in_recording_workspace
def run_recovery(file_id: str, kind: str) -> None:
    """Claim and run one recovery to completion in this process.

    Raises ``MaintenancePaused`` before claiming while maintenance is paused,
    and ``RecoveryRefused`` when the recording cannot be claimed right now.
    """
    from .maintenance import MaintenancePaused, get_gate, registered_runner
    from .worker.pipeline import process_derived_artifacts, process_file
    from .worker.recovery import claim_notes_regeneration, claim_reprocess

    # Admission follows the service's rules: refused while paused, and work
    # already admitted finishes if maintenance begins meanwhile. Registration
    # makes `maintenance status` wait for this process until the recovery ends.
    gate = get_gate()
    with registered_runner(gate.path, file_id) as registration, gate.activity():
        claim = None
        try:
            if kind == "generate-notes":
                claim = claim_notes_regeneration(file_id)
            else:
                claim = claim_reprocess(file_id)
            # If this process dies, the daemon releases exactly this claim.
            try:
                registration.record_claim(claim.token)
            except (OSError, ValueError) as exc:
                claim.release()
                raise MaintenancePaused(f"could not record the recovery claim: {exc}") from exc
            if kind == "generate-notes":
                process_derived_artifacts(file_id, claim_token=claim.token)
            else:
                process_file(file_id, force=kind == "reprocess-force", claim_token=claim.token)
            registration.claim_closed()  # the pipeline released its claim
        except (SystemExit, KeyboardInterrupt):
            # Stopped at any point after claiming: release the claim if it is
            # still ours, close interrupted stages and requeue the recording.
            if claim is not None:
                _close_interrupted(file_id, claim.token)
                registration.claim_closed()
            raise
        except BaseException:
            # Every other path has released the claim (the pipeline, or the
            # claim functions on a refusal or start failure).
            registration.claim_closed()
            raise


def _close_interrupted(file_id: str, token: str) -> None:
    import hashlib

    from .db.tenancy import system_scope
    from .poller.poll import close_runner_claim

    with system_scope():
        # Still holding it (stopped before the pipeline ran or released it).
        close_runner_claim(file_id, claim_sha256=hashlib.sha256(token.encode()).hexdigest())
        # Already released by the pipeline on its way out, still marked processing.
        close_runner_claim(file_id)


def check_service_user(settings) -> None:
    """Refuse to run as another user than the one owning the database.

    Files the pipeline writes (audio, exports, the SQLite WAL) must stay owned
    by the service account; running this as root would break the service.
    """
    from sqlalchemy.engine import make_url

    url = make_url(settings.store.database_url)
    if url.get_backend_name() == "sqlite" and url.database:
        owned = Path(url.database)
        if not owned.exists():
            # A relative path from the wrong directory would create an empty database.
            raise SystemExit(
                f"database {owned} not found; run from the deployment working directory"
            )
    else:
        # Pipeline output lands in the download directory; its owner is the service.
        owned = Path(settings.poller.download_dir)
        if not owned.exists():
            raise SystemExit(f"download directory {owned} not found")
    if owned.stat().st_uid != os.geteuid():
        raise SystemExit(
            f"run this as the user that owns {owned} (the localplaud service user)"
        )


@in_recording_workspace
def recording_state(file_id: str) -> dict:
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            return {"missing": True}
        return {
            "status": str(row.status),
            "active": processing_claim_active(row),
            "trash": row.is_trash,
            "has_local_transcript": row.local_transcript is not None,
            "stages": {str(run.stage): str(run.status) for run in row.stage_runs},
            # Speaker regrouping or a transcript edit can leave a finished
            # recording with out-of-date notes that need regeneration.
            "derived_stale": any(
                bool((run.detail or {}).get("stale"))
                and str(run.status) not in {"completed", "skipped"}
                for run in row.stage_runs
            ),
            "transcribe_model": next(
                (
                    t.model
                    for t in sorted(row.transcripts, key=lambda t: t.id, reverse=True)
                    if t.source == "local"
                ),
                None,
            ),
        }


@in_recording_workspace
def text_provider_health(file_id: str, cache: dict) -> tuple[bool, str]:
    settings = get_settings()
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        snapshot = resolve_recording_profile(
            session,
            file_id,
            template_key=row.note_template_key or settings.pipeline.summary_template,
        ).to_dict()
    for stage in ("correct", "summarize", "mind_map"):
        selected = _settings_for_stage(settings, snapshot, stage).llm
        if selected.provider == "ai-gateway":
            # The gateway spends a subscription; check its reserve before queueing.
            key = selected.ai_gateway.model_dump_json()
            provider = AiGatewayLLM(selected.ai_gateway)
        else:
            continue
        cached = cache.get(key)
        if cached is None or time.monotonic() - cached[0] > 60:
            cache[key] = (time.monotonic(), provider.health())
        healthy, detail = cache[key][1]
        if not healthy:
            return False, detail
    return True, "Configured text providers may run"


@in_recording_workspace
def profile_matches(file_id: str, required: dict) -> bool:
    with session_scope() as session:
        selected = resolve_recording_profile(session, file_id).to_dict()["stages"]
    return all(
        all(selected.get(stage, {}).get(key) == value for key, value in choice.items())
        for stage, choice in required.items()
    )


def priority_work_pending(settings) -> bool:
    """Maintenance yields to new downloads and work already using the pipeline."""
    with session_scope() as session:
        now = datetime.now(UTC)
        if new_recordings_waiting(session, settings, now):
            return True
        return any(
            processing_claim_active(row, now=now)
            for row in session.scalars(
                select(PlaudFile).where(PlaudFile.status == FileStatus.processing)
            )
        )


@contextlib.contextmanager
def _exit_on_termination():
    """Turn SIGTERM/SIGHUP into a normal exit so the claim is released on the way out."""

    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    previous = {
        signum: signal.signal(signum, stop) for signum in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def run_repair_queue(path: Path, *, dry_run: bool = False, max_attempts: int = 3) -> None:
    import fcntl

    from .maintenance import MaintenancePaused
    from .worker.recovery import RecoveryRefused

    settings = get_settings()
    check_service_user(settings)
    manifest = json.loads(path.read_text())
    cache: dict = {}
    if dry_run:
        # Report what would run, without claiming, running, or saving anything.
        for item in manifest["recordings"]:
            if item.get("outcome") in {"completed", "skipped", "needs_attention"}:
                print(json.dumps({"id": item["id"], "outcome": item["outcome"]}))
                continue
            state = recording_state(item["id"])
            try:
                healthy, reason = text_provider_health(item["id"], cache)
            except Exception as exc:  # noqa: BLE001 - report, do not act
                healthy, reason = False, type(exc).__name__
            if state.get("missing"):
                healthy = True
            action = recovery_action(item, state, healthy, max_attempts=max_attempts)
            print(json.dumps({
                "id": item["id"],
                "action": action,
                "would_run": recovery_kind(item, state) if action == "resume" else None,
                "provider_status": reason,
                "stages": state.get("stages"),
            }, ensure_ascii=False))
        return
    lock_path = path.with_suffix(".lock")
    with lock_path.open("w") as lock, _exit_on_termination():
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        from .db.tenancy import system_scope
        from .poller.poll import recover_dead_runner_claims

        # A previous runner killed mid-recovery leaves its claim behind.
        with system_scope():
            recover_dead_runner_claims()
        while True:
            running = False
            pending = False
            ran = False
            for item in manifest["recordings"]:
                if item.get("outcome") in {"completed", "skipped", "needs_attention"}:
                    continue
                state = recording_state(item["id"])
                item["observed"] = state
                if (
                    state.get("missing")
                    or state.get("trash")
                    or state.get("active")
                    or (state.get("status") == "done" and not state.get("derived_stale"))
                ):
                    healthy, reason = True, ""
                else:
                    try:
                        healthy, reason = text_provider_health(item["id"], cache)
                    except Exception as exc:
                        healthy, reason = False, type(exc).__name__
                action = recovery_action(item, state, healthy, max_attempts=max_attempts)
                item["outcome"] = action
                item["provider_status"] = reason
                if action == "running":
                    # Another process holds this recording; wait for it to finish.
                    item["speech_attempted"] = True
                    running = True
                    break
                if action == "waiting_for_provider":
                    pending = True
                    continue
                if action != "resume":
                    continue
                if priority_work_pending(settings):
                    item["outcome"] = "waiting_for_priority_work"
                    pending = True
                    break
                required = manifest.get("required_stages")
                if required and not profile_matches(item["id"], required):
                    item["outcome"] = "needs_attention"
                    item["provider_status"] = "Selected profile changed; recovery not submitted"
                    continue
                # Persist intent before running. If this process dies, the daemon
                # (or the next runner) releases its recorded claim for retry.
                item["attempts"] = item.get("attempts", 0) + 1
                item["speech_attempted"] = True
                item["outcome"] = "running"
                kind = recovery_kind(item, state)
                item["last_action"] = kind
                save_manifest(path, manifest)
                try:
                    run_recovery(item["id"], kind)
                    item.pop("last_error", None)
                    ran = True
                except MaintenancePaused:
                    item["attempts"] -= 1
                    item["outcome"] = "waiting_for_maintenance"
                    pending = True
                except RecoveryRefused as exc:
                    item["last_error"] = str(exc)[:300]
                    if exc.status_code == 409 and not exc.hard:
                        # Busy capacity or a concurrent claim: not a spent attempt.
                        item["attempts"] -= 1
                        item["outcome"] = "waiting_for_capacity"
                        pending = True
                    else:
                        item["outcome"] = "retry_pending"
                        running = True
                except Exception as exc:  # noqa: BLE001 - the stage rows hold the details
                    item["last_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
                    item["outcome"] = "retry_pending"
                    # Pause before looking again rather than rerunning at once.
                    running = True
                break
            manifest["updated_at"] = time.time()
            manifest["counts"] = {
                name: sum(item.get("outcome") == name for item in manifest["recordings"])
                for name in {item.get("outcome", "pending") for item in manifest["recordings"]}
            }
            save_manifest(path, manifest)
            if ran:
                continue
            if not running and not pending:
                return
            time.sleep(10 if running else 60)
