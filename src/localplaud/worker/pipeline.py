"""The worker pipeline — turn a downloaded recording into a knowledge entry.

Stages (each gated by config in ``pipeline``):
    convert -> transcribe -> diarize -> summarize -> mind_map -> index

State lives on the ``PlaudFile`` row; derived artifacts become ``Transcript``,
``Summary`` and ``Chunk`` rows. Stages are resumable: a file is only marked
``done`` when the enabled stages have all produced their artifacts.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import heapq
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import defaultload, load_only, selectinload

from ..asr.base import Segment, Transcript, Word
from ..config import Settings, VadConfig, get_settings
from ..db.models import (
    Chunk,
    FileStatus,
    PlaudFile,
    StageAttempt,
    StageName,
    StageRun,
    StageStatus,
    TranscriptRevision,
)
from ..db.models import Summary as SummaryRow
from ..db.models import Transcript as TranscriptRow
from ..db.session import session_scope
from ..db.tenancy import scoped_to_file
from ..llm.base import (
    build_llm,
    capture_provider_retries,
    capture_resolved_models,
    provider_retry_summary,
)
from ..note_speakers import SPEAKER_ATTRIBUTION_PROMPT_VERSION, anonymous_summary_content
from ..providers.fallback import candidate_snapshots, is_retryable_fallback_error
from ..providers.service import lock_library_profile_resolution, resolve_recording_profile
from ..providers.usage import (
    enforce_cost_ceiling,
    estimate_cost,
    finalize_provider_cost_reservations,
    lock_cost_budget,
    normalize_usage,
    pricing_for_stage,
    process_peak_memory_mb,
    provider_cost_reservation_total,
    reserve_provider_cost,
)
from ..remote.client import RemoteWorkerClient, RemoteWorkerError
from ..remote.protocol import InputReference, JobStage, JobSubmitRequest
from ..store.files import wav_path
from ..store.speakers import (
    capture_speaker_evidence,
    reconcile_speaker_labels,
    speaker_keys_from_segments,
    sync_speakers,
)
from . import align, convert, index, mindmap, polish, summarize, summary_templates, transcribe
from . import outline as outline_stage
from .claims import (
    current_processing_claim,
    current_processing_owner,
    new_processing_token,
    processing_claim,
    processing_owner,
    standalone_retry_owner,
)
from .diarize import DiarizationUnavailable, diarize, group_speaker_segments

log = logging.getLogger(__name__)
_PROFILE_SNAPSHOT: ContextVar[dict | None] = ContextVar("resolved_profile_snapshot", default=None)
_PROCESSING_LEASE = timedelta(hours=24)
_STALE_GENERATION_UNSET = object()
_GENERIC_GENERATED_TITLES = frozenset(
    {
        "autopilot",
        "autopilot 模板",
        "action items",
        "consolidated coverage notes",
        "content summary",
        "coverage notes summary",
        "coverage notes",
        "coverage notes consolidation",
        "generated title",
        "intelligent summary",
        "mind map",
        "mindmap",
        "key points",
        "tips",
        "no title",
        "recording",
        "recording summary",
        "audio summary",
        "audio recording summary",
        "conversation summary",
        "event summary",
        "interview summary",
        "lecture summary",
        "meeting summary",
        "summary",
        "summary of recording",
        "transcript",
        "transcript overview",
        "transcript summary",
        "untitled",
        "完整逐字稿",
        "完整轉錄（供外部使用）",
        "心智圖",
        "摘要",
        "內容摘要",
        "錄音內容摘要",
        "錄音摘要",
        "對話摘要",
        "會議摘要",
        "課程摘要",
        "訪談摘要",
        "活動摘要",
        "總結",
        "智能總結",
        "意圖分析",
        "採訪",
        "關鍵數據",
        "深度詳盡的演講細節、引言與概念",
        "會議要點",
        "會議紀要",
        "會議內容回顧",
        "會議與討論",
        "會議記錄轉為完整敘述紀錄",
        "會談內容",
        "會談內容概述",
        "研究訪談",
        "研究發表會摘要",
        "研究發表會重點摘要",
        "研究分享摘要",
        "研究會議摘要",
        "論文場次摘要",
        "重點摘要",
        "覆蓋重點",
        "全場景自適應",
        "全場景適應",
        "自動結構",
        "自動化結構",
        "自動化總結結構",
        "自動總結結構",
        "自適應結構",
        "課程內容",
        "論壇討論",
        "技術與非技術對話",
        "討論與建議",
        "討論摘要",
        "讨论摘要",
        "討論內容摘要",
        "讨论内容摘要",
        "附加信息",
        "其他對話片段",
        "進一步對話片段",
        "未命名",
        "無標題",
        "這段",
        "逐字稿",
        "逐字稿摘要",
        "逐字稿內容摘要",
        "逐字稿概覽",
        "逐字稿内容概览",
        "逐字稿內容概覽",
        "逐字稿總結",
        "轉錄摘要",
        "转录摘要",
        "轉錄內容摘要",
        "转录内容摘要",
        "轉錄內容概覽",
        "转录内容概览",
        "轉錄內容品質異常",
        "轉錄內容質量異常",
        "转录内容质量异常",
        "轉錄品質異常",
        "逐字稿內容品質異常",
        "轉錄內容無法可靠總結",
        "转录内容无法可靠总结",
        "transcript content quality issue",
        "transcript cannot be reliably summarized",
        "錄音",
    }
)


class PipelineAlreadyRunning(RuntimeError):
    pass


class PipelineCapacityBusy(PipelineAlreadyRunning):
    """No shared recording slot is available; no claim or artifacts changed."""


def _admit_processing(session, file_id: str, now: datetime) -> None:
    """Serialize count-and-claim across processes and all workspaces.

    Use the same library-first lock order as profile resolution. SQLite's
    no-op DML acquires its write lock before any reads; PostgreSQL's exclusive
    library advisory lock fences concurrent admissions. Only a Core aggregate is
    read across workspace boundaries; no foreign ORM objects enter this session.
    The host setting is authoritative, even for a daemon slot's Settings copy
    whose concurrency is deliberately reduced to one.
    """
    lock_cost_budget(session, None)
    # Raw table columns avoid the workspace ORM loader criteria without loading
    # any other workspace's recording into the identity map.
    files = PlaudFile.__table__
    active = session.scalar(
        select(func.count()).select_from(files).where(
            files.c.processing_token.is_not(None),
            files.c.processing_lease_until > now,
            files.c.id != file_id,
        )
    ) or 0
    if active >= max(1, get_settings().pipeline.concurrency):
        raise PipelineCapacityBusy("processing capacity is full; retry when a recording finishes")


def processing_claim_active(row: PlaudFile, *, now: datetime | None = None) -> bool:
    if not row.processing_token or row.processing_lease_until is None:
        return False
    lease = row.processing_lease_until
    if lease.tzinfo is None:
        lease = lease.replace(tzinfo=UTC)
    return lease > (now or datetime.now(UTC))


def _retry_snapshot_datetime(value: str | None) -> datetime | None:
    parsed = datetime.fromisoformat(value) if value else None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _claim_processing(
    file_id: str,
    *,
    require_audio: bool = True,
    retry_scope: StageName | None = None,
    mark_processing: bool = True,
    token: str | None = None,
) -> str:
    """Atomically claim one recording so UI and daemon work cannot overlap.

    ``token`` lets a caller that must record its claim before taking it (the
    operator repair runner) choose the token; otherwise a fresh one is made.
    """
    token = token or new_processing_token()
    now = datetime.now(UTC)
    with session_scope() as session:
        _admit_processing(session, file_id, now)
        row = session.get(PlaudFile, file_id)
        if row is None:
            raise ValueError(f"unknown file {file_id}")
        if require_audio and (not row.audio_path or not Path(row.audio_path).exists()):
            raise FileNotFoundError(f"audio missing for {file_id}: {row.audio_path}")
        claim_values = {
            "processing_token": token,
            "processing_lease_until": now + _PROCESSING_LEASE,
        }
        if row.transcription_retry is not None:
            retry = {**row.transcription_retry}
            retry.pop("standalone_owner", None)
            owner = standalone_retry_owner(token)
            if owner is not None:
                retry["standalone_owner"] = owner
            claim_values["transcription_retry"] = retry
        if mark_processing:
            claim_values |= {"status": FileStatus.processing, "error": None}
        claimed = session.execute(
            update(PlaudFile)
            .where(
                PlaudFile.id == file_id,
                *([PlaudFile.audio_path.is_not(None)] if require_audio else []),
                or_(
                    PlaudFile.processing_token.is_(None),
                    PlaudFile.processing_lease_until.is_(None),
                    PlaudFile.processing_lease_until <= now,
                ),
            )
            .values(**claim_values)
            .execution_options(synchronize_session=False)
        ).rowcount
        if claimed != 1:
            raise PipelineAlreadyRunning(f"recording {file_id} is already processing")
        if retry_scope == StageName.mind_map:
            run = session.scalar(
                select(StageRun).where(
                    StageRun.file_id == file_id, StageRun.stage == StageName.mind_map
                )
            )
            if run is None:
                run = StageRun(file_id=file_id, stage=StageName.mind_map, attempts=0, detail={})
                session.add(run)
    return token


def _assert_processing_claim(file_id: str, token: str) -> None:
    """Check the lease with a read-only query between write transactions."""
    active = current_processing_claim()
    if active is not None and active.file_id != file_id:
        raise PipelineAlreadyRunning(
            f"processing claim for {active.file_id} cannot check recording {file_id}"
        )
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            raise ValueError(f"unknown file {file_id}")
        if row.processing_token != token or not processing_claim_active(row):
            raise PipelineAlreadyRunning(f"processing claim for {file_id} is no longer active")


def _assert_processing_claim_in_session(
    session,
    file_id: str,
    *,
    token: str | None = None,
    renew: bool = False,
) -> PlaudFile:
    """Lock and verify the active claim before any durable pipeline write."""
    # Preserve library-first lock order against global profile/membership
    # mutations before taking this recording's row lock.
    lock_library_profile_resolution(session)
    active = current_processing_claim()
    expected_token = token or (active.token if active is not None else None)
    if active is not None and active.file_id != file_id:
        raise PipelineAlreadyRunning(
            f"processing claim for {active.file_id} cannot write recording {file_id}"
        )
    now = datetime.now(UTC)
    if session.get_bind().dialect.name == "sqlite":
        predicates = [PlaudFile.id == file_id]
        if expected_token is not None:
            predicates.extend(
                [
                    PlaudFile.processing_token == expected_token,
                    PlaudFile.processing_lease_until.is_not(None),
                    PlaudFile.processing_lease_until > now,
                ]
            )
        locked = session.execute(
            update(PlaudFile)
            .where(*predicates)
            .values(updated_at=PlaudFile.updated_at)
            .execution_options(synchronize_session=False)
        ).rowcount
        row = session.get(PlaudFile, file_id, populate_existing=True)
        if locked != 1 and row is not None and expected_token is not None:
            raise PipelineAlreadyRunning(f"processing claim for {file_id} is no longer active")
    else:
        row = session.scalar(select(PlaudFile).where(PlaudFile.id == file_id).with_for_update())
    if row is None:
        raise ValueError(f"unknown file {file_id}")
    if expected_token is None:
        return row
    if row.processing_token != expected_token or not processing_claim_active(row, now=now):
        raise PipelineAlreadyRunning(f"processing claim for {file_id} is no longer active")
    if renew:
        row.processing_lease_until = now + _PROCESSING_LEASE
    return row


def _renew_processing_claim(file_id: str) -> None:
    active = current_processing_claim()
    if active is None:
        return
    with session_scope() as session:
        _assert_processing_claim_in_session(session, file_id, renew=True)


def _release_processing(file_id: str, token: str) -> None:
    with session_scope() as session:
        session.execute(
            update(PlaudFile)
            .where(PlaudFile.id == file_id, PlaudFile.processing_token == token)
            .values(processing_token=None, processing_lease_until=None)
            .execution_options(synchronize_session=False)
        )


def _settings_for_stage(settings: Settings, snapshot: dict, stage: str) -> Settings:
    """Project one resolved stage selection onto an isolated Settings copy."""
    selected = snapshot.get("stages", {}).get(stage)
    if not selected:
        return settings.model_copy(deep=True)

    resolved = settings.model_copy(deep=True)
    family = {
        "transcribe": "asr",
        "diarize": "diarize",
        "summarize": "llm",
        "mind_map": "llm",
        "embed": "embeddings",
        "ask": "llm",
        "correct": "llm",
    }.get(stage)
    if family is None:
        return resolved

    family_config = getattr(resolved, family)
    provider = selected.get("provider_type") or str(selected["connection"]).split(":", 1)[-1]
    if provider == "ai-gateway" and stage not in {
        "correct",
        "summarize",
        "mind_map",
        "ask",
    }:
        raise ValueError(
            f"{provider} supports only correction, summaries, mind maps, and Ask; "
            f"it cannot run stage {stage}"
        )
    family_config.provider = provider
    provider_config = getattr(family_config, provider.replace("-", "_"), None)
    for key, value in selected.get("configuration", {}).items():
        target = (
            provider_config
            if provider_config is not None and hasattr(provider_config, key)
            else family_config
        )
        if hasattr(target, key):
            setattr(target, key, value)
    if provider_config is not None and hasattr(provider_config, "model"):
        provider_config.model = selected.get("model")
    elif hasattr(family_config, "model"):
        family_config.model = selected.get("model")

    for key, value in selected.get("options", {}).items():
        target = (
            provider_config
            if provider_config is not None and hasattr(provider_config, key)
            else family_config
        )
        if hasattr(target, key):
            setattr(target, key, value)

    secret_ref = selected.get("secret_ref")
    if secret_ref:
        if not str(secret_ref).startswith("env:"):
            raise ValueError("unsupported secret reference; expected env:VARIABLE")
        secret = os.environ.get(str(secret_ref).removeprefix("env:"))
        if not secret:
            raise ValueError(f"provider secret is unavailable: {secret_ref}")
        if provider_config is not None and hasattr(provider_config, "api_key"):
            provider_config.api_key = secret

    if provider_config is not None:
        validated_provider = type(provider_config).model_validate(
            provider_config.model_dump(warnings=False)
        )
        setattr(family_config, provider.replace("-", "_"), validated_provider)

    if stage == "transcribe":
        # Profile options come from JSON and may replace the typed VAD settings.
        family_config.vad = VadConfig.model_validate(family_config.vad)
        # Provider-name fallback is intentionally disabled. Only the validated,
        # ordered stage selections in Profile fallback_policy may change provider.
        family_config.fallback = []
    return resolved


def _remote_selection(snapshot: dict, stage: str) -> dict | None:
    selection = snapshot.get("stages", {}).get(stage)
    return selection if selection and selection.get("execution_target") == "remote_worker" else None


_SPEECH_OVERRIDE_KEYS = {
    "transcribe": ("language",),
    "diarize": ("num_speakers", "min_speakers", "max_speakers"),
}


def _requested_speech_overrides(snapshot: dict, stage: str) -> dict:
    """Per-recording Custom speech options present in a resolved stage selection."""
    if not any(
        (layer or {}).get("kind") == "recording_speech"
        for layer in snapshot.get("layer_provenance") or []
    ):
        return {}
    options = (snapshot.get("stages", {}).get(stage) or {}).get("options") or {}
    return {key: options[key] for key in _SPEECH_OVERRIDE_KEYS[stage] if key in options}


def _remote_speech_ack(snapshot: dict, stage: str, payload: dict) -> bool | None:
    """Whether a remote worker confirmed the Custom options; older workers cannot."""
    if not _requested_speech_overrides(snapshot, stage):
        return None
    return isinstance(payload.get("applied_speech_overrides"), dict)


def _speech_override_detail(snapshot: dict, stage: str, remote_ack: bool | None) -> dict:
    requested = _requested_speech_overrides(snapshot, stage)
    if not requested:
        return {}
    detail: dict = {"speech_overrides": requested}
    if remote_ack is False:
        # A pre-override remote worker ignores unknown options; say so instead
        # of claiming the Custom language/speaker count was honoured.
        detail["speech_overrides_unconfirmed"] = True
    return detail


def _remote_json_input(name: str, payload: dict) -> InputReference:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    return InputReference(
        name=name,
        media_type="application/json",
        kind="inline_json",
        value=payload,
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def _remote_audio_input(path: Path) -> InputReference:
    data = path.read_bytes()
    return InputReference(
        name="audio",
        media_type="audio/wav",
        kind="inline_base64",
        value=base64.b64encode(data).decode(),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def _transcript_payload(transcript: Transcript) -> dict:
    return {
        "segments": [asdict(segment) for segment in transcript.segments],
        "language": transcript.language,
        "duration": transcript.duration,
        "provider": transcript.provider,
        "model": transcript.model,
        "has_speakers": transcript.has_speakers,
    }


def _run_remote_stage(
    file_id: str,
    snapshot: dict,
    stage: str,
    inputs: list[InputReference],
    *,
    options: dict | None = None,
    transcription_retry_id: str | None = None,
) -> dict:
    selection = _remote_selection(snapshot, stage)
    if selection is None:
        raise ValueError(f"stage is not remote: {stage}")
    config = copy.deepcopy(selection.get("configuration") or {})
    secret_ref = selection.get("secret_ref")
    if secret_ref:
        if not str(secret_ref).startswith("env:"):
            raise ValueError("unsupported remote worker secret reference; expected env:VARIABLE")
        config.setdefault("token_env", str(secret_ref).removeprefix("env:"))
    effective_options = (selection.get("options") or {}) | (options or {})
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "file": file_id,
                "stage": stage,
                "selection": selection,
                "inputs": [i.sha256 for i in inputs],
                "options": effective_options,
                **({"transcription_retry": transcription_retry_id} if transcription_retry_id else {}),
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
    ).hexdigest()
    request = JobSubmitRequest(
        idempotency_key=fingerprint,
        stage=JobStage(stage),
        model=selection.get("model"),
        inputs=inputs,
        options=effective_options,
    )
    client = RemoteWorkerClient.from_config(config)
    try:
        if stage == "outline":
            handshake = client.handshake()
            if not any(
                capability.stage == JobStage.outline and request.model in capability.models
                for capability in handshake.capabilities
            ):
                raise RemoteWorkerError(
                    f"remote outline capability unavailable for model {request.model}; "
                    "upgrade the worker or configure an explicit mind-map fallback",
                    retryable=True,
                )
        result = client.submit_and_wait(request, timeout=float(config.get("job_timeout", 3600)))
    finally:
        client.close()
    artifact = result.artifacts.get("transcript.json") or result.artifacts.get("result.json")
    if artifact is None:
        raise ValueError(f"remote {stage} returned no JSON artifact")
    payload = json.loads(artifact)
    if not isinstance(payload, dict):
        raise ValueError(f"remote {stage} returned an invalid JSON artifact")
    _validate_remote_returned_model(payload, snapshot, stage)
    return payload


def _validate_remote_returned_model(payload: dict, snapshot: dict, stage: str) -> str:
    """Require the worker to attest the exact model that produced its result."""
    selection = (snapshot.get("stages") or {}).get(stage) or {}
    requested_model = selection.get("model")
    returned_model = payload.get("model")
    if not isinstance(requested_model, str) or not requested_model.strip():
        raise ValueError(f"remote {stage} requested model is missing")
    if not isinstance(returned_model, str) or not returned_model.strip():
        raise ValueError(f"remote {stage} returned no model")
    if returned_model != requested_model:
        raise ValueError(f"remote {stage} returned a different model than requested")
    return returned_model


# Durable stages that run on another stage's resolved profile selection. The
# outline uses the text LLM explicitly selected for mind maps, so provider,
# privacy, pricing and fallback rules are the same as that selection's.
_PROFILE_STAGE_FOR = {StageName.index: "embed", StageName.outline: "mind_map"}


def _set_stage_in_session(
    session,
    file_id: str,
    stage: StageName,
    status: StageStatus,
    *,
    begin_attempt: bool = False,
    provider: str | None = None,
    model: str | None = None,
    artifact_source: str | None = None,
    detail: dict | None = None,
    merge_detail: dict | None = None,
    usage: dict | None = None,
    error: str | None = None,
    expected_stale_generation: object = _STALE_GENERATION_UNSET,
) -> None:
    recording = _assert_processing_claim_in_session(session, file_id)
    now = datetime.now(UTC)
    run = session.scalar(
        select(StageRun).where(StageRun.file_id == file_id, StageRun.stage == stage)
    )
    if run is None:
        run = StageRun(file_id=file_id, stage=stage, attempts=0, detail={})
        session.add(run)
    if expected_stale_generation is not _STALE_GENERATION_UNSET:
        current_generation = (run.detail or {}).get("stale_generation")
        if current_generation != expected_stale_generation:
            raise RuntimeError(
                "stage inputs changed after generation; retry from the current artifacts"
            )
    snapshot = _PROFILE_SNAPSHOT.get()
    reused = bool((detail or {}).get("reused"))
    if snapshot is not None and not (reused and run.resolved_profile_snapshot is not None):
        run.resolved_profile_snapshot = snapshot
    profile_stage = _PROFILE_STAGE_FOR.get(stage, stage.value)
    if begin_attempt:
        run.attempts = (run.attempts or 0) + 1
        run.started_at = now
        run.completed_at = None
        selection = (snapshot or {}).get("stages", {}).get(profile_stage) or {}
        selected_provider = (selection.get("connection") or "").split(":", 1)[-1] or None
        selected_model = selection.get("model")
        if stage == StageName.transcribe:
            # A failed ASR attempt can leave a previous transcript available.
            # The run describes the new attempt as soon as it starts.
            run.provider = selected_provider
            run.model = selected_model
            claim = current_processing_claim()
            if recording.transcription_retry is not None and claim is not None:
                recording.transcription_retry = {
                    **recording.transcription_retry,
                    "attempt": run.attempts,
                    "attempt_claim": hashlib.sha256(claim.token.encode()).hexdigest(),
                }
        session.add(
            StageAttempt(
                file_id=file_id,
                stage=stage,
                attempt=run.attempts,
                status=StageStatus.running,
                provider=selected_provider,
                model=selected_model,
                resolved_profile_snapshot=snapshot,
                started_at=now,
            )
        )
    run.status = status
    if provider is not None:
        run.provider = provider
    if model is not None:
        run.model = model
    if artifact_source is not None:
        run.artifact_source = artifact_source
    if detail is not None:
        run.detail = detail
    if merge_detail:
        run.detail = dict(run.detail or {}) | merge_detail
    run.error = error[:2000] if error else None
    if status in {
        StageStatus.completed,
        StageStatus.degraded,
        StageStatus.failed,
        StageStatus.skipped,
    }:
        run.completed_at = now
        attempt = session.scalar(
            select(StageAttempt).where(
                StageAttempt.file_id == file_id,
                StageAttempt.stage == stage,
                StageAttempt.attempt == run.attempts,
                StageAttempt.status == StageStatus.running,
            )
        )
        if attempt is not None:
            dispatch_reservation_ids = list(
                (attempt.usage or {}).get("dispatch_reservation_ids") or []
            )
            reserved_cost = provider_cost_reservation_total(session, dispatch_reservation_ids)
            finalize_provider_cost_reservations(
                session,
                dispatch_reservation_ids,
                status="completed",
                release=True,
            )
            started = attempt.started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            latency_ms = max(0, int((now - started).total_seconds() * 1000))
            normalized = normalize_usage(usage)
            if (peak_memory := process_peak_memory_mb()) is not None:
                normalized["process_peak_memory_mb"] = peak_memory
            pricing = pricing_for_stage(session, snapshot, profile_stage)
            cost = estimate_cost(normalized, pricing)
            attempt.status = status
            attempt.provider = run.provider or attempt.provider
            attempt.model = run.model or attempt.model
            attempt.usage = normalized
            attempt.estimated_cost_usd = (
                max(float(attempt.estimated_cost_usd or 0), reserved_cost, cost)
                if status
                in {
                    StageStatus.degraded,
                    StageStatus.failed,
                    StageStatus.skipped,
                }
                else cost
            )
            attempt.latency_ms = latency_ms
            attempt.error = run.error
            attempt.completed_at = now
            run.detail = dict(run.detail or {}) | {
                "usage": normalized,
                "latency_ms": latency_ms,
                "estimated_cost_usd": cost,
                "pricing": pricing,
            }


def _set_stage(
    file_id: str,
    stage: StageName,
    status: StageStatus,
    **metadata,
) -> None:
    with session_scope() as session:
        _set_stage_in_session(session, file_id, stage, status, **metadata)


def _update_stage_progress(file_id: str, stage: StageName, progress: dict) -> None:
    """Persist bounded live progress without completing the active attempt."""
    try:
        with session_scope() as session:
            _assert_processing_claim_in_session(session, file_id)
            run = session.scalar(
                select(StageRun).where(
                    StageRun.file_id == file_id,
                    StageRun.stage == stage,
                    StageRun.status == StageStatus.running,
                )
            )
            if run is None:
                raise RuntimeError(f"{stage.value} progress has no active stage run")
            run.detail = dict(run.detail or {}) | {"progress": dict(progress)}
            attempt = session.scalar(
                select(StageAttempt)
                .where(
                    StageAttempt.file_id == file_id,
                    StageAttempt.stage == stage,
                    StageAttempt.status == StageStatus.running,
                )
                .order_by(StageAttempt.attempt.desc())
            )
            if attempt is not None:
                attempt.usage = dict(attempt.usage or {}) | {"progress": dict(progress)}
    except OperationalError as exc:
        sqlite_code = getattr(exc.orig, "sqlite_errorcode", 0) & 0xFF
        if sqlite_code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        log.debug("Skipping %s progress update during SQLite write contention", stage.value)


def _begin_stage_in_session(session, file_id: str, stage: StageName) -> str | None:
    run = session.scalar(
        select(StageRun).where(StageRun.file_id == file_id, StageRun.stage == stage)
    )
    previous_detail = dict(run.detail or {}) if run else {}
    stale_generation = previous_detail.get("stale_generation")
    running_detail = (
        previous_detail
        if previous_detail.get("stale")
        else ({"stale_generation": stale_generation} if stale_generation is not None else {})
    )
    if stage == StageName.outline and previous_detail.get("outline_only"):
        # Retry intent is durable even when there was no previous artifact to
        # mark stale. A crash during this attempt must retain its narrow scope.
        running_detail = running_detail | {
            key: value for key, value in previous_detail.items() if key.startswith("outline_")
        }
    _set_stage_in_session(
        session,
        file_id,
        stage,
        StageStatus.running,
        begin_attempt=True,
        detail=running_detail,
    )
    return stale_generation


def _begin_stage(file_id: str, stage: StageName) -> str | None:
    with session_scope() as session:
        return _begin_stage_in_session(session, file_id, stage)


def _finish_stage(
    file_id: str,
    stage: StageName,
    *,
    expected_stale_generation: object = _STALE_GENERATION_UNSET,
    publish_transcript: Transcript | None = None,
    **metadata,
) -> None:
    if publish_transcript is not None:
        # Publish the artifact, close the attempt, and checkpoint the accepted
        # request together. A restart can then resume without rerunning ASR.
        with session_scope() as session:
            row = _assert_processing_claim_in_session(session, file_id)
            _persist_transcript_in_session(session, file_id, publish_transcript)
            _set_stage_in_session(
                session, file_id, stage, StageStatus.completed,
                expected_stale_generation=expected_stale_generation, **metadata,
            )
            if row.transcription_retry is not None:
                row.transcription_retry = {**row.transcription_retry, "asr_published": True}
        return
    _set_stage(
        file_id,
        stage,
        StageStatus.completed,
        expected_stale_generation=expected_stale_generation,
        **metadata,
    )


def _skip_stage(file_id: str, stage: StageName, reason: str) -> None:
    _set_stage(file_id, stage, StageStatus.skipped, detail={"reason": reason})


def _fail_stage(
    file_id: str,
    stage: StageName,
    exc: Exception,
    *,
    degraded=False,
    merge_detail: dict | None = None,
) -> None:
    assessment = getattr(exc, "assessment", None)
    _set_stage(
        file_id,
        stage,
        StageStatus.degraded if degraded or assessment else StageStatus.failed,
        error=str(exc),
        merge_detail=merge_detail,
        **(
            {"detail": {"transcript_quality": assessment, "needs_audio_review": True}}
            if assessment
            else {}
        ),
    )


def _latest_completed_attempt(file_id: str, stage: StageName) -> StageAttempt | None:
    """Return durable execution provenance for a reused stage artifact."""
    with session_scope() as session:
        return session.scalar(
            select(StageAttempt)
            .where(
                StageAttempt.file_id == file_id,
                StageAttempt.stage == stage,
                StageAttempt.status == StageStatus.completed,
            )
            .order_by(StageAttempt.id.desc())
        )


def _rehydrate_segments(segments: list[dict] | None) -> list[Segment]:
    segs = []
    for s in segments or []:
        words = [Word(**w) for w in s.get("words", [])]
        segs.append(
            Segment(
                text=s.get("text", ""),
                start=s.get("start", 0.0),
                end=s.get("end", 0.0),
                speaker=s.get("speaker"),
                words=words,
            )
        )
    return segs


def _rehydrate_transcript(row: TranscriptRow) -> Transcript:
    return Transcript(
        segments=_rehydrate_segments(row.segments),
        language=row.language,
        provider=row.provider,
        model=row.model,
        has_speakers=row.has_speakers,
    )


def _rehydrate_revision(rev: TranscriptRevision, base: TranscriptRow | None) -> Transcript:
    """Rehydrate a user-corrected revision, borrowing ASR provenance from the
    raw base transcript when it still exists."""
    return Transcript(
        segments=_rehydrate_segments(rev.segments),
        language=base.language if base is not None else None,
        provider=rev.provider or (base.provider if base is not None else "local-edit"),
        model=rev.model or (base.model if base is not None else None),
        has_speakers=rev.has_speakers,
    )


def _revision_matches_raw_structure(revision: TranscriptRevision, raw: TranscriptRow) -> bool:
    """Return whether a text-only revision still overlays the current raw lane."""
    if revision.base_transcript_id != raw.id or revision.source != raw.source:
        return False

    def signature(segment: dict) -> tuple:
        return (
            segment.get("start"),
            segment.get("end"),
            segment.get("speaker"),
            tuple(
                (word.get("start"), word.get("end"), word.get("speaker"))
                for word in segment.get("words") or []
            ),
        )

    revision_segments = revision.segments or []
    raw_segments = raw.segments or []
    return len(revision_segments) == len(raw_segments) and all(
        signature(edited) == signature(source)
        for edited, source in zip(revision_segments, raw_segments, strict=True)
    )


def raw_transcript_fingerprint(raw: TranscriptRow) -> str:
    """Identify the exact raw ASR input an automatic correction was made from."""
    return hashlib.sha256(
        json.dumps(
            {
                "id": raw.id,
                "text": raw.text,
                "segments": raw.segments,
                "provider": raw.provider,
                "model": raw.model,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
    ).hexdigest()


def _select_raw_transcript(row: PlaudFile, settings: Settings) -> TranscriptRow | None:
    """Select the raw transcript allowed by the configured artifact mode."""
    local = [item for item in row.transcripts if item.source == "local"]
    if settings.pipeline.artifact_mode == "independent":
        return local[-1] if local else None
    if settings.pipeline.prefer_cloud_artifacts:
        cloud = [item for item in row.transcripts if item.source in {"cloud", "plaud"}]
        return cloud[-1] if cloud else (local[-1] if local else None)
    return local[-1] if local else None


def _apply_speaker_display_names(transcript: Transcript, names: dict[str, str]) -> Transcript:
    """Use editable names in derived artifacts without mutating stored segments."""
    for segment in transcript.segments:
        if segment.speaker:
            segment.speaker = names.get(segment.speaker, segment.speaker)
        for word in segment.words:
            if word.speaker:
                word.speaker = names.get(word.speaker, word.speaker)
    return transcript


def _audio_seconds(row: PlaudFile, transcript: Transcript | None = None) -> float:
    if transcript is not None and transcript.duration is not None:
        return float(transcript.duration)
    return float(row.duration_ms or 0) / 1000


def _cost_guard(
    file_id: str,
    stage: str,
    snapshot: dict,
    usage: dict,
    *,
    durable_stage: StageName | None = None,
) -> dict:
    with session_scope() as session:
        selection = (snapshot.get("stages") or {}).get(stage) or {}
        if selection.get("execution_target") in {"cloud", "remote_worker"}:
            durable_stage = durable_stage or (
                StageName.index if stage == "embed" else StageName(stage)
            )
            attempt = session.scalar(
                select(StageAttempt)
                .where(
                    StageAttempt.file_id == file_id,
                    StageAttempt.stage == durable_stage,
                    StageAttempt.status == StageStatus.running,
                )
                .order_by(StageAttempt.attempt.desc())
            )
            if attempt is None:
                raise RuntimeError(f"{stage} dispatch has no active stage attempt")
            file_scope = hashlib.sha256(file_id.encode()).hexdigest()[:16]
            # Stages borrowing another selection keep their own reservation ids.
            reservation_scope = durable_stage.value if durable_stage == StageName.outline else stage
            reservation_id = f"stage:{file_scope}:{reservation_scope}:{attempt.attempt}"
            projected, pricing = reserve_provider_cost(
                session,
                reservation_id=reservation_id,
                file_id=file_id,
                operation=stage,
                snapshot=snapshot,
                usage=usage,
            )
            reservation_ids = list((attempt.usage or {}).get("dispatch_reservation_ids") or [])
            if reservation_id not in reservation_ids:
                reservation_ids.append(reservation_id)
            attempt.usage = normalize_usage(usage) | {
                "projection": True,
                "dispatch_reservation_ids": reservation_ids,
            }
            attempt.estimated_cost_usd = max(float(attempt.estimated_cost_usd or 0), projected)
            return {
                "projected_usd": projected,
                "enforced": (snapshot.get("policy") or {}).get("cost_ceiling") is not None,
                "pricing": pricing,
                "dispatch_reservation_id": reservation_id,
            }
        return enforce_cost_ceiling(session, file_id, stage, snapshot, usage)


# Text stages can overlap across recordings; memory-heavy speech stages cannot.
# Remote workers additionally enforce their own cross-request GPU lock.
_SPEECH_STAGE_LOCK = threading.Lock()


def _is_resource_failure(exc: BaseException) -> bool:
    """A speech worker killed or out of memory, locally or reported by a remote worker."""
    from ..asr.base import AsrResourceError

    return isinstance(exc, AsrResourceError) or (
        isinstance(exc, RemoteWorkerError) and exc.code == "worker_resource_exhausted"
    )


def _retry_resource_failures(file_id: str, settings: Settings, operation):
    """Run a speech stage again, after a pause, when its worker ran out of memory.

    Each attempt is a normal recorded stage attempt. Anything else, or running out of
    attempts, raises exactly as before so the stage still degrades visibly. This keeps
    the notes from being generated on a transcript that is about to gain its speakers.
    """
    attempts_left = settings.pipeline.speech_resource_retries
    while True:
        try:
            return operation()
        except Exception as exc:  # noqa: BLE001 - re-raised unless a resource failure
            if attempts_left <= 0 or not _is_resource_failure(exc):
                raise
            attempts_left -= 1
            log.warning(
                "Speech stage for %s lost its worker to memory pressure; retrying in %ss (%s left)",
                file_id,
                settings.pipeline.speech_resource_retry_seconds,
                attempts_left,
            )
            time.sleep(settings.pipeline.speech_resource_retry_seconds)
            _renew_processing_claim(file_id)


def _run_fallback_stage(
    file_id: str,
    profile_stage: str,
    durable_stage: StageName,
    snapshot: dict,
    operation,
):
    """Run primary then explicit retryable fallbacks as separate attempts."""
    candidates = candidate_snapshots(snapshot, profile_stage)
    failures: list[dict] = []
    for position, candidate in enumerate(candidates):
        token = _PROFILE_SNAPSHOT.set(candidate)
        provider_retries: dict | None = None
        stale_generation = _begin_stage(file_id, durable_stage)
        try:
            _renew_processing_claim(file_id)
            speech_stage = durable_stage in {
                StageName.transcribe,
                StageName.align,
                StageName.diarize,
            }
            with (
                _SPEECH_STAGE_LOCK if speech_stage else nullcontext(),
                capture_resolved_models() as resolved_models,
                capture_provider_retries() as provider_retries,
            ):
                outcome = operation(candidate)
            detail = dict(outcome.get("detail") or {}) | {
                "fallback": candidate["fallback"],
                "fallback_failures": failures,
            }
            if retry_summary := provider_retry_summary(provider_retries):
                detail["provider_retries"] = retry_summary
            usage = outcome.get("usage")
            if resolved_models:
                # The requested model may be an alias; keep what actually answered.
                detail["resolved_models"] = resolved_models
                usage = dict(usage or {}) | {"resolved_models": resolved_models}
            _finish_stage(
                file_id,
                durable_stage,
                provider=outcome.get("provider"),
                model=outcome.get("model"),
                artifact_source=outcome.get("artifact_source", "local"),
                detail=detail,
                usage=usage,
                expected_stale_generation=stale_generation,
                publish_transcript=outcome.get("value") if durable_stage == StageName.transcribe else None,
            )
            return outcome.get("value"), candidate
        except Exception as exc:  # noqa: BLE001 - classified by provider contract
            retry_summary = provider_retry_summary(provider_retries)
            retry_detail = {"provider_retries": retry_summary} if retry_summary else None
            with session_scope() as session:
                run = session.scalar(
                    select(StageRun).where(
                        StageRun.file_id == file_id,
                        StageRun.stage == durable_stage,
                    )
                )
                generation_is_current = bool(
                    run is not None
                    and (run.detail or {}).get("stale_generation") == stale_generation
                )
            if not generation_is_current:
                if durable_stage == StageName.index:
                    from .knowledge_index import sync_transcript_index_profiles

                    with session_scope() as session:
                        sync_transcript_index_profiles(session, file_ids=[file_id])
                else:
                    # Preserve the newer stale-generation detail while closing
                    # this attempt and keeping scoped retry/error UI actionable.
                    _fail_stage(file_id, durable_stage, exc, merge_detail=retry_detail)
                raise
            retryable = is_retryable_fallback_error(exc)
            _fail_stage(file_id, durable_stage, exc, merge_detail=retry_detail)
            selection = candidate["stages"].get(profile_stage) or {}
            failures.append(
                {
                    "index": position,
                    "connection": selection.get("connection"),
                    "model": selection.get("model"),
                    "error": str(exc)[:500],
                    "retryable": retryable,
                }
            )
            if not retryable or position + 1 >= len(candidates):
                raise
        finally:
            _PROFILE_SNAPSHOT.reset(token)
    raise RuntimeError(f"no candidate executed for {profile_stage}")


def _llm_projected_usage(
    transcript: Transcript,
    settings: Settings,
    *,
    stage: str = "summarize",
) -> dict:
    rendered = summarize._render_transcript(transcript)
    chars = len(rendered)
    if stage == "summarize" and settings.pipeline.note_quality == "evidence":
        # Reserve for extraction/review, outline, section drafting/review and repairs.
        # Actual usage returned by the evidence engine replaces this projection.
        chunk_chars = settings.pipeline.note_evidence_chunk_chars
        if settings.llm.provider in {"ollama", "localplaud-worker"}:
            chunk_chars = min(chunk_chars, settings.llm.ollama.summary_chunk_chars)
        from .evidence_notes import _chunks, _parts

        parts, _ = _parts(transcript, chunk_chars)
        chunks = max(1, len(_chunks(parts, chunk_chars)))
        rounds = 1 + settings.pipeline.note_repair_attempts
        sections = max(chunks, math.ceil(chars / 2000))
        requests = (chunks + sections) * 2 * rounds + chunks
        return {
            "input_chars": max(chars, 1) * 12 * rounds,
            "output_tokens": requests * max(3000, min(24000, chunk_chars // 4)),
            "requests": requests,
            "projection": True,
        }
    chunk_chars = settings.pipeline.summary_chunk_chars
    reasoning_tokens = summarize.note_reasoning_tokens(settings) if stage == "summarize" else 0
    if reasoning_tokens:
        chunk_chars = summarize._note_chunk_chars(settings, build_llm(settings.llm))
    elif settings.llm.provider in {"ollama", "localplaud-worker"}:
        chunk_chars = min(chunk_chars, settings.llm.ollama.summary_chunk_chars)
    elif settings.pipeline.note_quality == "standard":
        # Hosted providers take the whole transcript in one request.
        chunk_chars = max(chunk_chars, settings.pipeline.note_single_pass_chars)
    chunks = len(summarize._chunk_text(rendered, chunk_chars))
    reduce_calls = math.ceil(chunks / 8) if chunks > 1 else 0
    requests = chunks + reduce_calls + 1 if chunks > 1 else 1
    selected_template = summary_templates.get_effective_template(settings.pipeline.summary_template)
    sectioned = (
        stage == "summarize"
        and selected_template.name == "plaud-autopilot"
        and selected_template.provenance == "plaud-web-readonly"
        and selected_template.prompt_mode == "direct"
    )
    map_tokens = 2400 if sectioned else 1200
    reduce_tokens = 600 if sectioned else summarize._reduction_max_tokens(chunk_chars)
    final_tokens = 800 if sectioned and chunks > 1 else 3000
    if stage == "mind_map":
        map_tokens, reduce_tokens, final_tokens = mindmap.output_token_budgets(
            settings.llm.provider, chunk_chars
        )
    max_output_tokens = (
        chunks * map_tokens + reduce_calls * reduce_tokens + final_tokens
        if chunks > 1
        else final_tokens
    )
    return {
        "input_chars": math.ceil(chars * (1.5 if chunks > 1 else 1.0)),
        "output_tokens": max_output_tokens + requests * reasoning_tokens,
        "requests": requests,
        "projection": True,
    }


def reset_pipeline_retry(row: PlaudFile) -> None:
    """Reset consecutive retry state for a manual retry or a successful run."""
    row.pipeline_retry_count = 0
    row.pipeline_next_retry_at = None
    row.pipeline_last_failure_at = None


DERIVED_REGENERATION_STAGES = (
    StageName.summarize,
    StageName.mind_map,
    StageName.outline,
    StageName.index,
)


def queue_derived_regeneration(
    session, row: PlaudFile, *, reason: str, preserve_transcript: bool = False
) -> None:
    """Durably queue notes/mind map/outline/index regeneration for one recording.

    Speech stages, transcripts, and user edits are untouched. Existing derived
    artifacts stay stored but are marked stale with a fresh generation token, and
    any missing derived StageRun rows are created so ``_pending_scope`` sees the
    work. The caller owns retry/status bookkeeping and eligibility checks.
    """
    import secrets

    from .knowledge_index import invalidate_generated_documents

    invalidate_generated_documents(session, row.id)
    stale_generation = secrets.token_hex(16)
    marker = {
        "stale": True,
        "stale_generation": stale_generation,
        "derived_only": True,
        "preserve_transcript": preserve_transcript,
        "reason": reason,
    }
    present_stages = {run.stage for run in row.stage_runs}
    for run in row.stage_runs:
        if run.stage in DERIVED_REGENERATION_STAGES:
            run.status = StageStatus.pending
            run.error = None
            run.completed_at = None
            detail = dict(run.detail or {}) | marker
            # A full regeneration supersedes any narrower pending rebuild.
            detail.pop("mind_map_only", None)
            for key in tuple(detail):
                if key.startswith("outline_"):
                    detail.pop(key)
            run.detail = detail
    # A transcript can be durable before the first summarize pass creates
    # downstream StageRun rows. Derived-only queueing must create those missing
    # rows or `_pending_scope` cannot see the work and the recording strands.
    for stage in DERIVED_REGENERATION_STAGES:
        if stage not in present_stages:
            session.add(
                StageRun(
                    file_id=row.id,
                    stage=stage,
                    status=StageStatus.pending,
                    attempts=0,
                    detail=dict(marker),
                )
            )
    row.status = FileStatus.partial


def queue_library_reprocess(
    *,
    mode: str = "resume",
    statuses: list[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    include_trash: bool = True,
    managed_resume: bool | None = None,
) -> dict:
    """Queue every eligible recording so the background worker loop drains them.

    Modes:
      - ``resume``       reuse existing artifacts; rerun only missing/failed stages.
      - ``force``        recompute every stage from scratch (also reruns ASR).
      - ``derived_only`` regenerate notes/mind map/index only (keeps ASR/diarize),
                         the cheap way to refresh summaries and generated titles.

    Recordings without local audio, or currently processing, are skipped. Newest
    first; ``limit`` caps how many are queued. ``dry_run`` changes nothing.
    ``include_trash=False`` limits the batch to what the library shows.
    """
    if managed_resume is not None and mode != "resume":
        raise ValueError("automatic_only requires resume mode")
    if mode not in {"resume", "force", "derived_only"}:
        raise ValueError(f"unknown reprocess mode: {mode}")
    now = datetime.now(UTC)
    derived = (StageName.summarize, StageName.mind_map, StageName.outline, StageName.index)
    result = {"mode": mode, "queued": 0, "skipped": 0, "processing": 0, "no_audio": 0}
    queued_ids: list[str] = []
    with session_scope() as session:
        query = select(PlaudFile).order_by(PlaudFile.created_at.desc())
        # The attention banner promises dispatch by this daemon. Other callers
        # may queue work for an operator to drain later with localplaud work.
        if managed_resume is not None:
            from ..preferences import get_workspace_preferences

            automatic = managed_resume and get_workspace_preferences(session)["auto_process_new_recordings"]
            settings = get_settings()
            if automatic:
                query = query.options(
                    selectinload(PlaudFile.stage_runs),
                    selectinload(PlaudFile.transcripts).load_only(TranscriptRow.source),
                )
        elif mode == "derived_only" or (mode == "resume" and not dry_run):
            # Batch provenance for a full preview. Keep reads lazy for writes
            # and limited scans, which can stop before reaching most files.
            batch = dry_run and limit is None
            loader = selectinload if batch else defaultload
            query = query.options(loader(PlaudFile.transcripts).load_only(TranscriptRow.source))
        if statuses:
            query = query.where(PlaudFile.status.in_([FileStatus(s) for s in statuses]))
        if not include_trash:
            query = query.where(PlaudFile.is_trash.is_(False))
        for row in session.scalars(query):
            if limit is not None and result["queued"] >= limit:
                break
            if not row.audio_path:
                result["no_audio"] += 1
                continue
            if processing_claim_active(row):
                result["processing"] += 1
                continue
            if managed_resume is not None:
                scope = _pending_scope(row, settings, now, resuming=True) if automatic else None
                if scope is None or row.transcription_retry is not None:
                    result["skipped"] += 1
                    continue
                if scope == "full" and not Path(row.audio_path).is_file():
                    result["no_audio"] += 1
                    continue
            if mode == "derived_only" and row.local_transcript is None:
                # Nothing to regenerate from without a transcript.
                result["skipped"] += 1
                continue
            queued_ids.append(row.id)
            result["queued"] += 1
            if dry_run:
                continue
            reset_pipeline_retry(row)
            if mode == "force":
                if StageName.summarize in derived:
                    from .knowledge_index import invalidate_generated_documents

                    invalidate_generated_documents(session, row.id)
                for run in row.stage_runs:
                    run.status = StageStatus.pending
                    run.error = None
                    run.completed_at = None
                row.status = FileStatus.downloaded
            elif mode == "derived_only":
                queue_derived_regeneration(session, row, reason="reprocess-all derived_only")
            else:  # resume
                row.status = FileStatus.partial if row.local_transcript else FileStatus.downloaded
            # Queue state is not an error. Preserve real failures in stage-run
            # history, while removing the misleading red recording alert.
            row.error = None
            row.pipeline_last_failure_at = now
            row.pipeline_next_retry_at = now
    result["queued_ids"] = queued_ids[:50]
    return result


def _schedule_pipeline_retry(row: PlaudFile, settings: Settings) -> None:
    """Persist the next exponential-backoff deadline after a failed cycle."""
    now = datetime.now(UTC)
    row.pipeline_retry_count = (row.pipeline_retry_count or 0) + 1
    row.pipeline_last_failure_at = now
    delay = _retry_delay_seconds(row.pipeline_retry_count, settings)
    row.pipeline_next_retry_at = None if delay is None else now + timedelta(seconds=delay)


def _retry_delay_seconds(count: int, settings: Settings) -> int | None:
    """Exponential backoff, then an unattended slow cadence; None stops retrying."""
    maximum = settings.pipeline.retry_max_attempts
    if maximum <= 0 or count >= maximum:
        slow = settings.pipeline.retry_exhausted_interval_seconds
        return slow if slow > 0 else None
    return min(
        settings.pipeline.retry_max_seconds,
        settings.pipeline.retry_base_seconds * (2 ** min(count - 1, 20)),
    )


@scoped_to_file
def process_file(
    file_id: str,
    settings: Settings | None = None,
    force: bool = False,
    *,
    claim_token: str | None = None,
    expected_retry_id: str | None = None,
) -> None:
    """Process one recording under an exclusive durable lease."""
    settings = settings or get_settings()
    token = claim_token or _claim_processing(file_id, mark_processing=expected_retry_id is None)
    try:
        with processing_claim(file_id, token):
            if claim_token is not None:
                _assert_processing_claim(file_id, claim_token)
            if expected_retry_id is not None:
                with session_scope() as session:
                    row = _assert_processing_claim_in_session(session, file_id)
                    if (row.transcription_retry or {}).get("id") != expected_retry_id or (
                        not _transcription_retry_ready(row, settings, datetime.now(UTC))
                    ):
                        raise PipelineAlreadyRunning(f"transcription retry for {file_id} changed")
            try:
                _process_file_claimed(
                    file_id,
                    settings=settings,
                    force=force,
                    claim_token=token,
                )
            except Exception as exc:
                # This guard covers setup errors before the main pipeline's try block.
                with session_scope() as session:
                    row = _assert_processing_claim_in_session(session, file_id)
                    if row.status == FileStatus.processing:
                        row.status = FileStatus.error
                        row.error = str(exc)[:2000]
                        _schedule_pipeline_retry(row, settings)
                raise
    finally:
        _release_processing(file_id, token)
        _maybe_evict_completed_plaud_audio(file_id, settings)


def _maybe_evict_completed_plaud_audio(file_id: str, settings: Settings) -> None:
    """Apply the completed-audio policy after every processing claim is closed."""
    if not settings.store.evict_plaud_audio_after_processing:
        return
    try:
        from ..local_cleanup import evict_completed_plaud_audio

        result = evict_completed_plaud_audio(file_id)
        if result["removed_files"]:
            log.info(
                "Released %d completed Plaud audio cache file(s) for %s",
                result["removed_files"],
                file_id,
            )
    except Exception:  # noqa: BLE001 - processing result remains valid
        log.exception("Could not release completed Plaud audio cache for %s", file_id)


@scoped_to_file
def process_derived_artifacts(
    file_id: str,
    settings: Settings | None = None,
    *,
    claim_token: str | None = None,
    profile_id: int | None = None,
) -> None:
    """Resume notes, mind map, and indexing from the canonical local transcript.

    This path deliberately does not require retained audio. It uses the same
    durable claim, resolved profiles, fallback policy, cost guard, attempts,
    provenance, and stage state transitions as the full pipeline.
    """
    settings = settings or get_settings()
    token = claim_token or _claim_processing(file_id, require_audio=False)
    try:
        with processing_claim(file_id, token):
            if claim_token is not None:
                _assert_processing_claim(file_id, claim_token)
            try:
                _process_derived_artifacts_claimed(
                    file_id,
                    settings=settings,
                    profile_id=profile_id,
                )
            except Exception as exc:
                with session_scope() as session:
                    row = _assert_processing_claim_in_session(session, file_id)
                    if row.status == FileStatus.processing:
                        row.status = FileStatus.error
                        row.error = str(exc)[:2000]
                        _schedule_pipeline_retry(row, settings)
                raise
    finally:
        _release_processing(file_id, token)
        _maybe_evict_completed_plaud_audio(file_id, settings)


@scoped_to_file
def process_mind_map_only(
    file_id: str,
    settings: Settings | None = None,
    *,
    claim_token: str | None = None,
) -> None:
    """Rebuild only the mind map from the current transcript and source notes.

    The narrowest reprocessing scope: notes, transcript rows and revisions,
    speech stages, embeddings/index, and Ask are never touched. It uses the
    same durable claim, resolved profile, fallback policy, cost guard,
    attempts, provenance, and stage state transitions as the full pipeline,
    and the displaced mind map is archived to version history exactly like a
    regeneration.
    """
    settings = settings or get_settings()
    token = claim_token or _claim_processing(
        file_id, require_audio=False, retry_scope=StageName.mind_map
    )
    try:
        with processing_claim(file_id, token):
            if claim_token is not None:
                _assert_processing_claim(file_id, claim_token)
            try:
                _process_mind_map_only_claimed(file_id, settings=settings)
            except Exception as exc:
                with session_scope() as session:
                    row = _assert_processing_claim_in_session(session, file_id)
                    if row.status == FileStatus.processing:
                        row.status = FileStatus.error
                        row.error = str(exc)[:2000]
                        run = next(
                            (item for item in row.stage_runs if item.stage == StageName.mind_map),
                            None,
                        )
                        if run is not None:
                            run.status = StageStatus.failed
                            run.error = str(exc)[:2000]
                            run.completed_at = datetime.now(UTC)
                            _schedule_mind_map_retry(row, run, settings)
                        else:
                            _schedule_pipeline_retry(row, settings)
                raise
    finally:
        _release_processing(file_id, token)
        _maybe_evict_completed_plaud_audio(file_id, settings)


def claim_mind_map_rebuild(file_id: str) -> str:
    """Synchronously reserve a recording before a UI rebuild is acknowledged."""
    return _claim_processing(
        file_id,
        require_audio=False,
        retry_scope=StageName.mind_map,
    )


def claim_processing_work(
    file_id: str, *, require_audio: bool, mark_processing: bool = True, token: str | None = None
) -> str:
    """Synchronously reserve an API-triggered worker before queue mutation."""
    return _claim_processing(
        file_id, require_audio=require_audio, mark_processing=mark_processing, token=token
    )


def release_processing_claim(
    file_id: str,
    token: str,
    *,
    status: FileStatus | None = None,
    error: str | None = None,
) -> None:
    """Token-conditionally release a UI claim and optionally restore rollup state."""
    values = {"processing_token": None, "processing_lease_until": None}
    if status is not None:
        values |= {"status": status, "error": error}
    now = datetime.now(UTC)
    predicates = [PlaudFile.id == file_id, PlaudFile.processing_token == token]
    if status is not None:
        predicates.extend(
            [
                PlaudFile.processing_lease_until.is_not(None),
                PlaudFile.processing_lease_until > now,
            ]
        )
    with session_scope() as session:
        session.execute(
            update(PlaudFile)
            .where(*predicates)
            .values(**values)
            .execution_options(synchronize_session=False)
        )


def abandon_mind_map_rebuild(file_id: str, token: str) -> bool:
    """Atomically release this claim while leaving a daemon-resumable queue."""
    with session_scope() as session:
        try:
            row = _assert_processing_claim_in_session(session, file_id, token=token)
        except (PipelineAlreadyRunning, ValueError):
            return False
        row.processing_token = None
        row.processing_lease_until = None
        row.status = FileStatus.partial
        row.error = "mind map rebuild is queued for background retry"
        run = next((item for item in row.stage_runs if item.stage == StageName.mind_map), None)
        if run is None:
            run = StageRun(file_id=file_id, stage=StageName.mind_map, attempts=0, detail={})
            session.add(run)
        run.status = StageStatus.pending
        run.error = None
        run.completed_at = None
        run.detail = dict(run.detail or {}) | {
            "stale": True,
            "mind_map_only": True,
            "reason": "user requested mind map rebuild",
        }
        return True


def _evaluate_transcript_automations(file_id: str) -> tuple[bool, list[dict]]:
    """Run pending AutoFlow rules now that a canonical transcript exists.

    Rule execution is idempotent per (rule, version, recording), so rules that
    already ran at metadata sync are skipped here. Automation failures must
    never fail or roll back the processing cycle.
    """
    from ..automations import evaluate_recording

    claim = current_processing_claim()
    processing_owner_token = claim.token if claim is not None and claim.file_id == file_id else None

    try:
        results = evaluate_recording(
            file_id,
            processing_owner_token=processing_owner_token,
            defer_downstream=True,
        )
    except Exception:  # noqa: BLE001 - automation is subordinate to processing
        log.exception("AutoFlow evaluation failed for %s", file_id)
        return False, []
    deferred = [
        {
            "run_id": item["deferred_run_id"],
            "notification_requested": bool(item["notification_requested"]),
        }
        for item in results
        if item.get("deferred_run_id") is not None
    ]
    return any(item.get("status") == "completed" for item in results), deferred


def _process_file_claimed(
    file_id: str,
    settings: Settings | None = None,
    force: bool = False,
    claim_token: str | None = None,
) -> None:
    settings = settings or get_settings()
    pcfg = settings.pipeline

    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        if not row.audio_path or not Path(row.audio_path).exists():
            raise FileNotFoundError(f"audio missing for {file_id}: {row.audio_path}")
        row.status = FileStatus.processing
        row.error = None
        audio = Path(row.audio_path)
        existing_wav = row.wav_path
        requested_template_key = row.note_template_key or pcfg.summary_template
        retry = row.transcription_retry
        retry_published = bool(retry and retry.get("asr_published"))
        if retry is None:
            snapshot = resolve_recording_profile(
                session, file_id, template_key=requested_template_key
            ).to_dict()
        else:
            if not pcfg.transcribe and not retry_published:
                raise ValueError("Transcription is disabled in the current configuration.")
            snapshot = retry["snapshot"]
            force = False
        align_run = next((run for run in row.stage_runs if run.stage == StageName.align), None)
        align_selection = (snapshot.get("stages") or {}).get("align") or {}
        previous_align_selection = (
            ((align_run.resolved_profile_snapshot or {}).get("stages") or {}).get("align") or {}
            if align_run is not None
            else {}
        )
        reusable_alignment = bool(
            not force
            and retry is None
            and align_run is not None
            and align_run.status in {StageStatus.completed, StageStatus.degraded}
            and previous_align_selection == align_selection
            and (
                align_run.status == StageStatus.completed
                or not align.selection_uses_forced_alignment(align_selection)
            )
        )

    profile_token = _PROFILE_SNAPSHOT.set(snapshot)
    diarize_settings = _settings_for_stage(settings, snapshot, "diarize")

    partial_errors: list[str] = []
    asr_failed = False
    try:
        # --- convert (skip if the wav already exists) ----------------- #
        wav = Path(existing_wav) if existing_wav else wav_path(file_id)
        if pcfg.convert:
            if force or not wav.exists():
                _begin_stage(file_id, StageName.convert)
                staging_wav = wav.with_name(
                    f".{wav.stem}.{(claim_token or 'claim').replace(':', '-')}.tmp{wav.suffix}"
                )
                try:
                    staging_wav.unlink(missing_ok=True)
                    convert.to_wav(
                        audio,
                        staging_wav,
                        expected_duration_seconds=(
                            row.duration_ms / 1000 if row.duration_ms else None
                        ),
                    )
                    with session_scope() as session:
                        claimed = _assert_processing_claim_in_session(
                            session,
                            file_id,
                            token=claim_token,
                            renew=True,
                        )
                        session.flush()
                        os.replace(staging_wav, wav)
                        claimed.wav_path = str(wav)
                    _finish_stage(
                        file_id,
                        StageName.convert,
                        provider="ffmpeg",
                        artifact_source="local",
                        usage={"audio_seconds": _audio_seconds(row)},
                    )
                except Exception as exc:
                    staging_wav.unlink(missing_ok=True)
                    _fail_stage(file_id, StageName.convert, exc)
                    raise
            else:
                _finish_stage(
                    file_id,
                    StageName.convert,
                    provider="ffmpeg",
                    artifact_source="local",
                    detail={"reused": True},
                )
        else:
            wav = audio
            _skip_stage(file_id, StageName.convert, "disabled")

        # --- transcribe (reuse an existing transcript to resume) ------ #
        transcript: Transcript | None = None
        transcript_source = "local"
        reused_asr = False
        if retry_published:
            transcript = _load_raw_transcript(file_id, settings, local_only=True)
            if transcript is None:
                raise RuntimeError("The transcript saved by this retry is missing.")
        elif pcfg.transcribe:
            existing = (
                _load_transcript(file_id, settings)
                if not force and retry is None
                else None
            )
            if existing is not None:
                reused_asr = True
                transcript, transcript_source = existing
                # ``transcript`` may be the canonical corrected revision used by
                # downstream stages.  The transcribe stage, however, describes
                # the immutable ASR artifact and must never inherit a correction
                # provider/model (for example Ollama or a user edit).
                raw_transcript = _load_raw_transcript(file_id, settings)
                transcribe_provenance = raw_transcript or transcript
                log.info("Reusing existing transcript for %s", file_id)
                _finish_stage(
                    file_id,
                    StageName.transcribe,
                    provider=transcribe_provenance.provider,
                    model=transcribe_provenance.model,
                    artifact_source=transcript_source,
                    detail={"reused": True},
                )
            else:

                def run_transcribe(candidate):
                    candidate_settings = _settings_for_stage(settings, candidate, "transcribe")
                    projected_usage = {"audio_seconds": _audio_seconds(row)}
                    cost_budget = _cost_guard(file_id, "transcribe", candidate, projected_usage)
                    speech_ack = None
                    if _remote_selection(candidate, "transcribe"):
                        payload = _run_remote_stage(
                            file_id, candidate, "transcribe", [_remote_audio_input(wav)],
                            transcription_retry_id=retry["id"] if retry else None,
                        )
                        speech_ack = _remote_speech_ack(candidate, "transcribe", payload)
                        result = Transcript(
                            segments=_rehydrate_segments(payload.get("segments")),
                            language=payload.get("language"),
                            duration=payload.get("duration"),
                            provider="remote-worker",
                            model=payload.get("model"),
                            has_speakers=payload.get("has_speakers", False),
                            processing_metadata=payload.get("processing_metadata", {}),
                        )
                    else:
                        result = transcribe.run_asr(wav, candidate_settings)
                    speaker_grouping = None
                    if result.has_speakers:
                        result, speaker_grouping = group_speaker_segments(result)
                    detail = {"cost_budget": cost_budget, **result.processing_metadata}
                    detail |= _speech_override_detail(candidate, "transcribe", speech_ack)
                    if speaker_grouping is not None:
                        detail["speaker_grouping"] = speaker_grouping
                    return {
                        "value": result,
                        "provider": result.provider,
                        "model": result.model,
                        "detail": detail,
                        "usage": {
                            "audio_seconds": _audio_seconds(row, result),
                            "output_chars": len(result.text),
                        },
                    }

                try:
                    transcript, _selected_snapshot = _run_fallback_stage(
                        file_id, "transcribe", StageName.transcribe, snapshot, run_transcribe
                    )
                except Exception:
                    asr_failed = True
                    raise
        else:
            _skip_stage(file_id, StageName.transcribe, "disabled")

        # Silence is a valid ASR result, not evidence for a title or a note.
        # A preserved human revision may still contain meaningful text after
        # re-ASR, so resolve the canonical lane before taking the empty path.
        if transcript is not None and not transcript.text.strip():
            canonical = _load_transcript(file_id, settings)
            preserve_human = False
            with session_scope() as session:
                current_row = _assert_processing_claim_in_session(session, file_id)
                raw = _select_raw_transcript(current_row, settings)
                revision = current_row.corrected_transcript_for_source("local")
                preserve_human = revision is not None and (
                    revision.kind in {"user_edit", "restore", "speaker_edit"}
                    or (
                        revision.kind == "vocabulary"
                        and (revision.note or "").startswith("vocabulary:manual")
                    )
                )
                if (
                    canonical is not None
                    and canonical[0].text.strip()
                    and not preserve_human
                    and raw is not None
                ):
                    session.add(
                        TranscriptRevision(
                            file_id=file_id,
                            base_transcript_id=raw.id,
                            revision=max(
                                (r.revision for r in current_row.transcript_revisions), default=0
                            )
                            + 1,
                            source="local",
                            segments=[],
                            text="",
                            has_speakers=False,
                            kind="speech_cleanup",
                            provider=transcript.provider,
                            model=transcript.model,
                            prompt_version="no-speech/v1",
                            note="No recognizable speech",
                            resolved_profile_snapshot=snapshot,
                        )
                    )
            if canonical is not None and preserve_human:
                transcript, transcript_source = canonical
            if not transcript.text.strip():
                for stage in (StageName.align, StageName.diarize, StageName.correct):
                    _skip_stage(file_id, stage, "no recognizable speech")
                _skip_empty_derivatives(file_id)
                _finish_processing_cycle(file_id, settings, [])
                return

        # A transcript is already useful before the slower alignment,
        # diarization, and correction stages finish. Give it a durable AI title
        # immediately so a downstream failure never leaves an unnamed item in
        # the library. The final primary Plaud-template note may refine it.
        if transcript is not None and transcript_source == "local":
            _ensure_generated_title(file_id, transcript, settings, snapshot)

        # --- align (provider timestamps or explicitly selected forced alignment) -- #
        if transcript is None:
            _skip_stage(file_id, StageName.align, "no transcript")
        elif not pcfg.align:
            _skip_stage(file_id, StageName.align, "disabled")
        elif transcript_source != "local":
            _skip_stage(file_id, StageName.align, "imported migration artifact")
        elif reusable_alignment:
            _finish_stage(
                file_id,
                StageName.align,
                provider=align_run.provider,
                model=align_run.model,
                artifact_source=transcript_source,
                detail=dict(align_run.detail or {}) | {"reused": True},
            )
        else:
            # Alignment is derived from the immutable ASR lane. A canonical user
            # or AI revision may have different text and must never be written
            # back into the raw transcript row.
            alignment_input = _load_raw_transcript(file_id, settings) or transcript

            def alignment_selection(candidate):
                selected = (candidate.get("stages") or {}).get("align")
                if selected:
                    return selected
                provider = transcript.provider or align.PROVIDER_TIMESTAMPS
                return {
                    "connection": f"asr:{provider}",
                    "provider_type": provider,
                    "model": transcript.model,
                    "options": {},
                }

            try:

                def run_align(candidate):
                    selection = alignment_selection(candidate)
                    if _remote_selection(candidate, "align"):
                        raise align.AlignmentUnavailable(
                            "remote-worker protocol v1 does not support alignment jobs"
                        )
                    provider = (
                        selection.get("provider_type")
                        or str(selection["connection"]).split(":", 1)[-1]
                    )
                    options = dict(selection.get("configuration") or {}) | dict(
                        selection.get("options") or {}
                    )
                    result = align.run_alignment(
                        wav,
                        alignment_input,
                        provider=provider,
                        model=selection.get("model"),
                        options=options,
                    )
                    if result.detail.get("forced_alignment"):
                        _persist_aligned_transcript(file_id, result.transcript)
                    elif (
                        reused_asr
                        and align_run is not None
                        and align_run.status == StageStatus.completed
                        and (align_run.detail or {}).get("forced_alignment") is True
                        and _canonical_digest(result.transcript)
                        == _canonical_digest(alignment_input)
                    ):
                        # Validation consumes the same retained word timings; it
                        # is not a new alignment and must not erase their actual
                        # forced-aligner provenance when the profile changes.
                        result = align.AlignmentResult(
                            result.transcript,
                            align_run.provider,
                            align_run.model,
                            dict(align_run.detail)
                            | {
                                "reused": True,
                                "timing_validation": dict(result.detail),
                            },
                        )
                    return {
                        "value": result.transcript,
                        "provider": result.provider,
                        "model": result.model,
                        "artifact_source": transcript_source,
                        "detail": result.detail,
                        "usage": {"input_words": result.detail["word_count"]},
                    }

                transcript, _selected_snapshot = _run_fallback_stage(
                    file_id,
                    "align",
                    StageName.align,
                    snapshot,
                    run_align,
                )
            except align.AlignmentError as exc:
                with session_scope() as session:
                    failed_run = session.scalar(
                        select(StageRun).where(
                            StageRun.file_id == file_id,
                            StageRun.stage == StageName.align,
                        )
                    )
                    failed_snapshot = (
                        failed_run.resolved_profile_snapshot if failed_run is not None else snapshot
                    )
                failed_selection = alignment_selection(failed_snapshot)
                failed_provider = (
                    failed_selection.get("provider_type")
                    or str(failed_selection["connection"]).split(":", 1)[-1]
                )
                requested_forced = failed_provider == align.WHISPERX_PROVIDER
                if requested_forced or not isinstance(exc, align.AlignmentUnavailable):
                    partial_errors.append(f"align: {exc}")
                _set_stage(
                    file_id,
                    StageName.align,
                    StageStatus.degraded,
                    provider=failed_provider,
                    model=failed_selection.get("model"),
                    artifact_source=transcript_source,
                    detail={
                        "strategy": "unavailable",
                        "forced_alignment": False,
                        "requested_forced_alignment": requested_forced,
                        "retryable": isinstance(exc, align.AlignmentUnavailable),
                        "reason": str(exc),
                    },
                    error=str(exc),
                )

        # Diarization always derives from the immutable raw lane. A resumed
        # canonical revision may contain user text and must never be persisted
        # back over provider output.
        diarization_input = transcript
        if transcript is not None and transcript_source == "local":
            diarization_input = _load_raw_transcript(file_id, settings) or transcript

        # --- diarize (downstream/degradable; transcript stays usable) -- #
        if diarization_input is None:
            _skip_stage(file_id, StageName.diarize, "no transcript")
        elif not pcfg.diarize:
            _skip_stage(file_id, StageName.diarize, "disabled")
        elif transcript_source != "local":
            _skip_stage(file_id, StageName.diarize, "imported migration artifact")
        elif diarization_input.has_speakers:
            prior_diarization = _latest_completed_attempt(file_id, StageName.diarize)
            provided_by_asr = prior_diarization is None
            detail = {"reused": True, "provided_by_asr": provided_by_asr}
            if prior_diarization is not None:
                detail["reused_attempt"] = prior_diarization.attempt
            _finish_stage(
                file_id,
                StageName.diarize,
                provider=(
                    prior_diarization.provider
                    if prior_diarization is not None
                    else diarization_input.provider
                ),
                model=(
                    prior_diarization.model
                    if prior_diarization is not None
                    else diarization_input.model
                ),
                artifact_source=transcript_source,
                detail=detail,
            )
        elif (
            diarize_settings.diarize.provider == "none"
            and len(candidate_snapshots(snapshot, "diarize")) == 1
        ):
            _skip_stage(file_id, StageName.diarize, "provider disabled")
        else:
            try:

                def run_diarize(candidate):
                    candidate_settings = _settings_for_stage(settings, candidate, "diarize")
                    source = copy.deepcopy(diarization_input)
                    if candidate_settings.diarize.provider == "none":
                        raise DiarizationUnavailable("diarization provider disabled")
                    projected_usage = {
                        "audio_seconds": _audio_seconds(row, source),
                        "input_chars": len(source.text),
                    }
                    cost_budget = _cost_guard(file_id, "diarize", candidate, projected_usage)
                    if _remote_selection(candidate, "diarize"):
                        payload = _run_remote_stage(
                            file_id,
                            candidate,
                            "diarize",
                            [
                                _remote_audio_input(wav),
                                _remote_json_input("transcript", _transcript_payload(source)),
                            ],
                        )
                        source.segments = _rehydrate_segments(payload.get("segments"))
                        source.has_speakers = payload.get("has_speakers", True)
                        provider = "remote-worker"
                        speech_ack = _remote_speech_ack(candidate, "diarize", payload)
                    else:
                        speech_ack = None
                        source = diarize(wav, source, candidate_settings.diarize)
                        provider = candidate_settings.diarize.provider
                    source, speaker_grouping = group_speaker_segments(source)
                    # Legacy system-default snapshots can legitimately have no
                    # explicit stage map.  ``candidate_settings`` already
                    # resolves that case against durable settings.
                    model = candidate_settings.diarize.model
                    speaker_mapping = _persist_diarized_transcript(file_id, source)
                    return {
                        "value": source,
                        "provider": provider,
                        "model": model,
                        "detail": {
                            "cost_budget": cost_budget,
                            "speaker_reconciliation": speaker_mapping,
                            "speaker_grouping": speaker_grouping,
                            **_speech_override_detail(candidate, "diarize", speech_ack),
                        },
                        "usage": {
                            "audio_seconds": _audio_seconds(row, source),
                            "input_chars": len(source.text),
                            "output_chars": len(source.text),
                        },
                    }

                transcript, _selected_snapshot = _retry_resource_failures(
                    file_id,
                    settings,
                    lambda: _run_fallback_stage(
                        file_id, "diarize", StageName.diarize, snapshot, run_diarize
                    ),
                )
            except DiarizationUnavailable as exc:
                log.warning("Diarization degraded for %s: %s", file_id, exc)
                _fail_stage(file_id, StageName.diarize, exc, degraded=True)
                partial_errors.append(f"diarize: {exc}")
            except Exception as exc:  # noqa: BLE001 - preserve usable transcript
                log.exception("Diarization failed for %s", file_id)
                partial_errors.append(f"diarize: {exc}")

        # Apply terminology only after ASR/diarization has produced its final raw
        # row. This creates a revision and never mutates provider output.
        from ..vocabulary import apply_vocabulary

        vocabulary_result = apply_vocabulary(
            file_id,
            automatic=True,
            settings=settings,
            claim_token=claim_token,
        )
        if vocabulary_result.get("replacements"):
            with session_scope() as session:
                _assert_processing_claim_in_session(
                    session,
                    file_id,
                    token=claim_token,
                )
                run = session.scalar(
                    select(StageRun).where(
                        StageRun.file_id == file_id,
                        StageRun.stage == StageName.transcribe,
                    )
                )
                if run is not None:
                    run.detail = dict(run.detail or {}) | {"vocabulary": vocabulary_result}

        correction_errors = _run_correction_stage(file_id, settings, snapshot, force=force)
        partial_errors.extend(correction_errors)
        if correction_errors:
            _finish_processing_cycle(file_id, settings, partial_errors)
            return

        # Reload the configured canonical lane before all derived stages so
        # notes, maps, and search never drift from corrected transcript UI.
        canonical = _load_transcript(file_id, settings)
        if canonical is not None:
            transcript, _transcript_source = canonical

        # Early-transcript AutoFlow rules can only be judged once the canonical
        # transcript exists, so pending rules run here — before notes — and a
        # matched template/profile/organization action shapes this same cycle.
        # Completed (rule, version, recording) runs are never repeated.
        automations_changed, deferred_automation_deliveries = _evaluate_transcript_automations(
            file_id
        )
        if automations_changed:
            with session_scope() as session:
                row = _assert_processing_claim_in_session(session, file_id)
                requested_template_key = row.note_template_key or pcfg.summary_template
                snapshot = resolve_recording_profile(
                    session, file_id, template_key=requested_template_key
                ).to_dict()
            _PROFILE_SNAPSHOT.reset(profile_token)
            profile_token = _PROFILE_SNAPSHOT.set(snapshot)

        partial_errors.extend(
            _run_derived_stages(
                file_id,
                settings,
                transcript,
                requested_template_key,
                snapshot,
                force=force,
            )
        )

        from ..automations import deliver_run_downstream

        for delivery in deferred_automation_deliveries:
            try:
                deliver_run_downstream(
                    delivery["run_id"],
                    notification_requested=delivery["notification_requested"],
                )
            except Exception as exc:  # noqa: BLE001 - derived artifacts remain usable
                log.exception("AutoFlow downstream delivery failed for %s", file_id)
                partial_errors.append(f"automation delivery: {exc}")

        _finish_processing_cycle(file_id, settings, partial_errors)
        log.info("Pipeline %s for %s", "partial" if partial_errors else "complete", file_id)

    except Exception as exc:  # noqa: BLE001
        log.exception("Pipeline failed for %s", file_id)
        with session_scope() as session:
            r = _assert_processing_claim_in_session(session, file_id)
            r.status = FileStatus.error
            r.error = str(exc)[:2000]
            if asr_failed:
                r.transcription_retry = None
            _schedule_pipeline_retry(r, settings)
        raise
    finally:
        _PROFILE_SNAPSHOT.reset(profile_token)


def _run_correction_stage(
    file_id: str, settings: Settings, snapshot: dict, *, force=False
) -> list[str]:
    """Shared prerequisite for ingestion, notes regeneration, and durable retry."""
    transcript = None
    errors = []
    # Plaud-style contextual cleanup: raw ASR remains immutable while the
    # polished text becomes the canonical revision consumed by notes/index.
    polish_input = _load_transcript(file_id, settings)
    current_kind = None
    reusable = False
    reused_degradation: dict = {}
    human_owned = False
    input_revision = None
    input_kind = None
    raw_fingerprint = None
    if polish_input is not None:
        transcript, transcript_source = polish_input
        with session_scope() as session:
            row = session.get(PlaudFile, file_id)
            raw = _select_raw_transcript(row, settings) if row else None
            current = row.corrected_transcript_for_source(raw.source) if row and raw else None
            current_kind = current.kind if current else None
            human_owned = current_kind in {"user_edit", "restore", "speaker_edit"} or bool(
                current_kind == "vocabulary"
                and (current.note or "").startswith("vocabulary:manual")
            )
            input_revision = current.revision if current else None
            input_kind = current_kind
            if raw is not None:
                raw_fingerprint = raw_transcript_fingerprint(raw)
            machine = current_kind in {"ai_polish", "ai_polish_after_speech"}
            reusable = bool(
                machine
                and raw
                and current.base_transcript_id == raw.id
                and current.provider
                and current.model
                # v5 only compacts review output; v4 already reviewed every edit.
                # Reuse accepted v4 work instead of recharging a completed stage.
                and current.prompt_version in {"transcript-polish/v4", polish.PROMPT_VERSION}
                and (current.resolved_profile_snapshot or {})
                .get("correction_input", {})
                .get("raw_sha256")
                == raw_fingerprint
                and _profile_stage_matches(current.resolved_profile_snapshot, snapshot, "correct")
            )
            if reusable and current is not None:
                # Read while the session is open: a reused revision keeps showing
                # the segments its correction left uncorrected.
                reused_degradation = _degradation_detail(current.resolved_profile_snapshot)
            if raw and machine and (not reusable or force):
                # Never review an older model's wording as if it were raw speech.
                # Keep a compatible acoustic/vocabulary base; otherwise use raw ASR.
                base = next(
                    (
                        rev
                        for rev in sorted(
                            row.transcript_revisions, key=lambda r: r.revision, reverse=True
                        )
                        if rev.revision < current.revision
                        and rev.source == raw.source
                        and rev.base_transcript_id == raw.id
                        and rev.kind in {"speech_cleanup", "speech_retranscribe", "vocabulary"}
                    ),
                    None,
                )
                transcript = _rehydrate_revision(base, raw) if base else _rehydrate_transcript(raw)
                transcript_source = raw.source
                input_revision = base.revision if base else None
                input_kind = base.kind if base else None
                human_owned = human_owned or bool(
                    base
                    and base.kind == "vocabulary"
                    and (base.note or "").startswith("vocabulary:manual")
                )
            elif (
                raw
                and current_kind in {"speech_cleanup", "speech_retranscribe", "vocabulary"}
                and not human_owned
                and current.base_transcript_id != raw.id
            ):
                transcript, transcript_source = _rehydrate_transcript(raw), raw.source
                input_revision, input_kind = None, None
    if transcript is None or not transcript.text.strip():
        _skip_stage(file_id, StageName.correct, "no transcript")
    elif not settings.pipeline.polish:
        _skip_stage(file_id, StageName.correct, "disabled")
    elif transcript_source != "local":
        _skip_stage(file_id, StageName.correct, "imported migration artifact")
    elif human_owned:
        _skip_stage(
            file_id,
            StageName.correct,
            "preserved user correction",
        )
    elif reusable and not force:
        _finish_stage(
            file_id,
            StageName.correct,
            provider=transcript.provider,
            model=transcript.model,
            artifact_source="local",
            detail={"reused": True, "revision_kind": current_kind} | reused_degradation,
        )
    else:
        try:

            def run_polish(candidate):
                candidate_settings = _settings_for_stage(settings, candidate, "correct")
                result = polish.polish_transcript(
                    transcript,
                    candidate_settings,
                    dispatch_guard=lambda usage: _cost_guard(file_id, "correct", candidate, usage),
                    progress=lambda value: _update_stage_progress(
                        file_id, StageName.correct, value
                    ),
                )
                result["input_revision"] = input_revision
                result["input_kind"] = input_kind
                result["raw_fingerprint"] = raw_fingerprint
                revision = _persist_polished_revision(file_id, result, settings)
                detail = dict(result.get("detail") or {}) | {
                    "revision": revision,
                    "prompt_version": result["prompt_version"],
                }
                return {
                    "value": result["transcript"],
                    "provider": result["provider"],
                    "model": result.get("model"),
                    "detail": detail,
                    "usage": {
                        "input_chars": detail.get(
                            "request_input_chars",
                            detail.get("input_chars", len(transcript.text)),
                        ),
                        "output_chars": detail.get(
                            "response_output_chars", detail.get("output_chars", 0)
                        ),
                        "requests": detail.get("attempts", detail.get("chunks", 1)),
                    },
                }

            transcript, _selected_snapshot = _run_fallback_stage(
                file_id, "correct", StageName.correct, snapshot, run_polish
            )
        except Exception as exc:  # noqa: BLE001 - raw transcript remains usable
            log.exception("Transcript polish failed for %s", file_id)
            errors.append(f"correct: {exc}")

    return errors


def _process_derived_artifacts_claimed(
    file_id: str,
    settings: Settings | None = None,
    *,
    profile_id: int | None = None,
) -> None:
    settings = settings or get_settings()
    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        preserve_transcript = any(
            run.stage in DERIVED_REGENERATION_STAGES
            and run.status != StageStatus.completed
            and (run.detail or {}).get("preserve_transcript")
            for run in row.stage_runs
        )
        requested_template_key = row.note_template_key or settings.pipeline.summary_template
        snapshot = resolve_recording_profile(
            session,
            file_id,
            template_key=requested_template_key,
            explicit_profile_id=profile_id,
        ).to_dict()

    canonical = _load_transcript(file_id, settings)
    if canonical is None or canonical[1] != "local":
        raise ValueError(f"canonical local transcript required for {file_id}")
    transcript, _transcript_source = canonical

    profile_token = _PROFILE_SNAPSHOT.set(snapshot)
    try:
        correction_errors = (
            _run_correction_stage(file_id, settings, snapshot)
            if settings.pipeline.polish and not preserve_transcript else []
        )
        if correction_errors:
            _finish_processing_cycle(file_id, settings, correction_errors, derived_only=True)
            return
        transcript, _transcript_source = _load_transcript(file_id, settings)
        partial_errors = _run_derived_stages(
            file_id,
            settings,
            transcript,
            requested_template_key,
            snapshot,
            force=False,
            explicit_profile_id=profile_id,
        )
        _finish_processing_cycle(
            file_id, settings, partial_errors, derived_only=True,
            preserve_transcript=preserve_transcript,
        )
        log.info(
            "Derived pipeline %s for %s",
            "partial" if partial_errors else "complete",
            file_id,
        )
    finally:
        _PROFILE_SNAPSHOT.reset(profile_token)


def mind_map_rebuild_source(session, row: PlaudFile, settings: Settings) -> SummaryRow | None:
    """Pick the live local note output a mind-map-only rebuild reads from.

    The live map's own recorded source wins; otherwise the recording's
    configured template, then the workspace default. ``auto`` is a selection
    directive, not a template, so it never names a source directly — with
    exactly one live output the choice is still unambiguous.
    """
    live = {
        s.template: s for s in row.summaries if s.source == "local" and s.template != "mind_map"
    }
    if not live:
        return None
    live_map = next(
        (s for s in row.summaries if s.template == "mind_map" and s.source == "local"),
        None,
    )
    recorded = (
        (live_map.template_snapshot or {}).get("source_template_key")
        if live_map is not None
        else None
    )
    for key in (recorded, row.note_template_key, settings.pipeline.summary_template):
        if key and key != "auto" and key in live:
            return live[key]
    if len(live) == 1:
        return next(iter(live.values()))
    return None


def _mind_map_rebuild_inputs(file_id: str, settings: Settings) -> dict:
    """Read the complete immutable rebuild input snapshot in one DB session."""
    from ..note_history import source_summary_provenance

    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        if row is None:
            raise ValueError(f"unknown file {file_id}")
        if any(
            run.stage == StageName.summarize and (run.detail or {}).get("stale")
            for run in row.stage_runs
        ):
            raise ValueError(
                "source notes are out of date; regenerate notes instead of "
                "rebuilding only the mind map"
            )
        source = mind_map_rebuild_source(session, row, settings)
        if source is None:
            raise ValueError(
                f"a live generated note output is required to rebuild the mind map for {file_id}"
            )
        raw = _select_raw_transcript(row, settings)
        if raw is None or raw.source != "local":
            raise ValueError(f"canonical local transcript required for {file_id}")
        revision = row.corrected_transcript_for_source(raw.source)
        if revision is not None:
            transcript = _rehydrate_revision(revision, raw)
        else:
            transcript = _rehydrate_transcript(raw)
        names = {
            speaker.key: speaker.display_name for speaker in row.speakers if speaker.display_name
        }
        transcript = _apply_speaker_display_names(transcript, names)
        lineage = {
            "input_transcript_id": raw.id,
            "input_transcript_revision": revision.revision if revision else 0,
            "input_transcript_source": raw.source,
        }
        source_note = source_summary_provenance(source)
        if source.restored_from_revision:
            source_note["restored_from_revision"] = source.restored_from_revision
        return {
            "template_key": source.template,
            "summary_md": anonymous_summary_content(source),
            "source_note": source_note,
            "transcript": transcript,
            "transcript_lineage": lineage,
            "transcript_guard": lineage | {"speaker_names": names},
            "snapshot": resolve_recording_profile(
                session, file_id, template_key=source.template
            ).to_dict(),
        }


def _process_mind_map_only_claimed(file_id: str, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    if not settings.pipeline.mind_map:
        raise ValueError("the mind map stage is disabled in settings")
    inputs = _mind_map_rebuild_inputs(file_id, settings)
    template_key = inputs["template_key"]
    snapshot = inputs["snapshot"]
    transcript = inputs["transcript"]
    transcript_lineage = inputs["transcript_lineage"]

    profile_token = _PROFILE_SNAPSHOT.set(snapshot)
    partial_errors: list[str] = []
    try:
        try:
            _run_fallback_stage(
                file_id,
                "mind_map",
                StageName.mind_map,
                snapshot,
                _mind_map_operation(
                    file_id,
                    settings,
                    transcript,
                    template_key,
                    transcript_lineage,
                    None,
                    source_input=(inputs["summary_md"], inputs["source_note"]),
                    transcript_guard=inputs["transcript_guard"],
                ),
            )
        except Exception as exc:  # noqa: BLE001 - notes and old map stay usable
            log.exception("Mind map rebuild failed for %s", file_id)
            partial_errors.append(f"mind_map: {exc}")
        _finish_mind_map_cycle(file_id, settings, partial_errors)
        log.info(
            "Mind map rebuild %s for %s",
            "failed" if partial_errors else "complete",
            file_id,
        )
    finally:
        _PROFILE_SNAPSHOT.reset(profile_token)


def _mind_map_source_input(file_id: str, template: str) -> tuple[str | None, dict | None]:
    """Load the live source note content and its immutable provenance together.

    One read keeps them atomic: the recorded provenance (template key/version,
    restored revision, content fingerprint) describes exactly the note content
    handed to the generator, even if a concurrent edit lands afterwards.
    """
    from ..note_history import source_summary_provenance

    with session_scope() as session:
        rows = [
            s
            for s in session.get(PlaudFile, file_id).summaries
            if s.template == template and s.source == "local"
        ]
        if not rows:
            return None, None
        row = rows[-1]
        provenance = source_summary_provenance(row)
        if row.restored_from_revision:
            provenance["restored_from_revision"] = row.restored_from_revision
        return anonymous_summary_content(row), provenance


def _note_speaker_transcript(file_id: str, settings: Settings) -> Transcript:
    """Give generators stable friendly aliases; persistence binds them to keys."""
    from ..store.speakers import speaker_labels

    canonical = _load_transcript(file_id, settings, display_speaker_names=False)
    if canonical is None:
        raise ValueError("a canonical transcript is required for generated speaker bindings")
    if canonical[1] != "local":
        if (
            settings.pipeline.artifact_mode == "migration"
            and settings.pipeline.prefer_cloud_artifacts
        ):
            # Explicit migration keeps its original cloud lineage and labels.
            # Those identities cannot be bound to the local diarization lane.
            return canonical[0]
        raise ValueError("a local canonical transcript is required for generated speaker bindings")
    with session_scope() as session:
        labels = speaker_labels(session, file_id, anonymous=True)
    return _apply_speaker_display_names(canonical[0], labels)


def _mind_map_operation(
    file_id: str,
    settings: Settings,
    transcript: Transcript,
    template_key: str,
    transcript_lineage: dict | None,
    auto_recommendation: dict | None,
    *,
    source_input: tuple[str | None, dict | None] | None = None,
    transcript_guard: dict | None = None,
):
    """Build the fallback-stage operation that generates and persists the mind map.

    Shared by the full derived cycle and the mind-map-only rebuild so both
    record identical stage state, usage, and source-note provenance.
    """

    def run_mind_map(candidate):
        speaker_transcript = _note_speaker_transcript(file_id, settings)
        candidate_settings = _settings_for_stage(settings, candidate, "mind_map")
        candidate_settings.pipeline.summary_template = template_key
        projected_usage = _llm_projected_usage(
            speaker_transcript, candidate_settings, stage="mind_map"
        )
        cost_budget = _cost_guard(file_id, "mind_map", candidate, projected_usage)
        summary_md, source_note = (
            source_input
            if source_input is not None
            else _mind_map_source_input(file_id, template_key)
        )
        if _remote_selection(candidate, "mind_map"):
            result = _run_remote_stage(
                file_id,
                candidate,
                "mind_map",
                [_remote_json_input("transcript", _transcript_payload(speaker_transcript))],
                options={"summary_md": summary_md},
            )
            result.setdefault("provider", "remote-worker")
        else:
            result = mindmap.generate_mind_map(speaker_transcript, candidate_settings, summary_md)
        result["template_snapshot"] = {
            "source_template_key": template_key,
            "source_template_version": summary_templates.get_effective_template(
                template_key
            ).version,
        } | ({"source_note": source_note} if source_note else {})
        _persist_summary(
            file_id,
            result,
            transcript_lineage,
            expected_mind_map_inputs=(
                {
                    "transcript": transcript_guard or transcript_lineage,
                    "source_note": source_note,
                }
                if source_note is not None
                else None
            ),
        )
        return {
            "value": result,
            "provider": result.get("provider"),
            "model": result.get("model"),
            "detail": (result.get("detail", {}))
            | {
                "transcript": transcript_lineage,
                "auto_template": auto_recommendation,
                "speaker_binding_prompt_version": SPEAKER_ATTRIBUTION_PROMPT_VERSION,
                "cost_budget": cost_budget,
            },
            "usage": {
                "input_chars": len(transcript.text),
                "output_chars": len(result.get("content_md") or ""),
                "requests": (
                    (result.get("detail") or {}).get("map_calls", 0)
                    + (result.get("detail") or {}).get("reduce_calls", 0)
                    + 1
                ),
            },
        }

    return run_mind_map


_LINEAGE_KEYS = ("input_transcript_id", "input_transcript_revision", "input_transcript_source")


def outline_is_current(outline_row, lineage: dict | None) -> bool:
    """Whether a stored outline was built from exactly this canonical transcript."""
    return bool(
        outline_row is not None
        and lineage is not None
        and all(getattr(outline_row, key) == lineage.get(key) for key in _LINEAGE_KEYS)
    )


def _has_current_outline(
    file_id: str, lineage: dict | None, method: str, snapshot: dict | None = None
) -> bool:
    """Reuse the live outline only for the same transcript, method and prompt."""
    expected_version = (
        outline_stage.PROMPT_VERSION if method == "llm" else outline_stage.TIME_SLICES_VERSION
    )
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        run = next((item for item in row.stage_runs if item.stage == StageName.outline), None)
        if run is not None and (run.detail or {}).get("stale"):
            return False
        live = row.outlines[-1] if row.outlines else None
        return bool(
            live is not None
            and live.source == "local"
            and live.method == method
            and live.prompt_version == expected_version
            and outline_is_current(live, lineage)
            and (
                method == "time_slices"
                or snapshot is None
                or _profile_stage_matches(live.resolved_profile_snapshot, snapshot, "mind_map")
            )
        )


def _persist_outline(file_id: str, result: dict, lineage: dict | None, settings: Settings) -> int:
    """Insert the next outline revision; earlier revisions stay as history."""
    from ..db.models import Outline

    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        current = None
        raw = _select_raw_transcript(row, settings)
        if raw is not None:
            revision = row.corrected_transcript_for_source(raw.source)
            current = {
                "input_transcript_id": raw.id,
                "input_transcript_revision": revision.revision if revision else 0,
                "input_transcript_source": raw.source,
            }
        if (
            lineage is None
            or current != {key: lineage.get(key) for key in _LINEAGE_KEYS}
            or (
                result.get("detail", {}).get("speaker_names")
                != {
                    speaker.key: speaker.display_name
                    for speaker in row.speakers
                    if speaker.display_name
                }
            )
        ):
            raise RuntimeError(
                "transcript changed while the outline was generated; retry from the current version"
            )
        base = (
            session.get(TranscriptRow, revision.base_transcript_id)
            if revision and revision.base_transcript_id
            else None
        )
        current_transcript = (
            _rehydrate_revision(revision, base) if revision else _rehydrate_transcript(raw)
        )
        _apply_speaker_display_names(
            current_transcript,
            {speaker.key: speaker.display_name for speaker in row.speakers if speaker.display_name},
        )
        if _canonical_digest(current_transcript) != result.get("detail", {}).get("input_digest"):
            raise RuntimeError(
                "transcript changed while the outline was generated; retry from the current version"
            )
        next_revision = max((item.revision for item in row.outlines), default=0) + 1
        session.add(
            Outline(
                file_id=file_id,
                revision=next_revision,
                chapters=list(result["chapters"]),
                method=result["method"],
                source="local",
                provider=result.get("provider"),
                model=result.get("model"),
                prompt_version=result.get("prompt_version"),
                language=result.get("language"),
                resolved_profile_snapshot=_PROFILE_SNAPSHOT.get(),
                detail=dict(result.get("detail") or {}),
                **{key: lineage.get(key) for key in _LINEAGE_KEYS},
            )
        )
        return next_revision


def _outline_profile(snapshot: dict, method: str) -> dict:
    if method == "llm":
        if not (snapshot.get("stages") or {}).get("mind_map"):
            raise ValueError("select a mind-map text provider in the execution profile first")
        return snapshot
    return {
        "stages": {
            "mind_map": {
                "connection": "localplaud:time-slices",
                "provider_type": "localplaud",
                "model": "time-slices",
                "execution_target": "local",
                "data_egress": False,
            }
        },
        "policy": {"no_egress": True},
        "outline_method": "time_slices",
    }


def _outline_operation(
    file_id: str,
    settings: Settings,
    transcript: Transcript,
    transcript_lineage: dict | None,
    method: str,
):
    """Build the fallback-stage operation that generates and persists an outline.

    ``llm`` runs on the text-LLM selection resolved for the mind-map stage (and
    that selection's explicit fallbacks); ``time_slices`` is deterministic and
    is only used when explicitly configured or requested.
    """
    if method not in {"llm", "time_slices"}:
        raise ValueError(f"unknown outline method: {method}")
    if not transcript_lineage or transcript_lineage.get("input_transcript_source") != "local":
        raise ValueError("outline requires a local canonical transcript")

    def run_outline(candidate):
        with session_scope() as session:
            recording = session.get(PlaudFile, file_id)
            duration_ms = recording.duration_ms
            speaker_names = {
                speaker.key: speaker.display_name
                for speaker in recording.speakers
                if speaker.display_name
            }
        cost_budget = None
        if method == "time_slices":
            result = outline_stage.time_slice_outline(transcript, duration_ms=duration_ms)
        else:
            candidate_settings = _settings_for_stage(settings, candidate, "mind_map")
            projected_usage = outline_stage.projected_usage(
                transcript,
                candidate_settings,
                remote=bool(_remote_selection(candidate, "mind_map")),
            )
            cost_budget = _cost_guard(
                file_id,
                "mind_map",
                candidate,
                projected_usage,
                durable_stage=StageName.outline,
            )
            if _remote_selection(candidate, "mind_map"):
                remote_snapshot = copy.deepcopy(candidate)
                remote_snapshot["stages"]["outline"] = remote_snapshot["stages"]["mind_map"]
                result = _run_remote_stage(
                    file_id,
                    remote_snapshot,
                    "outline",
                    [_remote_json_input("transcript", _transcript_payload(transcript))],
                    options={
                        "duration_ms": duration_ms,
                        "prompt_version": outline_stage.PROMPT_VERSION,
                    },
                )
                end_ms = outline_stage._end_ms(outline_stage._segments(transcript), duration_ms)
                outline_stage.validate_chapters(result["chapters"], end_ms)
                valid_starts = {0} | {
                    outline_stage._start_ms(segment) for segment in transcript.segments
                }
                if any(chapter["start_ms"] not in valid_starts for chapter in result["chapters"]):
                    raise ValueError("remote outline returned a non-segment chapter boundary")
                if (
                    result.get("method") != "llm"
                    or result.get("prompt_version") != outline_stage.PROMPT_VERSION
                ):
                    raise ValueError(
                        "remote outline returned incompatible method or prompt version"
                    )
                result["provider"] = "remote-worker"
            else:
                result = outline_stage.generate_outline(
                    transcript, candidate_settings, duration_ms=duration_ms
                )
        result["detail"] = dict(result.get("detail") or {}) | {
            "speaker_names": speaker_names,
            "input_digest": _canonical_digest(transcript),
        }
        revision = _persist_outline(file_id, result, transcript_lineage, settings)
        detail = dict(result.get("detail") or {})
        return {
            "value": result,
            "provider": result.get("provider"),
            "model": result.get("model"),
            "artifact_source": "local",
            "detail": detail
            | {
                "method": result["method"],
                "prompt_version": result.get("prompt_version"),
                "outline_revision": revision,
                "transcript": transcript_lineage,
                "cost_budget": cost_budget,
            },
            "usage": detail.get("usage") or {"input_chars": 0, "output_chars": 0, "requests": 0},
        }

    return run_outline


def claim_outline_rebuild(file_id: str, *, method: str | None = None) -> str:
    """Synchronously reserve a recording for an outline-only rebuild.

    The recording's rollup status is left untouched while the outline runs;
    progress is visible on the outline stage run itself.
    """
    token = _claim_processing(file_id, require_audio=False, mark_processing=False)
    try:
        with processing_claim(file_id, token), session_scope() as session:
            _assert_processing_claim_in_session(session, file_id)
            _set_stage_in_session(
                session,
                file_id,
                StageName.outline,
                StageStatus.pending,
                detail={
                    "outline_only": True,
                    "outline_method": method or get_settings().pipeline.outline_method,
                    "stale": True,
                    "reason": "user requested outline rebuild",
                },
            )
    except Exception:
        _release_processing(file_id, token)
        raise
    return token


@scoped_to_file
def process_outline_only(
    file_id: str,
    settings: Settings | None = None,
    *,
    claim_token: str | None = None,
    method: str | None = None,
) -> None:
    """Regenerate only the outline from the current canonical local transcript.

    ASR, transcript revisions, notes, mind map and index are never touched.
    The previous outline stays as an earlier revision. A failure is recorded on
    the outline stage run only; it never downgrades usable notes.
    """
    settings = settings or get_settings()
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        run = next((run for run in row.stage_runs if run.stage == StageName.outline), None)
        previous_detail = dict(run.detail or {}) if run else {}
    method = method or previous_detail.get("outline_method") or settings.pipeline.outline_method
    token = claim_token or _claim_processing(file_id, require_audio=False, mark_processing=False)
    try:
        with processing_claim(file_id, token):
            _assert_processing_claim(file_id, token)
            error: Exception | None = None
            stage_started = False
            try:
                with session_scope() as session:
                    row = _assert_processing_claim_in_session(session, file_id)
                    _set_stage_in_session(
                        session,
                        file_id,
                        StageName.outline,
                        StageStatus.pending,
                        detail=previous_detail | {"outline_only": True, "outline_method": method},
                    )
                    template_key = row.note_template_key or settings.pipeline.summary_template
                    snapshot = _outline_profile(
                        resolve_recording_profile(
                            session,
                            file_id,
                            template_key=(
                                settings.pipeline.summary_template
                                if template_key == "auto"
                                else template_key
                            ),
                        ).to_dict()
                        if method == "llm"
                        else {},
                        method,
                    )
                canonical = _load_transcript(file_id, settings)
                if canonical is None or canonical[1] != "local":
                    raise ValueError("a local transcript is required before an outline")
                transcript = canonical[0]
                if not transcript.text.strip():
                    raise ValueError("the transcript has no recognizable speech to outline")
                lineage = _transcript_lineage(file_id, settings)
                profile_token = _PROFILE_SNAPSHOT.set(snapshot)
                try:
                    stage_started = True
                    _run_fallback_stage(
                        file_id,
                        "mind_map",
                        StageName.outline,
                        snapshot,
                        _outline_operation(file_id, settings, transcript, lineage, method),
                    )
                finally:
                    _PROFILE_SNAPSHOT.reset(profile_token)
            except PipelineAlreadyRunning:
                raise
            except Exception as exc:  # noqa: BLE001 - recorded on the outline stage
                log.exception("Outline rebuild failed for %s", file_id)
                error = exc
                if not stage_started:
                    _set_stage(file_id, StageName.outline, StageStatus.failed, error=str(exc))
            _finish_outline_cycle(file_id, error, settings, method, previous_detail)
            if error is not None:
                raise error
    finally:
        _release_processing(file_id, token)


def _finish_outline_cycle(
    file_id: str,
    error: Exception | None,
    settings: Settings,
    method: str,
    previous_detail: dict,
) -> None:
    """Let a successful outline rebuild clear a rollup that only it was holding."""
    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        if error is not None:
            run = next(item for item in row.stage_runs if item.stage == StageName.outline)
            count = int(previous_detail.get("outline_retry_count") or 0) + 1
            delay = _retry_delay_seconds(count, settings)
            run.detail = dict(run.detail or {}) | {
                "outline_only": True,
                "outline_method": method,
                "outline_retry_count": count,
                "outline_next_retry_at": (
                    None
                    if delay is None
                    else (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                ),
            }
            return
        if row.status != FileStatus.partial:
            return
        leftover = [
            run
            for run in row.stage_runs
            if run.stage != StageName.outline
            and (
                (run.detail or {}).get("stale")
                or run.status
                in {
                    StageStatus.pending,
                    StageStatus.running,
                    StageStatus.failed,
                    StageStatus.degraded,
                }
            )
        ]
        if not leftover:
            row.status = FileStatus.done
            row.error = None
            reset_pipeline_retry(row)


def _skip_empty_derivatives(file_id: str) -> None:
    """Keep historical artifacts, but never publish guesses from empty text."""
    from ..vocabulary import _mark_derived_stale

    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        from .knowledge_index import reject_active_ask_evidence_mutation

        reject_active_ask_evidence_mutation(session, file_id)
        _mark_derived_stale(session, file_id, reason="no recognizable speech")
        row.generated_title = None
        row.generated_title_provider = None
        row.generated_title_model = None
        row.generated_title_at = None
        for stage in (
            StageName.summarize,
            StageName.mind_map,
            StageName.outline,
            StageName.index,
        ):
            _set_stage_in_session(
                session,
                file_id,
                stage,
                StageStatus.skipped,
                detail={"reason": "no recognizable speech", "no_speech": True, "stale": True},
            )


def _run_derived_stages(
    file_id: str,
    settings: Settings,
    transcript: Transcript | None,
    requested_template_key: str,
    snapshot: dict,
    *,
    force: bool,
    explicit_profile_id: int | None = None,
) -> list[str]:
    """Run transcript-derived stages through the normal durable stage machinery."""
    if transcript is not None and not transcript.text.strip():
        _skip_empty_derivatives(file_id)
        return []
    pcfg = settings.pipeline
    partial_errors: list[str] = []
    note_generation_failed = False
    if transcript is not None:
        from .transcript_quality import TranscriptQualityError, require_usable_transcript

        try:
            require_usable_transcript(transcript)
        except TranscriptQualityError as exc:
            # Preserve existing notes and raw/corrected revisions. Known corrupt ASR
            # cannot become a newly "completed" note, mind map or search index.
            for stage, enabled in (
                (StageName.summarize, pcfg.summarize),
                (StageName.mind_map, pcfg.mind_map),
                (StageName.outline, pcfg.outline),
                (StageName.index, pcfg.index),
            ):
                if enabled:
                    _fail_stage(file_id, stage, exc, degraded=True)
                    partial_errors.append(f"{stage.value}: {exc}")
            return partial_errors
    transcript_lineage = _transcript_lineage(file_id, settings)
    template_key = (
        settings.pipeline.summary_template
        if requested_template_key == "auto"
        else requested_template_key
    )
    auto_recommendation = None
    derived_snapshot = snapshot
    derived_profile_token = None

    try:
        if requested_template_key == "auto":
            from ..template_auto import recommend_template

            with session_scope() as session:
                row = session.get(PlaudFile, file_id)
                auto_recommendation = recommend_template(
                    title=row.display_title,
                    transcript=transcript.text if transcript is not None else "",
                    duration_ms=row.duration_ms,
                )
                template_key = auto_recommendation["key"]
                derived_snapshot = resolve_recording_profile(
                    session,
                    file_id,
                    template_key=template_key,
                    explicit_profile_id=explicit_profile_id,
                ).to_dict()
            derived_profile_token = _PROFILE_SNAPSHOT.set(derived_snapshot)

        if pcfg.summarize and transcript is not None:
            if (
                force
                or not _has_summary(
                    file_id,
                    template_key,
                    derived_snapshot,
                    "summarize",
                    note_quality=settings.pipeline.note_quality,
                )
                or not _has_generated_title(file_id)
            ):
                try:

                    def run_summary(candidate):
                        candidate_settings = _settings_for_stage(settings, candidate, "summarize")
                        candidate_settings.pipeline.summary_template = template_key
                        note_context, note_guard = _note_generation_inputs(
                            file_id, candidate_settings, template_key
                        )
                        note_context["profile_digest"] = hashlib.sha256(
                            json.dumps(candidate, sort_keys=True, default=str).encode()
                        ).hexdigest()
                        if note_guard["transcript_digest"] != _canonical_digest(transcript):
                            raise RuntimeError("逐字稿或說話者已變更，請從目前版本重新產生筆記。")
                        if any(
                            note_guard.get(key) != (transcript_lineage or {}).get(key)
                            for key in (
                                "input_transcript_id",
                                "input_transcript_revision",
                                "input_transcript_source",
                            )
                        ):
                            raise RuntimeError("逐字稿已變更，請從目前版本重新產生筆記。")
                        from ..store.files import _safe_id

                        checkpoint_dir = (
                            Path(candidate_settings.poller.download_dir).parent
                            / "note-checkpoints"
                            / _safe_id(file_id)
                        )
                        speaker_transcript = _note_speaker_transcript(file_id, candidate_settings)
                        projected_usage = _llm_projected_usage(
                            speaker_transcript, candidate_settings
                        )
                        cost_budget = _cost_guard(file_id, "summarize", candidate, projected_usage)
                        if _remote_selection(candidate, "summarize"):
                            result = _run_remote_stage(
                                file_id,
                                candidate,
                                "summarize",
                                [
                                    _remote_json_input(
                                        "transcript", _transcript_payload(speaker_transcript)
                                    )
                                ],
                                options={
                                    "note_prompt_version": summarize.NOTE_PROMPT_VERSION,
                                    "note_context": note_context,
                                    "note_quality": candidate_settings.pipeline.note_quality,
                                    "note_evidence_chunk_chars": candidate_settings.pipeline.note_evidence_chunk_chars,
                                    "note_repair_attempts": candidate_settings.pipeline.note_repair_attempts,
                                    "template": summary_templates.template_snapshot(
                                        summary_templates.get_effective_template(template_key)
                                    ),
                                },
                            )
                            if (result.get("coverage") or {}).get(
                                "note_prompt_version"
                            ) != summarize.NOTE_PROMPT_VERSION:
                                raise RuntimeError("Remote note contract version mismatch")
                            result.setdefault("provider", "remote-worker")
                        else:
                            result = summarize.summarize(
                                speaker_transcript,
                                candidate_settings,
                                context=note_context,
                                checkpoint_dir=checkpoint_dir,
                                progress=lambda value: _update_stage_progress(
                                    file_id, StageName.summarize, value
                                ),
                            )
                        title_repair_calls = 0
                        if not _generated_title_candidate(
                            result.get("title"), result.get("content_md")
                        ):
                            # Notes are already useful even if the independent
                            # title request fails. Persist them before that request.
                            _persist_summary(
                                file_id,
                                result,
                                transcript_lineage,
                                expected_note_inputs=note_guard,
                                note_settings=candidate_settings,
                            )
                            _, note_guard = _note_generation_inputs(
                                file_id, candidate_settings, template_key
                            )
                            if _remote_selection(candidate, "summarize"):
                                from .title_policy import TITLE_PROMPT_VERSION

                                repaired = _run_remote_stage(
                                    file_id,
                                    candidate,
                                    "summarize",
                                    [
                                        _remote_json_input(
                                            "transcript", _transcript_payload(speaker_transcript)
                                        )
                                    ],
                                    options={
                                        "title_only": True,
                                        "title_prompt_version": TITLE_PROMPT_VERSION,
                                    },
                                )
                                if repaired.get("title_prompt_version") != TITLE_PROMPT_VERSION:
                                    raise RuntimeError("Remote title contract version mismatch")
                                result["title"] = repaired.get("title")
                            else:
                                result["title"] = summarize.repair_recording_title(
                                    speaker_transcript,
                                    result.get("content_md") or "",
                                    result.get("title"),
                                    candidate_settings,
                                )
                            title_repair_calls = 1
                        _persist_summary(
                            file_id,
                            result,
                            transcript_lineage,
                            sets_recording_title=True,
                            expected_note_inputs=note_guard,
                            note_settings=candidate_settings,
                        )
                        if not _has_generated_title(file_id):
                            # Two model attempts produced no title. Notes are
                            # complete, so name the recording deterministically
                            # rather than leaving the stage failed for a person.
                            _apply_fallback_title(file_id, result)
                        return {
                            "value": result,
                            "provider": result.get("provider"),
                            "model": result.get("model"),
                            "detail": {
                                "template": result.get("template", "default"),
                                "coverage": result.get("coverage", {}),
                                "transcript": transcript_lineage,
                                "auto_template": auto_recommendation,
                                "speaker_binding_prompt_version": SPEAKER_ATTRIBUTION_PROMPT_VERSION,
                                "title_repair_calls": title_repair_calls,
                                "cost_budget": cost_budget,
                            },
                            "usage": {
                                "input_chars": (result.get("coverage") or {}).get(
                                    "input_chars", len(transcript.text)
                                ),
                                "output_chars": (result.get("coverage") or {}).get(
                                    "output_chars", len(result.get("content_md") or "")
                                ),
                                "requests": (
                                    (result.get("coverage") or {}).get(
                                        "requests",
                                        (
                                            (result.get("coverage") or {}).get("map_calls", 0)
                                            + (result.get("coverage") or {}).get("reduce_calls", 0)
                                            + (result.get("coverage") or {}).get(
                                                "title_repair_calls", 0
                                            )
                                            + 1
                                        ),
                                    )
                                    + title_repair_calls
                                ),
                            },
                        }

                    _run_fallback_stage(
                        file_id,
                        "summarize",
                        StageName.summarize,
                        derived_snapshot,
                        run_summary,
                    )
                except Exception as exc:  # noqa: BLE001 - transcript remains usable
                    log.exception("Summarization failed for %s", file_id)
                    partial_errors.append(f"summarize: {exc}")
                    note_generation_failed = True
            else:
                _finish_stage(
                    file_id,
                    StageName.summarize,
                    artifact_source="local",
                    detail={
                        "reused": True,
                        "template": template_key,
                        "auto_template": auto_recommendation,
                    },
                )
        else:
            _skip_stage(
                file_id,
                StageName.summarize,
                "disabled" if not pcfg.summarize else "no transcript",
            )

        if pcfg.mind_map and note_generation_failed and pcfg.note_quality == "evidence":
            # A rejected regeneration must not make an older, potentially stale
            # note look newly verified by rebuilding a dependent map from it.
            reason = RuntimeError("新版筆記尚未通過產生與核對；保留既有心智圖，待筆記成功後重建。")
            _fail_stage(file_id, StageName.mind_map, reason, degraded=True)
            partial_errors.append(f"mind_map: {reason}")
        elif pcfg.mind_map and transcript is not None:
            if force or not _has_summary(
                file_id,
                "mind_map",
                derived_snapshot,
                "mind_map",
                source_template_key=template_key,
            ):
                try:
                    run_mind_map = _mind_map_operation(
                        file_id,
                        settings,
                        transcript,
                        template_key,
                        transcript_lineage,
                        auto_recommendation,
                    )

                    _run_fallback_stage(
                        file_id,
                        "mind_map",
                        StageName.mind_map,
                        derived_snapshot,
                        run_mind_map,
                    )
                except Exception as exc:  # noqa: BLE001 - transcript/notes stay usable
                    log.exception("Mind map generation failed for %s", file_id)
                    partial_errors.append(f"mind_map: {exc}")
            else:
                _finish_stage(
                    file_id,
                    StageName.mind_map,
                    artifact_source="local",
                    detail={"reused": True},
                )
        else:
            _skip_stage(
                file_id,
                StageName.mind_map,
                "disabled" if not pcfg.mind_map else "no transcript",
            )

        if pcfg.outline and transcript is not None:
            if force or not _has_current_outline(
                file_id, transcript_lineage, pcfg.outline_method, derived_snapshot
            ):
                try:
                    _run_fallback_stage(
                        file_id,
                        "mind_map",
                        StageName.outline,
                        _outline_profile(derived_snapshot, pcfg.outline_method),
                        _outline_operation(
                            file_id,
                            settings,
                            transcript,
                            transcript_lineage,
                            pcfg.outline_method,
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - transcript/notes stay usable
                    log.exception("Outline generation failed for %s", file_id)
                    partial_errors.append(f"outline: {exc}")
            else:
                _finish_stage(
                    file_id,
                    StageName.outline,
                    artifact_source="local",
                    detail={"reused": True},
                )
        else:
            _skip_stage(
                file_id,
                StageName.outline,
                "disabled" if not pcfg.outline else "no transcript",
            )

        if pcfg.index and transcript is not None:
            stable_index_input = _load_transcript(
                file_id,
                settings,
                display_speaker_names=False,
            )
            index_transcript = (
                stable_index_input[0] if stable_index_input is not None else transcript
            )
            if force or not _has_chunks(file_id, derived_snapshot):
                try:

                    def run_index(candidate):
                        candidate_settings = _settings_for_stage(settings, candidate, "embed")
                        projected_usage = {
                            "input_chars": len(index_transcript.text),
                            "input_items": len(index_transcript.segments),
                            "projection": True,
                        }
                        cost_budget = _cost_guard(file_id, "embed", candidate, projected_usage)
                        if _remote_selection(candidate, "embed"):
                            payload = _run_remote_stage(
                                file_id,
                                candidate,
                                "embed",
                                [
                                    _remote_json_input(
                                        "transcript", _transcript_payload(index_transcript)
                                    )
                                ],
                            )
                            model_name = _persist_remote_chunks(
                                file_id, payload, transcript_lineage
                            )
                            provider = "remote-worker"
                        else:
                            model_name = _persist_chunks(
                                file_id,
                                index_transcript,
                                candidate_settings,
                                transcript_lineage,
                            )
                            provider = candidate_settings.embeddings.provider
                        return {
                            "value": model_name,
                            "provider": provider,
                            "model": model_name,
                            "detail": {
                                "transcript": transcript_lineage,
                                "cost_budget": cost_budget,
                            },
                            "usage": {
                                "input_chars": len(index_transcript.text),
                                "input_items": len(index_transcript.segments),
                            },
                        }

                    _run_fallback_stage(
                        file_id, "embed", StageName.index, derived_snapshot, run_index
                    )
                except Exception as exc:  # noqa: BLE001 - notes remain usable
                    log.exception("Indexing failed for %s", file_id)
                    partial_errors.append(f"index: {exc}")
            else:
                _finish_stage(
                    file_id,
                    StageName.index,
                    artifact_source="local",
                    detail={"reused": True},
                )
        else:
            _skip_stage(
                file_id,
                StageName.index,
                "disabled" if not pcfg.index else "no transcript",
            )
    finally:
        if derived_profile_token is not None:
            _PROFILE_SNAPSHOT.reset(derived_profile_token)

    # Note embeddings have their own durable lifecycle. A provider failure must
    # not downgrade the recording or overwrite the transcript index stage.
    try:
        from .knowledge_index import process_file_documents

        active_claim = current_processing_claim()
        if active_claim is None:
            raise PipelineAlreadyRunning(
                f"processing claim for {file_id} is missing before note indexing"
            )
        _assert_processing_claim(file_id, active_claim.token)
        process_file_documents(file_id, settings)
    except PipelineAlreadyRunning:
        raise
    except Exception:  # noqa: BLE001 - documents remain pending/failed for retry
        log.exception("Note knowledge indexing cycle failed for %s", file_id)

    return partial_errors


def _finish_processing_cycle(
    file_id: str, settings: Settings, partial_errors: list[str], *,
    derived_only: bool = False, preserve_transcript: bool = False,
) -> None:
    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        if partial_errors:
            if derived_only:
                for run in row.stage_runs:
                    if run.stage in {
                        StageName.correct,
                        StageName.summarize,
                        StageName.mind_map,
                        StageName.outline,
                        StageName.index,
                    } and run.status in {
                        StageStatus.failed,
                        StageStatus.degraded,
                        StageStatus.pending,
                    }:
                        run.detail = dict(run.detail or {}) | {"derived_only": True}
                        if preserve_transcript and run.stage in DERIVED_REGENERATION_STAGES:
                            run.detail = run.detail | {"preserve_transcript": True}
            row.status = FileStatus.partial
            row.error = "; ".join(partial_errors)[:2000]
            _schedule_pipeline_retry(row, settings)
        else:
            row.status = FileStatus.done
            row.error = None
            if not derived_only and (row.transcription_retry or {}).get("asr_published"):
                row.transcription_retry = None
            reset_pipeline_retry(row)


def _schedule_mind_map_retry(row: PlaudFile, run: StageRun, settings: Settings) -> None:
    detail = dict(run.detail or {})
    count = int(detail.get("mind_map_retry_count") or 0) + 1
    detail["mind_map_retry_count"] = count
    detail["mind_map_last_failure_at"] = datetime.now(UTC).isoformat()
    delay = _retry_delay_seconds(count, settings)
    detail["mind_map_next_retry_at"] = (
        None if delay is None else (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
    )
    run.detail = detail


def _finish_mind_map_cycle(
    file_id: str,
    settings: Settings,
    partial_errors: list[str],
) -> None:
    """Terminal rollup for a mind-map-only cycle.

    Unlike a full cycle, the untouched stages never got a chance to clear or
    re-record their own failures — so a clean rebuild must not roll the file
    up to ``done`` while another stage is still failed.
    """
    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        if partial_errors:
            row.status = FileStatus.partial
            row.error = "; ".join(partial_errors)[:2000]
            run = next(item for item in row.stage_runs if item.stage == StageName.mind_map)
            # The file columns remain the daemon's due-queue index, but the
            # narrow rebuild gets an independent failure budget. The prior
            # file-wide backoff remains untouched throughout.
            _schedule_mind_map_retry(row, run, settings)
            return
        leftover = []
        for run in row.stage_runs:
            if run.stage == StageName.mind_map:
                continue
            stale = bool((run.detail or {}).get("stale"))
            incomplete = run.status in {
                StageStatus.pending,
                StageStatus.running,
                StageStatus.failed,
            }
            if stale or incomplete:
                reason = run.error or ("out of date" if stale else "not complete")
                leftover.append(f"{run.stage.value}: {reason}")
        if leftover:
            row.status = FileStatus.partial
            row.error = "; ".join(leftover)[:2000]
        else:
            row.status = FileStatus.done
            row.error = None


def _load_transcript(
    file_id: str,
    settings: Settings,
    *,
    display_speaker_names: bool = True,
) -> tuple[Transcript, str] | None:
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            return None
        selected = _select_raw_transcript(row, settings)
        selected_source = selected.source if selected is not None else "local"
        # Corrections only win in the same provenance lane selected by artifact
        # mode. A cloud-derived edit never satisfies independent mode.
        corrected = row.corrected_transcript_for_source(selected_source)
        if corrected is not None:
            base = (
                session.get(TranscriptRow, corrected.base_transcript_id)
                if corrected.base_transcript_id is not None
                else None
            )
            transcript = _rehydrate_revision(corrected, base)
            names = {
                speaker.key: speaker.display_name
                for speaker in row.speakers
                if speaker.display_name
            }
            if display_speaker_names:
                transcript = _apply_speaker_display_names(transcript, names)
            return transcript, corrected.source
        if selected is None:
            return None
        transcript = _rehydrate_transcript(selected)
        names = {
            speaker.key: speaker.display_name for speaker in row.speakers if speaker.display_name
        }
        if display_speaker_names:
            transcript = _apply_speaker_display_names(transcript, names)
        return transcript, selected.source


def _load_raw_transcript(
    file_id: str, settings: Settings, *, local_only: bool = False,
) -> Transcript | None:
    """Load the immutable transcript lane without applying canonical revisions."""
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            return None
        selected = row.local_transcript if local_only else _select_raw_transcript(row, settings)
        return _rehydrate_transcript(selected) if selected is not None else None


def _transcript_lineage(file_id: str, settings: Settings) -> dict | None:
    """Identify the exact canonical transcript input used by derived stages."""
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            return None
        raw = _select_raw_transcript(row, settings)
        if raw is None:
            return None
        revision = row.corrected_transcript_for_source(raw.source)
        return {
            "input_transcript_id": raw.id,
            "input_transcript_revision": revision.revision if revision else 0,
            "input_transcript_source": raw.source,
        }


# Connection settings that bound how a call runs, not what it produces. Changing a
# timeout or quota reserve must not discard completed paid work.
_EXECUTION_ONLY_KEYS = frozenset(
    {
        "timeout_seconds",
        "retry_attempts",
        "retry_base_seconds",
        "retry_max_seconds",
        "retry_concurrency",
        "retry_queue_seconds",
        "quota_guard",
        "quota_reserve_percent",
        "quota_call_headroom_percent",
        "quota_check_timeout_seconds",
        "quota_executable",
        "quota_codex_home",
        "quota_account_id",
        "policy_file",
    }
)
# Chunk budgets only shape the stage that uses them.
_STAGE_IRRELEVANT_KEYS = {
    "correct": frozenset({"summary_chunk_chars"}),
    "summarize": frozenset({"polish_chunk_chars"}),
    "mind_map": frozenset({"polish_chunk_chars"}),
}


def _comparable_selection(selection, stage: str):
    if not isinstance(selection, dict):
        return selection
    # A quality-floor verdict describes eligibility, not how the artifact was made.
    selection = {key: value for key, value in selection.items() if key != "quality_resolution"}
    if isinstance(selection.get("alias_resolution"), dict):
        # The alias's target model matters; an unrelated policy revision does not.
        # An unknown target never matches, so an unreadable policy cannot vouch
        # for an existing artifact.
        selection["alias_resolution"] = selection["alias_resolution"].get("model") or object()
    if not isinstance(selection.get("configuration"), dict):
        return selection
    ignored = _EXECUTION_ONLY_KEYS | _STAGE_IRRELEVANT_KEYS.get(stage, frozenset())
    return selection | {
        "configuration": {
            key: value for key, value in selection["configuration"].items() if key not in ignored
        }
    }


def _profile_stage_matches(existing: dict | None, current: dict, stage: str) -> bool:
    existing_selection = _comparable_selection(
        ((existing or {}).get("stages") or {}).get(stage), stage
    )
    return any(
        existing_selection
        == _comparable_selection((candidate.get("stages") or {}).get(stage), stage)
        for candidate in candidate_snapshots(current, stage)
    )


def _has_summary(
    file_id: str,
    template: str,
    snapshot: dict | None = None,
    profile_stage: str | None = None,
    source_template_key: str | None = None,
    note_quality: str | None = None,
) -> bool:
    expected_version = (
        None
        if template == "mind_map"
        else summary_templates.get_effective_template(template).version
    )
    source_template_version = (
        summary_templates.get_effective_template(source_template_key).version
        if source_template_key is not None
        else None
    )
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        stage = StageName.mind_map if template == "mind_map" else StageName.summarize
        run = next((item for item in row.stage_runs if item.stage == stage), None)
        if run is not None and (run.detail or {}).get("stale"):
            return False
        return any(
            s.template == template
            and s.source == "local"
            and (template == "mind_map" or (s.template_version or 1) == expected_version)
            and (
                template == "mind_map"
                or ((s.template_snapshot or {}).get("execution") or {}).get("version")
                == summarize.NOTE_PROMPT_VERSION
                and ((s.template_snapshot or {}).get("execution") or {}).get("note_quality")
                == (note_quality or get_settings().pipeline.note_quality)
            )
            and (
                snapshot is None
                or profile_stage is None
                or _profile_stage_matches(s.resolved_profile_snapshot, snapshot, profile_stage)
            )
            and (
                source_template_key is None
                or (
                    (s.template_snapshot or {}).get("source_template_key") == source_template_key
                    and (s.template_snapshot or {}).get("source_template_version")
                    == source_template_version
                )
            )
            for s in row.summaries
        )


def _load_summary_md(file_id: str, template: str) -> str | None:
    with session_scope() as session:
        rows = [
            s.content_md
            for s in session.get(PlaudFile, file_id).summaries
            if s.template == template and s.source == "local"
        ]
        return rows[-1] if rows else None


def _has_chunks(file_id: str, snapshot: dict) -> bool:
    from ..db.models import Chunk

    with session_scope() as session:
        row = session.query(Chunk).filter(Chunk.file_id == file_id).first()
        return row is not None and _profile_stage_matches(
            row.resolved_profile_snapshot, snapshot, "embed"
        )


def _persist_transcript(file_id: str, transcript: Transcript) -> dict[str, str]:
    with session_scope() as session:
        _assert_processing_claim_in_session(session, file_id)
        return _persist_transcript_in_session(session, file_id, transcript)


def _persist_transcript_in_session(session, file_id: str, transcript: Transcript) -> dict[str, str]:
    speaker_mapping: dict[str, str] = {}
    from .knowledge_index import reject_active_ask_evidence_mutation

    reject_active_ask_evidence_mutation(session, file_id)
    # Preserve imported Plaud transcripts for comparison/migration. Only the
    # canonical local ASR result is replaced. User corrections
    # (TranscriptRevision rows) are never deleted here — edits survive
    # re-ASR; their base pointer is detached instead (SET NULL semantics,
    # applied explicitly because SQLite FK enforcement is off by default).
    replaced_ids = list(
        session.scalars(
            select(TranscriptRow.id).where(
                TranscriptRow.file_id == file_id, TranscriptRow.source == "local"
            )
        )
    )
    previous_rows = list(
        session.scalars(
            select(TranscriptRow).where(
                TranscriptRow.file_id == file_id, TranscriptRow.source == "local"
            )
        )
    )
    for previous in previous_rows:
        if speaker_keys_from_segments(previous.segments or []):
            capture_speaker_evidence(session, file_id, previous.segments or [])
    if replaced_ids:
        session.execute(
            update(TranscriptRevision)
            .where(TranscriptRevision.base_transcript_id.in_(replaced_ids))
            .values(base_transcript_id=None)
        )
        session.execute(delete(TranscriptRow).where(TranscriptRow.id.in_(replaced_ids)))
    segments = [asdict(s) for s in transcript.segments]
    if speaker_keys_from_segments(segments):
        speaker_mapping = reconcile_speaker_labels(session, file_id, segments)
    session.add(
        TranscriptRow(
            file_id=file_id,
            provider=transcript.provider,
            model=transcript.model,
            language=transcript.language,
            has_speakers=transcript.has_speakers,
            source="local",
            text=transcript.text,
            segments=segments,
            resolved_profile_snapshot=_PROFILE_SNAPSHOT.get(),
        )
    )
    # Register stable speaker identities; existing display names are kept.
    sync_speakers(session, file_id, speaker_keys_from_segments(segments))
    return speaker_mapping


def _persist_aligned_transcript(file_id: str, transcript: Transcript) -> None:
    """Update timing in place so forced alignment preserves ASR identity and edits."""
    with session_scope() as session:
        _assert_processing_claim_in_session(session, file_id)
        from .knowledge_index import reject_active_ask_evidence_mutation

        reject_active_ask_evidence_mutation(session, file_id)
        row = session.scalar(
            select(TranscriptRow)
            .where(TranscriptRow.file_id == file_id, TranscriptRow.source == "local")
            .order_by(TranscriptRow.id.desc())
        )
        if row is None:
            raise ValueError("forced alignment requires a persisted local transcript")
        if _immutable_text_key(transcript.text) != _immutable_text_key(row.text):
            raise ValueError("forced alignment cannot replace immutable ASR text")
        segments = [asdict(segment) for segment in transcript.segments]
        row.segments = segments
        row.has_speakers = transcript.has_speakers
        if (snapshot := _PROFILE_SNAPSHOT.get()) is not None:
            row.resolved_profile_snapshot = snapshot
        sync_speakers(session, file_id, speaker_keys_from_segments(segments))


def _immutable_text_key(value: str) -> str:
    """Compare ASR content across segment regrouping without losing characters."""
    return "".join(value.split())


def _persist_diarized_transcript(file_id: str, transcript: Transcript) -> dict[str, str]:
    """Update speaker evidence in place and invalidate speaker-derived artifacts."""
    with session_scope() as session:
        _assert_processing_claim_in_session(session, file_id)
        from .knowledge_index import reject_active_ask_evidence_mutation

        reject_active_ask_evidence_mutation(session, file_id)
        row = session.scalar(
            select(TranscriptRow)
            .where(TranscriptRow.file_id == file_id, TranscriptRow.source == "local")
            .order_by(TranscriptRow.id.desc())
        )
        if row is None:
            raise ValueError("diarization requires a persisted local transcript")
        if _immutable_text_key(transcript.text) != _immutable_text_key(row.text):
            raise ValueError("diarization cannot replace immutable ASR text")

        previous_segments = list(row.segments or [])
        if speaker_keys_from_segments(previous_segments):
            capture_speaker_evidence(session, file_id, previous_segments)
        segments = [asdict(segment) for segment in transcript.segments]
        speaker_mapping = reconcile_speaker_labels(session, file_id, segments)
        changed = segments != previous_segments or row.has_speakers != transcript.has_speakers
        row.segments = segments
        row.has_speakers = transcript.has_speakers
        if (snapshot := _PROFILE_SNAPSHOT.get()) is not None:
            row.resolved_profile_snapshot = snapshot
        sync_speakers(session, file_id, speaker_keys_from_segments(segments))
        if changed:
            from ..vocabulary import _mark_derived_stale

            _mark_derived_stale(session, file_id, reason="diarization")
        return speaker_mapping


def _correction_degradation(detail: dict) -> dict:
    """Snapshot fields recording segments a correction left uncorrected."""
    polish_ids = list(detail.get("truncated_segment_ids") or [])
    review = detail.get("review") if isinstance(detail.get("review"), dict) else {}
    review_ids = list(review.get("truncated_segment_ids") or [])
    if not polish_ids and not review_ids:
        return {}
    return {"correction_degraded": {"polish": polish_ids, "review": review_ids}}


def _degradation_detail(snapshot: dict | None) -> dict:
    """Stage-detail fields for a reused revision's recorded degradation."""
    degraded = (snapshot or {}).get("correction_degraded")
    if not isinstance(degraded, dict):
        return {}
    detail: dict = {}
    if degraded.get("polish"):
        detail["truncated_segment_ids"] = list(degraded["polish"])
        detail["kept_truncated_segments"] = len(degraded["polish"])
    if degraded.get("review"):
        detail["review"] = {"truncated_segment_ids": list(degraded["review"])}
    return detail


def _persist_polished_revision(file_id: str, result: dict, settings: Settings) -> int:
    from ..vocabulary import _mark_derived_stale

    transcript: Transcript = result["transcript"]
    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        from .knowledge_index import reject_active_ask_evidence_mutation

        reject_active_ask_evidence_mutation(session, file_id)
        raw = _select_raw_transcript(row, settings)
        if raw is None or raw.source != "local":
            raise ValueError("AI polish requires a local raw transcript")
        current = row.corrected_transcript_for_source("local")
        # Text correction may follow acoustic cleanup, but a later resume must
        # never treat its intentionally shorter structure as corrupt and fall
        # back to raw ASR, reviving the removed hallucinated speech.
        acoustic_base = result.get("input_kind", current.kind if current else None) in {
            "speech_cleanup",
            "speech_retranscribe",
            "ai_polish_after_speech",
        }
        next_revision = max((item.revision for item in row.transcript_revisions), default=0) + 1
        session.add(
            TranscriptRevision(
                file_id=file_id,
                base_transcript_id=raw.id,
                revision=next_revision,
                source="local",
                segments=[asdict(segment) for segment in transcript.segments],
                text=transcript.text,
                has_speakers=transcript.has_speakers,
                note=f"AI polished with {result['provider']}/{result.get('model') or 'default'}",
                kind="ai_polish_after_speech" if acoustic_base else "ai_polish",
                provider=result["provider"],
                model=result.get("model"),
                prompt_version=result["prompt_version"],
                resolved_profile_snapshot=dict(_PROFILE_SNAPSHOT.get() or {})
                | {
                    "correction_input": {
                        "revision": result.get("input_revision"),
                        "kind": result.get("input_kind"),
                        "raw_sha256": result.get("raw_fingerprint"),
                    },
                }
                | _correction_degradation(result.get("detail") or {}),
            )
        )
        _mark_derived_stale(session, file_id, reason="ai_polish")
    return next_revision


def _clean_generated_title(raw: object) -> str | None:
    """Normalise an LLM summary title into a recording title: drop markdown
    heading marks and wrapping quotes/brackets, collapse whitespace, convert
    to Traditional Chinese, and cap length. Returns None when nothing usable."""
    from ..zh import to_traditional
    from .title_policy import has_template_title_leak

    if not raw or not str(raw).strip():
        return None
    text = str(raw).strip().lstrip("#").strip()
    for opening, closing in (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("『", "』")):
        if len(text) >= 2 and text.startswith(opening) and text.endswith(closing):
            text = text[len(opening) : -len(closing)].strip()
            break
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = " ".join(text.split())
    text = to_traditional(text) or ""
    boilerplate = (
        "以下是",
        "以下為",
        "根據您提供",
        "根據你提供",
        "這段對話",
        "這段文字",
        "這是一段",
    )
    # Older adapters occasionally returned the template/processing-step name
    # instead of a recording-specific title.  A non-empty value is not enough:
    # these labels tell the user nothing about the recording and must be
    # regenerated from the primary Plaud template.
    folded = text.casefold().rstrip(":：").strip()
    low_information_heading = (
        folded.startswith("speaker_")
        or folded.startswith("transcript ")
        or folded.startswith("coverage notes")
        or folded.startswith("consolidated coverage")
        or folded in _GENERIC_GENERATED_TITLES
    )
    transcript_quality_placeholder = any(
        marker in folded for marker in ("逐字稿", "轉錄", "转录", "transcript")
    ) and any(
        marker in folded
        for marker in (
            "內容異常",
            "内容异常",
            "品質異常",
            "質量異常",
            "质量异常",
            "無法可靠",
            "无法可靠",
            "cannot be reliably",
            "quality issue",
        )
    )
    generic_summary_suffix = folded.endswith(
        (
            "會議重點摘要",
            "会议重点摘要",
            "會談重點摘要",
            "会谈重点摘要",
            "討論重點摘要",
            "讨论重点摘要",
        )
    )
    non_space_chars = {char for char in folded if not char.isspace()}
    repeated_noise = len(folded) >= 8 and len(non_space_chars) <= 2
    unbalanced_quotes = any(
        text.count(opening) != text.count(closing)
        for opening, closing in (("“", "”"), ("「", "」"), ("『", "』"))
    )
    if (
        len(text) > 80
        or text.startswith(boilerplate)
        or low_information_heading
        or transcript_quality_placeholder
        or generic_summary_suffix
        or repeated_noise
        or unbalanced_quotes
        or has_template_title_leak(text)
    ):
        return None
    return text or None


def _generated_title_candidate(title: object, content_md: object = None) -> str | None:
    """Extract a title from an AI artifact, even when it omitted ``title``.

    Providers occasionally return useful Markdown but forget the separate title
    field. Prefer an explicit title, then a Markdown heading. Arbitrary prose is
    deliberately not promoted: older small-model summaries often began with
    "以下是根據…" and that boilerplate became an unusable 100-character title.
    """
    from .title_policy import has_template_title_leak

    if has_template_title_leak(title):
        return None
    explicit = _clean_generated_title(title)
    if explicit:
        return explicit
    lines = [line.strip() for line in str(content_md or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith("#") and line.lstrip("#").startswith(" "):
            candidate = _clean_generated_title(line)
            if candidate:
                return candidate
    return None


def _fallback_title_text(result: dict, started_at: datetime | None) -> str:
    """Deterministic title from the note body, else the recording date."""
    for line in str(result.get("content_md") or "").splitlines():
        text = line.strip().lstrip("#-*• ").strip()
        if len(text) < 6 or text.startswith(("自動覆核", "[[")):
            continue
        text = re.split(r"[。！？!?；;:：]", text)[0].strip()
        if 6 <= len(text) <= 60:
            return text
    if started_at is not None:
        return started_at.astimezone().strftime("%Y-%m-%d %H:%M 錄音")
    return "未命名錄音"


def _apply_fallback_title(file_id: str, result: dict) -> None:
    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        if _clean_generated_title(row.generated_title):
            return
        started = (
            datetime.fromtimestamp(row.start_time_ms / 1000, tz=UTC) if row.start_time_ms else None
        )
        row.generated_title = _fallback_title_text(result, started)
        row.generated_title_provider = "fallback"
        row.generated_title_model = None
        row.generated_title_at = datetime.now(UTC)
        log.warning("Recording %s named by deterministic fallback title", file_id)


def _has_generated_title(file_id: str) -> bool:
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        return bool(row and _clean_generated_title(row.generated_title))


def _ensure_generated_title(
    file_id: str,
    transcript: Transcript,
    settings: Settings,
    snapshot: dict,
) -> bool:
    """Best-effort title generation at the transcript durability boundary."""
    if not transcript.text.strip():
        return False
    if _has_generated_title(file_id):
        return True
    title_settings = _settings_for_stage(settings, snapshot, "summarize")
    try:
        title = _clean_generated_title(
            summarize.generate_recording_title(transcript, title_settings)
        )
    except Exception:  # noqa: BLE001 - later summary remains an independent retry path
        log.exception("Initial AI title generation failed for %s", file_id)
        return False
    if not title:
        log.warning("Initial AI title generation returned no usable title for %s", file_id)
        return False
    selected = (snapshot.get("stages") or {}).get("summarize") or {}
    with session_scope() as session:
        row = _assert_processing_claim_in_session(session, file_id)
        # Preserve a valid title if another resumable path populated it while
        # the provider call was in flight.
        if _clean_generated_title(row.generated_title):
            return True
        row.generated_title = title
        row.generated_title_provider = selected.get("provider_type") or title_settings.llm.provider
        provider_config = getattr(
            title_settings.llm,
            str(title_settings.llm.provider).replace("-", "_"),
            None,
        )
        row.generated_title_model = selected.get("model") or getattr(provider_config, "model", None)
        row.generated_title_at = datetime.now(UTC)
    return True


def _apply_generated_title(
    session,
    file_id: str,
    result: dict,
    template: str,
    *,
    primary_summary: bool = False,
) -> None:
    """Populate the recording's generated title from a primary AI note.

    The pipeline's Auto-selected primary template is allowed to set the title,
    as is the configured default template for compatibility. Secondary notes do
    not rename a recording. A manual ``local_title`` remains display-preferred,
    but every transcript still gets a separate generated-title artifact with
    provider/model provenance.
    """
    if not primary_summary and template != get_settings().pipeline.summary_template:
        return
    title = _generated_title_candidate(result.get("title"), result.get("content_md"))
    if not title:
        return
    row = session.get(PlaudFile, file_id)
    if row is None:
        return
    row.generated_title = title
    row.generated_title_provider = result.get("provider")
    row.generated_title_model = result.get("model")
    row.generated_title_at = datetime.now(UTC)


def _canonical_digest(transcript: Transcript | None) -> str:
    payload = asdict(transcript) if transcript else None
    if payload is not None:
        # Runtime/VAD diagnostics live on StageRun, not in persisted transcript
        # content. They must not look like an edit after rehydrating the same ASR.
        payload.pop("processing_metadata", None)
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _note_guard(session, row: PlaudFile, settings: Settings, template: str) -> dict:
    from ..note_history import fingerprint_digest

    raw = _select_raw_transcript(row, settings)
    revision = row.corrected_transcript_for_source(raw.source) if raw else None
    base = (
        (
            session.get(TranscriptRow, revision.base_transcript_id)
            if revision.base_transcript_id
            else None
        )
        if revision
        else raw
    )
    canonical = (
        (_rehydrate_revision(revision, base) if revision else _rehydrate_transcript(raw))
        if raw
        else None
    )
    names = {s.key: s.display_name for s in row.speakers if s.display_name}
    if canonical is not None:
        canonical = _apply_speaker_display_names(canonical, names)
    return {
        "transcript_digest": _canonical_digest(canonical),
        "template": template,
        "input_transcript_id": raw.id if raw else None,
        "input_transcript_revision": revision.revision if revision else 0,
        "input_transcript_source": raw.source if raw else None,
        "speaker_names": {s.key: s.display_name for s in row.speakers if s.display_name},
        "notes": sorted(
            (s.id, fingerprint_digest(s))
            for s in row.summaries
            if s.template == template and s.source == "local"
        ),
    }


def _note_generation_inputs(file_id: str, settings: Settings, template: str) -> tuple[dict, dict]:
    from ..preferences import get_workspace_preferences

    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        tz = get_workspace_preferences(session)["timezone"]
        guard = _note_guard(session, row, settings, template)
        recorded_at = (
            datetime.fromtimestamp(row.start_time_ms / 1000, ZoneInfo(tz)).isoformat()
            if row.start_time_ms is not None
            else None
        )
        return {
            "file_id": file_id,
            "recorded_at": recorded_at,
            "timezone": tz,
            **{key: value for key, value in guard.items() if key.startswith("input_transcript_")},
        }, guard


def _persist_summary(
    file_id: str,
    result: dict,
    lineage: dict | None = None,
    *,
    expected_mind_map_inputs: dict | None = None,
    expected_note_inputs: dict | None = None,
    note_settings: Settings | None = None,
    sets_recording_title: bool = False,
) -> None:
    from ..note_history import (
        archive_summary,
        content_fingerprint,
        fingerprint_digest,
    )

    template = result.get("template", "default")
    if template != "mind_map":
        from ..note_presentation import without_playback_citations

        result = {**result, "content_md": without_playback_citations(result["content_md"])}
    with session_scope() as session:
        lock_cost_budget(session, file_id)
        _assert_processing_claim_in_session(session, file_id)
        if expected_note_inputs is not None:
            file_row = session.get(PlaudFile, file_id)
            if (
                file_row is None
                or _note_guard(session, file_row, note_settings or get_settings(), template)
                != expected_note_inputs
            ):
                raise RuntimeError(
                    "逐字稿、說話者或筆記已在生成期間變更；保留現有版本，請重新產生。"
                )
        if expected_mind_map_inputs is not None:
            file_row = session.get(PlaudFile, file_id)
            transcript_guard = expected_mind_map_inputs.get("transcript") or {}
            raw = _select_raw_transcript(file_row, get_settings()) if file_row else None
            revision = (
                file_row.corrected_transcript_for_source(raw.source)
                if file_row is not None and raw is not None
                else None
            )
            current_transcript = {
                "input_transcript_id": raw.id if raw is not None else None,
                "input_transcript_revision": revision.revision if revision is not None else 0,
                "input_transcript_source": raw.source if raw is not None else None,
            }
            expected_lineage = {
                key: transcript_guard.get(key)
                for key in (
                    "input_transcript_id",
                    "input_transcript_revision",
                    "input_transcript_source",
                )
            }
            current_names = {
                speaker.key: speaker.display_name
                for speaker in (file_row.speakers if file_row is not None else [])
                if speaker.display_name
            }
            expected_names = transcript_guard.get("speaker_names", current_names)
            source_note = expected_mind_map_inputs.get("source_note") or {}
            source = session.scalar(
                select(SummaryRow).where(
                    SummaryRow.file_id == file_id,
                    SummaryRow.template == source_note.get("template"),
                    SummaryRow.source == "local",
                )
            )
            source_matches = source is not None and fingerprint_digest(source) == source_note.get(
                "content_fingerprint"
            )
            source_stage_stale = any(
                run.stage == StageName.summarize and bool((run.detail or {}).get("stale"))
                for run in (file_row.stage_runs if file_row is not None else [])
            )
            if (
                current_transcript != expected_lineage
                or current_names != expected_names
                or not source_matches
                or source_stage_stale
            ):
                raise RuntimeError(
                    "mind map inputs changed during rebuild; retry from the current transcript and notes"
                )
        replacement = SummaryRow(
            file_id=file_id,
            template=template,
            template_version=result.get("template_version"),
            template_snapshot=result.get("template_snapshot"),
            title=result.get("title"),
            content_md=result.get("content_md", ""),
            llm_provider=result.get("provider"),
            model=result.get("model"),
            source="local",
            **(lineage or {}),
            resolved_profile_snapshot=_PROFILE_SNAPSHOT.get(),
        )
        from ..note_speakers import bind_generated_summary

        bind_generated_summary(session, replacement)
        displaced = list(
            session.scalars(
                select(SummaryRow)
                .where(
                    SummaryRow.file_id == file_id,
                    SummaryRow.template == template,
                    SummaryRow.source == "local",
                )
                .order_by(SummaryRow.id)
            )
        )
        from .knowledge_index import lock_summary_for_mutation

        displaced = [
            locked
            for row in displaced
            if (locked := lock_summary_for_mutation(session, row.id, file_id)) is not None
        ]
        replacement_fingerprint = content_fingerprint(replacement)
        for row in displaced:
            # Preserve the outgoing version before it leaves the live slot.
            archive_summary(
                session,
                row,
                reason="regenerated",
                replacement_fingerprint=replacement_fingerprint,
            )
            session.delete(row)
        # Two-step flush keeps the delete ahead of the insert so the
        # one-live-row-per-template constraint never trips mid-transaction.
        session.flush()
        session.add(replacement)
        session.flush()
        _apply_generated_title(
            session,
            file_id,
            result | {"title": replacement.title, "content_md": replacement.content_md},
            template,
            primary_summary=sets_recording_title,
        )
        if template == get_settings().pipeline.summary_template:
            try:
                from .tagging import apply_tags

                # Tags were extracted on the summary's host (the WSL worker) and
                # ride back in the result; applying them here is DB-only.
                apply_tags(session, file_id, result.get("tags"))
            except Exception:  # noqa: BLE001 - tagging must never fail a summary
                log.exception("auto-tagging failed for %s", file_id)
        from .knowledge_index import sync_summary_document

        sync_summary_document(session, replacement, allow_running_stage=True)
        from ..note_history import _mark_dependent_mind_map_stale, retire_legacy_notes

        _mark_dependent_mind_map_stale(session, replacement)
        # A current-template note now exists, so notes left under retired template
        # keys (an older model's English "Default" note, for instance) stop appearing
        # beside it. They are archived as versions, not deleted.
        if template in summary_templates.TEMPLATES:
            retire_legacy_notes(session, file_id)


def _persist_chunks(
    file_id: str,
    transcript: Transcript,
    settings: Settings,
    lineage: dict | None = None,
) -> str | None:
    chunks = index.build_chunks(transcript)
    if not chunks:
        return None
    blobs, model_name, dim = index.embed_chunks(chunks, settings)
    with session_scope() as session:
        _assert_processing_claim_in_session(session, file_id)
        from .knowledge_index import reject_active_ask_evidence_mutation

        reject_active_ask_evidence_mutation(session, file_id)
        session.execute(delete(Chunk).where(Chunk.file_id == file_id))
        for i, (c, blob) in enumerate(zip(chunks, blobs, strict=True)):
            session.add(
                Chunk(
                    file_id=file_id,
                    idx=i,
                    text=c["text"],
                    start=c["start"],
                    end=c["end"],
                    speaker=c["speaker"],
                    embedding_model=model_name,
                    dim=dim,
                    embedding=blob,
                    **(lineage or {}),
                    resolved_profile_snapshot=_PROFILE_SNAPSHOT.get(),
                )
            )
    return model_name


def _persist_remote_chunks(file_id: str, payload: dict, lineage: dict | None = None) -> str:
    chunks = payload.get("chunks", [])
    vectors = payload.get("vectors_base64", [])
    if len(chunks) != len(vectors):
        raise ValueError("remote embedding artifact has mismatched chunks and vectors")
    profile_snapshot = _PROFILE_SNAPSHOT.get() or {}
    model_name = _validate_remote_returned_model(payload, profile_snapshot, "embed")
    dim = payload.get("dim")
    with session_scope() as session:
        _assert_processing_claim_in_session(session, file_id)
        from .knowledge_index import reject_active_ask_evidence_mutation

        reject_active_ask_evidence_mutation(session, file_id)
        session.execute(delete(Chunk).where(Chunk.file_id == file_id))
        for idx, (chunk, encoded) in enumerate(zip(chunks, vectors, strict=True)):
            session.add(
                Chunk(
                    file_id=file_id,
                    idx=idx,
                    text=chunk["text"],
                    start=chunk.get("start"),
                    end=chunk.get("end"),
                    speaker=chunk.get("speaker"),
                    embedding_model=model_name,
                    dim=dim,
                    embedding=base64.b64decode(encoded),
                    **(lineage or {}),
                    resolved_profile_snapshot=profile_snapshot,
                )
            )
    return model_name


def _recently_transcribed(row: PlaudFile, settings: Settings, now: datetime) -> bool:
    """Whether a recording's local transcription is recent enough to keep retrying.

    ``auto_process_untranscribed_only`` pauses historical backfills. A recording
    admitted under that filter still owns its bounded retries, including resume
    after a restart interrupted it, until its local transcription ages out of
    ``untranscribed_only_retry_hours``.
    """
    hours = settings.pipeline.untranscribed_only_retry_hours
    if hours <= 0:
        return False
    for run in row.stage_runs:
        if run.stage != StageName.transcribe or run.status != StageStatus.completed:
            continue
        completed = run.completed_at
        if completed is None:
            continue
        if completed.tzinfo is None:
            completed = completed.replace(tzinfo=UTC)
        return now - completed <= timedelta(hours=hours)
    return False


def _pending_scope(
    row: PlaudFile, settings: Settings, now: datetime, *, resuming: bool = False
) -> str | None:
    """Return the currently eligible processing scope for a queued recording.

    The daemon builds a bounded batch before it starts expensive work.  A retry
    can be deferred or claimed while an earlier item in that batch is running,
    so every item must pass this same eligibility check again immediately before
    execution.
    """
    if processing_claim_active(row, now=now):
        return None
    if row.transcription_retry is not None:
        return "transcription_retry" if _transcription_retry_ready(row, settings, now) else None
    outline_run = next((run for run in row.stage_runs if run.stage == StageName.outline), None)
    if (
        outline_run is not None
        and (outline_run.detail or {}).get("outline_only")
        and outline_run.status != StageStatus.completed
    ):
        detail = outline_run.detail or {}
        due = _retry_snapshot_datetime(detail.get("outline_next_retry_at"))
        if row.is_trash or _retry_not_due(
            int(detail.get("outline_retry_count") or 0), due, settings, now
        ):
            return None
        return "outline"
    if row.status not in (FileStatus.downloaded, FileStatus.error, FileStatus.partial):
        return None
    if (
        settings.pipeline.auto_process_untranscribed_only
        and (
            row.local_transcript is not None
            or any(
                run.stage == StageName.transcribe and run.status == StageStatus.completed
                for run in row.stage_runs
            )
        )
        and not _recently_transcribed(row, settings, now)
    ):
        return None
    threshold_ms = settings.pipeline.auto_skip_threshold_ms()
    if (
        threshold_ms is not None
        and not row.process_overlong
        and row.duration_ms is not None
        and row.duration_ms >= threshold_ms
        and not any(
            run.stage == StageName.transcribe and run.status == StageStatus.completed
            for run in row.stage_runs
        )
    ):
        # Recordings at/over the device's length cap are treated as accidental:
        # they never enter the automatic queue before ASR has been done. Manual
        # Reprocess calls process_file directly and is unaffected; once a
        # transcript exists the remaining stages are allowed to finish.
        return None

    derived_stages = {
        StageName.correct,
        StageName.summarize,
        StageName.mind_map,
        StageName.outline,
        StageName.index,
    }
    derived_only = any(
        run.stage in derived_stages
        and bool((run.detail or {}).get("derived_only"))
        and run.status != StageStatus.completed
        for run in row.stage_runs
    )
    # A pending mind-map-only rebuild retries at that same narrow scope — unless
    # a broader derived regeneration is also pending, which supersedes it.
    mind_map_only = not derived_only and any(
        run.stage == StageName.mind_map
        and bool((run.detail or {}).get("mind_map_only"))
        and run.status != StageStatus.completed
        for run in row.stage_runs
    )
    # A normal ingestion can finish speech and fail later without having been
    # explicitly queued as derived-only. Resume from its local transcript even
    # after the audio cache is evicted; never infer this from cloud artifacts.
    if not derived_only and not mind_map_only and row.local_transcript is not None:
        speech_runs = [
            run
            for run in row.stage_runs
            if run.stage
            in {StageName.convert, StageName.transcribe, StageName.align, StageName.diarize}
        ]
        derived_only = (
            any(
                run.stage == StageName.transcribe and run.status == StageStatus.completed
                for run in speech_runs
            )
            and all(
                run.status in {StageStatus.completed, StageStatus.skipped} for run in speech_runs
            )
            and any(
                run.stage in derived_stages and run.status != StageStatus.completed
                for run in row.stage_runs
            )
        )
    if row.status != FileStatus.downloaded:
        if mind_map_only:
            map_run = next(
                run
                for run in row.stage_runs
                if run.stage == StageName.mind_map and bool((run.detail or {}).get("mind_map_only"))
            )
            detail = map_run.detail or {}
            scoped_count = int(detail.get("mind_map_retry_count") or 0)
            scoped_due = _retry_snapshot_datetime(detail.get("mind_map_next_retry_at"))
            if _retry_not_due(scoped_count, scoped_due, settings, now):
                return None
        # A manual batch Resume resets only the general pipeline deadline.
        elif not resuming and _retry_not_due(
            row.pipeline_retry_count or 0,
            (
                row.pipeline_next_retry_at.replace(tzinfo=UTC)
                if row.pipeline_next_retry_at is not None
                and row.pipeline_next_retry_at.tzinfo is None
                else row.pipeline_next_retry_at
            ),
            settings,
            now,
        ):
            return None
    if row.audio_path is None and not (derived_only or mind_map_only):
        return None
    return "derived" if derived_only else ("mind_map" if mind_map_only else "full")


def transcription_retry_stopped(row: PlaudFile, settings: Settings) -> bool:
    """A fresh explicit request (or a crash before a recorded failure) needs no budget."""
    count = row.pipeline_retry_count or 0
    return count > 0 and row.pipeline_next_retry_at is None and (
        count >= settings.pipeline.retry_max_attempts
    )


def _transcription_retry_ready(row: PlaudFile, settings: Settings, now: datetime) -> bool:
    due = row.pipeline_next_retry_at
    return (
        not row.is_trash
        and (settings.pipeline.transcribe or bool(row.transcription_retry.get("asr_published")))
        and bool(row.audio_path and Path(row.audio_path).is_file())
        and not transcription_retry_stopped(row, settings)
        and (due is None or not _retry_not_due(0, due, settings, now))
    )


def _retry_not_due(count: int, due: datetime | None, settings: Settings, now: datetime) -> bool:
    """Whether a failed recording must keep waiting.

    Past the fast retry budget a recording keeps a slow cadence unless that
    cadence is disabled; a missing deadline past the budget means it stopped.
    """
    if due is not None:
        return (due if due.tzinfo is not None else due.replace(tzinfo=UTC)) > now
    # No deadline past the budget means the recording stopped (the slow cadence
    # is disabled, or it failed before this policy existed). It stays stopped
    # until a manual Resume or an explicit recovery queue schedules it.
    return count >= settings.pipeline.retry_max_attempts


def _pending_query():
    """Scan eligibility metadata in batches without fetching recording payloads."""
    return select(PlaudFile).options(
        load_only(
            PlaudFile.id, PlaudFile.status, PlaudFile.is_trash, PlaudFile.audio_path,
            PlaudFile.processing_token, PlaudFile.processing_lease_until,
            PlaudFile.transcription_retry, PlaudFile.process_overlong, PlaudFile.duration_ms,
            PlaudFile.pipeline_retry_count, PlaudFile.pipeline_next_retry_at,
            PlaudFile.pipeline_last_failure_at, PlaudFile.created_at, PlaudFile.start_time_ms,
        ),
        selectinload(PlaudFile.stage_runs).load_only(
            StageRun.stage, StageRun.status, StageRun.completed_at, StageRun.detail,
        ),
        selectinload(PlaudFile.transcripts).load_only(TranscriptRow.source),
    )


def new_recordings_waiting(session, settings: Settings, now: datetime) -> bool:
    """Check eligible new audio again at dispatch time, not just at batch creation."""
    rows = session.scalars(
        _pending_query().where(
            PlaudFile.status == FileStatus.downloaded,
            PlaudFile.is_trash.is_(False),
        )
    ).yield_per(64)
    return any(_pending_scope(row, settings, now) is not None for row in rows)


def process_pending(
    settings: Settings | None = None,
    limit: int | None = None,
    force: bool = False,
    *,
    explicit_transcription_only: bool = False,
) -> int:
    """Process fresh downloads first, then due failed/partial retries.

    Work runs up to ``pipeline.concurrency`` at a time. ``limit`` bounds a daemon
    batch; ``None`` drains all currently eligible work. Returns the count that
    reached either complete or usable-partial state.
    """
    settings = settings or get_settings()
    now = datetime.now(UTC)
    with session_scope() as session:
        queued = PlaudFile.transcription_retry.is_not(None)
        if not explicit_transcription_only:
            queued = or_(
                queued,
                PlaudFile.status.in_([FileStatus.downloaded, FileStatus.error, FileStatus.partial]),
                PlaudFile.stage_runs.any(
                    (StageRun.stage == StageName.outline)
                    & StageRun.status.in_(
                        [StageStatus.pending, StageStatus.failed, StageStatus.running]
                    )
                ),
            )

        def timestamp(value: datetime | None) -> float:
            if value is None:
                return 0.0
            if value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
            return value.timestamp()

        def queue_key(row, scope) -> tuple[int, float, float, str]:
            # Fresh downloads always outrank retries. Retry timestamps are
            # recent by construction (a due backoff is near "now"), so ranking
            # purely by event time let a churning retry backlog starve a new
            # recording that carries its older start time.
            if row.status == FileStatus.downloaded:
                event_time = (
                    row.start_time_ms / 1000
                    if row.start_time_ms is not None
                    else timestamp(row.created_at)
                )
                fresh_tiebreak = 1
            elif scope == "mind_map":
                map_run = next(run for run in row.stage_runs if run.stage == StageName.mind_map)
                detail = map_run.detail or {}
                event_time = timestamp(
                    _retry_snapshot_datetime(
                        detail.get("mind_map_next_retry_at")
                        or detail.get("mind_map_last_failure_at")
                    )
                )
                fresh_tiebreak = 0
            else:
                event_time = timestamp(
                    row.pipeline_next_retry_at or row.pipeline_last_failure_at or row.created_at
                )
                fresh_tiebreak = 0
            # A new recording must retain priority after its first failure.
            # Backoff determines eligibility, not which recording is newest.
            recording_time = row.start_time_ms / 1000 if row.start_time_ms is not None else 0
            return fresh_tiebreak, recording_time, event_time, row.id

        # Keep at most one batch per group. A due derived/mind-map job can
        # reserve all but one slot for non-full work even if it ranks last.
        full, other = [], []
        has_fresh = has_narrow = False
        for row in session.scalars(_pending_query().where(queued)).yield_per(64):
            scope = _pending_scope(row, settings, now)
            if scope is None:
                continue
            has_fresh |= row.status == FileStatus.downloaded
            has_narrow |= scope in {"derived", "mind_map"}
            group = full if scope == "full" else other
            job = (row.id, scope, (row.transcription_retry or {}).get("id"))
            candidate = (queue_key(row, scope), job)
            if limit is None or limit < 0:
                group.append(candidate)
            elif len(group) < limit:
                heapq.heappush(group, candidate)
            else:
                heapq.heappushpop(group, candidate)

        if limit is not None and limit >= 2 and not has_fresh and full and has_narrow:
            selected = [max(full), *sorted(other, reverse=True)[: limit - 1]]
        else:
            selected = sorted(full + other, reverse=True)[:limit]
        jobs = [job for _, job in selected]
    if not jobs:
        return 0

    workers = max(1, settings.pipeline.concurrency)
    claim_owner = current_processing_owner()

    from ..maintenance import get_gate

    def _execute_pending(job: tuple[str, str, str | None]) -> bool:
        with processing_owner(claim_owner):
            fid, scope, retry_id = job
            try:
                # The batch may have waited behind minutes of ASR/LLM work.
                # Re-read durable state so a newly deferred or claimed item is
                # not executed from a stale in-memory queue snapshot.
                with session_scope() as session:
                    row = session.scalar(_pending_query().where(PlaudFile.id == fid))
                    if row is None or _pending_scope(row, settings, datetime.now(UTC)) != scope:
                        return False
                    if (
                        not explicit_transcription_only
                        and row.status != FileStatus.downloaded
                        and new_recordings_waiting(session, settings, datetime.now(UTC))
                    ):
                        return False
                if scope == "derived":
                    process_derived_artifacts(fid, settings)
                elif scope == "mind_map":
                    process_mind_map_only(fid, settings)
                elif scope == "outline":
                    process_outline_only(fid, settings)
                elif scope == "transcription_retry":
                    process_file(fid, settings, expected_retry_id=retry_id)
                else:
                    process_file(fid, settings, force=force)
                return True
            except Exception:  # noqa: BLE001
                return False  # error already recorded on the row

    def _run(job):
        return get_gate().queued(_execute_pending, job)

    if workers == 1:
        return sum(_run(job) for job in jobs)

    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    # Each job keeps the caller's workspace; pool threads start without it.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(contextvars.copy_context().run, _run, job) for job in jobs]
    return sum(future.result() for future in futures)
