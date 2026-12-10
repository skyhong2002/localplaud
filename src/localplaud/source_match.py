"""Find transcript paragraphs that most likely support a passage of a note.

Generated notes deliberately carry no playback citations (see
``note_presentation``), so the recording workspace offers "find in transcript"
on demand. This is a lexical similarity lookup over the transcript the reader
is looking at — CJK character bigrams plus Latin/digit words, weighted by how
rare each token is within this recording — not a claim that a paragraph is the
generated note's provenance. Callers must present results as candidates.

Pure functions only: no database, model, or network access.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence

_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9}
_CJK_NUMBER = re.compile(r"[零〇一二兩三四五六七八九十]+")
_LATIN = re.compile(r"[a-z0-9]+(?:[.'][a-z0-9]+)*")
_CJK = re.compile(r"[㐀-鿿豈-﫿]+")
_MARKDOWN_NOISE = re.compile(r"[*_`#>\[\]()~|]|^\s*(?:[-+]|\d+[.)])\s+", re.MULTILINE)

# Words that carry no evidence on their own in either language.
_STOP_LATIN = frozenset(
    "a an and are as at be but by do for from has have i if in is it its of on or so "
    "that the this to was we were will with you".split()
)


def _cjk_number(match: re.Match[str]) -> str:
    """Convert simple Chinese numerals (0–99) so 一月二十日 meets 1 月 20 日."""
    text = match.group(0)
    if len(text) > 3 or ("十" in text and text.count("十") > 1):
        return text
    if "十" in text:
        tens, _, ones = text.partition("十")
        value = (_DIGITS.get(tens, 1) if tens else 1) * 10 + (_DIGITS.get(ones, 0) if ones else 0)
        return f" {value} "
    if len(text) == 1:
        return f" {_DIGITS[text]} "
    return text


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = _MARKDOWN_NOISE.sub(" ", text)
    return _CJK_NUMBER.sub(_cjk_number, text)


def tokens(text: str) -> list[str]:
    """CJK bigrams (single characters for one-character runs) and Latin words."""
    normalized = _normalize(text)
    out: list[str] = []
    for run in _CJK.findall(normalized):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i : i + 2] for i in range(len(run) - 1))
    out.extend(word for word in _LATIN.findall(normalized) if word not in _STOP_LATIN)
    return out


def match_segments(
    query: str,
    segments: Sequence[dict],
    *,
    limit: int = 3,
    min_coverage: float = 0.18,
) -> list[dict]:
    """Rank transcript segments by weighted token coverage of ``query``.

    Returns ``[{"index", "start", "end", "speaker", "text", "coverage"}]`` best
    first. ``coverage`` is the share of the query's (rarity-weighted) evidence
    found in the segment, from 0 to 1. Segments that cover too little of the
    query are omitted, so an empty list means "no convincing match".
    """
    query_tokens = Counter(tokens(query))
    if not query_tokens or not segments:
        return []
    documents = [Counter(tokens(str(seg.get("text") or ""))) for seg in segments]
    count = len(documents)
    frequency: Counter[str] = Counter()
    for document in documents:
        frequency.update(set(document) & set(query_tokens))
    idf = {
        token: math.log(1 + (count - frequency[token] + 0.5) / (frequency[token] + 0.5))
        for token in query_tokens
    }
    total = sum(idf.values()) or 1.0
    scored: list[tuple[float, float, int]] = []
    for index, document in enumerate(documents):
        if not document:
            continue
        shared = [token for token in query_tokens if token in document]
        if not shared:
            continue
        coverage = sum(idf[token] for token in shared) / total
        if coverage < min_coverage:
            continue
        # Prefer paragraphs whose own text is mostly about the passage: a long
        # paragraph that happens to contain the words ranks below a focused one.
        length = sum(document.values())
        focus = len(shared) / max(len(query_tokens), min(length, 4 * len(query_tokens)))
        scored.append((coverage + 0.15 * focus, coverage, index))
    scored.sort(key=lambda item: (-item[0], item[2]))
    results: list[dict] = []
    for _score, coverage, index in scored:
        # Neighbouring paragraphs usually repeat the same evidence; keep one.
        if any(abs(index - item["index"]) <= 1 for item in results):
            continue
        seg = segments[index]
        results.append(
            {
                "index": index,
                "start": float(seg.get("start") or 0.0),
                "end": float(seg.get("end") or seg.get("start") or 0.0),
                "speaker": seg.get("speaker"),
                "text": str(seg.get("text") or ""),
                "coverage": round(min(1.0, coverage), 3),
            }
        )
        if len(results) >= limit:
            break
    return results
