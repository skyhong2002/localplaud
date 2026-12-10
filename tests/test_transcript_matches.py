"""Note passage -> transcript lookup for the recording workspace.

Notes keep no stored citations, so "Find in transcript" ranks paragraphs of the
transcript the reader is viewing by shared wording. These tests pin the
matcher's behaviour on mixed Mandarin/English text and the endpoint's
read-only, revision-aware contract.
"""

from __future__ import annotations

from localplaud.source_match import match_segments, tokens

SEGMENTS = [
    {"text": "我先確認一下大家手上的版本。", "start": 1.0, "end": 4.0, "speaker": "SPEAKER_00"},
    {"text": "遷移失敗會保留舊資料庫，下次啟動自動重試，最多三次。", "start": 30.0, "end": 36.0,
     "speaker": "SPEAKER_01"},
    {"text": "我先確認一下大家手上的版本。", "start": 40.0, "end": 43.0, "speaker": "SPEAKER_00"},
    {"text": "I will own the Android push regression suite by January ninth.", "start": 60.0,
     "end": 66.0, "speaker": "SPEAKER_02"},
    {"text": "客服這邊需要在一月十五號前拿到 FAQ 初稿。", "start": 90.0, "end": 95.0,
     "speaker": "SPEAKER_03"},
]


def test_tokens_mix_cjk_bigrams_latin_words_and_numerals():
    assert tokens("遷移失敗") == ["遷移", "移失", "失敗"]
    assert "android" in tokens("Android 推播")
    # Chinese numerals meet Arabic digits, so 一月十五號 can match "1 月 15 日".
    assert "15" in tokens("一月十五號") and "15" in tokens("1 月 15 日")
    # Markdown emphasis and list markers carry no evidence.
    assert tokens("- **決議**：先顯示") == tokens("決議：先顯示")


def test_paraphrased_note_finds_the_supporting_paragraph():
    matches = match_segments("遷移失敗時保留舊資料庫，下次啟動自動重試，最多三次", SEGMENTS)
    assert matches[0]["index"] == 1
    assert matches[0]["start"] == 30.0 and matches[0]["coverage"] > 0.7

    faq = match_segments("客服需在 1 月 15 日前取得 FAQ 初稿", SEGMENTS)
    assert faq[0]["index"] == 4


def test_english_passage_and_unrelated_text():
    assert match_segments("Android push regression suite owner", SEGMENTS)[0]["index"] == 3
    # Nothing convincing: an empty list, never a forced guess.
    assert match_segments("預算核銷流程與發票", SEGMENTS) == []
    assert match_segments("", SEGMENTS) == []
    assert match_segments("任何文字", []) == []


def test_repeated_filler_ranks_below_distinctive_evidence_and_neighbours_collapse():
    segments = [
        {"text": "好，那我們就照這個範圍走。", "start": float(i), "end": float(i) + 1}
        for i in range(20)
    ] + [{"text": "範圍限定通知中心與資料遷移。", "start": 99.0, "end": 101.0}]
    matches = match_segments("範圍限定為通知中心、資料遷移", segments, limit=3)
    assert matches[0]["index"] == 20
    indexes = [item["index"] for item in matches]
    assert all(abs(a - b) > 1 for a in indexes for b in indexes if a != b)


def _client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import localplaud.db.session as db_session
    from localplaud.config import get_settings

    monkeypatch.setenv("LOCALPLAUD_STORE__DATABASE_URL", f"sqlite:///{tmp_path / 'm.db'}")
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_Session", None)
    get_settings(reload=True)
    from localplaud.api.app import app
    from localplaud.db.session import init_db

    init_db()
    return TestClient(app)


def _seed():
    from localplaud.db.models import FileStatus, PlaudFile, Speaker, Transcript, TranscriptRevision
    from localplaud.db.session import session_scope

    with session_scope() as s:
        s.add(PlaudFile(id="m1", filename="Release check", status=FileStatus.done,
                        duration_ms=600000, start_time_ms=1783582737000))
        s.flush()
        raw = Transcript(file_id="m1", provider="faster-whisper", model="large-v3-turbo",
                         language="zh", has_speakers=True, source="local",
                         text="\n".join(seg["text"] for seg in SEGMENTS), segments=SEGMENTS)
        s.add(raw)
        s.flush()
        corrected = [dict(seg) for seg in SEGMENTS]
        corrected[1] = corrected[1] | {"text": "回滾使用 server 端開關，十五分鐘內生效。"}
        s.add(TranscriptRevision(file_id="m1", base_transcript_id=raw.id, revision=1,
                                 source="local", segments=corrected, has_speakers=True,
                                 text="\n".join(seg["text"] for seg in corrected),
                                 kind="user_edit", note="edited segment 2"))
        s.add(Speaker(file_id="m1", key="SPEAKER_01", display_name="陳志豪"))


def test_endpoint_reads_the_viewed_revision_and_names_speakers(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    _seed()
    url = "/api/files/m1/transcript-matches"

    corrected = client.get(url, params={"text": "回滾使用 server 開關，15 分鐘內生效"})
    assert corrected.status_code == 200
    body = corrected.json()
    assert body["view"] == "corrected" and body["revision"] == 1
    assert body["matches"][0]["index"] == 1
    assert body["matches"][0]["speaker"] == "陳志豪"
    assert body["matches"][0]["speaker_key"] == "SPEAKER_01"

    # The raw view still holds the original wording of the same paragraph.
    raw = client.get(url, params={"text": "遷移失敗會保留舊資料庫", "view": "raw"}).json()
    assert raw["view"] == "raw" and raw["matches"][0]["index"] == 1
    # The corrected text no longer says it, so the corrected view finds nothing there.
    assert all(m["index"] != 1 for m in client.get(url, params={"text": "遷移失敗會保留舊資料庫"})
               .json()["matches"])


def test_endpoint_validates_input(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    _seed()
    assert client.get("/api/files/m1/transcript-matches", params={"text": "  "}).status_code == 422
    assert client.get("/api/files/m1/transcript-matches",
                      params={"text": "x", "view": "bogus"}).status_code == 422
    assert client.get("/api/files/nope/transcript-matches",
                      params={"text": "版本"}).status_code == 404
    assert client.get("/api/files/m1/transcript-matches",
                      params={"text": "版本", "revision": 9}).status_code == 404


def test_workspace_offers_find_in_transcript_and_return_only_with_notes(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    _seed()
    page = client.get("/file/m1").text
    # No notes yet: nothing to come back to, so no hint, dialog, or return button.
    assert "data-source-hint" not in page and "ws-source-dialog" not in page
    assert "data-return-note" not in page

    from localplaud.db.models import Summary
    from localplaud.db.session import session_scope

    with session_scope() as s:
        s.add(Summary(file_id="m1", template="plaud-meeting-minutes", title="Release check",
                      content_md="## 決議\n- 遷移失敗時保留舊資料庫", source="local",
                      input_transcript_revision=1, input_transcript_source="local"))
    page = client.get("/file/m1?tab=notes").text
    assert "data-source-hint" in page
    assert 'id="ws-source-dialog"' in page
    assert "data-return-note" in page
    assert 'id="ws-source-strings"' in page
    # The note body itself is unchanged: no citation links are injected into prose.
    assert "/transcript-matches" not in page.split('id="ws-source-strings"')[0]
