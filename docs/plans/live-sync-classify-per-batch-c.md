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

Frontend piece C only (`frontend/`, branch `feat/live-classify-ui-c`), built against §1 with the mock. These
points settle what §4 leaves open or go beyond it.

- **`result_id` travels in the review body.** §1 does not say where it goes. The client sends it in the JSON body
  of `POST /api/review/{conversation_id}`, next to `action`, so A's `ReviewRequest` must accept it there. It is
  left out when the displayed result has no id, or when the server is older (see "After review").
- **Card texts.** The run line reads `63 of 250 details fetched · 50 imported · 12 classified`, with a known `0`
  shown and nothing from older servers. Idle, one line names the next automatic attempt:
  `Catch-up run at HH:MM · N left`, or `Next scheduled run at HH:MM · …` for the interval. HH:MM is local time,
  with the day added when it is not today and `due now` once it has passed; the full date is in its `title`. The backlog reads `N left`, `nothing left` (known `0`) or
  `backlog unknown` (`null`); an absent field adds nothing. With no attempt due (paused, for example) a positive
  backlog still shows, as `N conversations left to read.`, next to the unchanged pause text. The line is hidden
  while a run is in progress, because the checkpoint's backlog is stale then. The cooldown and pause texts are
  unchanged.
- **Batch note.** It changes to "…with a provisional classification soon after; the final analysis replaces it
  after the last batch" only when the server reports `classification_revision` or
  `running.conversations_classified`. Older servers keep the old note. The screen-reader announcement is
  unchanged and does not include the classified count, so previews do not add announcements.
- **Overview scheduler row.** It appends `(catch-up)` when `scheduler.next_run_reason` is `catch_up`.
- **Watcher.** The first `classification_revision` it sees is a baseline and refreshes nothing. An absent field
  (older servers) never triggers a refresh. Each change invalidates Review, `["conversation"]`,
  `["conversations"]`, `projects` (which covers project details), `["search"]` and stats, and cancels a fetch
  already in flight (see "After review"). The batch refresh and the job-terminal refresh are unchanged.
- **Badge.** It uses the `info` variant with a dashed border and an hourglass icon, and only theme tokens and
  logical spacing, so it works in light, dark and right-to-left layouts. Besides Review, the conversation table,
  project conversation lists and the classification summary, it also appears in the search palette and the
  conversation header. The summary adds a one-line visible explanation, because a tooltip alone does not reach
  touch users. The summary's badge group now uses `ms-auto` instead of `ml-auto`.
- **Review 409.** The decision keeps the item as it was shown, so a refresh during the Undo delay cannot retarget
  it. On a 409 nothing is saved and the queue is refetched, so the item returns with the replacement. A warning
  toast and an inline note on that item ("The suggestion changed while you were deciding…") stay until it is
  decided again. The selection does not jump back to it.
- **Mock.** It keeps its fixed batches of 3 and does not model A's immediate flush of the first accepted detail,
  which is a backend timing detail the UI does not depend on. Previews land a fixed 5% of the live step after
  each commit, whatever the read timing, and the helper drains before finalize. Only new conversations get a
  preview; a changed one with the same content keeps its final result. A preview has its own id (`prv-…`), a
  slightly lower raw score and skipped verification. The job's pipeline end, or the CLI's finalize, replaces it
  with a final result (`res-…`) and keeps it in history with `provisional: true`. Each publish bumps
  `classification_revision`. `next_run` is a catch-up 90 s after the cooldown when one is pending and comes
  before the next tick, and the interval tick otherwise, or `null` while off, unconfigured or paused. The backlog
  is 42 after the seeded rate-limited partial stop, `null` before any listing or after a failed one, and `0`
  after a run that read everything. A review naming a replaced `result_id` gets a 409.
- **Flaky test.** `Import.test.tsx` "polls a sync job, then refreshes…" no longer waits for whichever 1 s poll
  tick comes first. It re-reads the status, lets the notification render, then re-reads the job, and counts the
  history refetches as a floor (a batch may add one). It passed 15 of 15 repeated runs.

**Shipping order.** C must ship together with A, or after it. The client sends `result_id` only to a server whose
review results carry `provisional`, so A must add both in the same change; the badge, the classified count and the
revision refresh show nothing until A's fields exist, and the catch-up line nothing until B's.

**After review.**
- **`result_id` only for new servers.** An older server's `ReviewIn` forbids extra fields and would answer 422.
  The client sends `result_id` only when the shown result has an id and reports `provisional` (A's `ResultOut`
  always does). A 422 is shown as an error and never retried in another shape.
- **The decision targets what was shown.** Review pins the selected conversation and the result id it showed;
  a background refresh can no longer put another conversation under the next key, including at the head of the
  queue. If the refresh replaces the shown suggestion, the "suggestion changed" note appears and the next
  decision (key or button) only acknowledges it, with a warning toast; the one after that is sent. If the
  selected conversation leaves the queue, nothing is selected, a note says it no longer needs review, decision
  keys do nothing, and `j`/`k` or a click picks again. There is no fallback to the first item.
- **Stable progress.** "N of M reviewed · K left" counts this session's decisions (saved plus waiting or in
  flight) against what is left, so a refresh that drops saved items no longer resets it. The visible counter is
  not a live region; a separate polite region is updated only by decisions, undo and refused saves, so a
  refresh that moves the totals is not announced.
- **409 for a conversation that left the queue.** The queue is reloaded before the item reappears. If it is
  still queued it returns with the replacement and the note; if not, an info toast says it no longer needs
  review and nothing was saved.
- **Next run.** The time shows the day when it is not today (`4 Dec, 09:00`) and reads `due now` once it has
  passed. The line, backlog included, shows only while live sync is enabled and configured.
- **Revision refresh cancels in-flight fetches.** A fetch that started before the publish could miss it, so the
  classification refresh uses the default `cancelRefetch`. The batch and end-of-run refreshes still keep one.
- **Tests added.** Review: `result_id` with and without `provisional`, no retry after a 422, the head pin, a
  replaced suggestion, a selection that leaves the queue, stable and quiet progress, and the 409 for a
  conversation no longer queued. App: the watcher's first-revision baseline (also from `null`) and its
  cancelling refresh, the Overview's `(catch-up)` mark, the detail header's badge and the summary's note, and the
  search palette's badge. Unit tests for the dated and past next-run times and for live sync off or
  unconfigured. `Import.test.tsx` asserts that the history refetch count rose after the job ended.
- **Nits.** `fmtClock` moved to `lib/format.ts`. The Provisional badge sits right before `DecisionBadge` in every
  view, and after the language badge in Review's queue list, which has no decision badge.
