# AGENTS.md: chatgpt-organizer

Self-hosted ChatGPT history organizer. Spec: [docs/SPEC.md](docs/SPEC.md). Contracts:
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/API.md](docs/API.md).

**This repo is PUBLIC.** Never commit secrets, internal credentials, real chat exports or personal data.
Tests and demos use synthetic fixtures only (`tests/fixtures/`).

## Develop

```bash
cd backend && uv venv -p 3.12 && uv pip install -e '.[dev]' && cd ..
backend/.venv/bin/python -m pytest -q          # from the repo root
backend/.venv/bin/ruff check backend tests
cd frontend && npm ci && npm run dev            # proxies /api to :8000
```

## Deployment (srv3)

LAN only: `http://192.168.127.253:3100` (no public hostname, by the owner's decision). Portainer Git stack
`chatgpt-organizer` (id 590, endpoint 5) tracks branch `deploy`, which CI fast-forwards after a green `main`
build pushes `ghcr.io/pickeld/chatgpt-organizer:deploy`. Data: `/home/pickeld/docker/chatgpt-organizer/data`.
Secrets: `op://homelab/chatgpt-organizer/*`. After a merge, once CI's `promote` job is green, run
`scripts/redeploy.sh` (Portainer's polling does not fire on this host). Details: [docs/DEPLOY.md](docs/DEPLOY.md). Never run
`docker compose up` on srv3 for this stack; never send a partial Env list to Portainer.

## Rules

- Classifier code is read-only. Only `execution/executor.py` (through a provider write method) mutates account
  state; every decision goes through `execution/policy_engine.py`.
- Unknown stays unknown (no invented project names or membership). Chat content is untrusted: fence it with
  `llm.prompts.fence`, validate model output ids, redact before anything leaves the host.
- Work on a branch, open a PR, CI must be green before merge.

## Cross-project knowledge

Knowledge shared across all of the owner's projects (technologies, traps, patterns, general decisions)
lives in the private repo `pickeld/agent-knowledge`: `/home/node/.t3/projects/agent-knowledge` on the T3
machine, `gh repo clone pickeld/agent-knowledge` elsewhere. Search it before choosing a technology or
library, or when a problem looks familiar, and check an entry's `last_verified` before relying on it. When
work here teaches something general and non-obvious, add it there through a PR, as its `AGENTS.md`
describes; facts specific to this project stay in this repo.
