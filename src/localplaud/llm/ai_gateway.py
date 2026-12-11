"""Text provider for a central OpenAI-compatible gateway with model aliases."""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from ..config import CodexQuotaConfig
from .base import (
    LLMContentFiltered,
    LLMError,
    LLMInputTooLarge,
    LLMOutputInvalid,
    LLMQuotaExhausted,
    LLMStreamInterrupted,
    LLMTimeout,
    LLMTransientError,
    LLMUnavailable,
    note_provider_failure,
    note_provider_retry,
)
from .codex_quota import CodexQuotaReader
from .openai_llm import OpenAILLM

if TYPE_CHECKING:
    from ..config import AiGatewayLlmConfig

log = logging.getLogger(__name__)

_CONTEXT_MARKERS = (
    "context window",
    "input too large",
    "maximum context length",
    "prompt too long",
    "too many tokens",
)


class AiGatewayLLM(OpenAILLM):
    """Request a semantic alias; the gateway decides which model answers."""

    name = "ai-gateway"

    def __init__(self, cfg: AiGatewayLlmConfig) -> None:
        super().__init__(cfg)  # type: ignore[arg-type]
        self._reserve_lock = threading.Lock()
        self._reserve_checked_at: float | None = None

    @property
    def summary_chunk_chars(self) -> int:
        return self.cfg.summary_chunk_chars

    def available(self) -> bool:
        return bool(self.cfg.api_key and self.cfg.base_url)

    def _client(self, openai_class):
        return openai_class(
            api_key=self.cfg.api_key,
            base_url=self.cfg.base_url,
            timeout=float(self.cfg.timeout_seconds),
            max_retries=0,
        )

    def _call_time_limit(self) -> int | None:
        return self.cfg.timeout_seconds

    def _quota_reader(self) -> CodexQuotaReader:
        return CodexQuotaReader(
            CodexQuotaConfig(
                executable=self.cfg.quota_executable,
                codex_home=self.cfg.quota_codex_home,
                quota_reserve_percent=self.cfg.quota_reserve_percent,
                quota_call_headroom_percent=self.cfg.quota_call_headroom_percent,
                quota_check_timeout_seconds=self.cfg.quota_check_timeout_seconds,
            ),
            expected_account_id=self.cfg.quota_account_id,
        )

    _RESERVE_REUSE_SECONDS = 10.0

    def _ensure_reserve_cached(self) -> None:
        if not self.cfg.quota_guard:
            return
        with self._reserve_lock:
            checked = self._reserve_checked_at
            if checked is not None and time.monotonic() - checked < self._RESERVE_REUSE_SECONDS:
                return
            self._reserve_checked_at = None
            self._quota_reader()._ensure_quota_reserve()
            self._reserve_checked_at = time.monotonic()

    def health(self) -> tuple[bool, str]:
        if not self.available():
            return False, "gateway base URL or client key is not configured"
        if not self.cfg.quota_guard:
            return True, f"gateway alias {self.cfg.model}; subscription reserve guard is off"
        try:
            remaining = self._quota_reader()._ensure_quota_reserve()
        except (LLMUnavailable, LLMQuotaExhausted) as exc:
            return False, str(exc)
        return True, (
            f"gateway alias {self.cfg.model}; {remaining}% of the subscription window "
            f"remains; {self.cfg.quota_reserve_percent}% is protected"
        )

    def complete(
        self,
        prompt: str,
        system: str | None = None,
        temperature: float = 0.3,
        max_tokens: int = 2048,
        json_schema: dict | None = None,
    ) -> str:
        if not self.available():
            raise LLMUnavailable("AI gateway: base URL or client key is not configured")
        try:
            import openai
        except ImportError as exc:
            raise LLMUnavailable("AI gateway: the 'openai' package is not installed") from exc
        attempts = self.cfg.retry_attempts
        stream = True
        failure: _Failure | None = None
        for attempt in range(1, attempts + 1):
            # Fail closed before spending the shared subscription. A reading this
            # fresh is reused so overlapping calls do not each start a Codex process;
            # a failed or exhausted reading is never cached.
            self._ensure_reserve_cached()
            _GATE.wait()
            slots = None
            if failure is not None:
                # A process-wide cap keeps parallel chunks that all failed together
                # from retrying together into the same overloaded upstream. The wait
                # for a slot is bounded: past it the stage scheduler owns the retry.
                slots = _retry_slots(self.cfg.retry_concurrency)
                if not slots.acquire(blocking=False):
                    log.info("AI gateway retry is queued behind another retry")
                    if not slots.acquire(timeout=self.cfg.retry_queue_seconds):
                        log.warning(
                            "AI gateway retry waited %.0fs for a slot; leaving it to the"
                            " stage retry",
                            self.cfg.retry_queue_seconds,
                        )
                        # The retry was never sent, so it is not counted as one.
                        note_provider_failure(
                            f"{failure.error}; retry not sent after waiting"
                            f" {self.cfg.retry_queue_seconds:.0f}s for a retry slot"
                        )
                        raise failure.error from failure.cause
            try:
                if slots is not None:
                    # Inside the try, so an interrupt while paused still frees the slot.
                    _GATE.wait()
                    # Counted only now, as the retry actually goes out.
                    note_provider_retry(str(failure.error))
                return self._complete_once(
                    prompt, system, temperature, max_tokens, json_schema, stream
                )
            except Exception as exc:  # noqa: BLE001 - classified below
                failure = _classify(exc, openai, self.cfg.timeout_seconds)
                if failure is None:
                    raise
                failure.cause = exc
                note_provider_failure(str(failure.error))
                delay = self._retry_delay(attempt, failure)
                if delay is None:
                    raise failure.error from exc
                # Before the gateway commits a 200, it can retry and rotate upstream
                # credentials itself; a broken stream has already passed that point.
                # The last attempt therefore asks for one buffered reply instead.
                if failure.midstream and attempt + 1 == attempts:
                    stream = False
                log.warning(
                    "AI gateway attempt %s/%s failed (%s); retrying in %.1fs%s",
                    attempt,
                    attempts,
                    failure.error,
                    delay,
                    "" if stream else " without streaming",
                )
                _GATE.trip(delay)
            finally:
                if slots is not None:
                    slots.release()
        raise AssertionError("unreachable")  # pragma: no cover

    def _complete_once(self, prompt, system, temperature, max_tokens, json_schema, stream):
        return super().complete(
            prompt,
            system=system,
            temperature=temperature,
            max_tokens=max_tokens,
            json_schema=json_schema,
            stream=stream,
        )

    def _retry_delay(self, attempt: int, failure: _Failure) -> float | None:
        """Return the wait before the next attempt, or ``None`` to fail now."""
        if not failure.retryable or attempt >= self.cfg.retry_attempts:
            return None
        cap = float(self.cfg.retry_max_seconds)
        if failure.retry_after is not None:
            # The gateway's own Retry-After is honoured, but a long wait belongs to
            # the stage scheduler's backoff, not to a blocked processing claim.
            return failure.retry_after if failure.retry_after <= cap else None
        ceiling = min(cap, self.cfg.retry_base_seconds * 2 ** (attempt - 1))
        return ceiling / 2 + random.uniform(0, ceiling / 2)


class _Failure:
    """One classified gateway failure."""

    def __init__(self, error: LLMError, *, retryable: bool, midstream=False, retry_after=None):
        self.error = error
        self.retryable = retryable
        self.midstream = midstream
        self.retry_after = retry_after
        # The provider exception this failure was classified from, for chaining.
        self.cause: BaseException | None = None


# Upstream codes for a request that sending again cannot fix. Any other stream
# error, including an unknown code, stays temporary as it was before retries.
_PERMANENT_CODES = frozenset(
    {
        "content_filter",
        "content_policy_violation",
        "context_length_exceeded",
        "invalid_api_key",
        "invalid_prompt",
        "invalid_request_error",
        "model_not_found",
        "unsupported_parameter",
        "unsupported_value",
    }
)
_CONTENT_CODES = frozenset({"content_filter", "content_policy_violation", "invalid_prompt"})


def _retry_after_seconds(response) -> float | None:
    if response is None:
        return None
    value = (getattr(response, "headers", None) or {}).get("retry-after")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, seconds)


def _upstream_label(code, error_type) -> str:
    label = code or error_type
    return f": upstream {str(label)[:80]}" if label else ""


def _classify_event(exc, code, error_type, what: str) -> _Failure:
    """Classify an error the upstream reported inside an already-open reply.

    A ``retry-after`` inside such an event comes from the upstream credential
    that answered, not from the gateway. The gateway rotates credentials, so its
    next attempt is usually served at once; the minutes that credential asks for
    are deliberately not imposed on the retry here.
    """
    text = str(exc).lower()
    label = _upstream_label(code, error_type)
    if code == "context_length_exceeded" or any(marker in text for marker in _CONTEXT_MARKERS):
        return _Failure(
            LLMInputTooLarge("AI gateway input exceeded the model context"), retryable=False
        )
    if code in _CONTENT_CODES:
        return _Failure(
            LLMContentFiltered(f"AI gateway refused the content{label}"), retryable=False
        )
    if code in _PERMANENT_CODES or error_type == "invalid_request_error":
        return _Failure(
            LLMError(f"AI gateway rejected the request{label} (not retryable)"), retryable=False
        )
    return _Failure(
        LLMTransientError(f"AI gateway {what}{label} (retryable)"),
        retryable=True,
        midstream=True,
    )


def _classify(exc: Exception, openai, timeout_seconds: int) -> _Failure | None:
    """Map one attempt's failure to the stage error contract and a retry policy.

    ``None`` means the exception is already a stage error that must propagate
    unchanged (for example a whole-call timeout, which the correction stage
    answers by splitting the request).
    """
    if isinstance(exc, LLMTimeout):
        return None
    if isinstance(exc, (openai.APITimeoutError, httpx.TimeoutException)):
        # A stalled stream surfaces as a raw httpx error. Timeouts are usually the
        # request's size, so the stage splits instead of resending the same call.
        return _Failure(
            LLMTimeout(f"AI gateway timed out after {timeout_seconds}s"), retryable=False
        )
    if isinstance(exc, LLMStreamInterrupted):
        return _Failure(
            # Covers a broken stream and a buffered reply that was not a response.
            LLMStreamInterrupted("AI gateway reply ended before completion (retryable)"),
            retryable=True,
            midstream=True,
        )
    if isinstance(exc, (openai.APIConnectionError, httpx.TransportError)):
        return _Failure(
            LLMTransientError("AI gateway connection failed (retryable)"),
            retryable=True,
            midstream=True,
        )
    if isinstance(exc, openai.AuthenticationError):
        return _Failure(LLMUnavailable("AI gateway rejected the client key"), retryable=False)
    if isinstance(exc, openai.RateLimitError):
        return _Failure(
            LLMQuotaExhausted(
                f"AI gateway reported a usage limit{_upstream_label(exc.code, exc.type)}"
                " (retryable)"
            ),
            retryable=True,
            retry_after=_retry_after_seconds(exc.response),
        )
    if isinstance(exc, openai.APIStatusError):
        label = _upstream_label(exc.code, exc.type)
        if exc.status_code >= 500:
            return _Failure(
                LLMTransientError(f"AI gateway failed with HTTP {exc.status_code}{label} (retryable)"),
                retryable=True,
                retry_after=_retry_after_seconds(exc.response),
            )
        if exc.code == "context_length_exceeded" or any(
            marker in str(exc).lower() for marker in _CONTEXT_MARKERS
        ):
            return _Failure(
                LLMInputTooLarge("AI gateway input exceeded the model context"), retryable=False
            )
        return _Failure(
            LLMError(
                f"AI gateway rejected the request with HTTP {exc.status_code}{label}"
                " (not retryable)"
            ),
            retryable=False,
        )
    if isinstance(exc, openai.APIError):
        # An error event inside the stream carries no HTTP status.
        return _classify_event(exc, exc.code, exc.type, "stream failed")
    if isinstance(exc, LLMError) and not isinstance(exc, LLMOutputInvalid):
        code = getattr(exc, "code", None)
        error_type = getattr(exc, "error_type", None)
        if code is not None or error_type is not None:
            return _classify_event(exc, code, error_type, "reported an upstream error")
    return None


class _RetryGate:
    """Process-wide pause after a transient gateway failure.

    Every call waits out the latest backoff before sending, so a burst of
    parallel chunk requests backs off together instead of hammering an
    overloaded upstream with new first attempts while others retry.
    """

    def __init__(self, clock=time.monotonic, sleep=time.sleep) -> None:
        self._lock = threading.Lock()
        self._until = 0.0
        self._clock = clock
        self._sleep = sleep

    def trip(self, delay: float) -> None:
        with self._lock:
            self._until = max(self._until, self._clock() + delay)

    def wait(self) -> None:
        while True:
            with self._lock:
                remaining = self._until - self._clock()
            if remaining <= 0:
                return
            self._sleep(remaining)


_GATE = _RetryGate()
_RETRY_SLOTS: dict[int, threading.BoundedSemaphore] = {}
_RETRY_SLOTS_LOCK = threading.Lock()


def _retry_slots(limit: int) -> threading.BoundedSemaphore:
    with _RETRY_SLOTS_LOCK:
        slots = _RETRY_SLOTS.get(limit)
        if slots is None:
            slots = _RETRY_SLOTS[limit] = threading.BoundedSemaphore(limit)
        return slots


_POLICY_CACHE: dict[str, tuple[float, dict]] = {}


def alias_policy(path: str | None) -> dict:
    """Return the gateway's alias policy as ``{"revision", "aliases"}``.

    An unreadable policy yields null fields. That never blocks a call, but a
    snapshot recorded without a known alias target is not reused later.
    """
    empty = {"revision": None, "aliases": {}}
    if not path:
        return empty
    file = Path(path).expanduser()
    try:
        mtime = file.stat().st_mtime
        cached = _POLICY_CACHE.get(str(file))
        if cached is not None and cached[0] == mtime:
            return cached[1]
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("AI gateway alias policy is unreadable: %s", file)
        return empty
    aliases = raw.get("aliases") if isinstance(raw, dict) else None
    policy = {
        "revision": raw.get("revision") if isinstance(raw, dict) else None,
        "aliases": {str(key): str(value) for key, value in (aliases or {}).items() if value}
        if isinstance(aliases, dict)
        else {},
    }
    _POLICY_CACHE[str(file)] = (mtime, policy)
    return policy
