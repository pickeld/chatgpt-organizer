# Plan: faster live sync, catch-up runs, live classification

Status: planned 2026-12-03 (work-crew plan step, Copilot GPT-6.2 Sol). It extends
[live-sync-batching.md](live-sync-batching.md). Keep listings first, one final snapshot per landed run,
fresh-only verification, and the existing request pacing, cooldown, privacy and account-write controls.

## Owner request (2026-12-03)
1. Stop computing chunk embeddings. Nothing reads them, and they took about 88% of the embed stage.
2. After a partial run caused by a 429 (or another stop that leaves work over), re-run when the cooldown ends
   instead of waiting for the next hourly tick.
3. "I don't want to wait for all the data to be pulled; I want to start the classification process as soon as
   the first chat arrives." Classify each committed batch during the live sync, and show the results in the app
   while the sync is still running.

Production facts behind this:
- Model: e5-large on 2 CPUs with mem_limit 3g, and swap in use.
- Embed time: 81 conversations took 2065 s, and 57 took 893 s.
- ChatGPT returns 429 after about 60–80 details. The next run waits for the next hourly tick.

**Outcome.**
- The first accepted conversation is published and classified without waiting for the default 50-chat batch.
- Each later committed batch is classified while fetching continues. Those results show in the app as
  **Provisional**.
- After a rate limit, or another stop that leaves work over, a bounded follow-up run is scheduled. The hourly
  schedule does not move.
- Unused chunk embeddings are no longer produced.

## 1. Fixed API contract

| Surface | Additive contract |
|---|---|
| `GET /api/chatgpt/status` and `GET /api/status` → `live_sync` | `next_run: {at: string, reason: "interval" \| "catch_up"} \| null` is the next eligible **automatic live** attempt, not an inbox-only tick. `backlog: number \| null` is the latest published checkpoint's count of selected details not yet attempted; `null` means unknown. A failed listing attempt may leave the prior estimate in place. |
| `LiveSyncStatus.running` | `conversations_classified: number`, starting at `0`. It counts distinct accepted conversations with a stored provisional classification in this run. It excludes results that were already current, errors, and rejected or stale details. |
| `LiveSyncStatus` | `classification_revision: string \| null`, an opaque token that changes whenever classification publishes results. It lets an open browser refresh after a CLI run's final classification, even though the CLI has no job to poll. |
| `GET /api/status` → `scheduler` | Keep `next_run: string \| null`, and add `next_run_reason: "interval" \| "catch_up" \| null`. They name the earlier armed scheduler job, which can differ from the next eligible live attempt during a cooldown. |
| Conversation lists, search, project conversation rows, detail/current result/history, and Review | Add `provisional: boolean` to `ConvRow` and `ResultOut`. It is `false` for legacy, final and unclassified rows. A historical provisional result keeps the flag after it is superseded. |
| `POST /api/review/{conversation_id}` | Add an optional `result_id`. If it is supplied and is no longer current, return `409`, so the client refreshes instead of accepting or skipping a different suggestion. Legacy callers may omit it. |

- Timestamps stay UTC ISO-8601.
- Frontend fields are optional, for older servers. An absent flag means `false`. Absent counts and schedules
  are not displayed.
- Status reads stay local.
- Existing sync and probe POST semantics, job kinds and `RunSummary` issue codes are unchanged.

## 2. Backend A: remove chunk work and classify committed batches

1. **Keep one document vector per conversation.**
   - In `backend/organizer/indexing/vector_store.py` (`embed_conversations`, ~:265), remove chunk generation,
     lookup, embedding, upserts and chunk orphan cleanup.
   - Keep conversation document hashes, model scoping and conversation orphan cleanup as they are.
   - Keep the standalone chunker (`indexing/chunker.py`) and its redaction behavior, but remove its obsolete
     vector invalidation.
   - Add `backend/organizer/storage/migrations/0005_drop_unused_chunk_data.sql`. It deletes embeddings with
     `owner_type = 'chunk'` across all models, then deletes the `chunks` rows. Keep the table and all other
     vectors.
   - Do not `VACUUM` at startup, and don't claim that deleting rows erases old copies from the WAL or backups.

2. **Hand off accepted IDs at the commit boundary.**
   - Change `ProviderWriter.flush` (`integrations/export_importer.py` ~:1829) to return the exact detail IDs
     the writer accepted, and only after the transaction commits.
   - Do not work out acceptance by subtracting `rejected` from the buffer: stale writes and unusable bodies can
     be skipped too.
   - In `chatgpt_sync._details` (~:1014), flush the first usable detail immediately. If the writer rejects it,
     the next usable detail can still become the first accepted one. After that, use the existing count and
     byte thresholds and the tail flush.
   - Enqueue accepted IDs after `prog.committed`, never inside its transaction.
   - Listing-only batches do not enqueue classification.

3. **Use one run-scoped helper thread, not inline work.**
   - At the measured rate, 50 document embeddings take about 95 s. Awaiting that after every flush would eat
     the 900 s fetch deadline and delay the next request.
   - The worker:
     - processes batches in order;
     - holds only IDs and run metadata in its queue, bounded by the run's request cap;
     - uses its own SQLite connection and event loop;
     - reuses the process's cached embedder.
   - The reader and `ProviderWriter` stay on their original thread.
   - Add a per-database pipeline guard in `backend/organizer/pipeline.py` (~:82). The batch worker and the
     ordinary `run_pipeline` entry points share it. Use a process-local guard plus a file lock, so CLI and
     server runs don't overlap.
   - If a batch can't acquire the guard within a bounded wait, it reports a preview failure rather than
     stalling live sync.
   - No pipeline path may take the import lock while holding the pipeline guard.

4. **Keep the batch pipeline scoped.**
   - Add a `run_live_batch` helper in `pipeline.py`. It runs **analyze → embed → classify** on the accepted IDs
     only.
   - Analyze:
     - Give `analyze_all` (`intelligence/conversation_analyzer.py` ~:381) an ID scope and a reusable keyword
       model.
     - Build the keyword model once from the published baseline, accumulating term counts one conversation at
       a time. On a cold start, seed it from the first batch.
     - Don't call `load_corpus_messages` per batch.
   - Reuse current analyses and document vectors by hash.
   - Retrieval:
     - Give `RetrievalContext` (`classification/candidate_retrieval.py` ~:105) a provisional mode. It uses the
       stored profiles and project vectors for the published baseline, plus known project metadata, without
       loading every member's messages or rebuilding corpus anchors.
     - When a candidate project contains the chat (in the baseline or now), use its static metadata rather than
       member-derived evidence, so the chat cannot count as evidence for its own recommendation.
     - Keep the current-project and `NO_MATCH` candidates.
   - **On the first-ever sync**, use known metadata and allow abstention, rather than skipping classification
     until the first snapshot exists.
   - Use the existing heuristic scorer for previews. The final pass still uses the configured classifier.
   - Keep final and provisional selection aligned with the configured scan rules. Don't replace an
     already-current final result just to show a preview.

5. **Publish results, then finalize once.**
   - Add the counter to `PROGRESS_FIELDS`, `_Progress` and `running_progress` in `chatgpt_sync.py`.
   - Pass batch completions back to the reader loop. Only that loop updates the marker, and only after the
     results commit.
   - Don't call `on_stage` from the worker.
   - After the last fetch or a controlled stop:
     - close the reader;
     - drain and join the worker before `ProviderWriter.finalize`;
     - call `prog.tick(force=True)` about every 10 s during the async drain;
     - keep the stage at `fetch` throughout the drain.
   - The import lock can now last through the remaining local batch work, but no transaction spans inference
     or network I/O.
   - Capture the cooldown floor at the terminal 429. Persist it without shortening a stored cooldown, and hold
     the outbound lock until the summary is published.
   - On a local write failure, drain only the work already committed, mark the import failed, and publish no
     snapshot.
   - A preview failure adds a sanitized warning, not `import_failed`. The existing final pipeline still runs if
     the import lands.

6. **Make previews visible, but keep the planner from acting on them.**
   - In `classification/pipeline.py` (~:400), when inserting the classification run and before any result is
     visible, write `stats.provisional`, `live_run_id`, `import_id`, and
     `fingerprint="provisional:" + fingerprint`. Keep that metadata in the terminal stats.
   - Publish each preview batch's results together, using `write_result` (`classification/results.py` ~:81)
     inside a short transaction.
   - The namespaced fingerprint forces the ordinary `only_changed` final pass to replace previews, even when
     content, membership and profiles haven't changed.
   - Don't add a persistent `NOTE` reason: `_refresh` carries NOTE reasons forward forever.
   - Provisional scoring is uncalibrated and still goes through the policy engine.
   - Exclude provisional results from:
     - planner inputs (`execution/planner.py` ~:230);
     - evaluation samples (`evaluation/runner.py` ~:112);
     - scoring-fingerprint selection (`classification/confidence_calibrator.py` ~:54).
   - An interrupted run may leave badged previews in history, or as the latest result, until a full pass
     succeeds. They never become plan inputs.

7. **Preserve human decisions across supersession.**
   - Join run provenance into the list, history and Review serializers in `services.py` (~:319).
   - Add the typed fields in `api/schemas.py`.
   - Pass the optional `result_id` through `api/routes_review.py` (~:41) to
     `evaluation.labels.submit_review` (~:122). Check it in the same transaction that writes the review.
   - Align the API queue with the existing same-content rule for accept, choose and no-match, not only with
     timestamp order.
   - Explicit human labels stay valid. Preview scores never become calibration samples.

## 3. Backend B: one-shot catch-up, independent of the hourly grid

**The one-shot job.**
- In `backend/organizer/scheduler/jobs.py`, add `SYNC_FOLLOWUP_ID` as a replaceable `DateTrigger` job.
- Reconcile it from persisted state:
  - at `start`;
  - at `reschedule`;
  - in a completion hook around scheduled jobs and around **Sync now** (`api/routes_chatgpt.py` ~:42).
- Use the same `JobRunner` and `sync` dedupe for the one-shot.
- Recheck eligibility when it is dispatched and when its queued function starts. A newer manual run can
  invalidate it.
- A skipped or busy callback does not count as a new low-progress attempt.
- A scheduling failure must not mask the sync result.

**Eligibility.**
- Require all of: live sync enabled and configured, an active scheduler, catch-up enabled, and no pause.
- Chain on:
  - `rate_limited`, even when listings failed before an import;
  - `budget_exhausted`;
  - positive `pending_details` from the just-landed checkpoint.
- Never use `inventory_complete=false` or `coverage_unverified` alone: both are true on almost every run.
- Veto: busy, not configured, credential echo, pause codes, and local import or pipeline failures.
- If the job reports a pipeline error while the summary keeps a primary 429, don't chain for that attempt, and
  don't change its reported issue.

**Timing and limits.**
- Schedule at `max(stored_retry_at, now, last_attempt_finished_at + min_gap) + backoff + jitter`, with 30–120 s
  of jitter.
- Arm it only if it comes before the first **eligible** interval tick.
- An earlier raw tick during a cooldown may still service the inbox without sending live requests. Keep its
  grid unchanged.
- Apply the same automatic min-gap before the live step in `discovery/sync.py` (~:155), so a catch-up run close
  to the hour isn't followed immediately by another crawl.
- `run_live_sync`'s cooldown check under the lock stays the final guard.

**Backoff.**
- Store the last processed attempt identity, the low-progress streak and any suppressed attempt in a separate
  `sync_state` row. Don't touch `chatgpt_live`'s `record_run` contract.
- Don't increment the streak on a restart, or when the same attempt is reconciled again.
- Defaults:
  - a 5-minute minimum gap;
  - a rolling cap of 48 started `sync`/`chatgpt_sync` jobs in 24 h, counting hourly and manual jobs (the cap
    disables only catch-ups);
  - healthy progress means at least 5 fetched details.
- One low-progress run still gets the normal retry after the cooldown. Consecutive low-progress runs add 15 min,
  then 30 min, then fall back to hourly until an attempt makes healthy progress.
- Config knobs, in `config.py` (SyncCfg ~:55) and `config.yaml`: `sync.catch_up_enabled`,
  `catch_up_min_gap_minutes`, `catch_up_max_runs_per_day`, `catch_up_min_progress`.
- Catch-up is on by default when live sync and the scheduler are enabled. Wire the `ORGANIZER_SYNC_CATCH_UP=false`
  kill switch through `docker-compose.chatgpt-organizer.yml`.

**Status.**
- `SyncScheduler.next_run()` and `info()` report the earlier armed job.
- Use one shared local schedule projection in `api/routes_status.py` (~:20) and `routes_chatgpt.status` for the
  live-specific timestamp and the backlog.
- Report no automatic live start when paused, disabled or not configured.
- A GET never arms jobs and never contacts ChatGPT.

## 4. Frontend C and parallel ownership

**Live sync card.**
- In `frontend/src/api/types.ts`, `components/LiveSync.tsx` and `lib/liveSync.ts`, show `N classified` next to
  the fetched and imported counts.
- For a catch-up, show `Catch-up run at HH:MM · N left`.
- Tell a known zero apart from an unknown backlog.
- Keep the existing cooldown and pause explanations.

**Refreshing and the badge.**
- Extend `useLiveSyncWatch` (`api/queries.ts` ~:135) to invalidate Review, conversation detail and list,
  project details, search and stats when the classification revision changes.
- Keep the inventory refresh on `batches_committed`. Don't refetch on heartbeats. Keep the job-terminal refresh
  for names, overlaps and verification.
- Use one shared **Provisional** badge in Review (`pages/Review.tsx`), the conversation lists
  (`pages/Conversations.tsx`) and the classification summary (`components/classification.tsx`).
- Submit the displayed result ID, including after the Undo delay, and refresh on a conflict.
- Update the mock (`api/mock.ts`) to publish previews after batch commits and supersede them when the pipeline
  completes.

**Three independent branches.** No branch needs another branch's edits to start. Join them for end-to-end
testing.
- **A** owns:
  - the importer, live progress, indexing, classification, evaluation, the planner and the review wiring;
  - **`services.py`, `api/schemas.py`, `docs/API.md` and `docs/ARCHITECTURE.md`**;
  - the schema and fallback defaults for B's fields (`next_run`, `backlog`, `next_run_reason`). A does not wire
    scheduling.
- **B** owns:
  - the scheduler, `discovery/sync.py`, the two status and sync route modules (`api/routes_status.py`,
    `api/routes_chatgpt.py`), config and Compose;
  - a separate scheduler test file;
  - **`docs/DEPLOY.md`**.
  - B's routes enrich the existing status dictionaries, so no new service signature is needed.
- **C** owns **all `frontend/` files**. It builds against the fixed contract in §1, using mocks.

## 5. Verification, docs and rollout

| Area | Acceptance tests |
|---|---|
| Indexing | Update `tests/test_intelligence_indexing.py`. Migrate a pre-0005 DB that has chunk rows and mixed vector types: only chunk data disappears. Spy on embedding inputs to show that new, changed and scoped runs embed no chunks. Keep the conversation search, orphan cleanup, chunker and redaction cases. |
| Mid-run classification | Extend `tests/test_live_sync_batching.py`. With a fake transport and a file-backed DB, hold a later fetch at a barrier and read status and results from a second connection or the API. Verify that the first accepted chat is classified before the next default-size batch and before any snapshot, on a fresh DB and on a seeded one. Cover: later batches; a rejected or stale first detail; listing-only and rollback cases; 429 and budget tails; slow-worker heartbeat and the fetch deadline; contention; worker failure; recovery from an interrupted run. Assert: one final snapshot, one final profile pass, supersession with unchanged content, unchanged review labels, and no planning or calibration driven by previews. |
| Catch-up | Use fake UTC time and deterministic jitter. Cover: a failed-listing 429 with a stale checkpoint; a partial 429; a budget stop; positive and zero backlog; every veto; cooldown extension; restart before and after the cooldown; cadence preservation; min-gap at adjacent ticks; the daily cap; the low-progress reset; manual, interval and date dedupe. Assert the actual outbound sends and timestamps, including zero sends during a cooldown, not only that a date job exists. |
| Frontend | Extend `App.test.tsx` (the watcher), `pages/Import.test.tsx`, `pages/Review.test.tsx` and `api/mock.test.ts`. The result and badge appear away from Import mid-run. The badge clears on the final replacement, including for a CLI run with no job. A heartbeat alone does not refetch. A delayed accept cannot target a replacement suggestion. |

Commands, run from the repo root:

```bash
backend/.venv/bin/python -m pytest -q
backend/.venv/bin/ruff check backend tests
cd frontend && npm ci && npm run lint && npm run typecheck && npm test && npm run build
```

**Docs.**
- `docs/API.md` (A): field semantics, timing, review conflicts.
- `docs/ARCHITECTURE.md` (A): the worker, the locks, the provisional lifecycle, document-only embeddings
  (remove "plus chunk vectors" at ~:163).
- `docs/DEPLOY.md` (B): defaults, the kill switch, restart behavior, and the longer possible import-lock hold.
- `docs/SPEC.md` (A): analysis can still window long messages without keeping a chunk vector index.

**Rollout risks and open questions.**
- A rolling upstream quota could make extra listings counterproductive. Measure details fetched per attempt and
  how often cooldowns happen before tuning the backoff.
- On the current 2-CPU / 3-GiB limit, measure the time to the first classification, the final drain time, and
  peak RSS and swap, with realistic synthetic batches. Don't infer an end-to-end speedup from the embedding
  timings alone.
- Compare provisional with final changes in Review, and check that reviewed, unchanged chats do not reopen.
- This rollout does not resolve encryption at rest or secure erasure.
- No implementation decision blocks the three branches.

## Changes from the plan

Piece B (branch `feat/live-catch-up-b`), as built:

- **A new module.** The eligibility rules, timing, the backoff row and the status projection live in
  `backend/organizer/scheduler/catch_up.py`. `scheduler/jobs.py` only arms, dispatches and reconciles, and both
  status routes call `catch_up.with_schedule`. The module reads `chatgpt_live` through `chatgpt_sync.load_state`
  and never writes it.
- **Attempt identity.** `RunSummary` has no run id, so an attempt is identified by its summary's `started_at`.
  That value survives `mark_pipeline_failed`.
- **Jitter is deterministic.** It is 30–120 s, derived from a hash of the attempt identity rather than drawn at
  random. Reconciling the same attempt again, including after a restart, gives the same start time. Tests inject a
  fixed jitter.
- **Due check.** When the one-shot fires, and again when its queued job starts, it runs only if
  `max(retry_at, last_finished + min_gap) + backoff <= now`. The full formula, which adds `now` and the jitter, is
  only used when arming the job. A catch-up job that is no longer due when it starts records
  `{"skipped": "catch_up_not_due"}` and sends nothing. It still counts as a started `sync` job for the daily cap.
- **Streak rules.**
  - The streak grows only for a low-progress attempt that has a trigger.
  - It resets on healthy progress, and also on an attempt that leaves nothing to catch up on (no trigger and no
    veto).
  - A vetoed attempt leaves it unchanged.
  - Attempts that sent no request (a cooldown or credential refusal) and `busy` attempts are not counted.
  - The steps are fixed constants (`BACKOFF_SECONDS = 0, 15 min, 30 min`; a longer streak falls back to hourly),
    not config knobs.
- **Local-failure suppression.** If a job body raises, or returns a pipeline error behind a kept import, and its
  live attempt started after the job did, that attempt is stored as `suppressed` in the `chatgpt_catch_up` row and
  never chains. This covers any local exception, not only a pipeline error.
- **The min-gap follows the kill switch.** The automatic min-gap in `discovery/sync.py`, and in the
  "first eligible tick" calculation, applies only while `sync.catch_up_enabled` is on. So
  `ORGANIZER_SYNC_CATCH_UP=false` restores today's behavior exactly. The gap is measured from
  `last_run.finished_at`. A skipped live step reports `live_sync: {"skipped": "min_gap"}`.
- **Status.**
  - `live_sync.next_run` reflects the armed one-shot only when its time is at or after the cooldown and min-gap
    floor. Otherwise it shows the first eligible interval tick.
  - A GET does not re-evaluate the cap or the backoff. Every sync job reconciles the one-shot, so the armed job is
    current.
  - `SchedulerStatus`, like every `Out` model, has `extra="allow"`, so `next_run_reason` passes through without a
    `schemas.py` change. `/api/status` defaults it to `null` when there is no scheduler.
- **CLI runs.** An `organizer sync` in another process is noticed at the server's next reconcile, which happens
  after its next sync job. There is no file watcher.
- **A shared test edited.** `tests/test_service_chatgpt_sync.py::test_api_status_contract` pins the exact
  `LiveSyncStatus` key set. B adds `next_run` and `backlog` to it. Expect a one-line conflict with A's
  `classification_revision` when the branches are joined.
- **DEPLOY.md and the import-lock hold.** The note about the longer import-lock hold describes A's drain behavior.
  Check its wording when the branches are joined.

After review (the owner's account is never requested faster than today's pace, never in a cooldown, never in a
loop):

- **Single use per attempt (C1, M1).** A catch-up job that passes its due check stores `dispatched=<attempt>` in
  the `chatgpt_catch_up` row before `run_sync`; `plan()` returns `already_dispatched` while that matches the latest
  attempt. A crash after the listings (`_record_crash` writes no summary), a busy outbound lock, a busy import lock
  or a skipped live step therefore never re-arm the same attempt. `discovery/chatgpt_sync.py` is unchanged.
- **Any exception suppresses the latest attempt (C1).** `track` no longer requires the attempt to have started
  inside the failing job: a sync job that raises, or returns a pipeline error, suppresses whatever attempt is
  latest. `note_attempt` takes `failed: bool` instead of `failed_since`.
- **Streak rules (M2, M3).** A failed attempt never resets the streak; only healthy progress, or an attempt that
  did not fail and left nothing to catch up on, resets it. An `upstream_error` or `transport_error` stop always
  counts as low progress, and its catch-up waits at least `DEFAULT_COOLDOWN_SECONDS` (15 min) after it finished,
  so a 5xx chain ends after three catch-ups. The interval tick used for `armable` ignores that 15-minute floor.
- **The daily cap (L1).** The running catch-up job is excluded from the count (`plan(exclude_job=...)`), so the
  last permitted job no longer vetoes itself.
- **A non-shrinking backlog (L2).** The row keeps the published backlog at the last counted attempt and the one
  before it. `pending_details` chains only when the landed backlog is below the previous one (`backlog_not_shrinking`
  otherwise). The `rate_limited` and `budget_exhausted` triggers are unchanged.
- **A merged tick (L3).** An interval tick deduplicated into a queued catch-up job that is no longer due runs a
  plain `run_sync`, so its inbox scan is not lost. A tick merged after the job's due check has already run is not
  covered; the next tick scans the inbox.
- **The min-gap after a refusal (L4).** The min-gap runs from the last attempt that sent a request: `last_run` when
  its `requests > 0`, else `sent_finished_at` in the row. `automatic_floor` takes the row; `discovery/sync.py`
  calls `catch_up.last_sent_finished`.
- **The probe reconciles (L5).** The probe job in `api/routes_chatgpt.py` calls `SyncScheduler.reconcile_safely`
  (renamed from `_reconcile_safely`) when it finishes, so a 429 there moves the one-shot.
- **DEPLOY.md (L6).** The import-lock paragraph about A's drain stays, because A and B ship in one PR.
- **Tests (L7).** `tests/test_sync_catch_up.py` adds, with real fake-transport sends: a crash after the listings,
  a sync job that raises, busy outbound and import locks, a 5xx and a transport stop, the daily cap at its edge,
  the low-progress backoff, a non-shrinking backlog, a merged tick, a refusal and the min-gap, Sync now and the CLI
  bypassing the min-gap, the probe moving the one-shot, a GET leaving `sync_state` and `jobs` unchanged, and a real
  `BackgroundScheduler` firing a short `DateTrigger` on the real clock.

After the second review (thread-level fixes):

- **Any landed attempt chains only while its backlog shrinks (High).** `budget_exhausted` and a landed
  `rate_limited` stop went on chaining when the backlog never fell (e.g. listings without an update time, selected
  again every run): 47 catch-ups in 5.7 h until the daily cap. `plan()` now applies `backlog_not_shrinking` to every
  attempt whose import landed; a 429 before anything landed keeps its single retry. Repeated 429s that each shrink
  the backlog still chain, bounded by the backlog itself and the daily cap.
- **A failed attempt never resets the streak, even with fetched details.** `_next_streak` checks `failed` before
  progress: +1 when it had a trigger, else unchanged.
- **A refusal that sent nothing keeps the previous attempt's identity.** `_identity()` maps a `requests == 0`
  summary to the row's last sending attempt, for `dispatched`, `suppressed`, the jitter and `CatchUp.attempt`, so a
  CLI or queued Sync-now refusal during a cooldown cannot re-arm a used or suppressed catch-up.
- Tests: a non-shrinking budget stop with real sends (chains once), the extended backlog test, a failed attempt with
  details, and a refusal behind a dispatched and a suppressed attempt. All four fail on the previous head.

After the re-review of A on PR #8:

- **A catch-up that meets another process's live run is pushed back, not used up (Low).** A CLI run stores its
  summary before draining its previews, while still holding the outbound lock. A catch-up that fired then was
  marked `dispatched` and lost to `busy`. When `active_live_run_id` reports a fresh marker, the job now records
  `busy_attempt`, `busy_deferrals` and `busy_until = now + max(10 min, min_gap)` (`catch_up.defer_busy`), returns
  `{"skipped": "catch_up_busy"}`, and `plan()` floors that attempt's catch-up at `busy_until`. At most 3 deferrals,
  then the job is used as before; a deferral never passes the next interval tick (`interval_sooner`).

