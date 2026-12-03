"""Live sync orchestration, importer rules, verification, API, CLI and scheduler gating (mock ChatGPT only)."""

from __future__ import annotations

import functools
import json
import logging
import threading

import httpx
import pytest
from chatgpt_fakes import (
    CANARIES,
    COOKIE_VALUE,
    EMAIL,
    TOKEN,
    WALL,
    FakeChatGPT,
    FakeClock,
    env_with,
)
from fastapi.testclient import TestClient
from fixtures.make_fixture_export import (
    PROJECT_IDS,
    PROJECT_NAMES,
    expected_membership,
    make_fixture_export,
)
from organizer import services
from organizer.api.app import create_app
from organizer.cli import app as cli_app
from organizer.discovery import chatgpt_sync
from organizer.discovery.snapshots import (
    SnapshotRow,
    create_snapshot,
    membership_in_snapshot,
    snapshot_rows,
)
from organizer.discovery.sync import run_sync
from organizer.execution.executor import verify_against_snapshot
from organizer.integrations.export_importer import import_export
from organizer.storage.db import Database, dumps, new_id, utcnow
from organizer.storage.repo import insert_simple_conversation, upsert_project
from typer.testing import CliRunner

H = {"X-Requested-With": "organizer"}
FIN, PRT, ORION, HOME, RENO, FIT = (PROJECT_IDS[k] for k in ("finance", "printing", "orion", "home", "renovation",
                                                             "fitness"))


@pytest.fixture
def live(settings):
    settings.live_sync.enabled = True
    return settings


def kwargs(fake: FakeChatGPT, env=None) -> dict:
    clock = FakeClock()
    return {"transport": fake.transport(), "env": env if env is not None else env_with(), "clock": clock,
            "sleep": clock.sleep, "wall": lambda: WALL}


def run(db, settings, fake, *, env=None, unattended=False):
    return chatgpt_sync.run_live_sync(db, settings, actor="test", unattended=unattended, **kwargs(fake, env))


def dump_db(db: Database) -> str:
    tables = [r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return json.dumps({t: [dict(r) for r in db.query(f"SELECT * FROM {t}")] for t in tables},
                      ensure_ascii=False, default=str)


def no_canary(text: str) -> bool:
    return not any(c in text for c in CANARIES)


def project_members(fake: FakeChatGPT, pid: str) -> list[str]:
    return sorted(c for c in fake.convs if fake.project_of(c) == pid)


# --------------------------------------------------------------------------- one run


def test_first_sync_imports_the_inventory(db, live):
    fake = FakeChatGPT()
    res = run(db, live, fake)
    s = res["summary"]
    assert s["status"] == "succeeded" and s["issue"] is None and s["inventory_complete"] is False
    assert s["conversations_seen"] == s["details_fetched"] == s["conversations_imported"] == len(fake.convs) == 38
    assert s["projects_seen"] == 6 and s["requests"] == len(fake.requests)
    assert fake.non_get == 0 and {r.method for r in fake.requests} == {"GET"}
    imp = db.one("SELECT * FROM imports WHERE id = ?", (s["import_id"],))
    assert imp["source_name"] == "ChatGPT live sync" and imp["source_sha256"].startswith("live:")
    assert imp["status"] == "succeeded"
    snap = db.one("SELECT * FROM snapshots WHERE id = ?", (s["snapshot_id"],))
    assert snap["source"] == "provider" and snap["is_complete"] == 0
    for cid, pid in expected_membership().items():
        row = db.one("SELECT current_project_id, membership_known, membership_source FROM conversations "
                     "WHERE id = ?", (cid,))
        if "conversation_template_id" not in fake.convs[cid]:
            # the detail states nothing and the listing's null is no evidence: unknown stays unknown
            assert row["current_project_id"] is None and row["membership_known"] == 0, cid
            continue
        assert row["current_project_id"] == pid and row["membership_known"] == 1, cid
        assert row["membership_source"] == "provider"
    names = {r["id"]: r for r in db.query("SELECT * FROM projects")}
    assert names[FIN]["current_name"] == PROJECT_NAMES["finance"] and names[FIN]["name_known"] == 1
    assert json.loads(names[FIN]["metadata"])["name_source"] == "provider"
    assert names[FIT]["name_known"] == 0  # the empty, unnamed project from the sidebar is in the inventory
    archived = [c for c, v in fake.convs.items() if v["is_archived"]]
    assert {r["id"] for r in db.query("SELECT id FROM conversations WHERE is_archived = 1")} == set(archived)
    assert chatgpt_sync.load_state(db)["last_run"] == s
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == 0


def test_second_sync_skips_unchanged_bodies(db, live):
    fake = FakeChatGPT()
    run(db, live, fake)
    fake.requests.clear()
    s = run(db, live, fake)["summary"]
    unversioned = sum(1 for c in fake.convs.values() if c.get("update_time") is None)
    assert fake.count("get_conversation") == unversioned  # only rows without comparable version evidence
    stats = json.loads(db.scalar("SELECT stats FROM imports WHERE id = ?", (s["import_id"],)))
    assert stats["conversations_unchanged"] == 38 and stats["conversations_new"] == 0
    assert s["status"] == "succeeded" and s["details_fetched"] == unversioned


def test_unversioned_rows_are_revisited_oldest_checked_first(db, live):
    fake = FakeChatGPT()
    for c in list(fake.convs.values())[:3]:
        c["update_time"] = None
    run(db, live, fake)
    with db.tx() as c:
        c.execute("UPDATE conversations SET metadata = json_set(metadata, '$.live.checked_at', '2000-01-01T00:00:00Z') "
                  "WHERE id = ?", (list(fake.convs)[2],))
    fake.requests.clear()
    run(db, live, fake)
    fetched = [r.url.path.rsplit("/", 1)[1] for r in fake.requests if "/backend-api/conversation/" in r.url.path]
    assert fetched[0] == list(fake.convs)[2]


def test_membership_only_change_without_refetch(db, live):
    fake = FakeChatGPT()
    run(db, live, fake)
    cid = project_members(fake, FIN)[0]
    fake.move(cid, PRT)  # update_time unchanged
    fake.requests.clear()
    s = run(db, live, fake)["summary"]
    assert not any(r.url.path.endswith(cid) for r in fake.requests if "/conversation/" in r.url.path)
    row = db.one("SELECT current_project_id, membership_source FROM conversations WHERE id = ?", (cid,))
    assert row["current_project_id"] == PRT and row["membership_source"] == "provider"
    stats = json.loads(db.scalar("SELECT stats FROM imports WHERE id = ?", (s["import_id"],)))
    assert stats["membership_changed"] == 1 and stats["conversations_changed"] >= 1
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'conversation.membership_changed_in_source' "
                     "AND entity_id = ?", (cid,)) == 1
    assert snapshot_rows(db, s["snapshot_id"])[cid].observed is True


def test_project_only_and_archive_only_chats(db, live):
    fake = FakeChatGPT()
    hidden = project_members(fake, ORION)[0]
    fake.hide_from_main = {hidden}
    archived = next(c for c, v in fake.convs.items() if v["is_archived"])
    s = run(db, live, fake)["summary"]
    assert s["status"] == "succeeded"
    assert db.scalar("SELECT current_project_id FROM conversations WHERE id = ?", (hidden,)) == ORION
    assert db.scalar("SELECT is_archived FROM conversations WHERE id = ?", (archived,)) == 1


def test_budget_exhausted_partial_run_carries_forward(db, live, tmp_path):
    import_export(db, make_fixture_export(tmp_path / "export.zip"), actor="test")
    fake = FakeChatGPT()
    last = max({fake.project_of(c) for c in fake.convs if (fake.project_of(c) or "").startswith("g-p-")})
    hidden = project_members(fake, last)
    fake.hide_from_main = set(hidden)
    before = {r["id"]: r["last_seen_at"] for r in db.query("SELECT id, last_seen_at FROM conversations")}
    live.live_sync.max_requests_per_run = 12
    res = run(db, live, fake)
    s = res["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == "budget_exhausted" and s["import_id"]
    assert s["requests"] <= 12
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == 0
    rows = snapshot_rows(db, s["snapshot_id"])
    assert len(rows) == 38  # nothing dropped from the latest snapshot
    for cid in hidden:
        assert rows[cid].observed is False and membership_in_snapshot(db, s["snapshot_id"], cid) == (True, last)
        assert db.scalar("SELECT last_seen_at FROM conversations WHERE id = ?", (cid,)) == before[cid]
    stats = res["import"]["stats"]
    assert stats["conversations_carried"] == len(hidden) and stats["missing_marked"] is False
    assert any("listing pages alone" in w for w in res["import"]["warnings"])


def test_detail_disappearance_is_only_a_warning(db, live):
    fake = FakeChatGPT()
    gone = list(fake.convs)[5]
    fake.detail_missing = {gone}
    res = run(db, live, fake)
    assert res["summary"]["status"] == "partial" and res["summary"]["issue"]["code"] == "coverage_unverified"
    assert db.one("SELECT 1 FROM conversations WHERE id = ?", (gone,)) is None
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 37
    assert any("could not be read" in w for w in res["import"]["warnings"])


def test_concurrent_export_rejects_the_stale_baseline(db, live, tmp_path):
    """An export that lands while the run lists (before the import lock) makes it busy before any detail."""
    zip_path = make_fixture_export(tmp_path / "export.zip")
    fake = FakeChatGPT()
    done: dict = {}

    def hook(op, _req):
        if op == "list_projects" and not done:
            done["import"] = import_export(db, zip_path, actor="test")

    fake.on_request = hook
    s = run(db, live, fake)["summary"]
    assert done and s["status"] == "busy" and s["issue"]["code"] == "busy" and s["import_id"] is None
    assert fake.count("get_conversation") == 0 and s["conversations_seen"] == 38
    assert db.scalar("SELECT COUNT(*) FROM imports WHERE source_sha256 LIKE 'live:%'") == 0
    assert db.scalar("SELECT source FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1") == "export"
    assert "current_run" not in chatgpt_sync.load_state(db)


def test_export_from_another_thread_during_details_is_refused(db, live, tmp_path):
    """The run holds the import lock through its details: another thread's export gets ImportBusy."""
    from organizer.integrations.export_importer import ImportBusy

    zip_path = make_fixture_export(tmp_path / "export.zip")
    fake = FakeChatGPT()
    seen: dict = {}

    def other():
        try:
            import_export(db, zip_path, actor="test")
        except ImportBusy as e:
            seen["busy"] = e

    def hook(op, _req):
        if op == "get_conversation" and not seen:
            t = threading.Thread(target=other)
            t.start()
            t.join(10)
            seen.setdefault("done", True)

    fake.on_request = hook
    s = run(db, live, fake)["summary"]
    assert "busy" in seen and s["status"] == "succeeded" and s["conversations_imported"] == 38
    assert db.scalar("SELECT COUNT(*) FROM imports WHERE source_sha256 NOT LIKE 'live:%'") == 0
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == 1


JSON_CT = {"content-type": "application/json"}


def _fetched_details(fake: FakeChatGPT) -> list[str]:
    return [r.url.path.rsplit("/", 1)[1] for r in fake.requests if "/backend-api/conversation/" in r.url.path]


def test_null_list_membership_never_shrinks_on_a_partial_run(db, live):
    fake = FakeChatGPT()
    run(db, live, fake)
    cid = project_members(fake, FIN)[0]
    to_none, to_fin = _plan_item(db, cid, None), _plan_item(db, cid, FIN)
    fake.list_membership_null = True  # the listing sends the key for every chat, as null
    fake.statuses["list_project_conversations"] = (404, JSON_CT, b"{}")  # no project listing this run
    fake.requests.clear()
    res = run(db, live, fake)
    assert res["summary"]["status"] == "partial" and cid not in _fetched_details(fake)
    row = db.one("SELECT current_project_id, membership_source FROM conversations WHERE id = ?", (cid,))
    assert row["current_project_id"] == FIN and row["membership_source"] == "provider"
    snap = snapshot_rows(db, res["summary"]["snapshot_id"])[cid]
    assert snap.project_id == FIN and snap.observed is False
    assert _status(db, to_none) == "marked_applied" and _status(db, to_fin) == "marked_applied"


def test_null_list_membership_backed_by_a_clean_project_scan_is_a_move(db, live):
    fake = FakeChatGPT(list_membership_null=True)
    run(db, live, fake)
    cid = project_members(fake, FIN)[0]
    assert db.scalar("SELECT current_project_id FROM conversations WHERE id = ?", (cid,)) == FIN
    item = _plan_item(db, cid, None)
    fake.move(cid, None)  # out of the project, update_time unchanged
    fake.requests.clear()
    res = run(db, live, fake)
    assert cid not in _fetched_details(fake)
    assert db.scalar("SELECT current_project_id FROM conversations WHERE id = ?", (cid,)) is None
    snap = snapshot_rows(db, res["summary"]["snapshot_id"])[cid]
    assert snap.project_id is None and snap.membership_known and snap.observed is True
    assert _status(db, item) == "verified"


def test_null_list_membership_alone_is_no_statement(db, live):
    fake = FakeChatGPT(list_membership_null=True)
    run(db, live, fake)
    for pid in (FIN, PRT, ORION):
        for cid in project_members(fake, pid):
            assert db.scalar("SELECT current_project_id FROM conversations WHERE id = ?", (cid,)) == pid
    plain = next(c for c, v in fake.convs.items() if v.get("update_time") is not None
                 and "conversation_template_id" in v and v["conversation_template_id"] is None)
    fake.requests.clear()
    res = run(db, live, fake)
    assert plain not in _fetched_details(fake)
    row = snapshot_rows(db, res["summary"]["snapshot_id"])[plain]
    assert row.project_id is None and row.observed is False  # repeated, not freshly observed


@pytest.mark.parametrize("kind", ["403", "odd_shape", "echo"])
def test_one_bad_conversation_is_skipped_and_retried_last(db, live, kind):
    fake = FakeChatGPT()
    bad = sorted(fake.convs)[7]
    body = dict(fake.convs[bad])
    if kind == "403":
        fake.detail_override[bad] = (403, JSON_CT, b'{"detail": "forbidden"}')
    elif kind == "odd_shape":
        body["mapping"] = {**body["mapping"], "x": None}
        fake.detail_override[bad] = (200, JSON_CT, json.dumps(body).encode())
    else:
        body["note"] = f"I pasted my token here: {TOKEN}"
        fake.detail_override[bad] = (200, JSON_CT, json.dumps(body).encode())
    code = "credential_echo" if kind == "echo" else "coverage_unverified"
    for i in range(2):
        fake.requests.clear()
        s = run(db, live, fake)["summary"]
        assert s["status"] == "partial" and s["issue"]["code"] == code and s["import_id"], s
        assert not chatgpt_sync.load_state(db).get("paused")
        fetched = _fetched_details(fake)
        assert bad in fetched[:-1] if i == 0 else fetched[-1] == bad  # after its failure: last
    assert len(fetched) > 1  # the second run had other details to fetch first
    assert db.one("SELECT 1 FROM conversations WHERE id = ?", (bad,)) is None
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 37
    assert run(db, live, fake, unattended=True)["skipped"] is None  # scheduled runs are not paused
    if kind == "echo":
        assert no_canary(dump_db(db))


def test_systematic_detail_failures_still_stop_the_run(db, live):
    fake = FakeChatGPT(statuses={"get_conversation": (403, JSON_CT, b'{"detail": "forbidden"}')})
    s = run(db, live, fake)["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "permission_denied"
    assert s["issue"]["operation"] == "get_conversation" and fake.count("get_conversation") == 5
    assert db.scalar("SELECT COUNT(*) FROM imports") == 0 and chatgpt_sync.load_state(db)["paused"] is True


def test_project_echoing_the_credential_is_skipped(db, live):
    fake = FakeChatGPT()
    fake.instructions = {HOME: f"use {TOKEN} for the API"}
    res = run(db, live, fake)
    s = res["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == "credential_echo"
    assert db.scalar("SELECT name_known FROM projects WHERE id = ?", (HOME,)) == 0  # its metadata is not stored
    assert db.scalar("SELECT current_name FROM projects WHERE id = ?", (FIN,)) == PROJECT_NAMES["finance"]
    for cid in project_members(fake, HOME):  # its conversations are still listed through the project listing
        assert db.scalar("SELECT current_project_id FROM conversations WHERE id = ?", (cid,)) == HOME
    assert no_canary(dump_db(db))


@pytest.mark.parametrize("response", [(403, JSON_CT, b'{"detail": "forbidden"}'), (200, JSON_CT, b"[]")])
def test_one_bad_project_listing_is_skipped_and_scanned_last(db, live, response):
    fake = FakeChatGPT()
    fake.project_override[ORION] = response
    res = run(db, live, fake)
    s = res["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == "coverage_unverified" and s["import_id"]
    assert any("could not be read" in w for w in res["import"]["warnings"])
    for cid in project_members(fake, FIN):
        assert db.scalar("SELECT current_project_id FROM conversations WHERE id = ?", (cid,)) == FIN
    fake.requests.clear()
    run(db, live, fake)
    order = list(dict.fromkeys(r.url.path.split("/")[3] for r in fake.requests
                               if r.url.path.startswith("/backend-api/gizmos/g-p-")))
    assert order[-1] == ORION and len(order) > 1


def test_detail_404_is_revisited_last(db, live):
    fake = FakeChatGPT()
    gone = sorted(fake.convs)[3]
    fake.detail_missing = {gone}
    run(db, live, fake)
    fake.requests.clear()
    run(db, live, fake)
    fetched = _fetched_details(fake)
    assert fetched[-1] == gone and len(fetched) > 1


def test_session_exchange_failure_in_a_sync_names_the_exchange(db, live):
    fake = FakeChatGPT(statuses={"session_exchange": (404, JSON_CT, b"{}")})
    s = run(db, live, fake, env=env_with(token=None, cookie=COOKIE_VALUE))["summary"]
    assert s["status"] == "failed" and s["requests"] == 1
    assert s["issue"] == {"code": "upstream_changed", "operation": "session_exchange", "http_status": 404}
    assert fake.ops() == ["session_exchange"]


def test_unobserved_conversations_are_not_reported_missing(db, live):
    fake = FakeChatGPT()
    run(db, live, fake)
    plain = next(c for c, v in fake.convs.items() if not v.get("conversation_template_id") and not v["is_archived"])
    fake.hide_from_main = {plain}
    stats = run(db, live, fake)["import"]["stats"]
    assert stats["conversations_missing"] == 0 and stats["conversations_unobserved"] == 1
    assert stats["missing_marked"] is False


def test_listing_and_detail_disagreement_prefers_the_listing(db, live):
    fake = FakeChatGPT(list_membership=False)
    cid = project_members(fake, FIN)[0]
    fake.listing_project[cid] = PRT  # project listings say PRT, the detail says FIN
    res = run(db, live, fake)
    assert db.scalar("SELECT current_project_id FROM conversations WHERE id = ?", (cid,)) == PRT
    assert snapshot_rows(db, res["summary"]["snapshot_id"])[cid].observed is False
    assert res["summary"]["issue"]["code"] == "coverage_unverified"


# --------------------------------------------------------------------------- project metadata precedence


def test_project_name_and_instruction_precedence(db, live):
    from organizer.integrations.export_importer import apply_project_metadata

    for pid in (FIN, ORION, HOME):
        upsert_project(db, pid, None)
    services.update_project(db, FIN, services.ProjectUpdate(name="My Money", instructions="mine"), actor="user:t")
    services.update_project(db, ORION, services.ProjectUpdate(name="  orion "), actor="user:t")
    apply_project_metadata(db, [{"url": f"https://chatgpt.com/g/{RENO}-apartment-renovation/project"}], actor="t")
    legacy = "g-p-" + "c" * 32
    upsert_project(db, legacy, "Legacy Name")  # known name, provenance unknown: treated as the user's
    fake = FakeChatGPT()
    fake.names[legacy] = "Provider Legacy"
    fake.names[RENO] = "Renovation 2026"
    fake.instructions = {FIN: "provider instructions", PRT: "print stuff"}
    run(db, live, fake)

    def proj(pid):
        return db.one("SELECT * FROM projects WHERE id = ?", (pid,))

    def aliases(pid):
        return {(r["alias"], r["source"]) for r in db.query("SELECT alias, source FROM project_aliases "
                                                             "WHERE project_id = ?", (pid,))}

    assert proj(FIN)["current_name"] == "My Money" and proj(FIN)["instructions"] == "mine"
    assert (PROJECT_NAMES["finance"], "provider") in aliases(FIN)
    assert proj(ORION)["current_name"] == "orion" and not any(s == "provider" for _, s in aliases(ORION))
    assert proj(HOME)["current_name"] == PROJECT_NAMES["home"] and proj(HOME)["name_known"] == 1
    assert proj(RENO)["current_name"] == "Renovation 2026" and aliases(RENO) == set()
    assert proj(legacy)["current_name"] == "Legacy Name" and ("Provider Legacy", "provider") in aliases(legacy)
    assert proj(PRT)["instructions"] == "print stuff"
    # a later provider rename keeps the earlier provider name as an alias; omitted instructions never clear
    fake.names[PRT] = "Bambu Lab"
    fake.instructions = {}
    run(db, live, fake)
    assert proj(PRT)["current_name"] == "Bambu Lab" and (PROJECT_NAMES["printing"], "previous_name") in aliases(PRT)
    assert proj(PRT)["instructions"] == "print stuff"
    assert json.loads(proj(FIN)["metadata"])["name_source"] == "user"


def test_sidecar_same_value_edit_records_user_provenance(db):
    from organizer.integrations.export_importer import apply_project_metadata

    upsert_project(db, FIN, None)
    with db.tx() as c:
        c.execute("UPDATE projects SET current_name = 'Finance', name_known = 1, metadata = ? WHERE id = ?",
                  (dumps({"name_source": "provider"}), FIN))
    apply_project_metadata(db, [{"id": FIN, "name": "Finance", "instructions": "x"}], actor="t")
    meta = json.loads(db.scalar("SELECT metadata FROM projects WHERE id = ?", (FIN,)))
    assert meta["name_source"] == "user" and meta["instructions_source"] == "user"


# --------------------------------------------------------------------------- fresh-only verification


def _plan_item(db, entity, to, *, kind="move", status="marked_applied", marked_at="2026-01-01T00:00:00Z"):
    pid, iid = new_id("plan"), new_id("pi")
    with db.tx() as c:
        c.execute("INSERT INTO plans (id, created_at, mode, status) VALUES (?,?,?,?)", (pid, utcnow(), "dry_run",
                                                                                       "ready"))
        c.execute("INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, from_value, to_value, idempotency_key, "
                  "status, marked_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (iid, pid, 1, kind, entity, None, to, f"k-{iid}", status, marked_at))
    return iid


def _status(db, iid):
    return db.scalar("SELECT status FROM plan_items WHERE id = ?", (iid,))


def test_only_fresh_rows_verify_plan_items(db):
    upsert_project(db, FIN, "Finance")
    upsert_project(db, PRT, "Printing")
    h1 = insert_simple_conversation(db, "c1", "one", None, [("user", "a")])
    h2 = insert_simple_conversation(db, "c2", "two", None, [("user", "b")])
    snap = create_snapshot(db, None, source="provider", is_complete=False,
                           rows=[SnapshotRow("c1", h1, PRT, True, None, True),
                                 SnapshotRow("c2", h2, PRT, True, None, False)])
    i1, i2 = _plan_item(db, "c1", PRT), _plan_item(db, "c2", PRT)
    rep = verify_against_snapshot(db, snap)
    assert _status(db, i1) == "verified" and _status(db, i2) == "marked_applied" and rep["unknown"] == 1
    # an explicit fresh-id list and a mark newer than the evidence both leave items alone
    i3 = _plan_item(db, "c1", PRT)
    verify_against_snapshot(db, snap, conversation_ids={"c2"})
    assert _status(db, i3) == "marked_applied"
    verify_against_snapshot(db, snap, observed_at="2025-12-31T00:00:00Z")
    assert _status(db, i3) == "marked_applied"
    verify_against_snapshot(db, snap, observed_at="2026-01-02T00:00:00Z")
    assert _status(db, i3) == "verified"


def test_renames_compare_to_the_observed_provider_name(db):
    upsert_project(db, FIN, "Finance")
    services.update_project(db, FIN, services.ProjectUpdate(name="Money"), actor="user:t")  # local override
    snap = create_snapshot(db, None, source="provider", is_complete=False, rows=[])
    item = _plan_item(db, FIN, "Money", kind="rename")
    verify_against_snapshot(db, snap, provider_names={FIN: "Finance"})
    assert _status(db, item) == "marked_applied"
    verify_against_snapshot(db, snap, provider_names={})
    assert _status(db, item) == "marked_applied"
    verify_against_snapshot(db, snap, provider_names={FIN: "Money"})
    assert _status(db, item) == "verified"


def test_reconciliation_uses_fresh_rows_only(db):
    upsert_project(db, PRT, "Printing")
    h = insert_simple_conversation(db, "c1", "one", None, [("user", "a")])
    with db.tx() as c:
        c.execute("INSERT INTO operations (id, idempotency_key, operation_type, entity_id, adapter, previous_state, "
                  "new_state, status, created_at) VALUES ('op1', 'k-op1', 'move_conversation', 'c1', 'web', ?, ?, "
                  "'unknown', '2026-01-01T00:00:00Z')", (dumps({"project_id": None}), dumps({"project_id": PRT})))
    carried = create_snapshot(db, None, source="provider", is_complete=False,
                              rows=[SnapshotRow("c1", h, PRT, True, None, False)])
    assert verify_against_snapshot(db, carried)["reconciled"] == 0
    fresh = create_snapshot(db, None, source="provider", is_complete=False,
                            rows=[SnapshotRow("c1", h, PRT, True, None, True)])
    assert verify_against_snapshot(db, fresh, observed_at="2025-01-01T00:00:00Z")["reconciled"] == 0
    assert verify_against_snapshot(db, fresh)["reconciled"] == 1


def test_stale_export_never_reverifies_a_carried_provider_fact(db, live, tmp_path):
    fake = FakeChatGPT()
    run(db, live, fake)
    cid = project_members(fake, FIN)[0]
    with db.tx() as c:  # the stored copy is newer than the export below
        c.execute("UPDATE conversations SET updated_at = '2030-01-01T00:00:00Z' WHERE id = ?", (cid,))
    item = _plan_item(db, cid, FIN)
    res = import_export(db, make_fixture_export(tmp_path / "old.zip"), actor="test")
    row = snapshot_rows(db, res["snapshot_id"])[cid]
    assert row.project_id == FIN and row.membership_known and row.observed is False
    verify_against_snapshot(db, res["snapshot_id"])
    assert _status(db, item) == "marked_applied"


def test_export_rename_ignores_a_provider_name_older_than_the_mark(db, live, tmp_path):
    fake = FakeChatGPT()
    fake.names[PRT] = "Bambu Lab"
    run(db, live, fake)  # the provider name is observed now
    late = _plan_item(db, PRT, "Bambu Lab", kind="rename", marked_at="2099-01-01T00:00:00Z")
    early = _plan_item(db, PRT, "Bambu Lab", kind="rename", marked_at="2000-01-01T00:00:00Z")
    res = import_export(db, make_fixture_export(tmp_path / "export.zip"), actor="test")
    verify_against_snapshot(db, res["snapshot_id"])  # an export caller: no provider names passed
    assert _status(db, late) == "marked_applied" and _status(db, early) == "verified"


def test_live_run_verifies_with_fresh_membership_only(db, live):
    fake = FakeChatGPT()
    run(db, live, fake)
    moved, conflicted = project_members(fake, FIN)[:2]
    fake.move(moved, PRT)
    fake.list_membership = False
    fake.listing_project[conflicted] = PRT
    fake.convs[conflicted]["conversation_template_id"] = HOME  # detail says HOME, listings say PRT
    fake.convs[conflicted]["update_time"] += 100  # changed, so its detail is fetched again
    i_moved, i_conf = _plan_item(db, moved, PRT), _plan_item(db, conflicted, PRT)
    res = run(db, live, fake)
    assert _status(db, i_moved) == "verified" and _status(db, i_conf) == "marked_applied"
    assert res["verification"]["verified"] == 1


# --------------------------------------------------------------------------- failures, pause, cooldown


def test_auth_failure_pauses_unattended_runs(db, live):
    bad = FakeChatGPT(accept=set())
    s = run(db, live, bad)["summary"]
    assert s["status"] == "failed" and s["issue"] == {"code": "token_expired", "operation": "list_conversations",
                                                      "http_status": 401}
    assert s["requests"] == 1 and db.scalar("SELECT COUNT(*) FROM imports") == 0
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == 0 and chatgpt_sync.load_state(db)["paused"] is True
    good = FakeChatGPT()
    out = run_sync(db, live, actor="scheduler", min_file_age=0, live_kwargs=kwargs(good))
    assert out["live_sync"] == {"skipped": "paused"} and good.requests == []
    assert run(db, live, good)["summary"]["status"] == "succeeded"  # an explicit run is the operator's action
    assert chatgpt_sync.load_state(db)["paused"] is False


@pytest.mark.parametrize(("statuses", "code", "pauses"), [
    ({"list_conversations": (403, {"cf-mitigated": "challenge"}, b"")}, "blocked_cloudflare", True),
    ({"list_conversations": (403, {}, b"{}")}, "permission_denied", True),
    ({"list_projects": (200, {"content-type": "application/json"}, b"[]")}, "upstream_changed", True),
    ({"get_conversation": (503, {}, b"")}, "upstream_error", False),
])
def test_hard_failures_publish_nothing(db, live, statuses, code, pauses):
    s = run(db, live, FakeChatGPT(statuses=statuses))["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == code
    assert db.scalar("SELECT COUNT(*) FROM imports") == 0 and db.scalar("SELECT COUNT(*) FROM conversations") == 0
    assert bool(chatgpt_sync.load_state(db).get("paused")) is pauses


def test_rate_limit_cooldown_persists_across_runs(db, live):
    """A Retry-After longer than the inline cap stops at once; the cooldown is at least 15 minutes."""
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "600"}, b"{}")})
    s = run(db, live, fake)["summary"]
    assert s["issue"]["code"] == "rate_limited" and fake.count("list_conversations") == 1
    assert chatgpt_sync.load_state(db)["retry_at"] == chatgpt_sync._iso(WALL + 900)
    fake.requests.clear()
    assert run(db, live, fake, unattended=True)["skipped"] == "rate_limited" and fake.requests == []
    retry_at, left = chatgpt_sync.cooldown(db, now=WALL)
    assert retry_at and left == 900


def test_longer_server_cooldown_is_respected(db, live):
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "3600"}, b"{}")})
    run(db, live, fake)
    assert chatgpt_sync.load_state(db)["retry_at"] == chatgpt_sync._iso(WALL + 3600)


def test_missing_credentials_and_busy(db, live):
    s = run(db, live, FakeChatGPT(), env={})["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "not_configured"
    with chatgpt_sync.outbound_lock(live):
        s = run(db, live, FakeChatGPT())["summary"]
    assert s["status"] == "busy" and s["issue"]["code"] == "busy"


def test_sync_state_read_modify_write_is_atomic(db, live, monkeypatch):
    """A concurrent state write (another thread's run) during a read-modify-write must not be lost."""
    real_loads = chatgpt_sync.loads
    done: dict = {}

    def other_writer():
        chatgpt_sync.record_run(db, chatgpt_sync.summary(utcnow(), "failed", issue={"code": "rate_limited",
                                                                                   "operation": None,
                                                                                   "http_status": 429}),
                                actor="other", retry_at=WALL + 600)

    def loads_with_race(raw, default=None):
        out = real_loads(raw, default)
        if not done:
            done["thread"] = t = threading.Thread(target=other_writer)
            t.start()
            t.join(0.5)  # finishes at once without a lock; blocks behind one with it
        return out

    chatgpt_sync.record_run(db, chatgpt_sync.summary(utcnow(), "succeeded"), actor="seed")
    monkeypatch.setattr(chatgpt_sync, "loads", loads_with_race)
    chatgpt_sync.record_run(db, chatgpt_sync.summary(utcnow(), "failed", issue={"code": "token_expired",
                                                                               "operation": None,
                                                                               "http_status": 401}),
                            actor="test", pause_code="token_expired")
    done["thread"].join(10)
    state = chatgpt_sync.load_state(db)
    assert state.get("paused") is True and state.get("retry_at") == chatgpt_sync._iso(WALL + 600)


def test_secrets_and_email_never_persist_or_log(db, live, caplog):
    caplog.set_level(logging.DEBUG)
    cookie_env = env_with(token=None, cookie=COOKIE_VALUE)
    assert run(db, live, FakeChatGPT(set_cookies=True), env=cookie_env)["summary"]["status"] == "succeeded"
    run(db, live, FakeChatGPT(accept=set()))
    run(db, live, FakeChatGPT(echo_token=True))
    run(db, live, FakeChatGPT(statuses={"list_conversations": (429, {}, b"")}))
    with db.tx() as c:
        c.execute("DELETE FROM sync_state WHERE id = ?", (chatgpt_sync.STATE_ID,))
    clock = FakeClock()
    chatgpt_sync.run_probe(db, live, "session_context", actor="test", transport=FakeChatGPT().transport(),
                           env=cookie_env, clock=clock, sleep=clock.sleep, wall=lambda: WALL)
    everything = dump_db(db) + caplog.text + json.dumps(services.get_status(db, live))
    assert no_canary(everything) and EMAIL not in everything


def test_offline_pipeline_after_live_ingest_writes_nothing_upstream(db, live):
    fake = FakeChatGPT()
    out = chatgpt_sync.run_live_ingest(db, live, actor="test", **kwargs(fake))
    assert out["live_sync"]["status"] == "succeeded" and out["pipeline"]["llm_mode"] == "heuristic"
    assert fake.non_get == 0 and db.scalar("SELECT COUNT(*) FROM operations") == 0
    assert db.scalar("SELECT COUNT(*) FROM plans") == 0  # plans stay an explicit action
    assert services.get_status(db, live)["write_adapter"]["enabled"] is False


def test_pipeline_failure_after_commit_is_reported(db, live, monkeypatch):
    from organizer import pipeline

    def boom(*_a, **_k):
        raise RuntimeError("stage exploded")

    monkeypatch.setattr(pipeline, "run_pipeline", boom)
    out = chatgpt_sync.run_live_ingest(db, live, actor="test", **kwargs(FakeChatGPT()))
    assert out["live_sync"]["status"] == "partial" and out["live_sync"]["issue"]["code"] == "pipeline_failed"
    assert out["live_sync"]["import_id"] and chatgpt_sync.load_state(db)["last_run"]["issue"]["code"] == \
        "pipeline_failed"


# --------------------------------------------------------------------------- run_sync / scheduler gating


def test_run_sync_runs_the_live_step_only_when_enabled(db, settings, monkeypatch):
    from organizer import pipeline

    monkeypatch.setattr(pipeline, "run_pipeline", lambda *a, **k: {"stages": {}})
    fake = FakeChatGPT()
    out = run_sync(db, settings, actor="scheduler", min_file_age=0, live_kwargs=kwargs(fake))
    assert out["live_sync"] is None and fake.requests == []
    settings.live_sync.enabled = True
    out = run_sync(db, settings, actor="scheduler", min_file_age=0, live_kwargs=kwargs(fake))
    assert out["live_sync"]["status"] == "succeeded" and out["pipeline"] == {"stages": {}}
    stored = json.loads(db.scalar("SELECT details FROM sync_state WHERE id = 'incremental'"))
    assert stored["live_sync"]["status"] == "succeeded"


# --------------------------------------------------------------------------- HTTP API


@pytest.fixture
def api(settings, monkeypatch):
    monkeypatch.delenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("ORGANIZER_CHATGPT_SESSION_COOKIE", raising=False)
    with TestClient(create_app(settings)) as c:
        yield c


def _patch_transport(monkeypatch, fake):
    clock = FakeClock()
    kw = {"transport": fake.transport(), "clock": clock, "sleep": clock.sleep, "wall": lambda: WALL}
    monkeypatch.setattr(chatgpt_sync, "run_probe", functools.partial(chatgpt_sync.run_probe, **kw))
    monkeypatch.setattr(chatgpt_sync, "run_live_sync", functools.partial(chatgpt_sync.run_live_sync, **kw))


def test_api_status_contract(api, monkeypatch):
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    r = api.get("/api/chatgpt/status")
    assert r.status_code == 200
    st = r.json()
    assert set(st) == {"enabled", "configured", "auth_mode", "probe_modes", "last_run", "retry_at", "last_probe",
                       "paused", "running", "classification_revision", "next_run", "backlog"}
    assert st["running"] is None and st["classification_revision"] is None
    assert st["next_run"] is None and st["backlog"] is None
    assert st["enabled"] is False and st["configured"] is True and st["auth_mode"] == "bearer_only"
    assert st["probe_modes"] == ["bearer_only"] and st["last_run"] is None and st["retry_at"] is None
    assert st["last_probe"] == {"bearer_only": None, "session_context": None}
    full = api.get("/api/status").json()
    assert full["live_sync"] == st
    assert no_canary(r.text + json.dumps(full) + api.get("/api/settings").text)


def test_api_refusals(api, settings, monkeypatch):
    assert api.post("/api/chatgpt/sync", json={}).status_code == 403  # no CSRF header
    r = api.post("/api/chatgpt/sync", json={}, headers=H)
    assert r.status_code == 409 and "disabled" in r.json()["detail"]
    api.app.state.settings.live_sync.enabled = True
    r = api.post("/api/chatgpt/sync", json={}, headers=H)
    assert r.status_code == 409 and "credential" in r.json()["detail"]
    assert api.post("/api/chatgpt/probe", json={"auth_mode": "bearer_only"}, headers=H).status_code == 409
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    assert api.post("/api/chatgpt/probe", json={"auth_mode": "session_context"}, headers=H).status_code == 409
    assert api.post("/api/chatgpt/probe", json={"auth_mode": "nope"}, headers=H).status_code == 422
    assert api.post("/api/chatgpt/sync", json={"force": True}, headers=H).status_code == 422


def test_api_requires_login(tmp_path):
    from test_service_auth import auth_settings

    with TestClient(create_app(auth_settings(tmp_path))) as c:
        assert c.get("/api/chatgpt/status").status_code == 401
        assert c.post("/api/chatgpt/sync", json={}, headers=H).status_code == 401
        assert c.post("/api/chatgpt/probe", json={"auth_mode": "bearer_only"}, headers=H).status_code == 401


def test_api_probe_job_while_sync_is_disabled(api, monkeypatch):
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    _patch_transport(monkeypatch, FakeChatGPT())
    r = api.post("/api/chatgpt/probe", json={"auth_mode": "bearer_only"}, headers=H)
    assert r.status_code == 202
    job = api.app.state.runner.wait(r.json()["job_id"], timeout=30)
    assert job["kind"] == "chatgpt_probe" and job["status"] == "succeeded", job
    assert job["result"]["probe"]["auth_mode"] == "bearer_only" and len(job["result"]["probe"]["rows"]) == 6
    fetched = api.get(f"/api/jobs/{job['id']}").json()
    assert fetched["result"]["probe"]["rows"] == job["result"]["probe"]["rows"]
    assert api.get("/api/chatgpt/status").json()["last_probe"]["bearer_only"]["checked_at"]
    assert no_canary(json.dumps(fetched))


def test_api_sync_job_failure_is_a_result_not_a_login_error(api, monkeypatch):
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    api.app.state.settings.live_sync.enabled = True
    _patch_transport(monkeypatch, FakeChatGPT(accept=set()))
    r = api.post("/api/chatgpt/sync", json={}, headers=H)
    assert r.status_code == 202
    job = api.app.state.runner.wait(r.json()["job_id"], timeout=30)
    assert job["kind"] == "chatgpt_sync" and job["status"] == "succeeded" and job["error"] is None
    assert job["result"]["live_sync"]["issue"]["code"] == "token_expired"
    assert api.get("/api/auth/me").status_code == 200  # the Organizer session is untouched
    st = api.get("/api/chatgpt/status").json()
    assert st["last_run"]["status"] == "failed" and st["paused"] is True


def test_api_cooldown_answers_429_with_retry_after(api, monkeypatch):
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    api.app.state.settings.live_sync.enabled = True
    db = api.app.state.db
    chatgpt_sync.record_run(db, chatgpt_sync.summary(utcnow(), "failed", issue={"code": "rate_limited",
                                                                               "operation": None, "http_status": 429}),
                            actor="test", retry_at=WALL + 600)
    for path, body in (("/api/chatgpt/sync", {}), ("/api/chatgpt/probe", {"auth_mode": "bearer_only"})):
        r = api.post(path, json=body, headers=H)
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0 and r.json()["retry_at"]
    assert api.get("/api/chatgpt/status").json()["retry_at"] == chatgpt_sync._iso(WALL + 600)


def test_api_sync_jobs_are_deduplicated(api, monkeypatch):
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    api.app.state.settings.live_sync.enabled = True
    release = threading.Event()

    def slow(*_a, **_k):
        release.wait(10)
        return {"live_sync": None}

    monkeypatch.setattr(chatgpt_sync, "run_live_ingest", slow)
    a = api.post("/api/chatgpt/sync", json={}, headers=H).json()["job_id"]
    b = api.post("/api/chatgpt/sync", json={}, headers=H).json()["job_id"]
    release.set()
    assert a == b
    api.app.state.runner.wait(a, timeout=30)


def test_api_probe_jobs_are_deduplicated_per_auth_mode(api, monkeypatch):
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("ORGANIZER_CHATGPT_SESSION_COOKIE", COOKIE_VALUE)
    release = threading.Event()

    def slow(_db, _settings, mode, **_k):
        release.wait(10)
        return {"checked_at": utcnow(), "auth_mode": mode, "rows": [], "requests": 0}

    monkeypatch.setattr(chatgpt_sync, "run_probe", slow)
    post = functools.partial(api.post, "/api/chatgpt/probe", headers=H)
    a = post(json={"auth_mode": "bearer_only"}).json()["job_id"]
    b = post(json={"auth_mode": "session_context"}).json()["job_id"]
    c = post(json={"auth_mode": "bearer_only"}).json()["job_id"]
    release.set()
    assert a == c and a != b
    jobs = [api.app.state.runner.wait(j, timeout=30) for j in (a, b)]
    assert [j["result"]["probe"]["auth_mode"] for j in jobs] == ["bearer_only", "session_context"]


def test_job_errors_never_carry_credentials(api, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", TOKEN)
    api.app.state.settings.live_sync.enabled = True
    runner = api.app.state.runner

    def raising_transport(request):
        raise RuntimeError(f"odd failure with {request.headers.get('authorization')} for {EMAIL}")

    clock = FakeClock()
    kw = {"transport": httpx.MockTransport(raising_transport), "clock": clock, "sleep": clock.sleep,
          "wall": lambda: WALL}
    real_sync, real_probe = chatgpt_sync.run_live_sync, chatgpt_sync.run_probe
    monkeypatch.setattr(chatgpt_sync, "run_live_sync", functools.partial(real_sync, **kw))
    j1 = runner.wait(api.post("/api/chatgpt/sync", json={}, headers=H).json()["job_id"], timeout=30)
    assert j1["status"] == "succeeded" and j1["result"]["live_sync"]["issue"]["code"] == "transport_error"

    def crash(*_a, **_k):
        raise RuntimeError(f"crashed holding {TOKEN} of {EMAIL}")

    monkeypatch.setattr(chatgpt_sync, "crawl", crash)
    monkeypatch.setattr(chatgpt_sync, "probe", crash)
    monkeypatch.setattr(chatgpt_sync, "run_probe", functools.partial(real_probe, **kw))
    j2 = runner.wait(api.post("/api/chatgpt/sync", json={}, headers=H).json()["job_id"], timeout=30)
    with api.app.state.db.tx() as c:
        c.execute("DELETE FROM sync_state")  # no cooldown or pause from the runs above
    j3 = runner.wait(api.post("/api/chatgpt/probe", json={"auth_mode": "bearer_only"}, headers=H).json()["job_id"],
                     timeout=30)
    assert j2["status"] == "failed" and j3["status"] == "failed" and j2["error"] and j3["error"]
    fetched = [api.get(f"/api/jobs/{j['id']}").text for j in (j1, j2, j3)]
    everything = json.dumps([j1, j2, j3]) + "".join(fetched) + dump_db(api.app.state.db) + caplog.text
    assert no_canary(everything) and EMAIL not in everything


def test_no_mcp_trigger_tool():
    from test_service_mcp import EXPECTED_TOOLS

    assert not any("chatgpt" in t or "live" in t for t in EXPECTED_TOOLS)


# --------------------------------------------------------------------------- CLI


cli = CliRunner()


def _cli_args(tmp_path) -> list[str]:
    return ["--config", str(tmp_path / "missing.yaml"), "--data-dir", str(tmp_path / "data")]


def test_cli_probe_json_is_sanitized(tmp_path, monkeypatch):
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    _patch_transport(monkeypatch, FakeChatGPT())
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "chatgpt-probe", "--auth-mode", "bearer_only", "--json"])
    assert r.exit_code == 0, r.output
    report = json.loads(r.stdout)
    assert [row["ok"] for row in report["rows"]][1:] == [True] * 5 and no_canary(r.output)
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "chatgpt-probe", "--auth-mode", "bearer_only"])
    assert r.exit_code == 0 and "list_conversations" in r.stdout and no_canary(r.output)


def test_cli_probe_exit_codes(tmp_path, monkeypatch):
    monkeypatch.delenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("ORGANIZER_CHATGPT_SESSION_COOKIE", raising=False)
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "chatgpt-probe", "--auth-mode", "bearer_only"])
    assert r.exit_code == 1 and "no ChatGPT credential" in r.output
    assert cli.invoke(cli_app, [*_cli_args(tmp_path), "chatgpt-probe", "--auth-mode", "cookies"]).exit_code == 1
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    _patch_transport(monkeypatch, FakeChatGPT(accept=set()))
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "chatgpt-probe", "--auth-mode", "bearer_only", "--json"])
    assert r.exit_code == 3 and json.loads(r.stdout)["rows"][1]["reason"] == "token_expired"
    assert no_canary(r.output)


def test_cli_status_and_sync_include_live(tmp_path, monkeypatch):
    from organizer import pipeline

    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    monkeypatch.setenv("ORGANIZER_LIVE_SYNC_ENABLED", "true")
    monkeypatch.setattr(pipeline, "run_pipeline", lambda *a, **k: {"stages": {}})
    fake = FakeChatGPT()
    fake.convs = dict(list(fake.convs.items())[:3])
    fake.names = {}
    _patch_transport(monkeypatch, fake)
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "sync", "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["live_sync"]["status"] == "succeeded"
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "status"])
    assert r.exit_code == 0 and "live sync" in r.stdout and "last=succeeded" in r.stdout
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "sync"])
    assert r.exit_code == 0 and "Live sync" in r.stdout and no_canary(r.output)


def test_cli_sync_exits_3_when_the_live_step_failed(tmp_path, monkeypatch):
    from organizer import pipeline

    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("ORGANIZER_LIVE_SYNC_ENABLED", "true")
    monkeypatch.setattr(pipeline, "run_pipeline", lambda *a, **k: {"stages": {}})
    _patch_transport(monkeypatch, FakeChatGPT(accept=set()))
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "sync", "--json"])
    assert r.exit_code == 3, r.output
    assert json.loads(r.stdout)["live_sync"]["issue"]["code"] == "token_expired"
    r = cli.invoke(cli_app, [*_cli_args(tmp_path), "sync"])
    assert r.exit_code == 3 and "Live sync" in r.stdout and no_canary(r.output)
