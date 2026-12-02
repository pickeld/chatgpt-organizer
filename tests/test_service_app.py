"""SPA serving, uploads, the job runner, the pipeline orchestration, sync and the scheduler."""

from __future__ import annotations

import asyncio
import io
import sys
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
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("conversations.json", "[]")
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

    def import_export(db, path, *, actor, progress=None):
        import hashlib

        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        iid = new_id("imp")
        with db.tx() as c:
            c.execute("INSERT INTO imports (id, source_name, source_sha256, imported_at, status) "
                      "VALUES (?,?,?,?, 'succeeded')", (iid, path.name, sha, utcnow()))
        imported.append(path.name)
        return {"import_id": iid, "snapshot_id": None, "stats": {"conversations_new": 1}, "warnings": []}

    m = types.ModuleType("organizer.integrations.export_importer")
    m.import_export = import_export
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
