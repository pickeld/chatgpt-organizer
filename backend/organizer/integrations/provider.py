"""ChatGPT providers: the read/write boundary to the account (spec §11, docs/ARCHITECTURE.md "Write adapters").

- `ChatGPTProvider`: the abstract interface with capability flags and typed errors.
- `ExportProvider`: read-only, backed by the latest import snapshot.
- `ManualProvider`: the default write path. Writes are done by a human from the dry-run checklist, so every
  write method raises `CapabilityNotSupported`; `verify_*` reads the latest snapshot (the next import).
- `WebSessionProvider`: a DISABLED skeleton for ChatGPT's internal web endpoints. It is only exercised against
  a mock transport in tests. The endpoints and payloads below are UNVERIFIED (see the class docstring).

Write methods return only after a fresh read confirms the postcondition, else raise `UnknownOutcome`;
callers must reconcile before any retry.
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel

from ..config import Settings, WebAdapterCfg
from ..discovery.snapshots import latest_snapshot
from ..storage.db import Database, open_db
from .export_importer import PROJECT_ID_RE, _to_iso, project_membership

# --------------------------------------------------------------------------- errors


class ProviderError(RuntimeError):
    """Base class for provider failures. Messages never contain tokens or message bodies."""


class CapabilityNotSupported(ProviderError):
    """The provider cannot perform this operation (read-only, disabled, or manual-only)."""


class PermissionDenied(ProviderError):
    """The account or session is not allowed to do this (HTTP 401/403)."""


class NotFound(ProviderError):
    """The conversation or project does not exist (or is not visible)."""


class RateLimited(ProviderError):
    """Too many requests. `retry_after` in seconds when the server said so."""

    def __init__(self, message: str = "rate limited", retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class WriteLimitReached(RateLimited):
    """The per-run write budget (`max_writes_per_run`) is used up."""


class StaleState(ProviderError):
    """Fresh remote state differs from what the caller expected; nothing was written."""

    def __init__(self, message: str, *, expected: Any = None, actual: Any = None):
        super().__init__(message)
        self.expected = expected
        self.actual = actual


class UnknownOutcome(ProviderError):
    """A write may or may not have happened (timeout, 5xx, or verification mismatch). Reconcile first."""


# --------------------------------------------------------------------------- models


@dataclass(frozen=True)
class ProviderCapabilities:
    read: bool = False
    list_complete: bool = False  # a listing can be trusted as the whole inventory
    move_conversation: bool = False
    remove_from_project: bool = False
    rename_project: bool = False
    verify: bool = False  # can confirm a postcondition by a fresh read

    def to_dict(self) -> dict[str, bool]:
        return asdict(self)


class RemoteProject(BaseModel):
    id: str
    name: str | None = None  # None = unknown
    name_known: bool = False
    sharing_status: str = "unknown"
    instructions: str | None = None


class RemoteConversation(BaseModel):
    id: str
    title: str | None = None
    project_id: str | None = None
    membership_known: bool = False  # False: project_id None means "unknown", not "unassigned"
    updated_at: str | None = None
    content_hash: str | None = None
    is_archived: bool | None = None


@dataclass
class Page[T]:
    items: list[T]
    next_cursor: str | None
    complete: bool  # True only on the last page of a listing known to be complete


class _Unset:
    def __repr__(self) -> str:
        return "UNSET"


UNSET: Any = _Unset()  # "no expectation given" for stale checks


# --------------------------------------------------------------------------- interface


class ChatGPTProvider(ABC):
    """Account access. Reads are side-effect free; writes verify their postcondition before returning."""

    name: str = "abstract"

    @property
    @abstractmethod
    def capabilities(self) -> ProviderCapabilities: ...

    def is_enabled(self) -> bool:
        return True

    @abstractmethod
    async def list_projects(self) -> list[RemoteProject]: ...

    @abstractmethod
    async def list_conversations(self, *, cursor: str | None = None, limit: int = 100) -> Page[RemoteConversation]: ...

    @abstractmethod
    async def get_conversation(self, conversation_id: str) -> RemoteConversation: ...

    @abstractmethod
    async def get_project(self, project_id: str) -> RemoteProject: ...

    @abstractmethod
    async def rename_project(self, project_id: str, new_name: str, *, expected_name: Any = UNSET) -> RemoteProject:
        """Rename; `expected_name` (if given) must match the fresh name or `StaleState` is raised."""

    @abstractmethod
    async def move_conversation(
        self, conversation_id: str, project_id: str, *, expected_project_id: Any = UNSET
    ) -> RemoteConversation:
        """Move into `project_id`; `expected_project_id` (None = unassigned) guards against stale plans."""

    @abstractmethod
    async def remove_from_project(self, conversation_id: str, *, expected_project_id: Any = UNSET) -> RemoteConversation:
        ...

    async def verify_membership(self, conversation_id: str, project_id: str | None) -> bool | None:
        """True/False when membership is readable, None when unknown."""
        try:
            conv = await self.get_conversation(conversation_id)
        except NotFound:
            return None
        if not conv.membership_known:
            return None
        return conv.project_id == project_id

    async def verify_project_name(self, project_id: str, name: str) -> bool | None:
        try:
            proj = await self.get_project(project_id)
        except NotFound:
            return None
        if not proj.name_known:
            return None
        return proj.name == name

    async def aclose(self) -> None:  # noqa: B027 - optional hook
        """Release resources (HTTP clients)."""

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "enabled": self.is_enabled(), "capabilities": self.capabilities.to_dict()}


# --------------------------------------------------------------------------- export / manual


class ExportProvider(ChatGPTProvider):
    """Read-only provider over the local DB: membership from the latest snapshot (or the conversations table
    when no snapshot exists yet). Writes raise `CapabilityNotSupported`."""

    name = "export"

    def __init__(self, db: Database | None = None, *, settings: Settings | None = None):
        if db is None and settings is None:
            raise ValueError("ExportProvider needs a Database or Settings")
        self._db = db
        self._settings = settings

    @property
    def db(self) -> Database:
        if self._db is None:
            assert self._settings is not None
            self._db = open_db(self._settings.db_path)
        return self._db

    @property
    def capabilities(self) -> ProviderCapabilities:
        snap = latest_snapshot(self.db)
        return ProviderCapabilities(read=True, verify=True, list_complete=bool(snap and snap["is_complete"]))

    def _write_refusal(self) -> str:
        return "the export provider is read-only"

    async def list_projects(self) -> list[RemoteProject]:
        return [self._project(r) for r in self.db.query("SELECT * FROM projects WHERE is_active = 1 ORDER BY id")]

    @staticmethod
    def _project(r: Any) -> RemoteProject:
        return RemoteProject(id=r["id"], name=r["current_name"] if r["name_known"] else None,
                             name_known=bool(r["name_known"]), sharing_status=r["sharing_status"],
                             instructions=r["instructions"])

    async def list_conversations(self, *, cursor: str | None = None, limit: int = 100) -> Page[RemoteConversation]:
        limit = max(1, min(int(limit), 1000))
        after = cursor or ""
        snap = latest_snapshot(self.db)
        if snap is not None:
            rows = self.db.query(
                "SELECT s.conversation_id AS id, c.title, s.project_id, s.membership_known, s.update_time AS updated_at, "
                "s.content_hash, c.is_archived FROM snapshot_conversations s "
                "LEFT JOIN conversations c ON c.id = s.conversation_id "
                "WHERE s.snapshot_id = ? AND s.conversation_id > ? ORDER BY s.conversation_id LIMIT ?",
                (snap["id"], after, limit + 1),
            )
            complete_source = bool(snap["is_complete"])
        else:
            rows = self.db.query(
                "SELECT id, title, current_project_id AS project_id, membership_known, updated_at, content_hash, "
                "is_archived FROM conversations WHERE missing_in_source = 0 AND id > ? ORDER BY id LIMIT ?",
                (after, limit + 1),
            )
            complete_source = False
        more = len(rows) > limit
        items = [self._conv(r) for r in rows[:limit]]
        return Page(items=items, next_cursor=items[-1].id if more and items else None,
                    complete=complete_source and not more)

    @staticmethod
    def _conv(r: Any) -> RemoteConversation:
        known = bool(r["membership_known"])
        return RemoteConversation(
            id=r["id"], title=r["title"], project_id=r["project_id"] if known else None, membership_known=known,
            updated_at=r["updated_at"], content_hash=r["content_hash"],
            is_archived=None if r["is_archived"] is None else bool(r["is_archived"]),
        )

    async def get_conversation(self, conversation_id: str) -> RemoteConversation:
        snap = latest_snapshot(self.db)
        if snap is not None:
            r = self.db.one(
                "SELECT s.conversation_id AS id, c.title, s.project_id, s.membership_known, s.update_time AS updated_at, "
                "s.content_hash, c.is_archived FROM snapshot_conversations s "
                "LEFT JOIN conversations c ON c.id = s.conversation_id WHERE s.snapshot_id = ? AND s.conversation_id = ?",
                (snap["id"], conversation_id),
            )
        else:
            r = self.db.one(
                "SELECT id, title, current_project_id AS project_id, membership_known, updated_at, content_hash, "
                "is_archived FROM conversations WHERE id = ? AND missing_in_source = 0", (conversation_id,),
            )
        if r is None:
            raise NotFound("conversation not found in the latest snapshot")
        return self._conv(r)

    async def get_project(self, project_id: str) -> RemoteProject:
        r = self.db.one("SELECT * FROM projects WHERE id = ?", (project_id,))
        if r is None:
            raise NotFound("project not found")
        return self._project(r)

    async def rename_project(self, project_id: str, new_name: str, *, expected_name: Any = UNSET) -> RemoteProject:
        raise CapabilityNotSupported(self._write_refusal())

    async def move_conversation(
        self, conversation_id: str, project_id: str, *, expected_project_id: Any = UNSET
    ) -> RemoteConversation:
        raise CapabilityNotSupported(self._write_refusal())

    async def remove_from_project(self, conversation_id: str, *, expected_project_id: Any = UNSET) -> RemoteConversation:
        raise CapabilityNotSupported(self._write_refusal())


class ManualProvider(ExportProvider):
    """Default write path: a human applies the dry-run checklist; the next import verifies the result."""

    name = "manual"

    def _write_refusal(self) -> str:
        return ("no authorized write adapter: apply this change by hand from the plan checklist "
                "(GET /api/plans/{id}/export), mark it applied, then re-import the export to verify")

    def is_enabled(self) -> bool:
        return False  # it never writes to the account


# --------------------------------------------------------------------------- web session (disabled skeleton)


class WebSessionProvider(ChatGPTProvider):
    """Skeleton adapter for ChatGPT's internal web endpoints. DISABLED by default.

    UNVERIFIED: the endpoints and payloads used here are not a documented API. They are educated guesses
    from the web app and MUST be validated on disposable test conversations before any use on real history:

    - read a conversation:   `GET   /backend-api/conversation/{id}`  (membership from `conversation_template_id`
      / `gizmo_id` = `g-p-…`, as in the export)
    - move a conversation:   `PATCH /backend-api/conversation/{id}`  JSON `{"gizmo_id": "<g-p-… project id>"}`
    - remove from project:   `PATCH /backend-api/conversation/{id}`  JSON `{"gizmo_id": null}`
    - read a project:        `GET   /backend-api/gizmos/{project_id}` (name at `gizmo.display.name`)
    - rename a project:      `PATCH /backend-api/gizmos/{project_id}` JSON `{"display": {"name": "<new name>"}}`

    Safety: enabled only when the kill switch `web_adapter.enabled` is on AND a session token is configured
    (env / `*_FILE` secret only; never the DB, logs or prompts). Every write GETs fresh state first (stale check
    against the expected previous value), is rate limited (`min_interval_seconds`, `max_writes_per_run`), and
    GETs again to verify the postcondition; it returns only after verification, else raises `UnknownOutcome`.
    401/403 -> `PermissionDenied`, 429 -> `RateLimited`. Not wired to any real account; tests use a mock transport.
    """

    name = "web_session"

    def __init__(
        self,
        cfg: WebAdapterCfg,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._cfg = cfg
        self._transport = transport
        self._timeout = timeout
        self._sleep = sleep
        self._clock = clock
        self._client: httpx.AsyncClient | None = None
        self._last_write: float | None = None
        self.writes_this_run = 0
        scheme = urlsplit(cfg.base_url).scheme
        if scheme != "https":
            raise ValueError("web adapter base_url must use https")

    def __repr__(self) -> str:  # never show the token
        return f"WebSessionProvider(base_url={self._cfg.base_url!r}, enabled={self.is_enabled()})"

    # -- state -------------------------------------------------------------
    def _token(self) -> str | None:
        tok = self._cfg.session_token
        value = tok.get_secret_value().strip() if tok is not None else ""
        return value or None

    def is_enabled(self) -> bool:
        return bool(self._cfg.enabled and self._token())

    @property
    def capabilities(self) -> ProviderCapabilities:
        if not self.is_enabled():
            return ProviderCapabilities()
        return ProviderCapabilities(read=True, list_complete=False, move_conversation=True,
                                    remove_from_project=True, rename_project=True, verify=True)

    def reset_run(self) -> None:
        """Start a new run: resets the `max_writes_per_run` budget."""
        self.writes_this_run = 0

    def _require_enabled(self) -> None:
        if not self._cfg.enabled:
            raise CapabilityNotSupported("web adapter is disabled (kill switch ORGANIZER_WEB_ADAPTER_ENABLED is off)")
        if not self._token():
            raise CapabilityNotSupported("web adapter has no session token configured")

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._cfg.base_url, transport=self._transport, timeout=self._timeout,
                headers={"Authorization": f"Bearer {self._token()}", "Accept": "application/json"},
                follow_redirects=False,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- HTTP --------------------------------------------------------------
    @staticmethod
    def _raise_for(resp: httpx.Response, what: str) -> None:
        code = resp.status_code
        if code in (401, 403):
            raise PermissionDenied(f"{what}: HTTP {code} (session not authorized)")
        if code == 404:
            raise NotFound(f"{what}: not found")
        if code == 429:
            retry: float | None = None
            try:
                retry = float(resp.headers.get("retry-after", ""))
            except ValueError:
                retry = None
            raise RateLimited(f"{what}: rate limited by server", retry_after=retry)
        if code >= 400:
            raise ProviderError(f"{what}: HTTP {code}")

    async def _get_json(self, path: str, what: str) -> dict[str, Any]:
        self._require_enabled()
        try:
            resp = await self._http().get(path)
        except httpx.HTTPError as e:
            raise ProviderError(f"{what}: {type(e).__name__}") from None
        self._raise_for(resp, what)
        try:
            data = resp.json()
        except ValueError:
            raise ProviderError(f"{what}: response is not JSON") from None
        if not isinstance(data, dict):
            raise ProviderError(f"{what}: unexpected response shape")
        return data

    async def _rate_limit(self) -> None:
        if self.writes_this_run >= self._cfg.max_writes_per_run:
            raise WriteLimitReached(f"max_writes_per_run ({self._cfg.max_writes_per_run}) reached")
        if self._last_write is not None:
            wait = self._cfg.min_interval_seconds - (self._clock() - self._last_write)
            if wait > 0:
                await self._sleep(wait)

    async def _patch(self, path: str, payload: dict[str, Any], what: str) -> bool:
        """Send a write. Returns True when the outcome is uncertain (timeout / 5xx); raises on a definite refusal."""
        await self._rate_limit()
        self.writes_this_run += 1
        try:
            resp = await self._http().patch(path, json=payload)
        except (httpx.TimeoutException, httpx.TransportError):
            return True
        finally:
            self._last_write = self._clock()
        if resp.status_code >= 500:
            return True
        self._raise_for(resp, what)
        return False

    # -- reads -------------------------------------------------------------
    @staticmethod
    def _conv_from(data: dict[str, Any], conversation_id: str) -> RemoteConversation:
        project_id, known, _ = project_membership(data)
        archived = data.get("is_archived")
        return RemoteConversation(
            id=str(data.get("conversation_id") or data.get("id") or conversation_id),
            title=data.get("title") if isinstance(data.get("title"), str) else None,
            project_id=project_id, membership_known=known, updated_at=_to_iso(data.get("update_time")),
            is_archived=archived if isinstance(archived, bool) else None,
        )

    @staticmethod
    def _project_from(data: dict[str, Any], project_id: str) -> RemoteProject:
        g = data.get("gizmo") if isinstance(data.get("gizmo"), dict) else data
        display = g.get("display") if isinstance(g.get("display"), dict) else {}
        name = display.get("name") if isinstance(display.get("name"), str) else g.get("name")
        name = name if isinstance(name, str) and name else None
        return RemoteProject(id=str(g.get("id") or project_id), name=name, name_known=name is not None)

    async def list_projects(self) -> list[RemoteProject]:
        raise CapabilityNotSupported("listing projects is not implemented for the web adapter (use the export)")

    async def list_conversations(self, *, cursor: str | None = None, limit: int = 100) -> Page[RemoteConversation]:
        """`GET /backend-api/conversations?offset=&limit=` (UNVERIFIED). Never marked complete."""
        offset = int(cursor) if cursor and cursor.isdigit() else 0
        limit = max(1, min(int(limit), 100))
        data = await self._get_json(f"/backend-api/conversations?offset={offset}&limit={limit}", "list conversations")
        raw = data.get("items") if isinstance(data.get("items"), list) else []
        items = [self._conv_from(i, str(i.get("id", ""))) for i in raw if isinstance(i, dict) and i.get("id")]
        more = len(raw) == limit
        return Page(items=items, next_cursor=str(offset + len(raw)) if more else None, complete=False)

    async def get_conversation(self, conversation_id: str) -> RemoteConversation:
        _check_conversation_id(conversation_id)
        data = await self._get_json(f"/backend-api/conversation/{quote(conversation_id, safe='')}",
                                    "get conversation")
        return self._conv_from(data, conversation_id)

    async def get_project(self, project_id: str) -> RemoteProject:
        _check_project_id(project_id)
        data = await self._get_json(f"/backend-api/gizmos/{quote(project_id, safe='')}", "get project")
        return self._project_from(data, project_id)

    # -- writes ------------------------------------------------------------
    async def _set_membership(self, conversation_id: str, target: str | None, expected: Any) -> RemoteConversation:
        self._require_enabled()
        _check_conversation_id(conversation_id)
        fresh = await self.get_conversation(conversation_id)
        if not fresh.membership_known:
            raise ProviderError("conversation membership is not readable; refusing to write")
        if expected is not UNSET and fresh.project_id != expected:
            raise StaleState("conversation is no longer where the plan expected it",
                             expected=expected, actual=fresh.project_id)
        if fresh.project_id == target:
            return fresh  # already in the desired state: idempotent no-op
        path = f"/backend-api/conversation/{quote(conversation_id, safe='')}"
        uncertain = await self._patch(path, {"gizmo_id": target}, "move conversation")
        try:
            after = await self.get_conversation(conversation_id)
        except ProviderError as e:
            raise UnknownOutcome(f"write sent but verification read failed ({type(e).__name__})") from None
        if after.membership_known and after.project_id == target:
            return after
        why = "outcome uncertain (timeout/5xx)" if uncertain else "verification read does not show the change"
        raise UnknownOutcome(f"move conversation: {why}")

    async def move_conversation(
        self, conversation_id: str, project_id: str, *, expected_project_id: Any = UNSET
    ) -> RemoteConversation:
        _check_project_id(project_id)
        return await self._set_membership(conversation_id, project_id, expected_project_id)

    async def remove_from_project(self, conversation_id: str, *, expected_project_id: Any = UNSET) -> RemoteConversation:
        return await self._set_membership(conversation_id, None, expected_project_id)

    async def rename_project(self, project_id: str, new_name: str, *, expected_name: Any = UNSET) -> RemoteProject:
        self._require_enabled()
        _check_project_id(project_id)
        new_name = " ".join((new_name or "").split())
        if not new_name or len(new_name) > 200:
            raise ProviderError("invalid project name")
        fresh = await self.get_project(project_id)
        if expected_name is not UNSET and fresh.name != expected_name:
            raise StaleState("project name changed since the plan was made", expected=expected_name,
                             actual=fresh.name)
        if fresh.name == new_name:
            return fresh
        path = f"/backend-api/gizmos/{quote(project_id, safe='')}"
        uncertain = await self._patch(path, {"display": {"name": new_name}}, "rename project")
        try:
            after = await self.get_project(project_id)
        except ProviderError as e:
            raise UnknownOutcome(f"write sent but verification read failed ({type(e).__name__})") from None
        if after.name == new_name:
            return after
        why = "outcome uncertain (timeout/5xx)" if uncertain else "verification read does not show the change"
        raise UnknownOutcome(f"rename project: {why}")


def _check_project_id(project_id: str) -> None:
    if not isinstance(project_id, str) or not PROJECT_ID_RE.match(project_id):
        raise ProviderError("invalid project id")


def _check_conversation_id(conversation_id: str) -> None:
    if not isinstance(conversation_id, str) or not conversation_id or len(conversation_id) > 128 \
            or not all(ch.isalnum() or ch in "-_" for ch in conversation_id):
        raise ProviderError("invalid conversation id")


# --------------------------------------------------------------------------- factory + status


def get_write_provider(
    settings: Settings, db: Database | None = None, *, transport: httpx.AsyncBaseTransport | None = None
) -> ChatGPTProvider:
    """The configured write path: `WebSessionProvider` when its kill switch is on and a token is set,
    otherwise `ManualProvider` (dry-run checklist). The executor still applies dry-run and the release gate."""
    web = WebSessionProvider(settings.web_adapter, transport=transport)
    if web.is_enabled():
        return web
    return ManualProvider(db, settings=settings)


def capabilities_report(settings: Settings) -> dict[str, Any]:
    """The `write_adapter` block of `/api/status` (docs/API.md). Never includes the token."""
    cfg = settings.web_adapter
    has_token = bool(cfg.session_token is not None and cfg.session_token.get_secret_value().strip())
    if cfg.enabled and has_token:
        reason = ("web session adapter enabled (UNVERIFIED internal endpoints; validate on disposable "
                  "conversations first)")
        if settings.organizer.execution.dry_run:
            reason += "; execution.dry_run is on, so writes are still refused"
        caps = ProviderCapabilities(read=True, list_complete=False, move_conversation=True,
                                    remove_from_project=True, rename_project=True, verify=True)
        return {"name": WebSessionProvider.name, "enabled": True, "kill_switch": False,
                "capabilities": caps.to_dict(), "reason": reason}
    if cfg.enabled:
        reason = "web adapter is switched on but no session token is configured; dry-run manifest only"
    else:
        reason = "no authorized write adapter; dry-run manifest only"
    caps = ProviderCapabilities(read=True, verify=True)
    return {"name": ManualProvider.name, "enabled": False, "kill_switch": not cfg.enabled,
            "capabilities": caps.to_dict(), "reason": reason}
