"""Read-only client for ChatGPT's internal web endpoints (live sync and its P0 probe).

**GET only.** There is no write method here, and `integrations.provider.get_write_provider` never returns this
reader. Requests go to the pinned origin `https://chatgpt.com` with TLS verification, no redirects, no ambient
proxy or netrc credentials (`trust_env=False`), fixed paths and validated ids. The client keeps no cookies: a
`Set-Cookie` answer is never stored or replayed, so data requests carry only the headers the auth mode chose.
Upstream links and attachment URLs are never fetched. One request at a time, at least `min_interval_seconds`
apart, under a hard per-run request cap, a per-request total time limit, a fetch deadline and response /
aggregate size limits.

Errors are typed (`LiveSyncError.code`) with fixed messages and allowlisted fields (operation, HTTP status):
never an upstream body, header, URL, exception string or credential. The endpoint shapes are community-reported
and unverified: decoders accept only the shapes documented below and raise `upstream_changed` otherwise, instead
of guessing. Every failure of the session exchange is terminal for the run and names `session_exchange`.

A response that contains an active credential (raw or JSON-escaped) is never imported (`credential_echo`): a
listing item that contains one is reduced to its id and marked `echo` (the caller skips it), a detail or anything
else raises `CredentialEcho`.

Shapes this decoder accepts (all unverified until the first authorized probe):

- `GET /backend-api/conversations?offset&limit[&is_archived=true]` -> `{items: [{id, title?, update_time?,
  conversation_template_id?, gizmo_id?, is_archived?}], total?: int}` (offset paging).
- `GET /backend-api/gizmos/snorlax/sidebar[?cursor]` -> `{items: [{gizmo: {gizmo: {id, display: {name?},
  instructions?}}}], cursor: str|null}` (a flat `{gizmo: {id, ...}}` item is accepted too).
- `GET /backend-api/gizmos/{project_id}/conversations?cursor=…` -> `{items: [conversation item], cursor: str|null}`.
- `GET /backend-api/conversation/{id}` -> a full conversation object (matching id, `mapping` object).
- `GET /api/auth/session` (cookie only) -> `{accessToken, …}`; everything but the token is dropped at once.
"""

from __future__ import annotations

import asyncio
import email.utils
import http.cookiejar
import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from ..config import LiveSyncCfg
from .chatgpt_auth import (
    AuthMode,
    AuthUsed,
    Credentials,
    SessionExchangeAuth,
    SessionExchangeError,
    build_auth,
)
from .export_importer import PROJECT_ID_RE, _to_iso, project_membership

CHATGPT_ORIGIN = "https://chatgpt.com"
DEFAULT_COOLDOWN_SECONDS = 15 * 60
MAX_RETRY_AFTER_SECONDS = 7 * 24 * 3600

Operation = Literal["list_conversations", "get_conversation", "list_projects", "list_project_conversations",
                    "list_archived_conversations", "session_exchange"]
OPERATIONS: tuple[Operation, ...] = ("session_exchange", "list_conversations", "list_projects",
                                     "list_project_conversations", "get_conversation", "list_archived_conversations")
IssueCode = Literal["token_expired", "blocked_cloudflare", "permission_denied", "rate_limited", "transport_error",
                    "upstream_error", "upstream_changed", "coverage_unverified", "budget_exhausted", "busy",
                    "import_failed", "pipeline_failed", "not_configured", "credential_echo"]
LISTING_OPERATIONS = frozenset({"list_conversations", "list_archived_conversations", "list_project_conversations",
                                "list_projects"})

MESSAGES: dict[str, str] = {
    "token_expired": "ChatGPT rejected the credential (401 or a login redirect): refresh the configured secret, "
                     "then retry",
    "blocked_cloudflare": "ChatGPT answered with a Cloudflare challenge: live sync cannot proceed from this host",
    "permission_denied": "ChatGPT denied access (403)",
    "rate_limited": "ChatGPT rate-limited the requests (429): waiting for the cooldown",
    "transport_error": "could not reach chatgpt.com (network or TLS error, or a timeout)",
    "upstream_error": "ChatGPT returned a server error (5xx)",
    "upstream_changed": "ChatGPT answered in an unexpected shape: the decoder needs review",
    "coverage_unverified": "the inventory is not proven complete",
    "budget_exhausted": "the per-run request, time or size budget was used up before the inventory was complete",
    "busy": "another live sync, probe or import is running",
    "import_failed": "the fetched data could not be imported",
    "pipeline_failed": "the import landed but processing it failed",
    "not_configured": "no usable ChatGPT credential is configured for this auth mode",
    "credential_echo": "a ChatGPT response contained the configured credential: it was skipped and not stored",
}
STOP_CODES = frozenset({"token_expired", "blocked_cloudflare", "permission_denied", "rate_limited",
                        "transport_error", "upstream_error", "upstream_changed"})
PAUSE_CODES = frozenset({"token_expired", "blocked_cloudflare", "permission_denied", "upstream_changed",
                         "credential_echo"})
# Failures of one conversation or one project listing: the run skips that object instead of stopping.
OBJECT_FAILURE_CODES = frozenset({"permission_denied", "upstream_changed", "credential_echo"})

_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_CURSOR_RE = re.compile(r"^[\x21-\x7e]{1,2048}$")
_LOGIN_HOSTS = {"auth.openai.com", "auth0.openai.com", "auth.chatgpt.com"}
_LOGIN_PATHS = ("/auth/login", "/login", "/api/auth/signin", "/auth/error")
_CLOUDFLARE_MARKERS = (b"cf-chl", b"challenge-platform", b"cf_chl_opt", b"just a moment...",
                       b"attention required! | cloudflare")


class LiveSyncError(Exception):
    """A typed live sync failure. `str(e)` is a fixed message: never upstream text or a credential."""

    def __init__(self, code: IssueCode, *, operation: Operation | None = None, http_status: int | None = None,
                 retry_at: float | None = None):
        super().__init__(MESSAGES[code])
        self.code = code
        self.operation = operation
        self.http_status = http_status
        self.retry_at = retry_at  # epoch seconds (rate_limited only)

    def issue(self) -> dict[str, Any]:
        return {"code": self.code, "operation": self.operation, "http_status": self.http_status}


class SchemaError(LiveSyncError):
    def __init__(self, operation: Operation, http_status: int | None = 200):
        super().__init__("upstream_changed", operation=operation, http_status=http_status)


class BudgetExhausted(LiveSyncError):
    def __init__(self, operation: Operation | None):
        super().__init__("budget_exhausted", operation=operation)


class CredentialEcho(LiveSyncError):
    def __init__(self, operation: Operation, http_status: int | None = 200):
        super().__init__("credential_echo", operation=operation, http_status=http_status)


def _exchange_failure(e: SessionExchangeError) -> LiveSyncError:
    """The session endpoint answered 200 without a usable token: signed out (`expired`) or an unknown shape."""
    return LiveSyncError("token_expired" if e.kind == "expired" else "upstream_changed",
                         operation="session_exchange", http_status=200)


class NotFoundError(Exception):
    """404: an optional route is not supported, or a listed conversation is gone. Never deletion evidence."""

    def __init__(self, operation: Operation):
        super().__init__(f"{operation}: not found")
        self.operation = operation
        self.http_status = 404


def parse_retry_after(value: str | None, now: float) -> float | None:
    """Retry-After as delta seconds or an HTTP-date -> epoch seconds (capped), or None when absent/invalid."""
    if not value:
        return None
    v = value.strip()
    if re.fullmatch(r"[0-9]+", v):
        return now + min(int(v), MAX_RETRY_AFTER_SECONDS)
    try:
        dt = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    ts = dt.timestamp()
    return min(max(ts, now), now + MAX_RETRY_AFTER_SECONDS)


def is_cloudflare_challenge(headers: Mapping[str, str], body: bytes) -> bool:
    if headers.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    if "html" not in headers.get("content-type", "").lower():
        return False
    head = body[:65536].lower()
    return any(m in head for m in _CLOUDFLARE_MARKERS)


def is_login_redirect(location: str) -> bool:
    try:
        parts = urlsplit(location)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return host in _LOGIN_HOSTS or (host in ("", "chatgpt.com") and parts.path.startswith(_LOGIN_PATHS))


def precise_epoch(value: Any) -> float | None:
    """Epoch seconds from epoch seconds / milliseconds or an ISO string, keeping fractional seconds.

    `export_importer._epoch` rounds ISO strings to whole seconds; listing and detail times compared with each
    other need the precision the upstream gave.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        ts = float(value)
    elif isinstance(value, str):
        v = value.strip()
        try:
            ts = float(v)
        except ValueError:
            try:
                dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError:
                return None
            return (dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)).timestamp()
    else:
        return None
    if not math.isfinite(ts) or ts < 0:
        return None
    return ts / 1000.0 if ts > 1e11 else ts


def contains_secret(value: Any, secrets: list[str]) -> bool:
    """True when any string (key or value) in a decoded JSON value contains one of `secrets`."""
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            if any(s in v for s in secrets):
                return True
        elif isinstance(v, dict):
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
    return False


@dataclass(frozen=True)
class _EchoItem:
    """A listing item that contained a credential, reduced to its id (nothing else of it is kept)."""

    id: str


def _item_id(item: Any, operation: Operation) -> Any:
    if not isinstance(item, dict):
        return None
    if operation == "list_projects":
        g = item.get("gizmo")
        if isinstance(g, dict) and isinstance(g.get("gizmo"), dict):
            g = g["gizmo"]
        return g.get("id") if isinstance(g, dict) else None
    return item.get("id", item.get("conversation_id"))


def quarantine_echo(data: Any, operation: Operation, secrets: list[str], http_status: int) -> Any:
    """Reduce listing items that contain a credential to `_EchoItem`s; raise `CredentialEcho` for anything else."""
    if operation in LISTING_OPERATIONS and isinstance(data, dict) and isinstance(data.get("items"), list):
        items: list[Any] = []
        for item in data["items"]:
            if contains_secret(item, secrets):
                ident = _item_id(item, operation)
                if not isinstance(ident, str) or contains_secret(ident, secrets):
                    raise CredentialEcho(operation, http_status)
                item = _EchoItem(ident)
            items.append(item)
        rest = {k: v for k, v in data.items() if k != "items"}
        if any(isinstance(i, _EchoItem) for i in items) and not contains_secret(rest, secrets):
            return {**rest, "items": items}
    raise CredentialEcho(operation, http_status)


# --------------------------------------------------------------------------- decoded shapes


@dataclass(frozen=True)
class Listed:
    """One conversation as a listing stated it. `echo`: the item contained a credential, only its id is known."""

    id: str
    update_epoch: float | None
    update_time: str | None
    project_id: str | None
    membership_known: bool
    is_archived: bool | None
    echo: bool = False


@dataclass(frozen=True)
class SidebarProject:
    id: str
    name: str | None
    instructions: str | None
    echo: bool = False


@dataclass
class ScanResult:
    """A listing scan: what it saw and whether it ended on a proven terminal page."""

    items: dict[str, Listed] = field(default_factory=dict)
    pages: int = 0
    clean: bool = False          # ended on a validated terminal (empty page, consistent total, null cursor)
    reason: str | None = None    # why not clean: budget_exhausted | repeated_page | total_drift | no_terminal | …
    last_offset: int = 0
    total: int | None = None
    echo: set[str] = field(default_factory=set)  # ids whose item contained a credential: skipped, never imported

    def add(self, item: Listed) -> bool:
        """Deduplicate by id, keeping the newest valid update time. True when the id is new.

        An echoing item counts for paging (new id or not) but goes to `echo`, never `items`.
        """
        if item.echo:
            new = item.id not in self.echo and item.id not in self.items
            self.echo.add(item.id)
            self.items.pop(item.id, None)
            return new
        if item.id in self.echo:
            return False
        prev = self.items.get(item.id)
        if prev is None:
            self.items[item.id] = item
            return True
        if item.update_epoch is not None and (prev.update_epoch is None or item.update_epoch > prev.update_epoch):
            self.items[item.id] = item
        return False


def valid_conversation_id(cid: Any) -> bool:
    return isinstance(cid, str) and bool(_CONV_ID_RE.match(cid))


def _listed(item: Any, operation: Operation) -> Listed:
    if isinstance(item, _EchoItem):
        if not valid_conversation_id(item.id):
            raise SchemaError(operation)
        return Listed(item.id, None, None, None, False, None, echo=True)
    if not isinstance(item, dict):
        raise SchemaError(operation)
    cid = item.get("id", item.get("conversation_id"))
    if not valid_conversation_id(cid):
        raise SchemaError(operation)
    raw_time = item.get("update_time")
    epoch = None
    if raw_time is not None:
        epoch = precise_epoch(raw_time) if isinstance(raw_time, int | float | str) else None
        if epoch is None or not math.isfinite(epoch):
            raise SchemaError(operation)
    archived = item.get("is_archived")
    if archived is not None and not isinstance(archived, bool):
        raise SchemaError(operation)
    project_id, known, _ = project_membership(item)
    return Listed(cid, epoch, _to_iso(raw_time) if raw_time is not None else None, project_id, known, archived)


def decode_offset_page(data: Any, operation: Operation) -> tuple[list[Listed], int | None]:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise SchemaError(operation)
    total = data.get("total")
    if total is not None and (not isinstance(total, int) or isinstance(total, bool) or total < 0):
        raise SchemaError(operation)
    return [_listed(i, operation) for i in data["items"]], total


def _decode_cursor(data: dict[str, Any], operation: Operation) -> tuple[str | None, bool]:
    """(next cursor, cursor key present). A null cursor is the explicit terminal."""
    if "cursor" not in data:
        return None, False
    cur = data["cursor"]
    if cur is None:
        return None, True
    if isinstance(cur, int) and not isinstance(cur, bool) and cur >= 0:
        cur = str(cur)
    if not isinstance(cur, str) or not _CURSOR_RE.match(cur):
        raise SchemaError(operation)
    return cur, True


def decode_cursor_page(data: Any, operation: Operation) -> tuple[list[Listed], str | None, bool]:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise SchemaError(operation)
    cursor, present = _decode_cursor(data, operation)
    return [_listed(i, operation) for i in data["items"]], cursor, present


def decode_sidebar(data: Any) -> tuple[list[SidebarProject], str | None, bool]:
    op: Operation = "list_projects"
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise SchemaError(op)
    out: list[SidebarProject] = []
    for item in data["items"]:
        if isinstance(item, _EchoItem):
            if item.id.startswith("g-p-"):
                if not PROJECT_ID_RE.match(item.id):
                    raise SchemaError(op)
                out.append(SidebarProject(item.id, None, None, echo=True))
            continue
        g = item.get("gizmo") if isinstance(item, dict) else None
        if isinstance(g, dict) and isinstance(g.get("gizmo"), dict):
            g = g["gizmo"]
        if not isinstance(g, dict) or not isinstance(g.get("id"), str):
            raise SchemaError(op)
        pid = g["id"]
        if not pid.startswith("g-p-"):
            continue  # a custom GPT in the sidebar, not a project
        if not PROJECT_ID_RE.match(pid):
            raise SchemaError(op)
        display = g.get("display") if isinstance(g.get("display"), dict) else {}
        name = display.get("name")
        instructions = g.get("instructions")
        out.append(SidebarProject(pid, name if isinstance(name, str) else None,
                                  instructions if isinstance(instructions, str) else None))
    cursor, present = _decode_cursor(data, op)
    return out, cursor, present


def validate_detail(data: Any, cid: str) -> dict[str, Any]:
    """A full conversation object for `cid`: matching id and a structurally valid `mapping` (may be empty)."""
    op: Operation = "get_conversation"
    if not isinstance(data, dict):
        raise SchemaError(op)
    got = data.get("conversation_id", data.get("id"))
    mapping = data.get("mapping")
    if got != cid or not isinstance(mapping, dict):
        raise SchemaError(op)
    if not all(isinstance(k, str) and isinstance(v, dict) for k, v in mapping.items()):
        raise SchemaError(op)
    return data


# --------------------------------------------------------------------------- the reader


@dataclass
class RequestRecord:
    """Allowlisted facts about one request (tests and probe receipts). No URL, header or body."""

    operation: Operation
    http_status: int | None
    auth_used: AuthUsed | None


class ChatGPTReader:
    """GET-only ChatGPT reader with a per-run budget. Create one per run; `aclose()` when done."""

    def __init__(self, creds: Credentials, mode: AuthMode, cfg: LiveSyncCfg, *,
                 transport: httpx.AsyncBaseTransport | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, wall: Callable[[], float] = time.time,
                 user_agent: str = "chatgpt-organizer-live-sync"):
        self.cfg = cfg
        self.mode = mode
        self._clock, self._sleep, self._wall = clock, sleep, wall
        self.auth = build_auth(mode, creds, self._fetch_session)
        no_cookies = http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        self._client = httpx.AsyncClient(
            base_url=CHATGPT_ORIGIN, transport=transport, follow_redirects=False, trust_env=False, verify=True,
            cookies=no_cookies, timeout=httpx.Timeout(cfg.request_timeout_seconds),
            headers={"Accept": "application/json", "User-Agent": user_agent})
        self.requests = 0
        self.cap = cfg.max_requests_per_run
        self.started = clock()
        self.detail_bytes = 0
        self.log: list[RequestRecord] = []
        self._last: float | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> ChatGPTReader:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        return f"ChatGPTReader(mode={self.mode!r}, requests={self.requests})"

    @property
    def remaining(self) -> int:
        return max(0, min(self.cap, self.cfg.max_requests_per_run) - self.requests)

    def secrets(self) -> list[str]:
        return [s for s in self.auth.secrets() if len(s) >= 8]

    # -- transport ----------------------------------------------------------
    async def _fetch_session(self, cookie_header: str) -> Any:
        """The cookie exchange. Every failure is a `LiveSyncError` naming `session_exchange` (a 404 included)."""
        try:
            return await self._get("/api/auth/session", None, "session_exchange", cookie=cookie_header)
        except NotFoundError:
            raise LiveSyncError("upstream_changed", operation="session_exchange", http_status=404) from None

    def _check_budget(self, operation: Operation) -> None:
        if self.requests >= min(self.cap, self.cfg.max_requests_per_run):
            raise BudgetExhausted(operation)
        if self._clock() - self.started > self.cfg.fetch_deadline_seconds:
            raise BudgetExhausted(operation)

    async def _get(self, path: str, params: dict[str, Any] | None, operation: Operation, *,
                   cookie: str | None = None, max_bytes: int | None = None) -> Any:
        self._check_budget(operation)
        headers: dict[str, str] = {}
        auth_used: AuthUsed | None
        if operation == "session_exchange":
            assert cookie is not None
            headers["Cookie"] = cookie
            auth_used = "cookie_exchange"
        else:
            try:
                headers.update(await self.auth.headers())
            except SessionExchangeError as e:
                raise _exchange_failure(e) from None
            auth_used = self.auth.used
            self._check_budget(operation)  # a lazy session exchange may have used the last request
        if self._last is not None:
            wait = self._last + self.cfg.min_interval_seconds - self._clock()
            if wait > 0:
                await self._sleep(wait)
        self._last = self._clock()
        self.requests += 1
        limit = max_bytes or self.cfg.max_response_bytes
        record = RequestRecord(operation, None, auth_used)
        self.log.append(record)
        timeout = self.cfg.request_timeout_seconds
        sent = self._clock()
        try:
            async with asyncio.timeout(timeout), self._client.stream("GET", path, params=params,
                                                                     headers=headers) as resp:
                record.http_status = resp.status_code
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > limit:
                        raise BudgetExhausted(operation)
                    now = self._clock()
                    if now - sent > timeout:
                        raise LiveSyncError("transport_error", operation=operation)
                    if now - self.started > self.cfg.fetch_deadline_seconds:
                        raise BudgetExhausted(operation)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                status = resp.status_code
        except LiveSyncError:
            raise
        except Exception:  # httpx errors, the total time limit, or anything else the transport raised
            raise LiveSyncError("transport_error", operation=operation) from None
        finally:
            self._last = self._clock()
        if operation == "get_conversation":
            self.detail_bytes += len(body)
        return self._decode(operation, status, resp_headers, bytes(body))

    def _decode(self, operation: Operation, status: int, headers: dict[str, str], body: bytes) -> Any:
        if 300 <= status < 400:
            code: IssueCode = "token_expired" if is_login_redirect(headers.get("location", "")) else "upstream_changed"
            raise LiveSyncError(code, operation=operation, http_status=status)
        if status == 401:
            raise LiveSyncError("token_expired", operation=operation, http_status=status)
        if status == 403:
            code = "blocked_cloudflare" if is_cloudflare_challenge(headers, body) else "permission_denied"
            raise LiveSyncError(code, operation=operation, http_status=status)
        if status == 429:
            now = self._wall()
            retry_at = parse_retry_after(headers.get("retry-after"), now) or now + DEFAULT_COOLDOWN_SECONDS
            raise LiveSyncError("rate_limited", operation=operation, http_status=status, retry_at=retry_at)
        if status == 404:
            raise NotFoundError(operation)
        if status >= 500:
            raise LiveSyncError("upstream_error", operation=operation, http_status=status)
        if status != 200:
            raise LiveSyncError("upstream_changed", operation=operation, http_status=status)
        if is_cloudflare_challenge(headers, body):
            raise LiveSyncError("blocked_cloudflare", operation=operation, http_status=status)
        if "json" not in headers.get("content-type", "").lower():
            raise SchemaError(operation, status)
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            raise SchemaError(operation, status) from None
        secrets = self.secrets() if operation != "session_exchange" else []
        if secrets and (any(s.encode() in body for s in secrets) or contains_secret(data, secrets)):
            data = quarantine_echo(data, operation, secrets, status)  # an importable payload never keeps it
        return data

    # -- endpoints ----------------------------------------------------------
    async def conversations_page(self, offset: int, limit: int, *, archived: bool = False
                                 ) -> tuple[list[Listed], int | None]:
        op: Operation = "list_archived_conversations" if archived else "list_conversations"
        params: dict[str, Any] = {"offset": offset, "limit": limit}
        if archived:
            params["is_archived"] = "true"
        return decode_offset_page(await self._get("/backend-api/conversations", params, op), op)

    async def sidebar_page(self, cursor: str | None) -> tuple[list[SidebarProject], str | None, bool]:
        params = {"cursor": cursor} if cursor is not None else None
        return decode_sidebar(await self._get("/backend-api/gizmos/snorlax/sidebar", params, "list_projects"))

    async def project_conversations_page(self, project_id: str, cursor: str) -> tuple[list[Listed], str | None, bool]:
        if not PROJECT_ID_RE.match(project_id) or not project_id.startswith("g-p-"):
            raise ValueError("invalid project id")
        op: Operation = "list_project_conversations"
        data = await self._get(f"/backend-api/gizmos/{project_id}/conversations", {"cursor": cursor}, op)
        return decode_cursor_page(data, op)

    async def conversation(self, cid: str) -> dict[str, Any]:
        if not valid_conversation_id(cid):
            raise ValueError("invalid conversation id")
        return validate_detail(await self._get(f"/backend-api/conversation/{cid}", None, "get_conversation"), cid)

    async def exchange_session(self) -> bool:
        """Run the cookie exchange now (probe). False when this mode uses a static bearer."""
        if not isinstance(self.auth, SessionExchangeAuth):
            return False
        try:
            await self.auth.exchange()
        except SessionExchangeError as e:
            raise _exchange_failure(e) from None
        return True

    # -- scans --------------------------------------------------------------
    async def scan_offset(self, *, archived: bool = False) -> ScanResult:
        """Offset scan from zero. Advances by items returned; stops on an empty page or a consistent total.

        A short nonempty page alone is not terminal. A page with nothing new, a changing total or the budget
        stops the scan without a proven terminal (`clean = False`).
        """
        res = ScanResult()
        offset = 0
        limit = self.cfg.page_size
        while True:
            try:
                items, total = await self.conversations_page(offset, limit, archived=archived)
            except BudgetExhausted:
                res.reason = "budget_exhausted"
                return res
            res.pages += 1
            if not items:
                consistent = res.total is None or total is None or total == res.total
                if total is not None:
                    res.total = total  # an empty first page still states its total
                res.clean = consistent and (res.total is None or offset >= res.total)
                res.reason = None if res.clean else "total_drift"
                return res
            if total is not None:
                if res.total is not None and total != res.total:
                    res.reason = "total_drift"
                    for i in items:
                        res.add(i)
                    return res
                res.total = total
            fresh = [i for i in items if res.add(i)]
            if not fresh:
                res.reason = "repeated_page"
                return res
            offset += len(items)
            res.last_offset = offset
            if res.total is not None and offset >= res.total:
                res.clean = True
                return res

    async def scan_project(self, project_id: str) -> ScanResult:
        res = ScanResult()
        cursor = "0"
        seen_cursors = {cursor}
        while True:
            try:
                items, nxt, present = await self.project_conversations_page(project_id, cursor)
            except BudgetExhausted:
                res.reason = "budget_exhausted"
                return res
            res.pages += 1
            for i in items:
                res.add(i)
            if not present:
                res.reason = "no_terminal"
                return res
            if nxt is None:
                res.clean = True
                return res
            if nxt in seen_cursors:
                res.reason = "repeated_cursor"
                return res
            seen_cursors.add(nxt)
            cursor = nxt

    async def scan_sidebar(self) -> tuple[dict[str, SidebarProject], ScanResult]:
        projects: dict[str, SidebarProject] = {}
        res = ScanResult()
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            try:
                items, nxt, present = await self.sidebar_page(cursor)
            except BudgetExhausted:
                res.reason = "budget_exhausted"
                return projects, res
            res.pages += 1
            for p in items:
                if p.echo:
                    res.echo.add(p.id)
                    projects.pop(p.id, None)
                elif p.id not in res.echo:
                    projects.setdefault(p.id, p)
            if not present:
                res.reason = "no_terminal"
                return projects, res
            if nxt is None:
                res.clean = True
                return projects, res
            if nxt in seen:
                res.reason = "repeated_cursor"
                return projects, res
            seen.add(nxt)
            cursor = nxt
