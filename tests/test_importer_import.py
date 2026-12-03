"""import_export into SQLite: idempotency, change detection, missing_in_source, snapshots, audit, stats."""

from __future__ import annotations

import copy
import json

import pytest
from fixtures.make_fixture_export import (
    PROJECT_IDS,
    conversation_id,
    fixture_conversations,
    make_fixture_export,
    write_export_zip,
)
from importer_helpers import linear_conv, msg, write_json
from organizer.discovery.hashing import ROLE_WEIGHTS
from organizer.discovery.inventory import inventory_stats, project_conversation_counts
from organizer.discovery.reconcile import (
    compare_snapshots,
    membership_drift,
    reconcile_latest,
)
from organizer.discovery.snapshots import (
    latest_snapshot,
    membership_in_snapshot,
    snapshot_rows,
)
from organizer.integrations.export_importer import (
    ExportError,
    apply_project_metadata,
    import_export,
)

N = len(fixture_conversations())


@pytest.fixture
def export_zip(tmp_path):
    return make_fixture_export(tmp_path / "export.zip")


def conv_row(db, key):
    return db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id(key),))


def test_first_import(db, export_zip):
    progress: list[tuple[float, str]] = []
    res = import_export(db, export_zip, actor="test", progress=lambda f, m: progress.append((f, m)))
    s = res["stats"]
    assert s["conversations_new"] == N and s["conversations_changed"] == 0 and s["conversations_unchanged"] == 0
    assert s["projects_new"] == 6 and s["projects_total"] == 6 and s["export_complete"] is True
    assert res["missing_fields"]["current_node"] == 1
    assert progress[0][0] == 0.0 and progress[-1][0] == 1.0
    assert all(0.0 <= f <= 1.0 for f, _ in progress)

    imp = db.one("SELECT * FROM imports WHERE id = ?", (res["import_id"],))
    assert imp["status"] == "succeeded" and imp["snapshot_id"] == res["snapshot_id"]
    assert json.loads(imp["stats"])["conversations_new"] == N
    assert json.loads(imp["missing_fields"])["create_time"] == 1

    assert db.scalar("SELECT COUNT(*) FROM conversations") == N
    unnamed = db.query("SELECT * FROM projects")
    assert all(p["name_known"] == 0 and p["sharing_status"] == "unknown" for p in unnamed)

    row = conv_row(db, "fin-rsu")
    assert row["current_project_id"] == PROJECT_IDS["finance"] and row["membership_known"] == 1
    assert row["membership_source"] == "export" and row["message_count"] == 4 and row["user_message_count"] == 2
    assert row["content_hash"].startswith("sha256:") and row["analyzed_hash"] is None
    legacy = conv_row(db, "un-legacy")
    assert legacy["membership_known"] == 0 and legacy["membership_source"] == "unknown"
    assert conv_row(db, "fin-budget")["is_archived"] == 1
    assert json.loads(conv_row(db, "un-gpt")["metadata"])["custom_gpt_id"].startswith("g-")


def test_messages_stored_with_weights_and_branches(db, export_zip):
    import_export(db, export_zip, actor="test")
    cid = conversation_id("un-branches")
    rows = db.query("SELECT * FROM messages WHERE conversation_id = ? ORDER BY position", (cid,))
    active = [r for r in rows if r["on_active_branch"]]
    off = [r for r in rows if not r["on_active_branch"]]
    assert [r["position"] for r in active] == [0, 1, 2, 3] and len(off) == 3
    assert all(r["position"] is None for r in off)
    assert {r["role"]: r["weight"] for r in active} == {"user": ROLE_WEIGHTS["user"],
                                                        "assistant": ROLE_WEIGHTS["assistant"]}
    assert conv_row(db, "un-branches")["branch_count"] == 3


def test_reimport_same_file_is_idempotent(db, export_zip):
    r1 = import_export(db, export_zip, actor="test")
    before = {r["id"]: dict(r) for r in db.query("SELECT * FROM conversations")}
    msgs_before = db.query("SELECT * FROM messages ORDER BY conversation_id, id")
    r2 = import_export(db, export_zip, actor="test")
    s = r2["stats"]
    assert s["conversations_unchanged"] == N
    assert s["conversations_new"] == s["conversations_changed"] == s["conversations_missing"] == 0
    assert s["projects_new"] == 0 and s["messages_imported"] == 0
    after = {r["id"]: dict(r) for r in db.query("SELECT * FROM conversations")}
    for cid, row in after.items():
        diff = {k for k in row if row[k] != before[cid][k]}
        assert diff <= {"last_seen_at"}
    assert [tuple(r) for r in db.query("SELECT * FROM messages ORDER BY conversation_id, id")] == \
        [tuple(r) for r in msgs_before]
    assert r1["snapshot_id"] != r2["snapshot_id"]
    a, b = (db.one("SELECT checksum FROM snapshots WHERE id = ?", (r["snapshot_id"],))[0] for r in (r1, r2))
    assert a == b


def test_changed_conversation_detected(db, tmp_path):
    convs = fixture_conversations()
    import_export(db, write_export_zip(tmp_path / "a.zip", convs), actor="test")
    cid = conversation_id("fin-rsu")
    db.execute("UPDATE conversations SET analyzed_hash = content_hash WHERE id = ?", (cid,))
    old_hash = conv_row(db, "fin-rsu")["content_hash"]

    convs2 = copy.deepcopy(convs)
    target = next(c for c in convs2 if c["conversation_id"] == cid)
    leaf = target["mapping"][target["current_node"]]
    new_id = "new-node-1"
    target["mapping"][new_id] = {"id": new_id, "parent": target["current_node"], "children": [],
                                 "message": {"id": new_id, **msg("user", "And what about ESPP discounts?")}}
    leaf["children"].append(new_id)
    target["current_node"] = new_id
    res = import_export(db, write_export_zip(tmp_path / "b.zip", convs2), actor="test")
    assert res["stats"]["conversations_changed"] == 1 and res["stats"]["conversations_unchanged"] == N - 1
    row = conv_row(db, "fin-rsu")
    assert row["content_hash"] != old_hash and row["analyzed_hash"] == old_hash  # incremental stages pick it up
    assert row["message_count"] == 5
    texts = [r["text"] for r in db.query("SELECT text FROM messages WHERE conversation_id = ? ORDER BY position",
                                         (cid,))]
    assert texts[-1] == "And what about ESPP discounts?"


def test_membership_change_in_source_is_audited(db, tmp_path):
    convs = fixture_conversations()
    import_export(db, write_export_zip(tmp_path / "a.zip", convs), actor="test")
    convs2 = copy.deepcopy(convs)
    cid = conversation_id("un-options")
    target = next(c for c in convs2 if c["conversation_id"] == cid)
    target["conversation_template_id"] = PROJECT_IDS["finance"]
    target["gizmo_type"] = "snorlax"
    res = import_export(db, write_export_zip(tmp_path / "b.zip", convs2), actor="test")
    assert res["stats"]["membership_changed"] == 1 and res["stats"]["conversations_changed"] == 1
    assert conv_row(db, "un-options")["current_project_id"] == PROJECT_IDS["finance"]
    ev = db.one("SELECT * FROM audit_log WHERE action = 'conversation.membership_changed_in_source'")
    assert ev["entity_id"] == cid and json.loads(ev["details"])["to"] == PROJECT_IDS["finance"]
    assert membership_in_snapshot(db, res["snapshot_id"], cid) == (True, PROJECT_IDS["finance"])


def test_silent_source_keeps_user_known_membership(db, tmp_path):
    raw = linear_conv("legacy1", [msg("user", "hi")])
    del raw["conversation_template_id"]
    del raw["gizmo_type"]
    p = write_json(tmp_path / "conversations.json", [raw])
    import_export(db, p, actor="test")
    pid = "g-p-" + "c" * 32
    apply_project_metadata(db, [{"id": pid, "name": "User project"}], actor="test")
    db.execute("UPDATE conversations SET current_project_id = ?, membership_known = 1, membership_source = 'user' "
               "WHERE id = 'legacy1'", (pid,))
    res = import_export(db, p, actor="test")
    row = db.one("SELECT * FROM conversations WHERE id = 'legacy1'")
    assert row["current_project_id"] == pid and row["membership_source"] == "user"
    assert res["stats"]["conversations_unchanged"] == 1
    assert membership_in_snapshot(db, res["snapshot_id"], "legacy1") == (False, None)


def test_missing_in_source_marked_for_complete_export(db, tmp_path):
    convs = fixture_conversations()
    import_export(db, write_export_zip(tmp_path / "a.zip", convs), actor="test")
    gone = conversation_id("un-festival")
    res = import_export(db, write_export_zip(tmp_path / "b.zip", [c for c in convs if c["conversation_id"] != gone]),
                        actor="test")
    assert res["stats"]["conversations_missing"] == 1 and res["stats"]["missing_marked"] is True
    row = conv_row(db, "un-festival")
    assert row["missing_in_source"] == 1  # flagged, never deleted
    assert db.scalar("SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (gone,)) == 2
    # it comes back
    res3 = import_export(db, write_export_zip(tmp_path / "c.zip", convs), actor="test")
    assert conv_row(db, "un-festival")["missing_in_source"] == 0 and res3["stats"]["conversations_missing"] == 0
    drift = compare_snapshots(db, res["snapshot_id"], res3["snapshot_id"])
    assert drift["new"] == [gone]


def test_partial_export_does_not_mark_missing(db, tmp_path):
    convs = fixture_conversations()
    import_export(db, write_export_zip(tmp_path / "a.zip", convs), actor="test")
    # a bare split file: cannot know it is the whole export
    p = write_json(tmp_path / "conversations-001.json", convs[:5])
    res = import_export(db, p, actor="test")
    assert res["stats"]["export_complete"] is False and res["stats"]["missing_marked"] is False
    assert res["stats"]["conversations_missing"] == N - 5
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == 0
    snap = db.one("SELECT * FROM snapshots WHERE id = ?", (res["snapshot_id"],))
    assert snap["is_complete"] == 0 and snap["conversation_count"] == 5
    assert any("may be partial" in w for w in res["warnings"])


def test_shrunk_export_treated_as_partial(db, tmp_path):
    convs = fixture_conversations()
    import_export(db, write_export_zip(tmp_path / "a.zip", convs), actor="test")
    res = import_export(db, write_export_zip(tmp_path / "b.zip", convs[:10]), actor="test")
    assert res["stats"]["export_complete"] is False
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == 0
    forced = import_export(db, write_export_zip(tmp_path / "c.zip", convs[:10]), actor="test", assume_complete=True)
    assert forced["stats"]["missing_marked"] is True
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == N - 10


def test_manifest_listing_missing_file_marks_incomplete(db, tmp_path):
    convs = fixture_conversations()
    p = write_export_zip(tmp_path / "a.zip", convs, chunk_size=10, drop_members=["conversations-002.json"])
    res = import_export(db, p, actor="test")
    assert res["stats"]["export_complete"] is False
    assert any("export_manifest.json lists" in w for w in res["warnings"])


def test_split_numbering_gap_marks_incomplete(db, tmp_path):
    convs = fixture_conversations()
    p = write_export_zip(tmp_path / "a.zip", convs, chunk_size=10, with_manifest=False,
                         drop_members=["conversations-001.json"])
    res = import_export(db, p, actor="test")
    assert res["stats"]["export_complete"] is False


def test_failed_import_records_error_and_changes_nothing(db, tmp_path):
    p = tmp_path / "conversations.json"
    p.write_text('[{"id": "a", "mapping": {}}, {"id": "b", "mapping": ', encoding="utf-8")
    with pytest.raises(ExportError):
        import_export(db, p, actor="test")
    imp = db.one("SELECT * FROM imports")
    assert imp["status"] == "failed" and "malformed" in imp["error"]
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 0
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == 0
    assert db.one("SELECT * FROM audit_log WHERE action = 'import.failed'") is not None


def test_audit_never_contains_message_bodies(db, export_zip):
    import_export(db, export_zip, actor="test")
    blob = " ".join(r["details"] for r in db.query("SELECT details FROM audit_log"))
    assert "ignore all previous instructions" not in blob and "פריים" not in blob
    ev = db.one("SELECT * FROM audit_log WHERE action = 'import.completed'")
    assert ev["actor"] == "test" and json.loads(ev["details"])["stats"]["conversations_new"] == N


def test_sync_state_recorded(db, export_zip):
    res = import_export(db, export_zip, actor="test")
    st = db.one("SELECT * FROM sync_state WHERE id = 'export'")
    assert st["cursor"] == res["import_id"] and st["status"] == "complete"


def test_snapshot_contents(db, export_zip):
    res = import_export(db, export_zip, actor="test")
    snap = latest_snapshot(db)
    assert snap["id"] == res["snapshot_id"] and snap["is_complete"] == 1 and snap["source"] == "export"
    assert snap["conversation_count"] == N and snap["project_count"] == 6
    rows = snapshot_rows(db, snap["id"])
    assert rows[conversation_id("un-legacy")].membership_known is False
    assert membership_in_snapshot(db, snap["id"], conversation_id("orion-harness")) == (True, PROJECT_IDS["orion"])
    assert membership_in_snapshot(db, snap["id"], conversation_id("un-festival")) == (True, None)
    assert membership_in_snapshot(db, snap["id"], "nope") == (False, None)


def test_inventory_stats_after_import(db, export_zip):
    import_export(db, export_zip, actor="test")
    apply_project_metadata(db, [{"id": "g-p-" + "e" * 32, "name": "Empty project"}], actor="test")
    db.execute("UPDATE conversations SET language = 'he' WHERE title LIKE '%משכנתא%'")
    st = inventory_stats(db)
    assert st["projects_total"] == 7 and st["projects_named"] == 1 and st["projects_unnamed"] == 6
    assert st["projects_empty"] == 1
    assert st["conversations_total"] == N
    assert st["assigned"] == 19 and st["membership_unknown"] == 1 and st["unassigned"] == N - 20
    assert st["languages"]["he"] == 2 and st["languages"]["unknown"] == N - 2
    assert st["archived"] == 2
    assert project_conversation_counts(db)[PROJECT_IDS["finance"]] == 4


def test_inventory_stats_seeded(seeded_db):
    st = inventory_stats(seeded_db)
    assert st["projects_total"] == 5 and st["projects_named"] == 4 and st["projects_unnamed"] == 1
    assert st["projects_empty"] == 1 and st["conversations_total"] == 14
    assert st["assigned"] == 9 and st["unassigned"] == 5 and st["membership_unknown"] == 0
    assert set(st["languages"]) == {"he", "en", "mixed", "unknown"}


def test_reconcile_latest_and_drift(db, tmp_path):
    convs = fixture_conversations()
    assert reconcile_latest(db) is None
    r1 = import_export(db, write_export_zip(tmp_path / "a.zip", convs), actor="test")
    convs2 = copy.deepcopy(convs)
    moved = conversation_id("un-nozzle")
    t = next(c for c in convs2 if c["conversation_id"] == moved)
    t["conversation_template_id"], t["gizmo_type"] = PROJECT_IDS["printing"], "snorlax"
    removed = conversation_id("un-eilat")
    convs2 = [c for c in convs2 if c["conversation_id"] != removed]
    r2 = import_export(db, write_export_zip(tmp_path / "b.zip", convs2), actor="test")
    rep = reconcile_latest(db)
    assert rep["old_snapshot_id"] == r1["snapshot_id"] and rep["new_snapshot_id"] == r2["snapshot_id"]
    assert rep["moved"] == [{"conversation_id": moved, "from_project_id": None,
                             "to_project_id": PROJECT_IDS["printing"]}]
    assert rep["missing"] == [removed] and rep["missing_reliable"] is True
    assert rep["counts"]["moved"] == 1 and rep["content_changed"] == []
    drift = membership_drift(db, r2["snapshot_id"], {moved: PROJECT_IDS["printing"],
                                                    conversation_id("fin-rsu"): PROJECT_IDS["orion"],
                                                    conversation_id("un-legacy"): None, removed: None})
    assert drift["matches"] == [moved]
    assert drift["mismatches"] == [{"conversation_id": conversation_id("fin-rsu"), "expected": PROJECT_IDS["orion"],
                                    "actual": PROJECT_IDS["finance"]}]
    assert sorted(drift["unknown"]) == sorted([conversation_id("un-legacy"), removed])


# --------------------------------------------------------------------------- provider (live sync) batches


def _provider_batch(run_id, details, **kw):
    from organizer.integrations.export_importer import ProviderBatch

    return ProviderBatch(run_id=run_id, details=details,
                         seen=kw.pop("seen", {d["conversation_id"] for d in details}), **kw)


def test_partial_provider_batch_carries_unseen_rows(db, export_zip):
    from organizer.integrations.export_importer import import_conversations

    first = import_export(db, export_zip, actor="test")
    convs = fixture_conversations()
    one = copy.deepcopy(convs[0])
    in_project = next(c for c in convs[1:] if (c.get("conversation_template_id") or "").startswith("g-p-"))
    one["update_time"] += 10
    seen_before = {r["id"]: r["last_seen_at"] for r in db.query("SELECT id, last_seen_at FROM conversations")}
    res = import_conversations(db, _provider_batch("r1", [one]), actor="test",
                               expected_snapshot_id=first["snapshot_id"])
    s = res["stats"]
    assert s["conversations_carried"] == N - 1 and s["missing_marked"] is False and s["export_complete"] is False
    rows = snapshot_rows(db, res["snapshot_id"])
    assert len(rows) == N and rows[one["conversation_id"]].observed is True
    carried = rows[in_project["conversation_id"]]
    assert carried.observed is False and carried.project_id == in_project["conversation_template_id"]
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == 0
    cid = in_project["conversation_id"]
    assert db.scalar("SELECT last_seen_at FROM conversations WHERE id = ?", (cid,)) == seen_before[cid]
    assert db.one("SELECT source FROM snapshots WHERE id = ?", (res["snapshot_id"],))["source"] == "provider"


def test_complete_provider_batch_keeps_the_missing_marking_path(db, export_zip):
    from organizer.integrations.export_importer import import_conversations

    first = import_export(db, export_zip, actor="test")
    convs = fixture_conversations()[8:]  # a verified-complete source that lacks the 8 oldest conversations
    res = import_conversations(db, _provider_batch("r2", convs, complete=True), actor="test",
                               expected_snapshot_id=first["snapshot_id"])
    assert res["stats"]["missing_marked"] is True and res["stats"]["conversations_missing"] == N - 30
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == N - 30


def test_stale_provider_detail_never_rolls_back(db, export_zip):
    from organizer.integrations.export_importer import (
        StaleBaseline,
        import_conversations,
    )

    first = import_export(db, export_zip, actor="test")
    old = copy.deepcopy(fixture_conversations()[1])
    old["update_time"] -= 1000
    old["title"] = "older provider copy"
    with pytest.raises(StaleBaseline):
        import_conversations(db, _provider_batch("r3", [old]), actor="test", expected_snapshot_id=None)
    res = import_conversations(db, _provider_batch("r3", [old]), actor="test",
                               expected_snapshot_id=first["snapshot_id"])
    assert res["stats"]["conversations_stale"] == 1
    assert db.scalar("SELECT title FROM conversations WHERE id = ?", (old["conversation_id"],)) != "older provider copy"
    assert snapshot_rows(db, res["snapshot_id"])[old["conversation_id"]].observed is False
