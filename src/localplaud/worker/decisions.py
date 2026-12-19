"""Extract a chronological, verifiable decision trail from library Ask candidates.

Retrieval can suggest *where* to look. A decision requires a literal statement
in a current, timed local transcript segment. No generated answer, recording
date, or diarization label supplies missing facts.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import UTC, datetime
from urllib.parse import quote

# Keep temporal expressions as spoken. In particular, do not resolve "next
# week" against today's date or turn a discussion date into a deadline.
_DATE = re.compile(
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2}"
    r"|(?:\d{4}年)?[一二三四五六七八九十\d]{1,2}\s*月(?:\s*[一二三四五六七八九十廿\d]{1,3}\s*[日號])?"
    r"|(?:下|這|本|上)?(?:週|星期|禮拜)[一二三四五六日天]?|(?:本|下|這)個?月|今天|明天|後天"
    r"|(?<![a-zA-Z])(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)(?![a-zA-Z])(?: +\d{1,2}(?:st|nd|rd|th)?)?"
)
# Compare month-only references across scripts, keeping the literal quote
# and avoiding a fabricated day, year, or timezone.
_MONTH = {
    alias: number
    for number, (zh, en) in enumerate(
        zip(
            "一月 二月 三月 四月 五月 六月 七月 八月 九月 十月 十一月 十二月".split(),
            "January February March April May June July August September October November December".split(),
            strict=True,
        ),
        start=1,
    )
    for alias in (zh, en, f"{number}月", f"{number:02d}月")
}


def _date_key(value: str) -> int | str:
    compact = "".join(value.split())
    return _MONTH.get(compact, compact)


_ZH_FILTER = re.compile(
    r"追蹤|追查|查詢|整理|列出|告訴我|請問|幫我|關於|一下|專案|計畫|項目|方案|決策|決議|決定|拍板|定案|"
    r"提案|提議|建議|變更|變動|更改|改過|改期|改到|延期|延後|取消|撤回|撤銷|否決|反駁|矛盾|更正|"
    r"負責人?|接手|接下|承諾|承擔|執行|跟進|處理|負責|未決|未解|確定|確認|最終|最後|結論|結果|"
    r"這件事|這項|那項|任務|其他|這個|那個|然後|後來|之後|後續|上次|之前|原本|現在|目前|最近|最新|當時|有沒有|"
    r"是否|是誰|何時|什麼|哪個|哪些|怎麼|如何|狀況|狀態|進度|時程|時間|期限|日期|截止|"
    r"我們|大家|幾月|時候|紀錄|記錄|通過|核准|批准|同意|已經|誰|嗎|改|有|的|了|是|呢|還|和|與|請|在|由|把|已"
)
_EN_FILTER = frozenset(
    """a an the for of on in to as by with about we i me it its this that those our their
    project plan what how when who which where why any all was is are has have had there do
    did does will would can could please tell show me list track trace summarize give across
    meetings recordings last since then later now current latest final update updates status
    decision decisions decided decide proposal proposed change changes changed reschedule
    rescheduled delayed postponed cancelled canceled withdrawn commitments commitment
    ownership owner owns took take over responsible deadline due date timeline tracker tracking unresolved
    happened still follow up task actions next and or new originally anything after before approved approval agreed""".split()
)
_ACTIONS = (("上線", "launch", "release", "go live"), ("交付", "deliver"), ("部署", "deploy"))
_TERM = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*|[\u3400-\u9fff]+")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _topic(query: str) -> tuple[str, ...]:
    """Prefer names and qualifiers over generic actions shared by other projects."""
    value = _norm(_DATE.sub(" ", query))
    fallback = ()
    for actions in _ACTIONS:
        for word in actions:
            if word in value:
                fallback = actions
                value = value.replace(word, " ")
    terms = [
        token
        for token in _TERM.findall(_ZH_FILTER.sub(" ", value))
        if (
            token not in _EN_FILTER
            or (len(token) == 1 and re.search(rf"(?<![A-Za-z]){token.upper()}(?![A-Za-z])", query))
        )
        and (token.isascii() or len(token) > 1)
    ]
    return tuple(dict.fromkeys(terms)) or fallback


def retrieval_query(query: str, history: list[dict] | None = None) -> str:
    """Resolve short follow-ups from prior user questions, never assistant claims."""
    terms = _topic(query)
    # An action with its own date is a new anchor even inside an older
    # conversation. Only a genuinely elliptical follow-up borrows a subject.
    if (not terms or terms in _ACTIONS) and not _DATE.search(query):
        for turn in reversed((history or [])[-8:]):
            if turn.get("role") == "user":
                prior = str(turn.get("content") or "")[:2000]
                subject = _topic(prior)
                if subject and (subject not in _ACTIONS or _DATE.search(prior)):
                    return f"{prior}\n{query}"
    return query


def _matches(terms: tuple[str, ...], text: str) -> bool:
    value = _norm(text)
    if terms in _ACTIONS:
        return any(word in value for word in terms)
    if not terms or not all(t in value for t in terms):
        return False
    # An indefinite article in another project is not a mention of project A.
    if "a" in terms and not re.search(r"(?<![A-Za-z])A(?![A-Za-z])|(?i:project a\b)", text):
        return False
    words = set(_TERM.findall(value))
    return all(t in words for t in terms if t.isascii())


def rank_candidates(query: str, candidates: list[dict], ranked: list[int], top_k: int) -> list[int]:
    """Keep exact project matches ahead of generic near-neighbours.

    Within each tier give each recording a first turn, then fill further
    passes in embedding order. A long, repetitive meeting cannot monopolise
    the window. Exclude notes and non-local or unversioned transcripts.
    """
    terms = _topic(query)
    if not terms:
        return []
    counts: Counter = Counter()
    order = []
    for index in ranked:
        candidate = candidates[index]
        chunk = candidate["chunk"]
        if candidate["kind"] != "transcript" or chunk.input_transcript_source != "local":
            continue
        if chunk.input_transcript_id is None or chunk.input_transcript_revision is None:
            continue
        indirect = not _matches(terms, chunk.text)
        # Named topics need a literal anchor. Neighbours are fetched separately.
        # A generic action may resolve to a name only once its dated seed is known.
        if indirect and terms not in _ACTIONS:
            continue
        key = (indirect, chunk.file_id)
        order.append((indirect, counts[key], index))
        counts[key] += 1
    order.sort(key=lambda entry: entry[:2])
    return [index for _, _, index in order[:top_k]]


def _timed(row: dict) -> bool:
    return (
        all(
            isinstance(row.get(key), (float, int)) and math.isfinite(row[key])
            for key in ("start", "end")
        )
        and 0 <= row["start"] < row["end"]
    )


def _segments(chunk, segments: list[dict]) -> list[dict]:
    """Reverse build_chunks only when the indexed text and bounds still agree."""
    if chunk.start is None or chunk.end is None:
        return []
    parts = [
        {**part, "segment_index": number}
        for number, part in enumerate(segments)
        if _timed(part)
        and chunk.start <= part["start"]
        and part["end"] <= chunk.end
        and part.get("speaker") == chunk.speaker
        and (part.get("text") or "").strip()
    ]
    if (
        not parts
        or parts[0]["start"] != chunk.start
        or parts[-1]["end"] != chunk.end
        or " ".join(part["text"].strip() for part in parts) != chunk.text.strip()
    ):
        return []
    return [piece for part in parts for piece in _timed_statements(part)]


_SENTENCE = re.compile(r"(?<=[。！？!?；;\n])|(?<=\.)\s+")


# A bare name may identify a project, speaker or role. Independent
# milestones can be split before retrieval, while a reporting clause such
# as "PM 決定改到七月" needs the query to disambiguate its subject.
_ASSIGNEE = r"(?:[A-Za-z][A-Za-z'-]{1,31}(?:\s+[A-Z][A-Za-z'-]{1,31}){0,2}|[\u3400-\u9fff]{2,4})"
_CLAUSE_END = re.compile(
    r"[,，、]|(?=(?:後來|然後|接著|同時|不過|另外|另一方面|至於|以及|還有|而)\s*[A-Za-z])"
    r"|(?=(?i:\b(?:and|then|while|whereas|meanwhile|but)\b)\s+[A-Z])"
    r"|(?<=上線|交付|發布|部署|取消|撤回)(?=\s*(?:[A-Za-z]|[\u3400-\u9fff]{2,12}(?:決定|決議)))"
)
_SUBJECT_NAME = re.compile(
    r"[A-Za-z][A-Za-z0-9_-]*|[\u3400-\u9fff]{2,16}(?:專案|計畫|方案|項目)"
    r"|[\u3400-\u9fff]{2,12}?(?=決定|決議|提議|延期|延到|改到|取消|撤回)"
)
_REPORT = re.compile(r"^\s*(?:決定|決議|提議|拍板|定案)")
# A separate named project can have an assignee or explicitly deny one.
# "Hera 不再由 Bob 負責" names two parties, unlike "Bob 不會接手".
_NEGATED_TRANSFER = r"(?:不再|不是|並非|沒有|不會|不應|不必|不該|無須|未曾|不想|不要|不可能|不|未)\s*(?:改?由|交給)"
_ASSIGNMENT = re.compile(
    rf"(?:改?由|{_NEGATED_TRANSFER})\s*{_ASSIGNEE}\s*(?:來?負責|接手|接下)"
)
_LINK_WORDS = {"while", "whereas", "meanwhile", "however", "also", "but", "later", "instead"}


def _clauses(text: str):
    # Leave punctuation on the left and spoken connectors on the right.
    # Never reconstruct or normalize
    # the quote used for timestamps, even when punctuation is missing.
    start = 0
    for boundary in _CLAUSE_END.finditer(text):
        yield start, text[start:boundary.end()]
        start = boundary.end()
    if start < len(text):
        yield start, text[start:]


def _clause_subject(clause: str) -> tuple[str, str] | None:
    """Find a name before the clause's own action or date, ignoring connectors."""
    for match in _SUBJECT_NAME.finditer(clause, 0, 128):
        name = match.group()
        prefix = clause[:match.start()]
        if _status(prefix) or _DATE.search(prefix) or re.search(r"(?:由|交給|是|請|讓)\s*$", prefix):
            return None
        if (
            _norm(name) in _LINK_WORDS
            or name in {"這次", "本次", "此次", "當天", "當下"}
            or not _topic(name)
        ):
            continue
        action = clause[match.end():]
        if "至於" in prefix or _status(action) or _DATE.search(action) or "上線" in action:
            return name, action
        return None
    return None


_LIST_NAME = r"(?:[A-Za-z][A-Za-z0-9_-]*|[\u3400-\u9fff]{2,16}專案)"
_LIST_JOIN = r"(?:[、,，和及與]|(?i:\band\b))"
_LIST_PREFIX = re.compile(rf"{_LIST_NAME}(?:\s*{_LIST_JOIN}\s*{_LIST_NAME})*\s*[、,，]?")
_NAMED_GROUP = re.compile(rf"{_LIST_NAME}\s*{_LIST_JOIN}\s*{_LIST_NAME}")


def _coordination(prior: str, part: str, name: str, action: str) -> str | None:
    # A status update ("Apollo looks fine") cannot introduce a list.
    if not _LIST_PREFIX.fullmatch(prior.strip()):
        return None
    if (
        "、" in prior
        or re.match(rf"\s*(?:and\b|和|及|與)\s*{re.escape(name)}", part, re.I)
        or re.search(r"都|共同|一起|\b(?:all|both)\b", action, re.I)
        or (part.lstrip().startswith(name) and re.match(r"\s*were\b", action, re.I))
    ):
        return "explicit"
    # ASR commas can separate a list or introduce a different topic. Keep
    # the complete quote, but don't assert the action for earlier names.
    if (
        prior.rstrip().endswith((",", "，"))
        and part.lstrip().startswith(name)
        and not name.endswith(("專案", "計畫", "項目", "方案"))
        and not re.match(r"\s*(?:專案|計畫|項目|方案|project\b|was\b|is\b)", action, re.I)
    ):
        # A direct handoff is about the preceding topic. Conversely,
        # "Hera 由 Bob 接手" names its own subject. Let _independent
        # distinguish these without treating either as a comma list.
        if (
            _ASSIGNMENT.match(action.strip())
            or _DENIED_ASSIGNMENT.search(action)
            or (_NAMED.match(part.lstrip()) and _status(action) == "committed")
        ):
            return None
        return "possible"
    return None


def _independent(prior: str, part: str, name: str, action: str) -> bool:
    if _coordination(prior, part, name, action):
        return False
    if _matches((_norm(name),), prior):
        # After a joint decision one member may change its own schedule.
        return bool(_NAMED_GROUP.match(prior.strip()) and _status(prior))
    if (
        name.endswith(("專案", "計畫", "項目", "方案"))
        or re.match(r"\s*(?:專案|計畫|項目|方案)", action)
        or _ASSIGNMENT.match(action.strip())
    ):
        return True
    prior_status = _status(prior)
    if prior_status in {"cancelled", "withdrawn"}:
        return True
    # Direct promises and denials can name people instead of projects.
    # Keep a handoff attached when the name itself is the responsible party.
    if _DENIED_ASSIGNMENT.search(action) or _status(action) == "committed":
        return False
    if _REPORT.match(action):
        # A speaker may announce a change to the preceding schedule. Keep
        # those statements together, but warn about uncertain attribution.
        if prior_status and re.search(r"改到|延到|延至|改期|延期|延後", action):
            if _DATE.search(prior) and _status(action) == "rescheduled":
                return True
            return False
        if "交付" in action and "交付" not in prior and "上線" in prior:
            return False
    return True


def _sentences(text: str):
    for sentence in _SENTENCE.split(text):
        start = 0
        if not (_QUESTION.search(sentence) or _RUMOR.search(sentence)):
            for offset, part in _clauses(sentence):
                if offset == 0:
                    continue
                named = _clause_subject(part)
                if named and _independent(sentence[start:offset], part, *named):
                    # Keep delimiters on the left for exact word alignment.
                    yield sentence[start:offset]
                    start = offset
        yield sentence[start:]


def _for_subject(statement: str, terms: tuple[str, ...]) -> tuple[str, bool]:
    """Keep explicit speaker reports scoped, with a warning for ambiguous names."""
    if _QUESTION.search(statement) or _RUMOR.search(statement):
        return statement, False
    ambiguous = False
    for offset, part in _clauses(statement):
        if offset == 0:
            continue
        named = _clause_subject(part)
        if not named:
            continue
        prior = statement[:offset]
        name, action = named
        if _coordination(prior, part, name, action) == "possible" and _matches(terms, prior):
            ambiguous = True
        if not _status(prior) or _matches((_norm(name),), prior):
            continue
        if _matches(terms, name) and not _matches(terms, prior):
            return part.strip(), False
        if _matches(terms, prior) and _REPORT.match(action):
            ambiguous = True
    return statement, ambiguous


def _timed_statements(part: dict) -> list[dict]:
    """Prefer word time only where the *entire* edited text still aligns.

    Edits can preserve an old word array. Partial string matches or guessing
    positions from character counts could then jump to unrelated speech.
    """
    words = part.get("words")
    if not words:
        return [part]
    starts = {}
    pieces = []
    offset = 0
    last = part["start"]
    for word in words:
        if (
            not isinstance(word, dict)
            or not _timed(word)
            or word["start"] < last
            or word["end"] > part["end"]
            or not isinstance(word.get("text"), str)
            or word.get("speaker") not in {None, part.get("speaker")}
        ):
            return [part]
        piece = "".join(word["text"].split())
        starts[offset] = word["start"]
        pieces.append(piece)
        offset += len(piece)
        last = word["end"]
    if "".join(pieces) != "".join(part["text"].split()):
        return [part]
    offset = 0
    result = []
    for sentence in _sentences(part["text"]):
        if not sentence.strip():
            continue
        if offset not in starts:
            return [part]
        result.append({**part, "text": sentence.strip(), "start": starts[offset]})
        offset += len("".join(sentence.split()))
    return result


def citation_matches(segments: list[dict], source: dict) -> bool:
    """Resolve stored quotes and times again, including same-second overlaps."""
    event = source["decision"]

    def matches(index, start, text):
        if not isinstance(index, int) or not 0 <= index < len(segments) or not text:
            return False
        part = segments[index]
        return _timed(part) and any(
            piece["start"] == start and text in piece["text"] for piece in _timed_statements(part)
        )

    return (
        event.get("quote") == source.get("text")
        and matches(source.get("segment_index"), source.get("start"), event.get("quote"))
        and (
            not event.get("context_quote")
            or matches(
                event.get("context_segment_index"),
                event.get("context_start"),
                event["context_quote"],
            )
        )
    )


def _recorded_at(ms: int | None) -> str | None:
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, UTC).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def expand_context(hits: list[dict], scope: dict | None) -> list[dict]:
    """Recheck seeds, then add the preceding and following indexed passage.

    Re-read in the request's workspace. A neighbour must independently satisfy
    the same speaker and lineage checks. A stale seed cannot grant access to
    fresh text. Keep Ask's parent-chunk proof on each more precise segment.
    """
    from sqlalchemy import select, tuple_

    from ..db.models import Chunk, PlaudFile, Speaker, Transcript, TranscriptRevision
    from ..db.session import session_scope
    from . import qa

    scope = qa.normalize_library_scope(scope)
    seeds = {
        fp["chunk_id"]: hit
        for hit in hits
        if (fp := hit.get("_evidence_fingerprint"))
        and fp.get("evidence_type") == "transcript"
        and fp.get("input_transcript_source") == "local"
        and fp.get("file_id") == hit.get("file_id")
        and fp.get("library_scope") == scope
    }
    if not seeds:
        return []

    expanded = []
    with session_scope() as session:
        by_file = defaultdict(list)
        for chunk in session.scalars(select(Chunk).where(Chunk.id.in_(seeds))):
            by_file[chunk.file_id].append(chunk)
        speakers = defaultdict(list)
        for speaker in session.scalars(select(Speaker).where(Speaker.file_id.in_(by_file))):
            speakers[speaker.file_id].append(speaker)
        neighbours = {
            (fid, chunk.idx + offset)
            for fid, rows in by_file.items()
            for chunk in rows
            for offset in (-1, 0, 1)
        }
        passages = defaultdict(list)
        for chunk in session.scalars(
            select(Chunk).where(tuple_(Chunk.file_id, Chunk.idx).in_(neighbours))
        ):
            passages[chunk.file_id].append(chunk)

        for fid, rows in by_file.items():
            names = {speaker.key: speaker.display_name for speaker in speakers[fid]}
            if scope.get("speaker_name"):
                rows = [
                    row
                    for row in rows
                    if (names.get(row.speaker) or "").lower() == scope["speaker_name"].lower()
                ]
            if not rows or not qa._file_matches_library_scope(
                session, fid, scope, speaker_key=rows[0].speaker
            ):
                continue
            recording = session.get(PlaudFile, fid)
            if not recording:
                continue
            raw = session.scalar(
                select(Transcript)
                .where(Transcript.file_id == fid, Transcript.source == "local")
                .order_by(Transcript.id.desc())
                .limit(1)
            )
            if raw is None:
                continue
            revision = session.scalar(
                select(TranscriptRevision)
                .where(TranscriptRevision.file_id == fid, TranscriptRevision.source == "local")
                .order_by(TranscriptRevision.revision.desc())
                .limit(1)
            )
            current = [
                row
                for row in passages[fid]
                if row.input_transcript_source == "local"
                and row.input_transcript_id == raw.id
                and row.input_transcript_revision == (revision.revision if revision else 0)
                and (
                    not scope.get("speaker_name")
                    or (names.get(row.speaker) or "").lower() == scope["speaker_name"].lower()
                )
            ]
            if not current:
                continue
            digest = qa._canonical_transcript_fingerprint(session, current[0])
            proofs = {
                row.id: qa._transcript_evidence_identity(
                    row,
                    scope,
                    speakers[fid],
                    speaker_key=row.speaker if row.speaker in names else None,
                    canonical_transcript_fingerprint=digest,
                )
                for row in current
            }
            valid = {
                row.idx: seeds[row.id]
                for row in rows
                if proofs.get(row.id) == seeds[row.id]["_evidence_fingerprint"]
            }
            for chunk in current:
                if not any(abs(chunk.idx - idx) <= 1 for idx in valid):
                    continue
                proof = proofs[chunk.id]
                for part in _segments(chunk, (revision or raw).segments):
                    start = part["start"]
                    if recording.duration_ms and start * 1000 >= recording.duration_ms:
                        continue
                    expanded.append(
                        {
                            "target": "transcript",
                            "segment_index": part["segment_index"],
                            "file_id": fid,
                            "filename": recording.display_title,
                            "recorded_at": _recorded_at(recording.start_time_ms),
                            "recorded_at_ms": recording.start_time_ms,
                            "text": part["text"],
                            "start": start,
                            "end": part["end"],
                            "url": f"/file/{quote(fid, safe='')}?t={start}",
                            "label": "Transcript",
                            "speaker": names.get(chunk.speaker) or chunk.speaker,
                            "speaker_key": proof["speaker_key"],
                            "_evidence_fingerprint": proof,
                            "score": valid.get(chunk.idx, {}).get("score", 0),
                        }
                    )
    return expanded


# Run denial, uncertainty and proposal rules before positive actions. E.g.
# "suggest cancelling" is not a cancellation and "didn't move" isn't a move.
_RULES = [
    (
        "unresolved",
        r"(?:可能|應該|或許|也許|大概|預計)\s*會?\s*(?:接手|負責)|"
        r"未定案?|尚未(?:核准|批准|通過)|還在討論|尚在討論|仍在討論|(?:尚未|不|無法|不能|還沒(?:有)?|未能)(?:決定|確認|確定|定案|拍板|同意|達成共識)|待(?:確認|決|定|討論|釐清)|"
        r"未解|未決|沒有結論|沒有決定|沒決定|無共識|尚無共識|還沒人|(?:沒|無|沒有)人(?:負責|接手)|尚未指派|不清楚|無法決定|未知|"
        r"\b(?:undecided|unresolved|pending|tbd|open question|not yet (?:decided|approved|agreed)|no decision|still open|uncertain|not sure|cannot confirm)\b",
    ),
    (
        "contradicted",
        r"並未決定|未經(?:同意|批准|核准)|未獲(?:同意|批准|核准)|否認|否決|反駁|矛盾|說法有誤|不屬實|誤傳|"
        r"(?:沒有|並未|沒|未|不會|並非|不是|不曾|不)(?:要|再|同意|必|用|需)?(?:決定|通過|批准|同意|取消|撤回|改(?:期|到|為|至|成)|延期|延後|上線|負責|接手|承諾)|"
        r"\b(?:contradicts?|denied|denies|false|incorrect|not true|"
        r"(?:not|never|didn['’]t|wasn['’]t|won['’]t) (?:be |been |to )?"
        r"(?:cancel\w*|decid\w*|approv\w*|launch\w*|postpon\w*|delay\w*|reschedul\w*|mov\w*|agreed?|taking|responsible))\b",
    ),
    (
        "proposed",
        r"(?<!撤回)提案(?:要|在|將|改|於)|(?<!撤回)提議|(?<!撤回)建議|考慮|擬定|暫定|\b(?:propose[sd]?|suggest(?:ed|s)?|tentative(?:ly)?|considering)\b",
    ),
    (
        "withdrawn",
        r"撤回|撤銷|收回|撤案|撤掉|\b(?:withdr(?:aw|ew|awn)|retracted?|rescind(?:ed)?)\b",
    ),
    (
        "cancelled",
        r"取消|作廢|終止|喊卡|中止|停止推動|\b(?:cancell?ed|cancel|called off|scrapped)\b",
    ),
    (
        "rescheduled",
        rf"改(?:到|為|至|成)(?=\s*(?:{_DATE.pattern}))|改期|延期|延到|延至|延後|順延|提前(?:到|至)|推遲|"
        r"\b(?:rescheduled?|postponed?|delayed|pushed back|moved (?:from|to|back)|brought forward)\b",
    ),
    (
        "contradicted",
        rf"更正|修正先前|推翻|(?:不是|並非)\s*(?:{_DATE.pattern})|\b(?:correction|overturned|rejected)\b",
    ),
    (
        "committed",
        r"承諾|接手|接下(?!來)|負責|我來(?:做|處理|跟進|執行)|我會(?:做|處理|跟進|執行|完成|交付)|"
        r"\b(?:commit(?:ted|s)? to|will (?:own|deliver|handle|take|follow up)|"
        r"i['’]ll (?:own|deliver|handle|take|follow up)|took over|is responsible|owner is|owns)\b",
    ),
    (
        "decided",
        r"決定|決議|定案|拍板|同意|敲定|核准|批准|通過|確定|確認|維持原|照原定|"
        r"\b(?:decided|agreed|approved|confirmed|finali[sz]ed|decision is|locked in)\b",
    ),
    ("proposed", r"提出.{0,20}提案|提案[：:]|\bproposal (?:is|to)\b"),
]
_RULES = [(label, re.compile(pattern, re.IGNORECASE)) for label, pattern in _RULES]
_QUESTION = re.compile(
    r"[？?]|假設|如果|假如|要是|假使|倘若|倘使|萬一|若是|一旦|要不要|能不能|是不是|有沒有|誰來|誰負責|誰接手|是誰|是否|何時|何人|什麼時候|"
    r"(?:嗎|呢)[。！!]?\s*$|\b(?:if|might|hypothetically|what about|should we|could we)\b",
    re.IGNORECASE,
)
_CONTINUATION = re.compile(
    r"^(?:(?:所以|那麼|後來|這件事|我們|這個|就|已經|已|改成)\s*[，,]?\s*)?"
    r"(?:我(?:來|會|接|負責|承諾)|決定|提議|建議|改到|改期|延後|延期|取消|撤回|更正|待確認|尚未|不是|並非|沒有|"
    r"由\s*[A-Za-z\u3400-\u9fff]{1,24}\s*(?:負責|接手)|"
    r"[A-Z][A-Za-z'-]{1,31} (?:took over|will (?:handle|own) it)[.!]?$|"
    r"(?i:i (?:will|commit)|i['’]ll |it (?:was|is)|rescheduled |cancelled |confirmed ))"
)
_NAME = r"([A-Za-z][A-Za-z'-]{1,31}|[\u3400-\u9fff]{2,4}?)"
_OWNER = re.compile(rf"(?:由|交給)\s*({_ASSIGNEE})\s*(?:來?負責|接手|接下|承諾)")
_ASSIGNED = re.compile(
    rf"(?:負責人(?:是|為|[：:])|(?i:owner(?: is|:)))\s*{_NAME}(?=$|[。.,，；; ])"
)
_NAMED = re.compile(
    rf"(?:^|[，,、：: ]){_NAME}\s*(?:承諾|會?(?:接手|負責)(?!人)|"
    r"(?i:will (?:own|deliver|handle|take|follow up)|owns|is responsible|took over))"
)
_ANONYMOUS = {
    "我們",
    "他們",
    "我來",
    "自己",
    "有人",
    "大家",
    "同事",
    "團隊",
    "會議",
    "公司",
    "這邊",
    "那邊",
    "之後",
    "後續",
    "屆時",
    "接著",
    "以後",
    "未來",
    "月底",
    "月初",
    "誰來",
    "we",
    "he",
    "she",
    "they",
    "it",
    "you",
    "someone",
    "speaker",
}


def _owner(statement: str) -> str | None:
    match = _ASSIGNED.search(statement) or _OWNER.search(statement) or _NAMED.search(statement)
    if match:
        name = match.group(1)
        # A time such as 明天 in 明天會接手 is not a person. English
        # month names can also be explicit owners ("May will take over").
        if not name.isascii() and _DATE.fullmatch(name.removesuffix("起")):
            return None
        if name.casefold() not in _ANONYMOUS and not re.search(
            r"我|你|他|她|講者|專案|項目|負責|計畫|這件|改由|尚未|可否|確認|決定|同意|誰|部分|目前|無法|上線|交付|部署|測試|驗收",
            name,
        ):
            return name
    return None


def _dates(statement: str, status: str, owner: str | None) -> tuple[str | None, str | None]:
    mentioned = deadline = None
    for match in _DATE.finditer(statement):
        if owner == match.group():
            continue
        before, after = statement[: match.start()], statement[match.end() :]
        if status in {"decided", "committed", "rescheduled"} and (
            re.search(
                r"(?:截止(?:日期)?|期限|最晚|限期|\bby|\bdue|\bdeadline)\s*(?:是|為|到|[：:]|is|on)?\s*$",
                before,
                re.IGNORECASE,
            )
            or re.match(r"\s*(?:之?前(?:完成|交付|提交|繳交|要|必須)|截止)", after)
        ):
            deadline = match.group()
        else:
            mentioned = match.group()
    return mentioned, deadline


_RUMOR = re.compile(
    r"傳說|傳言|據說|傳聞|聽說|謠言|誤會|以為|"
    r"\b(?:rumou?rs?|rumou?red|supposedly|allegedly|misunderstanding)\b",
    re.I,
)
_DENIED_ASSIGNMENT = re.compile(
    rf"(?:{_NEGATED_TRANSFER}|不再|不是|並非|沒有|不會|不應|不可能|不必|不該|無須|未曾|不想|不要)"
    r"\s*(?:交給|由|請|讓)?\s*[^，。；,;]{0,30}?(?:負責|接手|接下|承諾)|"
    r"\b(?:not|never|no longer|won['’]t|isn['’]t) (?:be |the )?(?:responsible|own|owner|take over|handle)\b",
    re.I,
)
# A handoff can be denied with the person's name before or after the
# negation. Match the entire clause so an unrelated denial cannot hide a date.
_HANDOFF_DENIAL = re.compile(
    rf"(?:{_ASSIGNEE}\s*(?:will\s+)?)?(?:{_DENIED_ASSIGNMENT.pattern})[。.!！]?", re.I
)
_UNCHANGED = re.compile(
    r"決定不(?:改期|延後|延期)|(?:沒有|沒)(?:改(?!到|為|至|成)|延期|延後|變更)|不變|維持(?:原|不變)|"
    rf"維持\s*(?:{_DATE.pattern})|\b(?:unchanged|remains scheduled|no change)\b",
    re.I,
)
_CURRENT_CLAUSE = re.compile(
    r"[，,]\s*(?:但(?:是)?|而)?(?:現在|這次|本次|目前|改由|改交給|其實是|而是|是\s*[^，。]{1,24}(?:接手|負責))"
    r"|[，,]\s*(?:but )?(?:now|instead|this time)\b",
    re.I,
)
_FORMER = re.compile(r"原本|原先|先前|過去|曾經|以前|去年|\b(?:previously|formerly|used to)\b", re.I)
_AFTER_RUMOR = re.compile(r"[，,]\s*(?:結果|所以|最後|其實)?(?=決定|決議|拍板|定案|維持)")


def _status(clause: str) -> str | None:
    if re.search(r"(?:尚未|還沒|沒有|無人|沒人)(?:指派|確認|決定|負責|接手|人負責)", clause):
        return "unresolved"
    if _DENIED_ASSIGNMENT.search(clause):
        return "contradicted"
    if _UNCHANGED.search(clause) and not re.search(
        r"建議|提議|暫定|考慮|尚未|不確定|不是維持", clause
    ):
        return "decided"
    return next((label for label, pattern in _RULES if pattern.search(clause)), None)


def _claim_text(statement: str) -> str:
    """Keep a project or date in unrelated trailing commentary out of the claim."""
    boundary = next(reversed(list(_CURRENT_CLAUSE.finditer(statement))), None)
    if boundary:
        prior = statement[:boundary.start()]
        tail = statement[boundary.start() + 1:]
        if _status(prior) and not _status(tail):
            return prior
    return statement


def _event(statement: str) -> dict | None:
    # Preserve the entire quote. Separate a replacement assignee from the
    # status/date: a handoff after a postponement does not undo the delay.
    clause = _claim_text(statement)
    if re.search(r"(?:不會|不要|不再|沒有|未|並非|不是)改由|不可能不(?:接手|負責)", statement):
        return None
    denied_report = False
    if _RUMOR.search(statement):
        confirmed = _AFTER_RUMOR.split(statement)[-1]
        if not _RUMOR.search(confirmed):
            clause = confirmed
        elif re.search(r"其實沒有|並沒有|其實並未", statement):
            denied_report = True
        else:
            return None

    # Neutral trailing commentary ("currently on track") cannot erase a
    # dated claim. Only an explicit new assertion can replace the earlier one.
    owner_clause = clause
    status = _status(clause)
    boundaries = [m.start() + 1 for m in _CURRENT_CLAUSE.finditer(clause)]
    if _DENIED_ASSIGNMENT.search(clause) or _FORMER.search(clause):
        boundaries.extend(m.end() for m in re.finditer(r"[，,]", clause))
    if "改由" in clause:
        change = clause.rindex("改由")
        # Splitting inside 不改由 would turn a denial into an assignment.
        if not any(m.start() <= change < m.end() for m in re.finditer(_NEGATED_TRANSFER, clause)):
            boundaries.append(change)
    for start in sorted(set(boundaries), reverse=True)[:8]:
        prior = clause[:start].strip(" ，,")
        current = re.sub(r"^(?:其實是|而是|是)\s*", "", clause[start:].strip())
        new_status = _status(current)
        if not new_status:
            continue
        if new_status == "contradicted" and _HANDOFF_DENIAL.fullmatch(current):
            milestone = _status(prior)
            if milestone in {"decided", "rescheduled"} and _DATE.search(prior):
                status, clause, owner_clause = milestone, prior, ""
                break
        if new_status == "committed":
            # An intervening denial of the old assignee only qualifies
            # ownership. It does not cancel a separately stated schedule.
            parts = re.split(r"[，,]", prior)
            if len(parts) > 1 and (
                _DENIED_ASSIGNMENT.fullmatch(parts[-1].strip())
                or (_DATE.search(prior) and _HANDOFF_DENIAL.fullmatch(parts[-1].strip()))
            ):
                prior = "，".join(parts[:-1])
            previous = _status(prior)
            if previous in {"proposed", "unresolved"} and not _FORMER.search(prior):
                status = previous
                break
            owner_clause = current
            if previous in {"rescheduled", "decided", "cancelled", "withdrawn"} and not (
                _FORMER.search(prior)
            ):
                status = previous
                break
        clause = owner_clause = current
        status = new_status
        break

    if denied_report:
        status = "contradicted"
    if not status or (
        _QUESTION.search(statement) and (status != "unresolved" or re.search(r"[?？]", statement))
    ):
        return None
    if status == "committed" and _FORMER.search(owner_clause):
        return None
    owner = _owner(owner_clause) if status in {"committed", "rescheduled", "decided"} else None
    mentioned, deadline = _dates(clause, status, owner)
    return {
        "status": status,
        "relation": "refutes"
        if status in {"contradicted", "rescheduled", "cancelled", "withdrawn"}
        else "supports",
        "quote": statement,
        "mentioned_date": mentioned,
        "deadline": deadline,
        "owner": owner,
    }


def _chronology(hit: dict) -> tuple:
    try:
        dt = datetime.fromisoformat(hit.get("recorded_at") or "")
        instant = (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()
    except (ValueError, TypeError, OverflowError):
        instant = math.inf
    return instant, hit["file_id"], hit["start"], hit.get("segment_index", 0), hit["end"]


def _statements(hits: list[dict]):
    seen = set()
    for hit in sorted(hits, key=_chronology):
        for part in _sentences(hit["text"]):
            statement = part.strip()
            if not statement:
                continue
            key = (hit["file_id"], hit["start"], hit["end"], _norm(statement))
            if key not in seen:
                seen.add(key)
                yield hit, statement


def _subject(statement: str) -> tuple[str, ...]:
    subject = re.split(
        r"決定|同意|確認|拍板|改期|改到|延期|延後|提議|建議|上線|交付|部署|"
        r"(?i:\b(?:was|will|decided|agreed|confirmed|launch|release|deploy|deliver)\b)",
        statement,
        maxsplit=1,
    )[0]
    return _topic(subject)


def _anchored_topic(query: str, actions: tuple[str, ...], statements: list) -> tuple[str, ...]:
    """For 'did the May launch move?', require an unambiguous starting point.

    If that date has a named project, subsequent meetings must name it too.
    Don't infer that all launches in the workspace are the same launch.
    """
    dates = {_date_key(value) for value in _DATE.findall(query)}
    subjects = set()
    for _, statement in statements:
        claim = _claim_text(statement)
        if not _matches(actions, claim):
            continue
        if dates and dates.isdisjoint(_date_key(value) for value in _DATE.findall(claim)):
            continue
        event = _event(statement)
        if not event or event["status"] not in {"decided", "proposed", "rescheduled"}:
            continue
        subjects.add(_subject(claim))
    if len(subjects) != 1:
        return ()
    return subjects.pop() or actions


def _adjacent(first: dict, second: dict) -> bool:
    if (
        first["file_id"] != second["file_id"]
        or second["start"] < first["start"]
        or second["start"] - first["end"] > 15
    ):
        return False
    if first is second:
        return True
    if "segment_index" in first and second.get("segment_index") not in {
        first["segment_index"],
        first["segment_index"] + 1,
    }:
        return False
    left = first.get("_evidence_fingerprint") or {}
    right = second.get("_evidence_fingerprint") or {}
    return all(
        left.get(field) == right.get(field)
        for field in ("canonical_transcript_fingerprint", "library_scope")
    )


def _possible_change(context, hit: dict, statement: str, decision: dict) -> bool:
    """A named reporter may instead be a project. Never infer which.

    Only surface an explicit change in the same sentence and segment
    as a dated milestone. Keep any original decision separate and require both
    playable quotes. A separately named project stays out of the timeline.
    """
    if not context or decision["status"] not in {"rescheduled", "cancelled", "withdrawn"}:
        return False
    source, prior = context
    named = _clause_subject(statement)
    if not named or _matches((_norm(named[0]),), prior):
        return False
    prior_status = _status(prior)
    if (
        source["file_id"] != hit["file_id"]
        or source.get("segment_index") != hit.get("segment_index")
        or not (source is hit or source.get("segment_index") is not None)
        or re.search(r"[.。！？!?；;]$", prior)
        or re.search(r"專案|計畫|項目|方案|至於|另外|\bproject\b", statement, re.I)
        or not (
            prior_status == "decided"
            or (
                prior_status is None
                and re.search(r"後來|接著|然後|\b(?:later|then|subsequently)\b", statement, re.I)
                and any(_matches(words, prior) for words in _ACTIONS)
            )
        )
        or not _DATE.search(prior)
    ):
        return False
    # A separate milestone ("Hera 延到七月") stays independent unless
    # the wording signals a report, handoff or follow-up.
    if decision["status"] in {"cancelled", "withdrawn"}:
        return bool(re.search(r"決定|宣布|說|\b(?:said|decided|announced|PM)\b", statement, re.I))
    return bool(re.search(
        r"後來|接著|然後|決定|宣布|提議|說|接手|負責|改到|改期|\bPM\b|"
        r"\b(?:said|announced|decided|postponed|rescheduled|moved|delayed)\b",
        statement, re.I,
    ))


def _mark_conflicts(results: list[dict]) -> None:
    """Flag competing dates for the same literal assertion, never pick a winner."""
    previous = {}
    for hit in results:
        event = hit["decision"]
        if event["status"] != "decided" or event.get("context_quote") or event.get("unlinked"):
            continue
        dates = list(_DATE.finditer(event["quote"]))
        if len(dates) != 1:
            continue
        date = dates[0].group()
        if not re.search(
            r"月|\d{4}[-/]|January|February|March|April|May|June|July|August|September|October|November|December",
            date,
        ):
            continue
        # Compare month-only claims with each other, not with a specific day.
        key = _date_key(date)
        signature = (re.sub(r"\W", "", _norm(_DATE.sub("", event["quote"]))), isinstance(key, int))
        other_date, other = previous.get(signature, (None, None))
        if other and hit["file_id"] != other["file_id"] and key != other_date:
            event["possible_conflict"] = other["decision"]["possible_conflict"] = True
        previous[signature] = (key, hit)


def track_decisions(query: str, hits: list[dict], history: list[dict] | None = None) -> list[dict]:
    """Return one directly cited result per explicit statement, oldest first.

    Short continuations may borrow the topic, never the owner, from the
    immediately preceding statement in the same recording. An intervening
    subject or a long pause breaks the association.
    """
    question = retrieval_query(query, history)
    terms = _topic(question)
    candidates = [
        hit
        for hit in hits
        if hit.get("target", "transcript") == "transcript"
        and hit.get("file_id")
        and hit.get("text")
        and _timed(hit)
    ]
    statements = list(_statements(candidates))
    if terms in _ACTIONS:
        terms = _anchored_topic(question, terms, statements)
    if not terms:
        return []
    previous = None
    results = []
    for hit, statement in statements:
        statement, ambiguous = _for_subject(statement, terms)
        claim = _claim_text(statement)
        direct = _matches(terms, claim) and not (terms in _ACTIONS and _subject(claim))
        context = previous
        previous = (hit, statement) if direct else None
        decision = _event(statement)
        if not decision:
            continue
        if not direct:
            ambiguous = _possible_change(context, hit, statement, decision)
            if not ambiguous and (
                not context
                or not _CONTINUATION.match(statement)
                or re.search(r"專案|計畫|項目|方案|\bproject\b", statement, re.IGNORECASE)
                or any(
                    name
                    not in {"I", "It", "Confirmed", "Cancelled", "Rescheduled", decision["owner"]}
                    for name in re.findall(r"[A-Z][A-Za-z0-9_-]*", _DATE.sub("", statement))
                )
            ):
                continue
            source, topic = context
            if len(topic) > 500 or not _adjacent(source, hit):
                continue
            decision.update(
                context_quote=topic,
                context_start=source["start"],
                context_segment_index=source.get("segment_index"),
            )
        if decision["owner"] and _norm(decision["owner"]) in terms:
            decision["owner"] = None
        if terms in _ACTIONS or ambiguous:
            decision["unlinked"] = True
        results.append({**hit, "decision": decision})
    _mark_conflicts(results)
    return results
