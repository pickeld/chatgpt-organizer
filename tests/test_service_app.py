"""SPA serving, uploads, the job runner, the pipeline orchestration, sync and the scheduler."""

from __future__ import annotations

import asyncio
import io
import sys
import threading
import time
import types
import zipfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from organizer.api.app import create_app
from organizer.api.jobs import JobRunner
from organizer.discovery.sync import run_sync
from organizer.pipeline import STAGES, normalise_stages, run_pipeline
from organizer.scheduler.jobs import SyncScheduler
from organizer.storage.db import new_id, utcnow

H = {"X-Requested-With": "organizer"}


# --------------------------------------------------------------------------- SPA


@pytest.fixture
def spa_client(tmp_path, settings, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    (dist / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path / "secret.txt").write_text("nope")
    monkeypatch.setenv("ORGANIZER_FRONTEND_DIST", str(dist))
    with TestClient(create_app(settings)) as c:
        yield c


def test_spa_index_and_client_routes(spa_client):
    for path in ("/", "/projects/g-p-1", "/review"):
        r = spa_client.get(path)
        assert r.status_code == 200 and "id=root" in r.text, path
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["x-frame-options"] == "DENY"


def test_spa_assets_and_misses(spa_client):
    r = spa_client.get("/assets/app.js")
    assert r.status_code == 200 and "immutable" in r.headers["cache-control"]
    assert spa_client.get("/assets/missing.js").status_code == 404
    assert spa_client.get("/../secret.txt").status_code == 404 or "nope" not in spa_client.get("/../secret.txt").text
    assert spa_client.get("/%2e%2e/secret.txt").status_code == 404


def test_spa_never_answers_api_or_mcp(spa_client):
    r = spa_client.get("/api/does-not-exist")
    assert r.status_code == 404 and r.headers["content-type"].startswith("application/json")
    assert spa_client.get("/mcp").status_code == 404
    assert spa_client.get("/mcp/x").status_code == 404


# --------------------------------------------------------------------------- uploads


def _zip_bytes() -> bytes:
    # Fixed entry time: writestr(name, ...) stamps the current time, so two calls a second apart differ in sha256.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("conversations.json", date_time=(2024, 1, 1, 0, 0, 0)), "[]")
    return buf.getvalue()


def test_upload_rejects_wrong_type_and_size(tmp_path, settings):
    settings.max_upload_bytes = 2048
    with TestClient(create_app(settings)) as c:
        r = c.post("/api/imports", files={"file": ("x.zip", b"not a zip at all", "application/zip")}, headers=H)
        assert r.status_code == 415
        r = c.post("/api/imports", files={"file": ("x.zip", b"PK\x03\x04" + b"0" * 5000, "application/zip")},
                   headers=H)
        assert r.status_code == 413
        r = c.post("/api/imports", json={"file": "x"}, headers=H)
        assert r.status_code == 415
    assert not [p for p in settings.uploads_dir.iterdir() if p.name.endswith(".part")]


def test_upload_saves_under_generated_name_and_queues_job(tmp_path, settings):
    with TestClient(create_app(settings)) as c:
        r = c.post("/api/imports?pipeline=false", headers=H,
                   files={"file": ("../../etc/passwd.zip", _zip_bytes(), "application/zip")})
        assert r.status_code == 200
        job_id = r.json()["job_id"]
        job = c.app.state.runner.wait(job_id, timeout=20)
        assert job["kind"] == "import"
        names = [p.name for p in settings.uploads_dir.iterdir()]
        assert all("passwd" not in n for n in names)
        audit = c.get("/api/audit", params={"action": "import.upload"}).json()["items"][0]
        assert audit["details"]["source_name"] == "passwd.zip" and audit["details"]["kind"] == "zip"


def test_pipeline_run_validates_stages(settings):
    with TestClient(create_app(settings)) as c:
        assert c.post("/api/pipeline/run", json={"stages": ["dance"]}, headers=H).status_code == 422
        r = c.post("/api/pipeline/run", json={"stages": ["plan"]}, headers=H)
        assert r.status_code == 200 and c.get(f"/api/jobs/{r.json()['job_id']}").json()["kind"] == "pipeline"


# --------------------------------------------------------------------------- job runner


def test_job_runner_records_success_failure_and_survives(db):
    runner = JobRunner(db)
    runner.start()
    try:
        def boom(ctx):
            ctx.progress(0.5, "half")
            raise RuntimeError("kaputt")

        def ok(ctx):
            ctx.set_stage("analyze")
            ctx.progress(1.0, "done")
            return {"n": 3}

        j1 = runner.submit("pipeline", boom)
        j2 = runner.submit("pipeline", ok)
        f = runner.wait(j1)
        s = runner.wait(j2)
        assert f["status"] == "failed" and f["error"] == "RuntimeError: kaputt" and f["finished_at"]
        assert s["status"] == "succeeded" and s["result"] == {"n": 3} and s["progress"] == 1.0
        assert s["stage"] == "analyze"
    finally:
        runner.stop()


def test_job_runner_runs_one_job_at_a_time(db):
    runner = JobRunner(db)
    running: list[int] = []
    peak = {"max": 0}

    def slow(ctx):
        running.append(1)
        peak["max"] = max(peak["max"], len(running))
        time.sleep(0.05)
        running.pop()
        return {}

    ids = [runner.submit("pipeline", slow) for _ in range(3)]
    for i in ids:
        assert runner.wait(i)["status"] == "succeeded"
    runner.stop()
    assert peak["max"] == 1


def test_job_runner_marks_stale_jobs_failed_and_dedupes(db):
    with db.tx() as c:
        c.execute("INSERT INTO jobs (id, kind, status, progress, created_at) VALUES ('old', 'sync', 'running', 0.4, ?)",
                  (utcnow(),))
    runner = JobRunner(db)
    runner.start()
    try:
        old = runner.get("old")
        assert old["status"] == "failed" and "interrupted" in old["error"]
        gate = {"go": False}

        def wait_job(ctx):
            while not gate["go"]:
                time.sleep(0.01)
            return {}

        a = runner.submit("sync", wait_job, dedupe=True)
        b = runner.submit("sync", wait_job, dedupe=True)
        assert a == b
        gate["go"] = True
        runner.wait(a)
    finally:
        runner.stop()


# --------------------------------------------------------------------------- pipeline orchestration (fake stages)


@pytest.fixture
def fake_stages(monkeypatch):
    calls: list[str] = []

    def mod(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        monkeypatch.setitem(sys.modules, name, m)

    async def analyze_all(db, llm, *, only_changed=True, progress=None):
        calls.append(f"analyze:{only_changed}:{llm is None}")
        await asyncio.sleep(0)
        if progress:
            progress(0.5, "half")
        return 7

    def embed_conversations(db, embedder, *, only_changed=True, progress=None):
        calls.append(f"embed:{embedder.model_id}")
        return 5

    async def build_profiles(db, llm, embedder, *, snapshot_id=None, progress=None):
        calls.append("profile")
        return [1, 2]

    def propose_names(db, llm, settings):
        calls.append("name")
        return [types.SimpleNamespace(proposed_name="X"), types.SimpleNamespace(proposed_name=None)]

    def detect_overlaps(db, llm, embedder):
        calls.append("overlap")
        return []

    async def classify_conversations(db, settings, llm, embedder, *, conversation_ids=None, only_changed=True,
                                     progress=None):
        calls.append("classify")
        with db.tx() as c:
            c.execute("INSERT INTO classification_runs (id, started_at, status) VALUES ('run-x', ?, 'succeeded')",
                      (utcnow(),))
        return "run-x"

    def generate_plan(db, settings, *, actor):
        calls.append(f"plan:{actor}")
        with db.tx() as c:
            c.execute("INSERT INTO plans (id, created_at, mode, status) VALUES ('p-x', ?, 'dry_run', 'ready')",
                      (utcnow(),))
        return "p-x"

    mod("organizer.intelligence.conversation_analyzer", analyze_all=analyze_all)
    mod("organizer.indexing.vector_store", embed_conversations=embed_conversations)
    mod("organizer.intelligence.project_profiler", build_profiles=build_profiles)
    mod("organizer.intelligence.project_namer", propose_names=propose_names)
    mod("organizer.intelligence.overlap_detector", detect_overlaps=detect_overlaps)
    mod("organizer.classification.pipeline", classify_conversations=classify_conversations)
    mod("organizer.execution.planner", generate_plan=generate_plan)
    return calls


def test_normalise_stages():
    assert normalise_stages(None) == list(STAGES[:-1])
    assert normalise_stages(["classify", "analyze"]) == ["analyze", "classify"]
    with pytest.raises(ValueError):
        normalise_stages(["nope"])


def test_run_pipeline_orders_stages_and_reports(fake_stages, db, settings):
    seen: list[float] = []
    out = run_pipeline(db, settings, stages=STAGES, only_changed=False, progress=lambda f, m: seen.append(f),
                       actor="test")
    assert [c.split(":")[0] for c in fake_stages] == list(STAGES)
    assert fake_stages[0] == "analyze:False:True"  # offline: llm=None
    assert out["stages"]["analyze"]["count"] == 7 and out["stages"]["name"]["proposals"] == 1
    assert out["stages"]["classify"]["run_id"] == "run-x" and out["stages"]["plan"]["plan_id"] == "p-x"
    assert all("seconds" in v for v in out["stages"].values()) and out["llm_mode"] == "heuristic"
    assert seen == sorted(seen) and seen[-1] == pytest.approx(1.0)
    assert db.scalar("SELECT action FROM audit_log WHERE action = 'pipeline.run'") == "pipeline.run"


def test_run_pipeline_failure_names_stage(fake_stages, db, settings, monkeypatch):
    from organizer.pipeline import PipelineError

    def broken(db, embedder, *, only_changed=True, progress=None):
        raise ValueError("bad vector")

    monkeypatch.setattr(sys.modules["organizer.indexing.vector_store"], "embed_conversations", broken)
    with pytest.raises(PipelineError) as ei:
        run_pipeline(db, settings, stages=["analyze", "embed", "classify"])
    assert ei.value.stage == "embed" and "analyze" in ei.value.partial


# --------------------------------------------------------------------------- sync & scheduler


def test_run_sync_imports_new_inbox_files_once(fake_stages, db, settings, monkeypatch):
    imported: list[str] = []

    def import_export(db, path, *, actor, progress=None, source_name=None):
        import hashlib

        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        iid = new_id("imp")
        with db.tx() as c:
            c.execute("INSERT INTO imports (id, source_name, source_sha256, imported_at, status) "
                      "VALUES (?,?,?,?, 'succeeded')", (iid, path.name, sha, utcnow()))
        imported.append(path.name)
        return {"import_id": iid, "snapshot_id": None, "stats": {"conversations_new": 1}, "warnings": []}

    from organizer.integrations import export_importer as real

    m = types.ModuleType("organizer.integrations.export_importer")
    m.import_export = import_export
    m.import_lock, m.ImportBusy, m.ExportError = real.import_lock, real.ImportBusy, real.ExportError
    monkeypatch.setitem(sys.modules, "organizer.integrations.export_importer", m)
    inbox = settings.inbox_dir
    inbox.mkdir(parents=True)
    (inbox / "a.zip").write_bytes(_zip_bytes())
    (inbox / "notes.txt").write_text("ignored")
    res = run_sync(db, settings, actor="test", min_file_age=0)
    assert res["status"] == "succeeded" and imported == ["a.zip"] and res["pipeline"] is not None
    assert not (inbox / "a.zip").exists() and len(list((inbox / "processed").iterdir())) == 1
    # Same content under another name: recognised by sha256, not imported again.
    (inbox / "copy.zip").write_bytes(_zip_bytes())
    res2 = run_sync(db, settings, actor="test", min_file_age=0)
    assert res2["duplicates"] == ["copy.zip"] and imported == ["a.zip"]
    row = db.one("SELECT * FROM sync_state WHERE id = 'incremental'")
    assert row["status"] == "succeeded" and row["last_sync_at"]


def test_scheduler_enqueues_deduplicated_sync(db, settings):
    runner = JobRunner(db)
    sched = SyncScheduler(db, runner, lambda: settings)
    sched.start(first_run_delay=timedelta(hours=1))
    try:
        info = sched.info()
        assert info["enabled"] is True and info["interval_minutes"] == 60 and info["next_run"]
        sched.reschedule(15)
        assert sched.next_run() is not None
    finally:
        sched.shutdown()
    assert sched.info()["enabled"] is False
    runner.stop()


# --------------------------------------------------------------------------- data-integrity regressions


def _conv(cid, project, t):
    from importer_helpers import linear_conv, msg

    c = linear_conv(cid, [msg("user", f"question {cid}", t=t), msg("assistant", "answer", t=t)],
                    create_time=t - 10, update_time=t)
    if project:
        c["conversation_template_id"], c["gizmo_type"] = project, "snorlax"
    return c


def _json_bytes(convs) -> bytes:
    import json

    return json.dumps(convs).encode()


def _drop(inbox, name, data: bytes):
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / name).write_bytes(data)


def test_run_sync_reports_drift(fake_stages, db, settings):
    pa, pb = "g-p-" + "a" * 32, "g-p-" + "b" * 32
    from organizer.integrations.export_importer import import_export

    inbox = settings.inbox_dir
    _drop(inbox, "conversations.json", _json_bytes([_conv("x", pa, 1000), _conv("gone", None, 1000)]))
    import_export(db, inbox / "conversations.json", actor="test")
    (inbox / "conversations.json").unlink()
    _drop(inbox, "conversations.json", _json_bytes([_conv("x", pb, 2000), _conv("fresh", None, 2000)]))
    res = run_sync(db, settings, actor="test", min_file_age=0)
    d = res["drift"]
    assert d["moved"] == [{"conversation_id": "x", "from_project_id": pa, "to_project_id": pb}]
    assert d["new"] == ["fresh"] and d["missing"] == ["gone"] and d["missing_reliable"] is True
    assert d["counts"]["moved"] == 1 and res["imported"][0]["drift"]["counts"]["moved"] == 1
    import json

    stored = json.loads(db.scalar("SELECT details FROM sync_state WHERE id = 'incremental'"))
    assert stored["drift"]["counts"]["moved"] == 1


def test_run_sync_retries_transient_errors_and_parks_bad_exports(fake_stages, db, settings, monkeypatch):
    import sqlite3

    from organizer.integrations import export_importer

    inbox = settings.inbox_dir
    _drop(inbox, "conversations.json", _json_bytes([_conv("x", None, 1000)]))
    _drop(inbox, "broken.json", b'[{"id": "a", "mapping": ')

    real = export_importer.import_export

    def flaky(db, path, **kw):
        if path.name == "conversations.json":
            raise sqlite3.OperationalError("database is locked")
        return real(db, path, **kw)

    monkeypatch.setattr(export_importer, "import_export", flaky)
    res = run_sync(db, settings, actor="test", min_file_age=0)
    errs = {e["file"]: e for e in res["errors"]}
    assert errs["conversations.json"]["retry"] is True and errs["broken.json"]["retry"] is False
    assert (inbox / "conversations.json").exists()  # kept for the next run
    assert not (inbox / "broken.json").exists() and len(list((inbox / "failed").iterdir())) == 1
    monkeypatch.setattr(export_importer, "import_export", real)
    again = run_sync(db, settings, actor="test", min_file_age=0)
    assert again["status"] == "succeeded" and len(again["imported"]) == 1


def test_run_sync_leaves_inbox_alone_while_another_import_runs(fake_stages, db, settings):
    from organizer.integrations.export_importer import import_lock

    inbox = settings.inbox_dir
    _drop(inbox, "conversations.json", _json_bytes([_conv("x", None, 1000)]))
    held, release = threading.Event(), threading.Event()

    def holder():
        with import_lock(db):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    try:
        res = run_sync(db, settings, actor="test", min_file_age=0)
    finally:
        release.set()
        t.join(5)
    assert res["status"] == "busy" and res["message"] and res["pipeline"] is None
    assert (inbox / "conversations.json").exists() and not (inbox / "failed").exists()


def test_failed_upload_import_deletes_the_upload(settings):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("other.txt", "no conversations here")
    with TestClient(create_app(settings)) as c:
        r = c.post("/api/imports?pipeline=false", headers=H, files={"file": ("export.zip", buf.getvalue(), "x")})
        job = c.app.state.runner.wait(r.json()["job_id"], timeout=20)
        assert job["status"] == "failed" and "conversations.json" in job["error"]
        assert list(settings.uploads_dir.iterdir()) == []


def test_startup_sweeps_leftover_uploads_and_interrupted_imports(settings):
    import os

    from organizer.storage.db import open_db

    settings.uploads_dir.mkdir(parents=True)
    old = settings.uploads_dir / "20260101T000000Z-0123456789abcdef.zip"
    old.write_bytes(b"PK\x03\x04 private chats")
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    db = open_db(settings.db_path)
    with db.tx() as cur:
        cur.execute("INSERT INTO imports (id, source_name, source_sha256, imported_at, status) "
                    "VALUES ('imp_dead', 'x.zip', 'abc', ?, 'running')", (utcnow(),))
    db.close()
    with TestClient(create_app(settings)) as c:
        assert not old.exists()
        rows = {r["id"]: r for r in c.get("/api/imports").json()}
        assert rows["imp_dead"]["status"] == "failed" and "interrupted" in rows["imp_dead"]["error"]


def test_uploaded_conversations_json_marks_missing(settings):
    with TestClient(create_app(settings)) as c:
        runner = c.app.state.runner
        r1 = c.post("/api/imports?pipeline=false", headers=H,
                    files={"file": ("conversations.json", _json_bytes([_conv("a", None, 1000), _conv("b", None, 1000)]),
                                    "application/json")})
        assert runner.wait(r1.json()["job_id"], timeout=20)["status"] == "succeeded"
        r2 = c.post("/api/imports?pipeline=false", headers=H,
                    files={"file": ("conversations.json", _json_bytes([_conv("a", None, 1100)]), "application/json")})
        job = runner.wait(r2.json()["job_id"], timeout=20)
        stats = job["result"]["import"]["stats"]
        assert stats["export_complete"] is True and stats["missing_marked"] is True
        assert c.get("/api/imports").json()[0]["source_name"] == "conversations.json"


def test_job_runner_lazy_start_keeps_the_submitted_job(db):
    runner = JobRunner(db)
    gate = threading.Event()
    try:
        jid = runner.submit("pipeline", lambda ctx: gate.wait(5) and {})
        assert runner.get(jid)["status"] in ("queued", "running")
        gate.set()
        done = runner.wait(jid)
        assert done["status"] == "succeeded" and done["error"] is None
    finally:
        gate.set()
        runner.stop()


def test_job_runner_stop_timeout_never_starts_a_second_worker(db):
    runner = JobRunner(db)
    gate = threading.Event()
    running: list[int] = []
    peak = {"max": 0}

    def job(ctx):
        running.append(1)
        peak["max"] = max(peak["max"], len(running))
        gate.wait(5)
        running.pop()
        return {}

    first = runner.submit("pipeline", job)
    while runner.get(first)["status"] != "running":
        time.sleep(0.01)
    runner.stop(timeout=0.05)
    assert runner.running  # the busy worker is still tracked
    second = runner.submit("pipeline", job)
    time.sleep(0.2)
    assert runner.get(second)["status"] == "queued" and peak["max"] == 1
    gate.set()
    assert runner.wait(first)["status"] == "succeeded"
