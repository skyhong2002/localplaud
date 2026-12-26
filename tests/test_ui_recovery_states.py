"""States a user lands in when something is empty, unreachable, or failed."""

from pathlib import Path

from localplaud.api.surfaces import plain_snippet
from localplaud.api.ui import iso_ms
from tests.test_library_views import _client

STATIC = Path(__file__).parents[1] / "src/localplaud/api/static"


def test_unreachable_server_ends_the_library_skeleton():
    app_js = (STATIC / "js/app.js").read_text(encoding="utf-8")
    handler = app_js[: app_js.index("classList.add('progressive-failed')")]
    assert "['htmx:responseError','htmx:sendError']" in handler[-300:]
    # A "load" trigger never fires twice on one element, so Retry swaps in a copy.
    assert "loader.replaceWith(next);window.htmx.process(next)" in app_js


def test_note_snippets_drop_markdown_markers_but_keep_words():
    assert plain_snippet("# 客戶回訪 ## 客戶意圖 - 庫存 **同步** - 報表") == "客戶回訪 · 客戶意圖 · 庫存 同步 · 報表"
    assert plain_snippet("C# and a - b") == "C# and a · b"
    assert plain_snippet(None) == ""


def test_iso_ms_treats_naive_timestamps_as_utc():
    assert iso_ms("1970-01-01T00:00:01") == iso_ms("1970-01-01T08:00:01+08:00") == 1000
    assert iso_ms(None) is None


def test_notifications_translate_the_system_prefix_and_hide_a_missing_rule_version(
    monkeypatch, tmp_path
):
    client = _client(monkeypatch, tmp_path)
    from localplaud.db.models import Notification
    from localplaud.db.session import session_scope

    preferences = client.get("/api/preferences/workspace").json()
    client.put("/api/preferences/workspace", json=preferences | {"locale": "zh-Hant-TW"})
    empty = client.get("/notifications").text
    assert "沒有新的通知" in empty and 'id="notification-list"' not in empty
    with session_scope() as session:
        session.add(Notification(title="AutoFlow completed: Weekly: ops", body="Alpha"))
    page = client.get("/notifications").text
    assert "AutoFlow 已完成 · Weekly: ops" in page
    assert "規則 v" not in page


def _library(session, **rows):
    from datetime import UTC, datetime, timedelta

    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageRun, StageStatus

    for file_id, (status, minutes) in rows.items():
        session.add(
            PlaudFile(id=file_id, filename=file_id, status=FileStatus(status), duration_ms=60_000)
        )
        session.flush()
        if minutes is not None:
            session.add(
                StageRun(
                    file_id=file_id,
                    stage=StageName.summarize,
                    status=StageStatus.running,
                    started_at=datetime.now(UTC) - timedelta(minutes=minutes),
                )
            )


def test_a_stopped_recording_is_listed_where_the_user_looks_for_problems(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope

    with session_scope() as session:
        _library(session, stuck=("processing", 600), fresh=("processing", 1), broken=("error", None),
                 bare=("partial", None))
        audio = tmp_path / "broken.wav"
        audio.touch()
        session.get(PlaudFile, "broken").audio_path = str(audio)
    monkeypatch.setattr(client.app.state, "managed_daemon", True, raising=False)
    attention = client.get("/?state=attention").text
    assert 'data-file-id="stuck"' in attention and 'data-file-id="broken"' in attention
    assert 'data-file-id="fresh"' not in attention
    # The bulk action takes only what the batch would queue, and says what is left out.
    assert "<strong>1 of 3 recordings can be reprocessed together.</strong>" in attention
    assert "1 may have stopped: open each one to confirm and retry." in attention
    assert "1 have no local audio and are left out." in attention
    assert "Reprocess these 1</button>" in attention and "Reprocess all" not in attention
    plan = client.post("/api/files/reprocess-all", json={
        "mode": "resume", "statuses": ["error", "partial"], "include_trash": False, "dry_run": True,
    }).json()
    assert plan["queued"] == 1
    # The plain "processing" filter uses the same judgement as the counts.
    processing = client.get("/?state=processing").text
    assert 'data-file-id="fresh"' in processing and 'data-file-id="stuck"' not in processing
    active = client.get("/?state=active").text
    assert 'data-file-id="fresh"' in active and 'data-file-id="stuck"' not in active
    home = client.get("/home").text
    assert '<strong class="ops-attn">3</strong>' in home
    assert '<span class="home-count" data-count>1</span>' in home


def test_an_empty_library_does_not_claim_everything_is_done(monkeypatch, tmp_path):
    from localplaud.plaud import connections

    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(connections, "connection_status", lambda *_a, **_k: {"ok": False})
    page = client.get("/notes").text
    assert "Plaud is not connected yet" in page and "All caught up" not in page
    monkeypatch.setattr(connections, "connection_status", lambda *_a, **_k: {"ok": True})
    page = client.get("/notes").text
    assert "No recordings yet" in page and "All caught up" not in page


def test_unfinished_libraries_are_not_called_finished(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    from localplaud.db.session import session_scope

    with session_scope() as session:
        _library(session, cloud=("metadata_only", None))
    explore, home = client.get("/explore").text, client.get("/home").text
    for page in (explore, home):
        assert "All caught up" not in page and "All recordings processed cleanly." not in page
        assert "Cloud-only recordings await import" in page
    assert "No recording needs a retry or a decision right now." in home
    with session_scope() as session:
        _library(session, queued=("downloaded", None))
    explore, home = client.get("/explore").text, client.get("/home").text
    for page in (explore, home):
        assert "All caught up" not in page and "All recordings processed cleanly." not in page
    assert "Workspace status: 1 awaiting processing" in home
    assert "1 queued or in progress</a>" in explore


def test_top_level_pages_keep_the_phone_tab_bar(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    for path in ("/home", "/", "/calendar", "/explore", "/discover", "/search", "/templates",
                 "/notes", "/notifications", "/status"):
        assert 'data-tabbar="on"' in client.get(path).text, path
    assert 'data-tabbar="off"' in client.get("/settings").text


def test_search_without_filters_does_not_blame_them(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    assert "within these filters" not in client.get("/search?q=zzzz").text
    assert "within these filters" in client.get("/search?q=zzzz&origin=local").text


def test_missing_speech_runtime_names_the_command():
    from localplaud.providers.hardware import install_commands

    assert install_commands(["ffmpeg", "mlx_whisper"], "Darwin") == [
        "brew install ffmpeg",
        "uv sync --inexact --extra mlx",
    ]
    assert install_commands(["faster_whisper", "ctranslate2_cuda"], "Linux") == [
        "uv sync --inexact --extra cuda"
    ]


def test_smaller_speech_model_applies_to_this_retry_only():
    from localplaud.api.app import _smaller_speech_models, _with_speech_model

    stage = {"connection": "asr:faster-whisper", "model": "large-v3-turbo",
             "provider_type": "faster-whisper", "execution_target": "local"}
    assert _smaller_speech_models(stage) == ["small", "base"]
    assert _smaller_speech_models(stage | {"model": "small"}) == ["base"]
    # What just failed is never offered again, whichever engine ran it.
    assert _smaller_speech_models(stage, "small") == ["base"]
    assert _smaller_speech_models(stage, "mlx-community/whisper-small-mlx") == ["base"]
    assert _smaller_speech_models(stage, "base") == []
    assert _smaller_speech_models(stage | {"execution_target": "remote_worker"}) == []
    assert _smaller_speech_models({"provider_type": "openai", "execution_target": "cloud"}) == []
    snapshot = {"stages": {"transcribe": dict(stage), "align": dict(stage),
                           "diarize": {"model": "pyannote"}}}
    chosen = _with_speech_model(snapshot, "small")
    assert chosen["stages"]["transcribe"]["model"] == "small"
    # Provider word timestamps come from the same run, so their provenance follows.
    assert chosen["stages"]["align"]["model"] == "small"
    assert chosen["stages"]["diarize"] == {"model": "pyannote"}
    assert snapshot["stages"]["transcribe"]["model"] == "large-v3-turbo"


def test_retry_is_called_scheduled_only_when_something_will_run_it(monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta

    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageRun, StageStatus
    from localplaud.db.session import session_scope

    client = _client(monkeypatch, tmp_path)
    audio = tmp_path / "a.opus"
    audio.write_bytes(b"synthetic")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="broken", filename="Broken", status=FileStatus.error, duration_ms=60_000,
                audio_path=str(audio),
                pipeline_retry_count=1,
                pipeline_next_retry_at=datetime.now(UTC) + timedelta(minutes=20),
            )
        )
        session.flush()
        session.add(
            StageRun(file_id="broken", stage=StageName.transcribe, status=StageStatus.failed)
        )
    assert "retry scheduled" not in client.get("/").text
    assert 'data-retry-scheduled="true"' not in client.get("/file/broken").text
    assert 'id="attention-retry-button"' not in client.get("/?state=attention").text
    monkeypatch.setattr(client.app.state, "managed_daemon", True, raising=False)
    assert "Transcription failed · retry scheduled" in client.get("/").text
    preferences = client.get("/api/preferences/workspace").json()
    client.put(
        "/api/preferences/workspace", json=preferences | {"auto_process_new_recordings": False}
    )
    assert 'id="attention-retry-button"' not in client.get("/?state=attention").text
    plan = client.post("/api/files/reprocess-all", json={
        "statuses": ["error"], "include_trash": False, "automatic_only": True,
    }).json()
    assert plan["queued"] == 0
    library = client.get("/").text
    assert "Transcription failed" in library and "retry scheduled" not in library
    # The same words on Status, Home and the recording itself.
    for path in ("/status", "/home", "/file/broken"):
        assert "Transcription failed" in client.get(path).text, path


def test_status_lists_exactly_the_recordings_the_sidebar_counts(monkeypatch, tmp_path):
    from localplaud.db.models import StageName, StageRun, StageStatus
    from localplaud.db.session import session_scope

    client = _client(monkeypatch, tmp_path)
    with session_scope() as session:
        _library(
            session, stuck=("processing", 600), bare=("error", None), limited=("done", None)
        )
        session.add(
            StageRun(file_id="limited", stage=StageName.align, status=StageStatus.degraded)
        )
    page = client.get("/status").text
    attention, finished = page.split('id="status-issues-title"')[1].split(
        'id="status-limits-title"'
    )
    assert "Needs attention · 2" in attention and 'href="/?state=attention"' in attention
    # One without any stage record still appears; a finished one is not a problem.
    assert 'href="/file/stuck"' in attention and 'href="/file/bare"' in attention
    assert 'href="/file/limited"' not in attention
    assert 'href="/file/limited"' in finished.split("</section>")[0]


def test_execution_profile_form_offers_only_models_that_run_the_stage(monkeypatch, tmp_path):
    import re

    client = _client(monkeypatch, tmp_path)
    page = client.get("/settings").text
    transcribe = re.search(r'name="stage-transcribe".*?</select>', page, re.S).group(0)
    assert "asr:faster-whisper|||" in transcribe
    assert "pyannote" not in transcribe and "embeddings:" not in transcribe


def test_retry_is_not_promised_when_the_worker_would_skip_the_recording(monkeypatch, tmp_path):
    """`auto_process_untranscribed_only` pauses old backfills even when a time is stored."""
    from datetime import UTC, datetime, timedelta

    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageRun, StageStatus
    from localplaud.db.session import session_scope

    monkeypatch.setenv("LOCALPLAUD_PIPELINE__AUTO_PROCESS_UNTRANSCRIBED_ONLY", "true")
    client = _client(monkeypatch, tmp_path)
    audio = tmp_path / "a.opus"
    audio.write_bytes(b"synthetic")
    now = datetime.now(UTC)
    with session_scope() as session:
        for file_id, done in (("old", now - timedelta(days=60)), ("new", None)):
            session.add(
                PlaudFile(
                    id=file_id, filename=file_id, status=FileStatus.error, duration_ms=60_000,
                    audio_path=str(audio), pipeline_retry_count=1,
                    pipeline_next_retry_at=now + timedelta(minutes=20),
                )
            )
            session.flush()
            session.add(
                StageRun(
                    file_id=file_id, stage=StageName.transcribe, completed_at=done,
                    status=StageStatus.completed if done else StageStatus.failed,
                )
            )
    monkeypatch.setattr(client.app.state, "managed_daemon", True, raising=False)
    page = client.get("/").text
    labels = {
        file_id: "retry scheduled" in page.split(f'<li class="file-row attn" data-file-id="{file_id}"')[1].split("</li>")[0]
        for file_id in ("old", "new")
    }
    assert labels == {"old": False, "new": True}
    assert "1 of 2 recordings can be reprocessed together." in client.get("/?state=attention").text
    plan = client.post("/api/files/reprocess-all", json={
        "statuses": ["error"], "include_trash": False, "automatic_only": True,
    }).json()
    assert plan["queued_ids"] == ["new"] and plan["skipped"] == 1
    with session_scope() as session:
        assert session.get(PlaudFile, "old").status == FileStatus.error


def test_files_api_keeps_its_published_fields(monkeypatch, tmp_path):
    from localplaud.db.session import session_scope

    client = _client(monkeypatch, tmp_path)
    with session_scope() as session:
        _library(session, broken=("error", None))
    item = client.get("/api/files").json()["files"][0]
    assert item["status_label"] is None and "failed_stage" not in item
    assert set(item["retry"]) == {"count", "maximum", "next_at", "exhausted"}


def test_memory_failures_are_recognised_on_every_engine():
    from localplaud.api.app import _failure_reason

    for error in (
        "CUDA out of memory. Tried to allocate 20.00 MiB",
        "[METAL] Command buffer execution failed: Insufficient Memory (kIOGPUCommandBufferCallbackErrorOutOfMemory)",
        "[metal::malloc] Attempting to allocate 9000000000 bytes which is greater than the maximum allowed buffer size",
        "mkl_malloc: failed to allocate memory",
        "std::bad_alloc",
    ):
        assert "ran out of memory" in _failure_reason(error), error


def test_posted_smaller_model_is_the_one_that_runs(monkeypatch, tmp_path):
    import re
    from queue import Queue

    import pytest

    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        ProfileStageSelection,
        StageAttempt,
        StageName,
        StageRun,
        StageStatus,
    )
    from localplaud.db.session import session_scope
    from localplaud.worker import pipeline

    client = _client(monkeypatch, tmp_path)
    audio = tmp_path / "a.opus"
    audio.write_bytes(b"synthetic")
    error = "CUDA out of memory"
    with session_scope() as session:
        session.add(
            PlaudFile(id="f1", filename="f1", status=FileStatus.error, duration_ms=60_000,
                      audio_path=str(audio), error=error)
        )
        session.flush()
        session.add(StageRun(file_id="f1", stage=StageName.transcribe, attempts=1,
                             status=StageStatus.failed, error=error))
        session.add(StageAttempt(file_id="f1", stage=StageName.transcribe, attempt=1,
                                 status=StageStatus.failed, model="small", error=error))
        selection = session.query(ProfileStageSelection).filter_by(stage="transcribe").one()
        selection.options = {"model": "large-v3-turbo"}
    ran = Queue()
    process = pipeline.process_file
    monkeypatch.setattr(pipeline, "process_file", lambda *a, **k: ran.put((a, k)))
    page = client.get("/file/f1").text
    # "small" just failed: only "base" is left, and the other button names its model.
    assert 'name="model" value="base" checked' in page and 'value="small"' not in page
    assert "Retry with large-v3-turbo" in page and "Retry with the same model" not in page
    token = re.search(r'name="selection" value="([0-9a-f]+)"', page).group(1)
    url = "/file/f1/transcription-retry"
    assert client.post(url, data={"selection": token, "model": "small"}).status_code == 422
    assert client.post(url, data={"selection": token, "model": "base"}).status_code == 202
    with session_scope() as session:
        stages = session.get(PlaudFile, "f1").transcription_retry["snapshot"]["stages"]
        assert stages["transcribe"]["model"] == "base"
        assert session.query(ProfileStageSelection).filter_by(
            stage="transcribe"
        ).one().options["model"] == "large-v3-turbo"

    def capture_asr(path, settings):
        models.append(settings.asr.faster_whisper.model)
        raise RuntimeError("stop before inference")

    models = []
    monkeypatch.setattr(pipeline.transcribe, "run_asr", capture_asr)
    settings = pipeline.get_settings().model_copy(deep=True)
    settings.pipeline.convert = False
    args, kwargs = ran.get(timeout=5)

    with pytest.raises(RuntimeError, match="stop before inference"):
        process(*args, settings=settings, **kwargs)
    assert models == ["base"]


def test_search_clear_follows_the_query_and_the_filter_count_is_always_there(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    plain = client.get("/search?q=alpha").text
    assert '<span class="sf-filter-count" hidden>0</span>' in plain
    # Partial navigation would keep the address the link had when the page loaded.
    link = plain.split('<a class="sf-filter-reset"', 1)[1].split(">", 1)[0]
    assert "data-no-partial" in link and "hidden" in link
    filtered = client.get("/search?q=alpha&origin=local").text
    assert '<span class="sf-filter-count">1</span>' in filtered
    assert "hidden" not in filtered.split('<a class="sf-filter-reset"', 1)[1].split(">", 1)[0]


def _run_node(script):
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required")
    result = subprocess.run(
        [node, "-e", "const assert = require('node:assert/strict');\n" + script],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_search_date_presets_use_the_workspace_day():
    source = (STATIC / "js/surfaces.js").read_text(encoding="utf-8")
    start = source.index("const today = new Intl.DateTimeFormat")
    code = source[start : source.index("if (preset.value === 'today')", start)]
    # 01:30 on 27 December in Taipei is still the 26th in UTC.
    _run_node(
        """
const RealDate = Date;
globalThis.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : ['2026-12-26T17:30:00Z'])); }
};
const days = (zone) => { const range = {dataset: {timezone: zone}}; """
        + code
        + """ return [day(0), day(6), day(29)]; };
assert.deepEqual(days('Asia/Taipei'), ['2026-12-27', '2026-12-21', '2026-11-28']);
assert.deepEqual(days('America/Los_Angeles'), ['2026-12-26', '2026-12-20', '2026-11-27']);
"""
    )


def test_a_background_refresh_keeps_the_chosen_retry_model():
    page = (STATIC.parent / "templates/detail.html").read_text(encoding="utf-8")
    start = page.index("const picked = body.querySelector")
    code = page[start : page.index("body = updated;", start)]
    _run_node(
        """
const form = (values, chosen) => {
  const radios = values.map(value => ({value, checked: value === chosen}));
  return {radios, replaceWith() {}, querySelectorAll: () => radios,
          querySelector: () => radios.find(radio => radio.checked)};
};
const refresh = (body, updated) => { """
        + code
        + """ return updated.radios.filter(radio => radio.checked).map(radio => radio.value); };
assert.ok(refresh(form(['small', 'base'], 'base'), form(['small', 'base'], 'small')).includes('base'));
// No longer offered: the server's default stands.
assert.deepEqual(refresh(form(['small', 'base'], 'small'), form(['base'], 'base')), ['base']);
assert.deepEqual(refresh(form([], null), form(['small', 'base'], 'small')), ['small']);
"""
    )


def test_home_and_status_do_not_overstate_success_or_retry_limits(monkeypatch, tmp_path):
    from localplaud.db.models import StageName, StageRun, StageStatus
    from localplaud.db.session import session_scope

    client = _client(monkeypatch, tmp_path)
    with session_scope() as session:
        _library(session, limited=("done", None))
        session.add(StageRun(file_id="limited", stage=StageName.align, status=StageStatus.degraded))
    assert "All recordings processed cleanly." not in client.get("/home").text
    status = client.get("/status").text
    assert "After 5 failures" in status and "every 24h" in status
    from localplaud.config import get_settings

    monkeypatch.setattr(get_settings().pipeline, "retry_exhausted_interval_seconds", 0)
    assert "manual resume" in client.get("/status").text


def test_share_chapter_plays_and_scrolls():
    page = (STATIC.parent / "templates/share.html").read_text()
    player = page[page.index("const audio=document.getElementById('shared-audio')"):]
    player = player[:player.index("const buttons=entries.map")]
    import re

    _run_node("""
const audioMock = {addEventListener(){}, play(){played++; return Promise.resolve();}};
const bodyMock = {querySelectorAll:()=>[{textContent:'0:05 Chapter'}]};
const document = {getElementById:id=>id==='chapters-body'?bodyMock:audioMock,
  querySelector:()=>({querySelector:()=>audioMock}), addEventListener(){}};

const segments=[{dataset:{end:'10'},addEventListener(){},scrollIntoView(){scrolled++;}}];
let played=0, scrolled=0, chaptersHasItems=false;
const chaptersNav=true, transcriptPanel=null;
""" + re.sub(r"\{\{.*?\}\}", "'label'", player) + """
jumpTo(5);
assert.equal(audioMock.currentTime,5);
assert.equal(played,1);
assert.equal(scrolled,1);
} }
""")

def test_attention_resume_leaves_missing_audio_failures_intact(monkeypatch, tmp_path):
    from datetime import UTC, datetime

    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import session_scope

    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(client.app.state, "managed_daemon", True, raising=False)
    with session_scope() as session:
        session.add(PlaudFile(
            id="gone", filename="Gone", status=FileStatus.error, error="keep this failure",
            audio_path=str(tmp_path / "missing.wav"), pipeline_next_retry_at=datetime.now(UTC),
        ))
    for preview in (True, False):
        plan = client.post("/api/files/reprocess-all", json={
            "statuses": ["error"], "include_trash": False, "automatic_only": True, "dry_run": preview,
        }).json()
        assert plan["queued"] == 0 and plan["no_audio"] == 1
    with session_scope() as session:
        recording = session.get(PlaudFile, "gone")
        assert recording.status == FileStatus.error and recording.error == "keep this failure"
    assert "retry scheduled" not in client.get("/").text
