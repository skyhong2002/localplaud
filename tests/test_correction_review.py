"""Automatic publication requires a complete source-grounded edit review."""

import json

import pytest

from localplaud.asr.base import Segment, Transcript
from localplaud.config import Settings
from localplaud.llm.base import LLMOutputInvalid, LLMTransientError
from localplaud.worker.polish import polish_transcript


class Reviewer:
    name = "fake"
    model = "test"

    def __init__(self, decisions=None, error=None):
        self.decisions = decisions
        self.error = error
        self.calls = []

    def available(self):
        return True

    def complete(self, prompt, **kw):
        body = json.loads(prompt)
        self.calls.append(body)
        if "target_segments" in body:
            return json.dumps(
                {
                    "segments": [
                        {
                            "id": s["id"],
                            "text": {0: "社團迎新派對", 1: "好"}.get(s["id"], s["text"]),
                        }
                        for s in body["target_segments"]
                    ]
                }
            )
        if self.error:
            raise self.error
        assert body["original_segments"][0]["text"] == "社團銀心派對"
        return json.dumps(
            {
                "decisions": self.decisions
                if self.decisions is not None
                else [
                    {"id": 0, "approve": True, "reason": "社團活動支持迎新，同音錯字"},
                    {"id": 1, "approve": False, "reason": "原本片段不是肯定回答"},
                ]
            }
        )


def source():
    return Transcript(
        language="zh",
        segments=[
            Segment(text="社團銀心派對", start=0, end=1, speaker="a"),
            Segment(text="一下", start=2, end=3, speaker="b"),
            Segment(text="新生下週報到", start=4, end=5, speaker="a"),
        ],
    )


def test_automatic_review_applies_supported_edit_and_restores_unsupported_edit(monkeypatch):
    provider = Reviewer()
    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _: provider)
    original = source()
    reservations = []
    result = polish_transcript(original, Settings(), dispatch_guard=reservations.append)
    assert [s.text for s in result["transcript"].segments] == [
        "社團迎新派對",
        "一下",
        "新生下週報到",
    ]
    assert original.segments[0].text == "社團銀心派對"
    assert result["detail"]["review"]["rejected_segment_ids"] == [1]
    assert result["detail"]["changed_segment_ids"] == [0]
    assert result["detail"]["attempts"] == 2
    assert len(reservations) == 2
    assert all(x["input_chars"] > 0 and x["output_tokens"] > 0 for x in reservations)
    assert [(s.start, s.end, s.speaker) for s in original.segments] == [
        (s.start, s.end, s.speaker) for s in result["transcript"].segments
    ]


@pytest.mark.parametrize(
    "decisions",
    [
        [],
        [{"id": 0, "approve": True, "reason": "ok"}],
        [{"id": 0, "approve": "true", "reason": "ok"}],
        [{"id": True, "approve": True, "reason": "ok"}],
        [{"id": 0, "approve": True, "reason": "ok"}] * 2,
        [{"id": 99, "approve": True, "reason": "ok"}],
    ],
)
def test_incomplete_or_invalid_review_cannot_publish_candidate(monkeypatch, decisions):
    monkeypatch.setattr(
        "localplaud.worker.polish.build_llm", lambda _: Reviewer(decisions=decisions)
    )
    with pytest.raises(LLMOutputInvalid):
        polish_transcript(source(), Settings())


def test_reviewer_outage_does_not_silently_accept_candidate(monkeypatch):
    monkeypatch.setattr(
        "localplaud.worker.polish.build_llm", lambda _: Reviewer(error=LLMTransientError("timeout"))
    )
    with pytest.raises(LLMTransientError):
        polish_transcript(source(), Settings())


def test_unchanged_text_needs_no_edit_review(monkeypatch):
    provider = Reviewer()
    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _: provider)
    result = polish_transcript(
        Transcript(segments=[Segment(text="社團迎新派對", start=0, end=1)]), Settings()
    )
    assert result["detail"]["review"]["calls"] == 0
    assert len(provider.calls) == 1


def test_one_rejected_change_cannot_erase_supported_terms_in_same_long_turn(monkeypatch):
    before = "社團銀心派對討論一年的TalkGP Pro，這只是提案，沒有決定。"
    proposed = "社團迎新派對討論一年的ChatGPT Pro，這只是提案，已經決定。"

    class MixedEdits(Reviewer):
        def complete(self, prompt, **kwargs):
            body = json.loads(prompt)
            if "target_segments" in body:
                return json.dumps({"segments": [{"id": 0, "text": proposed}]})
            assert body["original_segments"][0]["text"] == before
            # Each complete product word is one reviewable edit, not letters.
            product = next(p for p in body["proposals"] if p["after"] == "ChatGPT")
            assert product["before"] == "TalkGP"
            return json.dumps(
                {
                    "decisions": [
                        {
                            "id": p["id"],
                            "approve": p["after"] in {"迎新", "ChatGPT"},
                            "reason": "spelling supported"
                            if p["after"] in {"迎新", "ChatGPT"}
                            else "must preserve negation",
                        }
                        for p in body["proposals"]
                    ]
                }
            )

    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _: MixedEdits())
    transcript = Transcript(segments=[Segment(text=before, start=0, end=95, speaker="speaker_a")])
    result = polish_transcript(transcript, Settings())
    assert result["transcript"].segments[0].text == (
        "社團迎新派對討論一年的ChatGPT Pro，這只是提案，沒有決定。"
    )
    assert result["detail"]["review"]["rejected_segment_ids"] == [0]
    assert result["detail"]["changed_segment_ids"] == [0]
    assert transcript.segments[0].text == before


def test_review_offsets_handle_insertion_deletion_and_repeated_words():
    from copy import deepcopy

    from localplaud.worker.correction_review import review_corrections

    original = Transcript(segments=[Segment(text="嗯嗯社團銀心，銀心是天文名詞", start=0, end=4)])
    candidate = deepcopy(original)
    candidate.segments[0].text = "嗯社團迎新，銀心是天文名詞。"

    class ApproveAll:
        def complete(self, prompt, **kwargs):
            return json.dumps(
                {
                    "decisions": [
                        {"id": p["id"], "approve": True, "reason": "supported"}
                        for p in json.loads(prompt)["proposals"]
                    ]
                }
            )

    review_corrections(original, candidate, ApproveAll(), budget=1000)
    assert candidate.segments[0].text == "嗯社團迎新，銀心是天文名詞。"
    assert original.segments[0].text == "嗯嗯社團銀心，銀心是天文名詞"


def test_compact_review_keeps_rejections_and_requires_every_id(monkeypatch):
    class Compact(Reviewer):
        def complete(self, prompt, **kw):
            if "target_segments" in json.loads(prompt):
                return super().complete(prompt, **kw)
            assert set(kw["json_schema"]["properties"]) == {"approved_ids", "rejected"}
            return json.dumps(
                {"approved_ids": [0], "rejected": [{"id": 1, "reason": "preserve fragment"}]}
            )

    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _: Compact())
    result = polish_transcript(source(), Settings())
    assert [s.text for s in result["transcript"].segments] == [
        "社團迎新派對",
        "一下",
        "新生下週報到",
    ]
    assert result["detail"]["review"]["response_format"] == "compact-decisions/v1"


@pytest.mark.parametrize(
    "response",
    [
        {"approved_ids": [0], "rejected": []},
        {"approved_ids": [0, 1, 1], "rejected": []},
        {"approved_ids": [0, 1], "rejected": [{"id": 1, "reason": "conflict"}]},
        {"approved_ids": [True, 0], "rejected": []},
        {"approved_ids": [0, 99], "rejected": []},
        {"approved_ids": [0], "rejected": [{"id": 1, "reason": ""}]},
    ],
)
def test_invalid_compact_decisions_never_publish(monkeypatch, response):
    class Compact(Reviewer):
        def complete(self, prompt, **kw):
            if "target_segments" in json.loads(prompt):
                return super().complete(prompt, **kw)
            return json.dumps(response)

    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _: Compact())
    with pytest.raises(LLMOutputInvalid):
        polish_transcript(source(), Settings())


class Echo(Reviewer):
    def complete(self, prompt, **kw):
        body = json.loads(prompt)
        self.calls.append(body)
        assert "target_segments" in body, "unchanged text must not need review"
        return json.dumps({"segments": body["target_segments"]}, ensure_ascii=False)


def test_script_is_normalized_to_taiwan_traditional_without_review(monkeypatch):
    from localplaud.asr.base import Word

    provider = Echo()
    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _: provider)
    original = Transcript(
        language="zh",
        segments=[
            Segment(
                text="对，等等这样子，權限設定好了",
                start=0,
                end=1,
                words=[Word(text="这样子", start=0, end=1)],
            ),
            Segment(text="OK meeting 一下", start=1, end=2),
        ],
    )
    result = polish_transcript(original, Settings())
    segments = result["transcript"].segments
    assert segments[0].text == "對，等等這樣子，權限設定好了"
    assert segments[0].words[0].text == "這樣子"
    assert segments[1].text == "OK meeting 一下"
    assert original.segments[0].text == "对，等等这样子，權限設定好了"
    assert result["detail"]["script_normalized_segment_ids"] == [0]
    assert result["detail"]["changed_segment_ids"] == [0]
    assert result["detail"]["review"]["calls"] == 0
    assert provider.calls[0]["target_segments"][0]["text"] == "對，等等這樣子，權限設定好了"


@pytest.mark.parametrize("language,text", [("ja", "这样だ"), ("en", "这样"), (None, "これは这样")])
def test_script_normalization_skips_non_chinese_text(monkeypatch, language, text):
    provider = Echo()
    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _: provider)
    result = polish_transcript(
        Transcript(language=language, segments=[Segment(text=text, start=0, end=1)]), Settings()
    )
    assert result["transcript"].segments[0].text == text


class TruncatingReviewer(Reviewer):
    """Review replies are cut off when a batch holds more than ``fits`` edits."""

    def __init__(self, fits):
        super().__init__()
        self.fits = fits
        self.review_sizes = []

    def complete(self, prompt, **kw):
        from localplaud.llm.base import LLMOutputTruncated

        body = json.loads(prompt)
        if "proposals" in body:
            self.review_sizes.append(len(body["proposals"]))
            if len(body["proposals"]) > self.fits:
                raise LLMOutputTruncated("OpenAI LLM: response incomplete (max_output_tokens)")
            return json.dumps({"decisions": [
                {"id": p["id"], "approve": True, "reason": "supported by context"}
                for p in body["proposals"]
            ]})
        return super().complete(prompt, **kw)


def test_a_truncated_review_batch_is_halved(monkeypatch):
    reviewer = TruncatingReviewer(fits=1)
    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _cfg: reviewer)
    result = polish_transcript(source(), Settings())
    assert reviewer.review_sizes[0] == 2 and reviewer.review_sizes[1:] == [1, 1]
    assert [s.text for s in result["transcript"].segments][:2] == ["社團迎新派對", "好"]


def test_one_edit_whose_review_still_does_not_fit_is_not_applied(monkeypatch):
    reviewer = TruncatingReviewer(fits=0)
    monkeypatch.setattr("localplaud.worker.polish.build_llm", lambda _cfg: reviewer)
    result = polish_transcript(source(), Settings())
    # Unreviewed edits are never published: both segments keep their source text.
    assert [s.text for s in result["transcript"].segments][:2] == ["社團銀心派對", "一下"]
    review = result["detail"]["review"]
    assert review["truncated_segment_ids"] == [0, 1]
    assert all(d["approve"] is False and d["truncated"] for d in review["decisions"])


def test_processing_details_mark_uncorrected_segments_as_degraded():
    from localplaud.api.app import templates
    from localplaud.i18n import translator

    stage = {
        "name": "correct",
        "status": "completed",
        "provider": "ai-gateway",
        "model": "sky-quality",
        "error": None,
        "detail": {
            "strategy": "contextual-propose-review",
            "truncated_segment_ids": [4],
            "review": {"truncated_segment_ids": [1, 4]},
        },
    }
    f = {"id": "one", "stages": [stage], "usage": {"attempts": [], "latency_ms": 0}}
    html = templates.env.get_template("_processing_details.html").render(
        f=f, retry=None, t=translator("zh-Hant-TW")
    )
    assert "data-correction-degraded" in html
    assert "校正降級：部分校正未套用" in html
    assert "2 個段落 (#2, #5)" in html

    stage["detail"] = {"strategy": "contextual-propose-review"}
    html = templates.env.get_template("_processing_details.html").render(
        f=f, retry=None, t=translator("zh-Hant-TW")
    )
    assert "data-correction-degraded" not in html


def test_recording_level_degradation_reads_the_canonical_correction():
    from types import SimpleNamespace

    from localplaud.api.app import _correction_degraded_segments

    texts = [f"segment {i}" for i in range(8)]

    def revision(number, kind, degraded=None, changed=None, note=None):
        segments = [{"text": text, "start": float(i)} for i, text in enumerate(texts)]
        for index in changed or ():
            segments[index] = segments[index] | {"text": "fixed by hand"}
        snapshot = {"correction_degraded": degraded} if degraded is not None else None
        return SimpleNamespace(revision=number, kind=kind, source="local", segments=segments,
                               resolved_profile_snapshot=snapshot, note=note)

    def shown(revisions):
        return [item["index"] for item in _correction_degraded_segments(revisions, revisions[-1])]

    marked = {"polish": [3, 1], "review": [1, 7]}
    assert shown([revision(1, "ai_polish", marked)]) == [1, 3, 7]
    assert _correction_degraded_segments([revision(1, "ai_polish", marked)],
                                         revision(1, "ai_polish", marked))[0] == {
        "index": 1, "start": 1.0}
    assert shown([revision(1, "ai_polish_after_speech", marked)]) == [1, 3, 7]
    # Hand edits on top keep it, except for a segment the user has rewritten.
    assert shown([revision(1, "ai_polish", marked), revision(2, "speaker_edit")]) == [1, 3, 7]
    assert shown([revision(1, "ai_polish", marked), revision(2, "user_edit", changed=[3]),
                  revision(3, None, changed=[3])]) == [1, 7]
    # A vocabulary applied by hand is an edit too; an automatic one is not.
    assert shown([revision(1, "ai_polish", marked),
                  revision(2, "vocabulary", changed=[1], note="vocabulary:manual 3 terms")]) == [3, 7]
    assert shown([revision(1, "ai_polish", marked), revision(2, "vocabulary", note="auto")]) == []
    # A newer machine revision (re-transcription, vocabulary) is not that correction.
    assert shown([revision(1, "ai_polish", marked), revision(2, "speech_retranscribe")]) == []
    assert _correction_degraded_segments([], None) == []
    # Different segments than the correction: its indexes would mislead.
    regrouped = revision(2, "speaker_edit")
    regrouped.segments = regrouped.segments[:5]
    assert shown([revision(1, "ai_polish", marked), regrouped]) == []
    # Malformed or unrelated values never break the page.
    assert shown([revision(1, "ai_polish", {"polish": ["x", -1, None, 99],
                                             "review": "oops"})]) == []
    assert shown([revision(1, "ai_polish", "oops")]) == []
    assert shown([revision(1, "ai_polish")]) == []
