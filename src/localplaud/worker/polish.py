"""Context-aware transcript correction that preserves timing and speakers."""

from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable
from dataclasses import asdict

from ..asr.base import Segment, Transcript, Word
from ..config import Settings
from ..llm.base import LLMError, LLMOutputInvalid, LLMOutputTruncated, LLMTimeout, build_llm
from .concurrent import run_ordered

PROMPT_VERSION = "transcript-polish/v5"
SYSTEM_PROMPT = """You polish ASR transcript segments for downstream notes.
Actively correct recognition errors using dialogue context and speaker continuity.
ASR spelling is not authoritative: preserving a name means preserving its intended
referent, not copying an obvious misrecognition. Resolve homophones, wrong word
boundaries, and technical terms when pronunciation and nearby dialogue strongly
support one reading. In Taiwan campus activity context, for example, a welcome
party misrecognized as「銀心派對」should be「迎新派對」. In astronomy context,
「銀心」can be correct and must remain. These are contextual examples, not global
replacement rules. Apply the same reasoning to other words, not only the examples.
Use repeated mentions and clear self-corrections in the supplied dialogue to keep
terminology consistent. Do not substitute a merely plausible person, song, brand,
or acronym without supporting context. Distinct titles must stay distinct even
when their spellings are similar. Where multiple readings remain plausible,
retain the source wording; do not manufacture certainty or explanatory annotations.
This is lexical correction, not rewriting: preserve the speaker's factual claims
even if your world knowledge disagrees. Do not replace unclear substantive words
with ellipses, delete questions, or complete broken utterances across segment or
speaker boundaries. Never turn a fragment into an acknowledgement or answer.
Prefer minimal spelling and punctuation edits; remove only obvious within-segment
stutters or accidental duplicates while preserving meaning,
uncertainty, tone, names, numbers, dates, decisions, negation, language switching,
segment IDs, and speaker ownership. Use Traditional Chinese (Taiwan) where Chinese
is present. Never summarize, invent, merge, split, or add commentary. Return only
JSON: {\"segments\":[{\"id\":integer,\"text\":string}, ...]} with exactly one
entry for every target segment and no context segments."""
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "text": {"type": "string"},
                },
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["segments"],
    "additionalProperties": False,
}


def _chunks(segments: list[dict], limit: int) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    start = 0
    size = 0
    for index, segment in enumerate(segments):
        cost = len(str(segment.get("text") or "")) + 80
        if index > start and size + cost > limit:
            ranges.append((start, index))
            start = index
            size = 0
        size += cost
    if start < len(segments):
        ranges.append((start, len(segments)))
    return ranges


def reasoning_reserve(provider) -> int:
    """Reasoning tokens to add to a correction call's text budget.

    Uses the effort this provider will actually run with: correction may lower
    the configured effort (``polish_reasoning_effort``).
    """
    from .summarize import reasoning_reserve_tokens

    cfg = getattr(provider, "cfg", None)
    return reasoning_reserve_tokens(
        getattr(provider, "name", None), getattr(cfg, "reasoning_effort", None)
    )


def _json_completion(value: str) -> dict:
    cleaned = value.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", cleaned, flags=re.DOTALL)
    if fenced:
        cleaned = fenced.group(1)
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise LLMOutputInvalid(f"transcript polish returned invalid JSON: {exc}") from exc
    if not isinstance(result, dict):
        raise LLMOutputInvalid("transcript polish response must be a JSON object")
    return result


def _propose_corrections(
    transcript: Transcript,
    settings: Settings,
    *,
    progress: Callable[[dict], None] | None = None,
    provider=None,
) -> dict:
    """Return a corrected copy with identical segment/timestamp/speaker structure."""
    from .transcript_quality import require_usable_transcript

    quality = require_usable_transcript(transcript)
    provider = provider or build_llm(settings.llm)
    if not provider.available():
        raise LLMError(f"transcript polish provider unavailable: {provider.name}")
    source = [asdict(segment) for segment in transcript.segments]
    polished = copy.deepcopy(source)
    for item in polished:
        if not str(item.get("text") or "").strip():
            item["text"] = ""
    calls = 0
    attempts = 0
    split_retries = 0
    kept_source = 0
    kept_missing = 0
    kept_emptied = 0
    kept_invalid = 0
    # Segments whose correction did not fit the output budget even on their own.
    truncated_segment_ids: list[int] = []
    remapped_chunks = 0
    last_split_reason: str | None = None
    output_chars = 0
    request_input_chars = 0
    response_output_chars = 0
    skipped_empty_segments = sum(not str(segment.get("text") or "").strip() for segment in source)
    chunk_chars = getattr(provider, "polish_chunk_chars", settings.pipeline.polish_chunk_chars)
    if (
        isinstance(chunk_chars, bool)
        or not isinstance(chunk_chars, int)
        or not 1_000 <= chunk_chars <= 60_000
    ):
        raise LLMError("transcript polish chunk budget must be between 1000 and 60000")
    ranges = list(_chunks(source, chunk_chars))
    target_segments_total = sum(bool(str(segment.get("text") or "").strip()) for segment in source)
    target_segments_completed = 0
    # Chunks that are not finished yet, including ones in flight; a split replaces
    # one chunk with two. Shared by every worker, like the counters above.
    unfinished = len(ranges)
    # Chunks are independent: context comes from the source, never from another
    # chunk's output, so overlapping them cannot change what any one chunk returns.
    parallelism = (
        max(1, int(getattr(settings.pipeline, "polish_parallelism", 1) or 1))
        if getattr(provider, "supports_parallel_calls", False)
        else 1
    )
    lock = threading.Lock()
    reserve = reasoning_reserve(provider)

    def report_progress() -> None:
        if progress is None:
            return
        progress(
            {
                "strategy": "contextual-segment-map",
                "segments": len(source),
                "target_segments_total": target_segments_total,
                "target_segments_completed": target_segments_completed,
                "chunks_completed": calls,
                "chunks_total": calls + unfinished,
                "attempts": attempts,
                "split_retries": split_retries,
                "kept_source_segments": kept_source,
                "last_split_reason": last_split_reason,
            }
        )

    report_progress()

    def process_range(_index: int, first: tuple[int, int]) -> None:
        nonlocal calls, attempts, split_retries, kept_source, kept_missing, kept_emptied
        nonlocal kept_invalid, remapped_chunks, last_split_reason, output_chars
        nonlocal truncated_segment_ids
        nonlocal request_input_chars, response_output_chars, target_segments_completed
        nonlocal unfinished
        stack = [first]
        single_segment_retries: dict[int, int] = {}
        while stack:
            start, end = stack.pop(0)
            target_indexes = [
                index for index in range(start, end) if str(source[index].get("text") or "").strip()
            ]
            if not target_indexes:
                with lock:
                    unfinished -= 1
                continue
            targets = [
                {
                    "id": index,
                    "speaker": source[index].get("speaker"),
                    "text": source[index].get("text", ""),
                }
                for index in target_indexes
            ]
            request = {
                "language": transcript.language,
                "context_before": [
                    {
                        "speaker": item.get("speaker"),
                        "text": item.get("text", ""),
                    }
                    for item in source[max(0, start - 2) : start]
                ],
                "target_segments": targets,
                "context_after": [
                    {
                        "speaker": item.get("speaker"),
                        "text": item.get("text", ""),
                    }
                    for item in source[end : min(len(source), end + 2)]
                ],
            }
            request_json = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
            with lock:
                attempts += 1
                request_input_chars += len(SYSTEM_PROMPT) + len(request_json)
            # The output is roughly the corrected input text plus JSON scaffolding.
            # CJK text can reach ~2 tokens per character, so a flat budget truncates
            # long chunks mid-string and the response fails to parse.
            target_chars = sum(len(str(item["text"] or "")) for item in targets)
            try:
                raw_response = provider.complete(
                    request_json,
                    system=SYSTEM_PROMPT,
                    temperature=0.1,
                    max_tokens=max(2048, len(targets) * 80 + target_chars * 2) + reserve,
                    json_schema=RESPONSE_SCHEMA,
                )
                with lock:
                    response_output_chars += len(raw_response)
                response = _json_completion(raw_response)
                returned = response.get("segments")
                if not isinstance(returned, list):
                    raise LLMOutputInvalid("transcript polish response has no segments array")
                by_id: dict[int, str] = {}
                for item in returned:
                    if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                        raise LLMOutputInvalid(
                            "transcript polish returned an invalid segment entry"
                        )
                    if not isinstance(item.get("text"), str):
                        raise LLMOutputInvalid("transcript polish segment text must be a string")
                    item_id = item["id"]
                    if item_id in by_id:
                        raise LLMOutputInvalid("transcript polish returned duplicate segment IDs")
                    by_id[item_id] = item["text"].strip()
                expected = set(target_indexes)
                unexpected = set(by_id) - expected
                renumbered = False
                if unexpected:
                    # Local models sometimes ignore the given IDs and renumber the
                    # segments from 0 or 1. When the response is a complete,
                    # in-order renumbering, map it back positionally instead of
                    # discarding otherwise valid corrections.
                    returned_ids = [item["id"] for item in returned]
                    if len(returned_ids) == len(target_indexes) and returned_ids in (
                        list(range(len(returned_ids))),
                        list(range(1, len(returned_ids) + 1)),
                    ):
                        by_id = {
                            index: by_id[given]
                            for index, given in zip(target_indexes, returned_ids, strict=True)
                        }
                        renumbered = True
                    else:
                        raise LLMOutputInvalid("transcript polish returned unexpected segment IDs")
                # A local model can omit a segment while otherwise returning valid
                # corrections. Preserve those source segments instead of recursively
                # rerunning the whole chunk: omission must never lose transcript text,
                # and the successful corrections remain useful downstream.
                missing = expected - set(by_id)
                for index in missing:
                    by_id[index] = str(source[index].get("text") or "").strip()
                emptied = [
                    index
                    for index in target_indexes
                    if str(source[index].get("text") or "").strip() and not by_id[index]
                ]
                if emptied:
                    # The model can legitimately empty filler-only segments, but it
                    # can also empty substantive text. In both cases the safest
                    # degradation is the original timed segment, not an expensive
                    # recursive retry that may repeat the same omission.
                    for index in emptied:
                        by_id[index] = str(source[index].get("text") or "").strip()
            except LLMOutputTruncated as exc:
                # The reply ran out of output tokens: a smaller request fits. One
                # segment that still does not fit keeps its original timed text
                # (already in ``polished``) and is reported as an uncorrected
                # degradation, so correction completes and notes are not blocked;
                # resending the same request would only be truncated again.
                if end - start <= 1:
                    with lock:
                        kept_source += len(target_indexes)
                        truncated_segment_ids.extend(target_indexes)
                        last_split_reason = str(exc)
                        target_segments_completed += len(target_indexes)
                        unfinished -= 1
                        report_progress()
                    continue
                midpoint = start + (end - start) // 2
                stack[0:0] = [(start, midpoint), (midpoint, end)]
                with lock:
                    unfinished += 1
                    split_retries += 1
                    last_split_reason = str(exc)
                    report_progress()
                continue
            except LLMTimeout as exc:
                # A timeout on a multi-segment request is usually its size. Retry the
                # same coverage as two smaller requests; a single segment that still
                # times out is a provider failure and fails the stage for retry.
                if end - start <= 1:
                    raise
                midpoint = start + (end - start) // 2
                stack[0:0] = [(start, midpoint), (midpoint, end)]
                with lock:
                    unfinished += 1
                    split_retries += 1
                    last_split_reason = str(exc)
                    report_progress()
                continue
            except LLMOutputInvalid as exc:
                if end - start <= 1:
                    if single_segment_retries.get(start, 0) < 1:
                        single_segment_retries[start] = 1
                        stack[0:0] = [(start, end)]
                        with lock:
                            split_retries += 1
                            last_split_reason = str(exc)
                            report_progress()
                        continue
                    # One segment the model cannot return validly must not fail the
                    # whole stage: keep the original timed text (already present in
                    # ``polished``) and move on, recording the degradation.
                    with lock:
                        kept_source += len(target_indexes)
                        kept_invalid += len(target_indexes)
                        last_split_reason = str(exc)
                        target_segments_completed += len(target_indexes)
                        unfinished -= 1
                        report_progress()
                    continue
                midpoint = start + (end - start) // 2
                stack[0:0] = [(start, midpoint), (midpoint, end)]
                with lock:
                    unfinished += 1
                    split_retries += 1
                    last_split_reason = str(exc)
                    report_progress()
                continue
            chars = 0
            for index in target_indexes:
                polished[index]["text"] = by_id[index]
                chars += len(by_id[index])
            with lock:
                if renumbered:
                    remapped_chunks += 1
                kept_source += len(missing) + len(emptied)
                kept_missing += len(missing)
                kept_emptied += len(emptied)
                output_chars += chars
                calls += 1
                unfinished -= 1
                target_segments_completed += len(target_indexes)
                report_progress()

    run_ordered(ranges, process_range, parallelism)

    result = Transcript(
        segments=[],
        language=transcript.language,
        duration=transcript.duration,
        provider=provider.name,
        model=getattr(provider, "model", None),
        has_speakers=transcript.has_speakers,
    )
    result.segments = [
        Segment(
            text=item.get("text", ""),
            start=item.get("start", 0.0),
            end=item.get("end", 0.0),
            speaker=item.get("speaker"),
            words=[Word(**word) for word in item.get("words", [])],
        )
        for item in polished
    ]
    return {
        "transcript": result,
        "provider": provider.name,
        "model": getattr(provider, "model", None),
        "prompt_version": PROMPT_VERSION,
        "detail": {
            "strategy": "contextual-segment-map",
            "transcript_quality": quality,
            "chunk_chars": chunk_chars,
            "chunks": calls,
            "attempts": attempts,
            "split_retries": split_retries,
            "kept_source_segments": kept_source,
            "kept_missing_segments": kept_missing,
            "kept_emptied_segments": kept_emptied,
            "kept_invalid_segments": kept_invalid,
            "kept_truncated_segments": len(truncated_segment_ids),
            "truncated_segment_ids": sorted(truncated_segment_ids),
            "remapped_renumbered_chunks": remapped_chunks,
            "last_split_reason": last_split_reason,
            "skipped_empty_segments": skipped_empty_segments,
            "segments": len(source),
            "changed_segment_ids": [
                index
                for index, item in enumerate(polished)
                if item.get("text") != source[index].get("text")
            ],
            "input_chars": len(transcript.text),
            "output_chars": output_chars,
            "request_input_chars": request_input_chars,
            "response_output_chars": response_output_chars,
        },
    }


def _normalize_script(transcript: Transcript) -> Transcript:
    """Deterministically render Chinese segments in Taiwan Traditional characters.

    ASR output often mixes Simplified and Traditional script. Script is not a
    contextual judgement, so it is fixed before the model proposes edits; the
    model and its reviewer then only spend effort on wording.
    """
    from ..zh import to_taiwan_script

    language = (transcript.language or "").lower()
    if language and not language.startswith("zh"):
        return transcript
    result = copy.deepcopy(transcript)
    for segment in result.segments:
        segment.text = to_taiwan_script(segment.text)
        for word in segment.words or []:
            word.text = to_taiwan_script(word.text)
    return result


_EFFORT_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4}


def _with_correction_effort(provider, settings: Settings):
    """Lower the provider's reasoning effort for correction, never raise it.

    The provider keeps a private copy of its configuration, so the shared settings
    and every other stage (notes, mind map, Ask) keep their own effort.
    """
    wanted = settings.pipeline.polish_reasoning_effort
    cfg = getattr(provider, "cfg", None)
    current = getattr(cfg, "reasoning_effort", None)
    if wanted is None or current is None or not hasattr(cfg, "model_copy"):
        return provider
    if _EFFORT_RANK.get(wanted, 99) >= _EFFORT_RANK.get(current, 0):
        return provider
    provider.cfg = cfg.model_copy(update={"reasoning_effort": wanted})
    return provider


def polish_transcript(
    transcript: Transcript, settings: Settings, *, progress=None, dispatch_guard=None
) -> dict:
    """Generate, independently review, and publish only approved contextual edits."""
    from .correction_review import review_corrections

    original = transcript
    transcript = _normalize_script(transcript)

    provider = _with_correction_effort(build_llm(settings.llm), settings)
    if dispatch_guard is not None:

        class BudgetedProvider:
            def __getattr__(self, name):
                return getattr(self.inner, name)

            def complete(self, prompt, **kwargs):
                # Reservations are one durable row per stage attempt, so concurrent
                # calls take turns recording theirs; the model call itself overlaps.
                with self.guard_lock:
                    dispatch_guard(
                        {
                            "input_chars": len(prompt) + len(kwargs.get("system") or ""),
                            "output_tokens": kwargs.get("max_tokens", 2048),
                            "projection": True,
                        }
                    )
                return self.inner.complete(prompt, **kwargs)

        guarded = BudgetedProvider()
        guarded.guard_lock = threading.Lock()
        guarded.inner = provider
        provider = guarded
    result = _propose_corrections(transcript, settings, progress=progress, provider=provider)
    hosted = bool(getattr(provider, "supports_parallel_calls", False))
    review = review_corrections(
        transcript,
        result["transcript"],
        provider,
        # A hosted large-context provider takes many edits per request, which stops
        # the same neighbouring text being resent for every handful of edits.
        budget=(
            max(result["detail"]["chunk_chars"], settings.pipeline.polish_review_chars)
            if hosted
            else result["detail"]["chunk_chars"]
        ),
        progress=progress,
        parallelism=(
            max(1, int(getattr(settings.pipeline, "polish_parallelism", 1) or 1)) if hosted else 1
        ),
    )
    detail = result["detail"]
    detail["review"] = review
    detail["strategy"] = "contextual-propose-review"
    detail["attempts"] += review["calls"]
    detail["request_input_chars"] += review["input_chars"]
    detail["response_output_chars"] += review["output_chars"]
    detail["script_normalized_segment_ids"] = [
        i
        for i, (before, after) in enumerate(
            zip(original.segments, transcript.segments, strict=True)
        )
        if before.text != after.text
    ]
    detail["changed_segment_ids"] = [
        i
        for i, (before, after) in enumerate(
            zip(original.segments, result["transcript"].segments, strict=True)
        )
        if before.text != after.text
    ]
    detail["output_chars"] = len(result["transcript"].text)
    return result
