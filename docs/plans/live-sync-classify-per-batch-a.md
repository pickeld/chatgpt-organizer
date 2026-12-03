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

Piece A (branch `feat/live-classify-a`). Where the plan left a choice open, or the code needed more than it said:

- **Preview analysis uses the configured analyzer.** `run_live_batch` analyses with `make_llm(settings)`, the
  same analyzer as the final pass, and stores the result. Only classification uses the heuristic scorer. A
  heuristic analysis stored mid-run would otherwise be reused by the final pass (it is keyed by content hash) and
  silently replace the LLM analysis. With an LLM configured, batch content therefore goes to it during the sync.
  This is the same data the final pass would send, sent earlier.
- **Keyword model.** The worker builds it once, before its first batch, from every conversation then in the
  database, one conversation at a time (`stream_keyword_model`). That is the published baseline plus the first
  batch; on a cold start, it is the first batch alone. Later batches are not added.
- **Provisional retrieval anchors.** "Without rebuilding corpus anchors" is read as "no member messages". Only
  the semantic and intent features are anchored, from stored member conversation vectors and cached intent
  vectors. The other features are clamped, `representative_similarity` is 0 (no member kNN), and the lexical
  document has no member terms. A project "contains" the chat when it is a member now, in the latest snapshot, or
  a representative or outlier in the project's profile.
- **Bounded drain.** The plan does not bound the drain. After `DRAIN_LIMIT_SECONDS` (1800 s), batches not started
  are dropped. After a further `DRAIN_GRACE_SECONDS` (30 s), the import goes on without the batch still running;
  the pipeline guard keeps it apart from the final pass, and a late preview never replaces a current result. A
  dropped batch is an import warning.
- **Guard wait.** A preview batch waits `LIVE_BATCH_GUARD_TIMEOUT` (60 s) for the pipeline guard. `run_pipeline`
  waits without a limit; that cannot deadlock, because no pipeline path takes the import lock.
- **In-memory databases** (`:memory:`, tests only) get no preview worker, because a single shared connection
  cannot serve two threads.
- **Planner.** A latest result from a provisional run is skipped entirely (skip reason `provisional`). This
  includes a human decision made on it: that decision is planned after the final pass replaces the preview, and
  it carries over through the existing same-content rule. Executor checks are unchanged, and a preview latest at
  apply time can only make an auto item `STALE`.
- **API review queue.** For decisions that carry a `result_id`, the timestamp rule is replaced by the
  same-content rule, which matches `evaluation.labels.review_queue`. A late decision on an older result no
  longer hides a newer result whose content changed. Decisions without a `result_id` keep the timestamp rule.
- **First-detail flush** applies whether or not previews run. Batch boundaries are now "first accepted detail
  alone, then `batch_size`". The batching and hardening tests were updated for the new boundaries.
- **Job message** gains `; N classified` once N > 0.
- **Status defaults for B.** `chatgpt_sync.live_sync_status` returns `next_run: null` and `backlog: null`, and
  the `services.get_status` fallback scheduler returns `next_run_reason: null`. B's routes overwrite them. The
  schemas declare all three. `tests/test_service_chatgpt_sync.py::test_api_status_contract` now lists the new
  keys; B may touch the same assertion.
- **`classification_revision`** is `r<max rowid>.<count>` of `classification_results`. It is opaque to clients.
- **Chunker.** `build_chunks` still writes chunk rows when called, but no pipeline stage calls it. The `chunks`
  table stays empty after migration 0005.
- **No preview kill switch.** Adding one would mean config and Compose changes, which B owns. If one is wanted,
  it should be a B follow-up (see Open risks).

### After review (review A, 2026-12-03)

The bullets above on the keyword model, provisional retrieval anchors and the bounded drain describe the first
version; these changes replace them where they differ.

- **M1, previews whose import did not land.** `discovery.sync.pending_conversations` also counts conversations
  whose latest result is a preview of a live run other than the one in progress (a fresh `current_run` marker).
  After an `import_failed` run the same tick's pipeline replaces its previews; after a crash or redeploy the next
  tick does, even when its live step is skipped or lands nothing. The change in `sync.py` is the query only
  (`classification.results.stale_preview_sql`, `chatgpt_sync.active_live_run_id`). Known limit: a preview of a
  chat the scan rules no longer select (the rules changed after the crash) is never replaced, so it keeps the
  pipeline running each tick until the chat changes; not handled.
- **M2, first-detail flushes.** The single-detail flushes before the first accepted detail are judged together
  as the one `batch_size` batch they stand in for (details, rejected, fresh rejected), and the tail settles a
  partial one. Five unstorable newest details out of 38 now import 33 with no pause, as on `main`; an all-bad
  run with batch size 5 still stops after 5 requests. Chosen over "leave head mode after 4 rejected heads", which
  stopped an all-bad run later than `main` (9 requests instead of 5).
- **M4, the drain after the summary (preferred fix).** `finalize` runs right after the tail flush, the import
  lock is released, verification and the terminal summary (cooldown, pause, checkpoint, deferral) are stored,
  and only then is the worker drained, still under the outbound lock. The `current_run` marker is kept through
  the drain (stage `verify`, heartbeat, `conversations_classified` updated at once when a batch finishes, job
  message `Finishing live classification: K of N imported classified`) and cleared afterwards; preview warnings
  are appended to the import result. A kill during the drain loses previews only. The stage stays `verify`
  rather than a new value, so C's contract is unchanged; C may want a label for it. `DRAIN_LIMIT_SECONDS` stays
  1800: with the snapshot safe, a long drain only delays the final pass, which would do the same analysis and
  embedding work (reused by hash). Export uploads are no longer blocked by the drain.
- **M3, provisional lookups.** Migration 0006 adds `classification_runs.provisional` (backfilled from stats, a
  partial index), an index on `classification_results(run_id)` (also L6) and a partial index on latest results.
  Every reader looks the flag up by the run's primary key. The partial latest index also removes a
  pre-existing scan of every superseded result. A growth test bounds SQLite VM steps for Review (200), the
  conversation list and detail at 40 and 4,000 runs (they stay flat; the old SQL grew 35×). The Review page reads
  each item's result directly instead of re-running the latest-results CTE.
- **M5, in-project previews.** For a project that contains the chat, provisional retrieval is now leave-one-out
  from the other members' stored data: document and intent vectors (centroid, mean intent, nearest members),
  titles and analysis terms (lexical document, entities, member titles), dropping profile terms and entities
  only this chat supports. All projects get member kNN from stored vectors, and the anchors now cover every
  feature (the lexical query of a member is its title and analysis terms, without message text). On the fixture
  with named projects, the own project is the top candidate for 11 of 19 in-project chats, the same as the
  ordinary pass (before: 2). A test asserts that the chat's own stored data changes none of its own project's
  vector or title features. It needs the members' cached intent vectors, which any earlier pass or preview batch
  stores; a database profiled but never classified gets 6 of 19.
- **M6, keyword model.** The worker adds each batch's conversations to the model before analysing it. While the
  model covers fewer than `LIVE_KEYWORD_MIN_DOCS` (50) conversations, no heuristic analysis is made or stored
  (the preview embeds and classifies without one), so the final pass analyses that chat on the whole corpus (an
  LLM analysis is stored as before). The re-review found the first version built that analysis and threw it away;
  `analyze_all` now skips it. On a first sync this is the first chat, and its preview document vector is computed again by the
  final pass.
- **M7.** A test of the Review queue's same-content rule through the API and `review_open`.
- **L1.** When the drain gives up, every batch not heard back from (`submitted - collected`) is reported dropped.
- **L2.** `services.classify_one` takes the pipeline guard, and a preview re-checks inside its write transaction
  that no current result landed meanwhile.
- **L3.** A non-scheduled run that meets the cooldown while a fresh marker exists returns `busy` (audited, not
  stored as `last_run`).
- **L4.** `organizer review` sends `result_id`, shows `(provisional)`, and shows a replaced item again on a
  conflict.
- **L5.** A full-scope `embed_conversations` deletes chunk rows and chunk vectors when any exist (an older image
  ran after 0005); two primary-key probes otherwise.
- **L8.** A batch finishing during the drain forces a marker write.
- **L9.** `docs/API.md` says previews analyse and embed with the configured analyzer and embedder.
- **L10.** Tests for the unexpected-error path (`_abandon_worker`), a preview after a stale first detail, an export
  upload during the drain (now accepted, not `ImportBusy`), and a full queue.
- **L11.** `make_embedder` builds each embedder once under a lock (double-checked).

### Open risks

- On 2 CPUs with 3 GiB, measure time to first classification, drain time, peak RSS and swap. The worker's
  embedding competes with nothing on the reader thread (it mostly sleeps between paced requests), but it
  competes with any concurrent request work.
- The outbound lock is held through the drain (at most about 30.5 minutes): another live sync or a connection
  check in that window is `busy`.
- After an unexpected error, or when the drain gives up, the batch that was running finishes on its daemon thread
  after the run returns. The pipeline guard serializes it with the final pass, and its write re-checks currency.
- `stream_keyword_model` reads the whole corpus once per run on the worker thread.
- Provisional retrieval reads every member's stored vectors per batch (about 8 KiB per member with e5-large).

## After the re-review (on PR #8)

No Critical or High findings. Fixed:

- **A chat that just left a project (Medium).** Since M4 the run's snapshot is published before the final pass
  rebuilds profiles, so a chat that left project P was no longer "contained" in P while P's stored vector and
  profile still included it, and its preview suggested moving it back. `_baseline_projects` now also counts
  membership in the snapshot each project's stored profile was built on (`profile.snapshot_id`).
- **Ctrl-C during a CLI drain.** `_settle_previews` drops the worker's queue on any `BaseException` and clears the
  run's marker in a `finally`, so no phantom `running` run is left.
- **Drain stage.** The drain always reports `verify`, also after an import that did not land.
- **Unused heuristic analysis.** Without an LLM and with `store_heuristic=False`, `analyze_all` analyses nothing.
- **Catch-up during another process's drain.** See plan B's notes: the catch-up is pushed back, not used up.
- **`classify_one`** waits at most 30 s for the pipeline guard, then raises `Conflict` (MCP answers an error).
