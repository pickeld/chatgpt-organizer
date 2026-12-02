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
  A changed name keeps the previous one as an alias.
- `integrations.provider`: `ChatGPTProvider` ABC (spec §11), `ProviderCapabilities`, typed errors, `ExportProvider`
  (read-only, backed by the latest snapshot), `ManualProvider` (write = human; `verify_*` reads the latest snapshot),
  `WebSessionProvider` (disabled skeleton; see below), `get_write_provider(settings) -> ChatGPTProvider`.
- `discovery.snapshots`: `create_snapshot(db, import_id, *, source, is_complete) -> str`, `latest_snapshot(db) -> Row|None`,
  `membership_in_snapshot(db, snapshot_id, conversation_id) -> (known: bool, project_id|None)`.
- `discovery.inventory.inventory_stats(db) -> dict` (counts used by `/api/stats`).
- Fixtures: `tests/fixtures/make_fixture_export.py` writes a synthetic Hebrew/English/mixed export zip
  (`tests/fixtures/synthetic_export.zip` is generated at test time, not committed if large).

### indexing / intelligence
- `indexing.normalize.detect_language(text) -> "he"|"en"|"mixed"|"unknown"`
- `indexing.normalize.conversation_text(db, conv_id, *, max_chars=12000, user_first=True) -> str`
- `indexing.chunker.build_chunks(db, conv_id) -> int`
- `indexing.vector_store.VectorStore(db)`: `upsert(owner_type, owner_id, vec, *, model, content_hash)`,
  `get_many(owner_type, ids, *, model) -> dict[str, np.ndarray]`, `search(owner_type, query_vec, *, model, k, ids=None) -> list[tuple[str, float]]`
- `indexing.vector_store.embed_conversations(db, embedder, *, only_changed=True, progress=None) -> int`
  (one vector per conversation: user-weighted text; plus chunk vectors)
- `intelligence.conversation_analyzer.analyze_all(db, llm|None, *, only_changed=True, progress=None) -> int`
- `intelligence.project_profiler.build_profiles(db, llm|None, embedder, *, snapshot_id=None, progress=None) -> list[ProjectProfile]`
  (writes `projects.semantic_profile`, bumps `profile_version`, stores `project_profiles`, project centroid vectors
  with `owner_type='project'`)
- `intelligence.project_namer.propose_names(db, llm|None, settings) -> list[NameProposal]`
- `intelligence.overlap_detector.detect_overlaps(db, llm|None, embedder) -> list[OverlapReport]`

### classification / evaluation
- `classification.candidate_retrieval.retrieve_candidates(db, conv_id, embedder, *, k=5) -> list[Candidate]`
  (always includes the current project and `NO_MATCH`)
- `classification.pipeline.classify_conversations(db, settings, llm|None, embedder, *, conversation_ids=None, only_changed=True, progress=None) -> str` (run id)
- `classification.confidence_calibrator.Calibrator` (`platt`/`isotonic`): `fit`, `predict`, `to_dict`, `from_dict`;
  `load_active(db) -> Calibrator|None`
- `evaluation.labels.submit_review(db, conversation_id, action, *, project_id=None, reviewer, note=None) -> dict`
- `evaluation.labels.import_labels(db, path, *, dataset="default") -> dict`
- `evaluation.runner.run_evaluation(db, settings, *, dataset="default", progress=None) -> str` (evaluation run id)
- `evaluation.gate.release_gate_status(db, settings) -> {"open": bool, "reasons": [str]}`

### execution
- `execution.planner.generate_plan(db, settings, *, actor) -> str` (plan id; supersedes older ready plans)
- `execution.deep_links.conversation_link(conv_id)`, `project_link(project_id, name|None)`
- `execution.executor.mark_item(db, plan_id, item_id, status, *, actor) -> dict`
- `execution.executor.verify_against_snapshot(db, snapshot_id) -> dict` (marked items → verified/failed)
- `execution.executor.apply_plan(db, settings, plan_id, provider, *, actor) -> dict` (refuses with
  `ExecutionRefused(reasons)` in dry-run / no authorized adapter / gate closed)
- `execution.rollback.rollback_operation(db, settings, operation_id, provider, *, actor) -> dict`

### service
- `pipeline.run_pipeline(db, settings, *, stages=None, only_changed=True, progress=None) -> dict`
- `api.app.create_app(settings) -> FastAPI`; `cli.main()`; `mcp.server.build_server(settings)`.

## Write adapters

`ChatGPTProvider` declares `capabilities` (read / move_conversation / remove_from_project / rename_project /
verify) and raises typed errors (`CapabilityNotSupported`, `PermissionDenied`, `RateLimited`, `StaleState`,
`UnknownOutcome`, `ProviderError`). Writes return only after a fresh read confirms the postcondition
(`UnknownOutcome` otherwise; the executor reconciles before any retry).

`WebSessionProvider` is a skeleton for ChatGPT's internal web endpoints (e.g. `PATCH /backend-api/conversation/{id}`
with the project/gizmo id, then a GET to verify; project rename). It is **disabled**: it needs a global kill switch
turned on (`ORGANIZER_WEB_ADAPTER_ENABLED=true`, default off), a session token from the secret store (env/file
only; never stored in the DB, logs or prompts), rate limiting, and the release gate. It is not wired to any real
account and is only exercised against a mock server in tests.
