"""Offline, synthetic decision evidence. No inference, accounts, or audio."""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy import select

from localplaud.db.models import Chunk, PlaudFile, Speaker, Transcript, TranscriptRevision
from localplaud.db.session import session_scope
from localplaud.db.tenancy import workspace_scope
from localplaud.providers.service import preview_resolution
from localplaud.worker import qa
from localplaud.worker.decisions import (
    expand_context,
    rank_candidates,
    retrieval_query,
    track_decisions,
)
from tests.test_qa import _fresh_db


def _hit(text, fid="one", start=1.25, **kwargs):
    return {
        "file_id": fid,
        "start": start,
        "end": start + 2,
        "text": text,
        "speaker_key": "SPEAKER_00",
        "target": "transcript",
        **kwargs,
    }


@pytest.mark.parametrize(
    "text, expected",
    [
        ("撤回原提案。", "withdrawn"),
        ("提議取消。", "proposed"),
        ("尚未同意。", "unresolved"),
        ("無法確認。", "unresolved"),
        ("不確定是否取消。", "unresolved"),
        ("尚未指派負責人。", "unresolved"),
        ("不是五月，改到六月。", "rescheduled"),
        ("決定改為紅色。", "decided"),
        ("沒有改到六月。", "contradicted"),
        ("沒有要取消。", "contradicted"),
        ("不是取消。", "contradicted"),
        ("並非延期。", "contradicted"),
        ("上線被否決。", "contradicted"),
        ("提案放在桌上。", None),
        ("接下來需要排程。", None),
        ("何時延期", None),
        ("不是五月。", "contradicted"),
        ("was not approved.", "contradicted"),
        ("was not cancelled.", "contradicted"),
        ("proposal was withdrawn.", "withdrawn"),
        ("was proposed for May.", "proposed"),
        ("如果改期就取消。", None),
        ("負責人是誰", None),
        ("改到六月了嗎？", None),
        ("might be approved.", None),
    ],
)
def test_never_promote_denials_or_hypotheticals(text, expected):
    hit = _hit("Atlas " + text)
    events = track_decisions("Atlas", [hit])
    assert [row["decision"]["status"] for row in events] == ([expected] if expected else [])
    for event in events:
        assert event["decision"]["quote"] in hit["text"]
        assert event["decision"]["owner"] is None


def test_dates_are_literal_not_recording_dates_or_inferred_deadlines():
    question = "Aurora 專案有哪些決策？"
    before = _hit("Aurora 提議五月上線。", "before", recorded_at="2026-04-02T02:00:00+08:00")
    after = _hit(
        "Aurora 由小林負責，會中提到三月，截止日期為六月十日。",
        "after",
        recorded_at="2026-04-01T20:00:00Z",
    )
    unknown = _hit("Aurora 決定五月上線。", "undated")
    events = track_decisions(question, [after, before, after, unknown])
    assert [e["file_id"] for e in events] == ["before", "after", "undated"]
    assert events[0]["decision"]["deadline"] is None
    assert events[1]["decision"]["deadline"] == "六月十日"
    assert events[1]["decision"]["mentioned_date"] == "三月"
    assert events[1]["decision"]["owner"] == "小林"
    assert not any(e["decision"].get("possible_conflict") for e in events)


def test_same_assertion_different_dates_flags_both_without_inventing_a_supersession():
    hits = [_hit("Atlas 決定五月上線。"), _hit("Atlas 決定六月上線。", "two")]
    events = track_decisions("Atlas 何時上線？", hits)
    assert len(events) == 2
    for event in events:
        assert event["decision"]["status"] == "decided"
        assert event["decision"]["possible_conflict"] is True


def test_unqualified_may_launch_never_merges_other_named_projects():
    question = "上次決定五月上線，後來有改嗎？誰接下這件事？"
    hits = [
        _hit("A 專案決定五月上線。"),
        _hit("B 專案決定七月上線。", "two"),
        _hit("A 專案改到六月。", "three"),
        _hit("A 專案由小林負責。", "four"),
    ]
    events = track_decisions(question, hits)
    assert {row["file_id"] for row in events} == {"one", "three", "four"}
    assert next(e for e in events if e["file_id"] == "four")["decision"]["owner"] == "小林"
    assert track_decisions(question, [*hits, _hit("B 專案決定五月上線。", "five")]) == []
    generic = _hit("我們決定五月上線。")
    assert [row["file_id"] for row in track_decisions(question, [generic, hits[1]])] == ["one"]


def test_follow_up_uses_neither_assistant_claims_nor_local_speaker_identity():
    history = [
        {"role": "user", "content": "北區 Nova 有哪些決定？"},
        {"role": "assistant", "content": "南區 Nova 由 Alice 負責。"},
    ]
    hits = [
        _hit("北區 Nova 決定上線。", speaker="Alice"),
        _hit("北區 Nova 我承諾完成。", "two"),
        _hit("南區 Nova 由 Alice 負責。", "three"),
        _hit("北區 Novax 由 Max 負責。", "four"),
    ]
    assert "Alice" not in retrieval_query("誰負責？", history)
    events = track_decisions("誰負責？", hits, history)
    assert [e["file_id"] for e in events] == ["one", "two"]
    assert all(e["decision"]["owner"] is None for e in events)
    assert track_decisions("誰負責？", hits, history[-1:]) == []


def test_no_topic_inheritance_across_files_or_gaps_or_a_different_project():
    topic = _hit("接著談 Atlas。", segment_index=0)
    skip = [
        _hit("我來負責。", "two", start=4),
        _hit("我來負責。", start=35, segment_index=1),
        _hit("我來負責。", start=7, segment_index=2),
        _hit("B 專案由小林負責。", start=4, segment_index=1),
        _hit("我來負責 B 專案。", start=4, segment_index=1),
        _hit("我來負責。", start=4, segment_index=1, target="user_note"),
    ]
    for hit in skip:
        assert track_decisions("Atlas", [topic, hit]) == []


def test_recording_diversity_precedes_repeated_matches_and_notes_are_never_candidates():
    def candidate(fid, text, source="local"):
        return {
            "kind": "transcript",
            "chunk": SimpleNamespace(
                file_id=fid,
                text=text,
                input_transcript_source=source,
                input_transcript_id=12,
                input_transcript_revision=0,
            ),
        }

    candidates = [
        candidate("offtopic", "Another project"),
        {"kind": "user_note", "chunk": None},
        candidate("excluded", "Atlas cancelled", "cloud"),
        candidate("long", "Atlas meeting"),
        candidate("long", "Atlas review"),
        candidate("short", "Atlas changed"),
    ]
    assert rank_candidates("Atlas", candidates, list(range(6)), 3) == [3, 5, 4]
    assert rank_candidates("Atlas", candidates, list(range(6)), 36) == [3, 5, 4]
    assert not rank_candidates("missing", candidates, list(range(6)), 36)


@pytest.fixture
def indexed(monkeypatch, tmp_path):
    _fresh_db(monkeypatch, tmp_path, name="evidence.db")
    segments = [
        dict(start=0, end=2, text="歡迎大家。", speaker="A"),
        dict(start=14.125, end=17, text="接著談 Atlas。", speaker="A"),
        dict(start=19.375, end=21, text="我來負責。", speaker="B"),
        dict(start=23, end=24, text="Atlas 改到六月。", speaker="A"),
    ]
    with session_scope() as session:
        profile = preview_resolution(session).to_dict()
        session.add(PlaudFile(id="r1", filename="meeting", start_time_ms=1234567890000))
        raw = Transcript(file_id="r1", provider="synthetic", segments=segments, source="local")
        session.add_all(
            [
                raw,
                Speaker(file_id="r1", key="A", display_name="Amelia"),
                Speaker(file_id="r1", key="B", display_name="Beth"),
            ]
        )
        session.flush()
        for idx, parts in enumerate([segments[:2], segments[2:3], segments[3:]]):
            session.add(
                Chunk(
                    file_id="r1",
                    idx=idx,
                    start=parts[0]["start"],
                    end=parts[-1]["end"],
                    text=" ".join(p["text"] for p in parts),
                    speaker=parts[0]["speaker"],
                    dim=2,
                    embedding=np.asarray([1, idx], dtype=np.float32).tobytes(),
                    input_transcript_id=raw.id,
                    input_transcript_source="local",
                    input_transcript_revision=0,
                    resolved_profile_snapshot=profile,
                )
            )

    def retrieve(scope=None):
        return qa.retrieve(
            "Atlas",
            top_k=1,
            query_vector=np.array([1, 0]),
            embedding_snapshot=profile,
            include_evidence_fingerprints=True,
            decision_tracking=True,
            retrieval_scope=scope,
        )

    return retrieve


def test_adjacent_chunk_has_own_proof_and_segment_time_even_in_merged_passages(indexed):
    seed = indexed()
    [answer] = track_decisions("Atlas", expand_context(seed, {}))
    assert answer["decision"]["quote"] == "我來負責。"
    assert answer["decision"]["owner"] is None
    assert answer["decision"]["context_quote"] == "接著談 Atlas。"
    assert answer["decision"]["context_start"] == 14.125
    assert answer["decision"]["context_segment_index"] == 1 and answer["segment_index"] == 2
    assert answer["start"] == 19.375 and answer["url"] == "/file/r1?t=19.375"
    assert answer["recorded_at"] == "2009-02-13T23:31:30+00:00"
    proof = answer["_evidence_fingerprint"]
    assert proof["chunk_id"] != seed[0]["_evidence_fingerprint"]["chunk_id"]
    with session_scope() as session:
        qa.validate_evidence_fingerprints(session, [json.loads(json.dumps(proof))])
    with workspace_scope(2):
        assert expand_context(seed, {}) == []


def test_speaker_filter_is_rechecked_for_every_neighbour(indexed):
    scope = {"speaker_name": "Amelia"}
    seed = indexed(scope)
    hits = expand_context(seed, scope)
    assert {hit["speaker"] for hit in hits} == {"Amelia"}
    assert track_decisions("Atlas", hits) == []
    assert expand_context(seed, {}) == []


@pytest.mark.parametrize("mutation", ["revision", "chunk", "trash", "canonical"])
def test_changed_seed_cannot_recover_neighbours(indexed, mutation):
    seed = indexed()
    with session_scope() as session:
        if mutation == "revision":
            session.add(TranscriptRevision(file_id="r1", revision=1, text="redacted", segments=[]))
        elif mutation == "chunk":
            session.scalar(select(Chunk).where(Chunk.idx == 0)).text = "replaced"
        elif mutation == "trash":
            session.get(PlaudFile, "r1").is_trash = True
        else:
            session.scalar(select(Transcript)).text = "changed"
    assert expand_context(seed, {}) == []


@pytest.mark.parametrize("invalid", ["corrected", "out-of-bounds", "overlap", "speaker", None])
def test_second_sentence_uses_exact_word_boundary_or_falls_back_to_segment(indexed, invalid):
    words = [
        {"text": "歡迎大家。", "start": 0, "end": 2},
        {"text": "Atlas ", "start": 14.125, "end": 15},
        {"text": "決定五月上線。", "start": 15, "end": 17},
    ]
    if invalid == "corrected":
        words[2]["text"] = "決定六月上線。"
    if invalid == "out-of-bounds":
        words[2]["end"] = 20
    if invalid == "overlap":
        words[1]["start"] = 1
    if invalid == "speaker":
        words[1]["speaker"] = "B"
    with session_scope() as db:
        raw = db.scalar(select(Transcript))
        chunk = db.scalar(select(Chunk).where(Chunk.idx == 0))
        chunk.text = "歡迎大家。Atlas 決定五月上線。"
        raw.segments = [
            dict(text=chunk.text, speaker="A", start=0, end=17, words=words),
            *raw.segments[2:],
        ]
    [event, followup] = track_decisions("Atlas", expand_context(indexed(), {}))
    expected = 0 if invalid else 14.125
    assert event["start"] == expected
    assert event["url"] == f"/file/r1?t={expected}"
    assert followup["decision"]["context_start"] == expected <= followup["start"]
    assert followup["decision"]["context_segment_index"] == 0
    assert followup["decision"]["context_quote"] == "Atlas 決定五月上線。"


def test_month_aliases_match_the_original_question_and_are_not_competing_dates():
    question = "上次決定五月上線，後來有改嗎？"
    hits = [_hit("Atlas 決定 5 月上線。"), _hit("Atlas 決定 May 上線。", "two")]
    events = track_decisions(question, hits)
    assert [e["decision"]["mentioned_date"] for e in events] == ["5 月", "May"]
    assert not any(e["decision"].get("possible_conflict") for e in events)


def test_short_negative_follow_up_has_context_but_a_new_named_project_does_not():
    topic = _hit("接著談 Atlas。")
    [event] = track_decisions("Atlas", [topic, _hit("沒有改到六月。", start=4)])
    assert event["decision"]["context_quote"] == topic["text"]
    assert event["decision"]["status"] == "contradicted"
    assert not track_decisions("Atlas", [topic, _hit("我來負責 Beta。", start=4)])
    assert not track_decisions("A 專案", [_hit("Beta approved a release.")])


@pytest.mark.parametrize(
    "text, status, owner",
    [
        ("Aurora 改到六月，由小林負責。", "rescheduled", "小林"),
        ("Aurora 提議改到六月，由小林負責。", "proposed", None),
        ("Aurora 上線尚未核准。", "unresolved", None),
        ("Aurora 提案於六月上線。", "proposed", None),
        ("Aurora was postponed to June, Alice will handle it.", "rescheduled", "Alice"),
    ],
)
def test_compound_handoffs_only_name_explicit_accepted_owners(text, status, owner):
    [event] = track_decisions("Aurora", [_hit(text)])
    assert event["decision"]["owner"] == owner
    assert event["decision"]["status"] == status


def test_simultaneous_segment_order_and_context_identity_follow_transcript():
    first = _hit("討論 Atlas。", start=2, segment_index=0)
    second = _hit("我來負責。", start=2, segment_index=1)
    second["end"] = 3
    [result] = track_decisions("Atlas", [second, first])
    assert result["segment_index"] == 1
    assert result["decision"]["context_segment_index"] == 0
    assert result["decision"]["context_start"] == result["start"] == 2


def test_unnamed_projects_are_not_asserted_to_be_the_same():
    hits = [_hit("我們決定五月上線。"), _hit("我們上線延期到七月。", "two")]
    events = track_decisions("上次決定五月上線，後來有改嗎？", hits)
    assert len(events) == 2
    assert all(row["decision"]["unlinked"] for row in events)
    assert not any(row["decision"].get("possible_conflict") for row in events)


def test_named_takeover_links_only_to_adjacent_context():
    hit = _hit("Apollo launch was postponed to June. Kevin took over.")
    first, second = track_decisions("Apollo", [hit])
    assert first["decision"]["status"] == "rescheduled"
    assert second["decision"]["owner"] == "Kevin"
    assert second["decision"]["context_quote"] == first["decision"]["quote"]
    assert not track_decisions("Apollo", [_hit("討論 Apollo。"), _hit("Kevin took over.", "two")])


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Apollo 提議改由 Amy 接手。", "proposed"),
        ("Apollo 團隊建議，改由 Amy 接手。", "proposed"),
        ("Apollo 並未由 Amy 接手。", "contradicted"),
        ("Apollo 上線沒有延期。", "decided"),
    ],
)
def test_qualified_assignments_and_nonchanges(text, expected):
    [hit] = track_decisions("Apollo", [_hit(text)])
    assert hit["decision"]["status"] == expected
    assert hit["decision"]["owner"] is None


def test_follow_up_chain_skips_an_intermediate_action_without_losing_the_project():
    hits = [_hit("Apollo 上線改到七月。"), _hit("Zeus 上線改到八月。", "two")]
    prior = [
        {"role": "user", "content": "Apollo 專案上線有改嗎？"},
        {"role": "assistant", "content": "Zeus 改到八月。"},
        {"role": "user", "content": "那上線呢？"},
    ]
    [row] = track_decisions("上線改到幾月？", hits, prior)
    assert row["decision"]["mentioned_date"] == "七月"
    assert retrieval_query("五月上線有改嗎？", prior) == "五月上線有改嗎？"


@pytest.mark.parametrize(
    "statement, status, owner, date",
    [
        ("Apollo 決定不延期。", "decided", None, None),
        ("Apollo 提議改到七月，改由 Bob 接手。", "proposed", None, "七月"),
        ("Apollo 延到七月，目前由 Bob 負責。", "rescheduled", "Bob", "七月"),
        ("Apollo 原先由 Ann 接手，現在由 Bob 負責。", "committed", "Bob", None),
        ("Apollo 去年取消過一次，這次決定五月上線，目前進度正常。", "decided", None, "五月"),
        ("Apollo 決定五月上線，目前進度正常。", "decided", None, "五月"),
        ("Apollo 取消了，現在大家專心做 Hera。", "cancelled", None, None),
        ("Apollo 我以為會延期，結果決定維持五月上線。", "decided", None, "五月"),
    ],
)
def test_trailing_comment_and_reassignment_preserve_the_current_claim(statement, status, owner, date):
    [event] = track_decisions("Apollo", [_hit(statement)])
    decision = event["decision"]
    assert decision["quote"] == statement
    fields = decision["status"], decision["owner"], decision["mentioned_date"]
    assert fields == (status, owner, date)


def test_project_in_trailing_comment_does_not_inherit_another_cancellation():
    hits = [_hit("Apollo 取消了，現在大家專心做 Hera。")]
    assert not track_decisions("Hera", hits)
    assert track_decisions("Apollo", hits)[0]["decision"]["status"] == "cancelled"
    hits = [_hit("Apollo 決定五月上線，目前四月進度正常。")]
    assert track_decisions("Apollo", hits)[0]["decision"]["mentioned_date"] == "五月"
    assert not track_decisions("四月上線後來有改嗎？", hits)


@pytest.mark.parametrize(
    "text, project, expected, month, owner",
    [
        ("Apollo 取消了，現在 Hera 由 Bob 接手。", "Hera", "committed", None, "Bob"),
        ("Apollo 取消了，現在 Hera 由 Bob 接手。", "Apollo", "cancelled", None, None),
        ("Apollo 決定五月上線，目前 Hera 延到七月。", "Apollo", "decided", "五月", None),
        ("Apollo 決定五月上線，目前 Hera 延到七月。", "Hera", "rescheduled", "七月", None),
        ("Apollo 延到七月，不是 Bob 負責，改由 Carol 接手。", "Apollo", "rescheduled", "七月", "Carol"),
        ("青山專案決定五月上線，目前紅河專案延期到七月。", "青山", "decided", "五月", None),
        ("青山專案決定五月上線，目前紅河專案延期到七月。", "紅河", "rescheduled", "七月", None),
    ],
)
def test_two_projects_and_denied_assignment_stay_with_their_own_action(
    text, project, expected, month, owner
):
    [event] = track_decisions(project, [_hit(text)])
    item = event["decision"]
    assert project in item["quote"] and item["quote"] in text
    assert (item["status"], item["mentioned_date"], item["owner"]) == (expected, month, owner)


@pytest.mark.parametrize("suffix", ["改到幾月", "改成什麼", "改為何時"])
def test_explicit_reschedule_is_tracked_without_matching_unrelated_verbs(suffix):
    from localplaud.ask_threads import _DECISION_INTENT

    assert _DECISION_INTENT.search(f"決定五月上線，後來{suffix}？")
    assert not _DECISION_INTENT.search("決定五月上線，後來改善流程的好處有哪些？")


def test_project_switch_uses_verified_word_time_and_keeps_question_guard():
    from localplaud.worker.decisions import _timed_statements, citation_matches

    first = "Apollo 取消了，"
    second = "現在 Hera 由 Bob 接手。"
    part = {
        "text": first + second, "start": 1.0, "end": 10.0, "segment_index": 0,
        "words": [
            {"text": first, "start": 1.0, "end": 4.0},
            {"text": second, "start": 5.5, "end": 10.0},
        ],
    }
    before, after = _timed_statements(part)
    assert before["text"] == first and after["text"] == second
    assert after["start"] == 5.5
    after["decision"] = {"quote": second}
    assert citation_matches([part], after)
    assert not track_decisions("Hera", [_hit("如果 Apollo 取消了，現在 Hera 由 Bob 接手嗎？")])
    assert not track_decisions("Hera", [_hit("聽說 Apollo 取消了，現在 Hera 由 Bob 接手。")])


@pytest.mark.parametrize(
    "action, expected, date, owner",
    [
        ("延期了，PM 決定改到七月。", "rescheduled", "七月", None),
        ("延期了，Sky 決定延到七月。", "rescheduled", "七月", None),
        ("決定五月上線，Bob 提議延到七月。", "proposed", "七月", None),
        ("延到七月，Bob 決定由 Carol 接手。", "rescheduled", "七月", "Carol"),
        ("決定五月上線，Carol 決定接手。", "committed", "五月", None),
        ("決定五月上線，Bob 決定六月交付。", "decided", "六月", None),
    ],
)
def test_role_or_person_announcing_an_action_does_not_start_a_new_project(action, expected, date, owner):
    text = "Apollo " + action
    [event] = track_decisions("Apollo", [_hit(text)])
    item = event["decision"]
    assert item["quote"] == text
    assert (item["status"], item["mentioned_date"], item["owner"]) == (expected, date, owner)


@pytest.mark.parametrize(
    "text, project, status, month, owner",
    [
        ("Apollo 取消了，Hera 決議七月上線。", "Hera", "decided", "七月", None),
        ("Apollo 取消了，Hera 決議七月上線。", "Apollo", "cancelled", None, None),
        ("Apollo 取消了，Hera 上線。", "Hera", None, None, None),
        ("Apollo 取消了，Hera 由 Carol Chen 接手。", "Hera", "committed", None, "Carol Chen"),
        ("Apollo 決定五月上線，Hera 決定六月上線。", "Apollo", "decided", "五月", None),
        ("Apollo 決定五月上線，Hera 決定六月上線。", "Hera", "decided", "六月", None),
        ("Apollo 延期了，Hera 提議六月上線。", "Hera", "proposed", "六月", None),
        ("Apollo 延期了，Hera 提議六月上線。", "Apollo", "rescheduled", None, None),
        ("Apollo 延期了，Hera 決定五月交付。", "Hera", "decided", "五月", None),
        ("聽說 Apollo 取消了，Hera 決議七月上線。", "Hera", None, None, None),
        ("如果 Apollo 取消了，Hera 決定六月上線嗎？", "Hera", None, None, None),
        ("Apollo 延期了，PM 決定改到七月上線。", "Apollo", "rescheduled", "七月", None),
    ],
)
def test_named_clauses_are_resolved_for_the_queried_subject(text, project, status, month, owner):
    results = track_decisions(project, [_hit(text)])
    if status is None:
        assert results == []
        return
    [event] = results
    item = event["decision"]
    assert item["quote"] in text and project in item["quote"]
    assert (item["status"], item["mentioned_date"], item["owner"]) == (status, month, owner)


def test_ambiguous_report_is_flagged_and_parallel_dates_are_kept_separate():
    [report] = track_decisions("Apollo", [_hit("Apollo 延期了，PM 決定改到七月。")])
    assert report["decision"]["unlinked"] is True
    for milestone in ("上線", "交付", "發布", "部署"):
        hits = [_hit(f"Apollo 決定五月{milestone}，Hera 決定六月{milestone}。")]
        for project, month in (("Apollo", "五月"), ("Hera", "六月")):
            [event] = track_decisions(project, hits)
            assert event["decision"]["mentioned_date"] == month
            assert project in event["decision"]["quote"]


@pytest.mark.parametrize(
    "clause",
    [f"{word} Hera 決定六月上線" for word in (
        "後來", "然後", "接著", "同時", "不過", "另一方面", "那", "還有", "以及", "所以", "除此之外"
    )] + ["Hera 則決定六月上線", "Hera 團隊決定六月上線", "Hera decided June"],
)
def test_clause_connectors_never_move_a_parallel_date_between_named_projects(clause):
    for text in (f"Apollo 決定五月上線，{clause}。", f"{clause}, Apollo 決定五月上線。"):
        for project, date in (("Apollo", "五月"), ("Hera", "June" if "June" in clause else "六月")):
            [row] = track_decisions(project, [_hit(text)])
            assert row["decision"]["mentioned_date"] == date
            assert row["decision"]["status"] == "decided"
            assert project in row["decision"]["quote"]
            assert not ("Hera" in row["decision"]["quote"] and "Apollo" in row["decision"]["quote"])


@pytest.mark.parametrize("verb", ["預計", "要", "可能", "明年"])
def test_dates_from_another_subject_do_not_supply_a_missing_decision(verb):
    hits = [_hit(f"Apollo 決定五月上線，Hera {verb}六月上線。")]
    [row] = track_decisions("Apollo", hits)
    assert row["decision"]["mentioned_date"] == "五月"
    assert not track_decisions("Hera", hits)


@pytest.mark.parametrize("link", [", ", ", while ", ", meanwhile ", "，後來 ", "，同一時間 "])
def test_english_cancelled_and_decided_are_distinct(link):
    hits = [_hit(f"Apollo was cancelled{link}Hera decided to launch in July.")]
    [left] = track_decisions("Apollo", hits)
    [right] = track_decisions("Hera", hits)
    assert left["decision"]["status"] == "cancelled"
    assert left["decision"]["mentioned_date"] is None
    assert right["decision"]["status"] == "decided"
    assert right["decision"]["mentioned_date"] == "July"


def test_mixed_project_statement_without_a_leading_decision_and_multiword_name():
    hits = [_hit("Apollo 五月上線，Hera 決定延到六月。")]
    assert not track_decisions("Apollo", hits)
    [right] = track_decisions("Hera", hits)
    assert right["decision"]["status"] == "rescheduled"
    [row] = track_decisions("Apollo", [_hit("Apollo 取消了，Carol Chen 決定六月上線。")])
    assert row["decision"]["mentioned_date"] is None


@pytest.mark.parametrize("connector", [" 然後 ", "後來", "、", " while ", " and then "])
def test_spoken_connectors_without_comma_keep_each_date_local(connector):
    hits = [_hit(f"Apollo 決定五月上線{connector}Hera 決定六月上線。")]
    for project, date in (("Apollo", "五月"), ("Hera", "六月")):
        [row] = track_decisions(project, hits)
        assert row["decision"]["mentioned_date"] == date
        assert row["decision"]["quote"] in hits[0]["text"]


@pytest.mark.parametrize("prior, month", [("取消了", None), ("決定五月上線", "五月")])
def test_another_named_decision_cannot_replace_a_closed_or_dated_claim(prior, month):
    hits = [_hit(f"Apollo {prior}，後來 Hera 決定延到六月。")]
    # An untyped name could be a project or the person reporting a change.
    # Only the original statement has a confirmed project association.
    rows = track_decisions("Apollo", hits)
    [earlier] = [row for row in rows if not row["decision"].get("unlinked")]
    assert len(rows) == (2 if month else 1)
    [later] = track_decisions("Hera", hits)
    assert earlier["decision"]["mentioned_date"] == month
    assert later["decision"]["mentioned_date"] == "六月"


@pytest.mark.parametrize(
    "change, month, owner",
    [
        ("PM 決定改到七月。", "七月", None),
        ("後來 PM 決定改到七月。", "七月", None),
        ("Bob 決定延到六月。", "六月", None),
        ("Alice 說延到六月。", "六月", None),
        ("後來 Sky 改到六月。", "六月", None),
        ("後來 Bob 接手並改到六月。", "六月", "Bob"),
        ("but the PM postponed it to July.", "July", None),
    ],
)
def test_possible_named_change_is_visible_but_cannot_replace_the_dated_decision(change, month, owner):
    text = "Apollo 決定五月上線，" + change
    before, after = track_decisions("Apollo", [_hit(text)])
    assert before["decision"]["mentioned_date"] == "五月"
    assert not before["decision"].get("unlinked")
    event = after["decision"]
    assert event["unlinked"] and event["status"] == "rescheduled"
    assert event["mentioned_date"] == month and event["owner"] == owner
    assert event["context_quote"] == before["decision"]["quote"]
    assert event["quote"] in text


def test_recording_with_reported_change_and_handoff_and_its_followup():
    question = "Apollo 上次決定五月上線，後來有改嗎？誰接下這件事？"
    hits = [
        _hit("Apollo 決定五月上線。"),
        _hit("Apollo 決定五月上線，後來 PM 決定延到七月，由 Bob 接手。", "two"),
    ]
    for events in (
        track_decisions(question, hits),
        track_decisions("後來有改嗎？誰接下這件事？", hits, [{"role": "user", "content": question}]),
    ):
        latest = events[-1]["decision"]
        assert latest["unlinked"] and latest["mentioned_date"] == "七月"
        assert latest["owner"] == "Bob" and latest["status"] == "rescheduled"
    explicit = _hit("Apollo 決定五月上線，另一個 Hera 專案改到八月。")
    assert all("八月" not in e["decision"]["quote"] for e in track_decisions("Apollo", [explicit]))


@pytest.mark.parametrize(
    "text, left, right",
    [
        ("Apollo 決定五月上線 Hera 決定六月上線。", "Apollo", "Hera"),
        ("Apollo 決定五月上線，至於 Hera，決定六月上線。", "Apollo", "Hera"),
        ("阿波羅決定五月上線，赫拉決定六月上線。", "阿波羅", "赫拉"),
        ("阿波羅決定五月上線 赫拉決定六月上線。", "阿波羅", "赫拉"),
    ],
)
def test_subjects_with_missing_or_extra_punctuation(text, left, right):
    for query, date in ((left, "五月"), (right, "六月")):
        [row] = track_decisions(query, [_hit(text)])
        assert row["decision"]["mentioned_date"] == date
        assert query in row["decision"]["quote"]


@pytest.mark.parametrize("text", ["Apollo、Hera 和 Zeus 都決定五月上線。", "Apollo, Hera and Zeus all decided to launch in May."])
def test_coordinated_list_keeps_a_shared_decision(text):
    for name in ("Apollo", "Hera", "Zeus"):
        [row] = track_decisions(name, [_hit(text)])
        assert row["decision"]["status"] == "decided"


def test_possible_change_without_a_date_cannot_borrow_the_prior_date_or_cross_sentences():
    before = "Apollo 決定五月上線"
    change = "PM 決定延期。"
    _, later = track_decisions("Apollo", [_hit(before + "，" + change)])
    assert later["decision"]["unlinked"]
    assert later["decision"]["mentioned_date"] is None
    assert len(track_decisions("Apollo", [_hit(before + "。" + change)])) == 1
    assert len(track_decisions("Apollo", [_hit(before), _hit(change, "other")])) == 1


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Apollo 這邊沒問題，Hera 專案延到七月，由 Bob 接手。", "rescheduled"),
        ("Apollo 的部分照舊，Hera 決定取消。", "cancelled"),
        ("Apollo looks fine, Hera was postponed to July.", "rescheduled"),
        ("Apollo 已報告，Hera 決議七月上線。", "decided"),
        ("Apollo, Hera 專案延到七月。", "rescheduled"),
        ("Apollo status OK, Hera was cancelled.", "cancelled"),
        ("Apollo, Hera was cancelled.", "cancelled"),
        ("Apollo，至於 Hera 延到七月。", "rescheduled"),
    ],
)
def test_an_update_is_not_a_list_of_projects_sharing_the_next_decision(text, expected):
    assert not track_decisions("Apollo 上次決定五月上線，後來有改嗎？誰接下這件事？", [_hit(text)])
    [row] = track_decisions("Hera", [_hit(text)])
    assert row["decision"]["status"] == expected
    assert "Apollo" not in row["decision"]["quote"]


@pytest.mark.parametrize("text", ["Apollo、Hera 決定五月上線，後來 Hera 延到七月。",
                                  "Apollo 和 Hera 決定五月上線，後來 Hera 改到七月。",
                                  "Apollo and Hera both decided May, Hera was postponed to July.",
                                  "Apollo and Hera decided May, Hera was postponed to July."])
def test_schedule_change_for_one_member_of_a_list_does_not_move_the_others(text):
    [first] = track_decisions("Apollo", [_hit(text)])
    assert first["decision"]["mentioned_date"] in {"五月", "May"}
    assert first["decision"]["status"] == "decided"
    before, after = track_decisions("Hera", [_hit(text)])
    assert after["decision"]["mentioned_date"] in {"七月", "July"}
    assert before["decision"]["status"] == "decided"


@pytest.mark.parametrize(
    "report, expected",
    [
        ("PM 決定取消。", "cancelled"), ("PM 說要取消。", "cancelled"),
        ("PM 決定撤回。", "withdrawn"), ("PM 決定延到七月。", "rescheduled"),
    ],
)
def test_possible_follow_up_is_cited_without_inventing_a_prior_decision(report, expected):
    for start in ("Apollo 決定五月上線", "Apollo 五月上線"):
        rows = track_decisions("Apollo", [_hit(start + "，後來 " + report)])
        assert len(rows) == (2 if "決定" in start else 1)
        event = rows[-1]["decision"]
        assert event["unlinked"] and event["status"] == expected
        assert report in event["quote"] and start in event["context_quote"]
        assert event["mentioned_date"] != "五月"


@pytest.mark.parametrize(
    "text, status, month",
    [
        ("Apollo and Hera decided to launch in May.", "decided", "May"),
        ("Apollo, Hera and Zeus decided to launch in May.", "decided", "May"),
        ("Apollo, Hera, and Zeus decided to launch in May.", "decided", "May"),
        ("Apollo and Hera were postponed to July.", "rescheduled", "July"),
        ("Apollo, Hera were cancelled.", "cancelled", None),
        ("Apollo, Hera 決定五月上線。", "decided", "五月"),
        ("Apollo，Hera 決定五月上線。", "decided", "五月"),
    ],
)
def test_plain_coordinated_names_keep_the_shared_action(text, status, month):
    for name in ("Apollo", "Hera", "Zeus"):
        if name in text:
            [row] = track_decisions(name, [_hit(text)])
            event = row["decision"]
            assert event["status"] == status and event["mentioned_date"] == month
            assert event["quote"] == text
            if " and " in text or " were " in text:
                assert not event.get("unlinked")


@pytest.mark.parametrize(
    "change, month, ambiguous",
    [
        ("Apollo and Hera were postponed to July, Bob took over.", "July", False),
        ("Apollo，Hera 延到七月，由 Bob 接手。", "七月", True),
    ],
)
def test_joint_reschedule_and_owner_after_an_earlier_recording(change, month, ambiguous):
    hits = [_hit("Apollo 決定五月上線。", "a"), _hit(change, "b")]
    first, last = track_decisions("Apollo 上次決定五月上線，後來有改嗎？誰接下這件事？", hits)
    assert first["file_id"] == "a" and first["decision"]["mentioned_date"] == "五月"
    assert last["file_id"] == "b"
    event = last["decision"]
    assert event["status"] == "rescheduled" and event["owner"] == "Bob"
    assert event["mentioned_date"] == month and event["quote"] == change
    assert bool(event.get("unlinked")) == ambiguous
    [other] = track_decisions("Hera", hits)
    assert not other["decision"].get("unlinked")
    assert other["decision"]["owner"] == "Bob"


@pytest.mark.parametrize(
    "text, owner",
    [
        ("Apollo, Bob will take over.", "Bob"),
        ("Apollo, Bob owns it now.", "Bob"),
        ("Apollo，Bob 會接手。", "Bob"),
        ("Apollo, Bob 承諾五月交付。", "Bob"),
        ("Apollo，Bob 會負責。", "Bob"),
        ("Apollo，小林會接手。", "小林"),
        ("Apollo，林小明會負責。", "林小明"),
        ("Apollo，Bob 不會接手。", None),
        ("Apollo, Bob will not take over.", None),
    ],
)
def test_named_handoff_after_topic_comma_is_not_a_project_list(text, owner):
    [row] = track_decisions("Apollo 誰接手？", [_hit(text)])
    event = row["decision"]
    assert event["quote"] == text and not event.get("unlinked")
    assert event["status"] == ("committed" if owner else "contradicted")
    assert event["owner"] == owner
    if "五月" in text:
        assert event["mentioned_date"] == "五月"


def test_assignment_to_an_explicit_second_subject_stays_separate():
    hit = _hit("Apollo，Hera 由 Bob 接手。")
    assert not track_decisions("Apollo", [hit])
    [row] = track_decisions("Hera", [hit])
    assert row["decision"]["owner"] == "Bob"
    assert row["decision"]["quote"] == "Hera 由 Bob 接手。"


@pytest.mark.parametrize("modifier", ["可能", "應該", "或許", "也許", "大概", "預計"])
def test_uncertain_handoff_does_not_name_an_adverb_or_claim_a_promise(modifier):
    [row] = track_decisions("Apollo", [_hit(f"Apollo，Bob {modifier}會接手。")])
    assert row["decision"]["status"] == "unresolved"
    assert row["decision"]["owner"] is None


@pytest.mark.parametrize("subject", ["明天", "下週", "我們", "他們"])
def test_time_or_pronoun_is_not_a_named_owner(subject):
    [row] = track_decisions("Apollo", [_hit(f"Apollo，{subject}會負責。")])
    assert row["decision"]["owner"] is None


def test_month_name_followed_by_explicit_ownership_is_still_a_person():
    [row] = track_decisions("Apollo", [_hit("Apollo, May will take over.")])
    assert row["decision"]["owner"] == "May"
    assert row["decision"]["mentioned_date"] is None


@pytest.mark.parametrize(
    "negative",
    [
        "不再由 Bob 負責", "不是由 Bob 接手", "並非由小林負責", "沒有交給 Bob 接手",
        "未由 Amy Chen 負責", "不交給 Bob 接手", "不改由 Bob 負責",
    ],
)
def test_denied_assignment_is_about_its_named_project(negative):
    hit = _hit(f"Apollo，Hera {negative}。")
    assert not track_decisions("Apollo", [hit])
    [row] = track_decisions("Hera", [hit])
    assert row["decision"]["quote"] == f"Hera {negative}。"
    assert row["decision"]["status"] == "contradicted"
    assert row["decision"]["owner"] is None


@pytest.mark.parametrize("word", ["之後", "後續", "屆時", "接著", "以後", "未來", "月底", "月初",
                                  "明天起", "這邊", "那邊", "公司"])
def test_promise_with_only_a_time_or_generic_subject_cannot_identify_a_person(word):
    [row] = track_decisions("Apollo", [_hit(f"Apollo，{word}會負責。")])
    assert row["decision"]["owner"] is None


def test_impossible_handoff_is_not_tentative():
    [row] = track_decisions("Apollo", [_hit("Apollo，Bob 不可能接手。")])
    assert row["decision"]["status"] == "contradicted"
    assert row["decision"]["owner"] is None


@pytest.mark.parametrize(
    "denial", ["Bob 不可能接手", "Bob 不會接手", "不改由 Carol 接手", "不再由 Bob 負責", "Bob will not take over"],
)
def test_owner_denial_does_not_refute_an_independent_milestone(denial):
    for suffix, owner in (("。", None), ("，改由 Alice 接手。", "Alice")):
        for plan, status, month in (("決定五月上線", "decided", "五月"), ("延到七月", "rescheduled", "七月")):
            text = f"Apollo {plan}，{denial}{suffix}"
            [row] = track_decisions("Apollo", [_hit(text)])
            event = row["decision"]
            assert event["quote"] == text
            assert (event["status"], event["mentioned_date"], event["owner"]) == (status, month, owner)


@pytest.mark.parametrize("label", ["專案", "方案", "計畫", "項目"])
def test_explicit_project_label_before_a_denial_keeps_project_boundaries(label):
    hit = _hit(f"Apollo，Hera {label}不再由 Bob 負責。")
    assert not track_decisions("Apollo", [hit])
    [row] = track_decisions("Hera", [hit])
    assert row["decision"]["status"] == "contradicted"
    assert row["decision"]["quote"] == f"Hera {label}不再由 Bob 負責。"


def test_double_negative_is_not_an_explicit_denial():
    assert not track_decisions("Apollo", [_hit("Apollo，Bob 不可能不接手。")])
