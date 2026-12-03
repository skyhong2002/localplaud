"""Processing-claim identity shared by daemon and worker code."""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ._process_identity import local_process_scope, process_birth, process_has_exited

if TYPE_CHECKING:
    from ..db.models import PlaudFile

_DAEMON_TOKEN_PREFIX = "daemon"
_PROCESSING_OWNER: ContextVar[str | None] = ContextVar("processing_owner", default=None)


@dataclass(frozen=True)
class ProcessingClaim:
    file_id: str
    token: str


_PROCESSING_CLAIM: ContextVar[ProcessingClaim | None] = ContextVar(
    "processing_claim", default=None
)


@contextmanager
def processing_owner(owner: str | None) -> Iterator[None]:
    """Apply a daemon owner to claims created in the current execution context."""
    token = _PROCESSING_OWNER.set(owner)
    try:
        yield
    finally:
        _PROCESSING_OWNER.reset(token)


def current_processing_owner() -> str | None:
    return _PROCESSING_OWNER.get()


@contextmanager
def processing_claim(file_id: str, claim_token: str) -> Iterator[None]:
    """Fence writes in this execution context to one durable recording lease."""
    token = _PROCESSING_CLAIM.set(ProcessingClaim(file_id=file_id, token=claim_token))
    try:
        yield
    finally:
        _PROCESSING_CLAIM.reset(token)


def current_processing_claim() -> ProcessingClaim | None:
    return _PROCESSING_CLAIM.get()


def new_processing_token() -> str:
    owner = current_processing_owner()
    random_token = uuid.uuid4().hex
    if owner is None:
        return random_token
    return f"{_DAEMON_TOKEN_PREFIX}:{owner}:{random_token}"


def daemon_token_pattern(owner: str) -> str:
    return f"{_DAEMON_TOKEN_PREFIX}:{owner}:%"


def _standalone_token_digest(token: str | None) -> str | None:
    if not isinstance(token, str) or len(token) != 32:
        return None
    try:
        parsed = uuid.UUID(hex=token)
    except ValueError:
        return None
    if parsed.hex != token or parsed.version != 4:
        return None
    return hashlib.sha256(token.encode()).hexdigest()


def standalone_retry_owner(token: str) -> dict | None:
    """Identify the local process taking a standalone transcription retry claim."""
    digest = _standalone_token_digest(token)
    if digest is None:
        return None
    pid = os.getpid()
    scope = local_process_scope(pid)
    birth = process_birth(pid) if scope is not None else None
    if birth is None:
        return None
    return {"version": 1, "token_sha256": digest, "scope": scope, "pid": pid, "birth": birth}


def standalone_retry_owner_status(recording: PlaudFile) -> Literal["dead", "live", "unknown"]:
    """Read whether the exact standalone owner can still execute this claim."""
    retry = recording.transcription_retry
    owner = retry.get("standalone_owner") if isinstance(retry, dict) else None
    digest = _standalone_token_digest(recording.processing_token)
    if (
        digest is None
        or not isinstance(owner, dict)
        or type(owner.get("version")) is not int
        or owner["version"] != 1
        or owner.get("token_sha256") != digest
    ):
        return "unknown"
    pid, birth = owner.get("pid"), owner.get("birth")
    if type(pid) is not int or not 0 < pid < 2**31 or type(birth) is not int or birth <= 0:
        return "unknown"
    local_scope = local_process_scope(os.getpid())
    if local_scope is None or owner.get("scope") != local_scope:
        return "unknown"
    actual_birth = process_birth(pid)
    if actual_birth is not None:
        return "live" if actual_birth == birth else "dead"
    return "dead" if process_has_exited(pid) else "unknown"
