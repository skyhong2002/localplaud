"""Claim a recording for recovery, as the Web App's Resume and Generate notes do.

The Web App and the operator repair runner share these functions, so a repair
from the command line takes exactly the same durable claim, retry reset and
stale-artifact marking as the button. Each function only reserves the work and
returns its claim; the caller then runs the matching pipeline entry point
(``process_file`` or ``process_derived_artifacts``) with that claim token, in a
background thread for the Web App or synchronously for the runner.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from ..db.models import FileStatus, PlaudFile, StageName, StageRun, StageStatus
from ..db.session import session_scope

DERIVED_REGENERATION_STAGES = (
    StageName.summarize,
    StageName.mind_map,
    StageName.outline,
    StageName.index,
)


class RecoveryRefused(RuntimeError):
    """This recording cannot be recovered this way right now; nothing changed.

    ``status_code`` is the HTTP status the Web App answers with. ``hard`` marks
    a refusal the Web App reports as an HTTP error rather than an inline notice.
    """

    def __init__(self, message: str, *, status_code: int = 409, hard: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.hard = hard


class RecoveryStartFailed(RuntimeError):
    """Preparing a claimed recovery failed; the claim was released again."""


@dataclass(frozen=True)
class RecoveryClaim:
    """A reserved recovery: run it with ``token`` or release it with the rest."""

    file_id: str
    token: str
    previous_status: FileStatus | None
    previous_error: str | None

    def release(self) -> None:
        """Give the claim back and restore the recording's previous status."""
        from .pipeline import release_processing_claim

        release_processing_claim(
            self.file_id, self.token, status=self.previous_status, error=self.previous_error
        )


def mark_derived_stale(session, file_id: str, stages: tuple[StageName, ...]) -> None:
    """Preserve derived rows but make stale artifacts ineligible for reuse/UI."""
    if StageName.summarize in stages:
        from .knowledge_index import invalidate_generated_documents

        invalidate_generated_documents(session, file_id)
    stale_generation = secrets.token_hex(16)
    for stage in stages:
        run = session.scalar(
            select(StageRun).where(StageRun.file_id == file_id, StageRun.stage == stage)
        )
        if run is None:
            run = StageRun(file_id=file_id, stage=stage, attempts=0, detail={})
            session.add(run)
        run.status = StageStatus.pending
        run.error = None
        run.completed_at = None
        run.detail = dict(run.detail or {}) | {
            "stale": True,
            "stale_generation": stale_generation,
        }


def _claim(
    file_id: str, *, require_audio: bool, mark_processing: bool = True, token: str | None = None
) -> str:
    """Take the durable processing lease; the daemon's owner applies when present."""
    from ..poller.poll import current_daemon_owner
    from .claims import processing_owner
    from .pipeline import PipelineAlreadyRunning, PipelineCapacityBusy, claim_processing_work

    try:
        with processing_owner(current_daemon_owner()):
            return claim_processing_work(
                file_id, require_audio=require_audio, mark_processing=mark_processing, token=token
            )
    except PipelineCapacityBusy as exc:
        raise RecoveryRefused(str(exc)) from exc
    except (PipelineAlreadyRunning, FileNotFoundError) as exc:
        raise RecoveryRefused("already processing") from exc


def claim_reprocess(
    file_id: str, *, retry_id: str | None = None, token: str | None = None
) -> RecoveryClaim:
    """Reserve a full pipeline resume (the Resume button).

    ``retry_id`` continues one accepted transcription retry instead of starting
    a new run. Missing local audio is first restored from Plaud (read-only).
    ``token`` claims with a caller-chosen token (see ``_claim_processing``).
    """
    from ..imports import ensure_plaud_audio
    from .claims import processing_claim
    from .pipeline import _assert_processing_claim_in_session, reset_pipeline_retry

    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            raise RecoveryRefused("recording not found", status_code=404)
        if retry_id is not None:
            if row.is_trash:
                raise RecoveryRefused("Recording not found.", status_code=404, hard=True)
            if (row.transcription_retry or {}).get("id") != retry_id:
                raise RecoveryRefused(
                    "The accepted retry changed. Review its latest status.", hard=True
                )
        if row.transcription_retry and row.processing_token:
            # A dead owner changes what the Web App reports. Only managed
            # recovery can clear a previous owner's lease for this retry.
            raise RecoveryRefused(
                "This recording still has a processing lease. Check its latest status.",
                hard=True,
            )
        previous_status, previous_error = row.status, row.error
        has_audio = bool(row.audio_path and Path(row.audio_path).exists())
    if not has_audio:
        try:
            ensure_plaud_audio(file_id)
        except Exception as exc:  # noqa: BLE001 - provider errors are operator-actionable
            raise RecoveryRefused(
                f"could not restore Plaud audio: {exc}", status_code=502
            ) from exc
    token = _claim(file_id, require_audio=True, mark_processing=retry_id is None, token=token)
    claim = RecoveryClaim(
        file_id, token, previous_status if retry_id is None else None, previous_error
    )
    try:
        with processing_claim(file_id, token), session_scope() as session:
            row = _assert_processing_claim_in_session(session, file_id)
            changed = retry_id is not None and (row.transcription_retry or {}).get("id") != retry_id
            if not changed:
                reset_pipeline_retry(row)
    except Exception as exc:
        claim.release()
        raise RecoveryStartFailed(str(exc)) from exc
    except BaseException:
        claim.release()
        raise
    if changed:
        from .pipeline import release_processing_claim

        release_processing_claim(file_id, token)
        raise RecoveryRefused("The accepted retry changed. Review its latest status.", hard=True)
    return claim


def claim_notes_regeneration(file_id: str, *, token: str | None = None) -> RecoveryClaim:
    """Reserve notes, mind map, outline and index regeneration (Generate notes).

    Completed speech stages are kept; the derived stages are marked stale so
    they are generated again from the canonical local transcript.
    """
    from .claims import processing_claim
    from .pipeline import _assert_processing_claim_in_session, reset_pipeline_retry

    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            raise RecoveryRefused("recording not found", status_code=404)
        if row.local_transcript is None:
            raise RecoveryRefused("a local transcript is required first")
        previous_status, previous_error = row.status, row.error
    token = _claim(file_id, require_audio=False, token=token)
    claim = RecoveryClaim(file_id, token, previous_status, previous_error)
    try:
        transcript_missing = False
        with processing_claim(file_id, token), session_scope() as session:
            row = _assert_processing_claim_in_session(session, file_id)
            if row.local_transcript is None:
                transcript_missing = True
            else:
                mark_derived_stale(session, file_id, DERIVED_REGENERATION_STAGES)
                for run in row.stage_runs:
                    if run.stage in DERIVED_REGENERATION_STAGES:
                        detail = dict(run.detail or {}) | {
                            "reason": "user requested regeneration",
                            "derived_only": True,
                        }
                        # A full regeneration supersedes any narrower pending rebuild.
                        detail.pop("mind_map_only", None)
                        run.detail = detail
                reset_pipeline_retry(row)
    except Exception as exc:
        claim.release()
        raise RecoveryStartFailed(str(exc)) from exc
    except BaseException:
        claim.release()
        raise
    if transcript_missing:
        claim.release()
        raise RecoveryRefused("a local transcript is required first")
    return claim
