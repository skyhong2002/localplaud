# Offline evaluation of cross-recording decisions

The [synthetic corpus](../tests/fixtures/decisions/meetings.json) contains 49
questions, 77 expected citations and twelve questions that should get no decision
cards. Each question has at least two recordings. All names, speakers and
utterances were invented for this test. The [runner](../scripts/eval_decisions.py)
creates a fresh in-memory SQLite database for each question and discards it
afterward. It needs no audio, credentials, network, provider runtime or weights.

## Reproduce

Run from a checkout with the development dependencies already installed.
The repository's offline guard blocks outbound sockets, real model imports and
dotenv loading. The JSON goes to stdout. Redirect to a fresh private file to
keep a run for comparison.

```sh
env -i PATH="$PATH" PYTHONPATH="$PWD/tests/runtime_guard:$PWD/src:$PWD" \
  PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 OPENBLAS_NUM_THREADS=1 \
  LOCALPLAUD_CONFIG=/dev/null .venv/bin/python -m scripts.eval_decisions

LOCALPLAUD_TEST_PYTHON="$PWD/.venv/bin/python" \
  sh tests/run_runtime_offline.sh -q tests/test_decision_eval.py
```

A candidate failure or an interruption that fails to cancel exits nonzero.
Inspect `failures` for the case ID, missing spans, unexpected or duplicate
citations, attribution mismatches and ordering errors. The tests also inject
wrong links, offsets, claims and out-of-scope candidates to check the scorer.

## What the comparison measures

- The parameterized pytest cases exercise the rules directly on all visible
  canonical segments, without a database or mock embedding. Run just those
  cases with `-k rules_on_visible_canonical_text`.
- Both paths in the JSON report use the application's workspace isolation, vector ranking and
  decision rules. The profile and embedder are mocks. The latter hashes
  character bigrams into 4,096 dimensions without seeing the answer key.
- `baseline_top6_rules` takes the six highest ranked ordinary Ask hits for
  the current question, adds recording times and runs the same extractor.
  This control measures the effect of changing retrieval and validating
  context. It bypasses ordinary Ask generation and publication checks, so it
  cannot establish how an earlier model or production release would answer.
- `candidate_ask_rules` calls `qa.answer` in decision mode with the supplied
  history and scope. It exercises query resolution, transcript ranking,
  expansion, canonical revision checks, extraction and citation validation.
  The runner observes the candidates passed to the real extractor.
- `mock_interruptions` sets the stop flag when the Ask source callback fires.
  The attempt must raise `AskCancelled` after receiving sources and before
  emitting answer text. The normal scored attempt then retries the question.
  This measures cancellation at the worker boundary. Browser disconnects
  and thread persistence need separate integration checks.
- No answer model runs. These are fixed regression cases. They measure
  neither general linguistic accuracy nor live provider or network latency.

## Read the report

Ratios are `[count, denominator]`. A case passes only when the entire ordered
timeline matches, all expected evidence was retrieved, and no extraneous
citations or out-of-scope candidates appeared.

| Field | Meaning |
| --- | --- |
| `retrieved` | Annotated spans present among candidates for extraction, out of all expected spans. Recording ID, text fragment and time window must all match. |
| `supported` | Correct citations out of all emitted citations. Each must independently match the canonical quote, recording time, status, support or refutation, owner, spoken date, deadline, context, conflict flag and playable target. Matching is one-to-one. |
| `in_window` | Correct recording links with both source offset and URL seconds inside the inclusive reference interval, out of all expected spans. Missing citations count against coverage. |
| `seek_error_s` | Count, mean and maximum absolute difference between the URL offset and the annotated segment start for matched file and quote pairs with numeric offsets. This measures link precision. A real media clock requires browser verification. |
| `refused` | Questions with no emitted decisions out of those explicitly labelled for abstention. Exceptions count as failures. |
| `latency_ms` | Sample count, wall-clock mean and nearest-rank p95 across the scored calls. Excludes seeding, scoring and the interrupted attempt. The candidate includes validation and bookkeeping that the simpler control omits. |

## Extend the corpus

Each meeting is dated at 04:00 UTC on its stated calendar date. Each segment
is a pair of seconds and verbatim text. Repeated speaker keys are local to
their recording. A `revision` supersedes the original segments. Set
`index_stale` to leave the old chunks in the index. The fixtures also exercise
Trash, deletion, a second workspace, frozen recording scope, same-name projects,
Mandarin and English, a prior answer invalidated by corrections, a noisy meeting,
negation, uncertainty and conditional questions.

Add an ordered `expect` list with a recording ID, inclusive time interval,
distinctive supporting substring, status and relation for each event. The
optional `owner`, `mentioned_date` and `deadline` fields default to unknown.
If a statement relies on an adjacent segment, supply its exact
`context_quote` and `context_start`. Mark competing assertions with
`"possible_conflict": true` on both rows.
For abstention cases use `"expect": []` and explain the reason in `refuse`.
Keep all fixtures synthetic.

## Browser acceptance

With the development dependencies, Playwright and Chromium already installed,
run these two opt-in checks from the repository root. Use a clean checkout
without deployment settings. Neither check uses a real provider.

```sh
env -i PATH="$PATH" HOME="$HOME" PYTHONPATH="$PWD/src:$PWD" \
  LOCALPLAUD_CONFIG=/dev/null .venv/bin/python -m pytest -qs \
  tests/ui/ask_decision_browser.py tests/ui/decision_browser.py
```

The first check starts the controller on an ephemeral loopback port with
startup jobs disabled. It uses a temporary SQLite database, the actual SSE
handler, a mock embedding and silent WAVs made in the test. It checks the
media clock, overlap highlighting, return focus, follow-ups, expired
references and transcript-only navigation at desktop and phone widths.
The 320-pixel Traditional Chinese case activates playback and the return
link with Enter.
The second supplies simulated streams for slow, interrupted, partial and
error states. Set `DECISION_CHROMIUM` and `CHROMIUM_EXECUTABLE` to an existing
Chromium executable to override Playwright's default in the two checks.
Set `DECISION_SCREENSHOTS` to an empty output directory for synthetic screenshots.
