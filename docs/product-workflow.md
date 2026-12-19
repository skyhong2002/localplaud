# Product workflow and Plaud Web parity

Status: Target product specification

## Outcome

localplaud replaces the day-to-day Plaud Intelligence subscription experience while
continuing to use a physical Plaud recorder and Plaud's raw-audio upload path. The
user records and syncs as usual, but does not ask Plaud to transcribe or summarize.
localplaud downloads the audio and owns every derived artifact and interaction.

This is workflow parity, not a promise to copy Plaud's code, trademarks, artwork, or
every commercial feature. The goal is that a Plaud user can move the same daily job
to localplaud without losing the important loop from capture to trusted action.

## End-to-end journey

```text
Capture              Ingest                 Extract
Plaud recorder  ->   Plaud raw upload  ->   download + verify + transcode
                                                  |
                                                  v
Utilize              Understand             Enrich
Ask/export/act  <-   notes + mind map  <-   ASR + align + diarize + correct
      |
      v
Review and improve -> edit transcript/speakers -> regenerate/re-index
```

The normal path must work when Plaud's transcript, summary, outline, and AI task
fields are absent. Imported Plaud artifacts are a separately labelled migration
feature, never an implicit fallback.

## Information architecture

### Observed Plaud Web baseline (read-only audit, 2026-07-10)

The authenticated Plaud Web surface was inspected without generating, editing,
exporting, sharing, or deleting anything. localplaud should preserve the useful
workflow concepts below while using local artifacts, original branding, and its own
interaction design:

- a persistent personal-workspace shell with Search, Home, library-wide Ask,
  Templates, Discover/Automation, folders, source filters, plan/usage state, and
  Settings;
- a recent-files home and an all-files table with name, duration, creation date,
  sortable columns, folders, uncategorized/trash views, and capture-source facets;
- an Add audio entry point with local file upload and Import from Plaud. The latter
  refreshes all recording metadata and existing Plaud transcript/summary artifacts
  without downloading raw audio; a metadata-only recording offers an explicit,
  per-file Import audio action when opened. The shared dialog is fully keyboard
  operable, traps and restores focus, makes background content inert, reports upload
  and catalog progress accessibly, and recovers from interrupted requests without a
  page reload;
- a file workspace that keeps the library context available while switching between
  transcript and notes, with file-level Ask and compact share/export/more actions;
- a transcript reader with a synchronized duration/player, timestamps, speaker
  labels, an explicit polished-versus-raw transcript view, and find/replace;
- notes that identify the template used, support multiple structured sections and a
  mind map, and keep generation feedback separate from editing;
- Ask at both file and library scope, including suggested questions and versioned,
  inspectable quick actions for action-item extraction, task tables, and insight
  generation. Quick actions remain grounded and read-only until the user explicitly
  saves an answer as a note;
- a searchable template library with My Space and Explore, scenario/category
  browsing, first-party and community templates, descriptions, authorship, and
  popularity signals;
- one export menu for copy transcript/notes and export audio, transcript, notes, and
  mind map; transcript export exposes format plus timestamp and speaker-label
  switches (Plaud currently offered TXT, SRT, DOCX, and PDF in the audited dialog);
- Discover includes AutoFlow, applications, integrations, and feedback. AutoFlow
  exposes enablement, notification state, a human-readable trigger/action summary,
  and currently tells Web users when rules are view-only and must be edited in the
  mobile app;
- Settings separates account/security, workspace personalization, preferences,
  custom vocabulary, private-cloud sync, authorized applications, support, and
  product information.

This list is a workflow benchmark, not a requirement to reproduce Plaud's account,
subscription, community, or cloud-sharing implementation. localplaud must improve on
it where subscription independence, local provenance, privacy, recovery, or
accessibility require a different design.

### 1. Recordings library

- Persistent navigation for Home, Search, Recordings, Ask, Templates,
  Discover/Automation, and Settings.
- Search by title and transcript content.
- Recent-files home plus all-files, uncategorized, and trash/recovery views.
- Folders/tags, capture-source, date, duration, and processing-state filters, with
  sortable name, duration, and creation-date columns.
- Folder and tag creation, rename, and deletion are available from the Library;
  removing organization only unassigns recordings and never deletes audio or derived
  artifacts.
- Every row communicates recorded time, duration, processing state, and whether
  attention is needed.
- Bulk organization, export, reprocess, and deletion of local derivatives.
- Responsive desktop split-pane and mobile list/detail navigation.

### 2. Recording workspace

- Header: editable title, date, duration, tags/folder, processing state, and actions.
- Persistent audio player with seek, speed, skip, waveform/progress, and keyboard
  controls.
- Transcript tab: click-to-seek, active-segment tracking, timestamps, speaker colors,
  speaker rename, inline correction, search/find-replace within the recording, and a
  clearly labelled switch between raw ASR and the corrected canonical transcript.
- After word alignment and diarization, mixed-speaker ASR segments are split only
  when their timed words can reproduce the source text without loss. Consecutive
  runs from the same speaker are stored as one readable paragraph when separated by
  no more than three seconds; speaker changes, unsafe text reconstruction, and longer
  silence always start a new paragraph. Paragraphs are capped at 120 seconds or 1,200
  characters so correction, editing, and subtitle export remain bounded. Word
  timestamps and confidence remain intact.
- Notes: multiple generated or user-authored note tabs, inline editing, generation
  provenance, template/model selection, and safe regeneration.
- Note to source: generated notes store no playback citations, so any note
  paragraph offers **Find in transcript** (hover, caret, or Tab). It ranks the
  paragraphs of the transcript version being viewed by shared wording (CJK bigrams
  and words, read-only, no model call) and labels them as candidates to verify by
  playing. Play only keeps the reader in the note; Play in transcript opens Sources
  at that paragraph and plays it, with a **Back to note** control that returns to
  the same passage. When only one paragraph is a close match it opens directly,
  still labelled as found by wording (with a way to search instead).
- Each view (every note, Sources, Mind map) keeps its own reading position, so
  switching tabs, the phone Sources/Notes switch, browser Back, or opening the Ask
  dock does not lose the reader's place. Browser Back first closes an open panel
  (source candidates, speaker sheet, phone note picker) without changing the page
  under it.
- Mind map: navigable hierarchy generated from the canonical corrected transcript
  and notes.
- Ask: single-file chat, quick actions, follow-up prompts, timestamp citations,
  suggested questions, reusable skills/quick actions, follow-up prompts, timestamp
  citations, source excerpts, and save-to-note.
- History: visible revisions and stage failures where useful, without overwhelming
  the normal reading experience.

### 3. Ask across recordings

- Searches corrected transcripts and appropriate notes across the whole library.
- Answers must be grounded, name their recordings, and link to playable timestamps.
- Filters may scope by date, folder/tag, speaker, or selected recordings.
- Folder, tag, capture source, user-assigned speaker display name, inclusive date
  range, and a selected recording list are enforced before vector ranking. The
  speaker filter joins each chunk's recording-local stable key to its editable name;
  anonymous labels are deliberately excluded rather than conflated across files.
  The normalized boundary is
  stored on the Ask thread, shown with the answer, and cannot change during a
  follow-up; starting a different scope creates a new thread.
- A citation opens the recording at the cited moment.
- Users can continue a durable grounded thread and save any answer as an editable
  note. Saved notes retain source moments, link back to recordings, appear in the
  recording workspace, and can be copied or exported as Markdown, edited, or deleted
  independently without altering the original Ask thread.
- Ask submission, quick actions, and follow-ups expose one accessible busy/error
  lifecycle: controls cannot double-submit an expensive request, failed requests keep
  the existing answer and composer text, and uncertain failures direct the user to
  History before retrying.
- Suggested questions and versioned quick actions for action items, cross-recording
  task tables, and recurring insights run through this same library-scoped retrieval.
  Their scope-specific prompt snapshot is durable; execution creates only an Ask
  thread unless the user explicitly saves an answer as a note.

#### Decision tracking in library Ask

Enable **Decision tracking** or ask an explicit timeline question such as
“上次決定五月上線，後來有改嗎？誰接下這件事？”. Name the project when multiple
launches could match. The same thread, history, scope, cancellation and
embedding cost policy apply. Switch the control off to return to ordinary Ask.
The controller orders literal excerpts by recording date and position, keeps
spoken dates separate from explicit deadlines, and leaves unknown owners
unassigned. Repeated speaker numbers do not establish identity. Contradictory
statements stay visible for review. The rules can flag competing dates in
otherwise matching decisions, without choosing which one is authoritative.
When the only anchor is a generic action such as a launch, each unlinked
excerpt carries a warning that it may concern a different project.

Only current local transcript chunks with verifiable revision lineage and
segment timestamps qualify. Notes, cloud imports and legacy chunks without
lineage cannot establish a decision. The controller checks the current scope,
canonical transcript, speaker registry and chunk on publication, history
display, citation navigation and new note promotion. A stale source stays in
place as an unavailable reference. An explicitly saved note remains an
independent snapshot. Missing local audio still permits transcript inspection.

Both library POST routes (`/ask` and `/ask/stream`) accept the optional boolean
`decision_tracking`. Omit it for intent detection and continuation. Limit
library questions to 4,000 characters. Decision mode ranks up to 36 indexed
seeds, checks immediate neighbors and returns up to 20 whole events or
8,000 quoted characters including context. The newest complete events take priority. A full candidate window or an
output cut marks a nonempty timeline partial. This is a bounded search, so
an empty result cannot establish that no decision was ever made. No answer
model is called. See the [offline evaluation](decision-evaluation.md).

### 4. Templates and generation

- Auto mode chooses a sensible workflow from recording metadata/content.
- Custom mode selects language, ASR profile, speaker settings, note templates, and
  LLM per file.
- Users can create templates as structured prompts and edit them by creating a new
  immutable version. Generated notes retain the exact version and prompt snapshot;
  remote execution receives the same snapshot.
- Template management has separate personal and discovery surfaces, search,
  scenario/category browsing, first-party/community provenance, description,
  authorship, and optional popularity signals.
- Multiple templates may run for the same recording without deleting prior notes.
- Long recordings use full-coverage hierarchical summarization; silent truncation is
  forbidden.

### 5. Providers, models, and execution profiles

Provider choice is stage-scoped. ASR, alignment, diarization, transcript correction,
notes, mind maps, embeddings, and Ask may each use a different local runtime, cloud
API, or remote worker. The product must not reduce this to one global “AI model”
setting.

- Reusable execution profiles group the provider, model, device/worker, stage
  options, fallback policy, privacy boundary, and optional cost ceiling for all
  enabled stages. Starting profiles include Apple Local, NVIDIA Local, CPU/Other
  Local, OpenAI Cloud, OpenAI-compatible, and Remote GPU; users can copy and edit
  them.
- Profile resolution is deterministic: system default → folder → winning durable
  AutoFlow assignment → active template version → per-recording profile →
  per-recording stage/policy patch. Lower numeric AutoFlow priority wins, with the
  higher source rule ID breaking ties. The UI shows the structured resolved layer
  chain and can return a recording to inherited Automatic mode.
- Providers advertise capabilities and health rather than relying on their names.
  OpenAI-compatible text generation, audio transcription, and embeddings are
  independently testable capabilities. A service that implements only one remains
  valid for that stage without being presented as compatible with the others.
- Local hardware detection recommends appropriate runtimes and model sizes, but the
  user remains in control. Apple MLX, NVIDIA/CUDA, CPU, and other verified backends
  expose their real device, memory, installed-model, and degraded-state information.
- Remote GPU execution uses a versioned localplaud worker contract with capability
  discovery, authenticated and idempotent jobs, minimal input access, progress,
  cancellation, checksummed results, and retryable errors. A worker never receives
  Plaud account credentials.
- Profiles explicitly declare whether data may leave the host. Local-only/no-egress
  mode cannot fall back to a cloud or rented worker. Every other fallback is visible,
  ordered, and constrained by capability, quality, timeout, and cost policy.
- `quality_floor` is a durable profile policy mapping stage names to scores in
  `[0, 1]`. Model stage capabilities may declare `quality` on the same scale;
  these are operator-assessed ratings, not automatically measured accuracy.
  A configured floor excludes fallback candidates with lower or unknown quality.
  The immutable snapshot and `POST /api/providers/resolve` retain each candidate's
  `quality_resolution` (stage, quality, floor, acceptance and rejection reason).
  Rejected candidates never execute; absence of a floor preserves legacy behavior.
- Each stage run and artifact stores the resolved profile snapshot plus actual
  provider, model, version, execution target, configuration/prompt version, timing,
  and usage/cost data where available. Later profile edits never alter old
  provenance.
- An experimental trusted-single-user Codex-backed text provider may use a supported
  local Codex CLI/app-server integration for explicitly selected correction, notes,
  and mind-map stages. It must read and enforce a protected subscription reserve
  before inference, must not scrape or copy auth tokens, masquerade as an
  OpenAI-compatible API, become an unattended public-server default, or be treated
  as evidence that OpenAI API usage is included with a ChatGPT/Codex subscription.

### 6. Automation

- Rules match source, duration, title/early-transcript keywords, folder/tag, or other
  explicit metadata.
- Actions choose transcription/diarization profile, templates, exports, notifications,
  email, or webhooks.
- Rules have ordering, enable/disable, dry-run visibility, and run history.
- Each rule has a readable sentence describing trigger, scope, conditions, and
  actions; the UI shows enablement, notification policy, last/next run where
  applicable, and which editing surface owns the rule.
- The Web App must support creating and editing local rules. If another client or
  external integration owns a rule, show it as explicitly read-only rather than
  presenting controls that cannot save.
- A failed downstream action can retry without rerunning ASR.

The local AutoFlow foundation now executes source/title/duration/folder/tag rules
after metadata sync, plus early-transcript keyword rules once a canonical local
transcript exists. A transcript rule stays pending (recording no run) until the
provenance-correct canonical transcript is available; matching reads only that
transcript's first 4,000 characters, so Plaud-only imports never trigger
automation in independent mode. Pending rules are re-evaluated during processing
after transcript correction and before notes, so a matched template, profile, or
organization action shapes the same processing cycle, and completed
(rule, version, recording) runs are never repeated by later polls or Run now.
Actions can select a note template or execution profile and
move/tag recordings. Rules are ordered, versioned, idempotent, dry-runnable, locally
editable, and retain per-recording history. Notification-enabled runs create durable,
deduplicated local inbox items only after core actions commit; unread state, dismissal,
preserved provenance, and delivery-only retry are available without rerunning ASR or
rolling back successful actions. Additional external integration action types remain
future work. AutoFlow transcript export is implemented for its automation-safe
TXT/SRT/VTT formats: each run/format records canonical transcript lineage, checksum,
size, status, error, and an independently retryable local file without rolling back
the matched rule's core actions.

A successful AutoFlow profile action is stored per recording and source rule. It is
below a manual recording override and uses the rule priority/version captured by the
successful run. A failed newer run leaves the prior assignment intact. Disabling or
deleting the rule stops future execution but does not silently undo past organization,
template, or profile actions; another successful action or a manual override changes
the recording's effective choice.

Authorized webhook destinations are durable Settings records with explicit
metadata/transcript/notes scopes and environment-only bearer secret references.
Public destinations require HTTPS and private/LAN targets require a separate explicit
allowance. AutoFlow stores a non-secret destination snapshot per run and sends a
bounded JSON payload with a stable idempotency key. Response status/excerpt, payload
hash, attempts, health, last use, and failures are retained; delivery-only retry does
not rerun processing or organization actions. See [`webhooks.md`](webhooks.md).

AutoFlow ownership is explicit. Rules created in localplaud are locally editable;
another application can mirror a rule through a stable owner/external identifier and
update it idempotently. Mirrored rules execute through the same validated local
actions and retain versioned history, but local update, toggle, and delete endpoints
reject them. Discover labels the owner and management hint, offers read-only dry-run,
and catalogs local rules, external owners, authorized webhooks, and authorized email
without pretending generic integrations are installed applications. Its edit dialog
uses the same focus trap, Escape, inert-background, focus-restoration, and unsaved-form
protections as the recording workspace; mobile rule/run history remains readable, and
failed rule actions or delivery retries stay visible without a misleading reload.

Authorized SMTP destinations use the same durable downstream boundary. Settings stores
only an environment password reference and explicit From/To addresses, TLS mode,
private/LAN allowance, subject prefix, and metadata/transcript/notes scopes. Test sends
no recording data. AutoFlow messages have stable Message-ID and delivery IDs; payload
hash, attempts, health, last use, and errors remain independently retryable without
rerunning processing or local rule actions. See [`email-integrations.md`](email-integrations.md).

Settings now groups its implemented account, processing, vocabulary, template,
provider/profile, remote-worker, and authorized-integration controls behind a
responsive section navigator with a direct system-health destination. Translated-
interface locale now has a durable English / Traditional Chinese (Taiwan) selector,
correct document language metadata, localized dates, and a centralized catalog used
by the global shell and Home, Library, recording workspace, Search, Saved notes,
Templates, Discover, Notifications, and Status pages. The recording workspace covers
transcript editing/search, playback, profiles/templates, local-data controls, Ask,
organization, and export. Settings now covers its section navigation and primary
account, security, backup, processing, vocabulary, template, provider/model/profile,
worker, webhook, email, and support controls. Template-owned dynamic helper,
health-state, error-fallback, confirmation, and action messages use the same catalog;
a template-contract test rejects new user-visible JavaScript literals that bypass the
translation helper. Provider/runtime diagnostic detail remains verbatim rather than
being mistranslated or hidden.

Workspace display preferences are durable local data rather than browser-only state:
the chosen workspace name, comfortable/compact density, IANA timezone, and
12/24-hour clock apply to every browser using the instance. The redesigned shell
uses one deliberate light theme; the stored theme preference is pinned to `light`
and Settings does not offer a theme selector. Invalid
timezones are rejected before persistence. Interface-language selection remains
unavailable until the corresponding translations exist.

Private workspace backup is available from Settings and the API for file-backed
SQLite deployments. It uses SQLite's online backup API so the snapshot is consistent
while the service remains available, and can optionally include regular files under
the configured media root. Every archive carries a versioned manifest and SHA-256;
environment/config secrets, Plaud tokens, reverse-proxy credentials, and symlinks are
excluded. Restore remains an explicit offline operation documented in
[`backups.md`](backups.md), so an active Web request can never replace the live database.
Completed archives can also be sent by HTTP PUT to an explicitly authorized HTTPS or
private/LAN destination. Credentials remain environment references; URL validation,
no-redirect delivery, a stable delivery ID, archive checksum, durable attempt state,
idempotent completion, independent retry, and authorization revocation keep this
transport separate from backup creation and restore.

Access & Security reports whether the built-in Web login and API token are configured
and that reverse-proxy authentication is external. The Web login creates durable,
expiring browser sessions using opaque cookies and peppered token hashes. Settings
enumerates them, marks the current browser, and supports immediate remote revocation.
The pre-authentication login surface follows the workspace's durable interface locale
and the light visual theme, while keeping Plaud OAuth visibly separate.
Support & About exposes package/build/runtime identity and a downloadable, no-store
diagnostics document containing only aggregate counts and non-secret switches. Tests
prove that recording identity/content, paths, URLs/addresses, errors, environment
variables, tokens, and credentials are absent. See [`support.md`](support.md).

The recording workspace now has a sticky custom player backed by locally generated
and cached ffmpeg waveform envelopes. Playback state survives tab switches and stays
synchronized with transcript segments; seek, speed, skip, deep links, and keyboard
controls share one audio element.

The Web shell uses a single white workspace sidebar (the earlier duplicate dark
utility rail was removed); the sidebar stays visible from tablet widths up and the
mobile drawer is unchanged. The recording workspace follows Plaud's interaction
model: a slim breadcrumb top bar with compact Ask/Share/Export/More actions, content
tabs above the player, a polished/raw transcript notice chip, airy speaker
paragraphs, and Ask as a closable right dock on wide viewports with the Ask tab
retained on narrow ones.

Ask entry points are off by default to keep the workspace compact: the sidebar item,
Home card, Search and command-palette handoff, `g a` shortcut, and the recording's
Ask button, tab, dock, and phone pinned input appear only after the workspace turns on
**Show Ask** (`ask_enabled`) in Settings → Workspace preferences, or the phone
Preferences switch. Turning it off hides those entry points only; Ask history, notes
saved from Ask, and the `/ask` page remain intact and reachable.

A recording can be shared with people outside the workspace: one active revocable
public link per recording serves an unauthenticated, noindex, read-only page with
the title, a Range-capable token-scoped audio stream, the canonical local transcript
with speaker display names and click-to-seek, and current local generated notes.
Plaud/cloud artifacts never appear on share pages, trash and revoked links return
404, and the share dialog keeps the authenticated workspace link separate from the
public link's create/copy/revoke controls.

Recording titles have a separate local override: editing never mutates Plaud and is
not overwritten by later metadata sync. The latest cloud title remains visible and
can be restored with one action; every local user-facing/search/export surface uses
the override consistently. Every recording with a canonical local transcript also
has a locally generated AI title with provider, model, and creation-time provenance.
The pipeline's primary note supplies it (including Auto-selected templates), and a
provider formatting omission falls back to that AI artifact's Markdown heading.
Template names, intermediate coverage labels, speaker labels, repeated noise, and
other generic headings are not accepted as recording titles; they remain due for
AI regeneration. A manual override remains display-preferred without deleting the
AI title.

The recording title follows a separate versioned contract: concrete subject/event,
optionally a colon and distinctive issues or decisions, using Taiwan Traditional
Chinese for Chinese audio. Template descriptions are never source evidence.
Template-prefixed titles are rejected even if followed by a plausible topic; a
title-only retry uses full-transcript coverage rather than a contaminated note or
the opening few minutes. Stored template snapshots remain unchanged.
Title-only evidence omits repeated short ASR fragments and deduplicates repeated
utterances without modifying the canonical transcript. When evidence still cannot
support a reliable name, a reviewed repair can restore the existing source name
or recording date instead of publishing a guessed subject.

Folder and tag metadata is editable directly from the recording header through the
same atomic organization contract used by Library bulk actions. Counts and filters
update immediately, and clearing organization remains entirely local.

Home is now a distinct operational landing page rather than an alias for All files.
It presents recent recordings, mirror/import progress, metadata-only versus local
audio counts, current processing, AutoFlow activity, attention items, and direct
import actions; the Library remains the dense filtering and bulk-management surface.

Local-data cleanup is explicit and scoped: Plaud-backed audio and waveform caches can
be removed and re-imported later, while local ASR/notes/map/index/history can be reset
separately. Plaud metadata/cloud artifacts, Saved notes, Ask history, title/folder/
tags, and the remote source are preserved by both operations.

Plaud raw audio can also operate as a reclaimable local cache. When
`store.evict_plaud_audio_after_processing` is enabled, a successfully completed
Plaud-backed recording releases its downloaded original, transcoded WAV, and
waveform cache after its processing claim is closed. The recording remains `done`:
all local transcripts, corrections, speakers, notes, mind map, indexes, provenance,
and history stay available. Playback, original-audio export, and full reprocessing
restore the raw audio through the configured read-only Plaud transport under one
durable download claim. Local uploads are never eligible for this eviction because
localplaud may hold their only copy.

### 7. Settings and system health

- Plaud OAuth and last successful sync.
- Provider connections, separately declared capabilities, model catalog, reusable
  execution profiles, profile defaults, and resolution preview.
- ASR model/device, diarization model/token, language defaults, and custom vocabulary.
- LLM and embedding providers with real model-level health checks, masked secret
  references, test actions, and explicit data-egress/cost policy.
- Remote workers with capability, device/memory, queue, version, last health check,
  and revocation state.
- Storage use, backup, retention, privacy, authentication, and remote-access settings.
- Queue/stage status, current job, retry controls, and useful errors.
- Separate, navigable sections for account/security and active sessions, workspace
  personalization, locale/preferences, custom vocabulary, private sync/backup,
  authorized applications/integrations, support, and version/about information.
- Authorized integrations show scope, provenance, last use, health, and revocation;
  destructive account/session actions are isolated from ordinary preferences.

## Processing contract

Each recording progresses through durable stage runs:

```text
discovered -> downloading -> downloaded -> converting -> transcribing
           -> aligning -> diarizing -> enriching -> summarizing
           -> mapping -> indexing -> ready
```

`ready` represents the configured minimum usable product result, not the success of
every optional integration. Stages retain independent status and may be retried from
their last valid input. The UI should expose friendly aggregate states while keeping
detailed diagnostics available.

Failed and usable-partial processing cycles are retried with durable exponential
backoff, then at a slow unattended cadence (`retry_exhausted_interval_seconds`,
default daily) rather than stopping. Newly downloaded recordings remain ahead of
retries in each bounded daemon batch; the recording UI shows the next retry, and an
explicit Resume bypasses the delay and resets the consecutive-failure budget.

The recording workspace shows the latest transcription attempt alongside any
saved transcript. **Retry transcription** previews the resolved model and
configured fallbacks, checks that the selection still matches at submission,
and reruns speech recognition before resuming dependent stages. A failed attempt
leaves the saved transcript readable. An open retry panel also checks for
attempts started in another tab. When a retry publishes new raw output, open
local raw views update their segments and speaker controls in place. A user
viewing the corrected transcript or a historical revision keeps that view.
An accepted transcription retry stores its resolved selection in the local queue.
The daemon retries interrupted work with that selection even if automatic
processing of new recordings is disabled or the automatic retry budget is zero.
A successful speech attempt commits the new raw result, attempt outcome, and a
resume checkpoint together. If interrupted after publication, the daemon resumes
dependent processing from the saved result without repeating speech recognition.
If preparation fails and no automatic retry is scheduled, the workspace shows
the error, the model saved with the accepted retry, and a separate action to
start a new retry with today's selection. Once a first transcript is available,
an open Transcript tab loads it and preserves focus on surviving controls.

Runtime admission (2026-10-18): recording processing claims share the host's
`pipeline.concurrency` limit across workspaces, daemon slots, CLI work, and manual
Reprocess/Generate notes. Admission is atomic in the database. A manual request
when full returns HTTP 409 with a retry message before changing stage artifacts;
it is not accepted into a waiting queue. Accepted requests retain their existing
force/profile options and stage scope. Daemon-owner recovery and expired-lease
recovery release abandoned slots. For accepted standalone transcription retries,
a managed worker can reclaim the current claim before the 24-hour lease expires
when it can verify that the owning process was local and has exited. Recovery
also runs while the managed worker is already active with Plaud sync disabled. Other
standalone claims, or claims whose owner cannot be verified, retain their
existing lease. Rejected requests must be retried by the user.
After a restart, the Web-only `serve` command leaves saved recording retries for
a managed worker (`localplaud run`). The recording workspace shows when a retry
or its remaining stages are waiting for that worker. The remote worker API uses
its own job queue.
Other manual processing actions persist their claim. A crash before their stage
setup may require resubmitting the original force/profile choice.

Operator maintenance (opt-in): a private durable local request pauses new managed
HTTP/daemon/voice queue items while admitted requests, detached workers and recording
stages finish. Fresh PID/birth/request-bound aggregate receipts cover the main
process and voice watcher; unmanaged CLI/backfill work and other hosts require
separate drain evidence. Health stays available and authenticated remote-job
poll/download/cancel can finish during pause. Explicit resume survives restarts and
naturally redispatches only maintenance-deferred remote work, including when
automatic processing is disabled. The gate does not add a durable manual request
payload queue or exactly-once provider billing. See [maintenance](maintenance.md)
for scope, failure semantics, and the separate first-deployment preconditions.

Local ffmpeg conversion, VAD region slicing, whisper.cpp, and disposable speech
runtimes terminate their process groups on deadline or loss of the recording
lease. Conversion defaults to 900 seconds per decode attempt
(`pipeline.convert_timeout_seconds`), region slicing to 120 seconds, and
whisper.cpp to 14,400 seconds (`asr.whispercpp.timeout_seconds`). Disposable GPU
speech keeps its configured stage timeout. Captured diagnostics are bounded;
speech-runtime failure tails stay in private, rotated local logs. Nested runners
(including Qwen's VAD ffmpeg) inherit the outer invocation's owned session/group;
only the outer controller signals that group. Inner timeout cleanup signals and
reaps its direct child without signaling its runtime or siblings. Descendants of
an inner child remain bounded by the outer invocation's lifetime and are removed
when it finishes, times out, or loses its lease. Commands that create their own
sessions/groups are outside this ownership contract. In-process model calls do
not acquire subprocess deadlines from this change.

Synthetic runtime checks run with `sh tests/run_runtime_offline.sh` (set
`LOCALPLAUD_TEST_PYTHON` to a dependency-installed interpreter if needed). The
launcher clears inherited deployment settings and credentials and installs an
interpreter-startup guard inherited by Python children: Internet sockets/DNS,
real model imports, and deployment `.env` loading are disabled. It defaults to
the bounded subprocess, admission, daemon, and guard tests; explicit pytest
arguments select other checks.

The pipeline must reach a usable result without a person. The only expected manual
step is renaming speakers, which propagates into existing notes and the index
without regeneration. Derived stages therefore end in a published artifact, not a
request for review: hierarchical reduction verifies that each round actually
contracts and, when a provider ignores output limits, finishes from per-part outputs
merged deterministically; evidence notes publish after bounded repairs with any
remaining reviewer objections listed in a closing `## 覆核備註` section and in
provenance; a recording whose model title attempts fail is named from its note text
or recording date with `fallback` provenance.

The first successful Plaud listing establishes a durable metadata-only catalog
baseline, so connecting an established account never downloads its entire history by
surprise. With automatic download enabled (the default), recordings first observed
after that baseline are downloaded and enter the worker without a Web or CLI action.
Explicit Import audio remains available for any metadata-only historical recording.

Before work starts, localplaud resolves and persists the recording's execution
profile. Each stage dispatches independently to its selected local runtime, cloud
provider, or remote worker. Retries are idempotent and preserve the resolved profile
unless the user explicitly chooses another profile; fallback never silently crosses
the profile's privacy or cost boundary.

The baseline speech stack is Whisper large-v3-turbo plus word alignment and
production-quality speaker diarization. Speaker labels are derived by the
diarization/alignment stages, not by Whisper itself.

Successful speech detection with no speech is a valid empty transcript. It must
not fall back to decoding silence or generate titles, notes, or maps from empty
text. Acoustic cleanup and re-transcription preserve raw audio, prior transcript
revisions, and human edits; no person's name is blacklisted. See
[`speech-quality.md`](speech-quality.md) for worker configuration and recovery.

## Editing and provenance

- Original audio is immutable.
- Raw ASR output, corrected canonical transcript, notes, maps, and indexes have
  explicit provenance and revision relationships.
- Speaker IDs remain stable inside a recording; display names are editable.
- Transcript edits invalidate only dependent summaries/maps/indexes, not the audio or
  ASR artifact.
- Regeneration never silently destroys user edits.
- Custom vocabulary rules are local, optionally language/case scoped, and apply as
  immutable transcript revisions after ASR and diarization. They never rewrite raw
  provider output; explicit library-wide application marks affected notes, maps, and
  indexes stale before those artifacts can be reused.

## Required export scope

| Content | Formats |
| --- | --- |
| Transcript | TXT, SRT, VTT, DOCX, PDF |
| Generated and Saved notes | Markdown, TXT, DOCX, PDF |

The recording workspace provides transcript TXT/SRT/VTT/DOCX/PDF exports with
timestamp and speaker-label controls. DOCX uses a compact long-form transcript
layout; PDF embeds Noto Sans TC so mixed Taiwan Mandarin/English remains portable.
Generated and Saved notes use Markdown-aware DOCX/PDF rendering rather than exposing
raw Markdown syntax. Audio, archive, and mind-map exports remain complementary formats.

Subtitle exports preserve cue timing and paragraph breaks. SRT and WebVTT reserve
empty lines for cue boundaries, so paragraph separators within cues use a
nonbreaking space on the otherwise blank line.
[Matroska SRT format notes](https://www.matroska.org/technical/subtitles.html#srt-subtitles) ·
[W3C WebVTT file structure](https://www.w3.org/TR/webvtt1/#file-structure)

WebVTT escapes literal angle brackets and ampersands in cue text. Chromium 158 and
FFmpeg 6.0 and 8.1.2 decoded those characters and retained both cues in a synthetic
export. SRT keeps the original UTF-8 characters in the file. In the same fixture,
FFmpeg's SRT decoder retained both cues and the paragraph spacing but stripped
angle-bracketed words. It displayed HTML entities verbatim in a separate SRT control.
[W3C WebVTT cue text](https://www.w3.org/TR/webvtt1/#caption-text) ·
[FFmpeg SRT text processing](https://github.com/FFmpeg/FFmpeg/blob/n8.1.2/libavcodec/htmlsubtitles.c)

The recording export dialog can also copy the canonical transcript with the same
timestamp/speaker controls or copy all current generated and Saved notes as Markdown.
The Library exports up to 50 selected recordings as one bounded ZIP. It reuses these
same canonical renderers, preserves requested order, excludes stale or disallowed
cloud-derived artifacts, and includes a checksummed `manifest.json` that records
transcript lineage plus every emitted, unavailable, or failed output. A partially
available selection still downloads its valid content; an entirely unavailable
selection fails without creating a misleading empty archive.

Transcript export must allow timestamps and speaker names to be toggled.

## Acceptance scenarios

1. A recording uploaded on a Plaud free account with no generated transcript is
   downloaded and becomes ready automatically.
2. Mandarin/English code-switching is transcribed with Whisper large-v3-turbo and
   distinct speakers are consistently labelled. A separate contextual AI correction
   then removes ASR stutters/repetition and fixes recognition errors without changing
   timestamps, speaker ownership, or facts; raw ASR remains directly inspectable.
3. The user corrects a name once, renames a speaker, regenerates notes, and sees the
   corrected values in notes, search, and Ask.
4. A long recording is summarized using its complete transcript.
5. Embedding failure leaves transcript and notes usable; indexing resumes later.
6. A cited Ask answer opens the right recording and seeks to the relevant moment.
7. The complete daily workflow after OAuth is usable from the Web App on desktop and
   mobile without CLI commands.
8. The same clean raw recording can complete with an Apple-local profile and with an
   NVIDIA-local or remote-GPU profile while retaining comparable timestamped,
   diarized artifact contracts.
9. OpenAI cloud text/audio/embedding capabilities and an OpenAI-compatible service's
   partial capabilities are tested independently; unsupported stages are rejected or
   routed according to the visible profile rather than guessed from the API shape.
10. A local-only profile never sends audio, transcript, prompts, or embeddings to an
    external provider, including during retries or health degradation.
11. Editing a profile does not change the provider/model/configuration provenance of
    prior stage runs or artifacts.
12. Retrying or reconnecting a remote worker neither duplicates a completed artifact
    nor discards a valid result from another stage.

## Current gaps

As of 2026-07-10, the repository has the core poll/download/process/store/UI skeleton,
but this document describes the target rather than current parity. Independent mode
now enforces local transcript provenance and safely preserves/requeues legacy Plaud
imports. Implemented pipeline stages now persist attempts, provider/model provenance,
timestamps, and failures; optional-stage errors retain usable transcript/notes and
can resume from existing artifacts. Ollama embeddings have model-aware health checks
and modern batch API support. The recordings library now supports sortable
name/duration/recorded columns, processing-state and capture-source filters, per-row
processing state with error/partial attention indicators, and a read-only trash
mirror view. Local folders/tags, uncategorized organization, counts/filters, and
atomic bulk organization are implemented without modifying Plaud cloud state.
Recorded-date and duration ranges now compose with those filters across the HTML and
JSON surfaces, use the workspace timezone for inclusive calendar days, and remain
intact when opening a recording or paging its side list. Unknown capture sources and
legacy Plaud-origin rows are filterable rather than silently omitted.
Selected recordings can also be queued for durable Resume or have only their local
processing artifacts removed in one validated operation. Active claims are rejected;
original audio, Plaud data, organization, Ask history, and editable notes remain.
Search now works without an embedding provider across local titles, the
provenance-correct canonical transcript, generated notes, and saved notes. Folder,
tag, source, and recording-date filters apply consistently; date boundaries use the
workspace timezone before lexical and semantic ranking. Timestamped transcript
matches open the player at the matching moment; note and mind-map matches open the
exact artifact, and note selection survives refresh and browser navigation. Search
and new Ask citations resolve stable speaker keys to the user's recording-local
display names without changing stored transcript/chunk identity. Semantic hits are
blended in when an embedding index is available. Recording and library Ask use that
same knowledge boundary: corrected transcript chunks are ranked with current,
proven-local generated notes and user-owned Saved notes. Note evidence keeps its
artifact id/version and opens the exact note without a fake timestamp;
speaker-scoped Ask deliberately excludes notes. Generated-note eligibility is
rechecked against current transcript lineage and stale stage state at retrieval, and
cloud/Plaud or ambiguous legacy artifacts fail closed. Note embeddings have a
separate durable document queue, so note edits remove stale note chunks immediately,
concurrent old publishes are fenced, and provider failure leaves transcript, notes,
recording status, and stage state intact for a later retry. Database startup only
discovers pending note documents and fail-closed transcript reindexes; no embedding
runs and no queued remote job resumes unless automatic processing is enabled,
`localplaud work` is invoked, or the recording pipeline is already active. Transcript and note vectors must carry the
resolved embedding identity: configured fallback spaces remain valid, while legacy
or changed identities are excluded and durably requeued without rerunning ASR.
Transcript-only reindex uses the same profile, fallback, remote-worker, fencing, and
cost contracts as the main pipeline. Pipeline stages, note indexing, and Ask reserve
against one serialized recording/library provider-cost ledger so concurrent work
cannot independently spend the same remaining ceiling. Ask queries every configured
current embedding space, and an existing thread takes a durable request lease before
provider egress so separate clients cannot append competing follow-ups. Daemon-owned
download, processing, and Ask claims carry a durable owner epoch: restart recovery
reclaims only the replaced daemon's live-looking work plus globally expired leases,
while unrelated CLI/backfill work remains fenced. Download publication is token- and
lease-conditional, so a displaced late response cannot overwrite newer raw audio.
MLX large-v3-turbo is smoke-tested on SkyLabMac, and
the code targets pyannote Community-1. VAD remains configurable with a default-off
`asr.vad.enabled` flag; production enables it on both hosts. Shared Silero supplies
MLX regions and FasterWhisper clips on the original timeline. Successful no-speech
results stay empty; missing dependencies explicitly degrade to whole-file MLX or
FasterWhisper's native VAD. Real affected recordings validate the silence repair,
while broader Taiwan Mandarin / code-switch accuracy benchmarks remain open before
changing the installation default. The durable align stage validates Whisper word timing
without calling it forced alignment. An explicit local `align:whisperx` provider now
dispatches language-specific wav2vec2 forced alignment on CUDA or CPU, persists
provider/model/version/coverage evidence, updates timing without replacing the raw
transcript identity or user revisions, and resumes completed work. It remains
default-off until owned Taiwan Mandarin and Mandarin/English recordings validate the
language models, accuracy, timestamps, speed, and memory. The subscription-
independence gate requires this `forced_alignment=true` evidence. Authenticated
real-audio diarization is verified on SkyLabMac, including
durable speaker output and resume behavior. Single-file Ask answers only from the
selected recording's transcript and notes: transcript citations seek the player,
while note citations open the exact generated or Saved note. Whole-library Ask uses
the same distinction and deep-links transcript evidence to the cited moment
(`/file/{id}?t=`). Long transcripts are summarized with full
coverage through bounded hierarchical map/reduce. Mind maps are generated from the
canonical transcript as full-coverage Markdown outlines, rendered as a collapsible
tree in the recording workspace, included in Markdown export, and downloadable as
a complete locally rendered PNG tree. Speaker identities are now persisted
per recording with stable local keys and user-editable display names
(renamed from the Web detail page and applied in transcript view, regenerated
artifacts, Ask, and export). Run-local provider labels are reconciled using clear,
one-to-one timestamp overlap; ambiguous or new voices get fresh unnamed identities
so a saved name is never silently moved to uncertain speech. One canonical segment
can also be reassigned to another stable speaker without altering raw ASR;
speaker-only revisions preserve its timed words and flow through regenerated notes,
search, Ask, and export. Transcript corrections are
stored as provenance-preserving revisions: per-segment
inline edits create a corrected canonical transcript on top of the immutable raw
ASR row, survive re-ASR, re-index in the background without rerunning ASR, and hide
stale notes/maps until explicit regeneration, with a labelled raw-versus-corrected
view switch. Plaud-derived edits remain excluded from independent mode. Find &
replace is recording-wide: one query shows per-document match counts for the
transcript and every note (read-only Plaud notes are labelled), a document chip opens
that note's own find bar, and Replace all writes one transcript revision plus a new
version of every editable note. AI notes are replaced through their editable copy,
so the generated artifact stays immutable, and note replacement edits rendered text
only, leaving link targets and untouched Markdown blocks byte-for-byte. Historical
previews and non-destructive restore-as-new-revision are implemented. Summaries, mind maps, embedding chunks, and stage runs persist their
exact input transcript lineage; notes and processing details expose it in the Web UI.
Transcript correction now dispatches through the durable stage-scoped profile rather
than being tied to one provider. Ollama, OpenAI, Anthropic, and the no-tools OpenCode
Go integration can be selected when their catalog model advertises `correct`;
provider/model/configuration provenance and no-egress policy are resolved before
execution, and unavailable providers never trigger an implicit fallback. A production
recording has completed the OpenCode Go path end to end: the immutable `ai_polish`
revision became the canonical input for notes, mind map, and embedding chunks while
raw ASR remained directly inspectable. Correction is best-effort without being
destructive: valid returned segments are applied, omitted or emptied segments retain
their source text, and recursive splitting is reserved for malformed JSON,
duplicate/unknown IDs, or explicit provider context limits. Durable stage details
report every preserved source segment and the last structural split reason.
The trusted-single-user Codex CLI boundary now also advertises generated-note and
mind-map and grounded Ask capabilities, uses GPT-6 Sol at high reasoning effort when explicitly
selected, and reads the ChatGPT subscription window before every model turn. A 5%
reserve plus 2% call headroom fails closed before the user's 3% floor can be reached;
API-key auth remains rejected by default. Ask uses the same isolated, no-tools
provider call and retains retrieval scope, citations, and durable cost reservations.
Saved Ask answers are editable note bodies with durable follow-up threads. Library
and recording Ask surfaces expose exact-scope conversation history through a
searchable, paginated desktop/mobile drawer. Threads can be renamed or deleted;
deleting one preserves Saved notes and their citations as independent local data.
New date-scoped library threads freeze the workspace timezone and exact UTC
millisecond boundaries in a versioned retrieval scope; changing display preferences
cannot move later follow-ups. Existing date scopes retain their legacy UTC meaning,
and whole-library retrieval excludes Trash before vector ranking.
Generated notes can be promoted idempotently to a provenance-linked editable copy
inside the same recording workspace. User edits affect only that copy; the original
AI artifact and its model/template/transcript lineage remain immutable.
Note generation accepts a one-shot execution-profile choice recorded as an explicit
resolution layer in stage provenance without persisting an override; the Notes "+"
control opens AI note generation (template plus AI) directly — blank manual notes
are no longer offered — and note bodies are editable in place — AI notes
promote seamlessly to their editable copy on first edit. Transcript polish rejects
provider output that would empty non-empty segments, and damaged polished revisions
can be repaired by restoring the emptied text from raw ASR as a normal immutable
revision. The opt-in Plaud import mirrors every cloud note with read-only Plaud
labelling, shows a labelled cloud transcript only when no local transcript exists,
and offers a per-recording cloud-artifact refresh; none of it enters
subscription-independence evidence.
Manual notes, Saved Ask answers, and editable generated-note copies use optimistic
versions rather than last-write-wins updates. Every real edit archives the displaced
title and exact Markdown body; history is bounded and lazy-loaded, and restoring an
older version creates a new live version while keeping citations, Ask/source links,
and generated-copy provenance unchanged. The recording workspace and Saved Notes hub
share the same keyboard-accessible desktop/mobile history drawer.
Creating blank manual notes was removed (2026-10-14). Manual notes created earlier
remain independent local data: selectable in the recording Notes workspace,
editable, versioned, searchable, exportable, and deletable, and they never claim
provider/model provenance or alter transcript, generation, Ask, or processing state.
The Templates workspace now separates My Space and Explore, with server-side search,
scenario/category browsing, provenance, descriptions, authorship/popularity signals,
prompt preview, immutable version editing, and copy-to-workspace. Other major gaps
include automation and UI polish. Automatic mode now selects the exact Plaud
Autopilot prompt captured from the user's read-only Recent templates surface; the
five locally authored default/meeting/call/lecture/personal substitutes are archived
and legacy selections migrate to Autopilot. The other active built-ins are likewise
read-only Plaud Recent prompt snapshots rather than localplaud-authored templates.
The selected template and engine provenance remain durable. Speech/correction stages
retain the pre-template profile snapshot while notes, mind maps, and indexing
re-resolve against the selected template. Reuse accepts an explicit current fallback
candidate without repeating provider calls, and a changed template key/version
invalidates the mind-map input lineage.
Provider/model/profile management and the versioned remote-worker protocol
are implemented. Local hardware/runtime detection now provides evidence-backed,
ranked Apple MLX, NVIDIA CUDA, and CPU ASR recommendations with guarded one-click
profile creation that preserves the current non-ASR stages and policy. Explicit
cross-provider fallback is stage-scoped, capability/policy validated, limited to
retryable failures, and recorded as separate attempts. Provider connection and model
health checks for remote workers use the authenticated protocol-v1 capability
handshake; a healthy worker does not imply that an unadvertised model is available.
The remaining real-hardware acceptance matrix is an engineering/deployment task,
not a user-facing benchmark feature. localplaud intentionally exposes only the
deterministic subscription-independence gate in the daily Web App and CLI.

The deterministic subscription-independence gate is available as
`localplaud acceptance-check RECORDING_ID` (or `--json` for automation). It audits
the raw-audio boundary, local provenance, timestamped speakers, notes, mind map, Ask
index, durable stage/profile state, and required TXT/SRT/VTT/DOCX/PDF transcript
exports. The automated
harness additionally exercises grounded single-file Ask with a playable citation;
see [`acceptance.md`](acceptance.md).
Each recording workspace renders this gate as an expandable checklist and exposes
the identical versioned JSON report through the API, so readiness does not require
CLI access.
Each concrete pipeline attempt is now retained in an append-only usage ledger with
profile snapshot, provider/model, outcome, latency, normalized audio/text/token usage,
and catalog-driven estimated cost. Recording and Status surfaces expose both attempts
and aggregate totals; estimates remain zero when no explicit model pricing is stored.
When a Profile sets a cost ceiling, cloud and remote stages must have explicit model
pricing (or an explicit free declaration). A conservative pre-egress reservation is
checked against all prior attempt cost; an over-budget or unknown-cost stage fails
before provider invocation and can Resume after the user changes Profile policy.


### Recording reading and sharing repair (2026-09-25)

The Notes workspace leads with the complete recording title and keeps generation
settings collapsed when notes exist; the + menu reopens those settings. On mobile,
the player stays at the bottom and the More menu stays inside the viewport. The
Share sheet now has one grouped menu for public links, clipboard actions, and
audio/transcript/note/mind-map exports. Each row opens its options inside the same
sheet, with a Back action; the header has one Share button. Notes can be copied
individually or together. Public-link options retain explicit create/copy/disable
controls and a secondary authenticated workspace link. Native sharing uses the
public URL. An independent delegated controller handles full loads, progressive
workspace swaps, and restored history, even if transcript/player initialization
fails; failed link requests expose Retry.
Public-link creation remains a deliberate action and imported Plaud content remains
opt-in. Transcript tab URLs now preserve the tab through refresh and Back.

The share sheet ships its own stylesheet with each recording fragment, so a tab
that retains an older shell after HTMX navigation still receives the current panel
layout. Its height is explicitly bounded to the viewport, with an independently
scrolling body, rather than relying on intrinsic flex sizing for the content area.

### Plaud note migration completeness (2026-09-26)

Explicit imports resolve official `data_link` bodies when a note, transcript, or
outline has no inline content. These bounded, SSRF-checked reads send no account
credentials to storage hosts; a failed body fetch fails the refresh instead of
silently reporting no notes. Imported notes retain Plaud tab names and stable
cloud identities across refreshes, including repeated note types and reordered
responses. Refresh is additive: missing cloud entries do not erase a previous
mirror, and local notes are preserved. Empty Notes workspaces offer a direct
Import Plaud notes action with in-place progress, errors, and retry.

Some official replies contain only an app-specific `plaud://image` summary-card
marker without an image download. The workspace explains this limitation and
renders the original text without a dead marker; it does not claim the card was
imported. Images supplied with supported download maps or direct HTTPS image URLs are
mirrored through the same bounded storage fetch. Mobile generation selectors
are constrained to their grid width to prevent WebKit horizontal overflow.
These migration improvements do not change the independent generation pipeline
or make existing local summaries equivalent to Plaud-generated summaries.


When Resume reuses an already forced-aligned raw transcript and the new profile
only validates its unchanged word timestamps, the stage retains the original
aligner provenance and records the new validation separately. A fresh ASR run
never inherits forced-alignment evidence from the displaced transcript.


### Individual Web App accounts (2026-10-07)

Account mode adds Google OIDC and local username/email/password login with pending
approval, user-bound revocable sessions and account management in the Web App.

### Private workspace per account (2026-10-10)

Each account owns a private workspace with its own Plaud connection, recordings,
notes, templates, organization, Ask, AutoFlow and preferences; no account sees
another's, including the owner. Speech/AI providers, remote workers and backups
remain shared and owner-managed. The pre-existing library is the owner's
workspace. See [ADR 0008](adr/0008-workspace-isolation.md). Legacy shared token
and password authentication is rejected in account mode. See [accounts](accounts.md)
for initial owner bootstrap, operator password recovery and release limits.
