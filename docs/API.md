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
  "scheduler": {"enabled": true, "interval_minutes": 60, "next_run": "...",
                "next_run_reason": "interval",   // "interval" | "catch_up" | null: which armed job next_run is
                "last_run": {"at": "...", "status": "..."}},
  "last_import": {"id": "...", "imported_at": "...", "source_name": "export.zip", "status": "succeeded"}, // or null
  "live_sync": { /* LiveSyncStatus, see "ChatGPT live sync" below */ }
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

`Job = {id, kind: import|pipeline|sync|evaluate|chatgpt_sync|chatgpt_probe, status: queued|running|succeeded|failed, stage, progress: 0..1, message, created_at, started_at, finished_at, error, result}`

Jobs run one at a time in submission order (others stay `queued`). Poll `GET /jobs/{id}` until `succeeded` or
`failed`. Jobs that were queued or running when the server stopped become `failed` (`error` starts with
`interrupted`). An import job's `result` is `{import: ImportResult, verification, pipeline}`; a pipeline job's is
`{stages: {<stage>: {count, seconds, ...}}, order, only_changed, llm_mode: "llm"|"heuristic", embedder, seconds}`.

## ChatGPT live sync (read-only)

Optional, **off by default**, GET-only ingestion from chatgpt.com through the same importer as exports. It never
writes to the account; the write adapter, its kill switch, dry-run mode and plans are unchanged (no plan is
generated or applied by a sync). Credentials come only from the server's environment / mounted secret files:
there is no credential form and no MCP trigger. These routes use the normal session and CSRF rules.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/chatgpt/status` | – | `LiveSyncStatus` (local state only; the same object as `GET /status` → `live_sync`) |
| POST | `/chatgpt/sync` | `{}` | `202 {job_id}` (kind `chatgpt_sync`: live sync, then the incremental pipeline; no inbox scan). `409 {detail}` when disabled or the configured mode has no credential |
| POST | `/chatgpt/probe` | `{auth_mode: AuthMode}` | `202 {job_id}` (kind `chatgpt_probe`). `409 {detail}` when that mode has no credential. Works while sync is disabled |

Both POSTs answer `429 {detail, retry_at}` with a `Retry-After` header (seconds) while a remembered ChatGPT rate
limit is cooling down, without contacting ChatGPT. A queued or running `chatgpt_sync` job is reused (same
`job_id`); a `chatgpt_probe` job is reused only for the same `auth_mode`. Poll `GET /jobs/{id}`: a
`chatgpt_sync` job's `result` is `{live_sync: RunSummary, import, verification, pipeline}` (in `import.stats` of
a live run, `conversations_unobserved` counts known chats this run did not see; `conversations_missing` counts
only chats actually marked missing, always 0 in v1; `write_batches` counts the run's committed write batches, 0
when its only write was the final import); a `chatgpt_probe` job's is `{probe: ProbeReport}`. Upstream
problems are part of the result (the job still `succeeded`; a diagnostic probe can have failing rows), never an
Organizer `401`. A job that fails with an unexpected error has a fixed `error` text (the exception type only).
Refresh the status when a job ends, successfully or not.

While a `chatgpt_sync` job runs, its `stage` is `list`, `fetch`, `import` or `verify` (then the pipeline's stages:
`analyze`, `embed`, …), `progress` rises monotonically (the live step takes 0–0.65 of it, the pipeline the rest;
a scheduled `sync` gives the inbox 0–0.15, the live step 0.15–0.70 and the pipeline the rest), and `message` is a
count-only line such as `63 of 250 details fetched; 50 imported; 41 classified` or `Waiting to retry ChatGPT`.
`result` is still written only when the job ends.

**Batches become visible before the run ends.** Validated conversations are committed in write batches: the
first usable detail on its own at once (if the writer rejects it or it is older than the stored copy, the next
usable one is committed alone too), then `ORGANIZER_LIVE_SYNC_BATCH_SIZE` (default 50) at a time, or earlier when
the staged bytes would exceed the per-batch limit. `GET /conversations`, `/projects`, `/stats` and `/imports`
(one `running` "ChatGPT live sync" row from the first batch) show them while the run continues. The run's single
snapshot, plan verification, profiles, names, overlaps and the final classification come only at the end:
inventory can be newer than the latest snapshot for the length of a run (or after a crash, until the next run).
Refetch inventory when `running.batches_committed` grows.

**Previews: classification during the run.** Each committed batch's accepted conversations are analysed,
embedded and classified on a helper thread while fetching continues, so their results appear in conversation
lists, search, project rows, detail and Review mid-run with `provisional: true`. Analysis and embedding use the
configured analyzer and embedder, the same ones as the final pass, so with an LLM analyzer configured the
batch's content goes to it during the sync (the data the final pass would send, sent earlier); the final pass
reuses what previews store. Only the scoring differs: previews use the heuristic scorer against the published
baseline (stored profiles and project vectors, project names, aliases and instructions, and each member's stored
vectors, title and analysis terms; a chat already in a project is scored against the other members only; on a
first sync, the known metadata and the chats committed so far, and `NO_MATCH` stays possible). They are
uncalibrated (`calibrated_confidence` null, never `AUTO_MOVE`), still go through the policy engine, and never
feed plans, evaluation or calibration. A conversation whose latest result is already current (same content and
membership) gets no preview. The ordinary pass after the import replaces every preview, also when nothing
changed, with a final result (`provisional: false`); a preview stays in `history` with its flag. A run whose
import does not land (a failure, a crash, a redeploy) leaves its previews as the latest result until the next
sync's pipeline pass, which runs for them even when that sync imports nothing. After the last fetch the run
publishes its snapshot and stores its summary, then waits for the remaining preview batches (`running.stage`
`verify`, heartbeat ticking, `conversations_classified` rising); it stops waiting after 30 minutes (batches not
started are dropped). A preview that fails, cannot start because another pipeline run holds the pipeline guard
for 60 s, or is dropped adds a warning to the import result, never `import_failed`. Refetch analysis data when
`classification_revision` changes, and when the run ends.

**Live progress (`running`).** `LiveSyncStatus.running` describes the active live run, whoever started it (Sync
now, the scheduler, or `organizer sync` on the host), from local state only: reading it never contacts ChatGPT.
It is `null` when no run is active, when its heartbeat (`updated_at`) is invalid or more than the run's heartbeat
TTL old or ahead of the server clock (a run that died), or when its job is no longer `running`. The TTL is 120 s;
a run configured with a request timeout above 45 s uses twice that timeout plus 30 s (at most 630 s), since one
request can take that long without a heartbeat. It covers listing, details, the final import, verification and
the wait for the remaining preview batches, not the pipeline that follows (follow the job for that). Ids in it
are Organizer ids only.

```jsonc
// AuthMode
"bearer_only" | "session_context"

// LiveSyncStatus
{
  "enabled": false,                 // ORGANIZER_LIVE_SYNC_ENABLED (imports); a probe works while false
  "configured": true,               // the current auth_mode has provisioned credentials (not proof they work)
  "auth_mode": "bearer_only",       // AuthMode
  "probe_modes": ["bearer_only"],   // AuthMode[]: modes that have credentials and can be probed
  "last_run": null,                 // RunSummary | null: the last attempt. A `busy` refusal because another
                                    // live sync or probe holds the lock is never stored here (the active run
                                    // writes its own): it is only in that job's result / the CLI and the audit
  "retry_at": null,                 // UTC timestamp | null: cooldown end while active
  "last_probe": {"bearer_only": null, "session_context": null},  // Record<AuthMode, ProbeReport | null>
  "paused": false,                  // additional: scheduled runs paused after an auth / access / schema failure
                                    // (or a listing-level credential_echo) until an explicit Sync now (or
                                    // `organizer sync`)
  "running": null,                  // LiveSyncProgress | null (older servers omit it: treat as null)
  "classification_revision": "r812.812", // string | null: opaque; changes whenever classification publishes
                                    // results (previews, or a full pass from a job or the CLI). Compare, never parse
  "next_run": {"at": "2026-12-03T11:00:00Z", "reason": "interval"}, // {at, reason: "interval" | "catch_up"} |
                                    // null: the next eligible automatic live attempt (not an inbox-only tick);
                                    // null when paused, disabled, not configured or unknown
  "backlog": 154                    // int | null: selected details the latest published checkpoint had not
                                    // attempted; null = unknown (0 is a known empty backlog). A failed listing
                                    // attempt may leave the previous estimate
}

// LiveSyncProgress
{
  "run_id": "live_123",             // opaque, stable for the run; not a job or import id
  "job_id": "job_456",              // string | null: null for `organizer sync` (no job)
  "job_kind": "chatgpt_sync",       // "chatgpt_sync" | "sync" | null (CLI)
  "started_at": "2026-12-03T10:00:00Z",
  "updated_at": "2026-12-03T10:03:00Z", // UTC heartbeat (every few seconds, also while waiting to retry)
  "stage": "fetch",                 // "list" | "fetch" | "import" | "verify"
  "conversations_seen": 1840,       // distinct ids from accepted listing items (not database rows)
  "details_total": 250,             // int | null: null while listing, then the exact selected queue size;
                                    // 0 is a known empty queue, not unknown
  "details_fetched": 63,            // validated details read, including staged ones not committed yet
  "conversations_imported": 50,     // details accepted by committed batches (never derived from fetched)
  "batches_committed": 1,           // committed write batches, including a listing-only or tail batch
  "requests": 84,                   // wire requests sent, retries and the session exchange included
  "import_id": "imp_789",           // string | null: null until the first batch commits (a run whose only write
                                    // is the final import keeps null here; its RunSummary has the id)
  "conversations_classified": 41    // distinct accepted conversations of this run with a stored preview result;
                                    // starts at 0; excludes already-current results, errors, rejected or stale
                                    // details (older servers omit it: do not display)
}

// RunSummary
{
  "started_at": "2026-12-03T10:00:00Z", "finished_at": "2026-12-03T10:04:12Z",
  "status": "partial",              // succeeded | partial | failed | busy
  "inventory_complete": false,      // always false until coverage is verified (absence never marks missing)
  "requests": 212, "conversations_seen": 1840, "details_fetched": 96,
  "conversations_imported": 96,     // int; null or absent in summaries stored before this field existed
  "projects_seen": 14,
  "import_id": "imp_…",             // null when no import row was written (a run whose only write is the
                                    // final import, e.g. an empty account, has one with write_batches 0)
  "snapshot_id": "snap_…",          // null when no snapshot was published
  "issue": {"code": "budget_exhausted", "operation": null, "http_status": null}   // or null
}

// ProbeReport
{
  "checked_at": "2026-12-03T10:00:00Z",
  "auth_mode": "bearer_only",
  "rows": [   // always these six operations, in this order
    {"operation": "session_exchange", "ok": null, "http_status": null, "auth_mode_used": null, "schema_ok": null, "reason": "not_used"},
    {"operation": "list_conversations", "ok": true, "http_status": 200, "auth_mode_used": "bearer_only", "schema_ok": true, "reason": null},
    {"operation": "list_projects", "ok": false, "http_status": 404, "auth_mode_used": "bearer_only", "schema_ok": null, "reason": "unsupported"},
    {"operation": "list_project_conversations", "ok": null, "http_status": null, "auth_mode_used": null, "schema_ok": null, "reason": "no_sample"},
    {"operation": "get_conversation", "ok": true, "http_status": 200, "auth_mode_used": "bearer_only", "schema_ok": true, "reason": null},
    {"operation": "list_archived_conversations", "ok": null, "http_status": null, "auth_mode_used": null, "schema_ok": null, "reason": "disabled"}
  ]
}
```

- `issue.code` (stable enum): `token_expired` (401 or a login redirect: refresh the configured secret, then
  retry), `blocked_cloudflare` (a Cloudflare challenge: cannot proceed from this host), `permission_denied`
  (another 403), `rate_limited` (429: see `retry_at`), `transport_error` (network, TLS, or a request over its
  total time limit), `upstream_error` (5xx), `upstream_changed` (unexpected response shape: the decoder needs
  review; with `operation: "session_exchange"` the cookie exchange answered 404 or an unknown shape),
  `coverage_unverified` (the run imported, but a listing did not reach a proven end, a route is unsupported, the
  archive filter was ignored, a listed chat or one project's conversation list could not be read (404, 403 or an
  unexpected shape: skipped and retried last next time), a chat's detail is over the response size limit or has
  a value that cannot be stored, or a project name cannot be stored (skipped, kept as it was, retried last next
  time), or project evidence conflicted), `budget_exhausted` (the request or time budget ran out, or a listing
  page was over the size limit: a subset was imported), `busy` (another live sync, probe or import, also a
  Sync now during the cooldown while the run that set it still finishes its previews),
  `import_failed`, `pipeline_failed` (the import landed, processing failed), `not_configured`,
  `credential_echo` (**new**: a chat or project contains the configured ChatGPT credential; it was skipped and
  not stored, the rest imported (`partial`). The owner should remove it from that chat and rotate the
  credential. If the echo is in a listing itself rather than one item, the run is `failed` and scheduled runs
  pause). When several apply, the order is `credential_echo`, `budget_exhausted`, `coverage_unverified`. A 403
  or an unexpected shape on one chat or one project listing no longer fails the run; five in a row on chats not
  already skipped before still stop it (`permission_denied` / `upstream_changed`, `operation:
  "get_conversation"`), and so do five fresh chats in a row whose details cannot be stored (`upstream_changed`).
  A lone UTF-16 surrogate in any upstream string is stored as U+FFFD. `operation` is one of the probe operation keys or `null`; `http_status` is `null` when
  no HTTP status applies. No upstream text ever appears.
- **Stops keep what was read.** An upstream stop (`rate_limited`, `token_expired`, `blocked_cloudflare`,
  five object failures in a row, …) after validated details commits the staged tail and publishes a partial
  snapshot: `status: "partial"` with the stop as `issue`, the import and snapshot ids and the real counts, plus
  the usual pause or cooldown. The stop outranks `credential_echo`, `budget_exhausted` and
  `coverage_unverified`. `conversations_imported` can be 0 when every fetched copy was older than the stored
  one. The same stop **before** any validated detail is `failed` with null ids: listing metadata alone is never
  published, but `requests` and `conversations_seen` still count the pages read (a stop during the listings
  also keeps the project-listing deferral and `projects_seen`). The budget (the request cap or the fetch
  deadline; the import warning names which) is a controlled stop that publishes too, including a valid
  listing-only run. One detail over the response size limit is not a stop: it is skipped and retried last.
- **A local failure is not an upstream stop.** If writing a batch or the final import fails in the database, the
  run is `failed` / `import_failed`; `import_id` is set when a batch had already committed (that import row is
  `failed`, its committed rows stay in the inventory), `snapshot_id` is null and nothing is verified. One chat or
  project whose values cannot be stored is not a local failure (see `coverage_unverified`). A cooldown or pause
  from an upstream stop in the same run still applies, also when marking the import failed fails too, or an
  unexpected error follows the stop (the job then fails with its fixed text, and `last_run` is `failed` with
  the stop as `issue`).
- **Rate limits.** Within a run, a 429 whose `Retry-After` (seconds or an HTTP-date) is at most 120 s is retried
  on the same request, at most twice, after `max(server delay, 5 s × 2^retry, the run's spacing)`; the run's
  request spacing then doubles for the rest of the run. Each retry is a request in `requests` and in the budget.
  A missing, invalid or longer `Retry-After`, a third 429, or no budget left for the retry (a request, or 5 s
  before the fetch deadline once the wait is over) stops the run with `rate_limited`, and so does a retry that
  still runs out of requests or time. The stored cooldown (`retry_at`) is then at least 15 minutes from the stop
  (longer when the server asked for longer) and never shortens one already stored. It is stored at the stop,
  before the run waits for its remaining previews, so a long wait never moves it later. A retried 429 that then
  succeeds sets no cooldown. An HTTP-date without a zone is GMT. The probe never retries; a 429 it gets stores
  the same shared cooldown (at least 15 minutes, never shortened), and it re-checks the cooldown once it holds
  the outbound lock.
- A pipeline failure after a published live import reports `pipeline_failed` in the summary, unless the run had
  already stopped upstream: that stop stays the `issue` and the pipeline error is in the job's `pipeline` result.
- `organizer sync` exits `3` when its live sync step ended `failed` (the rest of the sync still ran and the
  summary is printed), otherwise `0` (also for a `partial` run that published). It prints stage changes,
  committed batches and retry waits while it runs (not every detail), and the summary includes
  `conversations imported`; `--json` output stays clean. `organizer chatgpt-probe` exits `0` when every attempted check passed, `1`
  when not configured / busy / cooling down / given an invalid mode, `3` when a check failed.
- `ProbeReport.rows[].ok`: `true` / `false`, or `null` = not attempted (`reason`: `not_used`, `no_sample`,
  `disabled`, `stopped`, `budget_exhausted`). A failed row's `reason` is an issue code or `unsupported` (404).
  Any failure of the session exchange (404, a non-JSON answer, no token, 401, 429, …) is reported on the
  `session_exchange` row and every later row is `stopped`: the probe never repeats the exchange and never
  reports data rows it could not send.
  `schema_ok`: `null` = no schema check ran. `auth_mode_used`: `bearer_only`, `session_context`,
  `cookie_exchange` (the session exchange itself) or `null`. Receipts and CLI output never contain sample ids,
  emails, titles, instructions, bodies or cursors. One receipt per mode is kept (the latest). A success in
  `session_context` without a successful `bearer_only` comparison does not prove cookies are required; a
  successful first page does not prove full inventory coverage.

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

`ConvRow = {id, title, current_project_id, current_project_name, language, created_at, updated_at, message_count, decision, target_project_id, target_project_name, confidence, raw_score, verification_status, provisional, deep_link}`
(`provisional`: the latest result is a live sync preview; `false` for final, legacy and unclassified rows; older
servers omit it: treat as `false`)

`ConvDetail = ConvRow & {summary, primary_intent, topics: [str], entities: [str], branch_count, is_archived, membership_known, content_hash}`

`Msg = {id, role, text, created_at, position, content_type}` (active branch only, in order)

`Result` = `models.ClassificationResult` plus `target_project_name`, `current_project_name`,
`runner_up_project_name`, and each candidate gains `project_name`. `confidence_basis: "calibrated"|"raw"`.
Also `id`, `run_id`, `features`, `created_at` and `provisional` (from a live sync preview run; a superseded
preview keeps `true` in `history`). `history` is newest first.

## Names, overlaps, review

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/names` | – | `[NameProposal & {project_name, conversation_count}]` |
| POST | `/names/{project_id}/decision` | `{action: "approve"\|"reject", name?}` | `NameProposal` (approve → becomes a rename plan item; never applied silently). `name` overrides the proposal; 409 if another project already has that name |
| GET | `/overlaps` | – | `[Overlap]` |
| GET | `/review` | `limit=50, offset=0` | `{total, items: [ReviewItem]}` |
| POST | `/review/{conversation_id}` | `{action: "accept"\|"choose"\|"no_match"\|"skip", project_id?, note?, result_id?}` | `{ok: true, label_id\|null, next_conversation_id\|null}`; `409 {detail, result_id}` when `result_id` is no longer the conversation's current result |

`ReviewItem = {conversation: ConvRow & {summary}, result: Result, preview: [Msg] (first 3 user messages, clipped)}`.
`NameProposal` and `Overlap` rows also carry `id` and `created_at`. The review queue holds latest `REVIEW`
results nobody has decided on: no accept/choose/no_match on that result, on an earlier result with the same
content (a preview the full pass replaced, a re-run), or (legacy decisions without a result) since it was
created. Skipped items sort last. `choose` needs `project_id`. Review decisions are stored in `review_decisions`
and (except skip) become calibration labels; a decision stays valid while the conversation content is unchanged.
Send the `result_id` of the item you showed (also after an undo delay): if a newer result replaced it (a preview
superseded by the full pass), the server answers `409` and writes nothing, so the client refreshes instead of
accepting or skipping a suggestion the user never saw. The check runs in the transaction that writes the
decision. Callers that omit `result_id` keep the old behaviour. `organizer review` sends it, marks provisional
suggestions `(provisional)` and shows a replaced item again.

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
