"""Synthetic Ask fragments: ordinary, streamed and restored decision conversations."""

from __future__ import annotations

import pytest

from tests.test_surfaces import _client, _seed_transcript, _sse_events

SUMMARY = "Partial decision timeline · Narrow the question or filters to see more."
STALE = "Some decision sources changed or are no longer available. Ask again to refresh."
EMPTY = "No matching decisions found in the indexed transcripts. Try a project name or a different scope."


def _source(index=1):
    path = f"/ask/decisions/demo/12/{index}"
    return {
        "target": "transcript",
        "file_id": "r3",
        "filename": "Release <planning>",
        "speaker_key": "SPEAKER_01",
        "speaker": "SPEAKER_01",
        "text": "Text outside the cited sentence",
        "segment_index": 0,
        "start": 7.5,
        "end": 9,
        "audio_available": True,
        "recorded_at_ms": 1_767_225_600_000,
        "recorded_at": "2026-01-01T00:00:00+00:00",
        "url": path,
        "context_url": path + "/context",
        "decision": {
            "status": "rescheduled",
            "relation": "refutes",
            "quote": "Atlas moved to June. <b>not HTML</b> [2]",
            "context_quote": "The Atlas launch was due in May.",
            "context_start": 0,
            "possible_conflict": True,
            "mentioned_date": "May",
            "deadline": "June",
            "owner": None,
        },
    }


def _thread(sources, content=SUMMARY):
    return {
        "thread_id": "demo",
        "decision_tracking": True,
        "title": "Atlas",
        "messages": [
            {"role": "user", "content": "Atlas?"},
            {
                "role": "assistant",
                "id": 12,
                "decision_tracking": True,
                "content": content,
                "sources": sources,
            },
        ],
    }


@pytest.mark.parametrize("ui", ["chat", "legacy", "stream", "history"])
def test_all_library_surfaces_render_checked_decision_links(monkeypatch, tmp_path, ui):
    client = _client(monkeypatch, tmp_path)
    thread = _thread([_source(i) for i in range(1, 8)])
    monkeypatch.setattr("localplaud.ask_threads.get_thread", lambda *_a, **_kw: thread)

    def answer(*_a, **kwargs):
        assert kwargs["decision_tracking"] is True
        return thread

    monkeypatch.setattr("localplaud.ask_threads.ask_in_thread", answer)
    data = {"q": "Atlas?", "decision_tracking": "true", "ui": "chat"}
    if ui == "history":
        html = client.get("/ask?thread=demo").text
        assert "data-sf-decisions checked" in html
    elif ui == "stream":
        events = _sse_events(client.post("/ask/stream", data=data).text)
        assert events[-1][0] == "done"
        html = events[-1][1]["html"]
    else:
        html = client.post("/ask", data=data | {"ui": ui}).text
    assert "Partial decision timeline" in html
    assert 'id="decision-12-7"' in html
    assert 'href="/ask/decisions/demo/12/7"' in html
    assert 'href="/ask/decisions/demo/12/7/context"' in html
    assert 'href="/file/r3' not in html
    assert "Play from 0:07" in html and "Play context from 0:00" in html
    assert "Contrary evidence" in html and "Rescheduled" in html
    assert "Date mentioned · May" in html and "Deadline · June" in html
    assert "Responsible person · Unknown" in html and "SPEAKER_01" not in html
    assert "Dates may conflict" in html
    assert "Text outside the cited sentence" not in html
    assert "&lt;b&gt;not HTML&lt;/b&gt; [2]" in html
    assert html.count('class="sf-cite" data-cite="2"') == (0 if ui == "legacy" else 1)


@pytest.mark.parametrize("ui", ["chat", "legacy"])
def test_stale_partial_and_no_answer_have_no_unsafe_actions(monkeypatch, tmp_path, ui):
    client = _client(monkeypatch, tmp_path)
    data = {"q": "Atlas?", "ui": ui}
    expired = {"target": "transcript", "unavailable": True, "decision": {"status": "unavailable"}}
    valid = _source(2) | {"audio_available": False}
    thread = _thread([expired, valid], STALE)
    monkeypatch.setattr("localplaud.ask_threads.ask_in_thread", lambda *_a, **_kw: thread)
    html = client.post("/ask", data=data).text
    assert "This citation has expired" in html and "Audio unavailable" in html
    assert 'href="/ask/decisions/demo/12/2"' in html and "Open transcript at 0:07" in html
    assert "/ask/decisions/demo/12/1" not in html
    assert "data-decision-play" not in html and "Save as note" not in html
    thread = _thread([], EMPTY)
    html = client.post("/ask", data=data).text
    assert EMPTY in html and "Save as note" not in html and "data-decision-link" not in html


def test_read_only_recording_without_audio_never_preloads_cloud_media(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    _seed_transcript()
    monkeypatch.setattr("localplaud.ask_threads.decision_citation", lambda *_a, **_kw: _source())
    detail = client.get("/ask/decisions/demo/12/1")
    assert detail.status_code == 200
    assert 'href="/ask?thread=demo#decision-12-1"' in detail.text
    assert 'data-decision-segment="0"' in detail.text
    assert 'data-decision-path="/ask/decisions/demo/12/1"' in detail.text
    assert "Audio unavailable" in detail.text
    assert '<audio id="player"' not in detail.text
    assert 'id="waveform"' not in detail.text
    assert "data-sf-decisions" not in detail.text


def test_traditional_chinese_timeline_uses_workspace_time(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    preferences = client.get("/api/preferences/workspace").json()
    settings = preferences | {"timezone": "Asia/Taipei", "locale": "zh-Hant-TW", "hour_cycle": "24"}
    assert client.put("/api/preferences/workspace", json=settings).status_code == 200
    thread = _thread([_source()])
    monkeypatch.setattr("localplaud.ask_threads.get_thread", lambda *_a, **_kw: thread)
    html = client.get("/ask?thread=demo").text
    for value in (
        "決策追蹤",
        "已改期",
        "本段講者 · 不明",
        "反駁片段",
        "錄製時間 <time",
        "2026年01月01日 · 08:00",
    ):
        assert value in html
