"""Import ordering and concurrency: stale exports, duplicate ids, batching, upload names, the import lock."""

from __future__ import annotations

import json
import subprocess
import sys
import threading

import pytest
from importer_helpers import linear_conv, msg, write_json
from organizer.discovery.snapshots import latest_snapshot, membership_in_snapshot
from organizer.integrations import export_importer
from organizer.integrations.export_importer import (
    ExportError,
    ImportBusy,
    import_export,
    import_lock,
    recover_interrupted_imports,
)
from organizer.storage.db import utcnow

PA = "g-p-" + "a" * 32
PB = "g-p-" + "b" * 32


def conv(cid: str, project: str | None, t: float, text: str = "hello") -> dict:
    c = linear_conv(cid, [msg("user", f"{text} {cid}", t=t), msg("assistant", "ok", t=t)],
                    create_time=t - 50, update_time=t)
    if project:
        c["conversation_template_id"], c["gizmo_type"] = project, "snorlax"
    return c


def row(db, cid):
    return db.one("SELECT * FROM conversations WHERE id = ?", (cid,))


# --------------------------------------------------------------------------- #14 older export after a newer one


def test_older_export_never_rolls_back_newer_data(db, tmp_path):
    old = [conv("x", PA, 1000, "first"), conv("z", None, 900)]
    new = [conv("x", PB, 2000, "second"), conv("z", None, 900), conv("y", None, 1900)]
    (tmp_path / "new").mkdir()
    newer = import_export(db, write_json(tmp_path / "new" / "conversations.json", new), actor="test")
    x_before = dict(row(db, "x"))

    (tmp_path / "old").mkdir()
    res = import_export(db, write_json(tmp_path / "old" / "conversations.json", old), actor="test")
    s = res["stats"]
    assert s["conversations_stale"] == 1 and s["conversations_changed"] == 0
    assert s["membership_changed"] == 0 and s["missing_marked"] is False and s["export_complete"] is False
    assert s["missing_protected"] == 1
    assert any("older than data already imported" in w for w in res["warnings"])

    x = row(db, "x")
    assert x["current_project_id"] == PB and x["updated_at"] == x_before["updated_at"]
    assert x["content_hash"] == x_before["content_hash"]
    assert row(db, "y")["missing_in_source"] == 0  # created after the old export: absence proves nothing
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'conversation.membership_changed_in_source'") == 0
    # The newest snapshot keeps the newer membership, so verification never sees a rollback.
    snap = latest_snapshot(db)
    assert snap["id"] == res["snapshot_id"] and snap["is_complete"] == 0
    assert membership_in_snapshot(db, res["snapshot_id"], "x") == (True, PB)
    assert newer["stats"]["export_complete"] is True


def test_newer_complete_export_still_marks_missing(db, tmp_path):
    import_export(db, write_json(tmp_path / "conversations.json", [conv("a", None, 1000), conv("b", None, 1100)]),
                  actor="test")
    res = import_export(db, write_json(tmp_path / "conversations.json", [conv("a", None, 1200)]), actor="test")
    assert res["stats"]["missing_marked"] is True and res["stats"]["conversations_stale"] == 0
    assert row(db, "b")["missing_in_source"] == 1


# --------------------------------------------------------------------------- #18 duplicate ids


def test_duplicate_id_only_newest_copy_is_written(db, tmp_path):
    old_copy, new_copy = conv("c1", PA, 1000, "old"), conv("c1", PB, 2000, "new")
    res = import_export(db, write_json(tmp_path / "conversations.json", [old_copy, new_copy]), actor="test")
    s = res["stats"]
    assert s["duplicates"] == 1 and s["conversations_new"] == 1
    assert s["projects_new"] == 1 and s["projects_total"] == 1
    assert db.scalar("SELECT COUNT(*) FROM projects WHERE id = ?", (PA,)) == 0  # no phantom project
    assert row(db, "c1")["current_project_id"] == PB

    again = import_export(db, write_json(tmp_path / "conversations.json", [old_copy, new_copy]), actor="test")
    s = again["stats"]
    assert s["conversations_unchanged"] == 1 and s["conversations_changed"] == 0
    assert s["membership_changed"] == 0 and s["messages_imported"] == 0
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'conversation.membership_changed_in_source'") == 0


def test_duplicate_id_newest_first_keeps_newest(db, tmp_path):
    p = write_json(tmp_path / "conversations.json", [conv("c1", PB, 2000, "new"), conv("c1", PA, 1000, "old")])
    res = import_export(db, p, actor="test")
    assert res["stats"]["duplicates"] == 1 and row(db, "c1")["current_project_id"] == PB
    assert db.scalar("SELECT COUNT(*) FROM projects WHERE id = ?", (PA,)) == 0


# --------------------------------------------------------------------------- #15 batched writes


def test_import_commits_in_batches_and_never_blocks_other_writers(db, tmp_path, monkeypatch):
    monkeypatch.setattr(export_importer, "IMPORT_BATCH_CONVERSATIONS", 2)
    p = write_json(tmp_path / "conversations.json", [conv(f"c{i}", None, 1000 + i) for i in range(10)])
    seen: dict[str, object] = {}

    def other_thread() -> None:
        # Another connection: sees only committed rows, and must get the write lock while the import runs.
        seen["committed"] = db.scalar("SELECT COUNT(*) FROM conversations")
        db.kv_set("probe", 1)
        seen["wrote"] = True

    def progress(f: float, m: str) -> None:
        if m == "parsed 7 conversations" and "committed" not in seen:
            t = threading.Thread(target=other_thread)
            t.start()
            t.join(5)
            seen["blocked"] = t.is_alive()

    import_export(db, p, actor="test", progress=progress)
    assert seen["blocked"] is False and seen.get("wrote") is True
    assert seen["committed"] >= 4  # earlier batches are visible while the import runs


def test_malformed_export_writes_nothing_even_after_many_batches(db, tmp_path, monkeypatch):
    monkeypatch.setattr(export_importer, "IMPORT_BATCH_CONVERSATIONS", 2)
    good = json.dumps([conv(f"c{i}", None, 1000 + i) for i in range(8)])
    p = tmp_path / "conversations.json"
    p.write_text(good[:-1] + ', {"id": "bad", "mapping": ', encoding="utf-8")
    with pytest.raises(ExportError):
        import_export(db, p, actor="test")
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 0
    assert db.one("SELECT status FROM imports")["status"] == "failed"


# --------------------------------------------------------------------------- #17 uploaded bare file name


def test_uploaded_conversations_json_counts_as_complete(db, tmp_path):
    stored = tmp_path / "20261203T000000Z-fedcba9876543210.json"
    import_export(db, write_json(stored, [conv("a", None, 1000), conv("b", None, 1100)]), actor="test",
                  source_name="conversations.json")
    res = import_export(db, write_json(stored, [conv("a", None, 1200)]), actor="test",
                        source_name="C:\\Users\\me\\conversations.json")
    assert res["stats"]["export_complete"] is True and res["stats"]["missing_marked"] is True
    assert row(db, "b")["missing_in_source"] == 1
    assert db.scalar("SELECT source_name FROM imports WHERE id = ?", (res["import_id"],)) == "conversations.json"
    other = import_export(db, write_json(stored, [conv("a", None, 1300)]), actor="test", source_name="mine.json")
    assert other["stats"]["export_complete"] is False
    assert any("'mine.json'" in w for w in other["warnings"])
    assert not any("fedcba" in w for w in other["warnings"])


# --------------------------------------------------------------------------- import lock + interrupted imports


def test_import_lock_excludes_other_threads(db, tmp_path):
    p = write_json(tmp_path / "conversations.json", [conv("a", None, 1000)])
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with import_lock(db):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    try:
        with pytest.raises(ImportBusy):
            import_export(db, p, actor="test")
    finally:
        release.set()
        t.join(5)
    assert import_export(db, p, actor="test")["stats"]["conversations_new"] == 1


def test_import_lock_excludes_other_processes(db, tmp_path):
    p = write_json(tmp_path / "conversations.json", [conv("a", None, 1000)])
    code = ("import fcntl, sys, time\n"
            "f = open(sys.argv[1], 'a+'); fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
            "print('locked', flush=True); sys.stdin.read()\n")
    proc = subprocess.Popen([sys.executable, "-c", code, f"{db.path}.import-lock"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "locked"
        with pytest.raises(ImportBusy):
            import_export(db, p, actor="test")
        assert db.scalar("SELECT COUNT(*) FROM imports") == 0
    finally:
        proc.stdin.close()
        proc.wait(5)
    assert import_export(db, p, actor="test")["stats"]["conversations_new"] == 1


def test_interrupted_import_row_is_marked_failed(db, tmp_path):
    with db.tx() as c:
        c.execute("INSERT INTO imports (id, source_name, source_sha256, imported_at, status) "
                  "VALUES ('imp_dead', 'x.zip', 'abc', ?, 'running')", (utcnow(),))
    assert recover_interrupted_imports(db) == 1
    r = db.one("SELECT status, error FROM imports WHERE id = 'imp_dead'")
    assert r["status"] == "failed" and "interrupted" in r["error"]
    # An import also cleans up after a dead one before it starts.
    with db.tx() as c:
        c.execute("UPDATE imports SET status = 'running', error = NULL WHERE id = 'imp_dead'")
    import_export(db, write_json(tmp_path / "conversations.json", [conv("a", None, 1000)]), actor="test")
    assert db.scalar("SELECT status FROM imports WHERE id = 'imp_dead'") == "failed"
