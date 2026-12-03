# Architecture and module contracts

Read with [SPEC.md](SPEC.md) (product spec) and [API.md](API.md) (HTTP contract).

## Principles

- **The classifier is read-only.** Only `execution/executor.py` (through a `ChatGPTProvider` write method) may
  change account state; locally, only it writes `operations`. Every decision comes from
  `execution/policy_engine.py` (deterministic, already written; do not fork its logic).
- **Unknown stays unknown.** The official export has project ids (`conversation_template_id` = `g-p-…`) but no
  project names, instructions or sharing status. Never invent them: `name_known = 0`, `sharing_status = 'unknown'`.
  Users can supply names/instructions/sharing (UI, `POST /api/projects/metadata`, sidecar JSON).
- **Untrusted content.** Every prompt fences chat text with `llm.prompts.fence()` and includes
  `llm.prompts.UNTRUSTED_RULES` in the system message. Model output ids are validated against the candidate set;
  invalid output is rejected (never "repaired" into a move).
- **Privacy.** Credentials (private keys, API keys, tokens, passwords, URL userinfo, Basic auth) are masked at the
  source (`indexing.normalize.clean_text`, the classifier's message loader and every clip helper) before any text is
  clipped, chunked, embedded, prompted or traced, whatever the settings. `llm.redaction.redact()` then also masks
  personal data (emails, phones, ID numbers, cards, IBANs, IPs) in everything sent off-host when
  `privacy.redact_sensitive_data` is on, and in everything traced. Logs never contain message bodies or secrets.
- **Offline mode.** `make_llm()` returns `None` when no LLM is configured. Every LLM-using function must then
  fall back to a deterministic heuristic (and say so in its output, e.g. `method: "heuristic"`,
  `verification_status: SKIPPED`). The full pipeline must run end to end with `llm=None` and the hashing embedder.
- **Calibration gate.** Until the release gate passes (`evaluation.gate.release_gate_status`), results carry
  `calibrated_confidence = None` and the policy engine cannot produce `AUTO_MOVE`.
- **Dry-run first.** Default write path = manual: a plan (manifest) with deep links that the user applies by hand,
  marks as applied, and the next import verifies (postcondition). Automated writes need an enabled, authorized
  adapter, `execution.dry_run: false` and the release gate.

## Layout (`backend/organizer`)

| Module | Owner | Contents |
|---|---|---|
| `config.py`, `models.py`, `storage/db.py`, `storage/repo.py`, `storage/migrations/` | foundation | settings, shared Pydantic models, SQLite + migrations, audit, kv |
| `llm/` | foundation | `LLMClient`/`Embedder` protocols, OpenAI-compatible client (OpenRouter/Ollama), fastembed + hashing embedders, redaction, prompt fencing, Langfuse OTLP tracing, `FakeLLM` |
| `discovery/hashing.py` | foundation | `content_hash()`, `ROLE_WEIGHTS` |
| `execution/policy_engine.py` | foundation | `eligible()`, `evaluate()` |
| `integrations/` | importer | export parser + importer, provider interface + adapters |
| `discovery/` | importer | snapshots, inventory stats, membership reconciliation |
| `indexing/` | intelligence | text normalisation, language detection, chunking, vector store |
| `intelligence/` | intelligence | conversation analyzer, project profiler, namer, overlap detector |
| `classification/` | classification | retrieval, scoring, LLM classifier, verifier, calibrator, classify pipeline |
| `evaluation/` | classification | labels, grouped splits, metrics, evaluation runs, release gate |
| `execution/` (rest) | execution | planner, deep links, executor, rollback, review-safe journal |
| `api/`, `cli.py`, `mcp/`, `scheduler/`, `pipeline.py`, `discovery/sync.py` | service | FastAPI app + auth, CLI, MCP server, APScheduler jobs, pipeline orchestration |

## Function contracts (signatures other modules rely on)

All functions take a `Database` first. Async functions are async because they may call the LLM.
`progress` callbacks are `Callable[[float, str], None] | None` (fraction 0..1, message).

### integrations / discovery (importer)
- `integrations.export_importer.parse_export(path: Path) -> ParsedExport` — accepts a `.zip` export or a bare
  `conversations.json` / `conversations-NNN.json`; streams large files; tolerant of unknown content types.
- `integrations.export_importer.import_export(db, path, *, actor: str, progress=None) -> ImportResult`
  (`ImportResult = {import_id, snapshot_id, stats: {conversations_new, conversations_changed, conversations_unchanged, conversations_missing, projects_new, projects_total}, warnings}`).
  Idempotent: re-importing the same file changes nothing but `last_seen_at`. Changed conversations get new
  messages/content hash and their `analyzed_hash` no longer matches (so incremental stages pick them up).
- `integrations.export_importer.apply_project_metadata(db, entries: list[dict], *, actor) -> dict` — names /
  instructions / sharing supplied by the user; accepts chatgpt.com project URLs (`/g/g-p-<hex>-<slug>/project`).
  A changed name keeps the previous one as an alias. Records user provenance (`metadata.name_source = "user"`,
  `instructions_source = "user"`, also for an explicit same-value edit), like `PATCH /api/projects/{id}`.
- `integrations.export_importer.import_conversations(db, batch: ProviderBatch, *, actor, expected_snapshot_id) ->
  ImportResult` — the provider (live sync) entry point. Shares `_ImportRun` and `_finalize_import` with
  `import_export` (shrink heuristic, missing-marking, snapshot, `imports` row, audit). One atomic transaction;
  `source = 'provider'`, source name `ChatGPT live sync`, synthetic `source_sha256 = live:<run id>`. Raises
  `StaleBaseline` (an `ImportBusy`) when another import published a snapshot after `expected_snapshot_id`.
  Listed-but-unchanged chats count as seen without rewriting messages (a fresh membership statement is
  applied; a move alone is a change). A partial batch (always, until coverage is verified) never marks anything
  missing: every present chat it did not observe is carried into the snapshot unchanged (`observed = 0`,
  membership from the previous snapshot), so membership never shrinks. Membership statements from `export` and
  `provider` are remote evidence (`REMOTE_MEMBERSHIP_SOURCES`); `user` / `applied` never are. Provider project
  names replace placeholders, slug names and earlier provider names (kept as aliases); a user-supplied name
  always wins locally (a distinct provider spelling becomes an alias); provider instructions never overwrite the
  user's; omitted fields never clear; projects are never deactivated.
- `integrations.export_importer.ProviderWriter(db, *, run_id, actor, observed_at)` — the live sync's batched
  provider import: `open(expected_snapshot_id)` (recovers interrupted imports first and never again during the
  run, rejects a stale baseline, freezes the previous snapshot's rows), `flush(details, listed, projects,
  publish) -> list[str]` (one committed transaction per write batch; the `running` imports row is inserted in the
  first one, with its data; each batch audits its membership changes and runs `publish` inside the transaction;
  returns the ids of the details it accepted, once committed: never rejected, unusable or stale ones), then
  `finalize(listed, warnings, complete)` (the listed fallback, carry-forward, the run's **one** snapshot,
  `succeeded`, `import.completed`) or `fail(error)` (marks the row failed with a fixed message; committed rows
  stay). The caller holds the import lock from `open` to `finalize` / `fail`, on one thread. Same rules as
  `import_conversations` (stale guard, provider project precedence, never marks missing while partial). After a
  failed batch the in-memory run no longer matches the database: no snapshot is built from it.
- `integrations.provider`: `ChatGPTProvider` ABC (spec §11), `ProviderCapabilities`, typed errors, `ExportProvider`
  (read-only, backed by the latest snapshot), `ManualProvider` (write = human; `verify_*` reads the latest snapshot),
  `WebSessionProvider` (disabled skeleton; see below), `get_write_provider(settings) -> ChatGPTProvider`.
- `discovery.snapshots`: `create_snapshot(db, import_id, *, source, is_complete) -> str`, `latest_snapshot(db) -> Row|None`,
  `membership_in_snapshot(db, snapshot_id, conversation_id) -> (known: bool, project_id|None)`. `SnapshotRow.observed`
  (column `snapshot_conversations.observed`, migration 0004) is `False` for rows repeated from earlier evidence
  (stale export copies, rows a partial live sync carried forward): they feed profiles and planning, never
  verification.
- `integrations.chatgpt_auth`: `load_credentials(env=None) -> Credentials` (read per run from
  `ORGANIZER_CHATGPT_ACCESS_TOKEN[_FILE]` / `ORGANIZER_CHATGPT_SESSION_COOKIE[_FILE]`; values never in `repr`,
  errors, logs or the DB), `build_auth(mode, creds, fetch_session)` (`AuthProvider`: static bearer, or a cookie
  exchanged once per run at `GET /api/auth/session`; `session_context` adds the cookie; no mode switch or
  refresh after a 401).
- `integrations.chatgpt_reader.ChatGPTReader(creds, mode, cfg, *, transport, clock, sleep, wall)` — GET-only,
  pinned `https://chatgpt.com`, no redirects, `trust_env=False`, no cookie jar (a `Set-Cookie` is never stored or
  replayed), validated ids, one request at a time (`min_interval_seconds`; details in a live run at least
  `detail_min_interval_seconds`), request cap / deadline / response size limits and a total time limit per
  request (also bounded by the deadline), typed `LiveSyncError(code, operation, http_status, retry_at, advice)`
  with fixed messages. With `live_run = True` (sync runs, never the probe) a 429 with a valid `Retry-After` of at
  most 120 s is retried on the same request (at most twice; each retry is a request in the budget) and the run's
  spacing doubles once; anything else stops. Long waits are slept in 10 s slices calling `on_wait` (heartbeat).
  Scans take `on_page` (count-only progress that survives a later page failing). `last_detail_bytes` is the last
  validated detail's response size (per-batch byte accounting). Every session exchange failure names
  `session_exchange` and is remembered for the run (never asked again). A response containing an active credential is never imported (`credential_echo`): echoing listing
  items are reduced to their id and skipped. Offset scans advance by items returned and stop on an empty page or
  a consistent total (an empty first page with a positive total is not an end); cursor scans stop on an
  explicit `null` cursor; repeats, drift and the budget end a scan without a proven terminal. Never returned by
  `get_write_provider`.
- `discovery.chatgpt_sync`: `run_live_sync(db, settings, *, actor, unattended=False, progress, on_stage, events,
  job_id, job_kind, …) -> {summary, skipped, import, verification, landed}`. Phases and transaction boundaries:
  1. Under `outbound_lock` (the cooldown is checked again once it is held): listings **outside** the import lock
     (`crawl`), under the listing share of the request cap.
  2. **One** `import_lock` acquisition for details, write batches and the final import (`ProviderWriter`), all on
     the coroutine's thread and event loop (also when `await_result` moves the whole coroutine to a worker
     thread). A changed snapshot since the listings started is a stale baseline: `busy` before any detail. The
     stored index is refreshed under the lock, details are fetched newest first (new, missing and changed alike;
     unversioned rows oldest-checked first; earlier failures last), and each conversation is resolved once
     against the finished listings (`_Evidence`: the same conflict, clean-last-project, archive and freshness
     rules as before). Until the writer has accepted one detail, each usable detail commits on its own; then
     every `batch_size` validated details, or earlier before the staged bytes exceed `max_staged_bytes`, one
     batch commits (the first also carries project metadata and never-selected listed chats); no transaction is
     open across a network call, pace delay, retry wait or inference. After each commit the accepted ids go to
     the run's preview worker (below; listing-only batches enqueue nothing). A controlled stop (budget, or a hard
     upstream stop after validated details) flushes the tail and finalizes a partial snapshot; a hard stop
     before any validated detail publishes nothing; a local write failure marks the row failed and publishes no
     snapshot (the worker keeps only the batches already committed). A terminal 429 fixes and stores its
     cooldown at once. After the last fetch the reader is closed and `finalize` publishes the snapshot right
     away; the import lock never waits for preview work. The single-detail flushes before the first accepted
     detail are judged together as the one `batch_size` batch they stand in for, so unstorable newest details
     reach the five-in-a-row stop no sooner than whole batches would.
  3. The import lock is released; fresh-only verification against the one snapshot (fresh non-conflicting
     memberships, observed provider names, the run's start as `observed_at`), then the terminal summary,
     cooldown, pause, checkpoint and deferral. Only then is the preview worker drained and joined, still under
     the outbound lock: the `current_run` marker stays (stage `verify`, heartbeat about every 10 s and at once
     when a batch finishes, the job message `Finishing live classification: K of N imported classified`) and
     is cleared afterwards; late preview warnings go to the import result. A kill during the drain loses
     previews only. The drain is bounded: after 30 minutes batches not started are dropped, 30 s later the run
     goes on without the batch still running, and every batch not heard back from is reported as dropped. A
     non-scheduled run that meets the cooldown while a fresh marker exists is `busy` (not stored as
     `last_run`).
  **Preview worker** (`discovery.live_classify.PreviewWorker`, one per run, started after `ProviderWriter.open`):
  one helper thread with its own SQLite connection and event loop, reusing the process's cached embedder; its
  queue holds ids and run metadata only, bounded by the run's request cap. It processes batches in order with
  `pipeline.run_live_batch`. Its keyword model is built once from everything committed when the first batch
  starts, then each batch's conversations are added before it is analysed. Completions (ids that got a preview,
  or an error type) return to the run's thread, which alone folds them into
  `current_run.conversations_classified` (after the results committed); the worker never calls `on_stage` or
  touches job progress. A failed or guard-starved batch is a sanitized import warning, never `import_failed`.
  An in-memory database gets no worker (one shared connection). `discovery.sync.pending_conversations` also
  counts conversations whose latest result is a preview of a live run other than the one in progress (a fresh
  marker), so the next tick's pipeline replaces previews whose import never landed.
  `sync_state['chatgpt_live']` keeps run summaries, cooldown (never shortened; at least 15 minutes after a
  terminal 429), pause, deferred failed ids and `current_run` (count-only progress, written with
  `PROGRESS_FIELDS`; committed counters inside each batch transaction), each change one read-modify-write
  transaction; a terminal write clears only its own `current_run`. A crash between batches leaves the committed
  rows and a `running` imports row (recovered as failed by the next import, run or server start), the previous
  snapshot unchanged and a marker whose heartbeat expires; the next run skips committed comparable bodies. A
  403, an odd shape or a credential echo on one detail or one project listing skips that object (partial run)
  and retries it last next time; five such failures in a row on fresh objects stop the run. A detail over the
  response size limit (`ResponseTooLarge`, not a stop) is skipped and retried last the same way, and so is a
  validated detail or project whose values cannot be stored: each is written under its own savepoint, and one
  that raises a data error (`export_importer.OBJECT_WRITE_ERRORS`) is rolled back alone while the rest of its
  batch commits. A listing item's
  null project is evidence only when the chat's last known project was scanned cleanly without it.
  `run_live_ingest` (`Sync now`: + pipeline),
  `run_probe(db, settings, mode, *, actor) -> ProbeReport` (receipt per mode in `sync_state['chatgpt_probe:<mode>']`),
  `live_sync_status(db, settings) -> LiveSyncStatus` (with `running`: the marker while its heartbeat is at most
  its `heartbeat_ttl` old, 120 s or twice the request timeout plus 30 s, and its job, if any, is running;
  `classification_revision` from `classification_results` (count and max rowid); `next_run` and `backlog` null,
  filled by the status routes; a local read that never recovers or changes anything),
  `outbound_lock(settings)` (one outbound run per data directory across processes, separate from the import
  lock). `discovery.sync.run_sync` calls `run_live_sync` after the inbox (with the import lock released) and
  before its single pipeline pass when `ORGANIZER_LIVE_SYNC_ENABLED` is on.
- `discovery.inventory.inventory_stats(db) -> dict` (counts used by `/api/stats`).
- Fixtures: `tests/fixtures/make_fixture_export.py` writes a synthetic Hebrew/English/mixed export zip
  (`tests/fixtures/synthetic_export.zip` is generated at test time, not committed if large).

### indexing / intelligence
- `indexing.normalize.detect_language(text) -> "he"|"en"|"mixed"|"unknown"`
- `indexing.normalize.conversation_text(db, conv_id, *, max_chars=12000, user_first=True) -> str`
- `indexing.chunker.build_chunks(db, conv_id) -> int` (standalone; nothing embeds chunks)
- `indexing.vector_store.VectorStore(db)`: `upsert(owner_type, owner_id, vec, *, model, content_hash)`,
  `get_many(owner_type, ids, *, model) -> dict[str, np.ndarray]`, `search(owner_type, query_vec, *, model, k, ids=None) -> list[tuple[str, float]]`
- `indexing.vector_store.embed_conversations(db, embedder, *, only_changed=True, progress=None,
  conversation_ids=None) -> int` (one document vector per conversation: title, current analysis, user-weighted
  text; no chunk vectors. Migration 0005 deleted the stored chunk vectors of every model and the chunk rows; a
  full-scope run deletes them again if an older image wrote some since. This deletes rows only and does not
  erase copies in the WAL, free pages or backups)
- `intelligence.conversation_analyzer.analyze_all(db, llm|None, *, only_changed=True, progress=None,
  conversation_ids=None, keywords=None, store_heuristic=True) -> int` (`conversation_ids` scopes the run;
  `keywords` reuses a `KeywordModel`, e.g. one from `stream_keyword_model(db)`, built a conversation at a time
  and grown with `extend_keyword_model`; `store_heuristic=False` stores LLM analyses only, and without an LLM analyses nothing)
- `intelligence.project_profiler.build_profiles(db, llm|None, embedder, *, snapshot_id=None, progress=None) -> list[ProjectProfile]`
  (writes `projects.semantic_profile`, bumps `profile_version`, stores `project_profiles`, project centroid vectors
  with `owner_type='project'`)
- `intelligence.project_namer.propose_names(db, llm|None, settings) -> list[NameProposal]`
- `intelligence.overlap_detector.detect_overlaps(db, llm|None, embedder) -> list[OverlapReport]`

### classification / evaluation
- `classification.candidate_retrieval.retrieve_candidates(db, conv_id, embedder, *, k=5) -> list[Candidate]`
  (always includes the current project and `NO_MATCH`)
- `classification.pipeline.classify_conversations(db, settings, llm|None, embedder, *, conversation_ids=None, only_changed=True, progress=None, provisional=None) -> str` (run id)
  With `provisional={"live_run_id", "import_id"}` it is a live sync preview (see below).
- `classification.confidence_calibrator.Calibrator` (`platt`/`isotonic`): `fit`, `predict`, `to_dict`, `from_dict`;
  `load_active(db) -> Calibrator|None`
- `evaluation.labels.submit_review(db, conversation_id, action, *, project_id=None, reviewer, note=None,
  result_id=None) -> dict` (`StaleResult` when `result_id` is no longer the latest result; the check and the
  write share one transaction)

**Provisional results (live sync previews).** A preview run writes `classification_runs.provisional = 1`
(migration 0006, backfilled from stats) and `stats.provisional = true`, `live_run_id`, `import_id` and
`fingerprint = "provisional:" + <config fingerprint>` when its row is inserted, before any of its results is
visible, and keeps them in the terminal stats. It selects the batch ids under the configured scan rules, skips
conversations whose latest result is already current (same content and membership, not an error; checked again
inside the write transaction), scores with the heuristic scorer against a provisional `RetrievalContext` (stored
profiles and project vectors of the published baseline, project names, aliases and instructions, and per member
its stored document and intent vectors, title and analysis terms; no member messages. A project that contains the
chat, now, in the latest snapshot or in its profile, is scored leave-one-out from the other members' stored data,
or on its static metadata when there is no other member), stays uncalibrated (gate closed for the run; the policy
engine still decides) and publishes the batch's results in one transaction. No `NOTE` reason marks them
(refreshes would carry it forward). The namespaced fingerprint makes the next ordinary `only_changed` pass
re-classify every preview. Previews are excluded from planner inputs (skip reason `provisional`), evaluation
samples and scoring-fingerprint selection (`run_scoring_fingerprint` is None for them, and
`current_scoring_fingerprint` ignores their runs); `classification.results.provisional_sql(alias)` /
`not_provisional(alias)` (a primary-key lookup of the result's run) and `provisional_runs(db)` find them. Human
review decisions keep the existing same-content rule, so a decision on a preview survives its replacement by a
final result with unchanged content.
- `evaluation.labels.import_labels(db, path, *, dataset="default") -> dict`
- `evaluation.runner.run_evaluation(db, settings, *, dataset="default", progress=None) -> str` (evaluation run id)
- `evaluation.gate.release_gate_status(db, settings) -> {"open": bool, "reasons": [str]}`

### execution
- `execution.planner.generate_plan(db, settings, *, actor) -> str` (plan id; supersedes older ready plans)
- `execution.deep_links.conversation_link(conv_id)`, `project_link(project_id, name|None)`
- `execution.executor.mark_item(db, plan_id, item_id, status, *, actor) -> dict`
- `execution.executor.verify_against_snapshot(db, snapshot_id, *, actor="system", conversation_ids=None,
  provider_names=None, observed_at=None) -> dict` (marked items → verified/failed). Only `observed` snapshot rows
  count, in the item checks and in the reconciliation of uncertain operations. A live sync passes the memberships
  it observed without conflict, the project names it observed (renames then compare to those, not to a local
  display name) and when it started fetching (items marked, or operations written, later are left alone).
- `execution.executor.apply_plan(db, settings, plan_id, provider, *, actor) -> dict` (refuses with
  `ExecutionRefused(reasons)` in dry-run / no authorized adapter / gate closed)
- `execution.rollback.rollback_operation(db, settings, operation_id, provider, *, actor) -> dict`

### service
- `pipeline.run_pipeline(db, settings, *, stages=None, only_changed=True, progress=None) -> dict` (waits for the
  pipeline guard)
- `pipeline.run_live_batch(db, settings, conversation_ids, *, live_run_id, import_id, keywords=None,
  guard_timeout=None) -> {run_id, classified, analyzed, embedded, seconds}`: analyze → embed → classify on the
  batch ids only (never profile, name or overlap), reusing current analyses and vectors by hash; analysis uses the
  configured analyzer and embedding the configured embedder, so the final pass reuses what it stores (a heuristic
  analysis is stored only once the keyword model covers `LIVE_KEYWORD_MIN_DOCS`, 50, conversations; before that
  the final pass analyses those chats again). Raises `PipelineBusy` when the guard is not free within
  `LIVE_BATCH_GUARD_TIMEOUT` (60 s).
- `pipeline.pipeline_guard(db, *, timeout=None)`: one pipeline pass per database, across threads (a condition)
  and processes (`flock` on `<db>.pipeline-lock`); re-entrant per thread. `run_pipeline`, `run_live_batch` and
  `services.classify_one` (MCP; it waits at most 30 s, then answers `Conflict`) take it. Lock order: no pipeline path takes the import lock while holding the
  guard.
- `api.app.create_app(settings) -> FastAPI`; `cli.main()`; `mcp.server.build_server(settings)`.

## Write adapters

`ChatGPTProvider` declares `capabilities` (read / move_conversation / remove_from_project / rename_project /
verify) and raises typed errors (`CapabilityNotSupported`, `PermissionDenied`, `RateLimited`, `StaleState`,
`UnknownOutcome`, `ProviderError`). Writes return only after a fresh read confirms the postcondition
(`UnknownOutcome` otherwise; the executor reconciles before any retry).

The read-only live sync (`integrations.chatgpt_reader`, `discovery.chatgpt_sync`) is separate from every write
path: its own settings (`Settings.live_sync`), its own credentials, no write methods, and enabling it changes
nothing about the kill switch, dry-run mode or the release gate.

`WebSessionProvider` is a skeleton for ChatGPT's internal web endpoints (e.g. `PATCH /backend-api/conversation/{id}`
with the project/gizmo id, then a GET to verify; project rename). It is **disabled**: it needs a global kill switch
turned on (`ORGANIZER_WEB_ADAPTER_ENABLED=true`, default off), a session token from the secret store (env/file
only; never stored in the DB, logs or prompts), rate limiting, and the release gate. It is not wired to any real
account and is only exercised against a mock server in tests.
