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
