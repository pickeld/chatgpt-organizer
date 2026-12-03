# Deploying ChatGPT Organizer (home lab, srv3)

The app holds private chat history, so it is **LAN only**: published on `192.168.127.253:3100`, no Cloudflare
tunnel, no public hostname, and it still requires its own login. Remote access, if ever needed, goes through the
home WireGuard VPN, like other LAN-only services.

## Pipeline

```
push to main -> GitHub Actions `backend`, `frontend`, `docker` jobs
             -> green: `promote`
                  1. skips if branch `deploy` already contains this SHA (out-of-order runs)
                  2. builds and pushes ghcr.io/pickeld/chatgpt-organizer:sha-<SHA> and :deploy
                  3. fast-forwards branch `deploy` (plain push, never force)
                  4. prunes old image versions (keeps 5)
Portainer (srv3 = endpoint 5) Git stack `chatgpt-organizer` polls `deploy` every 5 minutes
             -> docker-compose.chatgpt-organizer.yml (pull_policy: always, ForcePullImage)
             -> container `chatgpt-organizer`, http://192.168.127.253:3100
```

**Known issue (2026-12-02): Portainer's git polling does not fire on this host.** The stack is saved with
`AutoUpdate: 5m` but its `JobID` stays empty and the deployed commit never moves (stack 586, pawpad-dev, shows the
same). Until that is fixed, redeploy after each merge once `promote` has finished:

```bash
scripts/redeploy.sh      # needs `op`; reads the stack, keeps its full Env, git-redeploys branch deploy + pulls the image
```

Why CI builds the image: the Portainer agent on srv3 cannot run BuildKit builds (`http2: frame too large`).
Nobody runs `docker compose up` on srv3 by hand: one deployer per stack (Portainer), so the stored stack file
(the repo's `deploy` branch) is always what runs.

## Runtime

- Image: multi-stage `Dockerfile` (React build → Python 3.12 venv → slim runtime), non-root uid 1000,
  port 8000, `GET /api/health` (no auth, no data) for the healthcheck.
- Data: bind mount `/home/pickeld/docker/chatgpt-organizer/data` → `/data` (SQLite DB `organizer.sqlite` in WAL
  mode, uploaded exports, `inbox/` for new export zips picked up by the sync job, `models/` for the optional local
  embedding model cache). Back this directory up; it contains private chat content.
- Limits: `mem_limit: 3g`, `cpus: 2`, `OMP_NUM_THREADS=2`, so local embeddings cannot starve Lucy.

## Configuration and secrets

`config.yaml` (in the image) holds non-secret defaults (spec §14). The stack **Env** holds secrets; their
masters are in OpenBao:

| Env var | OpenBao | Notes |
|---|---|---|
| `ORGANIZER_ADMIN_USER` | `op://homelab/chatgpt-organizer/admin_username` | `admin` |
| `ORGANIZER_ADMIN_PASSWORD_HASH` | `op://homelab/chatgpt-organizer/admin_password_hash_b64` | argon2 hash, `b64:`-prefixed so compose does not interpolate `$`; the login password itself is `admin_password` |
| `ORGANIZER_SESSION_SECRET` | `op://homelab/chatgpt-organizer/session_secret` | signs session cookies |
| `ORGANIZER_MCP_TOKEN` | `op://homelab/chatgpt-organizer/mcp_token` | bearer for `/mcp` |
| `ORGANIZER_LLM_API_KEY` | `op://homelab/openrouter/chatgpt_organizer_api_key` (to be created by the owner) | without it: offline heuristic mode + local embeddings |
| `LANGFUSE_HOST` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | `op://homelab/chatgpt-organizer/langfuse_*` (owner creates a Langfuse project) | `http://192.168.127.253:3000`; tracing off when empty |

A Portainer stack update replaces the **whole** Env list: always read the stack, change one value and send the
full list back (or use the UI's "Pull and redeploy").

### ChatGPT live sync secrets (optional, read-only)

The live sync reads chatgpt.com with a ChatGPT **account** credential (not an OpenAI `sk-` key). Those
credentials never go in the stack Env, Portainer, the compose file or `env_file:` (Portainer evaluates compose on
srv1, and Env values are visible in its UI, API and `docker inspect`). They are files on **srv3** in a directory
outside the backed-up data directory, mounted read-only:

| File on srv3 (`/home/pickeld/docker/chatgpt-organizer/secrets/`) | In the container | OpenBao | Needed for |
|---|---|---|---|
| `chatgpt_access_token` | `/run/secrets/chatgpt_access_token` (`ORGANIZER_CHATGPT_ACCESS_TOKEN_FILE`) | `op://homelab/chatgpt-organizer/chatgpt_access_token` | `bearer_only` |
| `chatgpt_session_cookie` | `/run/secrets/chatgpt_session_cookie` (`ORGANIZER_CHATGPT_SESSION_COOKIE_FILE`) | `op://homelab/chatgpt-organizer/chatgpt_session_cookie` | `session_context`, or `bearer_only` without a token (the cookie is exchanged for a bearer) |

Provision only the file(s) the chosen mode needs; a missing file just means "not configured". The cookie file
holds one value of `__Secure-next-auth.session-token`, `name=value`, or the complete split pair
`name.0=…; name.1=…` (anything else is rejected).

Prepare the directory once, **before** the deploy that adds the mount (otherwise Docker creates it as root):

```bash
ssh srv3 'install -d -m 700 -o 1000 -g 1000 /home/pickeld/docker/chatgpt-organizer/secrets'
```

Write or rotate a secret straight from OpenBao, atomically inside the mounted directory, without printing it
(no restart needed: credentials are re-read at the start of every run):

```bash
op read op://homelab/chatgpt-organizer/chatgpt_access_token | ssh srv3 'd=/home/pickeld/docker/chatgpt-organizer/secrets; \
  t=$(mktemp "$d/.tmp.XXXXXX") && cat > "$t" && chown 1000:1000 "$t" && chmod 600 "$t" && mv -f "$t" "$d/chatgpt_access_token"'
```

(the same for `chatgpt_session_cookie`). To revoke, delete the file. A different ChatGPT account needs its own
data directory: rotating a token is not an account switch.

Non-secret settings, defaults in compose: `ORGANIZER_LIVE_SYNC_ENABLED` (`false`),
`ORGANIZER_LIVE_SYNC_AUTH_MODE` (`bearer_only`), `ORGANIZER_LIVE_SYNC_BATCH_SIZE` (`50`: validated
conversations per committed write batch, so a run's conversations appear in the UI as each batch commits) and
`ORGANIZER_SYNC_CATCH_UP` (`true`: catch-up runs, below); only these may be added to the Portainer Env (send the
full Env list back). `ORGANIZER_LIVE_SYNC_PAGE_SIZE`,
`_MIN_INTERVAL_SECONDS` (2 s between listing requests), `_MAX_REQUESTS_PER_RUN` and `_INCLUDE_ARCHIVED` keep
their defaults unless tuned after the first probe. Detail requests are spaced at least 3 s apart
(`live_sync.detail_min_interval_seconds` in `config.yaml`; the larger of it and the general interval wins), and a
run that hits a 429 doubles its spacing. The write kill switch (`ORGANIZER_WEB_ADAPTER_ENABLED: "false"`) and
dry-run stay as they are.

How a run behaves (useful when watching the first one): listings first, then details newest first under the
import lock, committed in batches. An export uploaded in this server queues behind the running sync job (one job
worker) in both phases. An export imported by **another process** during the listings makes the live run stop
as `busy` before any detail request; during the details, a CLI `organizer import` or an inbox sync in another
process is refused with "another import or sync is already running…" until the run finishes (at most the 900 s
fetch deadline plus the final write). A 429 with `Retry-After` up to 120 s is waited out and retried (twice at
most); otherwise the run stops, keeps every committed batch plus the staged tail as a `partial` import, and
stores a cooldown of at least 15 minutes. The Import card shows the active run's stage and counts, also for a
run started by the scheduler or `organizer sync`.

**Catch-up runs.** When a live run stops with work left over (a 429, also one during the listings; the request or
time budget; or a backlog of selected conversations not fetched), the scheduler arms one extra run instead of
waiting for the next hourly tick. A run that landed an import chains only when its backlog fell since the previous
checkpoint, whatever stopped it, so a backlog no run can reduce never chains; a 429 before anything landed keeps its
one retry. It starts at
`max(cooldown end, now, last run end + 5 min)` plus 30–120 s of jitter, and only when that is earlier than the
next hourly tick allowed to send live requests. The 5 minutes run from the last run that sent a request; a refusal
that sent nothing does not restart them. After a 5xx (`upstream_error`) or network (`transport_error`) stop the
catch-up waits at least 15 minutes. Each run gets at most one catch-up: once that job starts, a crash, a busy lock
or a skip never re-arms it, and only a new run's result can chain again. The one exception: a catch-up that finds
a CLI `organizer sync` still finishing its previews waits 10 more minutes instead (at most 3 times). The hourly grid never moves; a tick during
a cooldown still imports the inbox but sends nothing to ChatGPT, and an automatic live step within 5 minutes of
the previous one is skipped (`min_gap`). `Sync now` and the CLI ignore the min-gap. Never chained: `busy`,
`not_configured`, `credential_echo`, a pause (`token_expired`, `blocked_cloudflare`, `permission_denied`,
`upstream_changed`), `import_failed`, `pipeline_failed` (also behind a kept 429), a sync job that raised, or
`coverage_unverified` alone. Limits: no catch-up once 48 sync jobs (hourly, manual and catch-up) started in the
last 24 hours; a run that fetched fewer than 5 conversations (and every 5xx or network stop) still gets one normal
retry, then the next ones wait 15, then 30 more minutes, then only the hourly schedule runs until a run makes
healthy progress. A failed run never resets that count, and a refusal that sent no request (a CLI run or a queued
`Sync now` during a cooldown) is not a new run: it neither re-arms a used catch-up nor gets its own. A connection check that hits a 429 moves the catch-up
past its cooldown. Defaults live in `config.yaml`
(`organizer.sync.catch_up_*`). Status shows the next automatic live attempt and the backlog
(`live_sync.next_run`, `live_sync.backlog`). The one-shot is rebuilt from the database on every start: a restart
before the cooldown ends keeps the same start time; after it, the run comes soon after the restart (or the first
tick, one minute after start, does the work). A CLI `organizer sync` in another process is picked up after the
server's next sync job. **Kill switch:** `ORGANIZER_SYNC_CATCH_UP=false` in the stack Env restores hourly-only live
sync (no catch-up, no min-gap); it takes effect on the next deploy or restart.

The import lock can be held longer than before: the details phase now ends only after the batches already
committed have been classified for the live preview, so a CLI `organizer import` or an inbox sync in another
process may be refused for that extra local time, after the 900 s fetch deadline. No transaction spans that work,
and no ChatGPT request is made during it.

Rollout, each step with the owner's approval: deploy with live sync disabled; provision the secret; run the
connection check from srv3 (`ssh srv3 docker exec chatgpt-organizer organizer chatgpt-probe --auth-mode
bearer_only`, or **Check connection** on the Import page) and compare modes; then enable only the verified and
permitted mode. If the host is blocked (`blocked_cloudflare`) or the endpoints change (`upstream_changed`),
leave it disabled and keep importing exports.

## One-time setup (done 2026-12-02: Portainer stack id 590 on endpoint 5)

1. `ssh srv3 mkdir -p /home/pickeld/docker/chatgpt-organizer/data` (owned by uid 1000).
2. Merge to main; the first green run pushes the image and creates branch `deploy`.
3. Create the Git stack on endpoint 5 from a template rendered with `op inject` into a private temp file:

```json
{
  "Name": "chatgpt-organizer",
  "RepositoryURL": "https://github.com/pickeld/chatgpt-organizer.git",
  "RepositoryReferenceName": "refs/heads/deploy",
  "ComposeFile": "docker-compose.chatgpt-organizer.yml",
  "RepositoryAuthentication": false,
  "AutoUpdate": {"Interval": "5m", "ForceUpdate": false, "ForcePullImage": true},
  "Env": [
    {"name": "ORGANIZER_ADMIN_USER", "value": "{{ op://homelab/chatgpt-organizer/admin_username }}"},
    {"name": "ORGANIZER_ADMIN_PASSWORD_HASH", "value": "{{ op://homelab/chatgpt-organizer/admin_password_hash_b64 }}"},
    {"name": "ORGANIZER_SESSION_SECRET", "value": "{{ op://homelab/chatgpt-organizer/session_secret }}"},
    {"name": "ORGANIZER_MCP_TOKEN", "value": "{{ op://homelab/chatgpt-organizer/mcp_token }}"}
  ]
}
```

`POST $(op read op://homelab/portainer/url)/api/stacks/create/standalone/repository?endpointId=5` with
`X-API-Key` from `op://homelab/portainer/api_key` (header file, never on the command line).

## Operations

- Logs: `ssh srv3 docker logs --tail 200 chatgpt-organizer`.
- CLI inside the container: `ssh srv3 docker exec chatgpt-organizer organizer audit`.
- New export: upload it in the UI (Import), or copy the zip to `/home/pickeld/docker/chatgpt-organizer/data/inbox/`
  and the scheduled sync imports it.
- Live sync (when enabled): the hourly sync runs it after the inbox, plus a catch-up run after a run that left
  work over (above); `organizer status` shows the last run,
  a cooldown and whether scheduled runs are paused (after `token_expired`, `blocked_cloudflare`,
  `permission_denied`, `upstream_changed` or a listing-level `credential_echo`). Fix the cause (for example rotate
  the secret), then run **Sync now** or `organizer sync` once to resume. `organizer sync` exits 3 when its live
  step failed (0 for a `partial` run that kept what it read) and prints each committed batch and retry wait. A
  partial run with `credential_echo` means a chat or project contains the configured credential: it was skipped
  and not stored; remove it from that chat (and rotate the credential). After a crash mid-run, the committed
  batches stay in the inventory and the next run (or a server restart) marks the unfinished import failed.
- Rollback of a bad image: re-tag `:deploy` to an older `:sha-<SHA>` (`docker buildx imagetools create`) and
  "Pull and redeploy" in Portainer.
