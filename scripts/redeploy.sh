#!/usr/bin/env bash
# Redeploy the Portainer Git stack `chatgpt-organizer` from branch `deploy` (pulls the new :deploy image).
#
# Use it after a merge to main once CI's `promote` job has moved `deploy`, because Portainer's 5-minute git
# polling has been seen not to fire on this host (see docs/DEPLOY.md). Needs the `op` CLI (OpenBao) for the
# Portainer URL and API key. The stack's Env is read back and sent unchanged: Portainer replaces the whole Env
# list on every update, so a partial list would wipe the secrets.
set -euo pipefail
STACK_ID="${STACK_ID:-590}"
ENDPOINT_ID="${ENDPOINT_ID:-5}"
tmp="$(mktemp -d)"; chmod 700 "$tmp"; trap 'rm -rf "$tmp"' EXIT
url="$(op read op://homelab/portainer/url)"
printf 'X-API-Key: %s\n' "$(op read op://homelab/portainer/api_key)" > "$tmp/hdr"
curl -fsSk -H @"$tmp/hdr" "$url/api/stacks/$STACK_ID" > "$tmp/stack.json"
python3 - "$tmp/stack.json" "$tmp/body.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
assert s["Name"] == "chatgpt-organizer", f"unexpected stack {s['Name']}"
json.dump({"RepositoryReferenceName": "refs/heads/deploy", "RepositoryAuthentication": False,
           "Env": s["Env"], "Prune": False, "PullImage": True}, open(sys.argv[2], "w"))
print("current commit:", s["GitConfig"]["ConfigHash"][:12], "| env vars kept:", len(s["Env"]))
PY
curl -fsSk -H @"$tmp/hdr" -H 'Content-Type: application/json' -X PUT \
  "$url/api/stacks/$STACK_ID/git/redeploy?endpointId=$ENDPOINT_ID" --data-binary @"$tmp/body.json" \
  | python3 -c 'import sys, json; d = json.load(sys.stdin); print("deployed commit:", d["GitConfig"]["ConfigHash"][:12])'
