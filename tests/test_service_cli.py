"""CLI smoke tests (Typer CliRunner)."""

from __future__ import annotations

import base64
import json

from argon2 import PasswordHasher
from organizer.cli import app
from service_seed import seeded_settings
from typer.testing import CliRunner

runner = CliRunner()


def base_args(tmp_path) -> list[str]:
    s = seeded_settings(tmp_path)
    return ["--config", str(tmp_path / "missing.yaml"), "--data-dir", str(s.data_dir)]


def test_status_json(tmp_path):
    r = runner.invoke(app, [*base_args(tmp_path), "status", "--json"])
    assert r.exit_code == 0, r.output
    s = json.loads(r.stdout)
    assert s["mode"] == "dry_run" and s["last_import"]["id"] == "imp-1"


def test_status_table(tmp_path):
    r = runner.invoke(app, [*base_args(tmp_path), "status"])
    assert r.exit_code == 0 and "dry_run" in r.stdout


def test_audit(tmp_path):
    args = base_args(tmp_path)
    r = runner.invoke(app, [*args, "audit", "--limit", "5", "--json"])
    assert r.exit_code == 0
    assert [i["action"] for i in json.loads(r.stdout)["items"]] == ["test.two", "test.one"]
    r = runner.invoke(app, [*args, "audit"])
    assert r.exit_code == 0 and "test.one" in r.stdout


def test_discover(tmp_path):
    r = runner.invoke(app, [*base_args(tmp_path), "discover", "--json"])
    assert r.exit_code == 0 and json.loads(r.stdout)


def test_apply_refuses_with_exit_code_2(tmp_path):
    args = base_args(tmp_path)
    r = runner.invoke(app, [*args, "apply", "--plan", "plan-1"])
    assert r.exit_code == 2 and "Refused" in r.output
    r = runner.invoke(app, [*args, "apply", "--plan", "nope"])
    assert r.exit_code == 1


def test_apply_reads_plan_file(tmp_path):
    args = base_args(tmp_path)
    f = tmp_path / "plan.json"
    f.write_text(json.dumps({"plan": {"id": "plan-1"}, "items": []}))
    r = runner.invoke(app, [*args, "apply", "--plan", str(f)])
    assert r.exit_code == 2


def test_hash_password(tmp_path):
    r = runner.invoke(app, ["hash-password"], input="a long test password\n")
    assert r.exit_code == 0, r.output
    raw, b64 = r.stdout.strip().splitlines()[-2:]
    assert raw.startswith("$argon2id$") and PasswordHasher().verify(raw, "a long test password")
    assert b64.startswith("b64:") and base64.b64decode(b64[4:]).decode() == raw
    r = runner.invoke(app, ["hash-password"], input="short\n")
    assert r.exit_code == 1


def test_review_quit(tmp_path):
    r = runner.invoke(app, [*base_args(tmp_path), "review"], input="q\n")
    assert r.exit_code == 0 and "Stock options question" in r.stdout


def test_review_marks_previews_and_never_decides_on_a_replaced_suggestion(tmp_path, monkeypatch):
    import typer
    from organizer.config import Settings
    from organizer.storage.db import open_db
    from service_seed import add_result

    args = base_args(tmp_path)
    path = Settings(data_dir=tmp_path / "data").db_path
    db = open_db(path)
    with db.tx() as c:
        c.execute("UPDATE classification_runs SET provisional = 1 WHERE id = 'run-1'")
    labels = db.scalar("SELECT COUNT(*) FROM labels")
    db.close()
    keys = iter(["a", "q"])

    def prompt(*_a, **_k):
        key = next(keys)
        if key == "a":  # a full pass replaces the shown preview while the prompt waits
            other = open_db(path)
            add_result(other, "c-un-1", None, "REVIEW", raw=0.5, created_at="2026-02-03T10:00:00Z", rid="r-final")
            other.close()
        return key

    monkeypatch.setattr(typer, "prompt", prompt)
    r = runner.invoke(app, [*args, "review"])
    assert r.exit_code == 0, r.output
    assert "(provisional)" in r.stdout and "suggestion changed" in r.output
    db = open_db(path)
    assert db.scalar("SELECT COUNT(*) FROM review_decisions") == 0
    assert db.scalar("SELECT COUNT(*) FROM labels") == labels
    db.close()


def test_mcp_requires_stdio_flag(tmp_path):
    assert runner.invoke(app, [*base_args(tmp_path), "mcp"]).exit_code == 2


def test_import_refuses_while_another_import_runs(tmp_path):
    import subprocess
    import sys

    s = seeded_settings(tmp_path)
    args = ["--config", str(tmp_path / "missing.yaml"), "--data-dir", str(s.data_dir)]
    export = tmp_path / "conversations.json"
    export.write_text("[]", encoding="utf-8")
    code = ("import fcntl, sys\n"
            "f = open(sys.argv[1], 'a+'); fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
            "print('locked', flush=True); sys.stdin.read()\n")
    holder = subprocess.Popen([sys.executable, "-c", code, f"{s.db_path}.import-lock"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)  # e.g. the server's import job
    try:
        assert holder.stdout.readline().strip() == "locked"
        r = runner.invoke(app, [*args, "import", "--export", str(export), "--no-pipeline", "--json"])
        assert r.exit_code == 1 and "already running" in r.output
    finally:
        holder.stdin.close()
        holder.wait(5)
    r = runner.invoke(app, [*args, "import", "--export", str(export), "--no-pipeline", "--json"])
    assert r.exit_code == 0, r.output


def test_import_reports_a_bad_export(tmp_path):
    export = tmp_path / "conversations.json"
    export.write_text('[{"id": "a", "mapping": ', encoding="utf-8")
    r = runner.invoke(app, [*base_args(tmp_path), "import", "--export", str(export), "--no-pipeline"])
    assert r.exit_code == 1 and "malformed" in r.output
