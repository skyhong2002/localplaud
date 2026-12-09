"""Recording workspace states: say what is happening, in words a reader can act on.

- A recording whose transcription a worker is holding right now shows
  "Transcribing…" on the notes tab; the same recording without a live lease
  does not claim progress. The live state says how long the run has been going.
- Common stage failures get a plain-language cause beside the raw error.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def _client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import localplaud.db.session as db_session
    from localplaud.config import get_settings

    monkeypatch.setenv("LOCALPLAUD_STORE__DATABASE_URL", f"sqlite:///{tmp_path / 'states.db'}")
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_Session", None)
    get_settings(reload=True)
    from localplaud.api.app import app
    from localplaud.db.session import init_db

    init_db()
    return TestClient(app)


def _seed(*, leased: bool):
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageRun, StageStatus
    from localplaud.db.session import session_scope

    with session_scope() as s:
        s.add(
            PlaudFile(
                id="asr",
                filename="Synthetic stand-up",
                status=FileStatus.processing,
                start_time_ms=1000,
                processing_token="daemon:test" if leased else None,
                processing_lease_until=(datetime.now(UTC) + timedelta(hours=1)) if leased else None,
                stage_runs=[
                    StageRun(
                        stage=StageName.transcribe,
                        status=StageStatus.running,
                        started_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
                    )
                ],
            )
        )


def test_live_transcription_says_transcribing_on_notes(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _seed(leased=True)
    html = c.get("/file/asr?tab=notes").text
    assert "data-transcribing" in html
    assert "Transcribing…" in html
    assert "No notes yet." not in html
    # The running stage's start time is there for the elapsed-time line.
    started = int(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp() * 1000)
    assert f'data-elapsed-since="{started}"' in html


def test_without_a_worker_lease_no_progress_is_claimed(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _seed(leased=False)
    html = c.get("/file/asr?tab=notes").text
    assert "data-transcribing" not in html
    assert "data-elapsed-since" not in html
    assert "No notes yet." in html


def test_failure_reason_names_common_causes():
    from localplaud.api.app import _failure_reason

    assert "ran out of memory" in _failure_reason(
        "ASR provider mlx-whisper failed: model weights could not be loaded (out of memory)"
    )
    assert "not installed" in _failure_reason("model large-v3-turbo not found")
    assert "could not be read" in _failure_reason(None, "ffmpeg exited 1: Invalid data found")
    assert _failure_reason("something unexpected") == ""
    assert _failure_reason(None, "") == ""
