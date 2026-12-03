# Implementation plan: read-only ChatGPT live sync

(Written by the plan step, Copilot gpt-6.2-sol, 2026-12-02. Research: research-backend.md, research-api-ui.md. Owner docs: owner-unofficial-endpoints.md, owner-authentication.md — all in /home/node/scratch/live-sync-crew/.)

**Add a separate, GET-only ChatGPT reader that feeds the existing importer.** Keep it off by default, keep export import available, and leave the write adapter, its token, dry-run mode, and execution gates unchanged. Ship the implementation against synthetic fixtures; the first authorized probe from srv3 is a separate rollout step. The endpoint shapes, account coverage, and auth requirements are not yet verified.

The key design distinction is **what we know from previous imports versus what this run actually observed**. A partial crawl can improve the inventory without erasing membership or falsely verifying a manual move.

## 1. Reader, credentials, and probe

Add `integrations/chatgpt_reader.py` for the HTTP client, endpoint decoders, pagination, and typed errors; add `integrations/chatgpt_auth.py` for the `AuthProvider` protocol, credential loading, and bearer/session implementations. Inject the HTTP transport and clock for testing. The reader exposes no write methods and is never returned by `get_write_provider` (integrations/provider.py:573).

Use a top-level `Settings.live_sync` in config.py. Keep settings separate from credential values; neither is editable through `/api/settings`.

| Environment variable | Behavior |
|---|---|
| `ORGANIZER_LIVE_SYNC_ENABLED` | `false` by default. Enables imports, not writes. An explicit probe can run while imports are disabled. |
| `ORGANIZER_CHATGPT_ACCESS_TOKEN` / `ORGANIZER_CHATGPT_ACCESS_TOKEN_FILE` | ChatGPT account bearer token, not an OpenAI developer key. |
| `ORGANIZER_CHATGPT_SESSION_COOKIE` / `ORGANIZER_CHATGPT_SESSION_COOKIE_FILE` | Owner-provisioned ChatGPT session cookie. Accept one allowlisted session-cookie name or its complete `.0`/`.1` pair; reject mixed, duplicate, incomplete, or arbitrary cookie headers. |
| `ORGANIZER_LIVE_SYNC_AUTH_MODE` | `bearer_only` by default; `session_context` is an explicit choice after compatibility and authorization are confirmed. |
| `ORGANIZER_LIVE_SYNC_PAGE_SIZE` | `100` by default; constrain to 1–100 where supported. |
| `ORGANIZER_LIVE_SYNC_MIN_INTERVAL_SECONDS` | `2` by default; one outbound request at a time, including session exchange. |
| `ORGANIZER_LIVE_SYNC_MAX_REQUESTS_PER_RUN` | `300` by default; hard cap across exchange, listings, and details. |
| `ORGANIZER_LIVE_SYNC_INCLUDE_ARCHIVED` | `true` by default; attempts the unverified archived-list variant. Turning it off disables completeness claims. |

Read credentials once **at the start of each execution**, not at process startup or job submission. Nonblank env takes precedence over its `_FILE`; report invalid or unreadable configured material without printing values or paths. With `bearer_only`, use the static token if present; otherwise exchange the cookie once at `GET /api/auth/session` and send only the resulting bearer to data endpoints. Explicit `session_context` uses the exchanged bearer and the allowlisted session cookie, never a mixture of a static token and a potentially different account's cookie. **No automatic mode switch or refresh-and-retry after a 401.**

Pin production requests to `https://chatgpt.com`, with TLS verification, no redirects, no ambient proxy/netrc credentials, and fixed GET paths with validated IDs. Do not fetch attachment URLs or upstream-supplied links. Bound response sizes and execution time. Discard the session response after extracting the token; never retain its `user` object. Use fixed error messages and allowlisted status fields, not upstream exception strings, URLs, headers, or bodies. Exclude the reader from request/response logging and tracing; reject importable payloads that echo active credentials. Account auth never enters the LLM client, settings output, data tables, audit, or job errors.

**P0 probe:** `organizer chatgpt-probe --auth-mode bearer_only|session_context [--json]` and the UI button run the same function. Per invocation, attempt at most one first page of each listing and one conversation detail: main list (`limit=1`), candidate project sidebar, one project's conversation list, one detail, and the archived-list variant if enabled. Cookie auth adds at most one session exchange. Pick sample IDs only from validated results in that run; when there is no suitable sample, report `no_sample`, not success or failure. Do not paginate, retry, import, verify plans, or run the pipeline. Persist only the latest sanitized matrix per mode. A success in `session_context` without a successful bearer-only comparison does **not** prove that cookies are required; a successful first page does **not** prove full inventory coverage.

## 2. Inventory, pagination, and request budget

| Read scope | Strategy |
|---|---|
| Main list | `GET /backend-api/conversations?offset=…&limit=…`. Refresh metadata every run; don't stop once rows look older than the last sync. Moves may not bump timestamps. |
| Archived list | Try the same endpoint with `is_archived=true`. Don't assume the filter works because it returns 200. If coverage is unverified or the filter is ignored, keep existing archived chats and report the gap. |
| Project inventory | Try `GET /backend-api/gizmos/snorlax/sidebar`. Use only the validated listing shape; map stable project IDs and names/instructions when present. A recognized unsupported endpoint leaves those facts unavailable, not empty. |
| Project membership | `GET /backend-api/gizmos/{project_id}/conversations` for each validated project ID. If the sidebar is unavailable, scan project IDs backed by conversation evidence from the same account. Chats found only in project listings enter the detail queue too. Empty projects from a valid sidebar still enter the inventory. |
| Chat detail | `GET /backend-api/conversation/{id}`. Require a matching ID and a structurally valid mapping; pass the full object into the existing parser. Don't confuse a missing mapping with a valid empty chat. |

**Termination:** On offset endpoints, advance by the number of items returned, not the requested limit or the deduplicated count. Stop at a validated consistent total or an empty page; a short nonempty page alone is not terminal. On cursor endpoints, follow only the documented response field in the tested decoder and stop on an explicit terminal cursor. Reject malformed fields; stop and downgrade coverage on repeated pages/cursors, no progress, inconsistent totals, or a cap. Deduplicate by stable ID and keep the newest valid update time. Record safe checkpoints such as page counts, last numeric offset, and high-water timestamp. Restart offset scans from zero; a saved offset is not a reliable resume point in a changing list.

**Incremental detail selection:** Fetch new, changed, previously missing, and unversioned chats; skip unchanged bodies only when there is comparable version evidence. Use the same timestamp normalization as the importer, and preserve higher precision in a provider checkpoint when available. Don't mark a detail current when it is older than its listing. Save the last successful detail check so genuinely unversioned or persistently unknown rows are revisited oldest-first, rather than monopolizing the front of the queue. Use content hashes for downstream invalidation. Refresh membership independently, including for chats whose bodies are skipped.

Budget is **session exchange + listing pages + selected details**, not one detail per listed chat. Reserve a portion of the cap for details so a large first import can make progress; stop at 300 requests, a 15-minute fetch deadline, or the response/aggregate staging size limit, whichever comes first. A budget-limited run may import a validated subset and reports what remains; it must not claim completeness. If listing pages alone keep hitting the cap, surface that explicitly: the owner can tune the budget after P0 or use an export. Don't silently keep scanning the same prefix and call it a full sync.

## 3. Shared importer and snapshot rules

Refactor `export_importer._run_import` (export_importer.py:1355) so export parsing and provider collection have separate entry points but share `_ImportRun` and a `_finalize_import` step. Add `import_conversations` accepting validated detail objects, listed-but-unchanged IDs, project metadata, membership observations, and coverage. Keep the existing export API, stats, SHA dedupe, and `assume_complete` behavior intact. Provider imports use a fixed source label (`ChatGPT live sync`), `source="provider"`, and a synthetic `live:<run-id>` in the required `source_sha256` column. Parameterize source at snapshot creation, project upserts, and membership writes. Replace `"export"`-only **trust checks** with a shared `{export, provider}` source set; neither `user` nor `applied` becomes remote evidence.

Apply these rules under the existing import lock:

1. **Seen and unchanged:** Build a `SnapshotRow` from the stored hash and membership plus any fresh membership observation. Count it as seen and update `last_seen_at`, without rewriting messages. A project move alone is a change.
2. **Not seen, or source silent:** For a partial provider snapshot, carry forward previously present rows and source-backed membership. Do not count unobserved rows as seen, change their `last_seen_at`, clear their missing flags, or promote a local override into remote evidence. A genuine move or explicit unassignment can change membership; mere omission cannot.
3. **Membership evidence:** Use a unique positive project listing, otherwise valid explicit detail evidence. When a listing and detail disagree, prefer the unique positive listing for inventory, report the discrepancy, and exclude that chat from plan verification for this run. Conflicting project listings are ambiguous; retain previous facts without claiming freshness. Infer unassigned from absence only if the sidebar and every relevant project scope are proven exhaustive for that account.
4. **Complete versus partial:** `is_complete` requires proven main, archive, and project coverage, clean pagination, and no unresolved identity, detail, race, or shrink issue. The initial release has **no verified coverage**, so live absence never marks a chat missing. Keep the shared finalizer's missing-marking path testable for a future verified source. Never delete or deactivate projects in v1.
5. **Concurrency and verification:** Fetch outside the import lock, re-read baseline rows under it, and reject a stale baseline if another import published a snapshot during the crawl. Reuse the timestamp stale guard. Commit the bounded provider batch and finalization atomically; hard fetch failures publish no import or snapshot. Pass fresh membership IDs and fresh provider names explicitly to `verify_against_snapshot` (execution/executor.py:107), including its reconciliation path. Carried rows may support profiles and planning, but cannot settle a manual mark or an uncertain operation. Skip evidence gathered before a newer mark; compare renames to the **observed provider name**, not a local display override. Don't let a stale export re-verify a carried provider fact either.

**Project metadata:** Provider names replace placeholders and URL-slug names and can update earlier provider names. Preserve old real names as aliases, not generated placeholders. An explicitly user-supplied name always wins locally; store a distinct provider spelling as an alias, but skip aliases that differ only by Unicode normalization, case, or whitespace. Update both the project PATCH handler (services.py:683) and sidecar metadata handler (export_importer.py:1551) to record user provenance, including an explicit same-value edit. Treat legacy known names and instructions with unclear provenance as user-owned. Provider instructions fill or refresh provider-owned fields, never overwrite a user edit, and an omitted field never clears a value. Keep sharing unknown unless separately supplied. Match projects by ID, never by name.

## 4. Service behavior and fixed UI contract

Put orchestration in `discovery/chatgpt_sync.py`, called from the existing `run_sync` (discovery/sync.py:106) after inbox processing and before its single incremental pipeline pass. `Sync now` queues the same live ingestion and pipeline without scanning the inbox. Reuse the hourly scheduler (scheduler/jobs.py:58), existing job polling, and `organizer sync`; add the probe and live status to the CLI (cli.py:331). Serialize outbound probe/sync runs per data directory across CLI and server, separately from the import lock. Use `sync_state` for live run summaries and the per-mode probe receipts; keep the last successful checkpoint when a later attempt fails.

**Stop behavior:** `401` or a confirmed login redirect → `token_expired` (refresh the configured secret, then retry); Cloudflare challenge `403` → `blocked_cloudflare` (cannot proceed from this host); other `403` → `permission_denied`. Stop on all three, without bypasses or auth fallback. `429` → `rate_limited`: honor `Retry-After` seconds or HTTP-date, otherwise use a 15-minute cooldown; persist it across runs and do not sleep in the shared worker. Transport failures and upstream 5xx terminate the attempt, without inline retries. Unexpected schemas terminate the attempt and require decoder review, not a permissive fallback. Pause unattended retries after auth/access/schema failures until explicit operator action. A recognized unsupported optional route or a detail `404` after listing is an incompleteness warning, not deletion evidence. Surface busy, budget, coverage, import, and pipeline failures separately. If the pipeline fails after commit, report that the import landed but processing failed.

Register `api/routes_chatgpt.py` in app.py (api/app.py:256), use the existing session and CSRF middleware, and add typed output to schemas.py (api/schemas.py:91). Do not expose a credential form or MCP trigger.

| Route | Contract |
|---|---|
| `GET /api/chatgpt/status` | `LiveSyncStatus`; the same object appears at `GET /api/status` → `live_sync`. Reads local state only. |
| `POST /api/chatgpt/sync` | `{}` → `202 {job_id}` of kind `chatgpt_sync`. `409 {detail}` if disabled or unconfigured. |
| `POST /api/chatgpt/probe` | `{auth_mode}` → `202 {job_id}` of kind `chatgpt_probe`. `409 {detail}` if that mode lacks credentials. Works when import is off. |
| `GET /api/jobs/{id}` | Existing job shape. Sync result `{live_sync: RunSummary}`; probe result `{probe: ProbeReport}`. A completed diagnostic job can have failing rows. A known cooldown returns local `429` with `Retry-After` on both POSTs. Upstream auth failures never become Organizer login failures. |

- `LiveSyncStatus`: `enabled`, `configured`, `auth_mode`, `probe_modes: AuthMode[]`, `last_run: RunSummary | null`, `retry_at: UTC timestamp | null`, `last_probe: Record<AuthMode, ProbeReport | null>`. `configured` means the current mode has provisioned credentials, not that they work.
- `RunSummary`: `started_at`, `finished_at`, `status: succeeded | partial | failed | busy`, `inventory_complete`, `requests`, `conversations_seen`, `details_fetched`, `projects_seen`, `import_id`, `snapshot_id`, and `issue: {code, operation, http_status} | null`. IDs and unavailable HTTP statuses are nullable. `code` is a stable enum from the stop behavior above (`token_expired`, `blocked_cloudflare`, `permission_denied`, `rate_limited`, `transport_error`, `upstream_error`, `upstream_changed`, `coverage_unverified`, `budget_exhausted`, `busy`, `import_failed`, `pipeline_failed`, `not_configured`); no raw response text.
- `ProbeReport`: `checked_at`, selected `auth_mode`, and `rows: [{operation, ok, http_status, auth_mode_used, schema_ok, reason}]`. Operation keys are `list_conversations`, `get_conversation`, `list_projects`, `list_project_conversations`, `list_archived_conversations`, and `session_exchange`. `ok = null` means unattempted, with a reason such as `no_sample`, `disabled`, or `stopped`; `schema_ok = null` means no schema check ran. `auth_mode_used` is `bearer_only`, `session_context`, `cookie_exchange`, or `null`. No sample IDs, email, titles, instructions, bodies, or cursor values in the receipt or CLI output.
- `AuthMode` = `"bearer_only" | "session_context"`.

In the frontend, extend the typed API, client, mock, and query hooks (frontend/src/api/queries.ts). Put the **Live sync** card on Import (frontend/src/pages/Import.tsx:622), reachable from System status (components/StatusPanel.tsx). Show last attempt, counts, coverage, actionable errors, **Sync now**, and **Check connection** with the sanitized comparison matrix. Poll the returned job and refresh status on success **or failure**; when an import lands, also invalidate the affected inventory and analysis queries. Preserve export upload and clarify that only optional live sync uses an account credential. Plans remain explicit, dry-run operations as before; do not generate or apply plans automatically on every sync.

## 5. Deployment, validation, and ownership

Update compose (docker-compose.chatgpt-organizer.yml), .env.example, the spec (docs/SPEC.md §11), docs/ARCHITECTURE.md, docs/API.md and docs/DEPLOY.md. Bind `/home/pickeld/docker/chatgpt-organizer/secrets` on **srv3** to `/run/secrets:ro`. Point `_FILE` variables to `/run/secrets/chatgpt_access_token` and `/run/secrets/chatgpt_session_cookie`; provision only the one(s) needed. Prepare the directory for UID 1000, with `0700` directory and `0600` files, outside the backed-up data directory. Document rotation by atomic replacement inside the mounted directory from OpenBao, without printing values. Portainer evaluates Compose on srv1, so **no `env_file` and no token in Portainer Env**. Only the nonsecret enable flag belongs there; preserve the entire Env list on redeploy. Keep the write kill switch off and dry-run on. After CI promotion and owner approval, deploy disabled, probe from srv3, then enable only the verified and permitted read mode. Export remains the fallback if the host is blocked or the contract changes.

**Backend pytest:** Add `tests/test_chatgpt_reader.py` and `tests/test_service_chatgpt_sync.py` using `httpx.MockTransport`, fake time, and the existing synthetic chat mappings. Cover GET-only and no-follow behavior; static and split-cookie auth, per-run file rotation, no fallback after 401/403, both `Retry-After` formats; matrix request counts and empty/skipped samples; secret/email canaries in logs, job errors, persisted receipts and responses; short/repeated/drifting pages; project-only and archive-only chats; unchanged and membership-only changes; budget exhaustion, detail disappearance and concurrent export; alias precedence; fresh-only verification; and offline pipeline output with no account writes. Extend importer regressions for stale provider evidence and partial snapshot carry-forward. Test Organizer auth/CSRF, job dedupe, scheduler gating, and the CLI's sanitized exit/output.

**Frontend Vitest:** Extend the API client/mock tests and add an Import-page test for disabled/unconfigured state, probe while sync is off, job polling and terminal refresh, the token/Cloudflare/rate-limit hints, partial inventory, and unchanged export upload.

Run from the repo root after implementation:

```bash
backend/.venv/bin/python -m pytest -q \
  tests/test_chatgpt_reader.py tests/test_service_chatgpt_sync.py \
  tests/test_importer_{import,ordering,metadata,provider}.py \
  tests/test_execution_manual.py tests/test_service_{app,read,cli,mcp}.py
backend/.venv/bin/ruff check backend tests
(cd frontend && npm test -- src/api/client.test.ts src/api/mock.test.ts \
  src/pages/Import.test.tsx src/App.test.tsx && npm run typecheck && npm run lint)
```

**Two independent tracks:** **Backend** owns `backend/`, `tests/`, Compose, and docs. **Frontend** owns `frontend/` and can implement against the contract above with mocks. No shared files or ordering between tracks; integrate after both land.

**Owner decisions before enablement:** Confirm that this use is permitted, which account/workspace and mode to probe, and whether a session cookie may be provisioned if bearer-only fails. Confirm whether archived chats and all accessible project scopes, including shared projects, are required before claiming complete coverage. If no verified response exposes names or instructions, decide whether to accept conversation-only sync with manual project metadata. Use a separate data directory for a different account; token rotation is not an account-switch mechanism.

## Changes from the plan

Frontend track only (`frontend/`). The API contract in §4 is used with its exact names; these points go beyond it or settle what it leaves open.

- **How a failed sync job looks.** §4 doesn't say whether a stopped run (`token_expired`, `blocked_cloudflare`, ...) ends as a `failed` job or as a `succeeded` job whose `live_sync.status` is `failed`. The UI handles both: a failed job shows its `error`, and the card always re-reads `GET /api/chatgpt/status` for the run summary and hint. The mock fails the job, with no `result`, for token and Cloudflare stops.
- **`Retry-After` reaches the UI.** `ApiError` gained `retryAfter` (the raw header), and `parseRetryAfter` reads delta seconds or an HTTP-date. A 429 toast shows the retry time, and both a 409 and a 429 refresh the live sync state and `/status`. While `retry_at` is in the future, both buttons are also disabled on the client; the server's 429 remains the authority.
- **`Status.live_sync` is typed as required**, because the backend serves the built frontend from the same image. The status panel row still renders nothing if the field is missing.
- **Probe reasons beyond the examples.** The mock also uses `not_needed` (session exchange under `bearer_only` with a static token) and `unsupported` (a recognized unsupported route). The UI labels the known reasons and humanizes any other.
- **Job stage names are a guess.** The mock's `chatgpt_sync` stages are `fetch`, then the pipeline stages; `chatgpt_probe` has the single stage `probe`. Both have labels, and unknown stages fall back to humanized text.
- **Query invalidation.** When a sync or probe job ends (success or failure), the hook refreshes `live-sync`, `status` and `jobs`. When the run summary has an `import_id`, it also refreshes imports, projects, conversations, stats, review, names and overlaps, the same set the export import step refreshes.
- **Mock scenarios.** `createMockApi({ liveSync })` offers `off`, `off_configured` (credential present, sync off, probe allowed), `never_run`, `succeeded`, `partial` (the default), `token_expired`, `blocked_cloudflare` and `rate_limited`. Dev mock mode switches between them with `?mock_live_sync=<state>`. A seeded run that landed an import gets its own `ChatGPT live sync` row in the import history.
- **Where the card is reachable.** The Live sync card sits on the Import page under the stepper, above import history, at every step. The System status row links to `/import`; there is no deep anchor.
- **Contract test.** `tests/test_frontend_contract.py` passes (9 tests) against this branch: no CDN links, and `mock-data.ts` is unchanged and PII-free. It was run with the backend track's virtualenv, because this worktree has none.
