"""Real process death and managed takeover against guarded SQLite fixtures."""

import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not getattr(sys, "_localplaud_runtime_guard", False) or sys.platform not in {"darwin", "linux"},
    reason="requires Linux/macOS and interpreter isolation: use tests/run_runtime_offline.sh",
)
FIXTURE = Path(__file__).with_name("standalone_retry_fixtures.py")


@contextmanager
def child(root, phase, checkpoint):
    env = dict(
        os.environ,
        LOCALPLAUD_CONFIG=str(root / "absent-config.toml"),
        LOCALPLAUD_STORE__DATABASE_URL=f"sqlite:///{root / 'retry.db'}",
        LOCALPLAUD_POLLER__DOWNLOAD_DIR=str(root / "audio"),
        LOCALPLAUD_POLLER__ENABLED="false",
        LOCALPLAUD_ASR__PROVIDER="mlx-whisper",
        LOCALPLAUD_ASR__MLX_WHISPER__MODEL="synthetic-a",
        LOCALPLAUD_PIPELINE__ARTIFACT_MODE="independent",
        LOCALPLAUD_PIPELINE__CONCURRENCY="1",
        LOCALPLAUD_PIPELINE__RETRY_MAX_ATTEMPTS="0",
        LOCALPLAUD_PIPELINE__RETRY_EXHAUSTED_INTERVAL_SECONDS="0",
        LOCALPLAUD_PIPELINE__CONVERT="false",
        LOCALPLAUD_PIPELINE__ALIGN="true",
        LOCALPLAUD_PIPELINE__DIARIZE="false",
        LOCALPLAUD_PIPELINE__POLISH="false",
        LOCALPLAUD_PIPELINE__SUMMARIZE="false",
        LOCALPLAUD_PIPELINE__MIND_MAP="false",
        LOCALPLAUD_PIPELINE__INDEX="false",
    )
    with (root / f"{phase}.log").open("w+") as log, subprocess.Popen(
        [sys.executable, str(FIXTURE), phase, checkpoint],
        cwd=root,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    ) as process:
        try:
            yield process
        except BaseException:
            log.seek(0)
            print(f"{phase} subprocess log:\n{log.read()}")
            raise
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def await_checkpoint(root, web):
    # Cold dependency imports and fixture setup can be slow on a busy host.
    deadline = time.monotonic() + 45
    while not (root / "checkpoint").exists():
        assert web.poll() is None, f"Web process exited before checkpoint: {web.returncode}"
        assert time.monotonic() < deadline, "Web process did not reach its crash checkpoint"
        time.sleep(0.02)


@pytest.mark.parametrize("checkpoint", ["after-admission", "during-asr", "after-publication"])
def test_managed_startup_takes_over_sigkilled_web_retry(tmp_path, checkpoint):
    with child(tmp_path, "web", checkpoint) as web:
        await_checkpoint(tmp_path, web)
        web.kill()
        assert web.wait(timeout=5) == -signal.SIGKILL

    with child(tmp_path, "replacement", checkpoint) as managed:
        assert managed.wait(timeout=30) == 0

    cold = (tmp_path / "cold-status.html").read_text()
    assert 'data-active="false"' in cold, cold
    assert "Transcription in progress" not in cold, cold
    assert "waiting for a worker" in cold and "localplaud run" in cold, cold
    assert 'data-retry-resume' not in cold, cold
    assert "Open corrected transcript" in cold, cold
    if checkpoint == "after-publication":
        assert "Transcription completed" in cold, cold
    else:
        assert "synthetic-b" in cold, cold


def test_live_web_retry_is_preserved_until_expiry_and_its_late_result_is_fenced(tmp_path):
    checkpoint = "late-result"
    with child(tmp_path, "web", checkpoint) as web:
        await_checkpoint(tmp_path, web)
        try:
            with child(tmp_path, "replacement", checkpoint) as managed:
                assert managed.wait(timeout=30) == 0
        finally:
            (tmp_path / "release-late").touch()
        assert web.wait(timeout=10) == 0


def test_standalone_recovery_requires_exact_owner_and_refreshes_replaced_claim(tmp_path):
    with child(tmp_path, "owner-guards", "unused") as process:
        assert process.wait(timeout=30) == 0


@pytest.mark.parametrize("checkpoint", ["after-admission", "during-asr"])
def test_running_managed_worker_takes_over_sigkilled_web_retry_on_tick(tmp_path, checkpoint):
    with child(tmp_path, "periodic", checkpoint) as managed:
        assert managed.wait(timeout=80) == 0


@pytest.mark.parametrize("owner", ["dead", "unknown"])
def test_inactive_web_retry_status_agrees_across_recording_surfaces(tmp_path, owner):
    with child(tmp_path, "web", "during-asr") as web:
        await_checkpoint(tmp_path, web)
        web.kill()
        assert web.wait(timeout=5) == -signal.SIGKILL

    with child(tmp_path, "status-surfaces", owner) as inspection:
        assert inspection.wait(timeout=45) == 0
