"""Settings: env-var overrides, nested defaults, layered sources."""

import os

import pytest
from dotenv import load_dotenv
from pydantic import ValidationError

from localplaud.config import Settings


def _isolate(monkeypatch, tmp_path):
    """Remove ambient LOCALPLAUD_* env vars and any config.toml/.env in cwd,
    so tests see only what they set themselves."""
    for key in list(os.environ):
        if key.startswith("LOCALPLAUD_"):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)  # no config.toml or .env here


def test_env_vars_override_defaults(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALPLAUD_ASR__PROVIDER", "deepgram")
    monkeypatch.setenv("LOCALPLAUD_PLAUD__OFFICIAL__API_BASE", "https://x")

    s = Settings()

    assert s.asr.provider == "deepgram"
    assert s.plaud.official.api_base == "https://x"

    # Untouched nested defaults still exist alongside the overrides.
    assert s.asr.language == "auto"
    assert s.asr.faster_whisper.model == "large-v3-turbo"
    assert s.asr.deepgram.model == "nova-2"
    assert s.poller.interval_seconds == 300
    assert s.store.database_url.startswith("sqlite:///")


def test_deeply_nested_env_override(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALPLAUD_ASR__OPENAI__API_KEY", "sk-test")

    s = Settings()

    assert s.asr.openai.api_key == "sk-test"
    assert s.asr.openai.model == "whisper-1"  # sibling default intact


def test_defaults_without_env(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)

    s = Settings()

    assert s.asr.provider == "faster-whisper"
    assert s.plaud.provider == "official"
    assert s.plaud.official.client_id.startswith("client_")
    assert s.plaud.official.redirect_uri == "http://localhost:8199/auth/callback"
    assert s.pipeline.transcribe is True
    assert s.pipeline.artifact_mode == "independent"
    assert s.pipeline.cloud_import_enabled is False
    assert s.pipeline.polish_chunk_chars == 12_000
    assert s.llm.ollama.polish_chunk_chars == 2_000
    # Text models come from profiles or gateway aliases, never a concrete default.
    assert s.llm.openai.model is None
    assert s.llm.ai_gateway.model == "sky-quality"
    assert s.llm.ai_gateway.quota_reserve_percent == 5
    assert s.llm.ai_gateway.quota_check_timeout_seconds == 20
    assert not hasattr(s.llm, "codex_local")
    assert s.diarize.provider == "pyannote"
    assert s.diarize.model == "pyannote/speaker-diarization-community-1"


def test_removed_codex_text_provider_is_not_a_valid_llm_provider(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALPLAUD_LLM__PROVIDER", "codex-local")
    with pytest.raises(ValidationError, match="ai-gateway"):
        Settings()


def test_legacy_codex_local_section_is_ignored(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALPLAUD_LLM__CODEX_LOCAL__MODEL", "gpt-6.1-sol")
    assert not hasattr(Settings().llm, "codex_local")


def test_cloud_import_requires_explicit_migration_mode(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__PREFER_CLOUD_ARTIFACTS", "true")
    assert Settings().pipeline.cloud_import_enabled is False

    monkeypatch.setenv("LOCALPLAUD_PIPELINE__ARTIFACT_MODE", "migration")
    assert Settings().pipeline.cloud_import_enabled is True


def test_get_settings_reload(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    import localplaud.config as config

    monkeypatch.setenv("LOCALPLAUD_ASR__PROVIDER", "openai")
    s = config.get_settings(reload=True)
    assert s.asr.provider == "openai"
    # Singleton is returned as-is without reload.
    assert config.get_settings() is s

    # Leave a clean singleton for other tests (env is restored by monkeypatch
    # at teardown, but the cached object would not be).
    monkeypatch.delenv("LOCALPLAUD_ASR__PROVIDER")
    assert config.get_settings(reload=True).asr.provider == "faster-whisper"


def test_get_settings_loads_provider_secrets_from_working_directory(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    import localplaud.config as config

    monkeypatch.setattr(config, "_settings", None)
    monkeypatch.setattr(config, "load_dotenv", load_dotenv)
    monkeypatch.setitem(config.Settings.model_config, "env_file", ".env")
    monkeypatch.setenv("LOCALPLAUD_WORKER_TOKEN", "")
    monkeypatch.delenv("LOCALPLAUD_WORKER_TOKEN")
    monkeypatch.setenv("LOCALPLAUD_ASR__PROVIDER", "openai")
    (tmp_path / ".env").write_text(
        "LOCALPLAUD_WORKER_TOKEN=test-worker-token\nLOCALPLAUD_ASR__PROVIDER=deepgram\n"
    )

    assert config.get_settings().asr.provider == "openai"
    assert os.environ["LOCALPLAUD_WORKER_TOKEN"] == "test-worker-token"
