"""Durable grounded Ask conversations and answer-to-note promotion."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from sqlalchemy import case, delete, exists, func, or_, select, text, update
from sqlalchemy.orm import Session, object_session

from .config import Settings, get_settings
from .db.models import (
    AskMessage,
    AskThread,
    Chunk,
    Folder,
    PlaudFile,
    Speaker,
    Tag,
    UserNote,
)
from .db.session import session_scope
from .editable_notes import EditableNoteContentError, require_editable_note_content
from .providers.usage import (
    finalize_provider_cost_reservations,
    lock_cost_budget,
    provider_dispatch_owner,
)
from .worker import qa

_THREAD_PREVIEW_LENGTH = 180
_ASK_REQUEST_LEASE = timedelta(hours=24)


_DECISION_INTENT = re.compile(
    r"決策追蹤|追蹤決策|決策時間[軸線]|\bdecision (?:timeline|tracker|tracking)\b"
    r"|(?:決定|定案|拍板)[^。？！?]{0,48}(?:後來|之後)(?:有沒有|有|是否|又|還有)?"
    r"(?:改(?:期|過|(?:到|成|為)(?:幾月|何時|什麼|哪天))?|變更|延期|延後|取消|撤回|誰接手)(?:了|嗎|呢|了嗎)?(?=[，。？！?!, ]|$)"
    r"|\b(?:track|trace) (?:the |our )?decisions?\b", re.I
)
_STALE_TIMELINE = "Some decision sources changed or are no longer available. Ask again to refresh."


def _decision_source(
    session: Session, message: AskMessage, index: int, cache: dict
) -> dict | None:
    """Resolve a 1-based reference inside its owning workspace, never from URL input."""
    from .worker.decisions import citation_matches

    tracking = (message.resolved_profile_snapshot or {}).get("decision_tracking") or {}
    evidence = tracking.get("evidence") or []
    if not 1 <= index <= min(len(evidence), len(message.sources or [])):
        return None
    expected = evidence[index - 1]
    source = message.sources[index - 1]
    file_id = expected.get("file_id")
    if (
        not file_id
        or source.get("file_id") != file_id
        or expected.get("input_transcript_source") != "local"
        or expected.get("library_scope") != message.thread.retrieval_scope
        or not source.get("decision")
    ):
        return None
    # Different turns often cite the same paragraph. Recheck once per read,
    # including speaker renames, canonical text, current scope and index identity.
    key = (expected["chunk_id"], expected["chunk_fingerprint"],
           expected["canonical_transcript_fingerprint"], expected["speaker_registry_fingerprint"])
    if key not in cache:
        chunk = session.get(Chunk, expected["chunk_id"])
        cache[key] = (
            chunk is not None and chunk.file_id == file_id
            and qa._transcript_lineage_is_current(session, expected, chunk)
            and qa._speaker_registry_fingerprint(
                list(session.scalars(select(Speaker).where(Speaker.file_id == file_id)))
            ) == expected["speaker_registry_fingerprint"]
            and qa._file_matches_library_scope(
                session, file_id, expected["library_scope"], speaker_key=expected.get("speaker_key")
            )
        )
    if not cache[key]:
        return None
    recording = session.get(PlaudFile, file_id)
    if not recording or recording.start_time_ms != source.get("recorded_at_ms"):
        return None
    transcript = recording.corrected_transcript_for_source("local") or recording.local_transcript
    if (
        not transcript or not citation_matches(transcript.segments or [], source)
        or (recording.duration_ms and source["start"] * 1000 >= recording.duration_ms)
    ):
        return None
    url = f"/ask/decisions/{quote(message.thread_id, safe='')}/{message.id}/{index}"
    return {
        **source,
        "filename": recording.display_title,
        "audio_available": bool(recording.audio_path and Path(recording.audio_path).is_file()),
        "url": url,
        "context_url": f"{url}/context" if source["decision"].get("context_quote") else None,
    }


def decision_citation(
    thread_id: str, message_id: int, index: int, *, context: bool = False
) -> dict | None:
    if not 0 < message_id < 2**63:
        raise LookupError("citation not found")
    with session_scope() as session:
        thread = _thread_for_surface(session, thread_id, None)
        message = session.get(AskMessage, message_id)
        if (
            message is None or message.thread_id != thread.id or message.role != "assistant"
            or not 1 <= index <= len(message.sources or [])
            or not (message.resolved_profile_snapshot or {}).get("decision_tracking")
        ):
            raise LookupError("citation not found")
        source = _decision_source(session, message, index, {})
        if source and context:
            if not source["context_url"] or source["decision"].get("context_start") is None:
                raise LookupError("citation not found")
            source["start"] = source["decision"]["context_start"]
            source["segment_index"] = source["decision"].get("context_segment_index")
        return source


def _message(row: AskMessage, cache: dict | None = None) -> dict:
    profile = row.resolved_profile_snapshot or {}
    content, sources = row.content, row.sources or []
    tracking = bool(profile.get("decision_tracking"))
    if tracking:
        session = object_session(row)
        if session is None:
            raise LookupError("decision thread is detached")
        checked = cache if cache is not None else {}
        sources = [
            _decision_source(session, row, index, checked)
            or {"target": "transcript", "unavailable": True, "decision": {"status": "unavailable"}}
            for index in range(1, len(sources) + 1)
        ]
        if any(item.get("unavailable") for item in sources):
            content = _STALE_TIMELINE
            for source in sources:
                source["decision"] = dict(source["decision"])
                source["decision"].pop("possible_conflict", None)
    return {
        "id": row.id,
        "role": row.role,
        "content": content,
        "sources": sources,
        "decision_tracking": tracking,
        "provider": row.provider,
        "model": row.model,
        "usage": row.usage or {},
        "estimated_cost_usd": row.estimated_cost_usd or 0,
        "fallback": profile.get("fallback"),
        "skill_key": row.skill_key,
        "skill_snapshot": row.skill_snapshot,
    }


def _scope_for_display(value: dict | None) -> dict:
    try:
        return qa.normalize_library_scope(value or {})
    except ValueError:
        return value or {}


def thread_to_dict(row: AskThread) -> dict:
    cache: dict = {}
    messages = [_message(message, cache) for message in row.messages]
    return {
        "thread_id": row.id,
        "file_id": row.file_id,
        "title": row.title,
        "retrieval_scope": _scope_for_display(row.retrieval_scope),
        "messages": messages,
        "decision_tracking": bool(messages and messages[-1]["decision_tracking"]),
    }


def _exact_surface(file_id: str | None):
    """Match only the library or recording surface requested by the caller."""
    if file_id is None:
        return AskThread.file_id.is_(None)
    return AskThread.file_id == file_id


def _thread_query(thread_id: str, file_id: str | None, *, for_update: bool = False):
    query = select(AskThread).where(AskThread.id == thread_id, _exact_surface(file_id))
    return query.with_for_update() if for_update else query


def _thread_for_surface(
    session: Session,
    thread_id: str,
    file_id: str | None,
    *,
    for_update: bool = False,
) -> AskThread:
    thread = session.scalar(_thread_query(thread_id, file_id, for_update=for_update))
    if thread is None:
        raise LookupError("thread not found")
    return thread


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _serialize_saved_note_lifecycle(session: Session) -> None:
    # SQLite foreign keys are deliberately off in existing deployments. Take the
    # writer reservation before reading so answer promotion and thread deletion
    # cannot both commit around a stale ask_message_id.
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))


def _request_active(thread: AskThread, *, now: datetime | None = None) -> bool:
    if not thread.request_token or thread.request_lease_until is None:
        return False
    lease = thread.request_lease_until
    if lease.tzinfo is None:
        lease = lease.replace(tzinfo=UTC)
    return lease > (now or datetime.now(UTC))


def _claim_thread_request(session: Session, thread: AskThread) -> str:
    token = uuid4().hex
    now = datetime.now(UTC)
    claimed = session.execute(
        update(AskThread)
        .where(
            AskThread.id == thread.id,
            or_(
                AskThread.request_token.is_(None),
                AskThread.request_lease_until.is_(None),
                AskThread.request_lease_until <= now,
            ),
        )
        .values(
            request_token=token,
            request_lease_until=now + _ASK_REQUEST_LEASE,
            request_owner=provider_dispatch_owner(),
        )
        .execution_options(synchronize_session=False)
    ).rowcount
    if claimed != 1:
        raise ValueError("this conversation is already answering a question")
    session.refresh(thread)
    return token


def _release_thread_request(
    thread_id: str,
    token: str,
    *,
    delete_if_empty: bool = False,
) -> None:
    """Release one owned claim, atomically deleting a failed temporary thread."""
    with session_scope() as session:
        _serialize_saved_note_lifecycle(session)
        thread = session.scalar(
            select(AskThread)
            .where(AskThread.id == thread_id, AskThread.request_token == token)
            .with_for_update()
        )
        if thread is None:
            return
        empty = not session.scalar(
            select(exists().where(AskMessage.thread_id == thread_id))
        )
        if delete_if_empty and empty:
            session.delete(thread)
            return
        thread.request_token = None
        thread.request_lease_until = None
        thread.request_owner = None


def _renew_thread_request(thread_id: str, token: str) -> None:
    """Extend only the still-live request claim immediately before provider egress."""
    now = datetime.now(UTC)
    with session_scope() as session:
        renewed = session.execute(
            update(AskThread)
            .where(
                AskThread.id == thread_id,
                AskThread.request_token == token,
                AskThread.request_lease_until.is_not(None),
                AskThread.request_lease_until > now,
            )
            .values(request_lease_until=now + _ASK_REQUEST_LEASE)
            .execution_options(synchronize_session=False)
        ).rowcount
        if renewed != 1:
            raise ValueError("conversation request lease changed before provider dispatch")


def recover_ask_request_claims(previous_owner: str | None) -> int:
    """Release only follow-up requests owned by the replaced daemon epoch."""
    if not previous_owner:
        return 0
    with session_scope() as session:
        return session.execute(
            update(AskThread)
            .where(
                AskThread.request_owner == previous_owner,
                AskThread.request_token.is_not(None),
            )
            .values(request_token=None, request_lease_until=None, request_owner=None)
            .execution_options(synchronize_session=False)
        ).rowcount


def list_threads(
    file_id: str | None,
    query: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """List Ask history for exactly one surface with aggregate thread metadata."""
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise ValueError("page must be a positive integer")
    if not isinstance(page_size, int) or isinstance(page_size, bool) or not 1 <= page_size <= 100:
        raise ValueError("page_size must be an integer between 1 and 100")
    if not isinstance(query, str):
        raise ValueError("query must be a string")

    message_stats = (
        select(
            AskMessage.thread_id.label("thread_id"),
            func.count(AskMessage.id).label("message_count"),
            func.sum(case((AskMessage.role == "user", 1), else_=0)).label("question_count"),
        )
        .group_by(AskMessage.thread_id)
        .subquery()
    )
    note_stats = (
        select(
            AskMessage.thread_id.label("thread_id"),
            func.count(UserNote.id).label("saved_note_count"),
        )
        .select_from(AskMessage)
        .join(UserNote, UserNote.ask_message_id == AskMessage.id)
        .group_by(AskMessage.thread_id)
        .subquery()
    )
    last_message = (
        select(AskMessage.content)
        .where(AskMessage.thread_id == AskThread.id)
        .order_by(AskMessage.id.desc())
        .limit(1)
        .scalar_subquery()
    )

    filters = [_exact_surface(file_id)]
    normalized_query = query.strip()
    if normalized_query:
        pattern = f"%{_escape_like(normalized_query)}%"
        filters.append(
            AskThread.title.ilike(pattern, escape="\\")
            | exists().where(
                AskMessage.thread_id == AskThread.id,
                AskMessage.content.ilike(pattern, escape="\\"),
            )
        )

    with session_scope() as session:
        total = int(
            session.scalar(select(func.count(AskThread.id)).select_from(AskThread).where(*filters))
            or 0
        )
        pages = max(1, (total + page_size - 1) // page_size)
        effective_page = min(page, pages)
        rows = session.execute(
            select(
                AskThread.id.label("thread_id"),
                AskThread.title,
                AskThread.file_id,
                AskThread.retrieval_scope,
                AskThread.created_at,
                AskThread.updated_at,
                func.coalesce(message_stats.c.message_count, 0).label("message_count"),
                func.coalesce(message_stats.c.question_count, 0).label("question_count"),
                func.substr(last_message, 1, _THREAD_PREVIEW_LENGTH).label("last_message_preview"),
                func.coalesce(note_stats.c.saved_note_count, 0).label("saved_note_count"),
            )
            .outerjoin(message_stats, message_stats.c.thread_id == AskThread.id)
            .outerjoin(note_stats, note_stats.c.thread_id == AskThread.id)
            .where(*filters)
            .order_by(AskThread.updated_at.desc(), AskThread.id.desc())
            .offset((effective_page - 1) * page_size)
            .limit(page_size)
        ).mappings()
        threads = [
            {
                "thread_id": row["thread_id"],
                "title": row["title"],
                "file_id": row["file_id"],
                "retrieval_scope": _scope_for_display(row["retrieval_scope"]),
                "created_at": _utc_iso(row["created_at"]),
                "updated_at": _utc_iso(row["updated_at"]),
                "message_count": int(row["message_count"]),
                "question_count": int(row["question_count"]),
                "last_message_preview": row["last_message_preview"],
                "saved_note_count": int(row["saved_note_count"]),
            }
            for row in rows
        ]
    return {
        "threads": threads,
        "total": total,
        "page": effective_page,
        "page_size": page_size,
        "pages": pages,
    }


def rename_thread(thread_id: str, title: str, file_id: str | None) -> dict:
    if not isinstance(title, str):
        raise ValueError("title must be a string")
    normalized_title = title.strip()
    if not 1 <= len(normalized_title) <= 200:
        raise ValueError("title must be between 1 and 200 characters")
    with session_scope() as session:
        thread = _thread_for_surface(session, thread_id, file_id, for_update=True)
        thread.title = normalized_title
        thread.updated_at = datetime.now(UTC)
        session.flush()
        return {
            "thread_id": thread.id,
            "title": thread.title,
            "file_id": thread.file_id,
            "updated_at": _utc_iso(thread.updated_at),
        }


def delete_thread(thread_id: str, file_id: str | None) -> dict:
    with session_scope() as session:
        _serialize_saved_note_lifecycle(session)
        thread = _thread_for_surface(session, thread_id, file_id, for_update=True)
        if _request_active(thread):
            raise ValueError("this conversation is currently answering a question")
        message_ids = select(AskMessage.id).where(AskMessage.thread_id == thread_id)
        deleted_message_count = int(
            session.scalar(
                select(func.count(AskMessage.id)).where(AskMessage.thread_id == thread_id)
            )
            or 0
        )
        detached_saved_note_count = int(
            session.scalar(
                select(func.count(UserNote.id)).where(UserNote.ask_message_id.in_(message_ids))
            )
            or 0
        )
        session.execute(
            update(UserNote)
            .where(UserNote.ask_message_id.in_(message_ids))
            .values(ask_message_id=None)
        )
        session.execute(delete(AskMessage).where(AskMessage.thread_id == thread_id))
        session.execute(delete(AskThread).where(AskThread.id == thread_id, _exact_surface(file_id)))
        return {
            "thread_id": thread_id,
            "deleted_message_count": deleted_message_count,
            "detached_saved_note_count": detached_saved_note_count,
        }


def ask_in_thread(
    query: str,
    *,
    file_id: str | None = None,
    thread_id: str | None = None,
    settings: Settings | None = None,
    display_query: str | None = None,
    instruction: str | None = None,
    skill_snapshot: dict | None = None,
    retrieval_scope: dict | None = None,
    decision_tracking: bool | None = None,
) -> dict:
    query = query.strip()
    if file_id is None and len(query) > qa.LIBRARY_QUESTION_CHARS:
        raise ValueError("Question too long. Use at most 4,000 characters.")
    if not query:
        raise ValueError("question must not be empty")
    settings = settings or get_settings()
    requested_scope = (
        qa.normalize_library_scope(retrieval_scope) if retrieval_scope is not None else None
    )
    if file_id is not None and requested_scope:
        raise ValueError("single-recording Ask cannot use a library scope")
    request_token: str | None = None
    request_thread_id: str | None = None
    created_request_thread = False
    with session_scope() as session:
        if file_id is not None and session.get(PlaudFile, file_id) is None:
            raise LookupError("recording not found")
        lock_cost_budget(session, file_id)
        thread = session.get(AskThread, thread_id) if thread_id else None
        if thread_id and thread is None:
            raise LookupError("thread not found")
        if thread is not None and thread.file_id != file_id:
            raise ValueError("thread scope does not match this Ask surface")
        stored_scope = (
            qa.normalize_library_scope(thread.retrieval_scope or {}) if thread is not None else {}
        )
        if thread is not None and requested_scope is not None and requested_scope != stored_scope:
            raise ValueError("thread retrieval scope cannot change during follow-up")
        effective_scope = stored_scope if thread is not None else (requested_scope or {})
        if (
            effective_scope.get("folder_id")
            and session.get(Folder, effective_scope["folder_id"]) is None
        ):
            raise ValueError("library Ask folder does not exist")
        if effective_scope.get("tag_id") and session.get(Tag, effective_scope["tag_id"]) is None:
            raise ValueError("library Ask tag does not exist")
        if (
            effective_scope.get("speaker_name")
            and session.scalar(
                select(Speaker.id).where(
                    Speaker.display_name.is_not(None),
                    func.lower(Speaker.display_name) == effective_scope["speaker_name"].lower(),
                )
            )
            is None
        ):
            raise ValueError("library Ask named speaker does not exist")
        if effective_scope.get("file_ids"):
            known = set(
                session.scalars(
                    select(PlaudFile.id).where(PlaudFile.id.in_(effective_scope["file_ids"]))
                )
            )
            if known != set(effective_scope["file_ids"]):
                raise ValueError("library Ask contains an unknown recording")
        if thread is None:
            thread = AskThread(
                id=str(uuid4()),
                file_id=file_id,
                title=(display_query or query)[:200],
                retrieval_scope=effective_scope,
            )
            session.add(thread)
            session.flush()
            created_request_thread = True
        request_thread_id = thread.id
        request_token = _claim_thread_request(session, thread)
        # Only user wording carries a topic across decision turns. Never forward
        # saved quotations or stale assistant claims to the next embed request.
        history = [{"role": row.role, "content": row.content} for row in thread.messages]
        if decision_tracking is None:
            decision_tracking = file_id is None and skill_snapshot is None and (
                bool(_DECISION_INTENT.search(query))
                or bool(thread.messages and (
                    thread.messages[-1].resolved_profile_snapshot or {}
                ).get("decision_tracking"))
            )

    answer_kwargs = {
        "settings": settings,
        "file_id": file_id,
        "history": history,
        "spent_cost_usd": 0.0,
        "instruction": instruction,
    }
    if decision_tracking:
        answer_kwargs["decision_tracking"] = True
    if effective_scope:
        answer_kwargs["retrieval_scope"] = effective_scope
    reservation_ids: list[str] = []
    try:
        with qa.provider_dispatch_guard(
            lambda: _renew_thread_request(request_thread_id, request_token)
        ) as dispatch_state:
            result = qa.answer(query, **answer_kwargs)
        reservation_ids = result.pop("_cost_reservation_ids", [])
        with session_scope() as session:
            lock_cost_budget(session, file_id)
            thread = session.get(AskThread, request_thread_id)
            if thread is None:
                raise LookupError("thread not found")
            if (
                thread.request_token != request_token or not _request_active(thread)
            ):
                raise ValueError("conversation request lease changed before the answer saved")
            qa.validate_evidence_fingerprints(
                session, dispatch_state["evidence_fingerprints"]
            )
            if decision_tracking:
                qa.check_ask_cancelled()
            thread.messages.extend(
                [
                    AskMessage(
                        role="user",
                        content=display_query or query,
                        sources=[],
                        skill_key=(skill_snapshot or {}).get("key"),
                        skill_snapshot=skill_snapshot,
                    ),
                    AskMessage(
                        role="assistant",
                        content=result["answer"],
                        sources=result.get("sources", []),
                        provider=(result.get("provenance") or {}).get("provider"),
                        model=(result.get("provenance") or {}).get("model"),
                        resolved_profile_snapshot=(result.get("provenance") or {}).get("profile"),
                        usage=result.get("usage", {}),
                        estimated_cost_usd=result.get("estimated_cost_usd", 0),
                        skill_key=(skill_snapshot or {}).get("key"),
                        skill_snapshot=skill_snapshot,
                    ),
                ]
            )
            thread.request_token = None
            thread.request_lease_until = None
            thread.request_owner = None
            thread.updated_at = datetime.now(UTC)
            session.flush()
            finalize_provider_cost_reservations(
                session,
                reservation_ids,
                status="completed",
                release=True,
            )
            return thread_to_dict(thread)
    except Exception as exc:
        if reservation_ids:
            with session_scope() as session:
                finalize_provider_cost_reservations(
                    session,
                    reservation_ids,
                    status="failed",
                )
        if decision_tracking and isinstance(exc, qa.AskEvidenceChanged):
            raise ValueError("Decision source could not be verified. Ask again to refresh.") from exc
        raise
    finally:
        if request_thread_id and request_token:
            _release_thread_request(
                request_thread_id,
                request_token,
                delete_if_empty=created_request_thread,
            )


def get_thread(thread_id: str, *, file_id: str | None = None) -> dict:
    with session_scope() as session:
        thread = _thread_for_surface(session, thread_id, file_id)
        return thread_to_dict(thread)


def save_answer_as_note(message_id: int, title: str | None = None) -> dict:
    with session_scope() as session:
        _serialize_saved_note_lifecycle(session)
        message = session.get(AskMessage, message_id)
        if message is None or message.role != "assistant":
            raise LookupError("assistant answer not found")
        existing = session.scalar(select(UserNote).where(UserNote.ask_message_id == message_id))
        if existing is not None:
            from .worker.knowledge_index import sync_user_note_document

            sync_user_note_document(session, existing)
            return note_to_dict(existing)
        content = message.content
        sources = message.sources or []
        tracking = (message.resolved_profile_snapshot or {}).get("decision_tracking")
        if tracking:
            sources = _message(message)["sources"]
            if not sources or any(source.get("unavailable") for source in sources):
                raise EditableNoteContentError(_STALE_TIMELINE)
            # Preserve literal transcript text in Markdown, including untrusted links.
            paragraphs = [content]
            for index, source in enumerate(sources, 1):
                event = source["decision"]
                excerpt = event["quote"].replace("\n", "\n    ")
                if event.get("unlinked"):
                    paragraphs.append("**Project unknown.** This excerpt may refer to a different project.")
                if source.get("context_url"):
                    context = event["context_quote"].replace("\n", "\n    ")
                    paragraphs.append(f"[Context]({source['context_url']})\n\n    {context}")
                paragraphs.append(
                    f"**{index}** {source.get('recorded_at') or '—'} · {event['status']} "
                    f"· [{source['start']}s]({source['url']})\n\n    {excerpt}"
                )
            content = "\n\n".join(paragraphs)
        require_editable_note_content(content)
        thread = message.thread
        previous_question = next(
            (
                row.content
                for row in reversed(thread.messages)
                if row.id < message.id and row.role == "user"
            ),
            thread.title,
        )
        source_file_ids = {item.get("file_id") for item in sources if item.get("file_id")}
        file_id = thread.file_id or (
            next(iter(source_file_ids)) if len(source_file_ids) == 1 else None
        )
        citations = []
        for item in sources:
            citations.append(
                {
                    key: item.get(key)
                    for key in (
                        "file_id",
                        "filename",
                        "start",
                        "end",
                        "speaker",
                        "text",
                        "target",
                        "artifact_id",
                        "artifact_title",
                        "artifact_version",
                        "url",
                        "label",
                    )
                }
            )
        note = UserNote(
            file_id=file_id,
            title=(title or previous_question or "Ask answer").strip()[:200],
            content_md=content,
            source_type="ask",
            ask_message_id=message.id,
            citations=citations,
        )
        session.add(note)
        session.flush()
        from .worker.knowledge_index import sync_user_note_document

        sync_user_note_document(session, note)
        return note_to_dict(note)


def note_to_dict(row: UserNote) -> dict:
    return {
        "id": row.id,
        "file_id": row.file_id,
        "title": row.title,
        "content_md": row.content_md,
        "source_type": row.source_type,
        "ask_message_id": row.ask_message_id,
        "source_summary_id": row.source_summary_id,
        "source_summary_snapshot": row.source_summary_snapshot,
        "citations": row.citations or [],
        "version": row.version,
    }
