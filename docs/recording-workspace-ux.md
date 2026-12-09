# Recording workspace UX benchmark

Status: evaluation procedure for the recording workspace (`/file/{id}`). Model
review scores collected with it are design review, not user research.

## Fixed data

Build the synthetic demo library, then add the fixed long meeting:

```bash
python scripts/seed_demo.py --out /tmp/lp-tools/demo --force
python scripts/seed_workspace_benchmark.py --demo /tmp/lp-tools/demo
scripts/serve_demo.sh 8771 . /tmp/lp-tools/demo
```

`seed_workspace_benchmark.py` adds `bench-long-meeting-0001`: a 2 h 3 min mixed
Taiwan Mandarin/English meeting with a very long title, five speakers (one left
unnamed), an AI-polished transcript revision, a long eight-section note
(會議紀要), a short note (會議要點), an editable note, a mind map, and a
single-file Ask thread with two playable citations. It switches the workspace to
the zh-Hant-TW interface with Ask shown (`--locale`, `--hide-ask` change that).
All content is invented; nothing calls Plaud or a model provider.

Loading, degraded and error states use recordings from `seed_demo.py`, whose ids
are stable: notes generating `b6d6ae2a79dd424c84701147`, ASR running
`f0f088c7c79ccf109fe6ec8f`, ASR failed `6990d1ec7f848282a5643b8e`, no speaker
labels `30c02df0ec8ab9eeaab8404f`, index failed `9fcd5f624565f00c2ac1418d`, and
metadata only `f758aed34aff36bb2e471f16`.

## Fixed task

1. Open the long meeting and read the long note (會議紀要) to section 3.
2. Locate where "遷移失敗時保留舊資料庫…" was said and play it.
3. Correct that transcript paragraph (or its speaker).
4. Return to the same place in the note.
5. Continue reading, switch notes, and open single-file Ask; play a citation.

Pass conditions: the matching paragraph is shown and playable; the correction is
saved as a new revision; the return lands on the same note passage (0 px shift
in automated runs); plain tab switching keeps each view's position and the
selected note; Ask citations play; every step works with keyboard only.

## Viewports and states

| Key | Viewport | Represents |
| --- | --- | --- |
| `m` | 390 × 844, touch | phone |
| `d` | 1440 × 900 | desktop |
| `mL` | 260 × 563 at DPR 1.5 | phone with 150 % text/zoom |
| `dL` | 720 × 450 at DPR 2 | desktop browser at 200 % zoom |

The interface is light-only (`theme` is fixed to light), so dark mode is not
part of this benchmark. Each round captures the same screens (open, note picker,
long note, Sources first visit, find-in-transcript hint and candidates, Sources
at the match, correction editor and saved state, speaker sheet, back at the note,
Ask open, Ask thread, citation played, mind map) plus the listed states.

## Rubric

Six equally weighted dimensions, each scored 0–10 per screen/state and averaged
per reviewer before reviewers are averaged with equal weight: task completion,
information hierarchy, readability and density, interaction and error recovery,
cross-screen consistency, and accessibility.
