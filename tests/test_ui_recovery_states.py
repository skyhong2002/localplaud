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
    from localplaud.db.session import session_scope

    with session_scope() as session:
        _library(session, stuck=("processing", 600), fresh=("processing", 1), broken=("error", None))
    attention = client.get("/?state=attention").text
    assert 'data-file-id="stuck"' in attention and 'data-file-id="broken"' in attention
    assert 'data-file-id="fresh"' not in attention
    # The bulk action resumes failed recordings only, and says how many.
    assert "<strong>1 recordings did not finish processing" in attention
    active = client.get("/?state=active").text
    assert 'data-file-id="fresh"' in active and 'data-file-id="stuck"' not in active
    home = client.get("/home").text
    assert '<strong class="ops-attn">2</strong>' in home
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
    from localplaud.providers.hardware import _install_commands

    assert _install_commands(["ffmpeg", "mlx_whisper"], "Darwin") == [
        "brew install ffmpeg",
        "uv sync --inexact --extra mlx",
    ]
    assert _install_commands(["faster_whisper", "ctranslate2_cuda"], "Linux") == [
        "uv sync --inexact --extra cuda"
    ]
