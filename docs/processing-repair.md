# Scoped processing recovery

For an operator-requested backlog repair, run on the controller **as the
localplaud service user**, from the deployment working directory (so the normal
`config.toml` and database are used):

```sh
.venv/bin/python scripts/maintenance/repair_processing.py --dry-run /private/path/queue.json
.venv/bin/python scripts/maintenance/repair_processing.py /private/path/queue.json
```

The manifest contains `recordings`, each with an `id` and initial
`outcome: "pending"`. It is private operational data; never commit it. Back up
the database before an explicit model migration. `--dry-run` prints, per
recording, what the runner would do (`action`, `would_run`, provider status,
stage states) and claims, runs and saves nothing. The runner refuses to start
as any other user than the database file's owner, because pipeline output and
the SQLite WAL must stay owned by the service account.

The runner works in-process, with no web credential: each recovery takes the
same durable claim and runs the same pipeline entry point as the Web App's
**Resume** (`reprocess`, or `reprocess-force` for a model migration) or
**Generate notes** (`generate-notes`, when every speech stage is complete). This
works unchanged when accounts are enabled, which reject shared API tokens. It
runs one recording at a time to completion, persists progress atomically, and
uses a file lock to prevent duplicate runners. It never takes a recording that
another process holds: a live claim (the daemon, the Web App, another runner)
is waited out, and a busy or concurrent claim does not spend an attempt. It
waits for new downloads and other active processing first, and for the selected
Codex provider's quota reserve instead of changing providers or disabling
reserve protection. Speech recovery can run once during that wait.
`--max-attempts` (1–3, default 3) bounds recoveries per recording; persistent
failures are marked `needs_attention` in the manifest, not falsely completed in
the library.

Maintenance: each recovery registers the runner in the maintenance control
directory for exactly as long as it runs (`runner-<id>.json` and a lock file
it holds), under the same lock as `maintenance begin`, and records the digest
of the claim it holds. So none starts while maintenance is paused (the item
waits as `waiting_for_maintenance`, without spending an attempt), and
`maintenance status` is not quiescent while a runner holds its lock: it lists
it under `runners`. A recovery already running finishes, then the runner waits.
Stop the service only after `status` reports quiescent, as usual. Liveness is
the kernel lock itself: the kernel drops it when the process ends for any
reason, so it does not depend on process listings, locale or time zone. If it
cannot be established, `status` fails closed rather than report quiescent. An
unsafe or unreadable control directory also counts as paused, without spending
attempts.

Stopping the runner: SIGTERM, SIGHUP and Ctrl-C end it cleanly at any point.
Its claim is released (by its own digest if it still holds it), its running
stage closes as interrupted, and the recording returns to the normal queue. If
the runner is killed outright, or is stopped again during that cleanup, its
record stays with the claim digest while its lock is gone: `status` reports it
with `"alive": false` and does not block, and the daemon (on its next work
tick) or the next runner releases exactly that claim, closes the running stage
as interrupted and requeues the recording. A recording claimed by anyone else
is never touched, and a runner whose liveness is unknown is left alone.

A `runner-*.json` record that cannot be read safely (corrupt, wrong owner or
mode) keeps `maintenance status` failing closed; other runners' claims are
still recovered. Inspect it, make sure no runner is running (`pgrep -f
repair_processing.py`), then remove that record and its matching
`runner-<id>.lock` from the control directory.

With accounts enabled, the runner adopts each recording's own workspace, so a
manifest can name recordings from any account, and new downloads or active
processing in any workspace take priority. It refuses to start when its
SQLite database file does not exist (a relative path from the wrong
directory), or, for another database, when the download directory is owned by
a different user.

For an explicitly authorized model migration, set each item's `target_asr_model`.
An existing local transcript from another model triggers `force=true`; subsequent
attempts resume once the new raw transcript exists. The normal pipeline preserves
human revisions. Old generated notes remain until successful replacements.
Optional manifest `required_stages` maps stage names to exact `connection` and
`model` selections. If those change before submission, recovery stops for that
recording instead of using another model. Select the intended execution profile
through the provider service before starting this runner.

`counts`, per-item `observed`, and `provider_status` report progress. A runner exit
does not imply all recordings succeeded: inspect `needs_attention` and the normal
stage errors. An OS service can keep the runner alive across terminal closure;
its logs and manifest must stay outside version control.

The speech image installs Qwen forced alignment's Korean (`soynlp`) and Japanese
(`nagisa`) tokenizers. Build-time smoke checks execute both tokenizers, because
importing the Transformers auto classes alone does not detect these missing
language dependencies. This does not force a language or change ASR models.

When all recorded speech stages have completed (or were explicitly skipped),
recovery uses the local transcript to regenerate notes, the mind map, and indexes
through `/generate-notes`. It does not fetch evicted audio or rerun ASR. The normal
automatic queue also recognizes this state without requiring a prior manual
notes request. Failed or degraded speech stages still require speech recovery;
Plaud-imported transcripts do not qualify. Backoff, retry caps, and active claims
continue to apply.

Evidence-note repair reviews receive the preceding review's outstanding issues.
They check those fixes and substantive regressions against the source, with the
same quality threshold as the initial review. They retain bounded attempts and
never accept an unresolved substantive issue just because retries ran out.
Accepted extraction and draft checkpoints remain reusable across retries.

New recordings take priority over maintenance. Download batches are newest-first;
the processing queue never reserves a retry slot ahead of an eligible new download.
Before starting each queued retry it checks for newly arrived downloads again.
The maintenance runner waits while eligible new audio or another active processing
claim exists, without consuming a repair attempt. Already running processing is
not preempted; new audio gets the next available dispatch opportunity.
