"""ASR registry: registration, selection, and fallback — no optional deps."""

import builtins
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from localplaud.asr import registry
from localplaud.asr.base import AsrError, AsrUnavailable, Segment, Transcript
from localplaud.asr.faster_whisper_provider import FasterWhisperProvider
from localplaud.config import AsrConfig

AUDIO = Path("/nonexistent/audio.opus")  # dummies never touch the file


def test_assemblyai_reports_the_model_used_by_the_service(monkeypatch):
    from localplaud.asr.assemblyai_provider import AssemblyAIProvider

    completed = SimpleNamespace(
        status="completed",
        utterances=[],
        audio_duration=2.5,
        speech_model_used=SimpleNamespace(value="universal-3-pro"),
    )

    class Transcriber:
        def transcribe(self, _path, _config):
            return completed

    fake_aai = SimpleNamespace(
        settings=SimpleNamespace(api_key=None),
        TranscriptionConfig=lambda **kwargs: kwargs,
        Transcriber=Transcriber,
        TranscriptStatus=SimpleNamespace(error="error"),
    )
    monkeypatch.setitem(sys.modules, "assemblyai", fake_aai)
    provider = AssemblyAIProvider(
        SimpleNamespace(
            assemblyai=SimpleNamespace(api_key="secret", speaker_labels=True),
            language="auto",
        )
    )

    result = provider.transcribe(AUDIO)

    assert result.provider == "assemblyai"
    assert result.model == "universal-3-pro"


def _cfg(provider: str, fallback: list[str] | None = None) -> AsrConfig:
    # "dummy"/"brokenprimary" are not in the AsrProviderName Literal, so
    # bypass validation; model_construct still fills the other defaults.
    return AsrConfig.model_construct(provider=provider, fallback=fallback or [])


@pytest.fixture()
def canned() -> Transcript:
    return Transcript(
        segments=[Segment(text="canned result", start=0.0, end=1.0)],
        language="en",
        provider="dummy",
    )


@pytest.fixture()
def dummy_providers(canned):
    """Register a working 'dummy' and an unavailable 'brokenprimary'."""

    class Dummy:
        name = "dummy"

        def available(self) -> bool:
            return True

        def transcribe(self, audio_path, language="auto") -> Transcript:
            return canned

    class BrokenPrimary:
        name = "brokenprimary"

        def available(self) -> bool:
            return False

        def transcribe(self, audio_path, language="auto") -> Transcript:
            raise AssertionError("must never be called: available() is False")

    registry.register("dummy")(lambda cfg: Dummy())
    registry.register("brokenprimary")(lambda cfg: BrokenPrimary())
    try:
        yield
    finally:
        registry._FACTORIES.pop("dummy", None)
        registry._FACTORIES.pop("brokenprimary", None)


def test_registered_provider_transcribes(dummy_providers, canned):
    result = registry.transcribe_with_fallback(AUDIO, _cfg("dummy"))
    assert result is canned
    assert result.text == "canned result"


def test_build_provider_returns_registered_factory_product(dummy_providers):
    provider = registry.build_provider("dummy", _cfg("dummy"))
    assert provider.name == "dummy"
    assert provider.available() is True


def test_fallback_when_primary_unavailable(dummy_providers, canned):
    cfg = _cfg("brokenprimary", fallback=["dummy"])
    result = registry.transcribe_with_fallback(AUDIO, cfg)
    assert result is canned


def test_no_provider_available_raises(dummy_providers):
    cfg = _cfg("brokenprimary", fallback=["brokenprimary"])
    with pytest.raises(AsrUnavailable):
        registry.transcribe_with_fallback(AUDIO, cfg)


@pytest.mark.parametrize("devices", [0, 1])
def test_faster_whisper_auto_uses_ctranslate2_device_count(monkeypatch, devices):
    monkeypatch.setitem(sys.modules, "torch", None)
    monkeypatch.setitem(
        sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: devices)
    )

    expected = ("cuda", "float16") if devices else ("cpu", "int8")
    assert FasterWhisperProvider(AsrConfig())._resolve_device() == expected


@pytest.mark.parametrize(
    ("device", "phase", "message", "retryable"),
    [
        ("cuda", "load", "CUDA failed with error no CUDA-capable device is detected", True),
        (
            "cuda",
            "load",
            "CUDA failed with error CUDA driver version is insufficient for CUDA runtime version",
            True,
        ),
        ("cuda", "decode", "Library libcublas.so.12 is not found or cannot be loaded", True),
        ("cuda", "load", "Unable to open file 'model.bin'", False),
        ("cuda", "decode", "corrupt audio", False),
        ("cuda", "decode", "CUDA failed with error illegal memory access", False),
        ("cpu", "load", "CUDA failed with error initialization error", False),
    ],
)
def test_faster_whisper_runtime_failure_classification(
    monkeypatch, dummy_providers, canned, device, phase, message, retryable
):
    from localplaud.providers.fallback import is_retryable_fallback_error

    requested_device = device

    class FakeWhisperModel:
        def __init__(self, model, *, device, compute_type):
            assert model == "synthetic-model"
            assert device == requested_device
            assert compute_type == "float32"
            if phase == "load":
                raise RuntimeError(message)

        def transcribe(self, *_args, **_kwargs):
            def segments():
                raise RuntimeError(message)
                yield  # Defer the error until the provider consumes the segments.

            return segments(), SimpleNamespace()

    monkeypatch.setitem(
        sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeWhisperModel)
    )
    cfg = _cfg("faster-whisper", fallback=["dummy"])
    cfg.vad.enabled = False
    cfg.faster_whisper.model = "synthetic-model"
    cfg.faster_whisper.device = device
    cfg.faster_whisper.compute_type = "float32"

    with pytest.raises(AsrError) as error:
        FasterWhisperProvider(cfg).transcribe(AUDIO)
    assert message in str(error.value)
    assert is_retryable_fallback_error(error.value) is retryable
    if retryable:
        assert registry.transcribe_with_fallback(AUDIO, cfg) is canned
    else:
        with pytest.raises(AsrError) as error:
            registry.transcribe_with_fallback(AUDIO, cfg)
        assert type(error.value) is AsrError


def test_mlx_health_explains_dependency_import_failure(monkeypatch):
    from localplaud.asr.mlx_provider import MlxWhisperProvider

    real_import = builtins.__import__

    def fail_mlx_import(name, *args, **kwargs):
        if name == "mlx_whisper":
            raise ImportError("Numba needs NumPy 2.4 or less")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail_mlx_import)
    ok, detail = MlxWhisperProvider(AsrConfig()).health()
    assert ok is False
    assert "Numba needs NumPy 2.4 or less" in detail
