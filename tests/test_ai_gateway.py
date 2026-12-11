"""Central gateway text provider: aliases, provenance, reuse and subscription reserve."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import httpx
import openai
import pytest

from localplaud.config import AiGatewayLlmConfig, Settings
from localplaud.llm import ai_gateway
from localplaud.llm.ai_gateway import AiGatewayLLM, alias_policy
from localplaud.llm.base import (
    LLMContentFiltered,
    LLMError,
    LLMInputTooLarge,
    LLMQuotaExhausted,
    LLMStreamInterrupted,
    LLMTimeout,
    LLMTransientError,
    LLMUnavailable,
    build_llm,
    capture_provider_retries,
    capture_resolved_models,
    provider_retry_summary,
)
from localplaud.llm.codex_quota import CodexQuotaReader
from localplaud.providers.contracts import Capability, StageCapabilities
from localplaud.providers.resolver import resolve_profile
from localplaud.worker.pipeline import (
    _profile_stage_matches,
    _settings_for_stage,
    _validate_remote_returned_model,
)

SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}


class _FakeClock:
    """Monotonic clock whose sleeps advance time instantly and are recorded."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Retries never really sleep, and no backoff leaks between tests."""
    fake = _FakeClock()
    monkeypatch.setattr(ai_gateway, "_GATE", ai_gateway._RetryGate(fake.monotonic, fake.sleep))
    # A leaked slot must fail the test at hand, not stall every later retry test.
    monkeypatch.setattr(ai_gateway, "_RETRY_SLOTS", {})
    # Deterministic jitter: always the upper bound of the window.
    monkeypatch.setattr(ai_gateway.random, "uniform", lambda low, high: high)
    return fake


def _config(**updates) -> AiGatewayLlmConfig:
    return AiGatewayLlmConfig(api_key="client-key", base_url="http://gateway.test/v1", **updates)


def _fake_openai(monkeypatch, events=None, error=None, outcomes=None):
    """Fake the SDK. ``outcomes`` scripts one result per request, in order:
    an exception to raise, a list of stream events, a generator, or a buffered
    response object."""
    calls: list[dict] = []
    clients: list[dict] = []

    class Responses:
        def create(self, **kwargs):
            calls.append(kwargs)
            if outcomes is not None:
                outcome = outcomes[len(calls) - 1]
                if isinstance(outcome, BaseException):
                    raise outcome
                return iter(outcome) if isinstance(outcome, list) else outcome
            if error is not None:
                raise error
            return iter(events or [])

    def make_client(**kwargs):
        clients.append(kwargs)
        return SimpleNamespace(responses=Responses())

    # Keep the real exception classes so the adapter can classify failures.
    module = SimpleNamespace(**{name: getattr(openai, name) for name in dir(openai)})
    module.OpenAI = make_client
    monkeypatch.setitem(sys.modules, "openai", module)
    return calls, clients


def _quota(monkeypatch, remaining):
    reads: list[CodexQuotaReader] = []

    def read(self):
        reads.append(self)
        return remaining

    monkeypatch.setattr(CodexQuotaReader, "_remaining_quota_percent", read)
    return reads


def _completed(model):
    return SimpleNamespace(type="response.completed", response=SimpleNamespace(model=model))


def test_gateway_requests_alias_streams_without_sdk_retries_and_records_answering_model(
    monkeypatch,
):
    calls, clients = _fake_openai(
        monkeypatch,
        [
            SimpleNamespace(type="response.created"),
            SimpleNamespace(type="response.output_text.delta", delta='{"ok":true}'),
            _completed("upstream-model-a"),
        ],
    )
    reads = _quota(monkeypatch, 60)
    provider = build_llm(
        Settings(llm={"provider": "ai-gateway", "ai_gateway": _config().model_dump()}).llm
    )
    assert isinstance(provider, AiGatewayLLM)

    with capture_resolved_models() as resolved:
        assert provider.complete("text", system="rules", json_schema=SCHEMA) == '{"ok":true}'

    assert resolved == {"sky-quality": ["upstream-model-a"]}
    request = calls[0]
    assert request["model"] == "sky-quality"
    assert request["stream"] is True
    assert request["reasoning"] == {"effort": "high"}
    assert request["text"]["format"]["strict"] is True
    assert clients[0]["max_retries"] == 0
    assert clients[0]["timeout"] == 1800.0
    # The reserve is read from the Codex login that shares the subscription.
    assert reads[0].cfg.codex_home == "~/.codex"
    assert provider.polish_chunk_chars == 8_000
    assert provider.summary_chunk_chars == 32_000


def test_gateway_reserve_blocks_before_any_request(monkeypatch):
    calls, _clients = _fake_openai(monkeypatch, [_completed("m")])
    _quota(monkeypatch, 7)
    provider = AiGatewayLLM(_config())

    with pytest.raises(LLMQuotaExhausted, match="reserve protected"):
        provider.complete("text")
    assert calls == []
    healthy, detail = provider.health()
    assert not healthy and "reserve protected" in detail


def test_disabled_quota_guard_sends_without_reading_the_subscription(monkeypatch):
    calls, _clients = _fake_openai(
        monkeypatch, [SimpleNamespace(type="response.output_text.delta", delta="ok"), _completed("m")]
    )
    reads = _quota(monkeypatch, 0)
    provider = AiGatewayLLM(_config(quota_guard=False))

    assert provider.complete("text") == "ok"
    assert len(calls) == 1
    healthy, detail = provider.health()
    assert healthy and "guard is off" in detail
    assert reads == []


def test_quota_login_must_report_the_configured_account():
    reader = AiGatewayLLM(_config(quota_account_id="account-a"))._quota_reader()
    reader._check_quota_account({"accountId": "account-a"})
    with pytest.raises(LLMUnavailable, match="subscription account"):
        reader._check_quota_account({"accountId": "account-b"})


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (openai.APITimeoutError(request=httpx.Request("POST", "http://g")), LLMTimeout),
        (httpx.ReadTimeout("stalled"), LLMTimeout),
        (
            openai.APIError("stream broke", request=httpx.Request("POST", "http://g"), body=None),
            LLMTransientError,
        ),
        (
            openai.RateLimitError(
                "limit",
                response=httpx.Response(429, request=httpx.Request("POST", "http://g")),
                body=None,
            ),
            LLMQuotaExhausted,
        ),
    ],
)
def test_gateway_failures_use_the_stage_error_contract(monkeypatch, error, expected):
    _fake_openai(monkeypatch, error=error)
    _quota(monkeypatch, 60)
    with pytest.raises(expected):
        AiGatewayLLM(_config()).complete("text")


def test_gateway_stream_has_a_whole_call_limit(monkeypatch):
    _fake_openai(
        monkeypatch,
        [SimpleNamespace(type="response.output_text.delta", delta="x"), _completed("m")],
    )
    _quota(monkeypatch, 60)
    clock = iter([0.0, 31.0, 62.0])
    monkeypatch.setattr("localplaud.llm.openai_llm.time.monotonic", lambda: next(clock))
    with pytest.raises(LLMTimeout):
        AiGatewayLLM(_config(timeout_seconds=30)).complete("text")


def test_profile_projection_uses_alias_and_secret_reference(monkeypatch):
    monkeypatch.setenv("TEST_GATEWAY_KEY", "client-key")
    snapshot = {
        "stages": {
            "summarize": {
                "connection": "llm:ai-gateway",
                "provider_type": "ai-gateway",
                "model": "sky-quality",
                "secret_ref": "env:TEST_GATEWAY_KEY",
                "configuration": {"base_url": "http://gateway.test/v1", "timeout_seconds": 900},
                "options": {},
            }
        }
    }
    resolved = _settings_for_stage(Settings(), snapshot, "summarize").llm
    assert resolved.provider == "ai-gateway"
    assert resolved.ai_gateway.model == "sky-quality"
    assert resolved.ai_gateway.api_key == "client-key"
    assert resolved.ai_gateway.timeout_seconds == 900
    with pytest.raises(ValueError, match="supports only"):
        _settings_for_stage(
            Settings(), {"stages": {"embed": snapshot["stages"]["summarize"]}}, "embed"
        )


def _resolve(target, revision="r1"):
    catalog = {
        ("llm:ai-gateway", "sky-quality"): Capability(
            execution_target="cloud",
            data_egress=True,
            stages=(StageCapabilities(stage="summarize"),),
        )
    }
    details = {
        "llm:ai-gateway": {
            "provider_type": "ai-gateway",
            "execution_target": "cloud",
            "data_egress": True,
            "configuration": {"base_url": "http://gateway.test/v1"},
            "secret_ref": "env:K",
            "gateway_policy": {"revision": revision, "aliases": {"sky-quality": target}},
        }
    }
    layer = {"stages": {"summarize": {"connection": "llm:ai-gateway", "model": "sky-quality"}}}
    return resolve_profile([layer], catalog, details).to_dict()


def test_alias_remap_is_not_treated_as_the_same_selection():
    before = _resolve("model-a")
    assert before["stages"]["summarize"]["alias_resolution"] == {
        "revision": "r1",
        "model": "model-a",
    }
    assert "gateway_policy" not in before["stages"]["summarize"]
    # A policy revision that leaves this alias alone keeps artifacts reusable.
    assert _profile_stage_matches(before, _resolve("model-a", revision="r2"), "summarize")
    assert not _profile_stage_matches(before, _resolve("model-b", revision="r2"), "summarize")


def test_alias_policy_reads_revision_and_tolerates_missing_file(tmp_path):
    path = tmp_path / "model-policy.json"
    path.write_text(json.dumps({"revision": "r1", "aliases": {"sky-fast": "m"}}))
    assert alias_policy(str(path)) == {"revision": "r1", "aliases": {"sky-fast": "m"}}
    assert alias_policy(str(tmp_path / "missing.json")) == {"revision": None, "aliases": {}}
    assert alias_policy(None) == {"revision": None, "aliases": {}}
    ai_gateway._POLICY_CACHE.clear()


def test_unknown_alias_target_never_vouches_for_reuse():
    unknown = _resolve(None)
    assert unknown["stages"]["summarize"]["alias_resolution"]["model"] is None
    assert not _profile_stage_matches(unknown, _resolve(None), "summarize")
    assert not _profile_stage_matches(unknown, _resolve("model-a"), "summarize")


def test_remote_workers_still_attest_the_exact_requested_model():
    snapshot = {"stages": {"summarize": {"model": "sky-quality"}}}
    with pytest.raises(ValueError, match="different model"):
        _validate_remote_returned_model(
            {"model": "model-a", "requested_model": "sky-quality"}, snapshot, "summarize"
        )


def test_reserve_uses_the_tighter_reported_window():
    result = {"rateLimits": {"primary": {"usedPercent": 40}, "secondary": {"usedPercent": 95}}}
    assert CodexQuotaReader._remaining_from_rate_limit_result(result) == 5
    result["rateLimits"]["secondary"] = None
    assert CodexQuotaReader._remaining_from_rate_limit_result(result) == 60


def test_fresh_quota_reading_is_shared_by_overlapping_calls_but_failures_never_are(monkeypatch):
    import threading

    calls, _clients = _fake_openai(
        monkeypatch,
        [SimpleNamespace(type="response.output_text.delta", delta='{"ok":true}'), _completed("m")],
    )
    remaining = {"value": 60}
    reads: list[int] = []

    def read(self):
        reads.append(remaining["value"])
        return remaining["value"]

    monkeypatch.setattr(CodexQuotaReader, "_remaining_quota_percent", read)
    provider = AiGatewayLLM(_config())
    assert provider.supports_parallel_calls is True

    threads = [threading.Thread(target=provider.complete, args=("text",)) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(calls) == 6 and len(reads) == 1

    # A reading older than the reuse window is taken again, and an exhausted
    # subscription blocks the very next call instead of being remembered as fine.
    monkeypatch.setattr(AiGatewayLLM, "_RESERVE_REUSE_SECONDS", 0.0)
    remaining["value"] = 7
    with pytest.raises(LLMQuotaExhausted, match="reserve protected"):
        provider.complete("text")
    assert len(calls) == 6
    monkeypatch.setattr(AiGatewayLLM, "_RESERVE_REUSE_SECONDS", 10.0)
    with pytest.raises(LLMQuotaExhausted, match="reserve protected"):
        provider.complete("text")
    assert len(calls) == 6


_REQUEST = httpx.Request("POST", "http://gateway.test/v1/responses")


def _overloaded():
    """The in-stream error the gateway forwards after it has committed a 200."""
    return openai.APIError(
        "Our servers are currently overloaded. Please try again later.",
        request=_REQUEST,
        body={
            "message": "Our servers are currently overloaded. Please try again later.",
            "type": "service_unavailable_error",
            "code": "server_is_overloaded",
            "headers": {"retry-after": "354"},
        },
    )


def _broken_stream(error):
    def stream():
        yield SimpleNamespace(type="response.created")
        yield SimpleNamespace(type="response.output_text.delta", delta='{"ok":')
        raise error

    return stream()


def _ok(text='{"ok":true}', model="upstream-model"):
    return [SimpleNamespace(type="response.output_text.delta", delta=text), _completed(model)]


def _status(cls, status, *, headers=None, body=None):
    # The SDK's own message format: the body is part of str(error).
    return cls(
        f"Error code: {status} - {body}",
        response=httpx.Response(status, headers=headers or {}, request=_REQUEST),
        body=body,
    )


def _provider(**updates):
    return AiGatewayLLM(_config(quota_guard=False, **updates))


def test_mid_stream_overload_is_retried_and_recorded(monkeypatch, clock):
    calls, _ = _fake_openai(monkeypatch, outcomes=[_broken_stream(_overloaded()), _ok()])

    with capture_provider_retries() as record:
        assert _provider().complete("text", json_schema=SCHEMA) == '{"ok":true}'

    # The partial output of the broken stream is discarded, not concatenated.
    assert len(calls) == 2
    assert [call["stream"] for call in calls] == [True, True]
    assert clock.sleeps == [4.0]
    summary = provider_retry_summary(record)
    assert summary["retries"] == 1
    assert "server_is_overloaded" in summary["last_error"]
    assert "(retryable)" in summary["last_error"]


def test_last_attempt_after_broken_streams_asks_for_a_buffered_reply(monkeypatch, clock):
    buffered = SimpleNamespace(status="completed", output_text='{"ok":true}', model="m-buffered")
    calls, _ = _fake_openai(
        monkeypatch,
        outcomes=[
            _broken_stream(_overloaded()),
            _broken_stream(openai.APIConnectionError(request=_REQUEST)),
            buffered,
        ],
    )

    with capture_resolved_models() as resolved:
        assert _provider().complete("text") == '{"ok":true}'

    assert [call["stream"] for call in calls] == [True, True, False]
    # Exponential backoff with jitter: base 4s, then 8s (upper bound here).
    assert clock.sleeps == [4.0, 8.0]
    assert resolved == {"sky-quality": ["m-buffered"]}


def test_stream_that_ends_without_completion_is_retried(monkeypatch):
    calls, _ = _fake_openai(
        monkeypatch,
        outcomes=[[SimpleNamespace(type="response.output_text.delta", delta="half")], _ok()],
    )
    assert _provider().complete("text") == '{"ok":true}'
    assert len(calls) == 2


def test_gateway_5xx_is_retried(monkeypatch, clock):
    calls, _ = _fake_openai(
        monkeypatch,
        outcomes=[_status(openai.InternalServerError, 502), _ok()],
    )
    assert _provider().complete("text") == '{"ok":true}'
    assert len(calls) == 2
    # The SSE stream never opened, so the retry still streams.
    assert calls[1]["stream"] is True


def test_rate_limit_honours_a_short_retry_after(monkeypatch, clock):
    calls, _ = _fake_openai(
        monkeypatch,
        outcomes=[_status(openai.RateLimitError, 429, headers={"retry-after": "2"}), _ok()],
    )
    assert _provider().complete("text") == '{"ok":true}'
    assert len(calls) == 2
    assert clock.sleeps == [2.0]


def test_rate_limit_with_a_long_retry_after_fails_now_as_retryable(monkeypatch, clock):
    from localplaud.providers.fallback import is_retryable_fallback_error

    calls, _ = _fake_openai(
        monkeypatch,
        outcomes=[_status(openai.RateLimitError, 429, headers={"retry-after": "600"})],
    )
    with capture_provider_retries() as record, pytest.raises(LLMQuotaExhausted) as raised:
        _provider().complete("text")
    # The stage scheduler's backoff owns a ten-minute wait, not a blocked call.
    assert len(calls) == 1
    assert clock.sleeps == []
    assert "(retryable)" in str(raised.value)
    assert is_retryable_fallback_error(raised.value)
    assert provider_retry_summary(record) == {"retries": 0, "last_error": str(raised.value)}


def test_exhausted_retries_fail_with_the_upstream_reason(monkeypatch, clock):
    calls, _ = _fake_openai(
        monkeypatch,
        # A buffered request fails with an HTTP status, as the SDK raises it.
        outcomes=[
            _broken_stream(_overloaded()),
            _broken_stream(_overloaded()),
            _status(
                openai.InternalServerError,
                503,
                body={"type": "service_unavailable_error", "code": "server_is_overloaded"},
            ),
        ],
    )
    with capture_provider_retries() as record, pytest.raises(LLMTransientError) as raised:
        _provider().complete("text")
    assert len(calls) == 3
    assert calls[2]["stream"] is False
    assert str(raised.value) == (
        "AI gateway failed with HTTP 503: upstream server_is_overloaded (retryable)"
    )
    summary = provider_retry_summary(record)
    assert summary["retries"] == 2
    assert summary["last_error"] == str(raised.value)


@pytest.mark.parametrize(
    ("error", "expected", "message"),
    [
        (
            _status(
                openai.BadRequestError,
                400,
                body={"type": "invalid_request_error", "code": "unsupported_parameter"},
            ),
            LLMError,
            "HTTP 400: upstream unsupported_parameter (not retryable)",
        ),
        (
            _status(openai.NotFoundError, 404, body={"code": "model_not_found"}),
            LLMError,
            "HTTP 404: upstream model_not_found (not retryable)",
        ),
        (
            _status(openai.AuthenticationError, 401),
            LLMUnavailable,
            "rejected the client key",
        ),
        (
            _status(
                openai.BadRequestError,
                400,
                body={"message": "maximum context length is 400000 tokens"},
            ),
            LLMInputTooLarge,
            "exceeded the model context",
        ),
        (
            openai.APIError(
                "refused",
                request=_REQUEST,
                body={"type": "invalid_request_error", "code": "content_policy_violation"},
            ),
            LLMContentFiltered,
            "refused the content: upstream content_policy_violation",
        ),
        (
            openai.APIError(
                "bad schema",
                request=_REQUEST,
                body={"type": "invalid_request_error", "code": "invalid_json_schema"},
            ),
            LLMError,
            "upstream invalid_json_schema (not retryable)",
        ),
        (
            openai.APITimeoutError(request=_REQUEST),
            LLMTimeout,
            "timed out",
        ),
    ],
)
def test_non_retryable_failures_are_sent_once(monkeypatch, clock, error, expected, message):
    calls, _ = _fake_openai(monkeypatch, outcomes=[error, _ok()])
    with pytest.raises(expected) as raised:
        _provider().complete("text")
    assert len(calls) == 1
    assert clock.sleeps == []
    assert message in str(raised.value)
    assert not isinstance(raised.value, LLMTransientError) or expected is LLMTimeout


def test_typed_stream_error_events_keep_their_code(monkeypatch):
    failed = SimpleNamespace(
        type="response.failed",
        response=SimpleNamespace(
            error=SimpleNamespace(message="busy", code="server_is_overloaded", type=None)
        ),
    )
    refused = SimpleNamespace(
        type="error",
        error=SimpleNamespace(message="no", code="content_filter", type=None),
    )
    calls, _ = _fake_openai(monkeypatch, outcomes=[[failed], [refused]])
    with pytest.raises(LLMContentFiltered):
        _provider().complete("text")
    assert len(calls) == 2


def test_buffered_reply_is_validated_like_a_stream(monkeypatch):
    incomplete = SimpleNamespace(
        status="incomplete",
        incomplete_details=SimpleNamespace(reason="max_output_tokens"),
        output_text="{",
        model="m",
    )
    _fake_openai(
        monkeypatch,
        outcomes=[_broken_stream(_overloaded()), _broken_stream(_overloaded()), incomplete],
    )
    with pytest.raises(LLMError, match=r"incomplete \(max_output_tokens\)"):
        _provider().complete("text")


def test_single_attempt_configuration_disables_retries(monkeypatch):
    calls, _ = _fake_openai(monkeypatch, outcomes=[_broken_stream(_overloaded()), _ok()])
    with pytest.raises(LLMTransientError):
        _provider(retry_attempts=1).complete("text")
    assert len(calls) == 1


def test_a_retry_backoff_pauses_every_caller_in_the_process(clock):
    gate = ai_gateway._GATE
    gate.trip(5.0)
    gate.wait()
    assert clock.sleeps == [5.0]
    # Once the pause has elapsed, callers proceed immediately.
    gate.wait()
    assert clock.sleeps == [5.0]
    # A shorter later backoff never shortens an active pause.
    gate.trip(10.0)
    gate.trip(1.0)
    gate.wait()
    assert clock.sleeps == [5.0, 10.0]


def test_parallel_failures_retry_one_at_a_time(monkeypatch):
    import threading

    in_flight = 0
    peak = 0
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    failed_once = threading.local()

    class Responses:
        # A fresh client is built per call, so remember failures per thread.
        def create(self, **kwargs):
            nonlocal in_flight, peak
            if not getattr(failed_once, "value", False):
                failed_once.value = True
                barrier.wait(timeout=5)
                raise _overloaded()
            with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            try:
                threading.Event().wait(0.02)
                return iter(_ok())
            finally:
                with lock:
                    in_flight -= 1

    module = SimpleNamespace(**{name: getattr(openai, name) for name in dir(openai)})
    module.OpenAI = lambda **_kwargs: SimpleNamespace(responses=Responses())
    monkeypatch.setitem(sys.modules, "openai", module)
    provider = _provider()
    results: list[str] = []

    def call():
        results.append(provider.complete("text"))

    threads = [threading.Thread(target=call) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert results == ['{"ok":true}'] * 4
    assert peak == 1


def test_stream_interruption_is_a_transient_stage_error_for_plain_openai_too():
    from localplaud.providers.fallback import is_retryable_fallback_error

    assert is_retryable_fallback_error(LLMStreamInterrupted("ended early"))


def test_buffered_reply_carrying_an_error_is_classified_by_its_code(monkeypatch):
    overloaded = SimpleNamespace(
        status=None,
        error=SimpleNamespace(message="busy", code="server_is_overloaded", type=None),
        output_text="",
    )
    calls, _ = _fake_openai(
        monkeypatch,
        outcomes=[_broken_stream(_overloaded()), _broken_stream(_overloaded()), overloaded],
    )
    # The buffered reply's own error, not the earlier stream failures, is raised.
    with pytest.raises(
        LLMTransientError,
        match="reported an upstream error: upstream server_is_overloaded \\(retryable\\)",
    ):
        _provider().complete("text")
    assert len(calls) == 3
    assert calls[2]["stream"] is False


def test_buffered_reply_without_a_response_is_transient(monkeypatch):
    from localplaud.providers.fallback import is_retryable_fallback_error

    _fake_openai(
        monkeypatch,
        outcomes=[
            _broken_stream(_overloaded()),
            _broken_stream(_overloaded()),
            SimpleNamespace(),
        ],
    )
    with pytest.raises(LLMStreamInterrupted) as raised:
        _provider().complete("text")
    assert is_retryable_fallback_error(raised.value)


def test_a_retry_waits_only_so_long_for_its_slot(monkeypatch, clock):
    calls, _ = _fake_openai(monkeypatch, outcomes=[_broken_stream(_overloaded()), _ok()])
    slots = ai_gateway._retry_slots(1)
    assert slots.acquire(blocking=False)
    try:
        with capture_provider_retries() as record, pytest.raises(LLMTransientError) as raised:
            _provider(retry_queue_seconds=0).complete("text")
    finally:
        slots.release()
    # The retry never ran, so it is not counted; the stage scheduler owns it now.
    assert len(calls) == 1
    assert "(retryable)" in str(raised.value)
    # The original provider error stays on the chain for diagnosis.
    assert isinstance(raised.value.__cause__, openai.APIError)
    summary = provider_retry_summary(record)
    assert summary["retries"] == 0
    assert "retry not sent after waiting 0s for a retry slot" in summary["last_error"]


def test_an_interrupt_while_paused_before_a_retry_frees_its_slot(monkeypatch, clock):
    calls, _ = _fake_openai(monkeypatch, outcomes=[_broken_stream(_overloaded()), _ok()])
    gate = ai_gateway._GATE
    original_wait = gate.wait
    waits = {"count": 0}

    def wait():
        waits["count"] += 1
        # First pause before attempt 1, second before attempt 2, third is the
        # pause taken while holding the retry slot.
        if waits["count"] == 3:
            raise KeyboardInterrupt
        original_wait()

    monkeypatch.setattr(gate, "wait", wait)
    with capture_provider_retries() as record, pytest.raises(KeyboardInterrupt):
        _provider().complete("text")
    assert len(calls) == 1
    # The interrupted retry was never sent, so it is not counted.
    assert record["retries"] == 0
    slots = ai_gateway._retry_slots(1)
    assert slots.acquire(blocking=False)
    slots.release()


def test_retry_slots_are_released_after_failed_retries(monkeypatch):
    calls, _ = _fake_openai(
        monkeypatch,
        outcomes=[_broken_stream(_overloaded()) for _ in range(2)] + [_overloaded()],
    )
    with pytest.raises(LLMTransientError):
        _provider().complete("text")
    assert len(calls) == 3
    slots = ai_gateway._retry_slots(1)
    assert slots.acquire(blocking=False)
    slots.release()


def test_retries_from_parallel_chunk_threads_reach_one_record():
    from localplaud.llm.base import note_provider_retry
    from localplaud.worker.concurrent import run_ordered

    def work(index, _item):
        note_provider_retry(f"chunk {index} retried")

    with capture_provider_retries() as record:
        run_ordered(range(6), work, 3)
    summary = provider_retry_summary(record)
    assert summary["retries"] == 6
    assert summary["last_error"].startswith("chunk ")
