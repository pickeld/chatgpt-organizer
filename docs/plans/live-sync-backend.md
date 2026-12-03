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
5. **Concurrency and verification:** List outside the import lock, then take it once for details, write batches and the final import, and reject a stale baseline if another import published a snapshot during the listings (before any detail request). Reuse the timestamp stale guard. Commit validated details in batches (one imports row, several transactions, one final snapshot); a hard stop before any validated detail publishes nothing, a stop after validated details keeps them as a partial import. *(Superseded 2026-12-03 by [live-sync-batching.md](live-sync-batching.md); the original rule was: fetch outside the lock, commit the whole batch and finalization atomically, hard fetch failures publish nothing.)* Pass fresh membership IDs and fresh provider names explicitly to `verify_against_snapshot` (execution/executor.py:107), including its reconciliation path. Carried rows may support profiles and planning, but cannot settle a manual mark or an uncertain operation. Skip evidence gathered before a newer mark; compare renames to the **observed provider name**, not a local display override. Don't let a stale export re-verify a carried provider fact either.

**Project metadata:** Provider names replace placeholders and URL-slug names and can update earlier provider names. Preserve old real names as aliases, not generated placeholders. An explicitly user-supplied name always wins locally; store a distinct provider spelling as an alias, but skip aliases that differ only by Unicode normalization, case, or whitespace. Update both the project PATCH handler (services.py:683) and sidecar metadata handler (export_importer.py:1551) to record user provenance, including an explicit same-value edit. Treat legacy known names and instructions with unclear provenance as user-owned. Provider instructions fill or refresh provider-owned fields, never overwrite a user edit, and an omitted field never clears a value. Keep sharing unknown unless separately supplied. Match projects by ID, never by name.

## 4. Service behavior and fixed UI contract

Put orchestration in `discovery/chatgpt_sync.py`, called from the existing `run_sync` (discovery/sync.py:106) after inbox processing and before its single incremental pipeline pass. `Sync now` queues the same live ingestion and pipeline without scanning the inbox. Reuse the hourly scheduler (scheduler/jobs.py:58), existing job polling, and `organizer sync`; add the probe and live status to the CLI (cli.py:331). Serialize outbound probe/sync runs per data directory across CLI and server, separately from the import lock. Use `sync_state` for live run summaries and the per-mode probe receipts; keep the last successful checkpoint when a later attempt fails.

**Stop behavior:** `401` or a confirmed login redirect → `token_expired` (refresh the configured secret, then retry); Cloudflare challenge `403` → `blocked_cloudflare` (cannot proceed from this host); other `403` → `permission_denied`. Stop on all three, without bypasses or auth fallback. `429` → `rate_limited`: within a live run, a valid `Retry-After` of at most 120 s is waited out and the same request retried (twice at most, spacing doubled for the rest of the run); otherwise stop and persist a cooldown of at least 15 minutes (longer when the server asks). *(Superseded 2026-12-03 by [live-sync-batching.md](live-sync-batching.md); the original rule honored `Retry-After` as the cooldown and never slept in the worker.)* Transport failures and upstream 5xx terminate the attempt, without inline retries. Unexpected schemas terminate the attempt and require decoder review, not a permissive fallback. Pause unattended retries after auth/access/schema failures until explicit operator action. A recognized unsupported optional route or a detail `404` after listing is an incompleteness warning, not deletion evidence. Surface busy, budget, coverage, import, and pipeline failures separately. If the pipeline fails after commit, report that the import landed but processing failed.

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

Backend track, as implemented on `feat/live-sync-backend`. Everything not listed here follows the plan.

1. **Fresh-only evidence is also stored per snapshot row.** Migration `0004_live_sync.sql` adds
   `snapshot_conversations.observed` (`SnapshotRow.observed`). Carried rows, rows with conflicting evidence and
   stale export copies are written with `observed = 0`, and `verify_against_snapshot` (item checks and the
   reconciliation path) ignores them for every caller. The explicit inputs from §3.5 exist too
   (`conversation_ids`, `provider_names`, `observed_at`) and the live sync passes them. Why: the export callers
   (`import_and_process`, the inbox sync) would otherwise need the stale ids passed through job results to keep
   a stale export from re-verifying a carried provider fact. Visible effect on exports: a stale export copy no
   longer verifies a plan item.
2. **Additive fields.** `LiveSyncStatus.paused` (scheduled runs paused until an explicit run), `ProbeReport.requests`,
   and `chatgpt_sync` job results add `import`, `verification` and `pipeline` next to `live_sync`. All the field
   names the plan lists are implemented exactly as listed; docs/API.md marks the extras as additional.
3. **Run status semantics.** A clean run is `succeeded` with `inventory_complete: false` (always false in v1).
   `partial` + `coverage_unverified` is used only for real anomalies (a listing without a proven end, an
   unsupported route, an ignored or unknown archive filter, a detail 404, conflicting project evidence);
   `partial` + `budget_exhausted` when the budget ran out. Otherwise every v1 run would show a permanent warning.
   A rejected stale baseline is `busy` / `busy`.
4. **Coverage switches.** `VERIFIED_INVENTORY_COVERAGE` and `VERIFIED_PROJECT_COVERAGE` (both `False` in
   `discovery/chatgpt_sync.py`) gate missing-marking and "unassigned from absence". The archive filter is never
   "verified", at best `plausible`. The shared finalizer's missing-marking path is tested with a `complete=True`
   provider batch directly.
5. **Who clears the pause.** Runs by the scheduler (`actor == "scheduler"`) respect the pause and the cooldown and
   are skipped silently (not recorded). **Sync now** and `organizer sync` are operator actions and clear the pause.
   An explicit run that starts during a cooldown records a `failed` / `rate_limited` summary without sending any
   request; the API answers 429 before queuing in that case.
6. **Probe stop rule.** A stop code (401 / login redirect, 403, Cloudflare, 429, transport, 5xx) marks the
   remaining rows `stopped`, as in a sync. A schema error or a 404 affects only that row and the probe goes on.
   The project conversation list is probed with `cursor=0`, the sidebar without a cursor.
7. **Membership evidence from list items.** When main or archived list items carry `conversation_template_id` /
   `gizmo_id`, that counts as explicit evidence at the same rank as the detail. If a chat's detail names a project
   whose own listing ended cleanly without it, the chat is kept with the detail's project, but marked unverifiable.
8. **Project metadata details.** The provider name is kept in `projects.metadata.provider_name`. A URL-slug name
   that a provider name replaces is not kept as an alias: it is generated, like a placeholder. Provider
   instructions are not kept anywhere while the user's instructions win. An empty provider string counts as
   "not stated".
9. **Credential parsing.** A leading `Bearer ` is stripped from the token; `sk-` developer keys are rejected. A
   configured `*_FILE` that does not exist counts as "not configured" (compose always sets both `_FILE`
   variables and the owner provisions only the needed file); unreadable or empty files count as invalid. Cookie
   material may be a bare value (taken as `__Secure-next-auth.session-token`), `name=value`, or the complete
   `.0`/`.1` pair.
10. **Silent `is_archived` in a provider detail** is filled from the listings or the stored value, so a detail
    without the field never clears a known flag (export behavior is unchanged).
11. **Budget numbers.** One third of the request cap is reserved for details. A response may be at most 32 MiB,
    fetched details at most 256 MiB per run, and each request times out after 30 s
    (`LiveSyncCfg.max_response_bytes`, `max_staged_bytes`, `request_timeout_seconds`). These are config fields only,
    with no environment variable. When listing pages alone hit their share, the run says so in its import warnings.
12. **CLI exit codes for `organizer chatgpt-probe`:** 0 when every attempted check passed; 1 when not configured,
    busy, cooling down or given an invalid mode; 3 when a check failed.
13. **Not changed:** `WebSessionProvider`, `get_write_provider` and `capabilities_report`, and the export-only wording
    in the executor and policy engine messages. The reader is a separate module with its own settings.
14. **Frontend Vitest** is not part of this track and was not run here.

### After review

Fixes for the independent review of `a6d0c52`; each has a regression test that fails on that commit.

- **No cookie jar (H1).** The reader's client stores no `Set-Cookie`, so `bearer_only` sends only the bearer and
  `session_context` only the configured cookie, never a rotated session cookie or `__cf_bm`. Otherwise the two
  modes' probe comparison means nothing and a rotated cookie escapes the echo check.
- **A listing's null project is no evidence by itself (H2, narrows item 7).** Only a positive `g-p-` id in a
  list item counts. A null says "in no project" only when this run scanned the chat's last remotely known
  project to a proven end without it, or project coverage is verified; a detail fetched in the same run still
  counts either way. Listings may send every key as null, and a partial run must never shrink membership or
  settle a plan item. Visible effect: a chat whose detail has no membership keys stays "unknown" instead of
  "in no project".
- **Session exchange failures are terminal (M1).** A 404, a non-JSON answer or any other failure raises a
  `LiveSyncError` on `session_exchange`, the auth provider remembers it for the run (never asked twice), and the
  probe stops after it (later rows `stopped`, no data request). A sync reports it as `session_exchange`, not as
  the first data operation.
- **One bad object no longer blocks every run (M2, the integrator's decision).** A 403 (not Cloudflare), an
  unexpected shape or a credential echo on one detail or one project listing skips that object, like a detail
  404: the run imports the rest and is `partial` (`coverage_unverified`, or the new code `credential_echo`,
  which comes first). Failed ids are kept in `sync_state.deferred` and retried last, oldest failure first (this
  also covers L5: 404 details no longer head every run). Listing-level 401/403/Cloudflare/429/shape errors on
  the main list still stop the run. Added on top: five consecutive per-object failures on chats not deferred
  before still stop the run (and pause it), so a systematic failure does not burn the budget every hour.
- **Credential echo is checked per item and after JSON decoding.** An echoing listing item is reduced to its id
  and skipped (it still counts for paging); a JSON-escaped echo is caught too. An echo outside the items fails
  the run with `credential_echo` and pauses scheduled runs.
- **Request limits (L1, L2).** Each request has a total time limit (`request_timeout_seconds`, headers and whole
  body, checked per chunk and with `asyncio.timeout`); `max_staged_bytes` defaults to 64 MiB (item 11 said
  256 MiB) because fetched details are held parsed (about 3x) in a 3 GiB container.
- **Smaller fixes.** Retry-After accepts ASCII digits only (L3); an empty first page with a positive total is
  not a clean end (L4); probe jobs are deduplicated per auth mode (L6, `JobRunner.submit(dedupe_key=)`); every
  `sync_state` change of the live sync is one read-modify-write transaction (L7); on export imports a rename is
  not verified by a provider name observed before the item's mark (L8: `projects.metadata.
  provider_name_observed_at`, the run's start). Listing times keep sub-second precision; a lazy session
  exchange can no longer push a run one request over the cap; provider runs report unobserved chats as
  `conversations_unobserved` and `conversations_missing` only counts marked ones.
- **Error hygiene.** An unexpected exception from the transport is a `transport_error`; an unexpected error in a
  live sync or probe surfaces as `LiveSyncCrashed` with a fixed message (exception type only), so a job's
  `error` never carries upstream text.
- **`organizer sync` exits 3** when its live step failed (item 12 covered only `chatgpt-probe`).
