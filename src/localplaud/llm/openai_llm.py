"""OpenAI (and OpenAI-compatible) LLM provider."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from ..config import get_settings
from ..openai_budget import (
    OpenAIBudgetBlocked,
    assert_openai_free_pool,
    is_real_openai_base_url,
)
from .base import (
    LLMContentFiltered,
    LLMError,
    LLMOutputTruncated,
    LLMStreamInterrupted,
    LLMTimeout,
    LLMUnavailable,
    note_resolved_model,
)

if TYPE_CHECKING:
    from ..config import OpenAILlmConfig

log = logging.getLogger(__name__)


class OpenAILLM:
    """Chat completions via the OpenAI SDK. ``base_url`` lets this point at
    any OpenAI-compatible server."""

    name = "openai"
    # Each call builds its own client, so independent calls may overlap.
    supports_parallel_calls = True
    # Hosted OpenAI-compatible models take a whole meeting transcript in one
    # request; pipeline.note_single_pass_chars may lower this, never raise it.
    single_pass_chars = 120_000

    def __init__(self, cfg: OpenAILlmConfig) -> None:
        self.cfg = cfg

    @property
    def model(self) -> str | None:
        return self.cfg.model

    @property
    def polish_chunk_chars(self) -> int:
        return self.cfg.polish_chunk_chars

    def available(self) -> bool:
        """True if an API key and an explicit model are configured."""
        return bool(self.cfg.api_key and self.cfg.model)

    def _client(self, openai_class):
        return openai_class(api_key=self.cfg.api_key, base_url=self.cfg.base_url or None)

    def _call_time_limit(self) -> int | None:
        """Whole-call limit for streamed responses; the SDK bounds only idle reads."""
        return None

    def complete(
        self,
        prompt: str,
        system: str | None = None,
        temperature: float = 0.3,
        max_tokens: int = 2048,
        json_schema: dict | None = None,
        *,
        stream: bool = True,
    ) -> str:
        """``stream=False`` asks for one buffered Responses API reply instead."""
        if not self.cfg.api_key:
            raise LLMUnavailable("OpenAI LLM: no API key configured")
        if not self.cfg.model:
            raise LLMUnavailable("OpenAI LLM: no model configured; select one explicitly")
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise LLMUnavailable("OpenAI LLM: the 'openai' package is not installed") from exc

        if is_real_openai_base_url(self.cfg.base_url):
            try:
                assert_openai_free_pool(
                    get_settings(),
                    model=self.cfg.model,
                    projected_tokens=(len(prompt) + len(system or "")) // 3 + max_tokens,
                )
            except OpenAIBudgetBlocked as exc:
                raise LLMError(str(exc)) from exc

        client = self._client(OpenAI)
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        if self.cfg.api_mode == "responses":
            return self._complete_via_responses(
                client, messages, temperature, max_tokens, json_schema, stream=stream
            )

        request: dict[str, object] = {
            "model": self.cfg.model,
            "messages": messages,
        }
        if self.cfg.reasoning_effort is not None:
            request["reasoning_effort"] = self.cfg.reasoning_effort
            request["max_completion_tokens"] = max_tokens
        else:
            request["temperature"] = temperature
            request["max_tokens"] = max_tokens
        if json_schema is not None:
            request["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "localplaud_response",
                    "strict": True,
                    "schema": json_schema,
                },
            }
        resp = client.chat.completions.create(
            **request,
        )
        note_resolved_model(self.cfg.model, getattr(resp, "model", None))
        choice = resp.choices[0]
        if getattr(choice, "finish_reason", None) == "length":
            # Cut off at the token limit: report it as such, so callers that can
            # split the request do, instead of seeing malformed or partial output.
            raise LLMOutputTruncated("OpenAI LLM: response incomplete (finish_reason=length)")
        content = choice.message.content
        if content is None:
            raise LLMError("OpenAI LLM: empty completion")
        return content

    def _complete_via_responses(
        self,
        client,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        json_schema: dict | None,
        *,
        stream: bool = True,
    ) -> str:
        """Stream the Responses API and return the assembled output text.

        Streaming is not an optimization here: a high reasoning effort spends
        minutes before the first output token, and a reverse proxy in front of
        a hosted relay terminates a request that produces no bytes for that
        long. The typed event stream carries reasoning progress throughout, so
        the connection never goes silent.
        """
        request: dict[str, object] = {
            "model": self.cfg.model,
            "input": messages,
            "max_output_tokens": max_tokens,
            "stream": stream,
        }
        if self.cfg.reasoning_effort is not None:
            request["reasoning"] = {"effort": self.cfg.reasoning_effort}
        else:
            request["temperature"] = temperature
        if json_schema is not None:
            request["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "localplaud_response",
                    "strict": True,
                    "schema": json_schema,
                }
            }
        if not stream:
            return self._buffered_response(client.responses.create(**request))
        parts: list[str] = []
        incomplete: str | None = None
        completed = False
        limit = self._call_time_limit()
        started = time.monotonic()
        for event in client.responses.create(**request):
            if limit is not None and time.monotonic() - started > limit:
                raise LLMTimeout(f"{self.name} call exceeded {limit}s")
            kind = getattr(event, "type", "")
            if kind == "response.output_text.delta":
                parts.append(event.delta)
            elif kind == "response.completed":
                completed = True
                note_resolved_model(
                    self.cfg.model, getattr(getattr(event, "response", None), "model", None)
                )
            elif kind == "response.failed":
                error = getattr(event.response, "error", None)
                raise _event_error("response failed", error)
            elif kind in {"error", "response.error"}:
                raise _event_error("stream error", getattr(event, "error", None) or event)
            elif kind == "response.incomplete":
                reason = getattr(
                    getattr(event.response, "incomplete_details", None), "reason", None
                )
                incomplete = reason or "unknown reason"
        _raise_incomplete(incomplete)
        if not completed:
            raise LLMStreamInterrupted("OpenAI LLM: response stream ended before completion")
        content = "".join(parts)
        if not content.strip():
            raise LLMError("OpenAI LLM: empty completion")
        return content

    def _buffered_response(self, response) -> str:
        """Validate a non-streamed Responses API reply like its streamed form."""
        status = getattr(response, "status", None)
        error = getattr(response, "error", None)
        if status == "failed" or (error is not None and status != "completed"):
            raise _event_error("response failed", error)
        if status == "incomplete":
            reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
            _raise_incomplete(reason or "unknown reason")
        if status not in (None, "completed"):
            raise LLMError(f"OpenAI LLM: response not completed ({status})")
        note_resolved_model(self.cfg.model, getattr(response, "model", None))
        content = getattr(response, "output_text", None) or ""
        if not content.strip():
            if status is None:
                # Not a Responses object at all (for example a proxy's error page
                # with HTTP 200): nothing was generated, so this is transient.
                raise LLMStreamInterrupted("OpenAI LLM: buffered reply carried no response")
            raise LLMError("OpenAI LLM: empty completion")
        return content


def _event_error(what: str, error) -> LLMError:
    """Build the stage error for a provider-reported failure, keeping its code."""
    detail = getattr(error, "message", None)
    exc = LLMError(f"OpenAI LLM: {what}: {detail or 'unknown error'}")
    # Callers that front a gateway classify retryability from these fields.
    exc.code = getattr(error, "code", None)
    exc.error_type = getattr(error, "type", None)
    return exc


def _raise_incomplete(reason: str | None) -> None:
    if reason is None:
        return
    # Truncation here silently drops transcript, so it must not pass as a
    # usable completion.
    if reason == "content_filter":
        raise LLMContentFiltered("OpenAI LLM: response incomplete (content_filter)")
    if reason == "max_output_tokens":
        raise LLMOutputTruncated("OpenAI LLM: response incomplete (max_output_tokens)")
    raise LLMError(f"OpenAI LLM: response incomplete ({reason})")
