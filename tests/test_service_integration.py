"""Service paths that need the other parts (importer, intelligence, classification, evaluation, execution).

Each test skips until the module it delegates to is merged; after integration they run end to end.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from conftest import FIN
from fastapi.testclient import TestClient
from organizer.api.app import create_app
from service_seed import seeded_settings

H = {"X-Requested-With": "organizer"}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(seeded_settings(tmp_path))) as c:
        yield c


def test_review_submit_becomes_label(client):
    pytest.importorskip("organizer.evaluation.labels")
    before = client.get("/api/stats").json()["review_open"]
    r = client.post("/api/review/c-un-1", json={"action": "accept"}, headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["next_conversation_id"] == "c-un-2"
    assert client.get("/api/stats").json()["review_open"] == before - 1
    assert client.post("/api/review/c-un-2", json={"action": "choose"}, headers=H).status_code == 422


def test_mark_plan_item(client):
    pytest.importorskip("organizer.execution.executor")
    r = client.post("/api/plans/plan-1/items/pi-1/mark", json={"status": "marked_applied"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "marked_applied"
    assert client.post("/api/plans/plan-1/items/pi-1/mark", json={"status": "verified"}, headers=H).status_code == 422


def test_labels_import(client):
    pytest.importorskip("organizer.evaluation.labels")
    lines = "\n".join(json.dumps(x) for x in [{"conversation_id": "c-fin-3", "project_id": FIN},
                                              {"conversation_id": "c-un-3", "project_id": None}])
    r = client.post("/api/labels/import", files={"file": ("labels.jsonl", lines.encode(), "application/json")},
                    headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["imported"] >= 1


def _export_zip() -> bytes:
    def conv(cid: str, title: str, text: str, project: str | None) -> dict:
        mapping = {
            "root": {"id": "root", "message": None, "parent": None, "children": [f"{cid}-u"]},
            f"{cid}-u": {"id": f"{cid}-u", "parent": "root", "children": [f"{cid}-a"], "message": {
                "id": f"{cid}-u", "author": {"role": "user"}, "create_time": 1767261600.0,
                "content": {"content_type": "text", "parts": [text]}}},
            f"{cid}-a": {"id": f"{cid}-a", "parent": f"{cid}-u", "children": [], "message": {
                "id": f"{cid}-a", "author": {"role": "assistant"}, "create_time": 1767261601.0,
                "content": {"content_type": "text", "parts": ["Noted."]}}},
        }
        c = {"id": cid, "title": title, "create_time": 1767261600.0, "update_time": 1767261601.0,
             "mapping": mapping, "current_node": f"{cid}-a"}
        if project:
            c["conversation_template_id"] = project
        return c

    convs = [conv("e-1", "RSU tax", "How are RSU grants taxed when they vest?", FIN),
             conv("e-2", "Filament", "Bambu printer PLA filament jam", None)]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("conversations.json", json.dumps(convs))
    return buf.getvalue()


def test_upload_import_runs_pipeline_end_to_end(client):
    for mod in ("organizer.integrations.export_importer", "organizer.intelligence.conversation_analyzer",
                "organizer.indexing.vector_store", "organizer.intelligence.project_profiler",
                "organizer.intelligence.project_namer", "organizer.intelligence.overlap_detector",
                "organizer.classification.pipeline", "organizer.execution.executor"):
        pytest.importorskip(mod)
    r = client.post("/api/imports", files={"file": ("export.zip", _export_zip(), "application/zip")}, headers=H)
    assert r.status_code == 200
    job = client.app.state.runner.wait(r.json()["job_id"], timeout=120)
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["pipeline"]["stages"]["classify"]["count"] >= 1
    assert client.get("/api/imports").json()[0]["source_name"] == "export.zip"
    assert client.get("/api/stats").json()["classified"] >= 1


def test_generate_plan_then_apply_refused(client):
    pytest.importorskip("organizer.execution.planner")
    pytest.importorskip("organizer.execution.executor")
    plan_id = client.post("/api/plans", json={}, headers=H).json()["plan_id"]
    r = client.post(f"/api/plans/{plan_id}/apply", headers=H)
    assert r.status_code == 409 and r.json()["reasons"]
