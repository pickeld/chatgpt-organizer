# HTTP API contract

> **State-changing requests must send header `X-Requested-With: organizer`.** Every `POST`, `PUT`, `PATCH`
> and `DELETE` under `/api` (login included) without it gets `403`. A browser `Origin` header, when present,
> must match the `Host`; cross-origin requests get `403`.

All routes are under `/api`, JSON in and out, and need a session cookie (`POST /api/auth/login`) except
`/api/health` and `/api/auth/login`. Errors: `{"detail": "..."}` with 4xx/5xx. Ids are strings.
Timestamps are ISO-8601 UTC. `null` means unknown. Lists that can grow are paginated with `limit`/`offset`
and return `{"total": n, "items": [...]}`.

The frontend and the MCP server use exactly these shapes; the backend must not drift from them.
Responses may carry additional fields (ids, timestamps); clients must ignore keys they do not know.

### Auth, errors and limits

- Session: `POST /api/auth/login` sets cookie `organizer_session` (HttpOnly, SameSite=Lax, `Secure` when
  `ORGANIZER_SECURE_COOKIES=true`, max age 7 days). The browser sends it automatically (`credentials: "same-origin"`).
  `401` on any route means "not logged in": show the login page. `POST /auth/logout` ends every session.
- Failed logins: 5 per client IP (30 overall) within 5 minutes, then `429` with `Retry-After` (seconds).
- Status codes: `401` not logged in, `403` missing CSRF header / cross-origin, `404` unknown id, `409` conflict or
  refusal (`{detail, reasons: [...]}` for apply/rollback), `413` body too large, `415` wrong upload type,
  `422` validation (`detail` is a readable string; `errors: [{loc, msg, type}]` lists each problem),
  `503` the feature's module is not installed in this build.
- Uploads are streamed to disk; the stored name is generated (the browser's file name is only kept, sanitised,
  as `source_name`). The type comes from the content: a zip (`PK…`) or JSON. Export limit 1 GiB
  (`ORGANIZER_MAX_UPLOAD_BYTES`), labels limit 50 MiB. JSON bodies are limited to 10 MiB.

## Auth & status

| Method | Path | Body / query | Response |
|---|---|---|---|
| POST | `/auth/login` | `{username, password}` | `{user}`; sets HttpOnly cookie. 401 bad creds, 429 rate limited (with auth disabled: `{user}`, no cookie) |
| POST | `/auth/logout` | – | `{ok: true}` (ends every session of the admin) |
| GET | `/auth/me` | – | `{user}` or 401 |
| GET | `/health` | – | `{status: "ok", version, db: "ok"}` (no data, no auth) |
| GET | `/status` | – | `Status` below |
| GET | `/stats` | – | `Stats` below |

```jsonc
// Status
{
  "version": "0.1.0",
  "mode": "dry_run",                       // dry_run | live
  "llm": {"provider": "openai_compatible", "model": "openai/gpt-4.1-mini", "verifier_model": "...",
          "configured": false, "sends_data_off_host": false, "redaction": true, "tracing": false},
  "embeddings": {"model_id": "fastembed:intfloat/multilingual-e5-large", "local": true},
  "calibration_gate": {"open": false, "reasons": ["only 0 held-out labels (need 200)"]},
  "write_adapter": {"name": "manual", "enabled": false, "kill_switch": true,
                    "capabilities": {"read": true, "move_conversation": false, "rename_project": false},
                    "reason": "no authorized write adapter; dry-run manifest only"},
  "scheduler": {"enabled": true, "interval_minutes": 60, "next_run": "...", "last_run": {"at": "...", "status": "..."}},
  "last_import": {"id": "...", "imported_at": "...", "source_name": "export.zip", "status": "succeeded"} // or null
}

// Stats (real counts only)
{
  "projects_total": 5, "projects_named": 4, "projects_unnamed": 1, "projects_empty": 1,
  "conversations_total": 14, "assigned": 9, "unassigned": 5, "membership_unknown": 0,
  "analyzed": 14, "classified": 14, "unclassified": 0,
  "decisions": {"AUTO_MOVE": 0, "REVIEW": 3, "NO_CHANGE": 1, "NO_MATCH": 2, "ALREADY_CORRECT": 8, "BLOCKED": 0},
  "rename_proposals": 2, "overlaps": 1, "review_open": 3,
  "plan": {"pending": 0, "marked_applied": 0, "verified": 0},
  "operations_failed": 0, "labels": 0,
  "languages": {"he": 4, "en": 8, "mixed": 2, "unknown": 0},
  "confidence_histogram": {"basis": "raw",   // "calibrated" once a calibrator is active
                           "bins": [{"lo": 0.0, "hi": 0.1, "count": 0}, ...]},  // 10 bins
  "last_evaluation": null                   // or {created_at, metrics: {...}, gate_passed}
}
```

## Import & pipeline jobs

| Method | Path | Body / query | Response |
|---|---|---|---|
| POST | `/imports` | multipart `file` (.zip export, or a single conversations JSON) | `{job_id}` (job runs import then the full pipeline unless `?pipeline=false`) |
| GET | `/imports` | – | `[{id, source_name, imported_at, status, snapshot_id, stats, missing_fields, error}]` |
| POST | `/projects/metadata` | `[{id?, url?, name?, instructions?, sharing_status?}]` (`url` = a chatgpt.com project URL; id and slug are parsed from it) | `{updated, created, errors: []}` |
| POST | `/pipeline/run` | `{stages?: ["analyze","embed","profile","name","overlap","classify","plan"], only_changed?: true}` | `{job_id}` |
| GET | `/jobs` | `limit` | `[Job]` newest first |
| GET | `/jobs/{id}` | – | `Job` |

`Job = {id, kind: import|pipeline|sync|evaluate, status: queued|running|succeeded|failed, stage, progress: 0..1, message, created_at, started_at, finished_at, error, result}`

Jobs run one at a time in submission order (others stay `queued`). Poll `GET /jobs/{id}` until `succeeded` or
`failed`. Jobs that were queued or running when the server stopped become `failed` (`error` starts with
`interrupted`). An import job's `result` is `{import: ImportResult, verification, pipeline}`; a pipeline job's is
`{stages: {<stage>: {count, seconds, ...}}, order, only_changed, llm_mode: "llm"|"heuristic", embedder, seconds}`.

## Projects

| Method | Path | Response |
|---|---|---|
| GET | `/projects` | `[ProjectRow]` |
| GET | `/projects/{id}` | `{project: ProjectRow, profile: ProjectProfile\|null, aliases: [{alias, source}], representative: [ConvRow], outliers: [ConvRow], name_proposal: NameProposal\|null, overlaps: [Overlap]}` |
| PATCH | `/projects/{id}` | body `{name?, instructions?, sharing_status?}` → `ProjectRow` (user-provided facts; previous name kept as alias) |

`ProjectRow = {id, current_name, name_known, suggested_name, conversation_count, profile_confidence, profile_version, is_empty, is_ambiguous, sharing_status, purpose, primary_topics, aliases: [str], deep_link}`

`ProjectProfile` = `backend/organizer/models.py::ProjectProfile`. `NameProposal` and `Overlap` likewise
(`Overlap` adds `project_a_name`, `project_b_name`).

## Conversations & search

| Method | Path | Query | Response |
|---|---|---|---|
| GET | `/conversations` | `q, project_id ("none" = unassigned), decision (a Decision or "UNCLASSIFIED"), language ("unknown" = none detected), limit=50 (max 500), offset=0, sort=updated_desc\|confidence_desc\|title` | `{total, items: [ConvRow]}` |
| GET | `/conversations/{id}` | – | `{conversation: ConvDetail, messages: [Msg], result: Result\|null, history: [Result]}` |
| GET | `/search` | `q, limit=20` | `{items: [ConvRow & {score}]}` (semantic + lexical, rank-fused; `score` 0..1 relative to the best hit) |

`ConvRow = {id, title, current_project_id, current_project_name, language, created_at, updated_at, message_count, decision, target_project_id, target_project_name, confidence, raw_score, verification_status, deep_link}`

`ConvDetail = ConvRow & {summary, primary_intent, topics: [str], entities: [str], branch_count, is_archived, membership_known, content_hash}`

`Msg = {id, role, text, created_at, position, content_type}` (active branch only, in order)

`Result` = `models.ClassificationResult` plus `target_project_name`, `current_project_name`,
`runner_up_project_name`, and each candidate gains `project_name`. `confidence_basis: "calibrated"|"raw"`.
Also `id`, `run_id`, `features`, `created_at`. `history` is newest first.

## Names, overlaps, review

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/names` | – | `[NameProposal & {project_name, conversation_count}]` |
| POST | `/names/{project_id}/decision` | `{action: "approve"\|"reject", name?}` | `NameProposal` (approve → becomes a rename plan item; never applied silently). `name` overrides the proposal; 409 if another project already has that name |
| GET | `/overlaps` | – | `[Overlap]` |
| GET | `/review` | `limit=50, offset=0` | `{total, items: [ReviewItem]}` |
| POST | `/review/{conversation_id}` | `{action: "accept"\|"choose"\|"no_match"\|"skip", project_id?, note?}` | `{ok: true, label_id\|null, next_conversation_id\|null}` |

`ReviewItem = {conversation: ConvRow & {summary}, result: Result, preview: [Msg] (first 3 user messages, clipped)}`.
`NameProposal` and `Overlap` rows also carry `id` and `created_at`. The review queue holds latest `REVIEW`
results without a later accept/choose/no_match decision; skipped items sort last. `choose` needs `project_id`.
Review decisions are stored in `review_decisions` and (except skip) become calibration labels.

## Plans, operations, audit

| Method | Path | Body / query | Response |
|---|---|---|---|
| POST | `/plans` | `{}` | `{plan_id}` (dry-run manifest from latest results + approved names) |
| GET | `/plans` | – | `[{id, created_at, mode, status, summary}]` |
| GET | `/plans/{id}` | – | `{plan, items: [PlanItemRow]}` |
| POST | `/plans/{id}/items/{item_id}/mark` | `{status: "marked_applied"\|"skipped"\|"pending"}` | `PlanItemRow` |
| GET | `/plans/{id}/export` | `format=json\|md\|csv` | file download |
| POST | `/plans/{id}/apply` | – | 409 `{detail, reasons: []}` in dry-run or without an authorized adapter |
| GET | `/operations` | `limit, offset` | `{total, items: [Operation]}` |
| POST | `/operations/{id}/rollback` | – | `Operation` or 409 with reason |
| GET | `/audit` | `limit, offset, action?` (exact, or a prefix ending in `*`, e.g. `auth.*`) | `{total, items: [{id, ts, actor, action, entity_type, entity_id, details}]}` newest first |

`PlanItemRow = PlanItem & {entity_title, from_name, to_name, project_deep_link}` (plus `plan_id, seq, marked_at,
verified_at, operation_id`). `GET /plans/{id}` returns `plan` with `snapshot_id` and `config` too.
`Operation = {id, idempotency_key, plan_item_id, operation_type, entity_id, adapter, previous_state, new_state,
status, rollback_status, error, created_at, executed_at, verified_at}`. A `move` item's `deep_link`
opens the conversation on chatgpt.com; the checklist tells the user to move it to `to_name`.
Status `verified` is set only when a later import shows the expected membership (postcondition).

## Calibration & evaluation

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/calibration` | – | `{gate: {open, reasons}, labels: {total, by_source: {}, heldout_needed}, active_calibrator: {id, method, trained_on, created_at}\|null, last_run: EvalRun\|null, runs: [EvalRun]}` |
| POST | `/calibration/run` | `{dataset?: "default"}` | `{job_id}` |
| POST | `/labels/import` | multipart `file` (JSONL `{conversation_id, project_id\|null, group?}`) | `{imported, skipped, errors}` |

`EvalRun = {id, created_at, dataset, split: {train, calibration, test}, metrics: {n, precision_auto, precision_auto_ci: [lo,hi], coverage, ece, brier, top1, top3, top5, abstention_rate, false_positive_rate, by_language: {he: {...}, en: {...}, mixed: {...}}, per_project: {pid: {tp, fp, fn}}}, reliability: [{lo, hi, mean_confidence, accuracy, count}], gate_passed, gate_reasons}`

## Settings

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/settings` | – | effective `organizer` config (no secrets) plus `{overrides: {...}}` |
| PUT | `/settings` | `{classification?: {review_threshold?, minimum_candidate_margin?, auto_move_threshold?}, sync?: {interval_minutes?}}` | updated settings (same shape as GET); `auto_move_threshold` < 0.90 is rejected (hard minimum) |

The settings object mirrors `config.yaml`'s `organizer` section (`classification`, `project_management`,
`conversations`, `execution`, `sync`, `privacy`, `calibration`, `llm`, `embeddings`). API keys are never returned:
`llm.api_key_configured` / `embeddings.api_key_configured` say whether one is set. PUT validation (`422`):
thresholds and margin in 0..1, `auto_move_threshold` 0.90..1.0, `review_threshold` below `auto_move_threshold`,
`interval_minutes` 5..10080, unknown keys rejected. Overrides persist and survive restarts.

## MCP

`/mcp` (streamable HTTP, stateless, JSON responses) with `Authorization: Bearer <ORGANIZER_MCP_TOKEN>`; also
`organizer mcp --stdio`. No token configured: `404`; missing or wrong token: `401`. The `Host` header must be in
`ORGANIZER_MCP_ALLOWED_HOSTS` (comma separated, `host:*` = any port; default `127.0.0.1`, `localhost`, `[::1]` on
any port and `192.168.127.253:3100`), otherwise `421`. Tools are listed in spec §16 and use the same service
functions as these routes. Tool results are JSON `{notice, data}` in which every string except
server-generated fields (ids, statuses, decisions, timestamps, hashes) is clipped and wrapped in
`<untrusted-chat-…>` tags. Answers over the size budget are trimmed to whole items with `truncated: true`,
`returned`, `hint` and (for paged tools) `next_offset`; `get_review_queue` defaults to 5 items; errors are `{ok: false, error}` and refusals
`{ok: false, refused: true, detail, reasons}`.
