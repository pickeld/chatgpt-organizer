# Implementation plan: ChatGPT live sync batches and progress

**Outcome:** Validated conversations become visible in Organizer as their batches commit, without waiting for the crawl or pipeline to finish. A controlled stop keeps the last staged details and closes the run as partial. The Import card shows the active stage and detail counts even for runs started by the scheduler, another tab, or `organizer sync`.

The first production run (crew notes: `prod-run-1.md`) stopped on detail request 281 after roughly 13 minutes. A ~5-second `Retry-After` was saved as the cooldown, staged details were discarded, and the CLI run was invisible in the card. The fix must address all three, not just make the progress bar move.

Inputs: [repo rules](../../AGENTS.md), [architecture](../../docs/ARCHITECTURE.md), [API](../../docs/API.md), prior [backend](../../docs/plans/live-sync-backend.md) and [frontend](../../docs/plans/live-sync-frontend.md) plans, and the batching backend (crew notes: `research-batching-backend.md`) and frontend (crew notes: `research-batching-frontend.md`) research.

## 1. Decisions and invariants

- **One logical import, one final snapshot per run that finalizes.** Reuse the export importer's `_ImportRun` and `_finalize_import`: multiple short SQLite transactions write inventory, then a single finalizer publishes the snapshot. No per-batch snapshots, verification, or pipeline. An interrupted or failed write can leave committed batches but no snapshot.
- **Listings outside `import_lock`; details, flushes and finalization under one acquisition.** The lock is non-blocking, but no SQLite transaction stays open across a network call, pace delay or `Retry-After`. This deliberately supersedes the old fetch-outside-the-lock rule. Per-batch unlocks would let recovery fail our `running` row and another importer publish a new baseline under us.
- **Create the `imports` row in the first successful flush transaction**, not at run start. Audit each committed batch's membership changes in that transaction. `ORGANIZER_LIVE_SYNC_BATCH_SIZE` defaults to 50 validated detail objects; the byte limit can flush earlier.
- **No migration needed.** Reuse `imports`, `snapshots`, `snapshot_conversations.observed` and `sync_state`. Do not rewrite or reclassify prior export/live imports or their snapshots. Partial live coverage never marks missing or shrinks membership by omission; carry prior evidence with `observed = 0`. Keep `VERIFIED_INVENTORY_COVERAGE` and `VERIFIED_PROJECT_COVERAGE` both `False`. Real moves still use existing evidence rules. Account-side access stays GET-only; authorization, write gates, export deduplication, and export import semantics are unchanged.

## 2. Fixed additive contract (implement both tracks against this)

`GET /api/chatgpt/status` and `GET /api/status` → `live_sync` both add the same `running: LiveSyncProgress | null`. Updated servers emit `null` when inactive; TypeScript treats the property as optional for older servers. This is a local read, not an outbound poll.

```jsonc
{
  "running": {
    "run_id": "live_123",             // opaque stable ID; not a job or import ID
    "job_id": "job_456",              // string | null; null for CLI
    "job_kind": "chatgpt_sync",       // "chatgpt_sync" | "sync" | null (CLI)
    "started_at": "2026-12-03T10:00:00Z",
    "updated_at": "2026-12-03T10:03:00Z", // UTC heartbeat
    "stage": "fetch",                 // "list" | "fetch" | "import" | "verify"
    "conversations_seen": 1840,       // distinct IDs from accepted listing items, not DB rows
    "details_total": 250,             // int | null; null while listing, exact selected queue size thereafter
    "details_fetched": 63,            // distinct validated details; includes staged but not yet committed
    "conversations_imported": 50,     // distinct accepted detail rows in committed flushes
    "batches_committed": 1,           // increments once per committed write batch, including a nonempty tail
    "requests": 84,                   // actual upstream sends, including retries/exchange
    "import_id": "imp_789"            // string | null; null until first flush commits
  }
}
```

`conversations_imported` counts detail observations accepted by the writer (including a validated unchanged detail processed by the writer, excluding a stale or skipped body). It excludes listed-only touches, carried rows and project writes. A membership-only flush thus advances `batches_committed` without advancing the imported count. Never derive imported from fetched or from attempts. `details_total: 0` is a known empty queue, not unknown and not an error. On a partial run, `details_fetched` need not reach `details_total`.

Add **only** `conversations_imported: int | null` to `RunSummary` (new summaries always emit an integer, including 0; old persisted summaries may omit it or serialize as null). Preserve existing fields, issue enums, job/result shapes, and sync/probe POST status codes, auth and deduplication. Use the existing `Job.stage`, `progress` (0..1), and `message` for job-backed runs; `result` remains terminal-only. `running` covers the live read/import/verification step, not the subsequent local pipeline. The same browser job continues to report its named pipeline stages after `running` clears; CLI live progress is visible without a job.

Terminal cases:

| Case | `RunSummary` and storage |
|---|---|
| Successful live step with no anomaly | `succeeded` even when `inventory_complete=false`; one finalized import/snapshot, including the existing valid listing-only path. |
| Coverage gap, object skips, or budget stop | `partial` if a snapshot finalizes; flush any tail and publish its IDs and actual totals. Keep issue precedence `credential_echo` > `budget_exhausted` > `coverage_unverified` for non-terminal warnings. Preserve the existing valid budget-limited listing-only result. |
| Hard upstream stop after a committed flush or with validated details in the buffer | Flush the safe tail, finalize a partial snapshot, and return `partial` with import/snapshot IDs and the terminal issue (e.g. `rate_limited`, `token_expired` or `blocked_cloudflare`). Keep pause/cooldown and diagnostics, including echo counts as applicable. The accepted imported count can be zero if all fetched details were stale. |
| Hard upstream stop with no validated details and no committed flush | `failed`, null import/snapshot IDs; no publication of listing metadata alone. Count safe earlier pages and requests even here. |
| Local batch/finalize failure | Roll back only the failing transaction. `failed` / `import_failed`, report the last committed count and any already-persisted `import_id`; `snapshot_id=null` if finalization failed. Mark the existing row `failed` with a fixed sanitized error/audit; do not generate a snapshot from contaminated in-memory state or verify anything against it. |
| Lock busy or stale listing baseline | `busy` / `busy`, no new row/snapshot and no detail sends. Do not clear or replace another run's active progress. |

`imports.status` remains `running` during the operation, `succeeded` if the writer finalized successfully (even when live coverage was partial), and `failed` for a failed/interrupted write. A subsequent pipeline failure must not undo import counts or hide a prior terminal upstream stop; keep that primary stop in `issue`, reporting the sanitized pipeline failure in the existing pipeline/job error path. Use `pipeline_failed` as today when there is no primary stop to preserve. Only a published snapshot is `landed` for live-triggered verification/pipeline.

## 3. Backend track

1. **Writer:** In [export_importer.py](../../backend/organizer/integrations/export_importer.py), extract the provider portion of `_run_provider_import` into a run-scoped writer with open/flush/finalize operations and one `_ImportRun`, `ParseStats`, warning accumulator and clock provenance. Keep `import_conversations(..., expected_snapshot_id=...)` as the existing one-shot wrapper for other callers/tests: its data writes and finalization still share one transaction, including the `complete=True` test path. The live path opens the writer once and commits each flush separately; do not call the wrapper per batch. At open, recover interrupted imports **before** creating our row, compare latest snapshot to the listing baseline, and freeze `prev_rows` / prior-present count. In the first live flush, insert the `running` row (`source_sha256=live:<run_id>`) atomically with data so a rollback cannot leave a phantom import. Reuse parse, stale timestamp guard, upserts, archived fallback and provider project precedence. Drain new membership audit events into each transaction (including any final listed-only writes); keep the export path's final audit behavior intact and avoid duplicate events in the live finalizer. A live flush returns its accepted-detail delta only after commit; the terminal transaction runs carry-forward, snapshot and import-completed audit just once.

2. **Listings and details:** Split `crawl`/`resolve` in [chatgpt_sync.py](../../backend/organizer/discovery/chatgpt_sync.py) into listing collection, per-ID evidence resolution against the finished listing context, and one detail/write loop. Reuse the same conflict, clean-last-project, archive and freshness rules; precompute listing indexes once, not once per batch. Use page callbacks from `scan_offset`, `scan_sidebar` and `scan_project` to accumulate count-only progress even if a later page throws; a partially reported page count is not proof of coverage. Keep the existing per-listing request reserve. Capture a baseline before listings, then reject a changed snapshot at writer open; refresh the stored index under the lock before choosing the detail queue so previously committed but snapshot-less rows are also considered. Run the reader and all lock-bound writes on the same thread/event loop (including when `_run_async` hands the whole coroutine to a worker); no `to_thread` around a flush, no re-entry into import/recovery.

3. **Batch contents and stop handling:** On first flush apply safe project metadata once and `observe_listed` for known never-selected IDs without rewriting messages. If a valid listing-only run has no detail batch, flush that work before finalization; retain the valid empty-run behavior. Selected IDs not dealt with by a detail write get any *independently safe* listed fallback only at the end, not at every flush. Track validated fetched IDs, missing/failed IDs, processed IDs, fresh eligible membership IDs, provider names, conflict counts and pending-detail count independently of the raw detail buffer. Flush, commit and release bodies after each size threshold, and flush the remainder when the queue drains or a controlled stop occurs. Catch typed upstream stops with the writer still accessible under the import lock, then close normally as described above; do not try to flush after a local DB failure or an abrupt process death. Preserve the five-fresh-object failure streak across flushes and retries. Derive deferral from run-wide read-success and failure sets (not `len(buffer)`); clear successfully read deferred IDs, merge object-level failures once in `record_run`, keep caps/order, and do not defer all unattempted or globally rate-limited IDs.

4. **Credential and evidence boundaries:** Do not stage a detail before both the reader's credential-echo quarantine and shape/ID validation. An echoing listing item or detail never supplies new imported evidence for that item; skip a detail echo in the final listed fallback too, carrying existing evidence if present. Listing-envelope echo still stops and pauses without publishing; object-level skips leave other batches valid. Never include chat titles, IDs, fetched strings, credentials, raw errors/headers, or cursors in progress or job messages. IDs in the API are Organizer run/job/import IDs only. Final verification uses the one final snapshot, actual fresh non-conflicting membership and provider names, and the run's initial `observed_at` (marks made later are not settled). Release `import_lock` before verification/pipeline; no verification without finalization.

5. **Memory, pacing, retries:** In [chatgpt_reader.py](../../backend/organizer/integrations/chatgpt_reader.py), extract the single-send operation from `_get` and wrap it with a live-run-only retry loop. Retry the identical logical `GET` (same auth mode, path and params) on a valid `Retry-After` of at most 120 s, accepting seconds or HTTP-date. Use at most two retries per request, waiting `max(server_delay, 5s * 2^retry_index, remaining_pace)` with a 120 s inline-wait cap. Missing/malformed or longer advice stops rather than guessing a short delay. Double the effective spacing once on the first 429 for the rest of that run (not on each 429); do not change domains, auth mode or retry other HTTP failures. Every wire attempt consumes the current listing/detail quota and deadline; recheck after auth, before/after sleep and before each send, and bound a request by remaining time as well as its own timeout. If budget prevents another retry after 429, preserve `rate_limited` rather than reporting generic budget exhaustion for that request. Set terminal live cooldown to `max(terminal wall time + 900s, parsed retry_at, any still-active stored cooldown)`; do not set it after a successful inline retry. Pauses remain for existing auth/access/schema cases. Probes remain single-attempt, including the session exchange; a live run may retry that same logical exchange at the HTTP layer on 429 only, publishing one success or cached terminal failure. Use monotonic time for durations and wall time for HTTP-date/cooldown. Keep read-only transport and redaction rules unchanged.

   Replace the cumulative `detail_bytes` stop with **per-flush** byte accounting (`max_staged_bytes` stays 64 MiB by default). Return or expose the validated detail's decoded response size without re-serializing it. A response remains bounded by `min(max_response_bytes, max_staged_bytes)` (default max response 32 MiB). If the next validated detail would overflow the buffer, flush the previous buffer before adding it; account for up to one additional bounded in-flight response in peak memory. A single oversize detail stops as `budget_exhausted`, still flushing the preceding safe tail. Reset pending byte/count accounting on commit, not total fetched/deferral state. Crossing 64 MiB over many successful batches is no longer itself a reason to stop; request/deadline/response budgets remain hard limits.

6. **Settings and queue:** In [config.py](../../backend/organizer/config.py), map `ORGANIZER_LIVE_SYNC_BATCH_SIZE` to a validated positive `LiveSyncCfg.batch_size` (default 50). Raise the default for **live detail** spacing to 3 s while keeping 2 s for listings/probes; use a `detail_min_interval_seconds` floor (default 3, configurable under `live_sync` in YAML) with `max(min_interval_seconds, detail_min_interval_seconds)`. Keep the existing general interval override and document the new floor. In `select_details`, select by the existing eligibility rules but globally sort non-deferred, versioned candidates newest first regardless of new/missing/changed category (stable ID tie-break). Retain oldest-checked-first for unversioned work and deferred IDs last, oldest failure first. Versioned details from committed batches are skipped on subsequent runs when listing timestamps are still comparable.

7. **State and publication:** In `chatgpt_sync.py`, store `current_run` inside `sync_state['chatgpt_live']`, publish it as `running`, and update with `_update_state` rather than overwriting the row. Start only once `outbound_lock` is held and gates are confirmed. Keep that lock through live summary publication (release the *import* lock before verification); recheck the cooldown inside the outbound guard to avoid a racing queued run slipping past a new cooldown. Initialize state at `list`, publish `fetch` with the exact queue total, publish count-only stage/progress deltas and heartbeat (e.g. at most once per second for routine updates, every 10 s during pace/IO/retry waits); never emit a second write transaction around a sleep. In the batch transaction, atomically publish committed counters and `import_id` with the batch. `live_sync_status` ignores invalid/missing heartbeats, heartbeats older than 120 s, or job IDs no longer `running`; GET does not recover imports or mutate state. A normal terminal write stores the summary, deferral, pause/cooldown and clears only its matching `run_id` marker in the same RMW; busy contenders cannot clear a marker or replace a still-active run's previous summary. An old post-import pipeline failure must not replace a newer run's summary (guard by `import_id`). Treat heartbeat as display liveness, never a lock.

8. **Service wiring:** Define typed nullable progress/summary fields in [api/schemas.py](../../backend/organizer/api/schemas.py), including the older-summary default; the shared [services.py](../../backend/organizer/services.py) fallback emits `running: null`. In [routes_chatgpt.py](../../backend/organizer/api/routes_chatgpt.py), pass `ctx.job_id`, kind and `ctx.set_stage` to `run_live_ingest`; keep Sync now and probe request semantics (probe can set its existing `probe` job stage). In [sync.py](../../backend/organizer/discovery/sync.py) and [scheduler/jobs.py](../../backend/organizer/scheduler/jobs.py), pass scheduled job metadata/stage and forward `on_stage` to both pipelines; never acquire the live lock from inside the inbox lock. Scale monotonic job progress: list gets a small fraction based on consumed listing quota; detail fraction uses logical finished attempts (success/object skip, no double count on 429), `import`/`verify` consume the final live slice. Give the live step most of the active sync bar (e.g. Sync now live 0–65%, pipeline 65–100%; scheduled with live enabled inbox 0–15%, live 15–70%, pipeline 70–100%). Keep named pipeline stages and throttled job messages like `63 of 250 details fetched; 50 imported` or `Waiting to retry ChatGPT`; ensure stage changes don't suppress the next meaningful message via `JobContext` throttling. In [cli.py](../../backend/organizer/cli.py), show imported in `_live_rows` and print significant stage/batch progress without printing every fetch; `--json` remains clean and includes the count. Exit 3 on `failed`, 0 on landed `partial`, unchanged otherwise.

### Contention and interrupted-process behavior

- **Export / CLI:** An export that lands during listing causes stale-baseline `busy` before a detail fetch; do not merge two baselines. During detail/finalize, a competing process or thread gets `ImportBusy`, without touching importer history. An upload accepted by the same server's single worker queues behind its live job; a server upload job that starts while **another process's** CLI owns the lock follows existing busy/failure behavior (the upload may need to be retried, as its temp file is cleaned). Inbox stays for its next run and existing CLI busy reporting remains. Ordinary reads use committed rows in WAL and remain available. GET/queue preflight is advisory; the locks still decide races.
- **Crash between batches:** The last transaction either fully commits (data, membership audit and counters) or rolls back. Committed rows remain in inventory; the last published snapshot is unchanged, and there is no verification of an unpublished run. Kernel releases the lock; startup/next import recovery marks the `running` import failed. The stale progress expires, and `last_run` is the last finalized attempt, not a fabricated interrupted hit. The next crawl starts listings at zero and consumes the committed index; where no fresh membership can be established, carry unobserved evidence rather than treating committed data as proof. Do not attempt to replay or roll back stored conversations.

## 4. Frontend track

- [api/types.ts](../../frontend/src/api/types.ts): Add `LiveSyncProgress`, optional `running?: LiveSyncProgress | null` and `RunSummary.conversations_imported?: number | null` exactly as above. No message parsing or new client endpoint.
- [api/queries.ts](../../frontend/src/api/queries.ts) and authenticated [AppShell.tsx](../../frontend/src/components/layout/AppShell.tsx): Observe the shared status query in the shell so updates also reach Conversations, Projects and Overview. Poll at ~2 s while active, ~10 s while enabled/configured but idle to discover a CLI/scheduler run, ~60 s otherwise; nudge status once on successful Sync now and retain existing job polling for locally started jobs. With a single shell effect, watch `(run_id, batches_committed)`; on its first observed nonzero batch or increase, invalidate stats, projects (including details), imports and the conversation-list prefix; refresh `/status` for last import as needed. Do not invalidate on heartbeat, per-detail progress, or elapsed time. Keep prior list data during refetch and respect current filters/page. On observed live completion (including marker expiry/replacement or an unseen fast run detected via changed `last_run`), invalidate final inventory and verification keys. Retain the job-terminal refresh for derived analysis/review/names/overlaps plus plans/operations/audit on success or failure; track a status-discovered scheduled/manual job through terminal when needed so completion refresh does not depend on staying on Import. Share invalidation helpers; no per-batch analysis refetch. CLI's post-live local analysis has no job to follow; it is not part of this progress contract.
- [LiveSync.tsx](../../frontend/src/components/LiveSync.tsx) and [lib/liveSync.ts](../../frontend/src/lib/liveSync.ts): Use one progress line for a matching job or external active run, with stage labels, `fmtCount` fetched/total and imported counts, and sensible singular/zero/null rendering. E.g. `Reading from ChatGPT · 63 of 250 details fetched · 50 imported`. Show indeterminate listing progress; a known zero detail queue must not produce `NaN`. Suppress duplicate active-job lines; keep own queued, pipeline, terminal/error and probe feedback. Disable both start buttons while a live run is active, distinguish the previous attempt from current progress, and retain fallback for servers without `running`. Do not toast for somebody else's run. On a partial stop show the action hint plus the count that landed; remove “nothing changed” from `import_failed` copy. Explain that conversations appear by batch and analysis runs at the end.
- [ui/progress.tsx](../../frontend/src/components/ui/progress.tsx): Support the existing Radix `value={null}` as an actual indeterminate indicator, with a reduced-motion-safe style and accessible label/no bogus percentage. Keep determinate callers unchanged. Announce stage changes or new commits politely without announcing every fetched detail.
- [api/mock.ts](../../frontend/src/api/mock.ts): Make elapsed-time job/status views share one idempotent advancement path. Simulate listing (unknown total), multiple batches with real synthetic additions to the conversations map while still running, a tail, then terminal/pipeline. Publish one synthetic import row on the first batch and update it at finalization. Add an already-running scheduled or CLI scenario; status-only polling must advance it. Don't touch seed data in `mock-data.ts` or add real content.

## 5. Documentation and rollout

- [docs/API.md](../../docs/API.md): Add the JSON shape, field meanings, heartbeat expiry, unknown versus zero total, upstream stop versus local write failure, retained counts/IDs, same status projection, and bounded inline 429 handling plus stored cooldown. Document inventory being visible before the final snapshot and follow-up analysis.
- [docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md) and [backend plan](../../docs/plans/live-sync-backend.md): Replace the old lock/atomic/fetch-hard-failure language with the split phases, transaction boundaries, one snapshot, recovery/visibility gap, batched audit and verification invariants. Update the [frontend plan](../../docs/plans/live-sync-frontend.md) where it describes job-only polling and terminal-only refresh.
- Document nonsecret batch/pace config in [.env.example](../../.env.example) and [docs/DEPLOY.md](../../docs/DEPLOY.md); wire batch-size pass-through with default 50 in [the project's Compose file](../../docker-compose.chatgpt-organizer.yml) so the deployed container can actually receive it. Keep live sync disabled on the stack until owner-approved rollout; do not edit Portainer or touch production data/credentials in implementation/validation.

## 6. Verification after implementation

Use synthetic fixtures, `FakeChatGPT`/`MockTransport`, a fake wall + monotonic clock, and a file-backed SQLite DB for concurrency/crash tests. For a meaningful mid-run assertion, pause a later detail at a barrier and read through a separate connection (or the authenticated inventory API); don't inspect the writer's uncommitted connection.

| Test location | Focused additions/adjustments |
|---|---|
| [tests/test_service_chatgpt_sync.py](../../tests/test_service_chatgpt_sync.py) | Batch size 2–5 for multi-batch tests plus a synthetic 51+ detail case verifying default first publication at 50. Assert mid-run inventory, one running imports row, no new snapshot, atomic committed progress/audit; then one partial or successful final snapshot and no duplicate audit. Parametrize controlled stops before first detail/within first batch/after a batch plus tail (429, 401, Cloudflare, budget and systematic object failure), exact independent counts and cooldown/pause. Seed prior export **and** provider rows: carried rows/`last_seen_at`/membership/missing flags remain correct, stale/echo/conflicted evidence never verifies, fresh prior-batch evidence can, and real membership-only moves appear. Check accurate listing-page counts on a hard listing error, deferred IDs across several flushes, and no secret canaries in persisted state, audits, logs or API/job output. Check both status paths, CLI/no-job and scheduled/job metadata, stale/terminal heartbeat, failure clearing by owner and a busy contender not clearing it, job stage/message/fractions and CLI JSON/exit policy. |
| [tests/test_importer_ordering.py](../../tests/test_importer_ordering.py), [tests/test_importer_import.py](../../tests/test_importer_import.py), existing service sync/import tests | Inject a local write/finalize fault after a committed batch; verify committed count and failed row with no snapshot. Abrupt interruption after commit: use a child process terminated at a barrier, or a fatal exception outside normal failure handling; then verify lock recovery, audit, old snapshot and next-run skip of already committed comparable details. Move existing stale-baseline export injection from `get_conversation` to a **listing** request; add a **different-thread/process** contender during details that gets `ImportBusy`. Same-thread hooks re-enter and can fail their own live row via recovery; they are not contention tests. Verify same-worker import queues and previous export API/importer tests remain green. |
| [tests/test_chatgpt_reader.py](../../tests/test_chatgpt_reader.py), service tests for integration | 5-second and date-form 429 followed by success on same request; repeated 429 capped at two retries, long/missing/invalid header, no room under time/request budgets, double pace afterward, 15-minute minimum across fresh run, and longer valid cooldown respected. No retries on 401/Cloudflare, no probe retry, one logical session exchange. Byte-based early flush with count below threshold, aggregate across batches exceeding cap without stopping, and one oversize response preserving a safe tail. Test detail sort across versioned categories, tie and deferred/unversioned order; verify batch env mapping. |
| [frontend mock tests](../../frontend/src/api/mock.test.ts), [Import tests](../../frontend/src/pages/Import.test.tsx), [liveSync tests](../../frontend/src/lib/liveSync.test.ts), [App tests](../../frontend/src/App.test.tsx) | Mock advances by status reads and actually changes inventory before terminal; times/counters are idempotent. Verify active text and determinate/indeterminate semantics, known zero, partial with retained import, disabled actions for an externally started run, and older API/failed background refetch fallback. Exercise app-shell invalidation away from Import: one inventory refresh per new batch, none on unchanged counters/heartbeat, analysis refresh on terminal job, including failure. Keep export upload/probe and polling regressions. Use controlled timers or deferred API replies rather than sleeping through a production-sized batch. |

Run from the repo root after implementation. The requested backend-directory invocation is shown first; tests live in root `tests/`, so pass `../tests` explicitly to guarantee collection (or use the root-targeted invocation from `AGENTS.md`). Ruff must cover both trees with the backend config.

```bash
(cd backend && .venv/bin/pytest -q)          # requested shorthand; not sufficient if it collects no tests
(cd backend && .venv/bin/pytest -q ../tests)
backend/.venv/bin/ruff check backend tests

(cd frontend && npm test -- --run && npm run typecheck && npm run lint && npm run build)
```

If needed, the root equivalent is `backend/.venv/bin/python -m pytest -q`. [package.json](../../frontend/package.json) confirms `test` is `vitest run` (plain `npm test` is also one-shot), and `typecheck`, `lint`, and `build` are all real script names. After joining tracks, smoke-test against the real backend with synthetic input: start via CLI, open the Import card without clicking Sync now, see a first batch on Conversations while still running, then verify the single terminal import/partial outcome.

## 7. Risks, split, and owner decision

- **Concurrency/visibility tradeoff:** Exports from another process can be refused for up to the live detail/deadline window plus DB finalization. A crash can leave newer inventory than the latest snapshot; snapshot consumers/verification deliberately see only finalized evidence. A genuine local write failure cannot promise the staged tail was preserved.
- **Rate/throughput and scale:** 3 s pacing and inline retry waits trade throughput for fewer repeated 429s; the fetch deadline still bounds remote work. Listings/snapshot bookkeeping still scale with inventory size, although detail bodies are bounded. Newest-first may push old work back under constant new activity; comparable committed versions are skipped on later runs and existing deferred ordering remains. The UI can miss a very short transient stage, but committed batches and terminal counts are not lost. Offset-sorted lists may shift as rows arrive.
- **Parallel ownership:** Backend owns `backend/`, root `tests/`, and root deployment/docs files; frontend owns only `frontend/` including Vitest. They can start independently from §2; no shared files or ordering. Join and validate the cross-track smoke case after both implementations.
- **Owner only:** Confirm when to resume the presently disabled production ingestion. Recommended first enablement is one watched `organizer sync`, with hourly unattended ingestion restored only after the retained batch and cooldown behavior are confirmed. No unresolved implementation decision blocks either track.

## Changes from the plan

Backend track (Claude, 2026-12-03). The §2 contract is implemented as written; these are the departures and the
choices the plan left open.

- **This file.** Copied from the crew's plan with its absolute local links rewritten to repo-relative ones; the
  crew's scratch notes are named in plain text.
- **Heartbeat.** `running` also ignores a heartbeat more than 120 s *ahead* of the server clock (treated as
  invalid), not only one older than 120 s.
- **Busy contenders.** A run refused by the outbound lock keeps the stored `last_run` only while the active run's
  marker is fresh; with a stale (dead) marker it records its `busy` summary as before. A new run overwrites a dead
  run's marker at start: it holds the outbound lock, so no other marker can be live.
- **Unexpected errors.** An unexpected exception after the writer opened (a bug, not a database or upstream
  failure) marks the `running` import failed before the job fails with the fixed `LiveSyncCrashed` text, whose
  wording is now "no snapshot was published" (batches may have committed). A `BaseException` (process-death
  stand-in) leaves the row `running` for recovery, as the plan's crash case describes.
- **Hard-stop warning.** A partial run that ended on an upstream stop adds the import warning `stopped early
  (<code>): N selected conversation(s) not fetched yet; what was read is kept`.
- **Additive fields.** `import.stats.write_batches` (committed batches of the run). `RunSummary.inventory_complete`
  now comes from the finalized import's `export_complete` (identical while coverage is unverified).
- **Stages.** Job `stage` uses the same names as `running.stage` (`list`, `fetch`, `import`, `verify`), then the
  pipeline's stages. Batches commit during `fetch`; `import` is the final listed fallback and snapshot. The
  frontend needs labels for `list` and `verify`.
- **Job throttling.** `JobContext.set_stage` makes the *next* progress message bypass the 0.5 s throttle (the
  stage's first message is never dropped), rather than changing how the throttle window is counted.
- **CLI.** `run_live_sync` / `run_sync` take an `events` callback (count-only lines: stage changes, committed
  batches, retry waits) that `organizer sync` prints to stderr; `--json` passes none. The summary table also shows
  the import id.
- **Progress bar without live sync.** A scheduled `sync` with live sync disabled gives the inbox 0–40 % and the
  pipeline 40–100 % (previously 50–100 % with an unused gap).
- **Queue order.** A listed conversation without an update time (new, missing or stored) joins the unversioned
  group (never-checked first, then oldest-checked), since it has no time to sort newest first by.
- **Detail spacing floor** is YAML-only (`live_sync.detail_min_interval_seconds`), as the plan says; there is no
  environment variable for it.
- **Retry budget.** A 429 during the listings is retried against the listing share of the request cap (the cap in
  force for that request); no room for the retry there stops with `rate_limited`.
- **Not done.** The probe job does not set a `probe` stage (optional in §3.8; the frontend has no label for it).
- **Frontend plan.** [live-sync-frontend.md](live-sync-frontend.md) got a short "superseded by batching" section
  instead of in-place rewrites; the prior backend plan's lock and 429 rules are marked superseded in place.

## After review

Backend review fixes (Claude, 2026-12-03), on top of `eb33bd2`; the review is the crew's
`review-batching-backend/REVIEW.md` (scratch). No migration: the marker gains an internal `heartbeat_ttl` (an old
marker without it uses 120 s), and the deferral, summary and state formats are unchanged, so the database of the
production run already in progress needs nothing.

- **M1, one odd object.** Fixed at three layers. The reader replaces lone UTF-16 surrogates with U+FFFD in every
  decoded string and key (titles, bodies, project names, instructions). `precise_epoch` and `_epoch` return
  `None` for integers too large for a float and for times after 9999-12-31, and `_message_attachments` iterates
  only a list. Behind that, `ProviderWriter.flush` writes each detail and each project under its own savepoint:
  a data error (`OBJECT_WRITE_ERRORS`: value, type, overflow, Unicode, lookup and recursion errors, SQLite
  integrity and data errors) rolls back that object alone, database and in-memory run state, and the rest of
  the batch commits. A detail whose evidence cannot be resolved is skipped the same way before staging. A
  skipped object is counted (`fetched` still counts the detail), deferred to the end of the queue, gets a warning
  and makes the run `partial` / `coverage_unverified`. Its listing evidence is still observed but never
  verifies a plan item. Any other error (`sqlite3.OperationalError`, `RuntimeError`, `OSError`, …) is still a
  local failure of the whole batch (`import_failed`). Five fresh details in a row that cannot be stored stop the
  run as `upstream_changed` (a pause), like five 403s.
- **M2, oversize detail.** The reader raises `ResponseTooLarge` (a `BudgetExhausted`) for the per-response size
  limit. The run skips and defers that conversation and goes on (it used one request, not the budget), with the
  warning "over the response size limit". This replaces the plan's "stop" for this case; a listing page over the
  limit still ends that listing as `budget_exhausted`.
- **L1.** `_retire_stale_names` and `writer.fail()` are best effort, so the outcome reaches `_finish`. The run's
  `_Outcome` is created by `run_live_sync` and filled in place, and `_finish` runs inside the same guard. After
  any unexpected error, a known upstream stop is recorded (`failed` summary with the stop as `issue`, its
  cooldown and pause, the marker cleared) before `LiveSyncCrashed`. Without a stop only the marker is cleared, as
  before.
- **L2.** A 429 retry needs `min(request_timeout, 5 s)` of deadline left after its wait. A retry that still runs
  out of requests or time re-raises the 429, so the run stays `rate_limited` with its cooldown.
- **L3.** `_get` never retries a 429 whose operation is not its own (a cached session-exchange failure).
- **L4.** The final listed fallback is resolved before `anomalies()`.
- **L5.** `run_probe` rechecks the cooldown under the outbound lock (`CoolingDown`, no request sent). It writes
  its receipt and a 429 cooldown of `max(now + 15 min, Retry-After, stored)` before releasing the lock.
- **L6.** Fixed with the TTL, not a ticker: the marker carries `heartbeat_ttl = max(120 s, 2 × request timeout
  + 30 s)`, bounded to 630 s, which readers use. One request (and a lazy exchange before it) is the longest gap
  between heartbeats; pace and retry waits still tick every 10 s. Defaults are unchanged (120 s).
- **L7.** A `LiveSyncBusy` contender only audits `live_sync.run` and returns its `busy` summary; it never touches
  `last_run`. `record_run(contender=…)` is gone. The pre-lock `not_configured` and cooldown refusals still record
  `last_run`, as the review marked that a product decision.
- **L8.** `publish_commit` also writes the job's `message` inside the batch transaction (job runs only), so each
  commit reaches `job.message` past the 0.5 s throttle.
- **L9.** `crawl(into=…)` fills the run's `Crawl` in place. A hard stop during the listings keeps the project
  deferral and `projects_seen`; `conversations_seen` stays the marker's count while the listings are unfinished.
- **L10.** `BudgetExhausted.limit` (`requests`, `deadline`, `size`) names the limit. The warning reads "request
  budget used up (…)" or "fetch time limit reached (…)".
- **L11.** A zone-less HTTP-date `Retry-After` is read as GMT.
- **L12, docs.** API.md: `import_id` semantics (row written, not batch committed), the heartbeat TTL and the
  "ahead" rule, the busy-contender rule, `write_batches`, the new `coverage_unverified` causes, the size rule, and
  what the probe stores. DEPLOY.md: export uploads during the listings, with the real CLI message. ARCHITECTURE.md
  covers the per-object savepoint and the TTL.
- **L13, tests.** `tests/test_live_sync_hardening.py` has a regression test for each fix above; each failed on
  `eb33bd2`. It also covers the gaps the review named: a failed first flush, a finalize-only failure, stale
  details not counted as imported (also mid-run), the heartbeat and retry message during a long retry wait, and
  the exact prod-run-1 shape. The byte-flush bound in `test_live_sync_batching.py` is now `≤ ceil(38/2) + 1`, and
  its oversize test became the two-run M2 test (deferral cleared once the detail reads).
- **Skipped L13 items:**
  - The `RunSummary` without `conversations_imported` through both routes: the repro passes on `eb33bd2` and
    the route code is unchanged.
  - The seeded snapshot in the abrupt-interruption test: the crash path's snapshot handling is unchanged, and
    the new crash tests assert the stored state.
  - The ≥ 0.15 fraction floor: no progress code changed.
  - A fault in `publish_commit`: it runs inside the batch transaction like any write, and the first-flush test
    covers the rollback.
  - The same-worker upload queue API test: no job-runner code changed.
- **Repros that still fail, as intended:**
  - `test_empty_account_import_id_without_a_batch` asserts the old API.md wording; the docs changed, not the
    behavior.
  - `test_refusal_replaces_active_last_run` (both cases): the product decision above.
  - `test_exchange_fix_check[False]` asserted the old phantom retries.
  - `test_wv_crash_after_429` expects a crash that no longer happens; its cooldown assertion holds.
  - `test_probe_cooldown_race` and `test_probe_cooldown_scope` (the later-run case): the probe now refuses or
    stores 15 minutes, so the run they expected is skipped.
