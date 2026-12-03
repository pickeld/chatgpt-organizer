"""A fake ChatGPT web backend for the live sync tests (httpx.MockTransport; synthetic fixture data only).

The canary credentials and the account email below must never appear in logs, job errors, persisted state,
API responses or the audit log; the tests sweep every one of those places for them.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from fixtures.make_fixture_export import (
    PROJECT_IDS,
    PROJECT_NAMES,
    fixture_conversations,
)

TOKEN = "chatgpt-live-token-CANARY-1a2b3c4d5e6f"
EXCHANGED = "exchanged-token-CANARY-9z8y7x6w5v4u"
COOKIE_VALUE = "cookie-CANARY-session-0123456789abcdef"
COOKIE_PARTS = ("cookiepart0-CANARY-aaaaaaaa", "cookiepart1-CANARY-bbbbbbbb")
EMAIL = "live.canary.owner@example.com"
CANARIES = (TOKEN, EXCHANGED, COOKIE_VALUE, *COOKIE_PARTS, EMAIL, "CANARY")
COOKIE_NAME = "__Secure-next-auth.session-token"
WALL = 1_800_000_000.0  # fixed "now" for cooldown arithmetic


def env_with(token: str | None = TOKEN, cookie: str | None = None, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in {"ORGANIZER_CHATGPT_ACCESS_TOKEN": token,
                             "ORGANIZER_CHATGPT_SESSION_COOKIE": cookie}.items() if v is not None}
    env.update(extra)
    return env


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


def _op(path: str, params: httpx.QueryParams) -> str:
    if path == "/api/auth/session":
        return "session_exchange"
    if path == "/backend-api/conversations":
        return "list_archived_conversations" if params.get("is_archived") == "true" else "list_conversations"
    if path == "/backend-api/gizmos/snorlax/sidebar":
        return "list_projects"
    if path.startswith("/backend-api/gizmos/") and path.endswith("/conversations"):
        return "list_project_conversations"
    if path.startswith("/backend-api/conversation/"):
        return "get_conversation"
    return "unknown"


@dataclass
class FakeChatGPT:
    convs: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {c["conversation_id"]: copy.deepcopy(c) for c in fixture_conversations()})
    names: dict[str, str | None] = field(default_factory=lambda: {PROJECT_IDS[k]: v for k, v in PROJECT_NAMES.items()})
    instructions: dict[str, str] = field(default_factory=dict)
    hide_from_main: set[str] = field(default_factory=set)
    list_membership: bool = True          # main list items carry conversation_template_id
    list_membership_null: bool = False    # list items carry conversation_template_id = null for every chat
    set_cookies: bool = False             # every response sets cookies (the session one a rotated session token)
    detail_override: dict[str, tuple[int, dict[str, str], bytes]] = field(default_factory=dict)  # by conversation
    project_override: dict[str, tuple[int, dict[str, str], bytes]] = field(default_factory=dict)  # by project id
    server_page_cap: int | None = None    # the server returns at most this many per page (short pages)
    total_drift: bool = False             # every page reports a different total
    repeat_main: bool = False             # every offset returns the first page
    archived_ignores_filter: bool = False
    detail_missing: set[str] = field(default_factory=set)
    project_page_size: int = 2
    listing_project: dict[str, str | None] = field(default_factory=dict)  # listings disagree with the detail
    statuses: dict[str, tuple[int, dict[str, str], bytes]] = field(default_factory=dict)
    accept: set[str] = field(default_factory=lambda: {TOKEN, EXCHANGED})
    session_body: Any = field(default_factory=lambda: {"accessToken": EXCHANGED, "expires": "2099-01-01T00:00:00Z",
                                                       "user": {"email": EMAIL, "name": "Canary Owner"}})
    echo_token: bool = False
    requests: list[httpx.Request] = field(default_factory=list)
    on_request: Callable[[str, httpx.Request], None] | None = None
    non_get: int = 0

    # -- helpers -------------------------------------------------------------
    def ops(self) -> list[str]:
        return [_op(r.url.path, r.url.params) for r in self.requests]

    def count(self, op: str) -> int:
        return self.ops().count(op)

    def project_of(self, cid: str) -> str | None:
        if cid in self.listing_project:
            return self.listing_project[cid]
        return self.convs[cid].get("conversation_template_id") if cid in self.convs else None

    def move(self, cid: str, project_id: str | None) -> None:
        """Move without bumping update_time (moves may not change timestamps)."""
        self.convs[cid]["conversation_template_id"] = project_id
        self.convs[cid]["gizmo_type"] = "snorlax" if project_id else None

    def _item(self, c: dict[str, Any]) -> dict[str, Any]:
        item = {"id": c["conversation_id"], "title": c.get("title"), "update_time": c.get("update_time"),
                "is_archived": bool(c.get("is_archived"))}
        if self.list_membership_null:
            item["conversation_template_id"] = None
        elif self.list_membership:
            item["conversation_template_id"] = self.project_of(c["conversation_id"])
        if self.echo_token:
            item["title"] = TOKEN
        return item

    def _sorted(self, archived: bool) -> list[dict[str, Any]]:
        rows = [c for c in self.convs.values() if bool(c.get("is_archived")) == archived
                and (archived or c["conversation_id"] not in self.hide_from_main)]
        return sorted(rows, key=lambda c: (-(c.get("update_time") or 0), c["conversation_id"]))

    # -- transport -----------------------------------------------------------
    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        op = _op(request.url.path, request.url.params)
        if self.on_request is not None:
            self.on_request(op, request)
        resp = self._respond(request, op)
        if self.set_cookies:
            resp.headers["set-cookie"] = (f"{COOKIE_NAME}=rotated-session-CANARY-77777777; Path=/; Secure; HttpOnly"
                                          if op == "session_exchange" else "__cf_bm=cfbm-value; Path=/; Secure")
        return resp

    def _respond(self, request: httpx.Request, op: str) -> httpx.Response:
        if request.method != "GET":
            self.non_get += 1
            return httpx.Response(405)
        if op in self.statuses:
            status, headers, body = self.statuses[op]
            return httpx.Response(status, headers=headers, content=body)
        if op == "session_exchange":
            if "cookie" not in request.headers or "authorization" in request.headers:
                return httpx.Response(401, json={})
            return httpx.Response(200, json=self.session_body)
        if request.headers.get("authorization") not in {f"Bearer {t}" for t in self.accept}:
            return httpx.Response(401, json={"detail": "unauthorized"})
        params = request.url.params
        if op in ("list_conversations", "list_archived_conversations"):
            offset, limit = int(params["offset"]), int(params["limit"])
            if self.server_page_cap:
                limit = min(limit, self.server_page_cap)
            rows = self._sorted(archived=op == "list_archived_conversations" and not self.archived_ignores_filter)
            if self.repeat_main:
                offset = 0
            total = len(rows) + (offset if self.total_drift else 0)
            return httpx.Response(200, json={"items": [self._item(c) for c in rows[offset:offset + limit]],
                                             "total": total, "limit": limit, "offset": offset})
        if op == "list_projects":
            items = [{"gizmo": {"gizmo": {"id": pid, "display": {"name": name},
                                          **({"instructions": self.instructions[pid]}
                                             if pid in self.instructions else {})}}}
                     for pid, name in self.names.items()]
            return httpx.Response(200, json={"items": items, "cursor": None})
        if op == "list_project_conversations":
            pid = request.url.path.split("/")[3]
            if pid in self.project_override:
                status, headers, body = self.project_override[pid]
                return httpx.Response(status, headers=headers, content=body)
            if pid not in self.names and not any(self.project_of(c) == pid for c in self.convs):
                return httpx.Response(404, json={"detail": "not found"})
            rows = sorted((c for c in self.convs.values() if self.project_of(c["conversation_id"]) == pid),
                          key=lambda c: c["conversation_id"])
            start = int(params.get("cursor", "0"))
            page = rows[start:start + self.project_page_size]
            nxt = start + self.project_page_size
            return httpx.Response(200, json={"items": [self._item(c) for c in page],
                                             "cursor": str(nxt) if nxt < len(rows) else None})
        if op == "get_conversation":
            cid = request.url.path.rsplit("/", 1)[1]
            if cid in self.detail_override:
                status, headers, body = self.detail_override[cid]
                return httpx.Response(status, headers=headers, content=body)
            if cid not in self.convs or cid in self.detail_missing:
                return httpx.Response(404, json={"detail": "Can't load conversation"})
            body = copy.deepcopy(self.convs[cid])
            if self.echo_token:
                body["title"] = TOKEN
            return httpx.Response(200, content=json.dumps(body).encode(),
                                  headers={"content-type": "application/json"})
        return httpx.Response(418)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)
