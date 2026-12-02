"""Providers: capability flags, export/manual read paths, and the web-session skeleton against a MOCK server only."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx
import pytest
from fixtures.make_fixture_export import (
    PROJECT_IDS,
    conversation_id,
    make_fixture_export,
)
from organizer.config import Settings, WebAdapterCfg
from organizer.discovery.snapshots import create_snapshot
from organizer.integrations.export_importer import import_export
from organizer.integrations.provider import (
    CapabilityNotSupported,
    ExportProvider,
    ManualProvider,
    NotFound,
    PermissionDenied,
    ProviderError,
    RateLimited,
    StaleState,
    UnknownOutcome,
    WebSessionProvider,
    WriteLimitReached,
    capabilities_report,
    get_write_provider,
)
from pydantic import SecretStr

TOKEN = "fake-session-token-SHOULD-NEVER-LEAK"
P1 = "g-p-" + "1" * 32
P2 = "g-p-" + "2" * 32
CID = "6830a1b2-1234-8000-9abc-0123456789ab"


# --------------------------------------------------------------------------- mock ChatGPT web backend


@dataclass
class FakeBackend:
    conversations: dict[str, str | None] = field(default_factory=lambda: {CID: P1})
    projects: dict[str, str] = field(default_factory=lambda: {P1: "Finance", P2: "Home"})
    patch_status: int = 200
    apply_patch: bool = True  # False: server says OK but nothing changes
    patch_raises: type[Exception] | None = None
    get_status_after_patch: int = 200
    status_override: dict[str, int] = field(default_factory=dict)  # "GET"/"PATCH" -> status
    retry_after: str | None = None
    requests: list[httpx.Request] = field(default_factory=list)
    patched: bool = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        path = request.url.path
        if request.method in self.status_override:
            headers = {"retry-after": self.retry_after} if self.retry_after else {}
            return httpx.Response(self.status_override[request.method], headers=headers, json={"detail": "x"})
        if path.startswith("/backend-api/conversation/"):
            cid = path.rsplit("/", 1)[1]
            if cid not in self.conversations:
                return httpx.Response(404, json={"detail": "not found"})
            if request.method == "GET":
                if self.patched and self.get_status_after_patch != 200:
                    return httpx.Response(self.get_status_after_patch)
                pid = self.conversations[cid]
                return httpx.Response(200, json={
                    "conversation_id": cid, "title": "Synthetic", "update_time": 1750000000.0,
                    "conversation_template_id": pid, "gizmo_type": "snorlax" if pid else None,
                    "mapping": {"secret-body": {"message": {"content": {"parts": ["PRIVATE BODY"]}}}}})
            if request.method == "PATCH":
                self.patched = True
                if self.patch_raises:
                    raise self.patch_raises("boom")
                body = json.loads(request.content)
                assert set(body) == {"gizmo_id"}
                if self.patch_status == 200 and self.apply_patch:
                    self.conversations[cid] = body["gizmo_id"]
                return httpx.Response(self.patch_status, json={"success": self.patch_status == 200})
        if path.startswith("/backend-api/gizmos/"):
            pid = path.rsplit("/", 1)[1]
            if pid not in self.projects:
                return httpx.Response(404)
            if request.method == "GET":
                return httpx.Response(200, json={"gizmo": {"id": pid, "display": {"name": self.projects[pid]}}})
            if request.method == "PATCH":
                self.patched = True
                body = json.loads(request.content)
                if self.patch_status == 200 and self.apply_patch:
                    self.projects[pid] = body["display"]["name"]
                return httpx.Response(self.patch_status, json={})
        if path == "/backend-api/conversations":
            offset = int(request.url.params["offset"])
            limit = int(request.url.params["limit"])
            ids = sorted(self.conversations)
            items = [{"id": i, "title": "t", "conversation_template_id": self.conversations[i], "gizmo_type": None}
                     for i in ids[offset:offset + limit]]
            return httpx.Response(200, json={"items": items, "total": len(ids)})
        return httpx.Response(418)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


def web(backend: FakeBackend, *, enabled: bool = True, token: str | None = TOKEN, clock: FakeClock | None = None,
        **cfg) -> WebSessionProvider:
    clock = clock or FakeClock()
    c = WebAdapterCfg(enabled=enabled, base_url="https://chatgpt.test",
                      session_token=SecretStr(token) if token is not None else None, **cfg)
    return WebSessionProvider(c, transport=httpx.MockTransport(backend.handler), sleep=clock.sleep, clock=clock)


# --------------------------------------------------------------------------- web session provider


async def test_move_success_verifies_postcondition():
    b = FakeBackend()
    p = web(b)
    conv = await p.move_conversation(CID, P2, expected_project_id=P1)
    assert conv.project_id == P2 and conv.membership_known
    assert [r.method for r in b.requests] == ["GET", "PATCH", "GET"]
    assert json.loads(b.requests[1].content) == {"gizmo_id": P2}
    assert b.conversations[CID] == P2
    await p.aclose()


async def test_move_is_idempotent_when_already_there():
    b = FakeBackend(conversations={CID: P2})
    conv = await web(b).move_conversation(CID, P2, expected_project_id=P2)
    assert conv.project_id == P2 and [r.method for r in b.requests] == ["GET"]


async def test_stale_state_blocks_write():
    b = FakeBackend(conversations={CID: P2})
    with pytest.raises(StaleState) as ei:
        await web(b).move_conversation(CID, P1, expected_project_id=None)
    assert ei.value.expected is None and ei.value.actual == P2
    assert [r.method for r in b.requests] == ["GET"]


async def test_unknown_outcome_when_verify_mismatches():
    b = FakeBackend(apply_patch=False)
    with pytest.raises(UnknownOutcome, match="verification"):
        await web(b).move_conversation(CID, P2, expected_project_id=P1)


@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.ConnectError])
async def test_timeout_then_verify(exc):
    b = FakeBackend(patch_raises=exc)
    with pytest.raises(UnknownOutcome, match="uncertain"):
        await web(b).move_conversation(CID, P2, expected_project_id=P1)


async def test_server_error_but_change_applied_is_success():
    b = FakeBackend(patch_status=502)
    b.apply_patch = True

    def handler(request: httpx.Request) -> httpx.Response:
        resp = FakeBackend.handler(b, request)
        if request.method == "PATCH":
            b.conversations[CID] = P2  # the write landed despite the 502
        return resp

    c = WebAdapterCfg(enabled=True, base_url="https://chatgpt.test", session_token=SecretStr(TOKEN))
    clock = FakeClock()
    p = WebSessionProvider(c, transport=httpx.MockTransport(handler), sleep=clock.sleep, clock=clock)
    conv = await p.move_conversation(CID, P2, expected_project_id=P1)
    assert conv.project_id == P2


async def test_verify_read_failure_is_unknown_outcome():
    b = FakeBackend(get_status_after_patch=500)
    with pytest.raises(UnknownOutcome, match="verification read failed"):
        await web(b).move_conversation(CID, P2, expected_project_id=P1)


async def test_429_rate_limited():
    b = FakeBackend(status_override={"PATCH": 429}, retry_after="30")
    with pytest.raises(RateLimited) as ei:
        await web(b).move_conversation(CID, P2, expected_project_id=P1)
    assert ei.value.retry_after == 30.0


@pytest.mark.parametrize("status", [401, 403])
async def test_permission_denied(status):
    b = FakeBackend(status_override={"GET": status})
    with pytest.raises(PermissionDenied) as ei:
        await web(b).get_conversation(CID)
    assert TOKEN not in str(ei.value)


async def test_client_error_on_write_is_definite_failure():
    b = FakeBackend(patch_status=400)
    with pytest.raises(ProviderError) as ei:
        await web(b).move_conversation(CID, P2)
    assert not isinstance(ei.value, UnknownOutcome)


async def test_not_found():
    with pytest.raises(NotFound):
        await web(FakeBackend()).get_conversation("missing-id")


async def test_kill_switch_off_blocks_everything():
    b = FakeBackend()
    p = web(b, enabled=False)
    assert not p.is_enabled() and not any(p.capabilities.to_dict().values())
    with pytest.raises(CapabilityNotSupported, match="kill switch"):
        await p.move_conversation(CID, P2)
    with pytest.raises(CapabilityNotSupported):
        await p.get_conversation(CID)
    assert b.requests == []


async def test_enabled_without_token_is_disabled():
    p = web(FakeBackend(), token="  ")
    assert not p.is_enabled()
    with pytest.raises(CapabilityNotSupported, match="token"):
        await p.rename_project(P1, "x")


async def test_rate_limit_interval_and_budget():
    b = FakeBackend(conversations={CID: P1, "other-id": None})
    clock = FakeClock()
    p = web(b, clock=clock, min_interval_seconds=10.0, max_writes_per_run=2)
    await p.move_conversation(CID, P2)
    clock.now += 3
    await p.move_conversation("other-id", P2)
    assert clock.slept == [pytest.approx(7.0)]
    with pytest.raises(WriteLimitReached):
        await p.remove_from_project(CID)
    p.reset_run()
    clock.now += 100
    conv = await p.remove_from_project(CID, expected_project_id=P2)
    assert conv.project_id is None and b.conversations[CID] is None
    assert json.loads(b.requests[-2].content) == {"gizmo_id": None}


async def test_rename_project_flow():
    b = FakeBackend()
    p = web(b)
    proj = await p.rename_project(P1, "Personal Finance", expected_name="Finance")
    assert proj.name == "Personal Finance" and b.projects[P1] == "Personal Finance"
    with pytest.raises(StaleState):
        await p.rename_project(P1, "Other", expected_name="Finance")
    b.apply_patch = False
    with pytest.raises(UnknownOutcome):
        await p.rename_project(P1, "Again")


async def test_invalid_ids_rejected_before_any_request():
    b = FakeBackend()
    p = web(b)
    with pytest.raises(ProviderError):
        await p.move_conversation("../../admin", P2)
    with pytest.raises(ProviderError):
        await p.move_conversation(CID, "g-abc-custom-gpt")
    with pytest.raises(ProviderError):
        await p.rename_project(P1, "   ")
    assert b.requests == []


async def test_listing_is_never_complete():
    b = FakeBackend(conversations={f"c{i}": None for i in range(5)})
    p = web(b)
    page = await p.list_conversations(limit=2)
    assert [c.id for c in page.items] == ["c0", "c1"] and page.next_cursor == "2" and not page.complete
    page = await p.list_conversations(cursor="4", limit=2)
    assert len(page.items) == 1 and page.next_cursor is None and not page.complete


def test_token_never_in_repr_and_https_required():
    p = web(FakeBackend())
    assert TOKEN not in repr(p)
    with pytest.raises(ValueError):
        WebSessionProvider(WebAdapterCfg(enabled=True, base_url="http://chatgpt.test", session_token=SecretStr("x")))


async def test_verify_helpers_on_web_provider():
    p = web(FakeBackend())
    assert await p.verify_membership(CID, P1) is True
    assert await p.verify_membership(CID, P2) is False
    assert await p.verify_membership("nope", P1) is None
    assert await p.verify_project_name(P1, "Finance") is True


# --------------------------------------------------------------------------- export / manual providers


@pytest.fixture
def imported_db(db, tmp_path):
    import_export(db, make_fixture_export(tmp_path / "e.zip"), actor="test")
    return db


async def test_export_provider_reads_latest_snapshot(imported_db):
    p = ExportProvider(imported_db)
    caps = p.capabilities
    assert caps.read and caps.verify and caps.list_complete and not caps.move_conversation
    conv = await p.get_conversation(conversation_id("fin-rsu"))
    assert conv.project_id == PROJECT_IDS["finance"] and conv.membership_known and conv.content_hash
    legacy = await p.get_conversation(conversation_id("un-legacy"))
    assert legacy.project_id is None and not legacy.membership_known
    with pytest.raises(NotFound):
        await p.get_conversation("nope")

    seen, cursor, pages = [], None, 0
    while True:
        page = await p.list_conversations(cursor=cursor, limit=10)
        pages += 1
        seen += [c.id for c in page.items]
        if page.next_cursor is None:
            assert page.complete
            break
        assert not page.complete
        cursor = page.next_cursor
    assert len(seen) == len(set(seen)) == imported_db.scalar("SELECT COUNT(*) FROM conversations") and pages == 4

    projects = await p.list_projects()
    assert len(projects) == 6 and all(pr.name is None and not pr.name_known for pr in projects)
    with pytest.raises(CapabilityNotSupported, match="read-only"):
        await p.move_conversation(conversation_id("un-nozzle"), PROJECT_IDS["printing"])


async def test_manual_provider_refuses_writes_and_verifies_from_snapshot(imported_db):
    p = ManualProvider(imported_db)
    assert not p.is_enabled()
    for coro in (p.move_conversation("x", P1), p.remove_from_project("x"), p.rename_project(P1, "n")):
        with pytest.raises(CapabilityNotSupported, match="checklist"):
            await coro
    assert await p.verify_membership(conversation_id("orion-scanner"), PROJECT_IDS["orion"]) is True
    assert await p.verify_membership(conversation_id("un-nozzle"), PROJECT_IDS["printing"]) is False
    assert await p.verify_membership(conversation_id("un-legacy"), None) is None
    assert await p.verify_project_name(PROJECT_IDS["orion"], "Orion") is None  # name unknown


async def test_export_provider_without_snapshot_uses_table(seeded_db):
    p = ExportProvider(seeded_db)
    assert not p.capabilities.list_complete
    page = await p.list_conversations(limit=100)
    assert len(page.items) == 14 and not page.complete
    conv = await p.get_conversation("c-fin-1")
    assert conv.project_id == "g-p-fin00000000000000000000000000001"
    assert await p.verify_project_name("g-p-fin00000000000000000000000000001", "Finance") is True
    create_snapshot(seeded_db, None, source="provider", is_complete=True)
    assert p.capabilities.list_complete


# --------------------------------------------------------------------------- factory + status report


def test_get_write_provider_and_report(settings, db):
    assert isinstance(get_write_provider(settings, db), ManualProvider)
    rep = capabilities_report(settings)
    assert rep["name"] == "manual" and rep["enabled"] is False and rep["kill_switch"] is True
    assert rep["capabilities"]["read"] is True and rep["capabilities"]["move_conversation"] is False
    assert "dry-run" in rep["reason"]

    settings.web_adapter.enabled = True
    rep = capabilities_report(settings)
    assert rep["name"] == "manual" and rep["kill_switch"] is False and "token" in rep["reason"]
    assert isinstance(get_write_provider(settings, db), ManualProvider)

    settings.web_adapter.session_token = SecretStr(TOKEN)
    settings.web_adapter.base_url = "https://chatgpt.test"
    rep = capabilities_report(settings)
    assert rep["name"] == "web_session" and rep["enabled"] is True and rep["capabilities"]["move_conversation"]
    assert "UNVERIFIED" in rep["reason"] and "dry_run" in rep["reason"]
    assert TOKEN not in json.dumps(rep)
    assert isinstance(get_write_provider(settings, db), WebSessionProvider)


def test_manual_provider_lazy_db_from_settings(tmp_path):
    s = Settings(data_dir=tmp_path / "d")
    p = get_write_provider(s)
    assert isinstance(p, ManualProvider) and p.capabilities.read
