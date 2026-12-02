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
- Rollback of a bad image: re-tag `:deploy` to an older `:sha-<SHA>` (`docker buildx imagetools create`) and
  "Pull and redeploy" in Portainer.
