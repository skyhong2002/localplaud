"""FastAPI app — browse recordings, read transcripts/summaries, search, ask."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from html import escape
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import aliased, lazyload, selectinload
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..ask_skills import get_ask_skill, list_ask_skills
from ..ask_threads import thread_to_dict
from ..automations import DEFAULT_AUTOMATION_TEMPLATE_KEY, rule_sentence
from ..config import get_settings
from ..date_filters import calendar_date_ms, normalize_calendar_date, resolve_date_scope
from ..db.models import (
    AskThread,
    AutomationRule,
    AutomationRun,
    BrowserSession,
    Chunk,
    ExecutionProfile,
    FileStatus,
    Folder,
    ImportRun,
    NoteTemplate,
    Notification,
    PlaudFile,
    RecordingProfileOverride,
    Speaker,
    StageAttempt,
    StageName,
    StageRun,
    StageStatus,
    Summary,
    SummaryRevision,
    Tag,
    Transcript,
    TranscriptRevision,
    UserNote,
    UserNoteRevision,
    VocabularyTerm,
    recording_tags,
)
from ..db.session import init_db, session_scope
from ..error_redaction import sanitize_error
from ..i18n import SUPPORTED_LOCALES, catalog_script, translator
from ..maintenance import tracked_submit, tracked_thread
from ..markdown import render_markdown as _render_markdown
from ..markdown import render_markdown_blocks as _render_markdown_blocks
from ..note_history import content_fingerprint, restore_summary_version
from ..preferences import (
    get_workspace_preferences,
    save_workspace_preferences,
    validate_timezone,
)
from ..remote.server import resume_pending_jobs
from ..remote.server import router as worker_router
from ..store.files import _safe_id
from ..store.speakers import display_names, speaker_keys_from_segments, speaker_labels
from ..worker.recovery import DERIVED_REGENERATION_STAGES as _DERIVED_REGENERATION_STAGES
from ..worker.recovery import mark_derived_stale as _mark_derived_stale
from .accounts import router as accounts_router
from .automations import router as automations_router
from .backups import router as backups_router
from .completion_feed import PATH as completion_path
from .completion_feed import router as completion_router
from .imports import capture_draft_scope
from .imports import router as imports_router
from .integrations import router as integrations_router
from .media import audio_file_response
from .note_templates import _item as note_template_item
from .note_templates import router as note_templates_router
from .notes import router as notes_router
from .outline import router as outline_router
from .providers import router as providers_router
from .share_links import router as share_links_router
from .static_assets import (
    NO_STORE,
    PRIVATE_IMMUTABLE,
    PRIVATE_REVALIDATE,
    StaticAssets,
    keeps_own_cache_policy,
)
from .storage import router as storage_router
from .system import router as system_router
from .ui import dur_short, failure_label
from .ui import register as register_ui_helpers
from .upload_limits import UploadBodyLimitMiddleware
from .vocabulary import router as vocabulary_router

_HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(_HERE / "templates"))
register_ui_helpers(templates.env)
_NOTE_SOURCE_LABELS = {
    "manual": "Created by you",
    "ask": "Saved from Ask",
    "generated_summary": "Editable generated copy",
}


def _note_source_label(source_type: str) -> str:
    return _NOTE_SOURCE_LABELS.get(source_type, "Editable note")


def _escape_like_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@asynccontextmanager
async def _lifespan(app: FastAPI):
    from ..maintenance import get_gate
    maintenance = get_gate()
    if not getattr(app.state, "database_initialized", False):
        init_db()
    from ..db.tenancy import system_scope
    from ..imports import recover_interrupted_imports

    with system_scope():
        recover_interrupted_imports()
    with session_scope() as session:
        auto_process = get_workspace_preferences(session)["auto_process_new_recordings"]
    if (auto_process and not getattr(app.state, "managed_daemon", False)
            and maintenance.request() is None):
        tracked_thread(target=resume_pending_jobs, daemon=True).start()
    owns_reporter = maintenance.reporter is None
    if owns_reporter:
        maintenance.start_reporting("main")
    maintenance.serving = True
    try:
        yield
    finally:
        maintenance.serving = False
        if owns_reporter:
            maintenance.wait_for_idle()
            maintenance.close()


app = FastAPI(title="localplaud", docs_url="/api/docs", lifespan=_lifespan)
# Register before _auth_gate below: the last middleware added runs first, so
# unauthorized requests are rejected before the upload body is consumed.
app.add_middleware(UploadBodyLimitMiddleware)
app.include_router(completion_router)
app.include_router(accounts_router)
app.include_router(providers_router)
app.include_router(vocabulary_router)
app.include_router(note_templates_router)
app.include_router(notes_router)
app.include_router(outline_router)
app.include_router(imports_router)
app.include_router(integrations_router)
app.include_router(automations_router)
app.include_router(backups_router)
app.include_router(storage_router)
app.include_router(worker_router)
app.include_router(system_router)
app.include_router(share_links_router)

_static = _HERE / "static"
if _static.exists():
    app.mount("/static", StaticAssets(directory=str(_static)), name="static")

_SESSION_COOKIE = "localplaud_session"
_ANDROID_ASSET_LINKS = "/.well-known/assetlinks.json"


def _session_hash(token: str, secret: str) -> str:
    return hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _browser_session(token: str | None, secret: str | None) -> BrowserSession | None:
    if not token or not secret:
        return None
    now = datetime.now(UTC)
    with session_scope() as session:
        row = session.scalar(
            select(BrowserSession).where(
                BrowserSession.token_hash == _session_hash(token, secret),
                BrowserSession.expires_at > now,
            )
        )
        if row and now - _aware(row.last_seen_at) >= timedelta(minutes=5):
            row.last_seen_at = now
        if row:
            session.flush()
            session.expunge(row)
        return row


def _safe_next(value: str | None) -> str:
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


def _is_browser_navigation(request: Request) -> bool:
    return request.method == "GET" and "text/html" in request.headers.get("accept", "")


def _wants_error_page(request: Request) -> bool:
    path = request.url.path
    return (
        _is_browser_navigation(request)
        and request.headers.get("sec-fetch-dest", "document") in {"document", "iframe"}
        and not re.search(r"text/html[^,]*;\s*q=0(?:\.0*)?\s*(?:[,;]|$)", request.headers["accept"])
        and request.headers.get("hx-request", "").lower() != "true"
        and path not in {"/api", "/audio"}
        and not path.startswith(("/api/", "/audio/", "/static/"))
        and "/export/" not in path
        and not re.fullmatch(r"/share/[^/]+/audio", path)
    )


def _error_page(request: Request, status: int) -> Response:
    path = request.url.path
    public = path == "/share" or path.startswith("/share/")
    # Never look up a workspace by a failed share token. A server error must
    # also render without depending on a working database.
    if public or status == 500:
        chinese = request.headers.get("accept-language", "").lower().startswith("zh")
        locale = "zh-Hant-TW" if chinese else "en"
    else:
        with session_scope() as session:
            locale = get_workspace_preferences(session)["locale"]
    return templates.TemplateResponse(
        request=request,
        name="error.html",
        status_code=status,
        headers={"Cache-Control": NO_STORE, "X-Robots-Tag": "noindex, nofollow"},
        context={
            "status": status,
            "public": public,
            "recording": path.startswith("/file/"),
            "locale": locale,
            "t": translator(locale),
        },
    )


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code in {403, 404, 500} and _wants_error_page(request):
        return _error_page(request, exc.status_code)
    return await http_exception_handler(request, exc)


@app.exception_handler(500)
async def _server_error(request: Request, exc: Exception):
    if _wants_error_page(request):
        return _error_page(request, 500)
    return Response("Internal Server Error", status_code=500, media_type="text/plain")


def _missing_recording(request: Request) -> Response:
    if _wants_error_page(request):
        return _error_page(request, 404)
    return HTMLResponse("Not found", status_code=404)


def _login_context(next_path: str, error: bool) -> dict:
    from ..db.tenancy import DEFAULT_WORKSPACE_ID, workspace_scope

    # Signed-out pages use the server's (original workspace's) locale.
    with workspace_scope(DEFAULT_WORKSPACE_ID), session_scope() as session:
        preferences = get_workspace_preferences(session)
    return {
        "next": _safe_next(next_path),
        "error": error,
        "workspace_preferences": preferences,
        "t": translator(preferences["locale"]),
    }


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    """Protect the Web App with a revocable opaque session and APIs with a token."""
    response = await _gate_request(request, call_next)
    # Login redirects and 401/403 rejections never reach a route, so mark them
    # here too: nothing this private instance serves belongs in a search index.
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    # One cache policy for every auth mode: pages, fragments, API, audio,
    # exports, share links and /sw.js are never stored. Only successful
    # /static and /i18n responses keep the caching their route chose.
    if not keeps_own_cache_policy(request.url.path, response):
        response.headers["Cache-Control"] = NO_STORE
    return response


async def _gate_request(request: Request, call_next):
    settings = get_settings().api
    if request.url.path == completion_path:
        # This single read-only route validates its own scoped machine credential.
        response = await call_next(request)
        response.headers["Vary"] = "Authorization"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response
    if settings.accounts_enabled:
        from .accounts import gate

        response = await gate(request, call_next)
        if not keeps_own_cache_policy(request.url.path, response):
            response.headers.setdefault("Vary", "Cookie")
        response.headers["Referrer-Policy"] = "same-origin"
        return response
    token = settings.auth_token
    login_password = settings.login_password
    public_paths = {"/healthz", "/login", "/favicon.ico", "/robots.txt", "/sw.js", _ANDROID_ASSET_LINKS}
    public_share = request.url.path.startswith("/share/")
    if (
        (token or login_password)
        and request.url.path not in public_paths
        and not public_share
        and not request.url.path.startswith("/static/")
        and not request.url.path.startswith("/api/worker/v1")
    ):
        supplied = request.headers.get("x-auth-token") or request.query_params.get("token")
        bearer = request.headers.get("authorization", "")
        if bearer.lower().startswith("bearer "):
            supplied = bearer[7:]
        token_ok = bool(token and supplied and hmac.compare_digest(supplied, token))
        browser_session = (
            _browser_session(request.cookies.get(_SESSION_COOKIE), settings.session_secret)
            if login_password
            else None
        )
        session_ok = bool(browser_session)
        request.state.browser_session_id = browser_session.id if browser_session else None
        if not token_ok and not session_ok:
            if login_password:
                next_path = request.url.path
                if request.url.query:
                    next_path += f"?{request.url.query}"
                login_url = f"/login?next={quote(next_path, safe='')}"
                if request.headers.get("hx-request", "").lower() == "true":
                    return Response(status_code=401, headers={"HX-Redirect": login_url})
                if _is_browser_navigation(request):
                    return RedirectResponse(url=login_url, status_code=303)
            return JSONResponse({"error": "unauthorized"}, status_code=401)
    response = await call_next(request)
    if public_share:
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


# User-initiated assistant fetchers, not bulk crawlers or training bots.
_ASSISTANT_FETCHERS = ("ChatGPT-User", "Claude-User", "Perplexity-User", "MistralAI-User")
_ROBOTS_TXT = (
    "".join(f"User-agent: {agent}\n" for agent in _ASSISTANT_FETCHERS)
    + "Allow: /share/\nDisallow: /\n\nUser-agent: *\nDisallow: /\n"
)


@app.get("/robots.txt", include_in_schema=False)
def robots() -> Response:
    """Keep crawlers out, but let assistants fetch share links a user hands them.

    User-triggered fetchers such as ChatGPT-User honour robots.txt, so a blanket
    disallow made shared recordings unreadable when pasted into an assistant.
    Share pages still send ``noindex`` so nothing ends up in search results.
    """
    return Response(_ROBOTS_TXT, media_type="text/plain")


def _i18n_script_url(locale: str) -> str | None:
    script = catalog_script(locale)
    return f"/i18n/{locale}.js?v={script[1]}" if script else None


@app.get("/i18n/{locale}.js", include_in_schema=False)
def i18n_catalog(locale: str, v: str | None = None) -> Response:
    """Serve the browser translation catalog once instead of inlining it per page.

    A request carrying the current content version is immutable and cached for a
    year; any other request revalidates, so an upgrade never serves stale copy.
    The catalog sits behind the session gate, so browsers may cache it but
    shared caches may not.
    """
    script = catalog_script(locale)
    if script is None:
        return Response(status_code=404)
    body, version = script
    cache = PRIVATE_IMMUTABLE if v == version else PRIVATE_REVALIDATE
    return Response(
        body,
        media_type="text/javascript",
        headers={"Cache-Control": cache, "ETag": f'"{version}"'},
    )


@lru_cache(maxsize=1)
def _service_worker_script() -> str | None:
    from .ui import asset_version

    worker = _static / "sw.js"
    if not worker.exists():
        return None
    source = worker.read_text()
    digest = hashlib.sha256(asset_version().encode())
    for name in ("sw.js", "offline.html", "logo.svg", "favicon.svg"):
        path = _static / name
        if path.exists():
            digest.update(path.read_bytes())
    return source.replace("__LP_VERSION__", digest.hexdigest()[:12])


@app.get(_ANDROID_ASSET_LINKS, include_in_schema=False)
def android_asset_links() -> JSONResponse:
    fingerprints = get_settings().api.android_signing_fingerprints
    if not fingerprints:
        raise HTTPException(404)
    return JSONResponse([{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {
            "namespace": "android_app",
            "package_name": "org.localplaud.android",
            "sha256_cert_fingerprints": fingerprints,
        },
    }])


@app.get("/sw.js", include_in_schema=False)
def service_worker() -> Response:
    """Static-asset service worker with an offline page; scope covers the whole app.

    It never stores pages or API responses (see static/sw.js). Public so that a
    background update check after the session expires does not fail on a redirect.
    Served ``private, no-store`` like pages, so every update check sees a release.
    """
    script = _service_worker_script()
    if script is None:
        return Response(status_code=404)
    return Response(
        script,
        media_type="text/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    """Serve the app icon for browsers that request /favicon.ico by convention.

    The HTML declares an SVG icon, but browsers still probe the root .ico path;
    without this they log a 404 and some fall back to a blank tab icon.
    """
    icon = _static / "favicon.svg"
    if icon.exists():
        return FileResponse(icon, media_type="image/svg+xml")
    return Response(status_code=404)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", error: str | None = None):
    settings = get_settings().api
    if settings.accounts_enabled:
        from .accounts import login_page as account_login_page

        return account_login_page(request, next, error)
    if not settings.login_password:
        return RedirectResponse(url="/", status_code=303)
    if _browser_session(request.cookies.get(_SESSION_COOKIE), settings.session_secret):
        return RedirectResponse(url=_safe_next(next), status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context=_login_context(next, bool(error)),
    )


@app.post("/login")
def login_submit(
    request: Request, password: Annotated[str, Form()], next: Annotated[str, Form()] = "/",
    identifier: Annotated[str, Form()] = ""
):
    settings = get_settings().api
    if settings.accounts_enabled:
        from .accounts import login_submit as account_login_submit

        return account_login_submit(request, identifier, password, next)
    if not settings.login_password or not settings.session_secret:
        raise HTTPException(status_code=503, detail="Web login is not configured")
    if not hmac.compare_digest(password, settings.login_password):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context=_login_context(next, True),
            status_code=401,
        )
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    with session_scope() as session:
        session.execute(delete(BrowserSession).where(BrowserSession.expires_at <= now))
        session.add(
            BrowserSession(
                token_hash=_session_hash(token, settings.session_secret),
                user_agent=request.headers.get("user-agent", "")[:256],
                created_at=now,
                last_seen_at=now,
                expires_at=now + timedelta(seconds=settings.session_max_age_seconds),
            )
        )
    response = RedirectResponse(url=_safe_next(next), status_code=303)
    response.set_cookie(
        _SESSION_COOKIE,
        token,
        max_age=settings.session_max_age_seconds,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )
    return response


@app.post("/logout")
def logout(request: Request) -> RedirectResponse:
    settings = get_settings().api
    token = request.cookies.get(_SESSION_COOKIE)
    if token and settings.session_secret:
        with session_scope() as session:
            session.execute(
                delete(BrowserSession).where(
                    BrowserSession.token_hash == _session_hash(token, settings.session_secret)
                )
            )
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(
        _SESSION_COOKIE,
        path="/",
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
    )
    return response


@app.post("/api/sessions/{session_id}/revoke")
def revoke_browser_session(session_id: int, request: Request) -> dict:
    with session_scope() as session:
        row = session.get(BrowserSession, session_id)
        if row is None or (get_settings().api.accounts_enabled and row.user_id != getattr(request.state, "account_user", {}).get("id")):
            raise HTTPException(status_code=404, detail="Session not found")
        session.delete(row)
    return {"ok": True, "current": getattr(request.state, "browser_session_id", None) == session_id}


# --------------------------------------------------------------------------- #
# template helpers
# --------------------------------------------------------------------------- #


@pass_context
def _fmt_dt(context, ms: int | None) -> str:
    if not ms:
        return ""
    from datetime import datetime

    preferences = context.get("workspace_preferences") or {}
    timezone = ZoneInfo(preferences.get("timezone", "UTC"))
    hour_cycle = preferences.get("hour_cycle", "24")
    locale = preferences.get("locale", "en")
    if locale == "zh-Hant-TW":
        pattern = "%Y年%m月%d日 · %I:%M %p" if hour_cycle == "12" else "%Y年%m月%d日 · %H:%M"
    else:
        pattern = "%b %d, %Y · %I:%M %p" if hour_cycle == "12" else "%b %d, %Y · %H:%M"
    return datetime.fromtimestamp(ms / 1000, tz=UTC).astimezone(timezone).strftime(pattern)


def _fmt_dur(ms: int | None) -> str:
    if not ms:
        return "—"
    s = int(ms // 1000)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _mmss(seconds) -> str:
    if seconds is None:
        return ""
    s = max(0, int(seconds))
    if s >= 3600:
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


# Plain-language causes for common stage failures. The raw error stays in the
# technical details; this only names what the reader can act on.
_FAILURE_REASONS = (
    (re.compile(
        r"out ?of ?memory|insufficient memory|\bOOM\b|cannot allocate|failed to allocate|"
        r"attempting to allocate|bad_alloc|CUDA error: out", re.I),
     "The speech model ran out of memory on this machine. A smaller model needs less memory."),
    (re.compile(r"(faster-whisper|mlx-whisper|mlx_whisper)( package)? (is not installed|unavailable)", re.I),
     "The speech engine is not installed on this machine. Settings → Speech shows the command to install it."),
    (re.compile(r"model[^.]*(not found|could not be found|missing|not installed)|no such model", re.I),
     "The selected model is not installed. Install it or choose another model in Settings → Speech."),
    (re.compile(r"ffmpeg|could not decode|invalid data found|corrupt", re.I),
     "The audio file could not be read. Check the original recording, then try again."),
    (re.compile(r"timed? ?out|connection (refused|reset|error)|unreachable|name resolution", re.I),
     "The processing service could not be reached. Check that it is running, then try again."),
)


def _failure_reason(*errors) -> str:
    text = " ".join(str(error) for error in errors if error)
    for pattern, reason in _FAILURE_REASONS:
        if pattern.search(text):
            return reason
    return ""


_STATUS_TIER = {
    # Metadata only is neither finished nor in trouble: a neutral chip.
    "done": "done", "metadata_only": "idle",
    "error": "failed", "failed": "failed",
    "processing": "working", "downloading": "working", "discovered": "working",
}


def _retry_tier(status, problem=None, waiting=False) -> str:
    """One status vocabulary for the speech-recognition card and the header."""
    if status == "completed":
        return "done"
    if status in {"interrupted", "unverified"} or waiting:
        return "attention"
    if status in {"running", "queued"} and not problem:
        return "working"
    return "failed"


_NOTES_WARN_MINUTES = 30


def _transcribe_warn_minutes(duration_ms: int | None) -> int:
    return max(60, round((duration_ms or 0) / 60000 * 1.5))


def _stalled_stage(
    status: str, duration_ms: int | None, transcribe_started_ms: int | None,
    notes_started_ms: int | None, now_ms: int | None = None,
) -> str | None:
    """One judgement of "running far past its usual time" for every surface.

    The header badge, the progress card and the recording list all use it,
    so a recording never reads "processing" in one place and "may have
    stopped" in another.
    """
    if status != "processing":
        return None
    now_ms = _epoch_ms(datetime.now(UTC)) if now_ms is None else now_ms
    if transcribe_started_ms and now_ms - transcribe_started_ms >= _transcribe_warn_minutes(duration_ms) * 60000:
        return "transcribe"
    if notes_started_ms and now_ms - notes_started_ms >= _NOTES_WARN_MINUTES * 60000:
        return "notes"
    return None


def _stalled_ids(session) -> frozenset[str]:
    """Visible recordings that `_stalled_stage` judges to have stopped.

    Counts and filters use it so the sidebar, Home and the attention list
    agree with the badge on the recording itself.
    """
    started: dict[str, dict[StageName, int | None]] = {}
    durations: dict[str, int | None] = {}
    for file_id, duration_ms, stage, started_at in session.execute(
        select(PlaudFile.id, PlaudFile.duration_ms, StageRun.stage, StageRun.started_at)
        .join(StageRun, StageRun.file_id == PlaudFile.id)
        .where(
            PlaudFile.is_trash.is_(False),
            PlaudFile.status == FileStatus.processing,
            StageRun.status == StageStatus.running,
            StageRun.stage.in_((StageName.transcribe, StageName.summarize)),
        )
    ):
        durations[file_id] = duration_ms
        started.setdefault(file_id, {})[stage] = _epoch_ms(started_at)
    return frozenset(
        file_id
        for file_id, stages in started.items()
        if _stalled_stage(
            FileStatus.processing.value,
            durations[file_id],
            stages.get(StageName.transcribe),
            stages.get(StageName.summarize),
        )
    )


# Revisions a person makes on top of a correction: speaker merges/renames, text
# edits, find-and-replace and restores (the last two carry no kind), and a
# vocabulary applied by hand.
_HAND_EDIT_KINDS = frozenset({"user_edit", "speaker_edit", "restore", None})


def _hand_edit(revision) -> bool:
    return revision.kind in _HAND_EDIT_KINDS or (
        revision.kind == "vocabulary" and (revision.note or "").startswith("vocabulary:manual")
    )


def _correction_degraded_segments(revisions, canonical) -> list[dict]:
    """Shown segments that some edits of the underlying correction did not reach.

    The marker lives on the machine correction (``ai_polish*``). Hand edits on
    top of it keep it, except for a segment whose text the user has since
    changed. Returns ``{"index", "start"}`` for the segments on screen.
    """
    if canonical is None:
        return []
    lane = sorted(
        (
            rev for rev in revisions
            if rev.source == canonical.source and rev.revision <= canonical.revision
        ),
        key=lambda rev: rev.revision,
        reverse=True,
    )
    correction = next((rev for rev in lane if not _hand_edit(rev)), None)
    if correction is None or correction.kind not in {"ai_polish", "ai_polish_after_speech"}:
        return []
    snapshot = correction.resolved_profile_snapshot
    degraded = snapshot.get("correction_degraded") if isinstance(snapshot, dict) else None
    if not isinstance(degraded, dict):
        return []
    shown, corrected = canonical.segments or [], correction.segments or []
    if len(shown) != len(corrected):
        return []  # not the same segments any more: the indexes would mislead
    ids = set()
    for value in (degraded.get("polish"), degraded.get("review")):
        if isinstance(value, list):
            ids.update(item for item in value if isinstance(item, int) and 0 <= item < len(shown))
    return [
        {"index": index, "start": shown[index].get("start") or 0}
        for index in sorted(ids)
        if shown[index].get("text") == corrected[index].get("text")
    ]


def _status_view(f, retry=None) -> dict:
    """Where a recording stands, judged once for the header badge, the status
    card and the banner: a tier (working, attention, failed, done), the words
    to show, and the state name the page's polling script keeps updated."""
    get = retry.get if isinstance(retry, dict) else (lambda _key, default=None: default)
    file_status = get("file_status") or f.get("status")
    stalled = f.get("stalled_stage")
    # A retry that was accepted but has not started yet replaces the stopped run.
    if stalled and get("status") != "queued":
        title = "Transcription may have stopped" if stalled == "transcribe" else "Note generation may have stopped"
        return {"tier": "attention", "state": "stalled", "label": "May have stopped", "title": title}
    if file_status == "error" and get("status") != "interrupted":
        label = failure_label("transcribe" if get("failed") else f.get("failed_stage"))
        return {"tier": "failed", "state": "error", "label": label, "title": label}
    if file_status == "processing":
        label = get("file_status_label") or ("Transcribing…" if f.get("transcribe_started_ms") else "Generating…")
        return {"tier": "working", "state": "processing", "label": label, "title": label}
    label = get("file_status_label") or file_status
    tier = _STATUS_TIER.get(file_status)
    if tier is None:
        tier = "attention" if get("file_needs_attention", file_status in {"partial", "degraded"}) else "working"
    return {"tier": tier, "state": file_status, "label": label, "title": label}


def _status_facts(recording: PlaudFile) -> dict:
    """What `_status_view` judges a recording by, read the same way for the
    page and for the card that keeps refreshing on it."""
    started = {
        run.stage: _epoch_ms(run.started_at)
        for run in recording.stage_runs
        if run.status == StageStatus.running
    }
    return {
        "status": recording.status.value,
        "transcribe_started_ms": started.get(StageName.transcribe),
        "stalled_stage": _stalled_stage(
            recording.status.value,
            recording.duration_ms,
            started.get(StageName.transcribe),
            started.get(StageName.summarize),
        ),
        "failed_stage": next(
            (
                run.stage.value
                for run in sorted(recording.stage_runs, key=lambda run: run.id)
                if run.status == StageStatus.failed
            ),
            None,
        ) if recording.status == FileStatus.error else None,
    }


templates.env.filters["dt"] = _fmt_dt
templates.env.globals["failure_reason"] = _failure_reason
templates.env.globals["status_view"] = _status_view
templates.env.filters["dur"] = _fmt_dur
templates.env.filters["mmss"] = _mmss
templates.env.filters["markdown"] = _render_markdown
templates.env.filters["markdown_blocks"] = _render_markdown_blocks

_NOTE_ASSET_NAME = re.compile(r"[0-9a-f]{16}\.(?:png|jpe?g|gif|webp)")
_NOTE_ASSET_MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}


@app.get("/api/files/{file_id}/note-assets/{name}")
def note_asset(file_id: str, name: str):
    if _NOTE_ASSET_NAME.fullmatch(name) is None:
        raise HTTPException(status_code=404, detail="note asset not found")
    try:
        safe_file_id = _safe_id(file_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="note asset not found") from exc
    with session_scope() as session:
        if session.get(PlaudFile, safe_file_id) is None:
            raise HTTPException(status_code=404, detail="note asset not found")
    path = Path(get_settings().poller.download_dir) / safe_file_id / "note-assets" / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="note asset not found")
    extension = name.rsplit(".", 1)[-1]
    # Private user content: _auth_gate marks it private, no-store like audio.
    return FileResponse(path, media_type=_NOTE_ASSET_MEDIA_TYPES[extension])


def _file_summary(r: PlaudFile) -> dict:
    settings = get_settings()
    independent = settings.pipeline.artifact_mode == "independent"
    transcript = r.local_transcript if independent else r.transcript
    return {
        "id": r.id,
        "filename": r.display_title,
        "cloud_filename": r.filename,
        "local_title": r.local_title,
        "status": r.status.value,
        "duration_ms": r.duration_ms,
        "start_time_ms": r.start_time_ms,
        "scene": r.scene,
        "scene_label": _scene_label(r.scene),
        "is_trash": r.is_trash,
        "needs_attention": r.status.value in _ATTENTION_STATES,
        "retry": {
            "count": r.pipeline_retry_count or 0,
            "maximum": settings.pipeline.retry_max_attempts,
            "next_at": (r.pipeline_next_retry_at.isoformat() if r.pipeline_next_retry_at else None),
            "exhausted": (
                r.status.value in _ATTENTION_STATES
                and (r.pipeline_retry_count or 0) >= settings.pipeline.retry_max_attempts
            ),
        },
        "has_transcript": transcript is not None,
        "has_local_transcript": r.local_transcript is not None,
        "has_imported_transcript": r.plaud_transcript is not None,
        "has_summary": any(s.source == "local" for s in r.summaries),
        "has_imported_summary": any(s.source in {"cloud", "plaud"} for s in r.summaries),
        "has_audio": bool(r.audio_path),
        "audio_on_demand": bool(
            not r.audio_path
            and (r.origin or "plaud") == "plaud"
            and r.status == FileStatus.done
            and r.local_transcript is not None
        ),
        "origin": r.origin or "plaud",
        "speakers": transcript.has_speakers if transcript else False,
        "folder": (
            {"id": r.folder.id, "name": r.folder.name, "color": r.folder.color}
            if r.folder is not None
            else None
        ),
        "tags": [
            {"id": tag.id, "name": tag.name, "color": tag.color}
            for tag in sorted(r.tags, key=lambda tag: (tag.name.casefold(), tag.id))
        ],
    }


def _retries_run_automatically(session) -> bool:
    return bool(get_workspace_preferences(session)["auto_process_new_recordings"])


def _retry_will_run(row, automatic: bool) -> bool:
    """A stored retry time is a promise only while something will act on it.

    Ask the worker's own admission check, as of the moment the retry is due.
    With automatic processing off it takes explicit transcription retries only.
    """
    from ..worker.pipeline import _pending_scope

    due = row.pipeline_next_retry_at
    if not getattr(app.state, "managed_daemon", False) or due is None:
        return False
    if not (automatic or row.transcription_retry is not None):
        return False
    scope = _pending_scope(row, get_settings(), _aware(due))
    return scope is not None and (scope != "full" or Path(row.audio_path).is_file())


def _retries_that_will_run(session, rows, automatic: bool) -> frozenset[str]:
    """`_retry_will_run` for a page of rows, without a query per recording."""
    ids = [
        row.id
        for row in rows
        if row.pipeline_next_retry_at is not None
        and row.status in (FileStatus.error, FileStatus.downloaded)
    ]
    if not ids:
        return frozenset()
    loaded = session.scalars(
        select(PlaudFile)
        .where(PlaudFile.id.in_(ids))
        .options(
            selectinload(PlaudFile.stage_runs),
            selectinload(PlaudFile.transcripts).load_only(Transcript.source),
        )
    )
    return frozenset(row.id for row in loaded if _retry_will_run(row, automatic))


def _file_summaries(session, rows: list[PlaudFile], *, for_ui: bool = True) -> list[dict]:
    """Build list rows in bounded queries without loading transcript/summary payloads."""
    if not rows:
        return []
    ids = [row.id for row in rows]
    transcript_flags: dict[str, dict[str, bool]] = {file_id: {} for file_id in ids}
    for file_id, source, has_speakers in session.execute(
        select(Transcript.file_id, Transcript.source, Transcript.has_speakers)
        .where(Transcript.file_id.in_(ids))
        .order_by(Transcript.id)
    ):
        transcript_flags[file_id][source] = bool(has_speakers)

    summary_sources: dict[str, set[str]] = {file_id: set() for file_id in ids}
    for file_id, source in session.execute(
        select(Summary.file_id, Summary.source).where(Summary.file_id.in_(ids))
    ):
        summary_sources[file_id].add(source)

    tag_map: dict[str, list[dict]] = {file_id: [] for file_id in ids}
    for file_id, tag_id, name, color in session.execute(
        select(recording_tags.c.file_id, Tag.id, Tag.name, Tag.color)
        .join(Tag, Tag.id == recording_tags.c.tag_id)
        .where(recording_tags.c.file_id.in_(ids))
        .order_by(func.lower(Tag.name), Tag.id)
    ):
        tag_map[file_id].append({"id": tag_id, "name": name, "color": color})

    folder_ids = {row.folder_id for row in rows if row.folder_id is not None}
    folder_map = {
        folder.id: {"id": folder.id, "name": folder.name, "color": folder.color}
        for folder in session.scalars(select(Folder).where(Folder.id.in_(folder_ids)))
    }
    running_started: dict[str, dict[StageName, int | None]] = {}
    processing_ids = [row.id for row in rows if row.status == FileStatus.processing]
    if processing_ids:
        for file_id, stage, started_at in session.execute(
            select(StageRun.file_id, StageRun.stage, StageRun.started_at).where(
                StageRun.file_id.in_(processing_ids),
                StageRun.status == StageStatus.running,
                StageRun.stage.in_((StageName.transcribe, StageName.summarize)),
            )
        ):
            running_started.setdefault(file_id, {})[stage] = _epoch_ms(started_at)
    failed_stages: dict[str, str] = {}
    error_ids = [row.id for row in rows if row.status == FileStatus.error] if for_ui else []
    if error_ids:
        for file_id, stage in session.execute(
            select(StageRun.file_id, StageRun.stage)
            .where(StageRun.file_id.in_(error_ids), StageRun.status == StageStatus.failed)
            .order_by(StageRun.id)
        ):
            failed_stages.setdefault(file_id, stage.value)
    settings = get_settings()
    will_retry = (
        _retries_that_will_run(session, rows, _retries_run_automatically(session))
        if for_ui and getattr(app.state, "managed_daemon", False) else frozenset()
    )
    independent = settings.pipeline.artifact_mode == "independent"
    result = []
    for row in rows:
        sources = transcript_flags[row.id]
        started = running_started.get(row.id, {})
        stalled = _stalled_stage(
            row.status.value,
            row.duration_ms,
            started.get(StageName.transcribe),
            started.get(StageName.summarize),
        )
        local_speakers = sources.get("local")
        imported_speakers = next(
            (sources[source] for source in ("plaud", "cloud") if source in sources), None
        )
        canonical_speakers = local_speakers if local_speakers is not None else imported_speakers
        local_summary = "local" in summary_sources[row.id]
        result.append(
            {
                "id": row.id,
                "filename": row.display_title,
                "cloud_filename": row.filename,
                "local_title": row.local_title,
                "status": row.status.value,
                "stalled_stage": stalled,
                "failed_stage": failed_stages.get(row.id),
                "status_label": "May have stopped"
                if stalled
                else (
                    failure_label(failed_stages.get(row.id))
                    if row.status == FileStatus.error
                    else None
                ),
                "duration_ms": row.duration_ms,
                "start_time_ms": row.start_time_ms,
                "scene": row.scene,
                "scene_label": _scene_label(row.scene),
                "is_trash": row.is_trash,
                "needs_attention": bool(stalled) or row.status.value in _ATTENTION_STATES,
                "retry": {
                    "count": row.pipeline_retry_count or 0,
                    "maximum": settings.pipeline.retry_max_attempts,
                    "next_at": (
                        row.pipeline_next_retry_at.isoformat()
                        if row.pipeline_next_retry_at
                        else None
                    ),
                    "scheduled": row.id in will_retry,
                    "exhausted": (
                        row.status.value in _ATTENTION_STATES
                        and (row.pipeline_retry_count or 0) >= settings.pipeline.retry_max_attempts
                    ),
                },
                "has_transcript": local_speakers is not None
                if independent
                else canonical_speakers is not None,
                "has_local_transcript": local_speakers is not None,
                "has_imported_transcript": imported_speakers is not None,
                "has_summary": local_summary,
                "has_imported_summary": bool(summary_sources[row.id] & {"cloud", "plaud"}),
                "has_audio": bool(row.audio_path),
                "audio_on_demand": bool(
                    not row.audio_path
                    and (row.origin or "plaud") == "plaud"
                    and row.status == FileStatus.done
                    and local_speakers is not None
                ),
                "origin": row.origin or "plaud",
                "speakers": bool(canonical_speakers),
                "folder": folder_map.get(row.folder_id),
                "tags": tag_map[row.id],
            }
        )
    return result


def _base_ctx(request: Request, active: str) -> dict:
    partial_response = request.headers.get("hx-request", "").lower() == "true" and (
        request.headers.get("hx-target") == "app-view"
        or request.headers.get("hx-history-restore-request", "").lower() == "true"
    )
    with session_scope() as session:
        unread_notifications = (
            session.scalar(
                select(func.count())
                .select_from(Notification)
                .where(Notification.read_at.is_(None), Notification.dismissed_at.is_(None))
            )
            or 0
        )
        workspace_preferences = get_workspace_preferences(session)
        organization = _organization_summary(session)
        visible_filter = PlaudFile.is_trash.is_(False)
        status_counts = dict(
            session.execute(
                select(PlaudFile.status, func.count())
                .where(visible_filter)
                .group_by(PlaudFile.status)
            ).all()
        )
        stalled = len(_stalled_ids(session))
        sidebar_ops = {
            "ready": status_counts.get(FileStatus.done, 0),
            "attention": status_counts.get(FileStatus.error, 0)
            + status_counts.get(FileStatus.partial, 0)
            + stalled,
            # Only work that is actually running counts as "generating";
            # a downloaded backlog with automatic processing off is not.
            "processing": status_counts.get(FileStatus.processing, 0)
            + status_counts.get(FileStatus.downloading, 0)
            - stalled,
            # Audio on disk (or queued for automatic download) awaiting an
            # explicit Resume or the automatic pipeline.
            "queued": status_counts.get(FileStatus.downloaded, 0)
            + status_counts.get(FileStatus.discovered, 0),
            # Cloud-only rows are not "caught up" — they stay in Plaud until
            # the user imports audio; only metadata_only truly awaits a manual
            # import.
            "cloud": status_counts.get(FileStatus.metadata_only, 0),
        }
        # "All caught up" is not true of a library that has nothing in it yet.
        sidebar_ops["empty"] = not any(sidebar_ops.values())
        if sidebar_ops["empty"]:
            from ..plaud.connections import connection_status

            sidebar_ops["plaud_connected"] = connection_status(session, get_settings())["ok"]
        sidebar_counts = {
            "all": session.scalar(select(func.count()).select_from(PlaudFile).where(visible_filter))
            or 0,
            "uncategorized": session.scalar(
                select(func.count())
                .select_from(PlaudFile)
                .where(
                    visible_filter,
                    PlaudFile.folder_id.is_(None),
                    ~PlaudFile.tags.any(),
                )
            )
            or 0,
            "trash": session.scalar(
                select(func.count()).select_from(PlaudFile).where(PlaudFile.is_trash.is_(True))
            )
            or 0,
            "plaud": session.scalar(
                select(func.count())
                .select_from(PlaudFile)
                .where(
                    visible_filter,
                    or_(PlaudFile.origin == "plaud", PlaudFile.origin.is_(None)),
                )
            )
            or 0,
            "local": session.scalar(
                select(func.count())
                .select_from(PlaudFile)
                .where(visible_filter, PlaudFile.origin == "local")
            )
            or 0,
        }
        sidebar_scenes = [
            {
                "value": scene if scene is not None else "unknown",
                "label": _scene_label(scene),
                "label_short": _scene_label_short(scene),
                "count": count,
            }
            for scene, count in session.execute(
                select(PlaudFile.scene, func.count())
                .where(visible_filter)
                .group_by(PlaudFile.scene)
                .order_by(PlaudFile.scene)
            )
        ]
        sidebar_counts["recordings"] = sum(
            source["count"] for source in sidebar_scenes if source["value"] in _RECORDING_SCENES
        )
        sidebar_counts["imports"] = sum(
            source["count"] for source in sidebar_scenes if source["value"] == _IMPORT_SCENE
        )
        sidebar_tags = _sidebar_tags(session, request.query_params.get("tag"))
    return {
        "request": request,
        "active": active,
        "public_url": get_settings().api.public_url,
        "web_login_configured": bool(get_settings().api.accounts_enabled or get_settings().api.login_password),
        "accounts_enabled": get_settings().api.accounts_enabled,
        "account_user": getattr(request.state, "account_user", None),
        "capture_draft_scope": capture_draft_scope(request),
        "unread_notifications": unread_notifications,
        "sidebar": {
            "folders": organization["folders"],
            "counts": sidebar_counts,
            "scenes": sidebar_scenes,
            "ops": sidebar_ops,
            "tags": sidebar_tags,
        },
        "workspace_preferences": workspace_preferences,
        "ask_enabled": workspace_preferences["ask_enabled"],
        "supported_locales": SUPPORTED_LOCALES,
        "t": translator(workspace_preferences["locale"]),
        "i18n_script": _i18n_script_url(workspace_preferences["locale"]),
        "partial_response": partial_response,
    }


SIDEBAR_TAG_LIMIT = 8
HOME_RECENT_LIMIT = 5


def _tag_usage_rows(session, *, limit: int | None = None) -> list[dict]:
    """Tags with live (non-trash) recording counts, most used first."""
    usage = (
        select(recording_tags.c.tag_id, func.count(recording_tags.c.file_id).label("n"))
        .join(PlaudFile, PlaudFile.id == recording_tags.c.file_id)
        .where(PlaudFile.is_trash.is_(False))
        .group_by(recording_tags.c.tag_id)
        .subquery()
    )
    count = func.coalesce(usage.c.n, 0)
    query = (
        select(Tag.id, Tag.name, Tag.color, count)
        .outerjoin(usage, usage.c.tag_id == Tag.id)
        .order_by(count.desc(), func.lower(Tag.name), Tag.id)
    )
    if limit is not None:
        query = query.limit(limit)
    return [
        {"id": tag_id, "name": name, "color": color, "count": n}
        for tag_id, name, color, n in session.execute(query)
    ]


def _sidebar_tags(session, active_tag: str | None) -> dict:
    """A bounded, most-used tag list for the persistent sidebar.

    Large libraries can carry hundreds of tags; the full list is fetched
    lazily from ``/ui/sidebar-tags`` so every page stays light.
    """
    total = session.scalar(select(func.count()).select_from(Tag)) or 0
    items = _tag_usage_rows(session, limit=SIDEBAR_TAG_LIMIT) if total else []
    active = None
    if active_tag and active_tag.isdigit() and all(str(i["id"]) != active_tag for i in items):
        row = session.get(Tag, int(active_tag))
        if row is not None:
            active = {"id": row.id, "name": row.name, "color": row.color}
    return {"items": items, "total": total, "active_extra": active}


def _workspace_timezone_name() -> str:
    with session_scope() as session:
        return str(get_workspace_preferences(session)["timezone"])


# --------------------------------------------------------------------------- #
# library sorting / filtering
# --------------------------------------------------------------------------- #

def _title_search_predicate(query: str):
    """Match the displayed title, retaining original-filename discovery."""
    title = func.coalesce(
        func.nullif(PlaudFile.local_title, ""),
        func.nullif(PlaudFile.generated_title, ""),
        func.nullif(PlaudFile.filename, ""),
        func.substr(PlaudFile.id, 1, 12),
    )
    pattern = f"%{_escape_like_literal(query)}%"
    return or_(
        title.ilike(pattern, escape="\\"),
        PlaudFile.filename.ilike(pattern, escape="\\"),
    )


_SORT_COLUMNS = {
    "recorded": PlaudFile.start_time_ms,
    "name": func.coalesce(PlaudFile.local_title, PlaudFile.filename),
    "duration": PlaudFile.duration_ms,
}
_STATE_VALUES = {s.value for s in FileStatus}
_ATTENTION_STATES = {FileStatus.error.value, FileStatus.partial.value}
# Aggregate filters matching the Workspace-status vocabulary: one URL per
# ops-card bucket, resolved onto the same status filtering as single values.
_STATE_ALIASES = {
    "attention": [FileStatus.error, FileStatus.partial],
    # "generating" keeps its historical broad meaning for saved links; the
    # sidebar now distinguishes actively-working from awaiting-processing.
    "generating": [
        FileStatus.processing,
        FileStatus.downloading,
        FileStatus.downloaded,
        FileStatus.discovered,
    ],
    "active": [FileStatus.processing, FileStatus.downloading],
    # discovered is queued for automatic download (download_pending consumes
    # it), so it belongs to the pending pipeline, not the manual-import bucket.
    "queued": [FileStatus.downloaded, FileStatus.discovered],
    "cloud": [FileStatus.metadata_only],
}

# What an active state filter is called: the words its link used.
_STATE_WORDS = {
    "attention": "Needs attention",
    "generating": "In progress",
    "active": "generating",
    "queued": "awaiting processing",
    "cloud": "in cloud",
}


# Plaud's undocumented capture-scene codes, named from this library's own
# evidence: scenes 1/7 carry the physical recorder's serial number, 101 rows
# have app-generated hex ids (and call-recording titles), 102 rows use an
# upload-timestamp as their serial (imported files). Unknown codes fall back
# to showing the raw number rather than guessing.
_SCENE_NAMES = {
    1: "Plaud recorder",
    7: "Plaud recorder (other mode)",
    101: "App recording",
    102: "Imported audio",
}

_RECORDING_SCENES = (1, 7, 101)
_IMPORT_SCENE = 102
_LIBRARY_SOURCE_VIEWS = {"recordings": "Recordings", "imports": "Imports"}
_LIBRARY_VIEW_SCENES = {"recordings": _RECORDING_SCENES, "imports": (_IMPORT_SCENE,)}


def _scene_label(scene: int | None) -> str:
    if scene is None:
        return "Unknown capture source"
    return _SCENE_NAMES.get(scene, f"Capture source {scene}")


def _scene_label_short(scene: int | None) -> str:
    # Sidebar item text under the "Sources" group header: the long form
    # ellipsizes into identical, indistinguishable entries at rail width.
    if scene is None:
        return "Unknown source"
    return _SCENE_NAMES.get(scene, f"Source {scene}")


def _parse_library_params(
    q: str | None,
    sort: str | None,
    dir: str | None,
    state: str | None,
    scene: str | None,
    view: str | None,
    folder: str | None = None,
    tag: str | None = None,
    origin: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    min_duration_minutes: str | None = None,
    max_duration_minutes: str | None = None,
) -> dict:
    """Normalize library query params, falling back to defaults on bad input."""
    sort_key = sort if sort in _SORT_COLUMNS else "recorded"
    direction = dir if dir in {"asc", "desc"} else "desc"
    state_val = state if state in _STATE_VALUES or state in _STATE_ALIASES else None
    scene_val: int | Literal["unknown"] | None = None
    if scene not in (None, ""):
        if scene == "unknown":
            scene_val = "unknown"
        else:
            try:
                scene_val = int(scene)
            except (TypeError, ValueError):
                scene_val = None
    view_val = view if view in {"all", "trash", "uncategorized", *_LIBRARY_SOURCE_VIEWS} else "all"

    def optional_int(value: str | None) -> int | None:
        try:
            return int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def optional_date(value: str | None) -> str | None:
        if value in (None, ""):
            return None
        try:
            return normalize_calendar_date(value)
        except ValueError:
            return None

    def optional_minutes(value: str | None) -> float | None:
        if value in (None, ""):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(parsed) or parsed < 0 or parsed > 1_000_000:
            return None
        return parsed

    date_from_val = optional_date(date_from)
    date_to_val = optional_date(date_to)
    min_duration_val = optional_minutes(min_duration_minutes)
    max_duration_val = optional_minutes(max_duration_minutes)

    return {
        "q": q or "",
        "sort": sort_key,
        "dir": direction,
        "state": state_val,
        "scene": scene_val,
        "view": view_val,
        "folder": optional_int(folder),
        "tag": optional_int(tag),
        "origin": origin if origin in {"plaud", "local"} else None,
        "date_from": date_from_val,
        "date_to": date_to_val,
        "min_duration_minutes": min_duration_val,
        "max_duration_minutes": max_duration_val,
        "invalid_date_range": bool(date_from_val and date_to_val and date_from_val > date_to_val),
        "invalid_duration_range": bool(
            min_duration_val is not None
            and max_duration_val is not None
            and min_duration_val > max_duration_val
        ),
    }


def _library_return_url(request: Request) -> str:
    query = urlencode(
        [
            (key, value)
            for key, value in request.query_params.multi_items()
            if key not in {"workspace", "preserve_filelist"}
        ]
    )
    return f"/{'?' + query if query else ''}"


def _validated_library_return_url(value: str | None) -> str:
    if not value:
        return "/"
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or parsed.path != "/" or parsed.fragment:
        return "/"
    return f"/{'?' + parsed.query if parsed.query else ''}"


def _library_state_from_return_url(value: str) -> tuple[dict, int]:
    """Recover the validated library filters/page used to open a recording."""
    query = parse_qs(urlsplit(value).query, keep_blank_values=True)

    def first(key: str) -> str | None:
        values = query.get(key)
        return values[0] if values else None

    params = _parse_library_params(
        first("q"),
        first("sort"),
        first("dir"),
        first("state"),
        first("scene"),
        first("view"),
        first("folder"),
        first("tag"),
        first("origin"),
        first("date_from"),
        first("date_to"),
        first("min_duration_minutes"),
        first("max_duration_minutes"),
    )
    try:
        page = max(1, int(first("page") or 1))
    except ValueError:
        page = 1
    return params, page


def _library_return_url_for_page(value: str, page: int) -> str:
    """Change only the page in a previously validated library return URL."""
    pairs = [(key, item) for key, item in parse_qsl(urlsplit(value).query) if key != "page"]
    if page > 1:
        pairs.append(("page", str(page)))
    query = urlencode(pairs)
    return f"/{'?' + query if query else ''}"


def _file_workspace_url(
    file_id: str,
    return_to: str,
    *,
    tab: str,
    view: str | None = None,
    ask_thread: str | None = None,
    revision: int | None = None,
    note_id: int | None = None,
    t: int | None = None,
    segment_error: str | None = None,
) -> str:
    """Build a side-list link without dropping the open workspace context."""
    pairs: list[tuple[str, str | int]] = [("return_to", return_to), ("tab", tab)]
    for key, value in (
        ("view", view),
        ("ask_thread", ask_thread),
        ("revision", revision),
        ("note_id", note_id),
        ("t", t),
        ("segment_error", segment_error),
    ):
        if value is not None:
            pairs.append((key, value))
    return f"/file/{quote(file_id, safe='')}?{urlencode(pairs)}"


def _safe_playback_second(value: str | float | int | None) -> int | None:
    """Keep workspace redirects bounded and discard malformed playback state."""
    try:
        parsed = float(value) if value not in {None, ""} else None
        second = int(parsed) if parsed is not None and math.isfinite(parsed) else None
    except (OverflowError, TypeError, ValueError):
        return None
    return min(second, 7 * 24 * 60 * 60) if second is not None and second > 0 else None


def _speaker_keys_for_editing(session, row: PlaudFile, segments: list[dict]) -> list[str]:
    """Return every stable speaker identity that can be assigned again."""
    raw_row = _canonical_raw_row(row, get_settings())
    raw_keys = speaker_keys_from_segments(raw_row.segments or []) if raw_row else []
    durable_keys = session.scalars(
        select(Speaker.key).where(Speaker.file_id == row.id).order_by(Speaker.id)
    )
    return list(dict.fromkeys([*speaker_keys_from_segments(segments), *raw_keys, *durable_keys]))


def _transcript_revision_reason(note: str | None) -> dict | None:
    """Parse durable speaker-edit notes into localizable presentation data."""
    if not note:
        return None
    reassigned = re.fullmatch(
        r"(?:(edited text) and )?reassigned segment (\d+) from (.+) to (.+)", note
    )
    if reassigned:
        return {
            "kind": "text_and_speaker" if reassigned.group(1) else "speaker",
            "segment": int(reassigned.group(2)) + 1,
            "from": None if reassigned.group(3) == "unassigned" else reassigned.group(3),
            "to": None if reassigned.group(4) == "unassigned" else reassigned.group(4),
        }
    merged = re.fullmatch(r"merged speaker (.+) into (.+) across (\d+) segments?", note)
    if merged:
        return {
            "kind": "speaker_merge",
            "segment": int(merged.group(3)),
            "from": merged.group(1),
            "to": merged.group(2),
        }
    normalized = re.fullmatch(r"normalized segment (\d+) word speakers as (.+)", note)
    if normalized:
        return {
            "kind": "speaker_normalized",
            "segment": int(normalized.group(1)) + 1,
            "to": None if normalized.group(2) == "unassigned" else normalized.group(2),
        }
    return None


def _library_context_title(params: dict, organization: dict) -> str:
    """Return a concise side-list label for the current library context."""
    if params["q"]:
        return "Search results"
    if params["folder"] is not None:
        folder = next(
            (item for item in organization["folders"] if item["id"] == params["folder"]),
            None,
        )
        return folder["name"] if folder is not None else "All files"
    if params["tag"] is not None:
        tag = next(
            (item for item in organization["tags"] if item["id"] == params["tag"]),
            None,
        )
        return tag["name"] if tag is not None else "All files"
    if params["view"] == "trash":
        return "Trash"
    if params["view"] == "uncategorized":
        return "Uncategorized"
    if params["origin"] == "plaud":
        return "Plaud recordings"
    if params["origin"] == "local":
        return "Local uploads"
    if params["view"] in _LIBRARY_SOURCE_VIEWS:
        return _LIBRARY_SOURCE_VIEWS[params["view"]]
    if any(
        params[key] is not None
        for key in (
            "state",
            "scene",
            "date_from",
            "date_to",
            "min_duration_minutes",
            "max_duration_minutes",
        )
    ):
        return "Filtered files"
    return "All files"


def _library_date_ms(value: str, timezone_name: str, *, exclusive_end: bool = False) -> int:
    """Convert a workspace-local calendar day to a UTC millisecond boundary."""
    return calendar_date_ms(value, timezone_name, exclusive_end=exclusive_end)


def _library_query(
    params: dict, timezone_name: str = "UTC", stalled: frozenset[str] = frozenset()
):
    """Build a PlaudFile select from normalized library params."""
    column = _SORT_COLUMNS[params["sort"]]
    order = column.asc() if params["dir"] == "asc" else column.desc()
    # Stable tiebreaker so equal sort keys keep a deterministic order.
    stmt = select(PlaudFile).order_by(order, PlaudFile.id.asc())
    stmt = stmt.where(PlaudFile.is_trash.is_(params["view"] == "trash"))
    if params["view"] == "uncategorized":
        stmt = stmt.where(PlaudFile.folder_id.is_(None), ~PlaudFile.tags.any())
    elif view_scenes := _LIBRARY_VIEW_SCENES.get(params["view"]):
        stmt = stmt.where(PlaudFile.scene.in_(view_scenes))
    if params["q"]:
        stmt = stmt.where(_title_search_predicate(params["q"]))
    if params["state"] is not None:
        alias_states = _STATE_ALIASES.get(params["state"])
        if alias_states is not None:
            matches = PlaudFile.status.in_(alias_states)
            if params["state"] == "attention" and stalled:
                matches = or_(matches, PlaudFile.id.in_(stalled))
            elif params["state"] in {"active", "generating"} and stalled:
                matches = matches & PlaudFile.id.not_in(stalled)
            stmt = stmt.where(matches)
        else:
            stmt = stmt.where(PlaudFile.status == params["state"])
            if params["state"] == FileStatus.processing.value and stalled:
                # Listed under "attention" instead, as everywhere else.
                stmt = stmt.where(PlaudFile.id.not_in(stalled))
    if params["scene"] is not None:
        stmt = stmt.where(
            PlaudFile.scene.is_(None)
            if params["scene"] == "unknown"
            else PlaudFile.scene == params["scene"]
        )
    if params["folder"] is not None:
        stmt = stmt.where(PlaudFile.folder_id == params["folder"])
    if params["tag"] is not None:
        stmt = stmt.where(PlaudFile.tags.any(Tag.id == params["tag"]))
    if params["origin"] == "plaud":
        stmt = stmt.where(or_(PlaudFile.origin == "plaud", PlaudFile.origin.is_(None)))
    elif params["origin"] == "local":
        stmt = stmt.where(PlaudFile.origin == "local")
    if params["date_from"] is not None:
        stmt = stmt.where(
            PlaudFile.start_time_ms >= _library_date_ms(params["date_from"], timezone_name)
        )
    if params["date_to"] is not None:
        stmt = stmt.where(
            PlaudFile.start_time_ms
            < _library_date_ms(params["date_to"], timezone_name, exclusive_end=True)
        )
    if params["min_duration_minutes"] is not None:
        stmt = stmt.where(PlaudFile.duration_ms >= round(params["min_duration_minutes"] * 60_000))
    if params["max_duration_minutes"] is not None:
        stmt = stmt.where(PlaudFile.duration_ms <= round(params["max_duration_minutes"] * 60_000))
    return stmt


def _library_facets(session, params: dict) -> dict:
    """Cheap aggregate context: trash count and distinct capture-source scenes."""
    trash_count = (
        session.scalar(
            select(func.count()).select_from(PlaudFile).where(PlaudFile.is_trash.is_(True))
        )
        or 0
    )
    scope = [PlaudFile.is_trash.is_(False)]
    if view_scenes := _LIBRARY_VIEW_SCENES.get(params["view"]):
        scope.append(PlaudFile.scene.in_(view_scenes))
    scene_rows = session.execute(
        select(PlaudFile.scene, func.count())
        .where(*scope)
        .group_by(PlaudFile.scene)
        .order_by(PlaudFile.scene)
    ).all()
    scenes = [
        {
            "value": sc if sc is not None else "unknown",
            "label": _scene_label(sc),
            "count": n,
            "active": (sc if sc is not None else "unknown") == params["scene"],
        }
        for sc, n in scene_rows
    ]
    origin_rows = session.execute(
        select(func.coalesce(PlaudFile.origin, "plaud"), func.count())
        .where(*scope)
        .group_by(func.coalesce(PlaudFile.origin, "plaud"))
        .order_by(func.coalesce(PlaudFile.origin, "plaud"))
    ).all()
    origins = [
        {
            "value": value,
            "label": "Plaud cloud" if value == "plaud" else "Local import",
            "count": count,
            "active": value == params["origin"],
        }
        for value, count in origin_rows
    ]
    return {"trash_count": trash_count, "scenes": scenes, "origins": origins}


# --------------------------------------------------------------------------- #
# health + JSON API
# --------------------------------------------------------------------------- #


class WorkspacePreferencesBody(BaseModel):
    workspace_name: str = Field(min_length=1, max_length=80)
    theme: Literal["light"] = "light"
    density: Literal["comfortable", "compact"] = "comfortable"
    timezone: str = Field(min_length=1, max_length=64)
    hour_cycle: Literal["12", "24"] = "24"
    locale: Literal["en", "zh-Hant-TW"] = "en"
    auto_process_new_recordings: bool = True
    ask_enabled: bool = False

    @field_validator("workspace_name")
    @classmethod
    def clean_workspace_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Workspace name is required")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        return validate_timezone(value)


@app.get("/api/preferences/workspace")
def workspace_preferences_get():
    with session_scope() as session:
        return get_workspace_preferences(session)


@app.put("/api/preferences/workspace")
def workspace_preferences_update(body: WorkspacePreferencesBody):
    with session_scope() as session:
        return save_workspace_preferences(session, body.model_dump())


@app.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"status": "ok"})


@app.get("/api/files")
def api_files(
    q: str | None = None,
    sort: str | None = None,
    dir: str | None = None,
    state: str | None = None,
    scene: str | None = None,
    view: str | None = None,
    folder: str | None = None,
    tag: str | None = None,
    origin: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    min_duration_minutes: str | None = None,
    max_duration_minutes: str | None = None,
) -> JSONResponse:
    params = _parse_library_params(
        q,
        sort,
        dir,
        state,
        scene,
        view,
        folder,
        tag,
        origin,
        date_from,
        date_to,
        min_duration_minutes,
        max_duration_minutes,
    )
    with session_scope() as session:
        timezone_name = get_workspace_preferences(session)["timezone"]
        rows = list(session.scalars(_library_query(params, timezone_name, _stalled_ids(session))))
        data = _file_summaries(session, rows, for_ui=False)
    for item in data:  # labels for the pages; the published API keeps its fields
        del item["failed_stage"], item["retry"]["scheduled"]
        if not item["stalled_stage"]:
            item["status_label"] = None
    return JSONResponse({"files": data})


@app.get("/api/files/{file_id}/usage")
def file_usage(file_id: str) -> dict:
    from ..providers.service import resolve_recording_profile
    from ..providers.usage import cost_budget_status

    with session_scope() as session:
        recording = session.get(PlaudFile, file_id)
        if recording is None:
            raise HTTPException(status_code=404, detail="recording not found")
        rows = list(
            session.scalars(
                select(StageAttempt)
                .where(StageAttempt.file_id == file_id)
                .order_by(StageAttempt.id)
            )
        )
        snapshot = resolve_recording_profile(session, file_id).to_dict()
        budget = cost_budget_status(session, file_id, snapshot)
        retry = (
            _transcription_retry_state(session, recording, get_settings(), snapshot=snapshot)
            if any(row.status == StageStatus.running for row in rows) else {}
        )
        stage_numbers = {run.stage: run.attempts for run in recording.stage_runs}
    attempts = [
        {
            "stage": row.stage.value,
            "attempt": row.attempt,
            "status": row.status.value,
            "effective_status": _effective_processing_status(
                row.stage, row.status, row.attempt, stage_numbers, retry
            ),
            "provider": row.provider,
            "model": row.model,
            "latency_ms": row.latency_ms,
            "usage": row.usage or {},
            "fallback": (row.resolved_profile_snapshot or {}).get("fallback"),
            "estimated_cost_usd": row.estimated_cost_usd or 0,
            "started_at": row.started_at.isoformat(),
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        }
        for row in rows
    ]
    return {
        "file_id": file_id,
        "attempts": attempts,
        "totals": {
            "attempts": len(attempts),
            "latency_ms": sum(row.latency_ms or 0 for row in rows),
            "estimated_cost_usd": round(sum(row.estimated_cost_usd or 0 for row in rows), 6),
        },
        "budget": budget,
    }


@app.get("/api/files/picker")
def recording_picker(q: str = "", limit: int = 20) -> dict:
    q = q.strip()
    if len(q) > 200:
        raise HTTPException(status_code=422, detail="search must not exceed 200 characters")
    if not 1 <= limit <= 50:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 50")
    stmt = select(PlaudFile).where(PlaudFile.is_trash.is_(False))
    if q:
        stmt = stmt.where(_title_search_predicate(q))
    stmt = stmt.order_by(PlaudFile.start_time_ms.desc(), PlaudFile.id.desc()).limit(limit)
    with session_scope() as session:
        rows = list(session.scalars(stmt))
        return {
            "recordings": [
                {
                    "id": row.id,
                    "title": row.display_title,
                    "recorded_at": (
                        datetime.fromtimestamp(row.start_time_ms / 1000, tz=UTC).isoformat()
                        if row.start_time_ms is not None
                        else None
                    ),
                }
                for row in rows
            ]
        }


class OrganizationItemBody(BaseModel):
    name: str
    color: str | None = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be empty")
        if len(value) > 80:
            raise ValueError("name must be at most 80 characters")
        return value


class OrganizeFilesBody(BaseModel):
    file_ids: list[str] = Field(min_length=1)
    folder_id: int | None = None
    add_tag_ids: list[int] = Field(default_factory=list)
    remove_tag_ids: list[int] = Field(default_factory=list)


class BulkFilesBody(BaseModel):
    file_ids: list[str] = Field(min_length=1, max_length=200)
    action: Literal["resume", "delete_local_processing"]


class BatchGenerateNotesBody(BaseModel):
    file_ids: list[str] = Field(min_length=1, max_length=50)
    dry_run: bool = False


class ReprocessAllBody(BaseModel):
    mode: Literal["resume", "force", "derived_only"] = "resume"
    statuses: list[str] | None = None
    limit: int | None = Field(default=None, ge=1)
    dry_run: bool = False
    include_trash: bool = True
    automatic_only: bool = False


class BulkExportBody(BaseModel):
    file_ids: list[str] = Field(min_length=1, max_length=200)
    transcript_format: Literal["txt", "srt", "vtt", "docx", "pdf"] | None = None
    notes_format: Literal["md", "txt", "docx", "pdf"] | None = None
    timestamps: bool = True
    speakers: bool = True


class AskThreadTitleBody(BaseModel):
    title: str

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("conversation title must not be empty")
        if len(value) > 200:
            raise ValueError("conversation title must not exceed 200 characters")
        return value


class RecordingTitleBody(BaseModel):
    title: str | None = Field(default=None, max_length=512)

    @field_validator("title")
    @classmethod
    def normalize_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


def _organization_item(row: Folder | Tag) -> dict:
    return {"id": row.id, "name": row.name, "color": row.color}


def _require_unique_name(session, model, name: str, *, exclude_id: int | None = None) -> None:
    stmt = select(model.id).where(func.lower(model.name) == name.lower())
    if exclude_id is not None:
        stmt = stmt.where(model.id != exclude_id)
    if session.scalar(stmt) is not None:
        raise HTTPException(status_code=409, detail="name already exists")


def _organization_summary(session) -> dict:
    folders = list(session.scalars(select(Folder).order_by(func.lower(Folder.name), Folder.id)))
    tags = list(session.scalars(select(Tag).order_by(func.lower(Tag.name), Tag.id)))
    folder_counts = dict(
        session.execute(
            select(PlaudFile.folder_id, func.count(PlaudFile.id))
            .where(PlaudFile.is_trash.is_(False), PlaudFile.folder_id.is_not(None))
            .group_by(PlaudFile.folder_id)
        ).all()
    )
    tag_counts = dict(
        session.execute(
            select(recording_tags.c.tag_id, func.count(recording_tags.c.file_id))
            .join(PlaudFile, PlaudFile.id == recording_tags.c.file_id)
            .where(PlaudFile.is_trash.is_(False))
            .group_by(recording_tags.c.tag_id)
        ).all()
    )
    return {
        "folders": [
            _organization_item(row)
            | {
                "count": folder_counts.get(row.id, 0),
                "execution_profile_id": row.execution_profile_id,
            }
            for row in folders
        ],
        "tags": [
            _organization_item(row) | {"count": tag_counts.get(row.id, 0), "kind": row.kind}
            for row in tags
        ],
    }


def _named_speaker_summary(session) -> list[dict]:
    grouped: dict[str, dict] = {}
    rows = session.execute(
        select(Speaker.display_name, Speaker.file_id).where(
            Speaker.display_name.is_not(None), Speaker.display_name != ""
        )
    )
    for name, file_id in rows:
        clean = " ".join(name.split())
        if not clean:
            continue
        item = grouped.setdefault(clean.casefold(), {"name": clean, "file_ids": set()})
        item["file_ids"].add(file_id)
    return [
        {"name": item["name"], "recording_count": len(item["file_ids"])}
        for item in sorted(grouped.values(), key=lambda value: value["name"].casefold())
    ]


@app.get("/api/organization")
def api_organization() -> dict:
    with session_scope() as session:
        return _organization_summary(session)


@app.get("/api/speaker-names/recent")
def api_recent_speaker_names(limit: int = 8, exclude_file_id: str | None = None) -> dict:
    """Recently, manually assigned speaker names in the active workspace only."""
    from ..speaker_names import (
        RECENT_SPEAKER_NAMES_DEFAULT,
        RECENT_SPEAKER_NAMES_MAX,
        recent_speaker_names,
    )

    if limit < 1:
        limit = RECENT_SPEAKER_NAMES_DEFAULT
    limit = min(limit, RECENT_SPEAKER_NAMES_MAX)
    with session_scope() as session:
        names = recent_speaker_names(
            session, limit=limit, exclude_file_id=(exclude_file_id or None)
        )
    return {"names": names, "limit": limit}


def _create_organization_item(model, body: OrganizationItemBody) -> dict:
    with session_scope() as session:
        _require_unique_name(session, model, body.name)
        row = model(name=body.name, color=body.color)
        session.add(row)
        session.flush()
        return _organization_item(row)


def _update_organization_item(model, item_id: int, body: OrganizationItemBody) -> dict:
    with session_scope() as session:
        row = session.get(model, item_id)
        if row is None:
            raise HTTPException(status_code=404, detail="not found")
        _require_unique_name(session, model, body.name, exclude_id=item_id)
        row.name = body.name
        row.color = body.color
        session.flush()
        return _organization_item(row)


def _automation_references_organization(session, *, kind: str, item_id: int) -> bool:
    def references(value) -> bool:
        try:
            return value is not None and int(value) == item_id
        except (TypeError, ValueError):
            return False

    for rule in session.scalars(select(AutomationRule)):
        trigger = rule.trigger or {}
        actions = rule.actions or {}
        if kind == "folder" and (
            references(trigger.get("folder_id")) or references(actions.get("folder_id"))
        ):
            return True
        if kind == "tag" and (
            references(trigger.get("tag_id"))
            or any(references(value) for value in (actions.get("add_tag_ids") or []))
        ):
            return True
    return False


@app.post("/api/folders", status_code=201)
def create_folder(body: OrganizationItemBody) -> dict:
    return _create_organization_item(Folder, body)


@app.patch("/api/folders/{item_id}")
def update_folder(item_id: int, body: OrganizationItemBody) -> dict:
    return _update_organization_item(Folder, item_id, body)


@app.delete("/api/folders/{item_id}")
def delete_folder(item_id: int) -> dict:
    with session_scope() as session:
        from ..providers.service import (
            ProfileMutationBusyError,
            lock_library_profile_membership_change,
            lock_recording_profile_changes,
        )

        lock_library_profile_membership_change(session)
        _guard_ask_evidence_mutation(session, None)
        row = session.get(Folder, item_id)
        if row is None:
            raise HTTPException(status_code=404, detail="not found")
        if _automation_references_organization(session, kind="folder", item_id=item_id):
            raise HTTPException(status_code=409, detail="folder is used by an AutoFlow rule")
        file_ids = list(
            session.scalars(
                select(PlaudFile.id)
                .where(PlaudFile.folder_id == item_id)
                .order_by(PlaudFile.id)
            )
        )
        try:
            lock_recording_profile_changes(session, file_ids)
        except ProfileMutationBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        session.execute(
            update(PlaudFile).where(PlaudFile.folder_id == item_id).values(folder_id=None)
        )
        from ..worker.knowledge_index import sync_file_knowledge_documents

        for file_id in file_ids:
            sync_file_knowledge_documents(session, file_id)
        session.delete(row)
    return {"deleted": True}


@app.post("/api/tags", status_code=201)
def create_tag(body: OrganizationItemBody) -> dict:
    return _create_organization_item(Tag, body)


@app.patch("/api/tags/{item_id}")
def update_tag(item_id: int, body: OrganizationItemBody) -> dict:
    return _update_organization_item(Tag, item_id, body)


@app.delete("/api/tags/{item_id}")
def delete_tag(item_id: int) -> dict:
    with session_scope() as session:
        from ..providers.service import lock_library_profile_membership_change

        lock_library_profile_membership_change(session)
        _guard_ask_evidence_mutation(session, None)
        row = session.get(Tag, item_id)
        if row is None:
            raise HTTPException(status_code=404, detail="not found")
        if _automation_references_organization(session, kind="tag", item_id=item_id):
            raise HTTPException(status_code=409, detail="tag is used by an AutoFlow rule")
        session.execute(delete(recording_tags).where(recording_tags.c.tag_id == item_id))
        session.delete(row)
    return {"deleted": True}


@app.post("/api/files/organize")
def organize_files(body: OrganizeFilesBody) -> dict:
    folder_requested = "folder_id" in body.model_fields_set
    if not folder_requested and not body.add_tag_ids and not body.remove_tag_ids:
        raise HTTPException(status_code=422, detail="at least one mutation is required")
    file_ids = list(dict.fromkeys(body.file_ids))
    add_ids = set(body.add_tag_ids)
    remove_ids = set(body.remove_tag_ids)
    with session_scope() as session:
        from ..providers.service import lock_library_profile_membership_change

        lock_library_profile_membership_change(session)
        _guard_ask_evidence_mutation(session, None)
        files = list(session.scalars(select(PlaudFile).where(PlaudFile.id.in_(file_ids))))
        files.sort(key=lambda row: row.id)
        if {row.id for row in files} != set(file_ids):
            raise HTTPException(status_code=404, detail="one or more files were not found")
        if folder_requested:
            from ..providers.service import (
                ProfileMutationBusyError,
                lock_recording_profile_changes,
            )

            try:
                lock_recording_profile_changes(session, [row.id for row in files])
            except ProfileMutationBusyError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        folder = None
        if folder_requested and body.folder_id is not None:
            folder = session.get(Folder, body.folder_id)
            if folder is None:
                raise HTTPException(status_code=404, detail="folder not found")
        requested_tag_ids = add_ids | remove_ids
        tags = (
            list(session.scalars(select(Tag).where(Tag.id.in_(requested_tag_ids))))
            if requested_tag_ids
            else []
        )
        if {tag.id for tag in tags} != requested_tag_ids:
            raise HTTPException(status_code=404, detail="one or more tags were not found")
        tags_by_id = {tag.id: tag for tag in tags}
        for row in files:
            if folder_requested:
                row.folder = folder
            if remove_ids:
                row.tags = [tag for tag in row.tags if tag.id not in remove_ids]
            existing = {tag.id for tag in row.tags}
            row.tags.extend(tags_by_id[tag_id] for tag_id in sorted(add_ids - existing))
        if folder_requested:
            from ..worker.knowledge_index import sync_file_knowledge_documents

            for row in files:
                sync_file_knowledge_documents(session, row.id)
    return {"updated": len(files)}


@app.patch("/api/files/{file_id}/title")
def update_recording_title(file_id: str, body: RecordingTitleBody) -> dict:
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            raise HTTPException(status_code=404, detail="recording not found")
        row.local_title = body.title
        session.flush()
        return {
            "file_id": row.id,
            "title": row.display_title,
            "local_title": row.local_title,
            "cloud_title": row.filename,
        }


class SpeechSettingsBody(BaseModel):
    language: str | None = None
    num_speakers: int | None = None
    min_speakers: int | None = None
    max_speakers: int | None = None


@app.put("/api/files/{file_id}/speech-settings")
def update_recording_speech_settings(file_id: str, body: SpeechSettingsBody) -> dict:
    """Save Custom ASR language / speaker count for the next explicit rerun.

    Saving is metadata only: transcripts, user edits, and stage runs are untouched.
    """
    from ..providers.service import set_recording_speech_overrides

    with session_scope() as session:
        try:
            return set_recording_speech_overrides(
                session, file_id, body.model_dump(exclude_none=True)
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.delete("/api/files/{file_id}/local-audio")
def delete_recording_local_audio(file_id: str) -> dict:
    from ..local_cleanup import remove_local_audio

    try:
        return remove_local_audio(file_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.delete("/api/files/{file_id}/local-processing")
def delete_recording_local_processing(file_id: str) -> dict:
    from ..local_cleanup import delete_local_processing
    from ..worker.knowledge_index import KnowledgeIndexBusyError

    try:
        return delete_local_processing(file_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (KnowledgeIndexBusyError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/files/bulk")
def bulk_files(body: BulkFilesBody) -> dict:
    from ..worker.pipeline import processing_claim_active, reset_pipeline_retry

    file_ids = list(dict.fromkeys(body.file_ids))
    if body.action == "delete_local_processing":
        from ..local_cleanup import delete_local_processing_many
        from ..worker.knowledge_index import KnowledgeIndexBusyError

        try:
            result = delete_local_processing_many(file_ids)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (KnowledgeIndexBusyError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"action": body.action, "updated": len(file_ids), **result}

    from datetime import datetime

    now = datetime.now(UTC)
    with session_scope() as session:
        rows = list(session.scalars(select(PlaudFile).where(PlaudFile.id.in_(file_ids))))
        if {row.id for row in rows} != set(file_ids):
            raise HTTPException(status_code=404, detail="recording not found")
        if any(not row.audio_path for row in rows):
            raise HTTPException(status_code=409, detail="a selected recording has no local audio")
        if any(processing_claim_active(row) for row in rows):
            raise HTTPException(status_code=409, detail="a selected recording is processing")
        for row in rows:
            reset_pipeline_retry(row)
            row.status = FileStatus.partial if row.local_transcript else FileStatus.downloaded
            row.error = None
            row.pipeline_last_failure_at = now
            row.pipeline_next_retry_at = now
    return {"action": body.action, "updated": len(file_ids), "queued": file_ids}


@app.post("/api/files/generate-notes", response_model=None)
def batch_generate_notes(body: BatchGenerateNotesBody) -> dict | JSONResponse:
    """Preview (``dry_run``) or durably queue note-only regeneration for a selection.

    Speech stages are never rerun and nothing is sent to Plaud. Queued recordings
    use the automatic template and AI profile when the worker drains them.
    """
    from ..batch_notes import UnknownRecordings, queue_batch_note_generation

    try:
        result = queue_batch_note_generation(body.file_ids, dry_run=body.dry_run)
    except UnknownRecordings as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not body.dry_run and not result["queued"] and not result["already_queued"]:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "No selected recording can generate notes right now.",
                "skipped": result["skipped"],
            },
        )
    return result


@app.post("/api/files/reprocess-all")
def reprocess_all_files(body: ReprocessAllBody) -> dict:
    """Queue the whole library for reprocessing; the worker loop drains it.

    ``mode`` selects resume (rerun missing/failed stages), force (recompute every
    stage), or derived_only (regenerate notes/mind map/index only).
    """
    from ..worker.pipeline import queue_library_reprocess

    try:
        return queue_library_reprocess(
            mode=body.mode,
            statuses=body.statuses,
            limit=body.limit,
            dry_run=body.dry_run,
            include_trash=body.include_trash,
            managed_resume=getattr(app.state, "managed_daemon", False)
            if body.automatic_only else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/files/export")
def bulk_export_files(body: BulkExportBody) -> StreamingResponse:
    from ..bulk_export import (
        BulkExportRequest,
        BulkExportValidationError,
        NoExportableContentError,
        UnknownRecordingIdsError,
        build_bulk_export,
    )

    try:
        result = build_bulk_export(
            BulkExportRequest(
                recording_ids=body.file_ids,
                transcript_format=body.transcript_format,
                notes_format=body.notes_format,
                timestamps=body.timestamps,
                speakers=body.speakers,
            )
        )
    except BulkExportValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except UnknownRecordingIdsError as exc:
        raise HTTPException(
            status_code=404,
            detail="one or more selected recordings no longer exists",
        ) from exc
    except NoExportableContentError as exc:
        raise HTTPException(
            status_code=409,
            detail="none of the selected recordings has an available transcript or note",
        ) from exc

    statuses = [
        output["status"]
        for recording in result.manifest["recordings"]
        for output in recording["outputs"]
    ]

    def chunks():
        try:
            yield from result
        finally:
            result.close()

    headers = {
        "Content-Disposition": f'attachment; filename="{result.filename}"',
        "Content-Length": str(result.size_bytes),
        "Cache-Control": "no-store",
        "X-Localplaud-Export-Emitted": str(statuses.count("emitted")),
        "X-Localplaud-Export-Skipped": str(statuses.count("skipped")),
        "X-Localplaud-Export-Errors": str(statuses.count("error")),
    }
    return StreamingResponse(
        chunks(),
        media_type=result.media_type,
        headers=headers,
        background=BackgroundTask(result.close),
    )


@app.get("/api/ask/threads")
def ask_thread_history(
    file_id: str | None = None,
    q: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    from ..ask_threads import list_threads

    try:
        return list_threads(file_id, query=q, page=page, page_size=page_size)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.patch("/api/ask/threads/{thread_id}")
def rename_ask_thread(
    thread_id: str,
    body: AskThreadTitleBody,
    file_id: str | None = None,
) -> dict:
    from ..ask_threads import rename_thread

    try:
        return rename_thread(thread_id, body.title, file_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="conversation not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.delete("/api/ask/threads/{thread_id}")
def delete_ask_thread(thread_id: str, file_id: str | None = None) -> dict:
    from ..ask_threads import delete_thread

    try:
        return delete_thread(thread_id, file_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="conversation not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# --------------------------------------------------------------------------- #
# pages
# --------------------------------------------------------------------------- #


def _wants_progressive_shell(request: Request) -> bool:
    """Use a fast shell for real browser navigation while preserving full SSR fallback."""
    if request.headers.get("hx-history-restore-request", "").lower() == "true":
        return False
    return request.headers.get("sec-fetch-dest", "").lower() == "document" or (
        request.headers.get("hx-request", "").lower() == "true"
        and request.headers.get("hx-target") == "app-view"
    )


def _stats(session) -> dict:
    # Every count shares the Library's non-trash visibility so a tile's number
    # always equals its linked destination's rows.
    visible = PlaudFile.is_trash.is_(False)
    total = session.scalar(select(func.count()).select_from(PlaudFile).where(visible)) or 0
    done = (
        session.scalar(
            select(func.count())
            .select_from(PlaudFile)
            .where(visible, PlaudFile.status == FileStatus.done)
        )
        or 0
    )
    processing = (
        session.scalar(
            select(func.count())
            .select_from(PlaudFile)
            # Same pending bucket as the Workspace-status card and the
            # state=generating alias.
            .where(
                visible,
                PlaudFile.status.in_(_STATE_ALIASES["generating"]),
                PlaudFile.id.not_in(_stalled_ids(session)),
            )
        )
        or 0
    )
    total_ms = (
        session.scalar(select(func.coalesce(func.sum(PlaudFile.duration_ms), 0)).where(visible))
        or 0
    )
    return {
        "total": total,
        "done": done,
        "processing": processing,
        "hours": round(total_ms / 3_600_000, 1),
    }


@app.get("/home", response_class=HTMLResponse)
def home(request: Request):
    with session_scope() as session:
        stalled = _stalled_ids(session)
        recent_rows = list(
            session.scalars(
                select(PlaudFile)
                .where(PlaudFile.is_trash.is_(False))
                .order_by(PlaudFile.start_time_ms.desc().nullslast(), PlaudFile.id)
                .limit(HOME_RECENT_LIMIT)
            )
        )
        attention_rows = list(
            session.scalars(
                select(PlaudFile)
                .where(
                    PlaudFile.is_trash.is_(False),
                    or_(
                        PlaudFile.status.in_(_STATE_ALIASES["attention"]),
                        PlaudFile.id.in_(stalled),
                    ),
                )
                .order_by(PlaudFile.updated_at.desc())
                .limit(6)
            )
        )
        metadata_only = (
            session.scalar(
                select(func.count())
                .select_from(PlaudFile)
                .where(PlaudFile.status == FileStatus.metadata_only)
            )
            or 0
        )
        import_run = session.scalar(
            select(ImportRun).order_by(ImportRun.created_at.desc()).limit(1)
        )
        automation_run = session.scalar(
            select(AutomationRun).order_by(AutomationRun.created_at.desc()).limit(1)
        )
        automation_count = session.scalar(select(func.count()).select_from(AutomationRun)) or 0
        stats = _stats(session)
        recent_files = _file_summaries(session, recent_rows)
        attention_files = _file_summaries(session, attention_rows)
        processing_files = _file_summaries(
            session,
            list(
                session.scalars(
                    select(PlaudFile)
                    .where(
                        PlaudFile.is_trash.is_(False),
                        PlaudFile.status.in_(_STATE_ALIASES["generating"]),
                        PlaudFile.id.not_in(stalled),
                    )
                    .order_by(PlaudFile.updated_at.desc())
                    .limit(3)
                )
            ),
        )
        # The stage that needs the user, so Home can say *what* is wrong.
        attention_ids = [item["id"] for item in attention_files]
        attention_stages: dict[str, str] = {}
        for file_id, stage, status in session.execute(
            select(StageRun.file_id, StageRun.stage, StageRun.status)
            .where(
                StageRun.file_id.in_(attention_ids),
                StageRun.status.in_([StageStatus.failed, StageStatus.degraded]),
            )
            .order_by(StageRun.id)
        ):
            attention_stages.setdefault(file_id, f"{stage.value}:{status.value}")
        home_templates = [
            note_template_item(row)
            for row in session.scalars(
                select(NoteTemplate)
                .where(NoteTemplate.is_active.is_(True))
                .order_by(
                    NoteTemplate.is_builtin.asc(),
                    NoteTemplate.created_at.desc(),
                    NoteTemplate.name,
                )
                .limit(4)
            )
        ]
    from ..plaud.connections import connection_status

    with session_scope() as session:
        plaud_connected = connection_status(session, get_settings())["ok"]
    ctx = _base_ctx(request, "home") | {
        "plaud_connected": plaud_connected,
        "recent_files": recent_files,
        "attention_files": attention_files,
        "attention_stages": attention_stages,
        "processing_files": processing_files,
        "home_templates": home_templates,
        "stats": stats,
        "metadata_only": metadata_only,
        "import_run": (
            {
                "status": import_run.status,
                "processed": import_run.processed,
                "total": import_run.total,
                "transcripts": import_run.transcript_count,
                "summaries": import_run.summary_count,
                "failed": import_run.failed_count,
            }
            if import_run
            else None
        ),
        "automation_count": automation_count,
        "automation_run": (
            {
                "status": automation_run.status,
                "file_id": automation_run.file_id,
                "created_at": automation_run.created_at.strftime("%b %d · %H:%M"),
            }
            if automation_run
            else None
        ),
    }
    return templates.TemplateResponse(request=request, name="home.html", context=ctx)


@app.get("/calendar", response_class=HTMLResponse)
def calendar_view(request: Request, month: str | None = None):
    """Read-only month view; a day opens the matching Files date filter."""
    from ..library_calendar import build_month

    with session_scope() as session:
        preferences = get_workspace_preferences(session)
        cal = build_month(session, month, preferences["timezone"], preferences["locale"])
    ctx = _base_ctx(request, "home") | {"cal": cal}
    return templates.TemplateResponse(request=request, name="calendar.html", context=ctx)


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    q: str | None = None,
    sort: str | None = None,
    dir: str | None = None,
    state: str | None = None,
    scene: str | None = None,
    view: str | None = None,
    folder: str | None = None,
    tag: str | None = None,
    ask_thread: str | None = None,
    origin: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    min_duration_minutes: str | None = None,
    max_duration_minutes: str | None = None,
    page: int = 1,
    workspace: bool = False,
    preserve_filelist: bool = False,
):
    active_page = (
        "ask"
        if request.query_params.get("ask") == "true" or ask_thread is not None
        else "recordings"
    )
    if not workspace and _wants_progressive_shell(request):
        keep_filelist = request.headers.get("x-localplaud-preserve-filelist", "").lower() == "true"
        workspace_url = request.url.include_query_params(workspace="true")
        if keep_filelist:
            workspace_url = workspace_url.include_query_params(preserve_filelist="true")
        return templates.TemplateResponse(
            request=request,
            name="index_loading.html",
            context=_base_ctx(request, active_page)
            | {
                "workspace_url": str(workspace_url),
                "preserve_filelist": keep_filelist,
            },
        )
    params = _parse_library_params(
        q,
        sort,
        dir,
        state,
        scene,
        view,
        folder,
        tag,
        origin,
        date_from,
        date_to,
        min_duration_minutes,
        max_duration_minutes,
    )
    with session_scope() as session:
        timezone_name = get_workspace_preferences(session)["timezone"]
        stalled = _stalled_ids(session)
        library_query = _library_query(params, timezone_name, stalled)
        total = (
            session.scalar(
                select(func.count()).select_from(library_query.order_by(None).subquery())
            )
            or 0
        )
        page_size = 100
        page_count = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, page_count))
        rows = list(
            session.scalars(
                library_query
                if active_page == "ask"
                else library_query.offset((page - 1) * page_size).limit(page_size)
            )
        )
        files = _file_summaries(session, rows)
        stats = _stats(session)
        facets = _library_facets(session, params)
        organization = _organization_summary(session)
        named_speakers = _named_speaker_summary(session)
        recent_ask_threads = list(
            session.scalars(
                select(AskThread)
                .where(AskThread.file_id.is_(None))
                .order_by(AskThread.updated_at.desc())
                .limit(5)
            )
        )
        selected_ask_thread = session.get(AskThread, ask_thread) if ask_thread else None
        if selected_ask_thread is not None and selected_ask_thread.file_id is not None:
            selected_ask_thread = None
        selected_ask_thread_data = (
            thread_to_dict(selected_ask_thread) if selected_ask_thread is not None else None
        )
    bulk_retry = None
    if params["state"] == "attention" or params["state"] in _ATTENTION_STATES:
        # Ask the batch itself what it would take, so the banner never promises
        # more. A stopped recording is not in it: each one offers its own retry.
        from ..worker.pipeline import queue_library_reprocess

        plan = queue_library_reprocess(
            statuses=sorted(_ATTENTION_STATES) if params["state"] == "attention" else [params["state"]],
            dry_run=True,
            include_trash=False,
            managed_resume=getattr(app.state, "managed_daemon", False),
        )
        bulk_retry = {
            "manual": plan["skipped"],
            "ready": plan["queued"],
            "stopped": len(stalled) if params["state"] == "attention" else 0,
            "no_audio": plan["no_audio"],
            "processing": plan["processing"],
        }
    ctx = _base_ctx(request, active_page) | {
        "files": files,
        "stats": stats,
        "q": params["q"],
        "lib": params,
        "facets": facets,
        "organization": organization,
        "states": [s.value for s in FileStatus],
        "attention_states": _ATTENTION_STATES,
        "state_words": _STATE_WORDS,
        "bulk_retry": bulk_retry,
        "ask_threads": [{"id": row.id, "title": row.title} for row in recent_ask_threads],
        "selected_ask_thread": selected_ask_thread_data,
        "ask_skills": list_ask_skills("library"),
        "named_speakers": named_speakers,
        "pagination": {
            "page": page,
            "pages": page_count,
            "page_size": page_size,
            "total": total,
        },
        "preserve_filelist": preserve_filelist or not workspace,
        "return_to": _library_return_url(request),
        "return_to_param": quote(_library_return_url(request), safe=""),
    }
    return templates.TemplateResponse(request=request, name="index.html", context=ctx)


@app.get("/search", response_class=HTMLResponse)
def search(
    request: Request,
    q: str | None = None,
    folder: str | None = None,
    tag: str | None = None,
    origin: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    from .surfaces import library_search

    result = library_search(q, folder, tag, origin, date_from, date_to)
    with session_scope() as session:
        organization = _organization_summary(session)
    ctx = _base_ctx(request, "search") | {
        "q": q or "",
        "groups": result["groups"],
        "organization": organization,
        "search_filters": result["search_filters"],
    }
    return templates.TemplateResponse(request=request, name="search.html", context=ctx)


@app.get("/templates", response_class=HTMLResponse)
def template_library(
    request: Request,
    tab: str = "my",
    q: str = "",
    category: str | None = None,
):
    from .surfaces import template_library_context

    ctx = _base_ctx(request, "templates") | template_library_context(tab, q, category)
    return templates.TemplateResponse(request=request, name="templates.html", context=ctx)


@app.get("/explore", response_class=HTMLResponse)
def explore_hub(request: Request):
    """Phone Explore tab: local status hero plus grouped entry points (Plaud app parity)."""
    with session_scope() as session:
        stats = _stats(session)
        automation_count = (
            session.scalar(
                select(func.count()).select_from(AutomationRule).where(AutomationRule.enabled)
            )
            or 0
        )
        template_count = (
            session.scalar(
                select(func.count())
                .select_from(NoteTemplate)
                .where(NoteTemplate.is_active.is_(True))
            )
            or 0
        )
    ctx = _base_ctx(request, "explore") | {
        "stats": stats,
        "automation_count": automation_count,
        "template_count": template_count,
    }
    return templates.TemplateResponse(request=request, name="explore.html", context=ctx)


@app.get("/discover", response_class=HTMLResponse)
def discover_automations(request: Request):
    from ..automations import rule_display_names
    from ..email_integrations import list_email_integrations
    from ..integrations import list_webhook_integrations
    from .automations import list_rules, list_runs

    with session_scope() as session:
        organization = _organization_summary(session)
        profile_rows = list(
            session.scalars(
                select(ExecutionProfile).order_by(
                    ExecutionProfile.name, ExecutionProfile.version.desc()
                )
            )
        )
        profiles = _profile_egress_rows(session, profile_rows)
        default_profile_id = next(
            (
                row.id
                for row in sorted(profile_rows, key=lambda row: (row.version, row.id), reverse=True)
                if row.is_system_default
            ),
            None,
        )
        note_templates = [
            {
                "key": row.key,
                "name": row.name,
                "version": row.version,
                "profile_id": row.execution_profile_id,
            }
            for row in session.scalars(
                select(NoteTemplate)
                .where(NoteTemplate.is_active.is_(True))
                .order_by(NoteTemplate.name)
            )
        ]
        webhook_integrations = [
            item for item in list_webhook_integrations(session) if item["enabled"]
        ]
        email_integrations = [item for item in list_email_integrations(session) if item["enabled"]]
    automation_rules = list_rules()["rules"]
    automation_runs = list_runs(limit=50)["runs"]
    with session_scope() as session:
        display_names = rule_display_names(session)
        run_items = automation_runs + [rule["last_run"] for rule in automation_rules if rule["last_run"]]
        file_ids = {run["file_id"] for run in run_items}
        titles = {row.id: row.display_title for row in session.scalars(
            select(PlaudFile).where(PlaudFile.id.in_(file_ids))
        )}
        rule_names = {rule["id"]: rule["name"] for rule in automation_rules}
        for run in run_items:
            run["file_title"] = titles.get(run["file_id"], run["file_id"])
            run["rule_name"] = (run.get("detail") or {}).get("rule_name") or rule_names.get(run.get("rule_id"))
    from ..template_auto import recommend_template

    template_profiles = {row["key"]: row["profile_id"] for row in note_templates}
    template_profiles["auto"] = template_profiles.get(recommend_template()["key"])
    ctx = _base_ctx(request, "discover")
    for rule in automation_rules:
        rule["sentence"] = rule_sentence(rule, translate=ctx["t"], names=display_names)
    ctx |= {
        "automation_rules": automation_rules,
        "automation_runs": automation_runs,
        "organization": organization,
        "profiles": profiles,
        "profile_by_id": {profile["id"]: profile for profile in profiles},
        "default_profile_id": default_profile_id,
        "note_templates": note_templates,
        "template_profile_ids": template_profiles,
        "default_automation_template_key": DEFAULT_AUTOMATION_TEMPLATE_KEY,
        "webhook_integrations": webhook_integrations,
        "email_integrations": email_integrations,
        "application_catalog": [
            {
                "name": "Local AutoFlow",
                "detail": "Rules created and fully editable in this Web App.",
                "count": sum(1 for rule in automation_rules if rule["editable"]),
                "status": "available",
            },
            {
                "name": "External rule owners",
                "detail": "Mirrored rules stay visible but can only be edited by their owner.",
                "count": sum(1 for rule in automation_rules if not rule["editable"]),
                "status": "connected"
                if any(not rule["editable"] for rule in automation_rules)
                else "idle",
            },
            {
                "name": "Authorized webhooks",
                "detail": "Scoped HTTPS or explicitly allowed private destinations.",
                "count": len(webhook_integrations),
                "status": "configured" if webhook_integrations else "setup",
                "href": "/settings#webhook-integrations",
            },
            {
                "name": "Authorized email",
                "detail": "Scoped SMTP destinations with environment-only passwords.",
                "count": len(email_integrations),
                "status": "configured" if email_integrations else "setup",
                "href": "/settings#email-integrations",
            },
        ],
    }
    return templates.TemplateResponse(request=request, name="discover.html", context=ctx)


@app.get("/ui/sidebar-tags", response_class=HTMLResponse)
def sidebar_tags_fragment(request: Request):
    with session_scope() as session:
        tags = _tag_usage_rows(session)
        locale = get_workspace_preferences(session)["locale"]
    return templates.TemplateResponse(
        request=request,
        name="_sidebar_tags.html",
        context={"request": request, "tags": tags, "t": translator(locale)},
    )


@app.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request):
    from .automations import list_notifications

    rows = list_notifications(limit=200)["notifications"]
    return templates.TemplateResponse(
        request=request,
        name="notifications.html",
        context=_base_ctx(request, "notifications") | {"notifications": rows},
    )


_waveform_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="localplaud-waveform")
_waveform_jobs: dict[tuple[str, int, int, int], Future[list[float]]] = {}
_waveform_jobs_lock = Lock()


@app.get("/audio/{file_id}")
def audio(file_id: str):
    from ..imports import ensure_playable_audio

    try:
        path = ensure_playable_audio(file_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        # Historically this endpoint treats every unavailable audio source as
        # missing, whether the row exists or not.
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - expose a bounded provider failure
        raise HTTPException(status_code=502, detail=f"could not restore Plaud audio: {exc}") from exc
    return audio_file_response(path)


@app.get("/audio/{file_id}/waveform")
def audio_waveform(file_id: str, buckets: int = 180):
    import subprocess

    from ..imports import ensure_playable_audio
    from ..waveform import cached_waveform_peaks, waveform_peaks

    try:
        path = ensure_playable_audio(file_id)
    except LookupError as exc:
        # Preserve the waveform endpoint's historical "audio unavailable"
        # contract even when the recording id itself does not exist.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"could not restore Plaud audio: {exc}") from exc
    buckets = min(max(int(buckets), 32), 500)
    try:
        peaks = cached_waveform_peaks(path, buckets=buckets)
    except (subprocess.SubprocessError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"could not build waveform: {exc}") from exc
    if peaks is not None:
        return {"file_id": file_id, "buckets": len(peaks), "peaks": peaks}
    stat = Path(path).stat()
    job_key = (str(path), buckets, stat.st_size, stat.st_mtime_ns)
    with _waveform_jobs_lock:
        future = _waveform_jobs.get(job_key)
        if future is None:
            future = tracked_submit(_waveform_executor, waveform_peaks, path, buckets=buckets)
            _waveform_jobs[job_key] = future
    if not future.done():
        return JSONResponse(
            {"file_id": file_id, "status": "processing"},
            status_code=202,
            headers={"Retry-After": "1"},
        )
    try:
        peaks = future.result()
    except (subprocess.SubprocessError, ValueError) as exc:
        with _waveform_jobs_lock:
            _waveform_jobs.pop(job_key, None)
        raise HTTPException(status_code=500, detail=f"could not build waveform: {exc}") from exc
    with _waveform_jobs_lock:
        _waveform_jobs.pop(job_key, None)
    return {"file_id": file_id, "buckets": len(peaks), "peaks": peaks}


@app.get("/api/files/{file_id}/acceptance")
def recording_acceptance(file_id: str) -> dict:
    from ..acceptance import subscription_independence_report

    try:
        return subscription_independence_report(file_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/files/{file_id}/refresh-cloud-artifacts")
def refresh_recording_cloud_artifacts(file_id: str) -> dict:
    settings = get_settings()
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None or row.is_trash:
            raise HTTPException(status_code=404, detail="recording not found")
        if (row.origin or "plaud") != "plaud":
            raise HTTPException(status_code=422, detail="recording is not from Plaud")
    try:
        from ..plaud import make_plaud_client
        from ..poller.poll import refresh_cloud_artifacts_for

        with make_plaud_client(settings.plaud) as client:
            transcript, _notes_present = refresh_cloud_artifacts_for(client, file_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=sanitize_error(exc)) from exc
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None or row.is_trash:
            raise HTTPException(status_code=404, detail="recording not found")
        row.cloud_artifacts_synced_at = datetime.now(UTC)
        notes = session.scalar(
            select(func.count())
            .select_from(Summary)
            .where(Summary.file_id == file_id, Summary.source.in_(("cloud", "plaud")))
        ) or 0
    return {"transcript": transcript, "notes": notes}


@app.get("/file/{file_id}/acceptance-panel", response_class=HTMLResponse)
def recording_acceptance_panel(request: Request, file_id: str):
    from ..acceptance import subscription_independence_report

    try:
        acceptance = subscription_independence_report(file_id)
    except LookupError:
        return HTMLResponse("Not found", status_code=404)
    return templates.TemplateResponse(
        request=request,
        name="_acceptance_panel.html",
        context=_base_ctx(request, "recordings") | {"file_id": file_id, "acceptance": acceptance},
    )


def _canonical_raw_row(r: PlaudFile, settings) -> Transcript | None:
    """The raw transcript selected by configured provenance rules."""
    if settings.pipeline.artifact_mode == "independent":
        return r.local_transcript
    if settings.pipeline.prefer_cloud_artifacts:
        return r.plaud_transcript or r.local_transcript
    return r.local_transcript


def _canonical_revision(r: PlaudFile, raw_row: Transcript | None):
    """Latest correction in the selected raw transcript's provenance lane."""
    source = raw_row.source if raw_row is not None else "local"
    return r.corrected_transcript_for_source(source)


def _transcript_page_token(row: Transcript) -> str:
    payload = json.dumps(
        {
            "created_at": row.created_at.isoformat(),
            "segments": row.segments or [],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:24]


def _raw_transcript_version(row: Transcript) -> str:
    return f"{row.id}:{_transcript_page_token(row)}"


def _stale_raw_edit(raw: Transcript | None, revision: int, base_raw_version: str | None) -> bool:
    """Revision zero must identify the raw snapshot the editor actually saw."""
    return revision == 0 and raw is not None and base_raw_version != _raw_transcript_version(raw)


_STALE_RAW_EDIT = (
    "The original transcript changed. Open this recording in a new tab "
    "to review it and reapply your changes."
)


def _recording_edit_blocked(row: PlaudFile) -> bool:
    """Derived generation owns a stable input snapshot while its lease is active."""
    from ..worker.pipeline import processing_claim_active

    return processing_claim_active(row)


def _guard_ask_evidence_mutation(session, file_id: str | None) -> None:
    """Map the durable Ask evidence lease to the Web API's conflict contract."""
    from ..worker.knowledge_index import (
        KnowledgeIndexBusyError,
        reject_active_ask_evidence_mutation,
    )

    try:
        reject_active_ask_evidence_mutation(session, file_id)
    except KnowledgeIndexBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _serialize_transcript_mutation(session, file_id: str) -> None:
    """Lock the recording before checking the durable processing claim."""
    from ..providers.usage import lock_cost_budget

    lock_cost_budget(session, file_id)
    _guard_ask_evidence_mutation(session, file_id)


def _queue_transcript_reindex(session, file_id: str, *, names_only: bool = False) -> None:
    """Invalidate stale derivatives and leave a daemon-resumable index marker."""
    _mark_derived_stale(
        session,
        file_id,
        (StageName.index,) if names_only else _DERIVED_REGENERATION_STAGES,
    )
    run = session.scalar(
        select(StageRun).where(
            StageRun.file_id == file_id,
            StageRun.stage == StageName.index,
        )
    )
    assert run is not None
    run.detail = dict(run.detail or {}) | {
        "reindex_only": True,
        "reason": "speaker names changed" if names_only else "canonical transcript changed",
    }


def _start_transcript_reindex(
    file_id: str,
    *,
    expected_revision: int,
    expected_speaker_names: dict[str, str],
) -> bool:
    """Start the eager reindex while preserving the durable queue on failure."""
    from ..worker.reindex import reindex_file

    settings = get_settings()
    if not settings.pipeline.index:
        return False
    try:
        tracked_thread(
            target=reindex_file,
            args=(file_id, settings),
            kwargs={
                "expected_revision": expected_revision,
                "expected_speaker_names": expected_speaker_names,
            },
            daemon=True,
        ).start()
    except RuntimeError:
        return False
    return True


_WORD_SPAN_LIMIT = 600


def _segment_word_spans(segment: dict) -> list[dict] | None:
    """Timed word spans that reproduce the segment text exactly, else None.

    Word-level playback highlighting must never alter what the reader sees: an
    edited segment (whose words were cleared) or providers whose word tokens do
    not losslessly rebuild the text fall back to plain segment text."""
    words = segment.get("words") or []
    text = (segment.get("text") or "").strip()
    if not words or not text or len(words) > _WORD_SPAN_LIMIT:
        return None
    tokens = [str(word.get("text") or word.get("word") or "") for word in words]
    if "".join(tokens).strip() == text:
        spans = tokens
        spans[0] = spans[0].lstrip()
    elif " ".join(token.strip() for token in tokens) == text:
        spans = [(" " if index else "") + token.strip() for index, token in enumerate(tokens)]
    else:
        return None
    out = []
    for token, word in zip(spans, words, strict=True):
        try:
            start = float(word.get("start"))
            end = float(word.get("end"))
        except (TypeError, ValueError):
            return None
        out.append({"text": token, "start": round(start, 2), "end": round(end, 2)})
    return out


@app.get("/file/{file_id}/transcript-page", response_class=HTMLResponse)
def recording_transcript_page(
    request: Request,
    file_id: str,
    source: str = "canonical",
    view: str = "corrected",
    revision: int | None = None,
    page_revision: int | None = None,
    page_transcript_id: int | None = None,
    page_transcript_token: str | None = None,
    offset: int = 0,
    limit: int = 120,
    return_to: str | None = None,
    tab: str = "transcript",
    t: str | None = None,
    include_speakers: bool = False,
):
    settings = get_settings()
    offset = max(0, offset)
    limit = min(max(20, limit), 200)
    if source not in {"canonical", "imported", "local"}:
        return HTMLResponse("Unknown transcript source", status_code=422)
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            return HTMLResponse("Not found", status_code=404)
        canonical_raw = _canonical_raw_row(row, settings)
        raw_row = row.local_transcript if source == "local" else canonical_raw
        corrected = _canonical_revision(row, raw_row)
        selected_revision = None
        pinned_transcript_id = None
        pinned_transcript_token = None
        can_edit = False
        transcript_revision = None
        if source == "imported":
            if offset > 0 and (page_transcript_id is None or page_transcript_token is None):
                return HTMLResponse("Transcript version is required", status_code=409)
            transcript_row = (
                session.get(Transcript, page_transcript_id)
                if page_transcript_id is not None
                else row.plaud_transcript
            )
            if transcript_row is not None and (
                transcript_row.file_id != file_id or transcript_row.source not in {"cloud", "plaud"}
            ):
                return HTMLResponse("Transcript version not found", status_code=404)
            if page_transcript_id is not None and transcript_row is None:
                return HTMLResponse("Transcript version not found", status_code=404)
            if (
                transcript_row is not None
                and page_transcript_token is not None
                and _transcript_page_token(transcript_row) != page_transcript_token
            ):
                return HTMLResponse("Transcript version not found", status_code=404)
            segments = list(transcript_row.segments or []) if transcript_row else []
            pinned_transcript_id = transcript_row.id if transcript_row is not None else None
            pinned_transcript_token = (
                _transcript_page_token(transcript_row) if transcript_row is not None else None
            )
        elif raw_row is None:
            if offset > 0:
                return HTMLResponse("Transcript version is required", status_code=409)
            if page_transcript_id is not None:
                return HTMLResponse("Transcript version not found", status_code=404)
            segments = []
        elif view == "raw" or corrected is None:
            if offset > 0 and (page_transcript_id is None or page_transcript_token is None):
                return HTMLResponse("Transcript version is required", status_code=409)
            transcript_row = (
                session.get(Transcript, page_transcript_id)
                if page_transcript_id is not None
                else raw_row
            )
            if transcript_row is None or (
                transcript_row.file_id != file_id or transcript_row.source != raw_row.source
            ):
                return HTMLResponse("Transcript version not found", status_code=404)
            if (
                page_transcript_token is not None
                and _transcript_page_token(transcript_row) != page_transcript_token
            ):
                return HTMLResponse("Transcript version not found", status_code=404)
            segments = list(transcript_row.segments or [])
            pinned_transcript_id = transcript_row.id
            pinned_transcript_token = _transcript_page_token(transcript_row)
            can_edit = corrected is None
        else:
            if offset > 0 and revision is None and page_revision is None:
                return HTMLResponse("Transcript revision is required", status_code=409)
            requested_revision = revision if revision is not None else page_revision
            selected_revision = next(
                (
                    item
                    for item in row.transcript_revisions
                    if item.source == raw_row.source and item.revision == requested_revision
                ),
                None,
            )
            if requested_revision is not None and selected_revision is None:
                return HTMLResponse("Transcript revision not found", status_code=404)
            selected_revision = selected_revision or corrected
            segments = list(selected_revision.segments or [])
            transcript_revision = selected_revision.revision
            can_edit = revision is None
        page_segments = [
            dict(seg) | {"word_spans": _segment_word_spans(seg)}
            for seg in segments[offset : offset + limit]
        ]
        next_offset = offset + limit if offset + limit < len(segments) else None
        speaker_names = speaker_labels(session, file_id)
        explicit_names = display_names(session, file_id)
        translate = translator(get_workspace_preferences(session)["locale"])
        speaker_names = {
            key: (label if key in explicit_names else
                  translate("Speaker {number}").format(number=label.removeprefix("Speaker ")))
            for key, label in speaker_names.items()
        }
        speaker_options = [
            {"key": key, "name": speaker_names.get(key) or key}
            for key in _speaker_keys_for_editing(session, row, segments)
        ]
        local_raw_version = (
            f"{pinned_transcript_id}:{pinned_transcript_token}"
            if offset == 0 and pinned_transcript_id is not None
            and source != "imported" and raw_row.source == "local"
            else None
        )
        can_edit = can_edit and source != "imported" and raw_row is canonical_raw
        edit_raw_version = (
            f"{pinned_transcript_id}:{pinned_transcript_token}"
            if can_edit and pinned_transcript_id is not None else None
        )
        speaker_controls = (
            _recording_speaker_controls(session, row, raw_row, corrected)
            | {"id": file_id, "can_edit": can_edit}
            if include_speakers and local_raw_version and view == "raw"
            and revision is None and page_transcript_id is None
            else None
        )
    return_to = _validated_library_return_url(return_to)
    tab = tab if tab in {"transcript", "notes", "mindmap", "ask"} else "transcript"
    playback_second = _safe_playback_second(t)
    return templates.TemplateResponse(
        request=request,
        name="_transcript_page.html",
        context=_base_ctx(request, "recordings")
        | {
            "file_id": file_id,
            "source": source,
            "view": view,
            "revision": revision,
            "page_revision": (
                selected_revision.revision
                if selected_revision is not None and revision is None
                else None
            ),
            "page_transcript_id": pinned_transcript_id,
            "page_transcript_token": pinned_transcript_token,
            "local_raw_version": local_raw_version,
            "edit_raw_version": edit_raw_version,
            "offset": offset,
            "limit": limit,
            "segments": page_segments,
            "next_offset": next_offset,
            "speaker_names": speaker_names,
            "speaker_options": speaker_options,
            "can_edit": can_edit,
            "speaker_controls": speaker_controls,
            "transcript_revision": transcript_revision,
            "return_to": return_to,
            "tab": tab,
            "playback_second": playback_second,
        },
        headers={"X-Localplaud-Raw-Version": local_raw_version, "Cache-Control": "no-store"}
        if local_raw_version else None,
    )


@app.get("/api/files/{file_id}/transcript-matches")
def recording_transcript_matches(
    file_id: str,
    text: str,
    source: str = "canonical",
    view: str = "corrected",
    revision: int | None = None,
    limit: int = 3,
):
    """Transcript paragraphs that read most like a passage of a note.

    Lexical candidates for the reader to verify by listening, computed from the
    transcript version the workspace shows. Read-only; never calls a model.
    """
    from ..source_match import match_segments

    text = text.strip()[:2000]
    if not text:
        return JSONResponse({"detail": "Text is required"}, status_code=422)
    if source not in {"canonical", "local"} or view not in {"corrected", "raw"}:
        return JSONResponse({"detail": "Unknown transcript view"}, status_code=422)
    settings = get_settings()
    with session_scope() as session:
        row = session.get(PlaudFile, file_id)
        if row is None:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        canonical_raw = _canonical_raw_row(row, settings)
        raw_row = row.local_transcript if source == "local" else canonical_raw
        if raw_row is None:
            return {"matches": [], "revision": None, "view": view}
        corrected = _canonical_revision(row, raw_row)
        selected = None
        if view == "corrected" and corrected is not None:
            selected = corrected
            if revision is not None:
                selected = next(
                    (
                        item
                        for item in row.transcript_revisions
                        if item.source == raw_row.source and item.revision == revision
                    ),
                    None,
                )
                if selected is None:
                    return JSONResponse(
                        {"detail": "Transcript revision not found"}, status_code=404
                    )
        segments = list((selected.segments if selected is not None else raw_row.segments) or [])
        labels = speaker_labels(session, file_id)
        explicit = display_names(session, file_id)
        translate = translator(get_workspace_preferences(session)["locale"])
        matches = match_segments(text, segments, limit=min(max(1, limit), 5))
        for match in matches:
            key = match.pop("speaker")
            label = labels.get(key) if key else None
            if label and key not in explicit:
                label = translate("Speaker {number}").format(number=label.removeprefix("Speaker "))
            match["speaker"] = label
            match["speaker_key"] = key
    return {
        "matches": matches,
        "revision": selected.revision if selected is not None else None,
        "view": "corrected" if selected is not None else "raw",
    }


def _lineage_label(input_transcript_revision: int | None) -> str:
    if input_transcript_revision == 0:
        return "raw ASR"
    if input_transcript_revision is not None:
        return f"transcript rev {input_transcript_revision}"
    return "legacy / unknown transcript"


def _fmt_history_time(value: datetime | None) -> str | None:
    return value.strftime("%b %d, %Y · %H:%M") if value else None


def _epoch_ms(value: datetime | None) -> int | None:
    """Stored timestamps are UTC; SQLite hands them back without a zone."""
    if value is None:
        return None
    return int((value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp() * 1000)


_NOTE_HISTORY_PREVIEW_LIMIT = 20


def _note_history_entries(
    rows: list[SummaryRevision],
    live_fingerprint: str,
    limit: int = _NOTE_HISTORY_PREVIEW_LIMIT,
) -> list[dict]:
    """Newest-first archived versions of one generated output, bounded for UI."""
    return [
        {
            "revision": item.revision,
            "title": item.title,
            "content_md": item.content_md,
            "template_version": item.template_version,
            "llm_provider": item.llm_provider,
            "model": item.model,
            "created_at": _fmt_history_time(item.created_at),
            "archived_at": _fmt_history_time(item.archived_at),
            "archive_reason": item.archive_reason,
            "lineage_label": _lineage_label(item.input_transcript_revision),
            "input_transcript_source": item.input_transcript_source,
            "is_current": content_fingerprint(item) == live_fingerprint,
        }
        for item in rows[:limit]
    ]


def _speaker_talk_stats(segments: list[dict], samples: int = 2) -> dict[str, dict]:
    """Per-speaker talk time and a few representative clips for naming voices."""
    stats: dict[str, dict] = {}
    for segment in segments or []:
        key = segment.get("speaker")
        if not key:
            continue
        try:
            start = float(segment.get("start") or 0)
            end = float(segment.get("end") or start)
        except (TypeError, ValueError):
            continue
        entry = stats.setdefault(key, {"seconds": 0.0, "candidates": []})
        entry["seconds"] += max(0.0, end - start)
        text = (segment.get("text") or "").strip()
        if text:
            entry["candidates"].append((end - start, start, end, text))
    out: dict[str, dict] = {}
    for key, entry in stats.items():
        # Longest utterances identify a voice best; present them in time order.
        best = sorted(entry["candidates"], key=lambda item: -item[0])[:samples]
        out[key] = {
            "seconds": round(entry["seconds"], 1),
            "samples": [
                {"start": round(start, 2), "end": round(end, 2), "text": text[:220]}
                for _length, start, end, text in sorted(best, key=lambda item: item[1])
            ],
        }
    return out


def _recording_speaker_controls(session, recording, raw, corrected) -> dict:
    from ..voice_suggestions import automatic_names, speaker_suggestions

    # The latest correction drives speaker samples even while viewing raw ASR.
    segments = corrected.segments if corrected is not None else raw.segments if raw else []
    names = display_names(session, recording.id)
    labels = speaker_labels(session, recording.id)
    fallback_names = speaker_labels(session, recording.id, anonymous=True)
    stats = _speaker_talk_stats(segments)
    suggestions = speaker_suggestions(session, recording.id)
    automatic = automatic_names(session, recording.id)
    speakers = [
        {
            "key": key,
            "name": names.get(key),
            "display_label": labels.get(key, key),
            "automatic": automatic.get(key),
            "suggestion": None if names.get(key) else suggestions.get(key),
        } | stats.get(key, {"seconds": 0, "samples": []})
        for key in _speaker_keys_for_editing(session, recording, segments)
    ]
    return {
        "speakers": speakers,
        "speaker_names": names,
        "speaker_labels": labels,
        "speaker_fallback_names": fallback_names,
    }


_NOTES_STAGE_KEYS = ("summarize", "notes", "summary")


def _notes_boundary(stages: dict, connections: dict, no_egress: bool) -> dict:
    """Where generated notes would run: local host, remote worker, or cloud."""
    choice = next((stages[key] for key in _NOTES_STAGE_KEYS if stages.get(key)), None)
    if not choice:
        return {"privacy": "unknown", "connection": None, "model": None, "no_egress": no_egress}
    connection = connections.get(choice.get("connection"))
    target = (connection.execution_target if connection is not None else None) or "local"
    egress = bool(connection.data_egress) if connection is not None else False
    if target == "local" and not egress:
        privacy = "local"
    elif target in {"remote", "remote-worker", "worker"}:
        privacy = "remote"
    else:
        privacy = "cloud"
    return {
        "privacy": privacy,
        "connection": choice.get("connection"),
        "model": choice.get("model"),
        "no_egress": no_egress,
    }


def _profile_egress_rows(session, rows) -> list[dict]:
    """Execution profiles with where each may send recording data.

    ``sends_to`` names the connections off this host that a stage or one of its
    fallbacks uses; a profile that only *allows* egress has none.
    """
    from ..db.models import ProviderConnection

    connections = {row.key: row for row in session.scalars(select(ProviderConnection))}

    def used(profile):
        for selection in profile.stage_selections:
            yield selection.connection.key
        for candidates in ((profile.fallback_policy or {}).get("stages") or {}).values():
            for candidate in candidates or []:
                yield candidate.get("connection")

    result = []
    for row in rows:
        away = {
            connections[key].name
            for key in used(row)
            if key in connections and connections[key].data_egress
        }
        result.append(
            {
                "id": row.id,
                "name": row.name,
                "version": row.version,
                "no_egress": bool(row.no_egress),
                "sends_to": [] if row.no_egress else sorted(away),
            }
        )
    return result


def _diarization_state(stage_runs, transcript: dict | None, speakers: list[dict]) -> dict:
    """Workspace-facing diarization health for the shown transcript.

    Whisper never labels speakers, so a transcript without diarization output is
    a degraded result that the workspace must say out loud rather than present
    as complete. Imported or empty transcripts are not judged here."""
    run = next((item for item in stage_runs if item.stage == StageName.diarize), None)
    status = run.status.value if run is not None else None
    if transcript is None or not transcript.get("segments"):
        return {"degraded": False, "status": status, "error": None}
    has_speakers = any(seg.get("speaker") for seg in transcript["segments"]) or bool(speakers)
    degraded = (not has_speakers) or status in {
        StageStatus.failed.value,
        StageStatus.degraded.value,
        StageStatus.skipped.value,
    }
    return {
        "degraded": degraded,
        "status": status,
        "has_speakers": has_speakers,
        "error": (
            sanitize_error(run.error, max_length=300) if run is not None and run.error else None
        ),
    }


def _notes_stage_state(stage_runs) -> dict:
    """Generation state of the notes stage for progress and failure recovery."""
    run = next((item for item in stage_runs if item.stage == StageName.summarize), None)
    if run is None:
        return {"status": None, "error": None, "provider": None, "model": None}
    return {
        "status": run.status.value,
        "error": sanitize_error(run.error, max_length=500) if run.error else None,
        "provider": run.provider,
        "model": run.model,
        "started_ms": _epoch_ms(run.started_at) if run.status == StageStatus.running else None,
    }


def _latest_transcription_attempt(session, file_id: str):
    attempt = session.scalar(
        select(StageAttempt)
        .where(StageAttempt.file_id == file_id, StageAttempt.stage == StageName.transcribe)
        .order_by(StageAttempt.attempt.desc())
        .limit(1)
    )
    if attempt is not None:
        # Resume can reuse a saved transcript and mark the StageRun completed
        # without executing ASR. The attempt describes what actually happened.
        return attempt, attempt.attempt
    run = session.scalar(
        select(StageRun).where(StageRun.file_id == file_id, StageRun.stage == StageName.transcribe)
    )
    return run, run.attempts if run else 0


# Whisper sizes that need clearly less memory than large-v3-turbo. "medium" is
# left out on purpose: it is about as large.
_SMALLER_SPEECH_MODELS = {
    "faster-whisper": ("small", "base"),
    "mlx-whisper": ("mlx-community/whisper-small-mlx", "mlx-community/whisper-base-mlx"),
}


def _smaller_speech_models(selection: dict | None, failed_model: str | None = None) -> list[str]:
    """Local models a person may pick for one retry after running out of memory.

    Only sizes below the one that just failed: offering it again cannot help.
    """
    selection = selection or {}
    if selection.get("execution_target", "local") != "local":
        return []
    models = _SMALLER_SPEECH_MODELS.get(selection.get("provider_type") or "", ())
    for current in (failed_model, selection.get("model")):
        for index, size in enumerate(("small", "base")):
            if re.search(rf"\b{size}\b", current or ""):
                return list(models[index + 1 :])
    return list(models)


def _with_speech_model(snapshot: dict, model: str) -> dict:
    """The same resolved profile with another speech model, for this retry only."""
    chosen = json.loads(json.dumps(snapshot))
    transcribe = chosen["stages"]["transcribe"]
    align = chosen["stages"].get("align") or {}
    if (align.get("connection"), align.get("model")) == (
        transcribe.get("connection"),
        transcribe.get("model"),
    ):
        align["model"] = model
        (align.get("options") or {}).pop("model", None)
    transcribe["model"] = model
    # Stage options are applied last by the worker. Keep the one-shot model authoritative.
    (transcribe.get("options") or {}).pop("model", None)
    return chosen


def _transcription_retry_token(snapshot: dict, attempt_number: int) -> str:
    payload = json.dumps([snapshot, attempt_number], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _transcription_retry_state(
    session, recording, settings, *, snapshot=None, web_only=False, include_first_completion=False
) -> dict:
    from ..providers.fallback import candidate_snapshots
    from ..providers.service import resolve_recording_profile
    from ..worker.claims import standalone_retry_owner_status
    from ..worker.pipeline import processing_claim_active, transcription_retry_stopped

    attempt, number = _latest_transcription_attempt(session, recording.id)
    intent = recording.transcription_retry
    if attempt is None and intent is None:
        return {}
    published = bool(intent and intent.get("asr_published"))
    stopped = bool(intent and transcription_retry_stopped(recording, settings))
    leased = processing_claim_active(recording)
    retry_has_token = bool(intent and recording.processing_token)
    owner = standalone_retry_owner_status(recording) if retry_has_token else None
    recovering = owner == "dead"
    unverified_lease = bool(
        retry_has_token and leased and owner == "unknown"
        and not recording.processing_token.startswith("daemon:")
    )
    active = leased and not recovering and not unverified_lease
    attempt_status = attempt.status.value if attempt else None
    retry_owns_attempt = bool(intent and intent.get("attempt") == number)
    speech_failed = retry_owns_attempt and attempt_status in {"failed", "degraded"}
    attempt_on_lease = retry_owns_attempt and leased and (
        intent.get("attempt_claim")
        == hashlib.sha256(recording.processing_token.encode()).hexdigest()
    )
    running_status = "unverified" if unverified_lease else "running" if active else "interrupted"
    attempt_running_status = running_status
    if intent is not None and not attempt_on_lease and not unverified_lease:
        attempt_running_status = "interrupted"
    status = attempt_status
    if published:
        status = "completed"
    elif intent is not None:
        if active and attempt_on_lease and attempt_status == "running":
            status = "running"
        elif unverified_lease and attempt_on_lease and attempt_status == "running":
            status = "unverified"
        elif stopped:
            status = attempt_status if speech_failed else "retry_failed"
        elif attempt_status == "running" and (
            attempt_on_lease or (not leased and retry_owns_attempt)
        ):
            status = "interrupted"
        else:
            status = "queued"
    elif status == "running" and not active:
        status = "interrupted"
    if intent is None and number == 1 and status == "running":
        # Ordinary first-pass ASR uses the recording readiness poller.
        return {}
    if intent is None and status not in {"failed", "degraded", "interrupted", "running"} and (
        status != "completed" or (number < 2 and not include_first_completion)
    ):
        return {}
    raw = recording.local_transcript
    selection = None
    problem = None
    fallbacks = []
    token = None
    requested = intent["snapshot"]["stages"]["transcribe"] if intent is not None else None
    provider, model = (attempt.provider, attempt.model) if attempt else (None, None)
    if intent is not None and not published and status in {"queued", "retry_failed"}:
        provider = requested.get("provider_type") or requested.get("connection")
        model = requested["model"]
    if intent is not None and not active:
        if not published and not settings.pipeline.transcribe:
            problem = "Transcription is disabled in the current configuration."
        elif not recording.audio_path or not Path(recording.audio_path).is_file():
            problem = (
                "Restore the audio to finish processing the saved transcript." if published
                else "Restore the audio before retrying transcription."
            )
    waiting = bool(
        intent and not active and not unverified_lease
        and not stopped and not problem and not recording.is_trash
    )
    resume_allowed = bool(
        intent and not retry_has_token and not problem and not recording.is_trash
        and (stopped or web_only)
    )
    failed = status in {"failed", "degraded", "interrupted", "retry_failed"}
    if (
        failed and not leased and not retry_has_token
        and (intent is None or stopped) and not recording.is_trash
    ):
        if not recording.audio_path or not Path(recording.audio_path).is_file():
            problem = "Restore the audio before retrying transcription."
        elif not settings.pipeline.transcribe:
            problem = "Transcription is disabled in the current configuration."
        else:
            try:
                if snapshot is None:
                    snapshot = resolve_recording_profile(
                        session,
                        recording.id,
                        template_key=recording.note_template_key or settings.pipeline.summary_template,
                    ).to_dict()
            except ValueError:
                snapshot = {}
            selection = (snapshot.get("stages") or {}).get("transcribe")
            if selection:
                token = _transcription_retry_token(snapshot, number)
                fallbacks = [
                    candidate["stages"]["transcribe"]
                    for candidate in candidate_snapshots(snapshot, "transcribe")[1:]
                ]
            else:
                problem = "Check the active profile before retrying transcription."
    file_status = recording.status.value
    file_status_label = "Generating…" if file_status == "processing" else file_status
    needs_attention = file_status in _ATTENTION_STATES
    if intent is not None and active:
        file_status, file_status_label, needs_attention = "processing", "Generating…", False
    elif unverified_lease or waiting or (intent is not None and file_status == "processing"):
        file_status = "partial" if raw is not None else "downloaded"
        if unverified_lease:
            file_status_label = "Worker status unverified"
        else:
            file_status_label = "Waiting for processing" if waiting else "Processing paused"
        needs_attention = not waiting and not unverified_lease
    elif status == "interrupted" and file_status == "processing" and not leased:
        # The transcription card reports the stopped attempt and offers its
        # retry; the header must not keep saying "Generating…" beside it.
        file_status = "partial" if raw is not None else "downloaded"
        file_status_label, needs_attention = "Transcription interrupted", True
    return {
        "status": status,
        "file_status": file_status,
        "file_status_label": file_status_label,
        "file_needs_attention": needs_attention,
        "running_status": running_status,
        "attempt_running_status": attempt_running_status,
        "latest_attempt_number": number,
        "active": active,
        "poll": active or retry_has_token or waiting,
        "number": number if status not in {"queued", "retry_failed"} else None,
        "failed": failed,
        "provider": provider,
        "model": model,
        "error": (
            sanitize_error(attempt.error, max_length=500)
            if attempt and attempt.error and (intent is None or status in {"running", "interrupted"})
            else None
        ),
        "pipeline_error": (
            sanitize_error(recording.error, max_length=500)
            if not active and recording.error and (
                intent is not None or (attempt and recording.error != attempt.error)
            )
            else None
        ),
        "has_transcript": raw is not None,
        "published_raw_version": (
            _raw_transcript_version(raw)
            if raw is not None and status == "completed" else None
        ),
        "saved_model": raw.model if raw else None,
        "saved_provider": raw.provider if raw else None,
        "has_corrections": raw is not None
        and recording.corrected_transcript_for_source("local") is not None,
        "fallback": (
            ((attempt.resolved_profile_snapshot or {}).get("fallback") or {}).get("index")
            if attempt and (status in {"running", "completed", "interrupted"} or intent is None)
            else None
        ),
        "selection": selection,
        "smaller_models": _smaller_speech_models(selection, attempt.model if attempt else None)
        if token
        else [],
        "fallbacks": fallbacks,
        "token": token,
        "problem": problem,
        "intent_id": intent["id"] if intent else None,
        "resume_allowed": resume_allowed,
        "resume_speech": requested if not published else None,
        "published": published,
        "waiting": waiting,
        "recovering": recovering,
        "uncleared_lease": retry_has_token and not leased and not recovering,
        "managed_help": bool(web_only and (waiting or recovering)),
        "unverified_lease": unverified_lease,
        "retry_scheduled": _retry_will_run(recording, _retries_run_automatically(session)),
        "speech_failed": speech_failed,
        "tier": _retry_tier(status, problem, waiting),
    }


def _effective_processing_status(stage, status, number: int, stage_numbers: dict, retry: dict) -> str:
    if status != StageStatus.running:
        return status.value
    # A newer attempt is evidence that an unfinished historical attempt
    # is no longer executing. Keep the persisted ledger unchanged.
    if number < stage_numbers.get(stage, 0):
        return "interrupted"
    if stage == StageName.transcribe and number == retry.get("latest_attempt_number"):
        return retry["attempt_running_status"]
    return retry.get("running_status", "running")


def _processing_details(recording, attempt_rows, retry: dict) -> dict:
    stage_numbers = {run.stage: run.attempts for run in recording.stage_runs}
    return {
        "stages": [
            {
                "name": stage.stage.value,
                "status": _effective_processing_status(
                    stage.stage, stage.status, stage.attempts, stage_numbers, retry
                ),
                "attempts": stage.attempts,
                "provider": stage.provider,
                "model": stage.model,
                "source": stage.artifact_source,
                "detail": stage.detail or {},
                "error": sanitize_error(stage.error) if stage.error else None,
            }
            for stage in recording.stage_runs
        ],
        "usage": {
            "estimated_cost_usd": round(
                sum(item.estimated_cost_usd or 0 for item in attempt_rows), 6
            ),
            "latency_ms": sum(item.latency_ms or 0 for item in attempt_rows),
            "audio_seconds": round(
                sum(
                    float((item.usage or {}).get("audio_seconds") or 0) for item in attempt_rows
                ),
                2,
            ),
            "attempts": [
                {
                    "stage": item.stage.value,
                    "attempt": item.attempt,
                    "status": _effective_processing_status(
                        item.stage, item.status, item.attempt, stage_numbers, retry
                    ),
                    "provider": item.provider,
                    "model": item.model,
                    "latency_ms": item.latency_ms,
                    "usage": item.usage or {},
                    "fallback": (item.resolved_profile_snapshot or {}).get("fallback"),
                    "estimated_cost_usd": item.estimated_cost_usd or 0,
                }
                for item in attempt_rows
            ],
        },
    }


def _processing_attempt_rows(session, file_id: str):
    return list(
        session.scalars(
            select(StageAttempt)
            .where(StageAttempt.file_id == file_id)
            .order_by(StageAttempt.id.desc())
            .limit(50)
        )
    )


@app.get("/file/{file_id}", response_class=HTMLResponse)
def file_detail(
    request: Request,
    file_id: str,
    view: str | None = None,
    source: str | None = None,
    tab: str | None = None,
    ask_thread: str | None = None,
    revision: int | None = None,
    note_id: int | None = None,
    return_to: str | None = None,
    workspace: bool = False,
    preserve_filelist: bool = False,
    t: str | None = None,
    segment_error: str | None = None,
    decision_thread: str | None = None,
    decision_message: int | None = None,
    decision_source: int | None = None,
    decision_context: bool = False,
):
    if decision_thread is not None:
        from ..ask_threads import decision_citation

        if decision_message is None or decision_source is None:
            raise HTTPException(404, "Citation not found")
        try:
            cited = decision_citation(
                decision_thread, decision_message, decision_source, context=decision_context
            )
        except LookupError as exc:
            raise HTTPException(404, "Citation not found") from exc
        if not cited:
            return _stale_decision_redirect(decision_thread, decision_message, decision_source)
        if (
            cited["file_id"] != file_id or t != str(cited["start"]) or source != "local"
            or view == "raw" or revision is not None or tab != "transcript"
            or note_id is not None or ask_thread is not None
        ):
            raise HTTPException(404, "Citation not found")
    settings = get_settings()
    return_to = _validated_library_return_url(return_to)
    return_to_param = quote(return_to, safe="")
    filelist_params, filelist_page = _library_state_from_return_url(return_to)
    playback_second = _safe_playback_second(t)
    segment_edit_error = {
        "stale_revision": "Transcript changed. Reload before saving.",
        "recording_processing": "Recording is processing. Wait until it finishes before editing.",
        "not_found": "Recording not found.",
        "no_transcript": "No transcript is available to edit.",
        "segment_not_found": "That transcript segment is no longer available.",
        "unknown_speaker": "That speaker is no longer available.",
    }.get(segment_error or "")
    active_tab = (
        "notes"
        if note_id is not None
        else "ask"
        if ask_thread is not None
        else tab
        if tab in {"transcript", "notes", "mindmap", "ask"}
        else "notes"
    )
    if not workspace and decision_thread is None and _wants_progressive_shell(request):
        keep_filelist = request.headers.get("x-localplaud-preserve-filelist", "").lower() == "true"
        with session_scope() as session:
            row = session.get(PlaudFile, file_id)
            if row is None:
                return _missing_recording(request)
            shell_file = {
                "id": row.id,
                "filename": row.display_title,
                "status": row.status.value,
                "duration_ms": row.duration_ms,
                "start_time_ms": row.start_time_ms,
            }
        workspace_url = request.url.include_query_params(workspace="true")
        if keep_filelist:
            workspace_url = workspace_url.include_query_params(preserve_filelist="true")
        return templates.TemplateResponse(
            request=request,
            name="detail_loading.html",
            context=_base_ctx(request, "recordings")
            | {
                "f": shell_file,
                "workspace_url": str(workspace_url),
                "preserve_filelist": keep_filelist,
                "return_to": return_to,
                "return_to_param": return_to_param,
            },
        )
    with session_scope() as session:
        r = session.get(PlaudFile, file_id)
        if r is None:
            return _missing_recording(request)
        # Default template first, then the rest.
        stale_stages = {run.stage for run in r.stage_runs if (run.detail or {}).get("stale")}
        # A locally generated mind map hidden by staleness is out of date, not
        # missing — the mind-map tab reports that truthfully.
        mind_map_out_of_date = StageName.mind_map in stale_stages and any(
            s.template == "mind_map" and s.source == "local" for s in r.summaries
        )
        # A mind-map-only rebuild is offered only when its inputs are current:
        # the canonical transcript exists and the source notes are not stale.
        from ..worker.pipeline import mind_map_rebuild_source, processing_claim_active

        mind_map_rebuild_available = (
            mind_map_out_of_date
            and StageName.summarize not in stale_stages
            and r.local_transcript is not None
            and mind_map_rebuild_source(session, r, settings) is not None
        )
        mind_map_run = next((run for run in r.stage_runs if run.stage == StageName.mind_map), None)
        mind_map_only_scope = bool(
            mind_map_run and (mind_map_run.detail or {}).get("mind_map_only")
        )
        mind_map_rebuild_in_progress = bool(
            mind_map_out_of_date
            and mind_map_only_scope
            and mind_map_run.status in {StageStatus.pending, StageStatus.running}
            and processing_claim_active(r)
        )
        mind_map_rebuild_error = (
            sanitize_error(mind_map_run.error, max_length=500)
            if mind_map_out_of_date
            and mind_map_run is not None
            and mind_map_only_scope
            and mind_map_run.status == StageStatus.failed
            and mind_map_run.error
            else None
        )
        # History is bounded at the query: per template, only the newest
        # _NOTE_HISTORY_PREVIEW_LIMIT archived bodies are loaded; totals come
        # from a count, never from materializing every version.
        history_counts = dict(
            session.execute(
                select(SummaryRevision.template, func.count())
                .where(SummaryRevision.file_id == file_id)
                .group_by(SummaryRevision.template)
            ).all()
        )
        history_rank = (
            func.row_number()
            .over(
                partition_by=SummaryRevision.template,
                order_by=SummaryRevision.revision.desc(),
            )
            .label("history_rank")
        )
        ranked_history = (
            select(SummaryRevision, history_rank)
            .where(SummaryRevision.file_id == file_id)
            .subquery()
        )
        recent_revision = aliased(SummaryRevision, ranked_history)
        history_by_template: dict[str, list[SummaryRevision]] = {}
        for item in session.scalars(
            select(recent_revision)
            .where(ranked_history.c.history_rank <= _NOTE_HISTORY_PREVIEW_LIMIT)
            .order_by(recent_revision.template, recent_revision.revision.desc())
        ):
            history_by_template.setdefault(item.template, []).append(item)
        summaries = sorted(
            [
                {
                    "id": s.id,
                    "title": s.title,
                    "content_md": s.content_md,
                    "stale": s.source == "local" and StageName.summarize in stale_stages,
                    "template": s.template,
                    "unavailable_images": (s.template_snapshot or {}).get("unavailable_images", 0),
                    "template_name": (s.template_snapshot or {}).get("name")
                    or s.template.replace("-", " ").title(),
                    "template_version": s.template_version,
                    "created_at": _fmt_history_time(s.created_at),
                    "created_ms": _epoch_ms(s.created_at),
                    "source": s.source,
                    "provider": s.llm_provider,
                    "model": s.model,
                    "input_transcript_revision": s.input_transcript_revision,
                    "input_transcript_source": s.input_transcript_source,
                    "lineage_label": _lineage_label(s.input_transcript_revision),
                    "restored_from_revision": s.restored_from_revision,
                    "version_count": history_counts.get(s.template, 0)
                    if s.source == "local"
                    else 0,
                    "versions": (
                        _note_history_entries(
                            history_by_template.get(s.template, []), content_fingerprint(s)
                        )
                        if s.source == "local"
                        else []
                    ),
                }
                for s in r.summaries
                if not (
                    s.source == "local"
                    and s.template == "mind_map"
                    and StageName.mind_map in stale_stages
                )
            ],
            key=lambda s: (s["template"] != "default", s["template"]),
        )
        transcript = None
        imported_transcript = None
        canonical_raw = _canonical_raw_row(r, settings)
        raw_row = r.local_transcript if source == "local" else canonical_raw
        corrected = _canonical_revision(r, raw_row)
        revision_rows = [
            row
            for row in r.transcript_revisions
            if raw_row is not None and row.source == raw_row.source
        ]
        preview_revision = next((row for row in revision_rows if row.revision == revision), None)
        speaker_controls = _recording_speaker_controls(session, r, raw_row, corrected)
        show_corrected = corrected is not None and view != "raw"
        shown_revision = preview_revision if preview_revision is not None else corrected
        if show_corrected and shown_revision is not None:
            base = (
                session.get(Transcript, shown_revision.base_transcript_id)
                if shown_revision.base_transcript_id is not None
                else raw_row
            )
            transcript = {
                "provider": shown_revision.provider
                or (base.provider if base is not None else "local-edit"),
                "model": shown_revision.model,
                "language": base.language if base is not None else None,
                "source": "local",
                "segments": shown_revision.segments,
                "kind": "history" if preview_revision is not None else "corrected",
                "revision_kind": shown_revision.kind,
                "revision": shown_revision.revision,
            }
        elif raw_row is not None:
            transcript = {
                "provider": raw_row.provider,
                "language": raw_row.language,
                "source": raw_row.source,
                "segments": raw_row.segments,
                "kind": "raw ASR",
                "revision": None,
            }
        imported_row = r.plaud_transcript
        if imported_row is not None and imported_row is not raw_row:
            imported_transcript = {
                "provider": imported_row.provider,
                "language": imported_row.language,
                "source": imported_row.source,
                "segments": imported_row.segments,
            }
        f = {
            "id": r.id,
            "filename": r.display_title,
            "cloud_filename": r.filename,
            "local_title": r.local_title,
            "status": r.status.value,
            "duration_ms": r.duration_ms,
            "start_time_ms": r.start_time_ms,
            "has_audio": bool(r.audio_path and Path(r.audio_path).exists()),
            "audio_on_demand": bool(
                decision_thread is None
                and not (r.audio_path and Path(r.audio_path).exists())
                and (r.origin or "plaud") == "plaud"
                and r.status == FileStatus.done
                and r.local_transcript is not None
            ),
            "is_trash": r.is_trash,
            "scene_label": _scene_label(r.scene),
            "has_local_transcript": r.local_transcript is not None,
            "origin": r.origin or "plaud",
            "transcript": transcript,
            "transcript_source": "local" if source == "local" else "canonical",
            "imported_transcript": imported_transcript,
            **speaker_controls,
            "speaker_note_unresolved": any(
                (s.template_snapshot or {}).get("speaker_bindings", {}).get("unresolved")
                for s in r.summaries if s.source == "local"
            ),
            # Whether both raw and corrected views exist (drives the toggle).
            "has_corrected": corrected is not None,
            "speech_cleanup": (
                show_corrected and shown_revision is not None
                and shown_revision.kind in {"speech_cleanup", "speech_retranscribe"}
            ),
            "corrected_revision": corrected.revision if corrected is not None else None,
            "edit_raw_version": (
                _raw_transcript_version(raw_row)
                if raw_row is not None and raw_row is canonical_raw and corrected is None else None
            ),
            "preview_revision": preview_revision.revision if preview_revision else None,
            "revisions": [
                {
                    "revision": row.revision,
                    "note": (
                        "Removed text outside detected speech"
                        if row.kind == "speech_cleanup" else
                        "Transcript rechecked against audio" if row.kind == "speech_retranscribe"
                        else row.note or "Transcript correction"
                    ),
                    "reason": _transcript_revision_reason(row.note),
                    "kind": row.kind,
                    "provider": row.provider,
                    "model": row.model,
                    "prompt_version": row.prompt_version,
                    "created_at": row.created_at.strftime("%b %d, %Y · %H:%M"),
                    "current": corrected is not None and row.id == corrected.id,
                }
                for row in reversed(revision_rows)
            ],
            # Edits always build on the latest canonical; hide the edit UI when
            # viewing the raw artifact behind an existing correction chain.
            "can_edit": (
                raw_row is canonical_raw
                and                 transcript is not None
                and preview_revision is None
                and (corrected is None or show_corrected)
            ),
            "summaries": summaries,
            # Opening a recording shows its fullest local note: the complete
            # minutes rather than the shortest digest (others are one tap away).
            "default_note_id": max(
                (
                    item
                    for item in summaries
                    if item["template"] != "mind_map" and item["source"] == "local"
                ),
                key=lambda item: len(item["content_md"] or ""),
                default={},
            ).get("id"),
            "mind_map_out_of_date": mind_map_out_of_date,
            "mind_map_rebuild_available": mind_map_rebuild_available,
            "mind_map_rebuild_in_progress": mind_map_rebuild_in_progress,
            "mind_map_rebuild_error": mind_map_rebuild_error,
            # The out-of-date map stays readable, labelled as such; it is still
            # never exported or reused as current.
            "stale_mind_map": next(
                (
                    {
                        "content_md": s.content_md,
                        "created_ms": _epoch_ms(s.created_at),
                        "lineage_label": _lineage_label(s.input_transcript_revision),
                    }
                    for s in r.summaries
                    if mind_map_out_of_date and s.source == "local" and s.template == "mind_map"
                ),
                None,
            ),
            "error": r.error,
            "retry": {
                "count": r.pipeline_retry_count or 0,
                "maximum": settings.pipeline.retry_max_attempts,
                "next_at": (
                    _epoch_ms(r.pipeline_next_retry_at)
                    if _retry_will_run(r, _retries_run_automatically(session))
                    else None
                ),
                "exhausted": (
                    r.status.value in _ATTENTION_STATES
                    and (r.pipeline_retry_count or 0) >= settings.pipeline.retry_max_attempts
                ),
            },
            "folder": _organization_item(r.folder) if r.folder is not None else None,
            "tags": [
                _organization_item(tag)
                for tag in sorted(r.tags, key=lambda tag: (tag.name.casefold(), tag.id))
            ],
            "user_notes": [
                {
                    "id": note.id,
                    "version": note.version,
                    "title": note.title,
                    "content_md": note.content_md,
                    "source_type": note.source_type,
                    "source_label": _note_source_label(note.source_type),
                    "source_summary_id": note.source_summary_id,
                    "citations": note.citations or [],
                }
                for note in sorted(
                    r.user_notes,
                    key=lambda item: (item.updated_at, item.id),
                    reverse=True,
                )
            ],
            "selected_note_id": (
                note_id if any(note.id == note_id for note in r.user_notes) else None
            ),
            "note_template_key": r.note_template_key or settings.pipeline.summary_template,
            "speech_overrides": dict(r.speech_overrides or {}),
            "local_data": {
                "audio_bytes": (
                    Path(r.audio_path).stat().st_size
                    if r.audio_path and Path(r.audio_path).exists()
                    else 0
                ),
                "transcripts": sum(item.source == "local" for item in r.transcripts),
                "revisions": sum(item.source == "local" for item in r.transcript_revisions),
                "notes": sum(item.source == "local" for item in r.summaries),
                "chunks": len(r.chunks),
                "stages": len(r.stage_runs),
            },
        }
        f["diarization"] = _diarization_state(r.stage_runs, transcript, f["speakers"])
        f["correction_degraded"] = _correction_degraded_segments(r.transcript_revisions, corrected)
        f["notes_state"] = _notes_stage_state(r.stage_runs)
        # A worker holds this recording now (not merely "processing" in the DB).
        f["processing_active"] = _recording_edit_blocked(r)
        # One judgement of "running far past its usual time" feeds both the
        # header badge and the progress card, so they never disagree.
        f["transcribe_warn_minutes"] = _transcribe_warn_minutes(r.duration_ms)
        f["notes_warn_minutes"] = _NOTES_WARN_MINUTES
        f.update(_status_facts(r))
        profile_rows = list(
            session.scalars(
                select(ExecutionProfile).order_by(
                    ExecutionProfile.is_system_default.desc(),
                    ExecutionProfile.name,
                    ExecutionProfile.version.desc(),
                )
            )
        )
        override = session.get(RecordingProfileOverride, file_id)
        f["profiles"] = [
            {
                "id": profile.id,
                "label": f"{profile.name} · v{profile.version}",
                "default": profile.is_system_default,
            }
            for profile in profile_rows
        ]
        f["profile_id"] = override.profile_id if override is not None else None
        from ..providers.service import preview_resolution, resolve_recording_profile
        from ..providers.usage import cost_budget_status

        try:
            profile_resolution = resolve_recording_profile(session, file_id).to_dict()
            f["profile_resolution_error"] = None
        except ValueError as exc:
            f["profile_resolution_error"] = sanitize_error(exc)
            profile_resolution = preview_resolution(session).to_dict()
        f["profile_resolution"] = profile_resolution
        f["transcription_retry"] = _transcription_retry_state(
            session, r, settings,
            snapshot=profile_resolution if not f["profile_resolution_error"] else {},
            web_only=not getattr(request.app.state, "managed_daemon", False),
        )
        f.update(_processing_details(
            r, _processing_attempt_rows(session, file_id), f["transcription_retry"]
        ))
        f["follow_local_raw"] = bool(
            transcript and transcript["kind"] == "raw ASR" and transcript["source"] == "local"
            and view != "corrected" and revision is None and source in (None, "canonical", "local")
        )
        f["reveal_first_transcript"] = bool(
            not transcript and not imported_transcript and revision is None
        )
        # Notes-stage privacy boundary (principle 7): shown before generation so
        # sending a transcript to a cloud or remote provider is never implicit.
        from ..db.models import ProviderConnection

        connections = {
            row.key: row for row in session.scalars(select(ProviderConnection))
        }
        f["notes_boundary"] = _notes_boundary(
            (profile_resolution.get("stages") or {}), connections,
            bool((profile_resolution.get("policy") or {}).get("no_egress")),
        )
        for profile, row in zip(f["profiles"], profile_rows, strict=True):
            profile["notes_boundary"] = _notes_boundary(
                {
                    selection.stage: {
                        "connection": selection.connection.key,
                        "model": selection.model_entry.model_key,
                    }
                    for selection in row.stage_selections
                },
                connections,
                row.no_egress,
            )
        resolved_profile_id = next(
            (
                layer.get("profile_id")
                for layer in reversed(profile_resolution.get("layer_provenance") or [])
                if layer.get("profile_id") is not None
            ),
            None,
        )
        f["resolved_profile_label"] = next(
            (
                profile["label"]
                for profile in f["profiles"]
                if profile["id"] == resolved_profile_id
            ),
            None,
        )
        f["budget"] = cost_budget_status(session, file_id, profile_resolution)
        f["note_templates"] = [
            {
                key: value
                for key, value in note_template_item(item).items()
                if key in {"key", "name", "version", "description", "category"}
            }
            for item in session.scalars(
                select(NoteTemplate)
                .where(NoteTemplate.is_active.is_(True))
                .order_by(NoteTemplate.name)
            )
        ]
        recent_ask_threads = list(
            session.scalars(
                select(AskThread)
                .where(AskThread.file_id == file_id)
                .order_by(AskThread.updated_at.desc())
                .limit(5)
            )
        )
        selected_ask_thread = session.get(AskThread, ask_thread) if ask_thread else None
        if selected_ask_thread is not None and selected_ask_thread.file_id != file_id:
            selected_ask_thread = None
        f["ask_threads"] = [{"id": row.id, "title": row.title} for row in recent_ask_threads]
        f["ask_skills"] = list_ask_skills()
        f["selected_ask_thread"] = (
            thread_to_dict(selected_ask_thread) if selected_ask_thread is not None else None
        )
        organization = _organization_summary(session)
        timezone_name = get_workspace_preferences(session)["timezone"]
        filelist_query = _library_query(filelist_params, timezone_name, _stalled_ids(session))
        filelist_total = (
            session.scalar(
                select(func.count()).select_from(filelist_query.order_by(None).subquery())
            )
            or 0
        )
        filelist_page_size = 100
        filelist_pages = max(1, (filelist_total + filelist_page_size - 1) // filelist_page_size)
        filelist_page = min(filelist_page, filelist_pages)
        file_rows = list(
            session.scalars(
                filelist_query.offset((filelist_page - 1) * filelist_page_size).limit(
                    filelist_page_size
                )
            )
        )
        active_pinned = all(item.id != file_id for item in file_rows)
        if active_pinned:
            file_rows.insert(0, r)
        files = _file_summaries(session, file_rows)
        active_file = next(item for item in files if item["id"] == file_id)
        active_file["pinned"] = active_pinned
        # The open recording's row says what its header says.
        retry = f["transcription_retry"]
        view = _status_view(f, retry)
        active_file.update(status=view["state"], status_label=view["label"])
        if f["stalled_stage"]:
            active_file["needs_attention"] = True
        elif retry:
            active_file["needs_attention"] = retry["file_needs_attention"]
        previous_return_to = (
            _library_return_url_for_page(return_to, filelist_page - 1)
            if filelist_page > 1
            else None
        )
        next_return_to = (
            _library_return_url_for_page(return_to, filelist_page + 1)
            if filelist_page < filelist_pages
            else None
        )
        filelist_context = {
            "title": _library_context_title(filelist_params, organization),
            "total": filelist_total,
            "params": filelist_params,
            "page": filelist_page,
            "pages": filelist_pages,
            "previous_url": (
                _file_workspace_url(
                    file_id,
                    previous_return_to,
                    tab=active_tab,
                    view=view,
                    ask_thread=ask_thread,
                    revision=revision,
                    note_id=note_id,
                )
                if previous_return_to
                else None
            ),
            "next_url": (
                _file_workspace_url(
                    file_id,
                    next_return_to,
                    tab=active_tab,
                    view=view,
                    ask_thread=ask_thread,
                    revision=revision,
                    note_id=note_id,
                )
                if next_return_to
                else None
            ),
        }
    skip_threshold_ms = get_settings().pipeline.auto_skip_threshold_ms()
    ctx = _base_ctx(request, "recordings") | {
        "f": f,
        "auto_skipped_overlong": bool(
            skip_threshold_ms is not None
            and f.get("duration_ms") is not None
            and f["duration_ms"] >= skip_threshold_ms
            and f.get("status") in ("metadata_only", "downloaded")
            and not f.get("transcript")
        ),
        "files": files,
        "q": filelist_params["q"],
        "filelist_context": filelist_context,
        "active_tab": active_tab,
        "organization": organization,
        "preserve_filelist": preserve_filelist or not workspace,
        "return_to": return_to,
        "return_to_param": return_to_param,
        "playback_second": playback_second,
        "decision_segment_index": cited.get("segment_index") if decision_thread is not None else None,
        "segment_edit_error": segment_edit_error,
    }
    if active_tab == "ask" and not ctx["ask_enabled"]:
        ctx["active_tab"] = "notes"
    return templates.TemplateResponse(request=request, name="detail.html", context=ctx)


@app.get("/status", response_class=HTMLResponse)
def status_page(request: Request):
    settings = get_settings()
    with session_scope() as session:
        visible = PlaudFile.is_trash.is_(False)
        counts = dict(
            session.execute(
                select(PlaudFile.status, func.count()).where(visible).group_by(PlaudFile.status)
            ).all()
        )
        stats = _stats(session)
        stage_counts = list(
            session.execute(
                select(StageRun.stage, StageRun.status, func.count())
                .join(PlaudFile, PlaudFile.id == StageRun.file_id)
                .where(visible)
                .group_by(StageRun.stage, StageRun.status)
                .order_by(StageRun.stage, StageRun.status)
            ).all()
        )
        usage_totals = session.execute(
            select(
                func.coalesce(func.sum(StageAttempt.estimated_cost_usd), 0),
                func.coalesce(func.sum(StageAttempt.latency_ms), 0),
                func.count(StageAttempt.id),
            )
        ).one()
        stopped = _stalled_ids(session)
        limited = select(StageRun.file_id).where(
            StageRun.status.in_([StageStatus.degraded, StageStatus.failed])
        )

        def issues(*conditions) -> list[dict]:
            rows = session.scalars(
                select(PlaudFile)
                .where(visible, *conditions)
                .options(selectinload(PlaudFile.stage_runs))
                .order_by(PlaudFile.updated_at.desc(), PlaudFile.id)
                .limit(20)
            )
            return [
                {
                    "file_id": row.id,
                    "filename": row.display_title,
                    "stalled": row.id in stopped,
                    "blocking": row.status == FileStatus.error,
                    "stages": [] if row.id in stopped else [
                        {"stage": run.stage.value, "error": run.error}
                        for run in row.stage_runs
                        if run.status in (StageStatus.degraded, StageStatus.failed)
                    ],
                }
                for row in rows
            ]

        # The same recordings the sidebar counts, then finished ones with a limit.
        stage_issues = issues(
            or_(PlaudFile.status.in_(_STATE_ALIASES["attention"]), PlaudFile.id.in_(stopped))
        )
        finished_issues = issues(PlaudFile.status == FileStatus.done, PlaudFile.id.in_(limited))
        summary_template_name = session.scalar(
            select(NoteTemplate.name).where(
                NoteTemplate.key == settings.pipeline.summary_template,
                NoteTemplate.is_active.is_(True),
            )
        )
        auto_process_new_recordings = get_workspace_preferences(session)[
            "auto_process_new_recordings"
        ]
    stopped_count = len(stopped)
    if stopped_count:
        counts[FileStatus.processing] = counts.get(FileStatus.processing, 0) - stopped_count
    status_rows = [(st.value, counts.get(st, 0)) for st in FileStatus]
    status_rows.append(("stalled", stopped_count))
    checks = _health_checks(settings)
    cfg = {
        "asr": settings.asr.provider,
        "llm": settings.llm.provider,
        "embeddings": settings.embeddings.provider,
        "diarize": settings.diarize.provider,
        "summary_template_name": summary_template_name or settings.pipeline.summary_template,
        "files_per_cycle": settings.pipeline.files_per_cycle,
        "retry_attempts": settings.pipeline.retry_max_attempts,
        "retry_slow": dur_short(settings.pipeline.retry_exhausted_interval_seconds * 1000)
        if settings.pipeline.retry_exhausted_interval_seconds else None,
        "retry_window": (
            dur_short(settings.pipeline.retry_base_seconds * 1000)
            + "–"
            + dur_short(settings.pipeline.retry_max_seconds * 1000)
        ),
        "poll_interval": dur_short(settings.poller.interval_seconds * 1000),
        "auto_process": "enabled" if auto_process_new_recordings else "paused",
    }
    ctx = _base_ctx(request, "status") | {
        "status_rows": status_rows,
        "stats": stats,
        "checks": checks,
        "cfg": cfg,
        "stage_rows": [(stage.value, state.value, count) for stage, state, count in stage_counts],
        "stage_issues": stage_issues,
        "finished_issues": finished_issues,
        "usage_totals": {
            "estimated_cost_usd": round(float(usage_totals[0]), 4),
            "latency_hours": round(float(usage_totals[1]) / 3_600_000, 2),
            "attempts": usage_totals[2],
        },
    }
    return templates.TemplateResponse(request=request, name="status.html", context=ctx)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    from ..backup_sync import list_deliveries, list_destinations
    from ..backups import list_workspace_backups
    from ..email_integrations import list_email_integrations
    from ..integrations import list_webhook_integrations
    from ..plaud.connections import connection_status, tokens_path
    from ..providers.contracts import ProviderStage
    from ..providers.hardware import hardware_recommendations, install_commands
    from ..providers.service import list_connections, list_models, list_profiles
    from ..providers.starting_profiles import STARTING_PROFILES
    from ..remote.registry import list_workers
    from ..storage_usage import retention_plan, storage_usage
    from ..system_info import about_info
    from .accounts import _device_label

    hardware = hardware_recommendations()
    for item in hardware["recommendations"]:
        item["install"] = install_commands(item["missing"], hardware["host"]["system"])
    settings = get_settings()
    with session_scope() as session:
        plaud_auth = connection_status(session, settings)
    plaud_auth["tokens_path"] = str(tokens_path(settings))
    try:
        workspace_backups = list_workspace_backups()
        backup_error = None
    except ValueError as exc:
        workspace_backups = []
        backup_error = str(exc)

    with session_scope() as session:
        backup_destinations = list_destinations(session)
        now = datetime.now(UTC)
        browser_sessions = list(
            session.scalars(
                select(BrowserSession)
                .where(BrowserSession.expires_at > now)
                .where(BrowserSession.user_id == request.state.account_user["id"] if settings.api.accounts_enabled else True)
                .order_by(BrowserSession.last_seen_at.desc())
            )
        )
        from .surfaces import library_profile_stats, settings_phone_context

        ctx = _base_ctx(request, "settings") | {
            "library_stats": _stats(session) | library_profile_stats(session),
            **settings_phone_context(
                session, settings, get_workspace_preferences(session)["timezone"]
            ),
            "connections": list_connections(session),
            "models": list_models(session),
            "profiles": list_profiles(session),
            "organization": _organization_summary(session),
            "workers": list_workers(session),
            "webhook_integrations": list_webhook_integrations(session),
            "email_integrations": list_email_integrations(session),
            "provider_stages": [stage.value for stage in ProviderStage],
            "note_templates": [
                {
                    "key": item.key,
                    "name": item.name,
                    "version": item.version,
                    "system_prompt": item.system_prompt,
                    "instructions": item.instructions,
                    "is_builtin": item.is_builtin,
                    "execution_profile_id": item.execution_profile_id,
                }
                for item in session.scalars(
                    select(NoteTemplate)
                    .where(NoteTemplate.is_active.is_(True))
                    .order_by(NoteTemplate.name)
                )
            ],
            "vocabulary_terms": [
                {
                    "id": item.id,
                    "source_text": item.source_text,
                    "replacement_text": item.replacement_text,
                    "language": item.language,
                    "case_sensitive": item.case_sensitive,
                    "enabled": item.enabled,
                }
                for item in session.scalars(
                    select(VocabularyTerm).order_by(
                        VocabularyTerm.enabled.desc(), func.lower(VocabularyTerm.source_text)
                    )
                )
            ],
            "hardware_recommendations": hardware,
            "plaud_auth": plaud_auth,
            "plaud_provider": plaud_auth["provider"],
            "workspace_backups": workspace_backups,
            "backup_error": backup_error,
            "backup_destinations": backup_destinations,
            "enabled_backup_destinations": [
                item for item in backup_destinations if item["enabled"]
            ],
            "backup_sync_deliveries": list_deliveries(session, 30),
            "starting_profiles": STARTING_PROFILES,
            "storage": storage_usage(session),
            "storage_retention": retention_plan(session),
            "about": about_info(settings),
            "browser_sessions": [
                {
                    "id": item.id,
                    "user_agent": item.user_agent or "Unknown browser",
                    "device": _device_label(item.user_agent),
                    "created_at": _aware(item.created_at).isoformat(),
                    "last_seen_at": _aware(item.last_seen_at).isoformat(),
                    "expires_at": _aware(item.expires_at).isoformat(),
                    "current": getattr(request.state, "browser_session_id", None) == item.id,
                }
                for item in browser_sessions
            ],
        }
    return templates.TemplateResponse(request=request, name="settings.html", context=ctx)


@app.get("/api/plaud/auth/status")
def plaud_auth_status():
    """Non-secret status of this workspace's Plaud connection."""
    from ..plaud.connections import connection_status

    settings = get_settings()
    with session_scope() as session:
        status = connection_status(session, settings)
    return status | {
        "login_method": "native-pkce-loopback" if status["web_connect"] else "plaud-mcp-oauth",
    }


class PlaudConnectFinishBody(BaseModel):
    redirect_url: str = Field(min_length=1, max_length=4096)


@app.post("/api/plaud/connect")
def plaud_connect_start() -> dict:
    """Begin connecting this workspace's own Plaud account."""
    from ..plaud.connections import PlaudConnectionError, start_connection

    try:
        with session_scope() as session:
            return {"authorization_url": start_connection(session, get_settings())}
    except PlaudConnectionError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/plaud/connect/complete")
def plaud_connect_finish(body: PlaudConnectFinishBody) -> dict:
    from ..plaud.connections import PlaudConnectionError, finish_connection

    try:
        with session_scope() as session:
            return finish_connection(session, get_settings(), body.redirect_url)
    except PlaudConnectionError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.delete("/api/plaud/connection")
def plaud_disconnect() -> dict:
    from ..plaud.connections import PlaudConnectionError, connection_status, disconnect

    settings = get_settings()
    try:
        with session_scope() as session:
            disconnect(session, settings)
            return connection_status(session, settings)
    except PlaudConnectionError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/notes", response_class=HTMLResponse)
def notes_page(request: Request):
    with session_scope() as session:
        rows = list(
            session.scalars(
                select(UserNote).order_by(UserNote.updated_at.desc(), UserNote.id.desc())
            )
        )
        file_names = {}
        for row in rows:
            if row.file_id and row.file_id not in file_names:
                recording = session.get(PlaudFile, row.file_id)
                if recording is not None:
                    file_names[row.file_id] = recording.display_title
        notes = [
            {
                "id": row.id,
                "version": row.version,
                "file_id": row.file_id,
                "filename": file_names.get(row.file_id),
                "title": row.title,
                "content_md": row.content_md,
                "source_type": row.source_type,
                "source_label": _note_source_label(row.source_type),
                "citations": row.citations or [],
            }
            for row in rows
        ]
    return templates.TemplateResponse(
        request=request,
        name="notes.html",
        context=_base_ctx(request, "notes") | {"notes": notes},
    )


@app.get("/notes/{note_id}/versions/{version}", response_class=HTMLResponse)
def user_note_version_page(request: Request, note_id: int, version: int):
    with session_scope() as session:
        note = session.get(UserNote, note_id)
        if note is None:
            raise HTTPException(status_code=404, detail="note not found")
        if note.version == version:
            title, content, created_at, current = (
                note.title,
                note.content_md,
                note.updated_at,
                True,
            )
        else:
            archived = session.scalar(
                select(UserNoteRevision).where(
                    UserNoteRevision.note_id == note_id,
                    UserNoteRevision.version == version,
                )
            )
            if archived is None:
                raise HTTPException(status_code=404, detail="note version not found")
            title, content, created_at, current = (
                archived.title,
                archived.content_md,
                archived.archived_at,
                False,
            )
        back_url = (
            f"/file/{note.file_id}?tab=notes&note_id={note.id}"
            if note.file_id
            else f"/notes#note-{note.id}"
        )
        context = {
            "title": title,
            "content_md": content,
            "version": version,
            "current": current,
            "created_at": _fmt_history_time(created_at),
            "kind_label": _note_source_label(note.source_type),
            "back_url": back_url,
        }
    return templates.TemplateResponse(
        request=request,
        name="note_version.html",
        context=_base_ctx(request, "notes") | context,
    )


@app.get(
    "/file/{file_id}/notes/generated/{template}/versions/{revision}",
    response_class=HTMLResponse,
)
def generated_note_version_page(request: Request, file_id: str, template: str, revision: int):
    from ..note_history import latest_revision_number

    with session_scope() as session:
        recording = session.get(PlaudFile, file_id)
        if recording is None:
            raise HTTPException(status_code=404, detail="recording not found")
        live = session.scalar(
            select(Summary).where(
                Summary.file_id == file_id,
                Summary.template == template,
                Summary.source == "local",
            )
        )
        live_revision = (
            live.restored_from_revision
            if live is not None and live.restored_from_revision
            else latest_revision_number(session, file_id, template) + 1
        )
        if live is not None and live_revision == revision:
            title = live.title or live.template.replace("-", " ").title()
            content, created_at, current = live.content_md, live.created_at, True
        else:
            archived = session.scalar(
                select(SummaryRevision).where(
                    SummaryRevision.file_id == file_id,
                    SummaryRevision.template == template,
                    SummaryRevision.revision == revision,
                    SummaryRevision.source == "local",
                )
            )
            if archived is None:
                raise HTTPException(status_code=404, detail="generated note version not found")
            title = archived.title or archived.template.replace("-", " ").title()
            content, created_at, current = (
                archived.content_md,
                archived.created_at,
                False,
            )
        context = {
            "title": title,
            "content_md": content,
            "version": revision,
            "current": current,
            "created_at": _fmt_history_time(created_at),
            "kind_label": "Generated note",
            "back_url": (
                f"/file/{file_id}?tab=notes&note=sum-{live.id}"
                if live is not None
                else f"/file/{file_id}?tab=notes"
            ),
        }
    return templates.TemplateResponse(
        request=request,
        name="note_version.html",
        context=_base_ctx(request, "notes") | context,
    )


def _health_checks(settings) -> list[dict]:
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str = ""):
        checks.append({"name": name, "ok": ok, "detail": detail})

    from ..worker.convert import ffmpeg_available
    from ..worker.diarize import health as diarization_health

    add("ffmpeg", ffmpeg_available(), "on PATH" if ffmpeg_available() else "missing")
    diarize_ok, diarize_detail = diarization_health(settings.diarize)
    add(f"diarization · {settings.diarize.provider}", diarize_ok, diarize_detail)
    for label, builder in (
        (
            f"asr · {settings.asr.provider}",
            lambda: __import__(
                "localplaud.asr.registry", fromlist=["build_provider"]
            ).build_provider(settings.asr.provider, settings.asr),
        ),
        (
            f"llm · {settings.llm.provider}",
            lambda: __import__("localplaud.llm.base", fromlist=["build_llm"]).build_llm(
                settings.llm
            ),
        ),
        (
            f"embeddings · {settings.embeddings.provider}",
            lambda: __import__(
                "localplaud.embeddings.base", fromlist=["build_embedder"]
            ).build_embedder(settings.embeddings),
        ),
    ):
        try:
            provider = builder()
            health = getattr(provider, "health", None)
            if callable(health):
                ok, detail = health()
                add(label, ok, detail)
            else:
                add(label, provider.available())
        except Exception as exc:  # noqa: BLE001
            add(label, False, str(exc)[:50])
    if settings.plaud.provider == "mcp":
        from ..plaud.mcp import PlaudMcpClient

        auth = PlaudMcpClient.auth_status(settings.plaud.mcp)
        add("plaud auth · mcp", auth["ok"], auth["detail"])
    elif settings.plaud.provider == "official":
        from ..plaud.oauth import OfficialTokenStore

        auth = OfficialTokenStore(
            settings.plaud.official.tokens_path,
            settings.plaud.official.refresh_url,
            settings.plaud.official.request_timeout_seconds,
        ).status()
        add("plaud auth · official", auth["ok"], auth["detail"])
    return checks


def _library_ask_scope(
    folder_id: str | None,
    tag_id: str | None,
    origin: str | None,
    speaker_name: str | None,
    date_from: str | None,
    date_to: str | None,
    date_timezone: str,
    file_ids: list[str] | None = None,
) -> dict | None:
    values = {
        "folder_id": folder_id,
        "tag_id": tag_id,
        "origin": origin,
        "speaker_name": speaker_name,
        "file_ids": file_ids or [],
    }
    values.update(resolve_date_scope(date_from, date_to, date_timezone))
    has_scope = (
        any(
            values[key] not in (None, "")
            for key in (
                "folder_id",
                "tag_id",
                "origin",
                "speaker_name",
            )
        )
        or bool(file_ids)
        or bool(values.get("scope_version"))
    )
    return values if has_scope else None


def _ask_fragment_context(request: Request, thread: dict, file_id: str | None, target: str) -> dict:
    context = _base_ctx(request, "recordings")
    with session_scope() as session:
        context["organization"] = _organization_summary(session)
        context["named_speakers"] = _named_speaker_summary(session)
    return context | {"thread": thread, "file_id": file_id, "target": target}


def _library_ask_response(request: Request, thread: dict, ui: str | None):
    """Render a library Ask thread for the legacy panel or the chat page (ui=chat)."""
    if ui == "chat":
        return templates.TemplateResponse(
            request=request,
            name="_ask_chat.html",
            context=_ask_fragment_context(request, thread, None, "sf-thread"),
        )
    return templates.TemplateResponse(
        request=request,
        name="_ask_thread.html",
        context=_ask_fragment_context(request, thread, None, "answer"),
    )


def _stale_decision_redirect(thread_id: str, message_id: int, index: int):
    query = urlencode({"thread": thread_id, "citation_unavailable": 1})
    return RedirectResponse(f"/ask?{query}#decision-{message_id}-{index}", status_code=303)


@app.get("/ask/decisions/{thread_id}/{message_id}/{index}")
def open_decision_citation(thread_id: str, message_id: int, index: int):
    return _decision_redirect(thread_id, message_id, index, context=False)


@app.get("/ask/decisions/{thread_id}/{message_id}/{index}/context")
def open_decision_context(thread_id: str, message_id: int, index: int):
    return _decision_redirect(thread_id, message_id, index, context=True)


def _decision_redirect(thread_id: str, message_id: int, index: int, *, context: bool):
    """Resolve a saved reference on click, including links in already open tabs."""
    from ..ask_threads import decision_citation

    try:
        source = decision_citation(thread_id, message_id, index, context=context)
    except LookupError as exc:
        raise HTTPException(404, "Citation not found") from exc
    if not source:
        return _stale_decision_redirect(thread_id, message_id, index)
    query = urlencode({
        "tab": "transcript", "source": "local", "t": source["start"],
        "decision_thread": thread_id, "decision_message": message_id, "decision_source": index,
        **({"decision_context": 1} if context else {}),
    })
    return RedirectResponse(f"/file/{quote(source['file_id'], safe='')}?{query}", status_code=303)


@app.post("/ask", response_class=HTMLResponse)
def ask(
    request: Request,
    q: str = Form(...),
    thread_id: str | None = Form(None),
    ask_folder_id: str | None = Form(None),
    ask_tag_id: str | None = Form(None),
    ask_origin: str | None = Form(None),
    ask_speaker_name: str | None = Form(None),
    ask_date_from: str | None = Form(None),
    ask_date_to: str | None = Form(None),
    ask_file_ids: Annotated[list[str] | None, Form()] = None,
    ui: str | None = Form(None),
    decision_tracking: bool | None = Form(None),
):
    from ..ask_threads import ask_in_thread, get_thread

    retrieval_scope = None
    try:
        retrieval_scope = _library_ask_scope(
            ask_folder_id,
            ask_tag_id,
            ask_origin,
            ask_speaker_name,
            ask_date_from,
            ask_date_to,
            _workspace_timezone_name(),
            ask_file_ids,
        )
        thread = ask_in_thread(
            q,
            thread_id=thread_id,
            retrieval_scope=retrieval_scope,
            decision_tracking=decision_tracking,
        )
    except LookupError as exc:
        return HTMLResponse(str(exc), status_code=404)
    except ValueError as exc:
        return HTMLResponse(str(exc), status_code=409)
    except Exception as exc:  # noqa: BLE001 - provider may be unavailable
        from ..worker.qa import normalize_library_scope

        fallback_scope = normalize_library_scope(retrieval_scope)
        if thread_id:
            try:
                fallback_scope = get_thread(thread_id, file_id=None)["retrieval_scope"]
            except LookupError:
                pass
        thread = _unavailable_ask_thread(
            q,
            thread_id,
            retrieval_scope=fallback_scope,
            error=exc,
        )
    return _library_ask_response(request, thread, ui)


@app.get("/file/{file_id}/ask/threads/{thread_id}", response_class=HTMLResponse)
def file_ask_thread_fragment(request: Request, file_id: str, thread_id: str):
    """One saved single-recording conversation as the Ask panel fragment, so the
    workspace can open it in place without reloading the note being read."""
    with session_scope() as session:
        thread = session.get(AskThread, thread_id)
        if thread is None or thread.file_id != file_id:
            return HTMLResponse("Not found", status_code=404)
        data = thread_to_dict(thread)
    return templates.TemplateResponse(
        request=request,
        name="_ask_thread.html",
        context=_ask_fragment_context(request, data, file_id, "file-answer"),
    )


@app.post("/file/{file_id}/ask", response_class=HTMLResponse)
def file_ask(
    request: Request,
    file_id: str,
    q: str = Form(...),
    thread_id: str | None = Form(None),
):
    """Single-recording Ask: answer grounded only in this recording, with each
    citation rendered as a playable timestamp (handled by [data-seek] JS)."""
    with session_scope() as session:
        r = session.get(PlaudFile, file_id)
        if r is None:
            return HTMLResponse("Not found", status_code=404)

    from ..ask_threads import ask_in_thread

    try:
        thread = ask_in_thread(q, file_id=file_id, thread_id=thread_id)
    except LookupError as exc:
        return HTMLResponse(str(exc), status_code=404)
    except ValueError as exc:
        return HTMLResponse(str(exc), status_code=409)
    except Exception as exc:  # noqa: BLE001 - embeddings/LLM provider may be unavailable
        thread = _unavailable_ask_thread(q, thread_id, file_id=file_id, error=exc)
    return templates.TemplateResponse(
        request=request,
        name="_ask_thread.html",
        context=_ask_fragment_context(request, thread, file_id, "file-answer"),
    )


@app.get("/api/ask/skills")
def ask_skills_catalog(scope: Literal["recording", "library"] = "recording"):
    """Reusable local quick actions. Prompts are inspectable and versioned."""
    return {"skills": list_ask_skills(scope)}


@app.post("/ask/skill", response_class=HTMLResponse)
def library_ask_skill(
    request: Request,
    skill_key: str = Form(...),
    ask_folder_id: str | None = Form(None),
    ask_tag_id: str | None = Form(None),
    ask_origin: str | None = Form(None),
    ask_speaker_name: str | None = Form(None),
    ask_date_from: str | None = Form(None),
    ask_date_to: str | None = Form(None),
    ask_file_ids: Annotated[list[str] | None, Form()] = None,
    ui: str | None = Form(None),
):
    """Run a read-only skill through whole-library grounded Ask."""
    try:
        skill = get_ask_skill(skill_key, "library")
    except LookupError as exc:
        return HTMLResponse(str(exc), status_code=404)
    from ..ask_threads import ask_in_thread

    retrieval_scope = None
    try:
        retrieval_scope = _library_ask_scope(
            ask_folder_id,
            ask_tag_id,
            ask_origin,
            ask_speaker_name,
            ask_date_from,
            ask_date_to,
            _workspace_timezone_name(),
            ask_file_ids,
        )
        thread = ask_in_thread(
            skill["retrieval_query"],
            display_query=skill["name"],
            instruction=skill["instruction"],
            skill_snapshot=skill,
            retrieval_scope=retrieval_scope,
        )
    except ValueError as exc:
        return HTMLResponse(str(exc), status_code=409)
    except Exception as exc:  # noqa: BLE001 - embeddings/LLM provider may be unavailable
        from ..worker.qa import normalize_library_scope

        thread = _unavailable_ask_thread(
            skill["name"],
            None,
            retrieval_scope=normalize_library_scope(retrieval_scope),
            error=exc,
        )
    return _library_ask_response(request, thread, ui)


@app.post("/file/{file_id}/ask/skill", response_class=HTMLResponse)
def file_ask_skill(request: Request, file_id: str, skill_key: str = Form(...)):
    """Run a read-only skill through the same grounded, durable file Ask path."""
    with session_scope() as session:
        if session.get(PlaudFile, file_id) is None:
            return HTMLResponse("Not found", status_code=404)
    try:
        skill = get_ask_skill(skill_key)
    except LookupError as exc:
        return HTMLResponse(str(exc), status_code=404)
    from ..ask_threads import ask_in_thread

    try:
        thread = ask_in_thread(
            skill["retrieval_query"],
            file_id=file_id,
            display_query=skill["name"],
            instruction=skill["instruction"],
            skill_snapshot=skill,
        )
    except Exception as exc:  # noqa: BLE001 - embeddings/LLM provider may be unavailable
        thread = _unavailable_ask_thread(skill["name"], None, file_id=file_id, error=exc)
    return templates.TemplateResponse(
        request=request,
        name="_ask_thread.html",
        context=_ask_fragment_context(request, thread, file_id, "file-answer"),
    )


def _caused_by(error: BaseException | None, kind: type) -> BaseException | None:
    """``error`` or the first error it was raised from that is a ``kind``."""
    seen = 0
    while error is not None and seen < 10:
        if isinstance(error, kind):
            return error
        error, seen = error.__cause__ or error.__context__, seen + 1
    return None


def _unavailable_ask_thread(
    query: str,
    thread_id: str | None,
    *,
    file_id: str | None = None,
    retrieval_scope: dict | None = None,
    error: Exception | None = None,
) -> dict:
    from ..llm.base import LLMOutputTruncated
    from ..openai_budget import OpenAIBudgetBlocked
    from ..providers.usage import CostPolicyError

    # Say which limit stopped Ask, not "unreachable", when the provider is fine.
    settings_anchor, settings_label = "connections", "Open provider settings"
    if isinstance(error, LLMOutputTruncated):
        title = "The answer did not fit"
        content = (
            "The answer was longer than the model's output limit. Ask a narrower "
            "question, or choose a model with a larger output limit in Settings."
        )
    elif (cost := _caused_by(error, CostPolicyError)) and "cost is unknown" in str(cost):
        title = "Model price unknown"
        content = (
            "Ask did not send this question because the model's price is unknown. "
            "Add its pricing, or mark it free, in Settings."
        )
    elif cost:
        title = "Ask stopped by a cost limit"
        content = (
            "This question would go over the cost ceiling of the execution profile. "
            "Raise the ceiling in Settings, or choose a cheaper model."
        )
        settings_anchor, settings_label = "execution-profiles", "Open execution profiles"
    elif (blocked := _caused_by(error, OpenAIBudgetBlocked)) and str(blocked).startswith(
        "OpenAI free daily pool exhausted"
    ):
        title = "OpenAI free daily limit reached"
        content = (
            "Ask paused to avoid charges: today's OpenAI free token pool is used up. "
            "Try again after the daily reset, or choose another model in Settings."
        )
    elif blocked:
        # The gate could not verify the pool (no admin key, usage API, timezone):
        # waiting for the reset will not help.
        title = "OpenAI free limit could not be checked"
        content = (
            "Ask did not call OpenAI because today's free token pool could not be "
            "verified. Check openai_budget in the configuration file, or choose another "
            "model in Settings."
        )
    else:
        title = "Ask is unavailable right now"
        content = (
            "Ask is unavailable right now — the embeddings or language "
            "model provider could not be reached. Check Settings and try again."
        )
    return {
        "thread_id": thread_id,
        "file_id": file_id,
        "title": query,
        "retrieval_scope": retrieval_scope or {},
        "messages": [
            {"id": None, "role": "user", "content": query, "sources": []},
            {
                "id": None,
                "role": "assistant",
                "content": content,
                "title": title,
                "settings_anchor": settings_anchor,
                "settings_label": settings_label,
                "sources": [],
                "unavailable": True,
            },
        ],
    }


@app.get("/file/{file_id}/export.md")
def export_markdown(file_id: str):
    """Download a recording's transcript + summaries as Markdown."""
    from fastapi.responses import PlainTextResponse

    from ..exporter import render_markdown

    try:
        md = render_markdown(file_id)
    except ValueError:
        return JSONResponse({"error": "not found"}, status_code=404)
    return PlainTextResponse(
        md,
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{file_id}.md"'},
    )


@app.get("/file/{file_id}/export/transcript.{fmt}")
def export_transcript_format(
    file_id: str,
    fmt: str,
    timestamps: bool = True,
    speakers: bool = True,
):
    """Export the canonical transcript with explicit label options."""
    from ..export_formats import render_transcript

    if fmt not in {"txt", "srt", "vtt", "docx", "pdf"}:
        raise HTTPException(status_code=404, detail="unsupported transcript format")
    try:
        content, media_type = render_transcript(
            file_id, fmt, timestamps=timestamps, speakers=speakers
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(
        content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{file_id}-transcript.{fmt}"'},
    )


@app.get("/file/{file_id}/export/notes.{fmt}")
def export_notes_format(file_id: str, fmt: str):
    """Export generated and user-authored notes separately from transcript."""
    from ..export_formats import render_notes

    if fmt not in {"md", "txt", "docx", "pdf"}:
        raise HTTPException(status_code=404, detail="unsupported notes format")
    try:
        content, media_type = render_notes(file_id, fmt)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(
        content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{file_id}-notes.{fmt}"'},
    )


@app.get("/file/{file_id}/export/mind-map.png")
def export_mind_map_png(file_id: str):
    """Export the latest locally generated mind map as a complete PNG tree."""
    from ..mindmap_export import render_mind_map_png

    with session_scope() as session:
        recording = session.get(PlaudFile, file_id)
        if recording is None:
            raise HTTPException(status_code=404, detail="recording not found")
        mind_map = session.scalar(
            select(Summary)
            .where(
                Summary.file_id == file_id,
                Summary.template == "mind_map",
                Summary.source == "local",
            )
            .order_by(Summary.id.desc())
        )
        mind_map_stale = any(
            run.stage == StageName.mind_map and (run.detail or {}).get("stale")
            for run in recording.stage_runs
        )
        title = recording.display_title
    if mind_map is None:
        raise HTTPException(status_code=409, detail="local mind map is not ready")
    if mind_map_stale:
        # The saved artifact no longer reflects its inputs (notes, transcript,
        # or vocabulary changed); exporting it as current would be untruthful.
        raise HTTPException(
            status_code=409,
            detail="mind map is out of date; rebuild it from the Mind map tab first",
        )
    try:
        content = render_mind_map_png(mind_map.content_md, title=title)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(
        content,
        media_type="image/png",
        headers={"Content-Disposition": f'attachment; filename="{file_id}-mind-map.png"'},
    )


@app.get("/file/{file_id}/export/audio")
def export_original_audio(file_id: str):
    from ..imports import ensure_plaud_audio

    try:
        path = ensure_plaud_audio(file_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"could not restore Plaud audio: {exc}") from exc
    return audio_file_response(path, filename=f"{file_id}{path.suffix}")


@app.post("/file/{file_id}/reprocess", response_class=HTMLResponse)
def reprocess(file_id: str, force: bool = False, retry_id: str | None = None):
    """Kick off a pipeline re-run for one recording in the background."""
    from ..worker.pipeline import process_file
    from ..worker.recovery import RecoveryRefused, RecoveryStartFailed, claim_reprocess

    try:
        claim = claim_reprocess(file_id, retry_id=retry_id)
    except RecoveryRefused as exc:
        if exc.hard:
            raise HTTPException(exc.status_code, str(exc)) from exc
        tone = "err" if exc.status_code in {404, 502} else "warn"
        return HTMLResponse(
            f'<span style="color:var(--{tone})">{escape(str(exc))}</span>',
            status_code=exc.status_code,
        )
    except RecoveryStartFailed:  # the claim was already released
        return HTMLResponse(
            '<span style="color:var(--err)">could not start reprocessing</span>',
            status_code=503,
        )
    try:
        worker = tracked_thread(
            target=process_file,
            args=(file_id,),
            kwargs={"force": force, "claim_token": claim.token},
            daemon=True,
        )
        worker.start()
    except Exception:
        claim.release()
        return HTMLResponse(
            '<span style="color:var(--err)">could not start reprocessing</span>',
            status_code=503,
        )
    return HTMLResponse('<span style="color:var(--warn)">re-running… refresh in a moment</span>')


@app.get("/file/{file_id}/transcription-retry", response_class=HTMLResponse)
def transcription_retry_status(
    request: Request, file_id: str, return_to: str | None = None, include_details: bool = False
):
    with session_scope() as session:
        # Status polling needs raw segment timestamps for its version token, but
        # never the imported transcript or the bodies of historical corrections.
        recording = session.get(PlaudFile, file_id, options=[
            lazyload(PlaudFile.transcripts.and_(Transcript.source == "local")).load_only(
                Transcript.source, Transcript.model, Transcript.provider,
                Transcript.created_at, Transcript.segments,
            ),
            lazyload(PlaudFile.transcript_revisions).load_only(TranscriptRevision.source),
        ])
        if recording is None:
            raise HTTPException(404, "Recording not found.")
        retry = _transcription_retry_state(
            session, recording, get_settings(),
            web_only=not getattr(request.app.state, "managed_daemon", False),
            include_first_completion=include_details,
        )
        details = (
            _processing_details(recording, _processing_attempt_rows(session, file_id), retry)
            if include_details else None
        )
        facts = _status_facts(recording)
        locale = get_workspace_preferences(session)["locale"]
    return_to_param = quote(_validated_library_return_url(return_to), safe="")
    headers = {"Cache-Control": "no-store"}
    if include_details:
        # Pollers can reuse the fragment when its retry state and ledger are
        # unchanged, including their effective status after a lease expires.
        state = json.dumps([file_id, return_to_param, locale, retry, details, facts], sort_keys=True)
        etag = f'"{hashlib.sha256(state.encode()).hexdigest()}"'
        headers["ETag"] = etag
        if request.headers.get("If-None-Match") == etag:
            return Response(status_code=304, headers=headers)
    return templates.TemplateResponse(
        request=request,
        name="_transcription_retry_status.html" if include_details else "_transcription_retry.html",
        context={
            "f": facts | (details or {}),
            "retry": retry,
            "file_id": file_id,
            "return_to_param": return_to_param,
            "t": translator(locale),
        },
        headers=headers,
    )


@app.post("/file/{file_id}/transcription-retry", status_code=202)
def start_transcription_retry(
    file_id: str,
    selection: str = Form(..., max_length=64),
    model: str | None = Form(None, max_length=128),
):
    from ..poller.poll import current_daemon_owner
    from ..providers.service import resolve_recording_profile
    from ..worker.claims import processing_claim, processing_owner, standalone_retry_owner
    from ..worker.pipeline import (
        PipelineAlreadyRunning,
        PipelineCapacityBusy,
        _assert_processing_claim_in_session,
        claim_processing_work,
        process_file,
        release_processing_claim,
        reset_pipeline_retry,
        transcription_retry_stopped,
    )

    settings = get_settings()
    with session_scope() as session:
        recording = session.get(PlaudFile, file_id)
        if recording is None or recording.is_trash:
            raise HTTPException(404, "Recording not found.")
        if recording.transcription_retry and recording.processing_token:
            raise HTTPException(
                409, "This recording still has a processing lease. Check its latest status."
            )
    if not settings.pipeline.transcribe:
        raise HTTPException(409, "Transcription is disabled in the current configuration.")
    try:
        with processing_owner(current_daemon_owner()):
            token = claim_processing_work(file_id, require_audio=True, mark_processing=False)
    except PipelineCapacityBusy as exc:
        raise HTTPException(409, "Processing is busy. Retry in a moment.") from exc
    except PipelineAlreadyRunning as exc:
        raise HTTPException(409, "This recording is already processing.") from exc
    except FileNotFoundError as exc:
        raise HTTPException(409, "Restore the audio before retrying transcription.") from exc
    except ValueError as exc:
        raise HTTPException(404, "Recording not found.") from exc

    try:
        with processing_claim(file_id, token), session_scope() as session:
            recording = _assert_processing_claim_in_session(session, file_id)
            if recording.is_trash:
                raise HTTPException(404, "Recording not found.")
            intent = recording.transcription_retry
            if intent is not None and (
                intent.get("asr_published") or not transcription_retry_stopped(recording, settings)
            ):
                raise HTTPException(409, "A transcription retry is already queued.")
            attempt, number = _latest_transcription_attempt(session, file_id)
            if attempt is None or attempt.status not in {
                StageStatus.failed, StageStatus.degraded, StageStatus.running
            }:
                raise HTTPException(409, "The attempt changed. Refresh to see the latest result.")
            try:
                snapshot = resolve_recording_profile(
                    session,
                    file_id,
                    template_key=recording.note_template_key or settings.pipeline.summary_template,
                ).to_dict()
            except ValueError as exc:
                raise HTTPException(
                    409, "Check the active profile before retrying transcription."
                ) from exc
            expected = _transcription_retry_token(snapshot, number)
            if not snapshot.get("stages", {}).get("transcribe") or not hmac.compare_digest(
                selection.encode(), expected.encode()
            ):
                raise HTTPException(409, "The retry selection changed. Refresh to review it.")
            if model:
                if model not in _smaller_speech_models(
                    snapshot["stages"]["transcribe"], attempt.model
                ):
                    raise HTTPException(422, "Choose one of the offered speech models.")
                snapshot = _with_speech_model(snapshot, model)
            intent = {"id": secrets.token_hex(16), "snapshot": snapshot}
            owner = standalone_retry_owner(token)
            if owner is not None:
                intent["standalone_owner"] = owner
            recording.transcription_retry = intent
            reset_pipeline_retry(recording)
    except Exception:
        release_processing_claim(file_id, token)
        raise
    try:
        tracked_thread(
            target=process_file,
            args=(file_id,),
            kwargs={"claim_token": token},
            daemon=True,
        ).start()
    except Exception:
        # The accepted selection can be dispatched by the managed service or
        # resumed from the workspace if the immediate thread could not start.
        release_processing_claim(file_id, token)
    return {"status": "accepted"}


@app.post("/file/{file_id}/generate-notes", response_class=HTMLResponse)
def generate_recording_notes(
    file_id: str,
    profile_id: int | None = Form(None),
):
    """Regenerate notes, mind map, and index without rerunning completed speech stages."""
    from ..worker.pipeline import process_derived_artifacts
    from ..worker.recovery import (
        RecoveryRefused,
        RecoveryStartFailed,
        claim_notes_regeneration,
    )

    if profile_id is not None:
        # Same order as before: missing recording, missing transcript, then profile.
        with session_scope() as session:
            recording = session.get(PlaudFile, file_id)
            if recording is None:
                return HTMLResponse("recording not found", status_code=404)
            if recording.local_transcript is None:
                return HTMLResponse("a local transcript is required first", status_code=409)
            if session.get(ExecutionProfile, profile_id) is None:
                raise HTTPException(status_code=422, detail="unknown execution profile")
    try:
        claim = claim_notes_regeneration(file_id)
    except RecoveryRefused as exc:
        return HTMLResponse(str(exc), status_code=exc.status_code)
    except RecoveryStartFailed:  # the claim was already released
        return HTMLResponse("could not start regeneration", status_code=503)
    try:
        worker = tracked_thread(
            target=process_derived_artifacts,
            args=(file_id,),
            kwargs={"claim_token": claim.token, "profile_id": profile_id},
            daemon=True,
        )
        worker.start()
    except Exception:
        claim.release()
        return HTMLResponse("could not start regeneration", status_code=503)
    return HTMLResponse("notes and mind map queued")


def _mind_map_rebuild_eligibility_error(session, recording: PlaudFile) -> str | None:
    from ..worker.pipeline import mind_map_rebuild_source

    if recording.local_transcript is None:
        return "a local transcript is required first"
    if any(
        run.stage == StageName.summarize and (run.detail or {}).get("stale")
        for run in recording.stage_runs
    ):
        return "notes are out of date; regenerate notes instead"
    if mind_map_rebuild_source(session, recording, get_settings()) is None:
        has_notes = any(
            summary.source == "local" and summary.template != "mind_map"
            for summary in recording.summaries
        )
        return (
            "cannot determine which notes to rebuild from; regenerate notes instead"
            if has_notes
            else "generated notes are required first"
        )
    mind_map_run = next(
        (run for run in recording.stage_runs if run.stage == StageName.mind_map), None
    )
    has_stale_map = (
        mind_map_run is not None
        and bool((mind_map_run.detail or {}).get("stale"))
        and any(
            summary.source == "local" and summary.template == "mind_map"
            for summary in recording.summaries
        )
    )
    return None if has_stale_map else "mind map is already current"


@app.post("/file/{file_id}/rebuild-mind-map", response_class=HTMLResponse)
def rebuild_recording_mind_map(file_id: str):
    """Rebuild only the mind map from the current canonical transcript and notes.

    Notes, transcript revisions, speech stages, embeddings/index, and Ask are
    never touched; the displaced mind map is archived to version history. The
    stale flag clears only when the rebuild succeeds — a failure leaves the
    stage failed with its error and a scheduled retry at this same scope.
    """
    from ..poller.poll import current_daemon_owner
    from ..worker.claims import processing_claim, processing_owner
    from ..worker.pipeline import (
        PipelineAlreadyRunning,
        _assert_processing_claim_in_session,
        abandon_mind_map_rebuild,
        claim_mind_map_rebuild,
        process_mind_map_only,
        processing_claim_active,
        release_processing_claim,
    )

    claim_token = None
    with session_scope() as session:
        recording = session.get(PlaudFile, file_id)
        if recording is None:
            return HTMLResponse("recording not found", status_code=404)
        if processing_claim_active(recording):
            return HTMLResponse("already processing", status_code=409)
        if eligibility_error := _mind_map_rebuild_eligibility_error(session, recording):
            return HTMLResponse(eligibility_error, status_code=409)

    try:
        # Reserve synchronously before acknowledging the POST. Concurrent or
        # repeated requests lose the same atomic lease instead of launching a
        # thread that later discovers the conflict.
        with processing_owner(current_daemon_owner()):
            claim_token = claim_mind_map_rebuild(file_id)
    except PipelineAlreadyRunning:
        return HTMLResponse("already processing", status_code=409)

    eligibility_error = None
    try:
        with processing_claim(file_id, claim_token), session_scope() as session:
            recording = _assert_processing_claim_in_session(session, file_id)
            eligibility_error = _mind_map_rebuild_eligibility_error(session, recording)
            if eligibility_error is None:
                recording.status = FileStatus.processing
                recording.error = None
                _mark_derived_stale(session, file_id, (StageName.mind_map,))
                for run in recording.stage_runs:
                    if run.stage == StageName.mind_map:
                        detail = dict(run.detail or {}) | {
                            "reason": "user requested mind map rebuild",
                            "mind_map_only": True,
                        }
                        # An explicit Retry starts a new narrow failure budget,
                        # while file-level retry state remains untouched.
                        for key in (
                            "derived_only",
                            "mind_map_retry_count",
                            "mind_map_next_retry_at",
                            "mind_map_last_failure_at",
                        ):
                            detail.pop(key, None)
                        run.detail = detail
    except PipelineAlreadyRunning:
        abandon_mind_map_rebuild(file_id, claim_token)
        return HTMLResponse("already processing", status_code=409)
    except Exception:
        abandon_mind_map_rebuild(file_id, claim_token)
        raise

    if eligibility_error is not None:
        current = eligibility_error == "mind map is already current"
        release_processing_claim(
            file_id,
            claim_token,
            status=FileStatus.done if current else FileStatus.partial,
            error=None if current else eligibility_error,
        )
        return HTMLResponse(eligibility_error, status_code=409)

    try:
        worker = tracked_thread(
            target=process_mind_map_only,
            args=(file_id,),
            kwargs={"claim_token": claim_token},
            daemon=True,
        )
        worker.start()
    except Exception:
        abandon_mind_map_rebuild(file_id, claim_token)
        return HTMLResponse(
            "could not start immediately; mind map rebuild remains queued",
            status_code=503,
        )
    return HTMLResponse("mind map rebuild queued")


@app.post("/file/{file_id}/profile")
def choose_recording_profile(file_id: str, profile_id: str = Form("")):
    from ..providers.service import (
        ProfileMutationBusyError,
        clear_recording_override,
        select_recording_override,
    )

    with session_scope() as session:
        try:
            if profile_id:
                select_recording_override(session, file_id, int(profile_id))
            else:
                clear_recording_override(session, file_id)
        except ProfileMutationBusyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (LookupError, ValueError):
            return JSONResponse({"error": "recording or profile not found"}, status_code=404)
    return RedirectResponse(f"/file/{file_id}", status_code=303)


def _speaker_note_projection(session, recording: PlaudFile) -> dict:
    """Return updated generated-note fragments without replacing the workspace.

    Saved user notes and their in-progress editors are deliberately absent.
    Pre-existing transcript staleness remains visible and is never cleared by
    changing a presentation label.
    """
    stale = {run.stage for run in recording.stage_runs if (run.detail or {}).get("stale")}
    t = translator(get_workspace_preferences(session)["locale"])
    result: dict = {"file_id": recording.id, "notes": [], "mind_map": None}
    session.flush()
    for summary in recording.summaries:
        if summary.source != "local":
            continue
        is_map = summary.template == "mind_map"
        if is_map and StageName.mind_map in stale:
            continue
        versions = list(session.scalars(
            select(SummaryRevision)
            .where(SummaryRevision.file_id == recording.id,
                   SummaryRevision.template == summary.template)
            .order_by(SummaryRevision.revision.desc())
            .limit(_NOTE_HISTORY_PREVIEW_LIMIT)
        ))
        count = session.scalar(select(func.count(SummaryRevision.id)).where(
            SummaryRevision.file_id == recording.id,
            SummaryRevision.template == summary.template,
        )) or 0
        history = {
            "id": summary.id, "version_count": count,
            "versions": _note_history_entries(versions, content_fingerprint(summary)),
        }
        history_html = templates.env.get_template("_note_history.html").render(
            f={"id": recording.id}, history_summary=history,
            history_tab="mindmap" if is_map else "notes", t=t,
        )
        item = {
            "id": summary.id, "title": summary.title,
            "content_html": str(_render_markdown(summary.content_md)),
            "history_html": history_html,
            "stale": StageName.summarize in stale,
        }
        if is_map:
            result["mind_map"] = item | {"content_md": summary.content_md, "stale": False}
        else:
            result["notes"].append(item)
    return result


@app.post("/file/{file_id}/speakers")
def rename_speaker(
    request: Request,
    file_id: str,
    key: str = Form(""),
    name: str = Form(""),
    names: str | None = Form(None),
    suggested: str | None = Form(None),
    return_to: str = Form("/"),
    t: str = Form(""),
):
    """Set (or clear, with an empty name) the display name for one stable
    speaker key. The key itself never changes — it is the diarization label
    stored inside the transcript segments.

    ``suggested`` optionally lists keys whose name the user took from a voice
    suggestion; those are audited as user-confirmed, never as automatic."""
    with session_scope() as session:
        _serialize_transcript_mutation(session, file_id)
        r = session.get(PlaudFile, file_id)
        if r is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if _recording_edit_blocked(r):
            return JSONResponse(
                {"error": "recording is processing; try again when it finishes"},
                status_code=409,
            )
        settings = get_settings()
        raw_row = _canonical_raw_row(r, settings)
        corrected = _canonical_revision(r, raw_row)
        segments = (
            corrected.segments
            if corrected is not None
            else (raw_row.segments if raw_row is not None else [])
        )
        if names is not None:
            try:
                updates = json.loads(names)
            except (ValueError, TypeError):
                return JSONResponse({"error": "invalid speaker names"}, status_code=400)
            if not isinstance(updates, dict) or not updates or len(updates) > 100:
                return JSONResponse({"error": "invalid speaker names"}, status_code=400)
        else:
            updates = {key: name}
        try:
            suggested_keys = json.loads(suggested) if suggested else []
        except (ValueError, TypeError):
            suggested_keys = None
        if not isinstance(suggested_keys, list) or len(suggested_keys) > 100 or any(
            not isinstance(k, str) or k not in updates for k in suggested_keys
        ):
            return JSONResponse({"error": "invalid speaker names"}, status_code=400)
        if any(not isinstance(k, str) or not isinstance(v, str)
               or len(v.strip()) > 128 for k, v in updates.items()):
            return JSONResponse({"error": "invalid speaker names"}, status_code=400)
        rows = {row.key: row for row in session.scalars(
            select(Speaker).where(Speaker.file_id == file_id)
        )}
        valid_keys = set(speaker_keys_from_segments(segments)) | rows.keys()
        if any(k not in valid_keys for k in updates):
            return JSONResponse({"error": "unknown speaker key"}, status_code=400)
        previous_names = display_names(session, file_id)
        cleaned = {k: v.strip() or None for k, v in updates.items()}
        names_changed = any(previous_names.get(k) != v for k, v in cleaned.items())
        for speaker_key, clean_name in cleaned.items():
            if speaker_key not in rows:
                session.add(Speaker(file_id=file_id, key=speaker_key, display_name=clean_name))
            else:
                rows[speaker_key].display_name = clean_name
        session.flush()
        from ..voice_suggestions import record_confirmations

        record_confirmations(session, file_id, suggested_keys, cleaned)
        from ..note_speakers import refresh_generated_note_speaker_names
        from ..worker.knowledge_index import KnowledgeIndexBusyError

        try:
            note_updates = refresh_generated_note_speaker_names(
                session, file_id, previous_names=previous_names
            )
        except KnowledgeIndexBusyError as exc:
            session.rollback()
            return JSONResponse({"error": str(exc)}, status_code=409)
        if names_changed:
            session.execute(delete(Chunk).where(Chunk.file_id == file_id))
            _queue_transcript_reindex(session, file_id, names_only=True)
        note_projection = _speaker_note_projection(session, r)
        labels = speaker_labels(session, file_id)
        updated_speakers = [
            {"key": k, "name": v, "display": labels.get(k, k),
             "display_label": labels.get(k, k)} for k, v in cleaned.items()
        ]
        expected_revision = corrected.revision if corrected is not None else 0
        expected_names = display_names(session, file_id)

    if names_changed:
        _start_transcript_reindex(
            file_id,
            expected_revision=expected_revision,
            expected_speaker_names=expected_names,
        )
    if "application/json" in request.headers.get("accept", ""):
        # The workspace renames in place (optimistic UI) instead of reloading.
        return {
            **(updated_speakers[0] if len(updated_speakers) == 1 else {}),
            "speakers": updated_speakers, "names": cleaned,
            "note_projection": note_projection, "note_updates": note_updates,
        }
    return_to = _validated_library_return_url(return_to)
    redirect_url = _file_workspace_url(
        file_id, return_to, tab="transcript", t=_safe_playback_second(t)
    )
    return RedirectResponse(url=redirect_url, status_code=303)


@app.post("/file/{file_id}/speakers/merge")
def merge_speakers(
    file_id: str,
    source: str = Form(...),
    target: str = Form(...),
    base_revision: int = Form(...),
    base_raw_version: str | None = Form(None),
):
    """Reassign every segment (and timed word) of one speaker to another.

    The merge is a new immutable TranscriptRevision on top of the canonical
    transcript; raw ASR and earlier revisions are untouched, so it can be
    reverted from revision history. Display names are not deleted."""
    import copy

    if source == target:
        return JSONResponse(
            {"error": "choose two different speakers", "code": "same_speaker"}, status_code=400
        )
    with session_scope() as session:
        _serialize_transcript_mutation(session, file_id)
        r = session.get(PlaudFile, file_id)
        if r is None:
            return JSONResponse({"error": "not found", "code": "not_found"}, status_code=404)
        if _recording_edit_blocked(r):
            return JSONResponse(
                {
                    "error": "recording is processing; try again when it finishes",
                    "code": "recording_processing",
                },
                status_code=409,
            )
        settings = get_settings()
        raw_row = _canonical_raw_row(r, settings)
        corrected = _canonical_revision(r, raw_row)
        if corrected is not None:
            base_segments = corrected.segments
            base_transcript_id = corrected.base_transcript_id
            revision_source = corrected.source
        elif raw_row is not None:
            base_segments = raw_row.segments
            base_transcript_id = raw_row.id
            revision_source = raw_row.source
        else:
            return JSONResponse(
                {"error": "no transcript to edit", "code": "no_transcript"}, status_code=400
            )
        current_revision = corrected.revision if corrected is not None else 0
        if base_revision != current_revision:
            return JSONResponse(
                {"error": "transcript changed; reload before saving", "code": "stale_revision"},
                status_code=409,
            )
        if _stale_raw_edit(raw_row, current_revision, base_raw_version):
            return JSONResponse({"error": _STALE_RAW_EDIT, "code": "stale_raw"}, status_code=409)
        valid_speakers = set(_speaker_keys_for_editing(session, r, base_segments))
        if source not in valid_speakers or target not in valid_speakers:
            return JSONResponse(
                {"error": "unknown speaker key", "code": "unknown_speaker"}, status_code=400
            )
        segments = copy.deepcopy(base_segments)
        moved = 0
        for index, segment in enumerate(segments):
            words = list(segment.get("words") or [])
            touched = segment.get("speaker") == source or any(
                word.get("speaker") == source for word in words
            )
            if not touched:
                continue
            moved += 1
            for word in words:
                if word.get("speaker") == source:
                    word["speaker"] = target
            segments[index] = dict(segment) | {
                "speaker": target if segment.get("speaker") == source else segment.get("speaker"),
                "words": words,
            }
        if not moved:
            return {"changed": False, "revision": current_revision, "segments": 0}
        next_revision = max((rev.revision for rev in r.transcript_revisions), default=0) + 1
        joined = "\n".join(
            (seg.get("text") or "").strip() for seg in segments if (seg.get("text") or "").strip()
        )
        session.add(
            TranscriptRevision(
                file_id=file_id,
                base_transcript_id=base_transcript_id,
                revision=next_revision,
                source=revision_source,
                segments=segments,
                text=joined,
                has_speakers=bool(speaker_keys_from_segments(segments)),
                note=(
                    f"merged speaker {source} into {target} across {moved} "
                    f"segment{'s' if moved != 1 else ''}"
                ),
                kind="speaker_edit",
            )
        )
        session.execute(delete(Chunk).where(Chunk.file_id == file_id))
        _queue_transcript_reindex(session, file_id)
        expected_names = display_names(session, file_id)

    _start_transcript_reindex(
        file_id,
        expected_revision=next_revision,
        expected_speaker_names=expected_names,
    )
    return {"changed": True, "revision": next_revision, "segments": moved, "target": target}


@app.post("/file/{file_id}/transcript/segments/{idx}")
def edit_transcript_segment(
    request: Request,
    file_id: str,
    idx: int,
    text: str = Form(...),
    base_revision: int = Form(...),
    base_raw_version: str | None = Form(None),
    speaker: str = Form("__unchanged__"),
    return_to: str = Form("/"),
    tab: str = Form("transcript"),
    view: str = Form("corrected"),
    t: str = Form(""),
):
    """Correct one transcript segment's text and/or speaker attribution.

    Creates the next TranscriptRevision on
    top of the current canonical transcript (latest revision, else the raw
    local ASR row, which is never modified), then re-indexes in the background
    without rerunning ASR. Summaries are not auto-regenerated — regeneration
    stays an explicit action."""
    import copy

    accept = request.headers.get("accept", "")
    wants_json = "application/json" in accept
    wants_html = "text/html" in accept and not wants_json
    return_to = _validated_library_return_url(return_to)
    tab = tab if tab in {"transcript", "notes", "mindmap", "ask"} else "transcript"
    view = view if view in {"raw", "corrected"} else "corrected"
    playback_second = _safe_playback_second(t)

    def error_response(code: str, message: str, status_code: int):
        if not wants_html:
            return JSONResponse({"error": message, "code": code}, status_code=status_code)
        return RedirectResponse(
            _file_workspace_url(
                file_id,
                return_to,
                tab=tab,
                view=view,
                t=playback_second,
                segment_error=code,
            ),
            status_code=303,
        )

    def workspace_redirect(*, changed: bool) -> RedirectResponse:
        return RedirectResponse(
            _file_workspace_url(
                file_id,
                return_to,
                tab=tab,
                view="corrected" if changed else view,
                t=playback_second,
            ),
            status_code=303,
        )

    def conflict_response(session, code: str, message: str, *, notice: str | None = None):
        if not wants_html:
            return JSONResponse({"error": message, "code": code}, status_code=409)
        locale = get_workspace_preferences(session)["locale"]
        return templates.TemplateResponse(
            request=request, name="segment_conflict.html", status_code=409,
            headers={"Cache-Control": "no-store"},
            context={
                "locale": locale, "t": translator(locale), "message": notice or message,
                "draft": text, "speaker": speaker,
                "latest": _file_workspace_url(
                    file_id, return_to, tab="transcript", view="corrected", t=playback_second,
                ),
            },
        )

    with session_scope() as session:
        _serialize_transcript_mutation(session, file_id)
        r = session.get(PlaudFile, file_id)
        if r is None:
            return error_response("not_found", "not found", 404)
        if _recording_edit_blocked(r):
            return conflict_response(
                session, "recording_processing", "recording is processing; try again when it finishes",
                notice="Recording is processing. Wait until it finishes before editing.",
            )
        settings = get_settings()
        raw_row = _canonical_raw_row(r, settings)
        corrected = _canonical_revision(r, raw_row)
        if corrected is not None:
            base_segments = corrected.segments
            base_transcript_id = corrected.base_transcript_id
            revision_source = corrected.source
        elif raw_row is not None:
            base_segments = raw_row.segments
            base_transcript_id = raw_row.id
            revision_source = raw_row.source
        else:
            return error_response("no_transcript", "no transcript to edit", 400)
        current_revision = corrected.revision if corrected is not None else 0
        if base_revision != current_revision:
            return conflict_response(
                session, "stale_revision", "transcript changed; reload before saving",
                notice="Transcript changed. Review the latest transcript before applying this draft.",
            )
        if _stale_raw_edit(raw_row, current_revision, base_raw_version):
            return conflict_response(session, "stale_raw", _STALE_RAW_EDIT)
        next_revision = max((rev.revision for rev in r.transcript_revisions), default=0) + 1
        if not 0 <= idx < len(base_segments):
            return error_response("segment_not_found", "segment index out of range", 400)
        current_segment = base_segments[idx]
        current_speaker = current_segment.get("speaker")
        valid_speakers = set(_speaker_keys_for_editing(session, r, base_segments))
        if speaker == "__unchanged__":
            selected_speaker = current_speaker
        elif speaker == "__none__":
            selected_speaker = None
        elif speaker in valid_speakers:
            selected_speaker = speaker
        else:
            return error_response("unknown_speaker", "unknown speaker key", 400)
        text_changed = text != (current_segment.get("text") or "")
        direct_speaker_changed = selected_speaker != current_speaker
        nested_speaker_changed = not text_changed and any(
            word.get("speaker") != selected_speaker for word in (current_segment.get("words") or [])
        )
        speaker_changed = direct_speaker_changed or nested_speaker_changed
        if not text_changed and not speaker_changed:
            if wants_json:
                return {"changed": False, "revision": current_revision}
            return workspace_redirect(changed=False)
        segments = copy.deepcopy(base_segments)
        # Word timings/text describe the raw ASR segment and become invalid once
        # its text is edited. A speaker-only correction preserves every timed word
        # and changes attribution at both segment and word level.
        words = [] if text_changed else list(segments[idx].get("words") or [])
        for word in words:
            word["speaker"] = selected_speaker
        segments[idx] = dict(segments[idx]) | {
            "text": text,
            "speaker": selected_speaker,
            "words": words,
        }
        joined = "\n".join(
            (s.get("text") or "").strip() for s in segments if (s.get("text") or "").strip()
        )
        if direct_speaker_changed:
            from_speaker = current_speaker or "unassigned"
            to_speaker = selected_speaker or "unassigned"
            revision_note = f"reassigned segment {idx} from {from_speaker} to {to_speaker}"
            if text_changed:
                revision_note = f"edited text and {revision_note}"
        elif nested_speaker_changed:
            revision_note = (
                f"normalized segment {idx} word speakers as {selected_speaker or 'unassigned'}"
            )
        else:
            revision_note = f"edited segment {idx}"
        session.add(
            TranscriptRevision(
                file_id=file_id,
                base_transcript_id=base_transcript_id,
                revision=next_revision,
                source=revision_source,
                segments=segments,
                text=joined,
                has_speakers=bool(speaker_keys_from_segments(segments)),
                note=revision_note,
                kind="speaker_edit" if speaker_changed else "user_edit",
            )
        )
        # Invalidate the index now: stale chunks must not serve search/Ask.
        session.execute(delete(Chunk).where(Chunk.file_id == file_id))
        _queue_transcript_reindex(session, file_id)
        expected_names = display_names(session, file_id)

    _start_transcript_reindex(
        file_id,
        expected_revision=next_revision,
        expected_speaker_names=expected_names,
    )
    if wants_json:
        return {
            "changed": True,
            "revision": next_revision,
            "speaker": selected_speaker,
        }
    return workspace_redirect(changed=True)


@app.post("/file/{file_id}/transcript/replace")
def replace_transcript_text(
    file_id: str,
    find: str = Form(...),
    replace: str = Form(""),
    base_revision: int = Form(...),
    base_raw_version: str | None = Form(None),
    case_sensitive: bool = Form(False),
):
    """Replace text across canonical segments in one immutable revision."""
    import copy
    import re

    needle = find.strip()
    if not needle:
        return JSONResponse({"error": "find text is required"}, status_code=400)
    if len(needle) > 500 or len(replace) > 5000:
        return JSONResponse({"error": "find or replacement text is too long"}, status_code=400)
    with session_scope() as session:
        _serialize_transcript_mutation(session, file_id)
        row = session.get(PlaudFile, file_id)
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if _recording_edit_blocked(row):
            return JSONResponse(
                {"error": "recording is processing; try again when it finishes"},
                status_code=409,
            )
        raw = _canonical_raw_row(row, get_settings())
        corrected = _canonical_revision(row, raw)
        if corrected is not None:
            base_segments = corrected.segments
            has_speakers = corrected.has_speakers
            base_transcript_id = corrected.base_transcript_id
            source = corrected.source
        elif raw is not None:
            base_segments = raw.segments
            has_speakers = raw.has_speakers
            base_transcript_id = raw.id
            source = raw.source
        else:
            return JSONResponse({"error": "no transcript to edit"}, status_code=400)
        current_revision = corrected.revision if corrected else 0
        if base_revision != current_revision:
            return JSONResponse(
                {"error": "transcript changed; reload before replacing", "code": "stale_revision"},
                status_code=409,
            )
        if _stale_raw_edit(raw, current_revision, base_raw_version):
            return JSONResponse({"error": _STALE_RAW_EDIT, "code": "stale_raw"}, status_code=409)
        pattern = re.compile(re.escape(needle), 0 if case_sensitive else re.IGNORECASE)
        segments = copy.deepcopy(base_segments)
        replacements = 0
        for index, segment in enumerate(segments):
            updated, count = pattern.subn(lambda _match: replace, segment.get("text") or "")
            if count:
                segments[index] = dict(segment) | {"text": updated, "words": []}
                replacements += count
        if not replacements:
            return {"replacements": 0, "revision": current_revision}
        next_revision = max((rev.revision for rev in row.transcript_revisions), default=0) + 1
        joined = "\n".join(
            (segment.get("text") or "").strip()
            for segment in segments
            if (segment.get("text") or "").strip()
        )
        session.add(
            TranscriptRevision(
                file_id=file_id,
                base_transcript_id=base_transcript_id,
                revision=next_revision,
                source=source,
                segments=segments,
                text=joined,
                has_speakers=has_speakers,
                note=f'replaced "{needle}" ({replacements} occurrence(s))',
            )
        )
        session.execute(delete(Chunk).where(Chunk.file_id == file_id))
        _queue_transcript_reindex(session, file_id)
        expected_names = display_names(session, file_id)
    _start_transcript_reindex(
        file_id,
        expected_revision=next_revision,
        expected_speaker_names=expected_names,
    )
    return {"replacements": replacements, "revision": next_revision}


@app.post("/file/{file_id}/transcript/revisions/{revision}/restore")
def restore_transcript_revision(
    file_id: str,
    revision: int,
    base_revision: int = Form(...),
):
    """Restore history by cloning it into a new revision; never rewrite history."""
    import copy

    with session_scope() as session:
        _serialize_transcript_mutation(session, file_id)
        row = session.get(PlaudFile, file_id)
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if _recording_edit_blocked(row):
            return JSONResponse(
                {"error": "recording is processing; try again when it finishes"},
                status_code=409,
            )
        raw = _canonical_raw_row(row, get_settings())
        corrected = _canonical_revision(row, raw)
        if raw is None or corrected is None:
            return JSONResponse({"error": "no revision history to restore"}, status_code=400)
        if base_revision != corrected.revision:
            return JSONResponse(
                {"error": "transcript changed; reload before restoring"}, status_code=409
            )
        target = next(
            (
                item
                for item in row.transcript_revisions
                if item.revision == revision and item.source == raw.source
            ),
            None,
        )
        if target is None:
            return JSONResponse({"error": "revision not found"}, status_code=404)
        next_revision = max(item.revision for item in row.transcript_revisions) + 1
        session.add(
            TranscriptRevision(
                file_id=file_id,
                base_transcript_id=target.base_transcript_id or raw.id,
                revision=next_revision,
                source=target.source,
                segments=copy.deepcopy(target.segments),
                text=target.text,
                has_speakers=target.has_speakers,
                note=f"restored revision {revision}",
            )
        )
        session.execute(delete(Chunk).where(Chunk.file_id == file_id))
        _queue_transcript_reindex(session, file_id)
        expected_names = display_names(session, file_id)
    _start_transcript_reindex(
        file_id,
        expected_revision=next_revision,
        expected_speaker_names=expected_names,
    )
    return RedirectResponse(f"/file/{file_id}?view=corrected", status_code=303)


def repair_emptied_polish_revision(file_id: str) -> dict:
    """Restore text erased by transcript polish as one immutable revision."""
    import copy

    with session_scope() as session:
        _serialize_transcript_mutation(session, file_id)
        row = session.get(PlaudFile, file_id)
        if row is None:
            raise LookupError("recording not found")
        if _recording_edit_blocked(row):
            raise RuntimeError("recording is processing; try again when it finishes")
        raw = row.local_transcript
        current = row.corrected_transcript_for_source("local")
        if raw is None or current is None:
            return {"repaired": False, "restored_segments": 0, "revision": None}

        segments = copy.deepcopy(current.segments or [])
        restored_segments = 0
        for index in range(min(len(segments), len(raw.segments or []))):
            revision_text = str(segments[index].get("text") or "")
            raw_text = str(raw.segments[index].get("text") or "")
            if not revision_text.strip() and raw_text.strip():
                segments[index] = dict(segments[index]) | {"text": raw_text}
                restored_segments += 1
        if not restored_segments:
            return {"repaired": False, "restored_segments": 0, "revision": None}

        next_revision = max(item.revision for item in row.transcript_revisions) + 1
        text = "\n".join(
            str(segment.get("text") or "").strip()
            for segment in segments
            if str(segment.get("text") or "").strip()
        )
        session.add(
            TranscriptRevision(
                file_id=file_id,
                base_transcript_id=raw.id,
                revision=next_revision,
                source="local",
                segments=segments,
                text=text,
                has_speakers=current.has_speakers,
                note=f"restored {restored_segments} segments from raw ASR",
                kind="restore",
            )
        )
        session.execute(delete(Chunk).where(Chunk.file_id == file_id))
        _queue_transcript_reindex(session, file_id)
        expected_names = display_names(session, file_id)

    _start_transcript_reindex(
        file_id,
        expected_revision=next_revision,
        expected_speaker_names=expected_names,
    )
    return {
        "repaired": True,
        "restored_segments": restored_segments,
        "revision": next_revision,
    }


@app.post("/api/files/{file_id}/transcript/repair-empty-polish")
def repair_empty_polish(file_id: str) -> dict:
    try:
        return repair_emptied_polish_revision(file_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/files/{file_id}/summaries/{summary_id}/history")
def summary_history(file_id: str, summary_id: int, limit: int = 50):
    """Archived versions of one generated output, newest first.

    Bounded at the query: only ``limit`` archived bodies are ever loaded;
    the total comes from a count, not from materializing every version.
    """
    limit = max(1, min(limit, 200))
    with session_scope() as session:
        row = session.get(Summary, summary_id)
        if row is None or row.file_id != file_id:
            raise HTTPException(status_code=404, detail="summary not found")
        chain = (
            SummaryRevision.file_id == file_id,
            SummaryRevision.template == row.template,
        )
        version_count = session.scalar(
            select(func.count()).select_from(SummaryRevision).where(*chain)
        )
        rows = list(
            session.scalars(
                select(SummaryRevision)
                .where(*chain)
                .order_by(SummaryRevision.revision.desc())
                .limit(limit)
            )
        )
        return {
            "file_id": file_id,
            "summary_id": row.id,
            "template": row.template,
            "source": row.source,
            "current": {
                "title": row.title,
                "template_version": row.template_version,
                "llm_provider": row.llm_provider,
                "model": row.model,
                "created_at": _fmt_history_time(row.created_at),
                "restored_from_revision": row.restored_from_revision,
                "lineage_label": _lineage_label(row.input_transcript_revision),
            },
            "version_count": version_count or 0,
            "versions": _note_history_entries(rows, content_fingerprint(row), limit=limit),
        }


@app.post("/file/{file_id}/summaries/{summary_id}/versions/{revision}/restore")
def restore_summary_version_route(
    file_id: str,
    summary_id: int,
    revision: int,
    tab: str = Form("notes"),
):
    """Make an archived version live again; the displaced current is archived first.

    A content swap on the existing Summary row: no pipeline stage is rerun.
    Transcript chunks stay intact; the changed note document is invalidated
    and re-embedded independently. A mind map sourced from the restored note
    output is marked out of date but is preserved and not regenerated.
    """
    from ..worker.knowledge_index import (
        KnowledgeIndexBusyError,
        lock_summary_for_mutation,
        sync_summary_document,
    )

    with session_scope() as session:
        try:
            row = lock_summary_for_mutation(session, summary_id, file_id)
        except KnowledgeIndexBusyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        recording = session.get(PlaudFile, file_id)
        if recording is not None:
            session.refresh(recording)
        if recording is not None and _recording_edit_blocked(recording):
            return JSONResponse(
                {"error": "recording is processing; try again when it finishes"},
                status_code=409,
            )
        if row is None or row.file_id != file_id:
            # The live output was regenerated (new row id) or removed since render.
            return JSONResponse(
                {"error": "notes changed; reload before restoring"}, status_code=409
            )
        if row.source != "local":
            return JSONResponse(
                {"error": "only locally generated notes keep version history"},
                status_code=400,
            )
        target = session.scalar(
            select(SummaryRevision).where(
                SummaryRevision.file_id == file_id,
                SummaryRevision.template == row.template,
                SummaryRevision.revision == revision,
            )
        )
        if target is None:
            return JSONResponse({"error": "version not found"}, status_code=404)
        restore_summary_version(session, row, target)
        sync_summary_document(session, row)
    safe_tab = tab if tab in {"notes", "mindmap"} else "notes"
    # Land back on the note output that was just restored, not the first one.
    note_param = f"&note=sum-{summary_id}" if safe_tab == "notes" else ""
    return RedirectResponse(f"/file/{file_id}?tab={safe_tab}{note_param}", status_code=303)


@app.delete("/api/files/{file_id}/summaries/{summary_id}", status_code=204)
def delete_summary_route(file_id: str, summary_id: int) -> Response:
    """Delete one locally generated note; its content stays in version history.

    Plaud-imported notes are read-only mirrors that a cloud refresh would bring
    back, and the mind map is regenerated from its own tab, so neither is
    deletable here.
    """
    from ..note_history import delete_generated_note
    from ..worker.knowledge_index import KnowledgeIndexBusyError, lock_summary_for_mutation

    with session_scope() as session:
        try:
            row = lock_summary_for_mutation(session, summary_id, file_id)
        except KnowledgeIndexBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if row is None or row.file_id != file_id:
            raise HTTPException(status_code=404, detail="note not found")
        recording = session.get(PlaudFile, file_id)
        if recording is not None:
            session.refresh(recording)
        if recording is not None and _recording_edit_blocked(recording):
            raise HTTPException(
                status_code=409, detail="recording is processing; try again when it finishes"
            )
        if row.source != "local":
            raise HTTPException(status_code=400, detail="Plaud notes are read-only")
        if row.template == "mind_map":
            raise HTTPException(status_code=400, detail="the mind map cannot be deleted here")
        delete_generated_note(session, row)
    return Response(status_code=204)


# Library surfaces (whole-library Ask page, search helpers). Included last so
# their routes never shadow the established pages above.
from .surfaces import install as _install_surface_helpers  # noqa: E402
from .surfaces import router as surfaces_router  # noqa: E402

_install_surface_helpers(templates)
app.include_router(surfaces_router)
# Template-library items are now built in surfaces.py; the shared helper stays
# importable here for other pages (e.g. Home) that render template cards.
_NOTE_TEMPLATE_ITEM = note_template_item


# Outermost, including auth, multipart and streaming/background-response lifetime.
from ..maintenance import MaintenanceMiddleware  # noqa: E402

app.add_middleware(MaintenanceMiddleware)
