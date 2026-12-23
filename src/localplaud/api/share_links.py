"""Revocable public read-only recording share links."""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import select

from ..db.models import FileStatus, PlaudFile, ShareLink, StageName
from ..db.session import session_scope
from ..i18n import catalog, translator
from ..markdown import render_markdown
from ..preferences import get_workspace_preferences
from ..store.speakers import speaker_labels
from .media import audio_file_response

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["markdown"] = render_markdown

_SPEAKER_COLORS = (
    "#F14349",
    "#007AFF",
    "#16A34A",
    "#8F53ED",
    "#0891B2",
    "#DB2777",
    "#CA8A04",
    "#EA580C",
)


class ShareLinkOptions(BaseModel):
    """What a public link exposes. Plaud-imported artifacts stay opt-in."""

    audio: bool = True
    transcript: bool = True
    notes: bool = True
    plaud_artifacts: bool = False


class ShareLinkUpdate(BaseModel):
    options: ShareLinkOptions = ShareLinkOptions()


def _options(link: ShareLink | None) -> ShareLinkOptions:
    return ShareLinkOptions(**(link.options or {})) if link is not None else ShareLinkOptions()


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not Found")


def _visible_recording(session, file_id: str) -> PlaudFile:
    recording = session.get(PlaudFile, file_id)
    if recording is None or recording.is_trash:
        raise _not_found()
    return recording


def _active_link(session, file_id: str) -> ShareLink | None:
    return session.scalar(
        select(ShareLink)
        .where(ShareLink.file_id == file_id, ShareLink.revoked_at.is_(None))
        .order_by(ShareLink.created_at.desc())
        .limit(1)
    )


def _public_link(session, token: str) -> ShareLink:
    link = session.scalar(
        select(ShareLink)
        .join(PlaudFile, PlaudFile.id == ShareLink.file_id)
        .where(
            ShareLink.token == token,
            ShareLink.revoked_at.is_(None),
            PlaudFile.is_trash.is_(False),
        )
    )
    if link is None:
        raise _not_found()
    return link


def _url(request: Request, token: str) -> str:
    return f"{str(request.base_url).rstrip('/')}/share/{token}"


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _link_payload(request: Request, link: ShareLink | None) -> dict:
    return {
        "active": link is not None,
        "url": _url(request, link.token) if link is not None else None,
        "created_at": _iso(link.created_at) if link is not None else None,
        "last_used_at": _iso(link.last_used_at) if link is not None else None,
        "options": _options(link).model_dump(),
    }


def _recorded_at(start_time_ms: int | None, preferences: dict) -> str:
    """Plaud's share header shows a plain `YYYY-MM-DD HH:MM:SS` stamp."""
    if not start_time_ms:
        return ""
    value = datetime.fromtimestamp(start_time_ms / 1000, tz=UTC).astimezone(
        ZoneInfo(preferences["timezone"])
    )
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _duration_human(duration_ms: int | None, locale: str) -> str:
    seconds = int((duration_ms or 0) // 1000)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if locale == "zh-Hant-TW":
        parts = [f"{hours}小時"] if hours else []
        return " ".join(parts + [f"{minutes}分鐘", f"{seconds}秒"])
    parts = [f"{hours} hr"] if hours else []
    return " ".join(parts + [f"{minutes} min", f"{seconds} sec"])


def _duration_clock(duration_ms: int | None) -> str:
    seconds = int((duration_ms or 0) // 1000)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


@router.post("/api/files/{file_id}/share-link")
def create_share_link(
    request: Request, file_id: str, payload: ShareLinkUpdate | None = None
) -> dict:
    with session_scope() as session:
        _visible_recording(session, file_id)
        link = _active_link(session, file_id)
        if link is None:
            link = ShareLink(
                id=str(uuid.uuid4()),
                file_id=file_id,
                token=secrets.token_urlsafe(32),
            )
            session.add(link)
            session.flush()
        if payload is not None:
            link.options = payload.options.model_dump()
        return _link_payload(request, link)


@router.get("/api/files/{file_id}/share-link")
def get_share_link(request: Request, file_id: str) -> dict:
    with session_scope() as session:
        _visible_recording(session, file_id)
        return _link_payload(request, _active_link(session, file_id))


@router.delete("/api/files/{file_id}/share-link")
def revoke_share_link(file_id: str) -> dict:
    with session_scope() as session:
        _visible_recording(session, file_id)
        link = _active_link(session, file_id)
        if link is not None:
            link.revoked_at = datetime.now(UTC)
    return {"ok": True}


@router.api_route("/share/{token}", methods=["GET", "HEAD"], response_class=HTMLResponse)
def public_share(request: Request, token: str):
    with session_scope() as session:
        link = _public_link(session, token)
        recording = link.file
        options = _options(link)
        segments: list = []
        transcript_imported = False
        if options.transcript:
            corrected = recording.corrected_transcript_for_source("local")
            raw_transcript = recording.local_transcript
            if corrected is not None or raw_transcript is not None:
                segments = list((corrected or raw_transcript).segments)
            elif options.plaud_artifacts and recording.plaud_transcript is not None:
                imported = recording.plaud_transcript
                corrected_imported = recording.corrected_transcript_for_source(imported.source)
                segments = list((corrected_imported or imported).segments)
                transcript_imported = True
        names = speaker_labels(session, recording.id)
        speaker_colors: dict[str, str] = {}
        for segment in segments:
            speaker = segment.get("speaker")
            if speaker and speaker not in speaker_colors:
                speaker_colors[speaker] = _SPEAKER_COLORS[len(speaker_colors) % len(_SPEAKER_COLORS)]
        stale_stages = {
            run.stage for run in recording.stage_runs if (run.detail or {}).get("stale")
        }
        notes: list[dict] = []
        if options.notes:
            ordered = sorted(recording.summaries, key=lambda item: (item.template, item.id))
            notes = [
                {
                    "title": (summary.template_snapshot or {}).get("name") or summary.title,
                    "template": summary.template,
                    "content_md": summary.content_md,
                    "imported": False,
                }
                for summary in ordered
                if summary.source == "local"
                and summary.input_transcript_source not in {"cloud", "plaud"}
                and not (
                    (summary.template == "mind_map" and StageName.mind_map in stale_stages)
                    or (summary.template != "mind_map" and StageName.summarize in stale_stages)
                )
            ]
            if options.plaud_artifacts:
                notes += [
                    {
                        "title": (summary.template_snapshot or {}).get("name") or summary.title,
                        "template": summary.template,
                        "content_md": summary.content_md,
                        "imported": True,
                    }
                    for summary in ordered
                    if summary.source in {"cloud", "plaud"}
                ]
        # Generated notes often start with the same title as the recording.
        # Remove only that exact leading heading, leaving the stored note intact.
        for note in notes:
            if note["title"] == recording.display_title:
                note["title"] = None
            first, _, rest = note["content_md"].lstrip().partition("\n")
            if first.strip() == f"# {recording.display_title}" and rest.strip():
                note["content_md"] = rest
        preferences = get_workspace_preferences(session)
        link.last_used_at = datetime.now(UTC)
        context = {
            "recording": {
                "title": recording.display_title,
                "recorded_at": _recorded_at(recording.start_time_ms, preferences),
                "duration_human": _duration_human(
                    recording.duration_ms, preferences["locale"]
                ),
                "duration_clock": _duration_clock(recording.duration_ms),
                "has_audio": options.audio
                and (
                    bool(recording.audio_path and Path(recording.audio_path).exists())
                    or (
                        (recording.origin or "plaud") == "plaud"
                        and recording.status == FileStatus.done
                        and recording.local_transcript is not None
                    )
                ),
            },
            "show_transcript": options.transcript,
            "show_notes": options.notes,
            "transcript_imported": transcript_imported,
            "segments": segments,
            "speaker_names": names,
            "speaker_colors": speaker_colors,
            "notes": notes,
            "audio_url": f"/share/{token}/audio",
            "workspace_preferences": preferences,
            "translations": catalog(preferences["locale"]),
            "t": translator(preferences["locale"]),
        }
    return templates.TemplateResponse(request=request, name="share.html", context=context)


@router.get("/share/{token}/audio")
def public_share_audio(token: str, download: bool = False):
    from ..imports import ensure_plaud_audio

    with session_scope() as session:
        link = _public_link(session, token)
        if not _options(link).audio:
            raise _not_found()
        file_id = link.file_id
        title = link.file.display_title if link.file is not None else None
    try:
        path = ensure_plaud_audio(file_id)
    except Exception as exc:  # noqa: BLE001 - public links do not expose provider details
        raise _not_found() from exc
    if not path.is_file():
        raise _not_found()
    if not download:
        return audio_file_response(path)
    # Anyone who can play the audio can save it, so offer it as a named download.
    stem = "".join(" " if ch in '\\/:*?"<>|' or ord(ch) < 32 else ch for ch in title or "")
    return audio_file_response(path, filename=f"{stem.strip() or 'recording'}{path.suffix}")
