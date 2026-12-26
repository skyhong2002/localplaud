"""Recording workspace states: say what is happening, in words a reader can act on.

- A recording whose transcription a worker is holding right now shows
  "Transcribing…" on the notes tab; the same recording without a live lease
  does not claim progress. The live state says how long the run has been going.
- A run far past its usual time is judged once on the server: the header
  badge and the progress card both say it may have stopped, and notes offer
  an in-place retry.
- Opening a recording shows its fullest local note.
- Common stage failures get a plain-language cause beside the raw error.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest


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


def _seed(*, leased: bool, started_at: datetime | None = None, duration_ms: int | None = None):
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageRun, StageStatus
    from localplaud.db.session import session_scope

    with session_scope() as s:
        s.add(
            PlaudFile(
                id="asr",
                filename="Synthetic stand-up",
                status=FileStatus.processing,
                start_time_ms=1000,
                duration_ms=duration_ms,
                processing_token="daemon:test" if leased else None,
                processing_lease_until=(datetime.now(UTC) + timedelta(hours=1)) if leased else None,
                stage_runs=[
                    StageRun(
                        stage=StageName.transcribe,
                        status=StageStatus.running,
                        started_at=started_at or datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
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
    # The stopped speech-recognition card says what to do; the notes area only
    # says when notes will come, instead of a second "No notes yet" card.
    assert "No notes yet." not in html
    assert "Notes are made from the transcript once speech recognition succeeds." in html


def test_a_recent_run_is_not_called_stalled(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _seed(leased=True, started_at=datetime.now(UTC) - timedelta(minutes=5), duration_ms=600_000)
    html = c.get("/file/asr?tab=notes").text
    assert 'data-state="processing"' in html
    assert 'data-state="stalled"' not in html
    # The notice is rendered, hidden, for the page to reveal at the same threshold.
    assert "data-stalled-notice hidden" in html
    assert 'data-elapsed-warn="60"' in html


def test_badge_and_card_agree_when_a_run_may_have_stopped(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    # A 10-minute recording transcribing for three hours: past max(60, 1.5 x length).
    _seed(leased=True, started_at=datetime.now(UTC) - timedelta(hours=3), duration_ms=600_000)
    html = c.get("/file/asr?tab=notes").text
    assert 'id="recording-state-label" data-state="stalled"' in html
    assert ">May have stopped</span>" in html
    assert "data-stalled-notice>" in html and "data-stalled-notice hidden" not in html
    assert "ws-run-long" in html
    # The card carries a warning icon for this state, not only the spinner.
    assert "generate-stalled-icon" in html


def test_stopped_run_header_and_card_use_the_same_word(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    # Started recently, but no worker holds it any more: the attempt was interrupted.
    _seed(leased=False, started_at=datetime.now(UTC) - timedelta(minutes=4), duration_ms=600_000)
    html = c.get("/file/asr?tab=notes").text
    badge = html.split('id="recording-state-label"', 1)[1].split("</span>", 1)[0].rsplit(">", 1)[1]
    assert badge == "Transcription interrupted"
    assert 'data-tier="attention"' in html.split('id="recording-state-label"', 1)[0][-200:] + html.split('id="recording-state-label"', 1)[1][:200]
    section = html[html.index('<section class="transcription-retry'):]
    assert 'data-tier="attention"' in section[: section.index(">")]


@pytest.mark.parametrize("minutes", [4, 180])
def test_a_refresh_keeps_the_header_words_of_a_stopped_run(monkeypatch, tmp_path, minutes):
    """The card polls every few seconds; it must hand the header what the page said."""
    from html import unescape

    c = _client(monkeypatch, tmp_path)
    _seed(leased=False, started_at=datetime.now(UTC) - timedelta(minutes=minutes), duration_ms=600_000)
    page = c.get("/file/asr").text
    header = page.split('id="recording-state-label"', 1)[1].split("</span>", 1)[0]
    card = c.get("/file/asr/transcription-retry?include_details=true").text
    attribute = lambda name: unescape(card.split(f'{name}="', 1)[1].split('"', 1)[0])  # noqa: E731
    assert attribute("data-badge-label") == header.rsplit(">", 1)[1]
    assert f'data-state="{attribute("data-badge-state")}"' in header
    assert attribute("data-needs-attention") == "true"
    # The other poller only knows "processing" and must not overwrite that.
    assert "!['attention','failed'].includes(stateLabel.dataset.tier)" in page


@pytest.mark.parametrize(
    ("f", "retry", "tier", "state", "label"),
    [
        ({"status": "processing", "stalled_stage": "transcribe"}, None, "attention", "stalled", "May have stopped"),
        # An accepted retry that has not started replaces the run that stopped.
        ({"status": "processing", "stalled_stage": "transcribe"},
         {"status": "queued", "file_status": "downloaded", "file_status_label": "Waiting for processing"},
         "working", "downloaded", "Waiting for processing"),
        ({"status": "error"}, {"failed": True, "status": "retry_failed", "file_status": "error"},
         "failed", "error", "Transcription failed"),
        ({"status": "processing", "transcribe_started_ms": 1}, None, "working", "processing", "Transcribing…"),
        ({"status": "processing"}, None, "working", "processing", "Generating…"),
        ({"status": "processing"}, {"file_status": "partial", "file_status_label": "Waiting for processing",
                                    "file_needs_attention": False}, "working", "partial", "Waiting for processing"),
        ({"status": "processing"}, {"file_status": "partial", "file_status_label": "Transcription interrupted",
                                    "file_needs_attention": True}, "attention", "partial", "Transcription interrupted"),
        ({"status": "partial"}, None, "attention", "partial", "partial"),
        ({"status": "done"}, None, "done", "done", "done"),
        ({"status": "metadata_only"}, None, "idle", "metadata_only", "metadata_only"),
    ],
)
def test_status_view_gives_one_tier_and_word_per_state(f, retry, tier, state, label):
    from localplaud.api.app import _status_view

    view = _status_view(f, retry)
    assert (view["tier"], view["state"], view["label"]) == (tier, state, label)


@pytest.mark.parametrize(
    ("status", "problem", "waiting", "tier"),
    [
        ("completed", None, False, "done"),
        ("running", None, False, "working"),
        ("queued", None, False, "working"),
        ("queued", None, True, "attention"),
        ("queued", "Check the active profile before retrying transcription.", False, "failed"),
        ("interrupted", None, False, "attention"),
        ("unverified", None, False, "attention"),
        ("retry_failed", None, False, "failed"),
        ("failed", None, False, "failed"),
    ],
)
def test_speech_card_tier_matches_its_status(status, problem, waiting, tier):
    from localplaud.api.app import _retry_tier

    assert _retry_tier(status, problem, waiting) == tier


def test_stalled_note_generation_offers_retry_in_place(monkeypatch, tmp_path):
    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        StageName,
        StageRun,
        StageStatus,
        Transcript,
    )
    from localplaud.db.session import session_scope

    c = _client(monkeypatch, tmp_path)
    with session_scope() as s:
        s.add(PlaudFile(id="notes", filename="Synthetic review", status=FileStatus.processing,
                        start_time_ms=1000, duration_ms=600_000))
        s.add(Transcript(file_id="notes", provider="faster-whisper", model="large-v3-turbo",
                         language="en", source="local", text="hello", segments=[
                             {"start": 0.0, "end": 1.0, "text": "hello"}]))
        s.add(StageRun(file_id="notes", stage=StageName.summarize, status=StageStatus.running,
                       started_at=datetime.now(UTC) - timedelta(hours=2)))
    html = c.get("/file/notes?tab=notes").text
    assert 'data-state="stalled"' in html
    assert "Note generation may have stopped" in html
    notice = html[html.index("data-stalled-notice>"):]
    assert "data-open-note-dialog" in notice[: notice.index("</div>")]


def test_stalled_note_generation_still_held_by_a_worker_offers_no_retry(monkeypatch, tmp_path):
    """While a worker's lease is live, a new note request would be refused
    (409 already processing), so the stalled notice offers no Try again."""
    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        StageName,
        StageRun,
        StageStatus,
        Transcript,
    )
    from localplaud.db.session import session_scope

    c = _client(monkeypatch, tmp_path)
    with session_scope() as s:
        s.add(PlaudFile(id="notes", filename="Synthetic review", status=FileStatus.processing,
                        start_time_ms=1000, duration_ms=600_000, processing_token="daemon:test",
                        processing_lease_until=datetime.now(UTC) + timedelta(hours=1)))
        s.add(Transcript(file_id="notes", provider="faster-whisper", model="large-v3-turbo",
                         language="en", source="local", text="hello", segments=[
                             {"start": 0.0, "end": 1.0, "text": "hello"}]))
        s.add(StageRun(file_id="notes", stage=StageName.summarize, status=StageStatus.running,
                       started_at=datetime.now(UTC) - timedelta(hours=2)))
    html = c.get("/file/notes?tab=notes").text
    assert 'data-state="stalled"' in html
    notice = html[html.index("data-stalled-notice>"):]
    notice = notice[: notice.index("</div>")]
    assert "data-open-note-dialog" not in notice
    assert "data-open-processing" in notice


def test_recording_list_says_may_have_stopped_like_the_header(monkeypatch, tmp_path):
    from localplaud.api.ui import recording_state
    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        StageName,
        StageRun,
        StageStatus,
        Transcript,
    )
    from localplaud.db.session import session_scope

    c = _client(monkeypatch, tmp_path)
    with session_scope() as s:
        s.add(PlaudFile(id="stuck", filename="Synthetic stuck", status=FileStatus.processing,
                        start_time_ms=2000, duration_ms=600_000))
        s.add(StageRun(file_id="stuck", stage=StageName.summarize, status=StageStatus.running,
                       started_at=datetime.now(UTC) - timedelta(hours=2)))
        s.add(PlaudFile(id="other", filename="Synthetic other", status=FileStatus.done,
                        start_time_ms=1000, duration_ms=60_000))
        s.add(Transcript(file_id="other", provider="faster-whisper", model="large-v3-turbo",
                         language="en", source="local", text="hello", segments=[
                             {"start": 0.0, "end": 1.0, "text": "hello"}]))
    html = c.get("/file/other").text
    card = html[html.index('data-recording-id="stuck"'):]
    card = card[: card.index("</a>")]
    assert 'data-state="stalled"' in card and "May have stopped" in card
    files = c.get("/api/files").json()["files"]
    stuck = next(item for item in files if item["id"] == "stuck")
    # The API keeps the stored status; the judgement is a separate field.
    assert stuck["status"] == "processing" and stuck["stalled_stage"] == "notes"
    assert recording_state(stuck) == {"kind": "degraded", "label": "May have stopped"}


def test_ask_says_when_this_recordings_index_failed(monkeypatch, tmp_path):
    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        StageName,
        StageRun,
        StageStatus,
        Transcript,
    )
    from localplaud.db.session import session_scope

    c = _client(monkeypatch, tmp_path)
    with session_scope() as s:
        s.add(PlaudFile(id="noindex", filename="Synthetic index", status=FileStatus.partial,
                        start_time_ms=1000, duration_ms=60_000))
        s.add(Transcript(file_id="noindex", provider="faster-whisper", model="large-v3-turbo",
                         language="en", source="local", text="hello", segments=[
                             {"start": 0.0, "end": 1.0, "text": "hello"}]))
        s.add(StageRun(file_id="noindex", stage=StageName.index, status=StageStatus.failed,
                       error="embedding provider unavailable"))
    from tests.workspace import set_ask_enabled

    set_ask_enabled(c)
    html = c.get("/file/noindex").text
    ask = html[html.index('id="recording-panel-ask"'):]
    assert 'class="ask-index-note' in ask[: ask.index("ask-dock-header") + 4000]
    assert "Search index failed" in html


def test_opening_a_recording_shows_its_fullest_note(monkeypatch, tmp_path):
    from localplaud.db.models import FileStatus, PlaudFile, Summary, Transcript
    from localplaud.db.session import session_scope

    c = _client(monkeypatch, tmp_path)
    with session_scope() as s:
        s.add(PlaudFile(id="multi", filename="Synthetic planning", status=FileStatus.done,
                        start_time_ms=1000, duration_ms=600_000))
        s.add(Transcript(file_id="multi", provider="faster-whisper", model="large-v3-turbo",
                         language="en", source="local", text="hello", segments=[
                             {"start": 0.0, "end": 1.0, "text": "hello"}]))
        short = Summary(file_id="multi", template="key-points", source="local", content_md="- one point")
        full = Summary(file_id="multi", template="minutes", source="local",
                       content_md="# Minutes\n\n" + "- a decision with its reasons\n" * 20)
        s.add_all([short, full])
        s.flush()
        short_id, full_id = short.id, full.id
    html = c.get("/file/multi?tab=notes").text
    assert f'data-note-panel="sum-{full_id}" >' in html
    assert f'data-note-panel="sum-{short_id}" hidden' in html


def test_failure_reason_names_common_causes():
    from localplaud.api.app import _failure_reason

    assert "ran out of memory" in _failure_reason(
        "ASR provider mlx-whisper failed: model weights could not be loaded (out of memory)"
    )
    assert "not installed" in _failure_reason("model large-v3-turbo not found")
    assert "could not be read" in _failure_reason(None, "ffmpeg exited 1: Invalid data found")
    assert _failure_reason("something unexpected") == ""
    assert _failure_reason(None, "") == ""


def test_out_of_memory_offers_a_smaller_model_before_the_same_retry():
    from localplaud.api.app import templates, translator

    retry = {
        "status": "failed", "failed": True, "tier": "failed", "token": "tok",
        "error": "CUDA out of memory while loading large-v3-turbo",
        "pipeline_error": "speech recognition failed",
        "selection": {"provider_type": "faster-whisper", "model": "large-v3-turbo"},
        "provider": "faster-whisper", "model": "large-v3-turbo",
        "smaller_models": ["small", "base"],
    }
    html = templates.get_template("_transcription_retry.html").render(retry=retry, file_id="f1", return_to_param="", t=translator("en"))
    # The smaller models are offered here, not somewhere in Settings.
    assert 'name="model" value="small" checked' in html and 'name="model" value="base"' in html
    assert 'id="retry-smaller" type="submit" class="btn"' in html
    assert "retry-choose-model" not in html
    assert 'id="retry-start" type="submit" name="model" value="" class="btn sec"' in html
    assert "Retry with the same model" in html
    assert "This retry uses the same model." not in html

    retry.update(error="connection refused", pipeline_error="worker unreachable")
    html = templates.get_template("_transcription_retry.html").render(retry=retry, file_id="f1", return_to_param="", t=translator("en"))
    assert "retry-choose-model" not in html
    assert 'id="retry-start" type="submit" name="model" value="" class="btn"' in html
