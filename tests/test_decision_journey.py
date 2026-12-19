"""Synthetic Ask controller acceptance. Never dispatch ASR, an LLM or a real embedder."""

from __future__ import annotations

import json
import wave
from threading import Event
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest
from sqlalchemy import func, select

from localplaud.ask_threads import ask_in_thread, get_thread
from localplaud.db.models import (
    AccountUser,
    AskMessage,
    AskThread,
    Chunk,
    PlaudFile,
    Speaker,
    Transcript,
    TranscriptRevision,
)
from localplaud.db.session import init_db, session_scope
from localplaud.providers.service import preview_resolution
from localplaud.worker import qa
from localplaud.workspaces import ensure_user_workspace
from tests.test_accounts import client, create_user, login  # noqa: F401
from tests.test_ask_threads import _client
from tests.test_qa import _FakeEmbedder, _FakeLlm
from tests.workspace import set_ask_enabled

QUESTION = "上次決定五月上線，後來有改嗎？誰接下這件事？"
FIRST = "Aurora 決定五月上線。"
SECOND = "Aurora 上線改到六月。"


def seed_timeline(tmp_path, monkeypatch):
    monkeypatch.setattr(qa, "build_embedder", lambda _settings: _FakeEmbedder())
    monkeypatch.setattr(qa, "build_llm", lambda *_: pytest.fail("Unexpected generation"))
    with session_scope() as db:
        profile = preview_resolution(db).to_dict()
        for day, fid, excerpt, second in (
            (2, "later", SECOND, 4.75),
            (1, "early", FIRST, 8.25),
        ):
            audio = tmp_path / f"{fid}.wav"
            with wave.open(str(audio), "wb") as stream:
                stream.setparams((1, 2, 8000, 0, "NONE", "silent"))
                stream.writeframes(bytes(2 * 8000 * 20))
            row = PlaudFile(
                id=fid,
                filename=f"Aurora · {day}",
                audio_path=str(audio),
                duration_ms=20000,
                start_time_ms=1775000000000 + day * 86400000,
                status="done",
                origin="local",
            )
            db.add(row)
            db.flush()
            segments = [
                {"start": second, "end": second + 3, "speaker": "SPEAKER_00", "text": excerpt},
            ]
            raw = Transcript(
                file_id=fid,
                provider="synthetic",
                text=excerpt,
                segments=segments,
                has_speakers=True,
            )
            db.add(raw)
            db.add(Speaker(file_id=fid, key="SPEAKER_00"))
            db.flush()
            db.add(
                Chunk(
                    file_id=fid,
                    idx=0,
                    start=second,
                    end=second + 3,
                    text=excerpt,
                    speaker="SPEAKER_00",
                    input_transcript_id=raw.id,
                    input_transcript_source="local",
                    input_transcript_revision=0,
                    embedding=np.array([1, 0], dtype=np.float32).tobytes(),
                    dim=2,
                    resolved_profile_snapshot=profile,
                )
            )


@pytest.fixture
def web(monkeypatch, tmp_path):
    with_browser = _client(monkeypatch, tmp_path)
    set_ask_enabled(with_browser)
    seed_timeline(tmp_path, monkeypatch)
    return with_browser


def test_timeline_stream_follow_up_play_and_save(web, monkeypatch):
    response = web.post("/ask/stream", data={"q": QUESTION, "ui": "chat"})
    assert response.status_code == 200
    events = {
        block.splitlines()[0][7:]: json.loads(block.splitlines()[1][6:])
        for block in response.text.strip().split("\n\n")
        if block.startswith("event: ")
    }
    assert events["sources"] == {"passages": 2, "recordings": 2}, events
    done = events["done"]
    assert FIRST in done["html"] and SECOND in done["html"]
    thread_id = done["thread_id"]
    thread = get_thread(thread_id)
    message = thread["messages"][-1]
    assert thread["decision_tracking"] and message["model"] == "decision-rules/v1"
    assert "_evidence_fingerprint" not in str(thread)
    early, later = message["sources"]
    assert [early["decision"]["status"], later["decision"]["status"]] == ["decided", "rescheduled"]
    for item, fid, second in ((early, "early", 8.25), (later, "later", 4.75)):
        response = web.get(item["url"], follow_redirects=False)
        assert response.status_code == 303
        link = urlsplit(response.headers["location"])
        assert link.path == f"/file/{fid}"
        assert parse_qs(link.query)["t"] == [str(second)]
        assert web.get(link.geturl()).status_code == 200
        assert web.get(link.geturl().replace(str(second), "999")).status_code == 404
    follow = web.post("/ask", data={"q": "之後呢？", "thread_id": thread_id})
    assert follow.status_code == 200 and SECOND in follow.text
    note = web.post(f"/api/ask/messages/{message['id']}/save-note", json={})
    assert note.status_code == 201 and SECOND in note.text and later["url"] in note.text
    monkeypatch.setattr(qa, "build_llm", lambda *_: _FakeLlm())
    normal = ask_in_thread(QUESTION, thread_id=thread_id, decision_tracking=False)
    assert normal["messages"][-1]["content"] == "Grounded answer."
    assert not normal["decision_tracking"]


@pytest.mark.parametrize("mutation", ["revision", "body", "trash", "delete", "speaker", "chunk"])
def test_expired_references_do_not_republish_old_text(web, mutation):
    thread = ask_in_thread(QUESTION)
    message = thread["messages"][-1]
    link = message["sources"][1]["url"]
    target = web.get(link, follow_redirects=False).headers["location"]
    with session_scope() as db:
        recording = db.get(PlaudFile, "later")
        if mutation == "revision":
            db.add(TranscriptRevision(file_id="later", revision=1, text="Corrected", segments=[]))
        elif mutation == "body":
            recording.local_transcript.text = "Updated"
        elif mutation == "trash":
            recording.is_trash = True
        elif mutation == "delete":
            db.delete(recording)
        elif mutation == "speaker":
            db.scalar(select(Speaker).where(Speaker.file_id == "later")).display_name = "Alice"
        else:
            db.delete(db.scalar(select(Chunk).where(Chunk.file_id == "later")))
    for path in [link, target]:
        response = web.get(path, follow_redirects=False)
        assert (
            response.status_code == 303 and "citation_unavailable=1" in response.headers["location"]
        )
    history = web.get("/ask", params={"thread": thread["thread_id"]}).text
    assert FIRST in history and SECOND not in history and link not in history
    assert web.post(f"/api/ask/messages/{message['id']}/save-note", json={}).status_code == 409


def test_unavailable_audio_and_empty_scope(web):
    with session_scope() as db:
        db.get(PlaudFile, "later").audio_path = None
    thread = ask_in_thread("追蹤決策 Aurora", retrieval_scope={"file_ids": ["later"]})
    [source] = thread["messages"][-1]["sources"]
    assert source["file_id"] == "later" and not source["audio_available"]
    assert web.get(source["url"]).status_code == 200
    empty = ask_in_thread("Track decisions on nonexistentproject", decision_tracking=True)
    assert not empty["messages"][-1]["sources"]
    assert "No matching" in empty["messages"][-1]["content"]


def test_cancel_and_limits_do_not_leave_turns(web, monkeypatch):
    from localplaud.providers.usage import CostPolicyError

    stop = Event()
    with qa.ask_stream_hooks(on_sources=lambda _: stop.set(), cancel=stop):
        with pytest.raises(qa.AskCancelled):
            ask_in_thread(QUESTION)
    for path in ("/ask", "/ask/stream"):
        response = web.post(path, data={"q": "問" * 4001, "decision_tracking": "true"})
        assert "4,000" in response.text

    def deny(*args, **kwargs):
        raise CostPolicyError("limit reached")

    monkeypatch.setattr(qa, "_candidate_cost", deny)
    denied = web.post("/ask", data={"q": QUESTION, "ui": "chat"})
    assert "cost limit" in denied.text
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(AskMessage)) == 0
        assert db.scalar(select(func.count()).select_from(AskThread)) == 0


def test_other_account_cannot_resolve_or_continue(client, tmp_path, monkeypatch):  # noqa: F811
    init_db()
    owner = create_user("sky", role="owner")
    member = create_user("member")
    with session_scope() as db:
        assert ensure_user_workspace(db, db.get(AccountUser, owner)) == 1
        ensure_user_workspace(db, db.get(AccountUser, member))
    seed_timeline(tmp_path, monkeypatch)
    login(client, "sky")
    thread = ask_in_thread(QUESTION)
    message = thread["messages"][-1]
    url = message["sources"][0]["url"]
    location = client.get(url).headers["location"]
    login(client, "member")
    assert client.get(url).status_code == 404
    assert client.get(location).status_code == 404
    assert client.post(f"/api/ask/messages/{message['id']}/save-note", json={}).status_code == 404
    assert (
        client.post("/ask", data={"q": QUESTION, "thread_id": thread["thread_id"]}).status_code
        == 404
    )
    assert FIRST not in client.get("/ask", params={"thread": thread["thread_id"]}).text
    assert FIRST not in client.post("/ask/stream", data={"q": QUESTION}).text


def test_partial_answer_keeps_whole_claims_and_paired_references(web, monkeypatch):
    from localplaud.worker import decisions

    original = decisions.track_decisions

    def many(*args):
        first, last = original(*args)
        # Isolate the publisher's bounds from linguistic ranking on a tiny library.
        return [
            dict(first, decision=dict(first["decision"], possible_conflict=True)) for _ in range(20)
        ] + [last]

    monkeypatch.setattr(decisions, "track_decisions", many)
    limited = ask_in_thread(QUESTION)["messages"][-1]
    assert "Partial" in limited["content"]
    assert len(limited["sources"]) == 20
    assert all(row["decision"]["quote"] == FIRST for row in limited["sources"][:-1])
    assert limited["sources"][-1]["decision"]["quote"] == SECOND
    assert not any(row["decision"].get("possible_conflict") for row in limited["sources"])

    def too_long(*args):
        first = original(*args)[0]
        return [dict(first, text="x" * 8001, decision=dict(first["decision"], quote="x" * 8001))]

    monkeypatch.setattr(decisions, "track_decisions", too_long)
    limited = ask_in_thread(QUESTION)["messages"][-1]
    assert not limited["sources"] and "Partial" in limited["content"]


def test_cancel_during_commit_releases_claim_and_allows_retry(web, monkeypatch):
    cancel = Event()
    original = qa.validate_evidence_fingerprints
    count = 0

    def interrupt(*args):
        nonlocal count
        count += 1
        original(*args)
        if count == 2:
            cancel.set()

    monkeypatch.setattr(qa, "validate_evidence_fingerprints", interrupt)
    with qa.ask_stream_hooks(cancel=cancel), pytest.raises(qa.AskCancelled):
        ask_in_thread(QUESTION)
    with session_scope() as db:
        assert not db.scalar(select(AskThread))
    retry = ask_in_thread(QUESTION)
    assert len(retry["messages"]) == 2
    assert len(retry["messages"][-1]["sources"]) == 2


def test_expired_folder_membership_and_reused_link(web):
    from localplaud.db.models import Folder

    with session_scope() as db:
        folder = Folder(name="Launch")
        db.add(folder)
        db.flush()
        folder_id = folder.id
        db.get(PlaudFile, "early").folder_id = folder_id
    thread = ask_in_thread(QUESTION, retrieval_scope={"folder_id": folder_id})
    [source] = thread["messages"][-1]["sources"]
    with session_scope() as db:
        db.get(PlaudFile, "early").folder_id = None
    expired = web.get(source["url"], follow_redirects=False)
    assert "citation_unavailable=1" in expired.headers["location"]
    assert FIRST not in str(get_thread(thread["thread_id"]))


@pytest.mark.parametrize(
    "field, replacement", [("segment_index", 7), ("start", 12.0), ("text", "Wrong quote")]
)
def test_mismatched_saved_citation_is_suppressed(web, field, replacement):
    thread = ask_in_thread(QUESTION)
    message = thread["messages"][-1]
    with session_scope() as db:
        saved = db.get(AskMessage, message["id"])
        first, later = saved.sources
        saved.sources = [first, {**later, field: replacement}]
    [first, unavailable] = get_thread(thread["thread_id"])["messages"][-1]["sources"]
    assert first["decision"]["quote"] == FIRST
    assert unavailable["unavailable"]
    assert SECOND not in str(unavailable)
    response = web.get(message["sources"][1]["url"], follow_redirects=False)
    assert "citation_unavailable=1" in response.headers["location"]


@pytest.mark.parametrize(
    "question",
    [
        "上次會議決定了什麼？之後要做哪些事？",
        "我們決定採用哪個供應商？之後的預算怎麼分？",
        "老闆拍板的方案之後誰接手比較好？給我建議",
        "What decisions were made recently?",
        "決定好的事情之後取消會怎樣？請解釋公司政策",
        "決定要不要買新的筆電，後來有改變想法的理由有哪些？",
    ],
)
def test_general_questions_still_use_ordinary_ask(web, monkeypatch, question):
    monkeypatch.setattr(qa, "build_llm", lambda *_: _FakeLlm())
    chat = ask_in_thread(question)
    assert not chat["decision_tracking"]
    assert chat["messages"][-1]["content"] == "Grounded answer."
    # The dated question introduces its own subject even in an ordinary thread.
    decision = ask_in_thread(QUESTION, thread_id=chat["thread_id"])
    assert decision["decision_tracking"]
    assert [s["text"] for s in decision["messages"][-1]["sources"]] == [FIRST, SECOND]


def test_changed_evidence_is_not_a_provider_outage(web, monkeypatch):
    def change(*args):
        raise qa.AskEvidenceChanged("stale")

    monkeypatch.setattr(qa, "validate_evidence_fingerprints", change)
    for path in ("/ask", "/ask/stream"):
        reply = web.post(path, data={"q": QUESTION})
        assert "Decision source could not be verified" in reply.text
        assert "provider" not in reply.text
    with session_scope() as db:
        assert not db.scalar(select(AskThread))


def test_question_prefill_limit_and_whitespace(web):
    assert web.get("/ask", params={"q": "x" * 4001}).status_code == 422
    assert web.get("/ask", params={"q": " " + "x" * 4000 + " "}).status_code == 200
    assert web.post("/ask", data={"q": " " * 4100 + QUESTION}).status_code == 200


def test_answer_budget_prioritizes_newest_change_in_real_retrieval(web):
    with session_scope() as db:
        recording = db.get(PlaudFile, "early")
        source = recording.local_transcript
        chunk = db.scalar(select(Chunk).where(Chunk.file_id == "early"))
        parts = [
            {
                "start": i / 2,
                "end": (i + 1) / 2,
                "text": f"Aurora 提議方案 {i}。",
                "speaker": "SPEAKER_00",
            }
            for i in range(24)
        ]
        source.segments = parts
        source.text = chunk.text = " ".join(p["text"] for p in parts)
        chunk.start, chunk.end = 0, parts[-1]["end"]
    answer = ask_in_thread("追蹤決策 Aurora")["messages"][-1]
    assert "Partial" in answer["content"]
    assert len(answer["sources"]) == 20
    assert answer["sources"][0]["text"] == "Aurora 提議方案 5。"
    assert answer["sources"][-1]["text"] == SECOND

@pytest.mark.parametrize("query", [
    "決定五月上線，後來延期了嗎？",
    "拍板的方案之後延後了嗎？",
    "上次決定的上線日期，後來誰接手？",
])
def test_explicit_change_question_routing(web, query):
    assert ask_in_thread(query)["decision_tracking"]


def test_reported_change_has_separate_checked_links_and_warning_in_history_and_notes(web):
    before = "Aurora 決定五月上線，"
    after = "後來 PM 決定延到七月，由 Bob 接手。"
    with session_scope() as db:
        transcript = db.get(PlaudFile, "later").local_transcript
        chunk = db.scalar(select(Chunk).where(Chunk.file_id == "later"))
        transcript.text = chunk.text = before + after
        words = [
            {"text": before, "start": 4.75, "end": 5.5},
            {"text": after, "start": 5.75, "end": 7.75},
        ]
        transcript.segments = [dict(transcript.segments[0], text=chunk.text, words=words)]
    thread = ask_in_thread(QUESTION)
    saved = get_thread(thread["thread_id"])["messages"][-1]
    earlier, changed = saved["sources"][-2:]
    assert earlier["text"] == before and changed["text"] == after
    assert changed["decision"]["unlinked"] and changed["decision"]["owner"] == "Bob"
    for key, seconds in (("url", "5.75"), ("context_url", "4.75")):
        target = web.get(changed[key], follow_redirects=False)
        assert target.status_code == 303
        assert parse_qs(urlsplit(target.headers["location"]).query)["t"] == [seconds]
    notice = "This excerpt may refer to a different project."
    assert notice in web.get("/ask", params={"thread": thread["thread_id"]}).text
    note = web.post(f"/api/ask/messages/{saved['id']}/save-note", json={})
    assert note.status_code == 201 and notice in note.text
