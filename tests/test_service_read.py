"""Read endpoints against the seeded scenario (direct SQL; no other module needed)."""

from __future__ import annotations

import csv
import io
import json

import pytest
from conftest import EMPTY, FIN, HOME, P3D
from fastapi.testclient import TestClient
from organizer import services
from organizer.api.app import create_app
from organizer.storage.db import open_db
from service_seed import seeded_settings

H = {"X-Requested-With": "organizer"}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(seeded_settings(tmp_path))) as c:
        yield c


def test_stats_counts(client):
    s = client.get("/api/stats").json()
    assert (s["projects_total"], s["projects_named"], s["projects_unnamed"], s["projects_empty"]) == (5, 4, 1, 1)
    assert (s["conversations_total"], s["assigned"], s["unassigned"], s["membership_unknown"]) == (14, 9, 5, 0)
    assert s["analyzed"] == 14 and s["classified"] == 8 and s["unclassified"] == 6
    assert s["decisions"] == {"AUTO_MOVE": 0, "REVIEW": 2, "NO_CHANGE": 1, "NO_MATCH": 1, "ALREADY_CORRECT": 4,
                              "BLOCKED": 0}
    assert s["review_open"] == 2 and s["rename_proposals"] == 1 and s["overlaps"] == 1
    assert s["plan"] == {"pending": 1, "marked_applied": 1, "verified": 0}
    assert s["operations_failed"] == 1 and s["labels"] == 1
    assert s["languages"] == {"he": 3, "en": 9, "mixed": 1, "unknown": 1}
    hist = s["confidence_histogram"]
    assert hist["basis"] == "raw" and len(hist["bins"]) == 10
    assert sum(b["count"] for b in hist["bins"]) == 8
    assert hist["bins"][7]["count"] == 2  # 0.74 and 0.78 (REVIEW); 0.82 x4 fall in 0.8-0.9
    assert hist["bins"][8]["count"] == 4
    assert s["last_evaluation"] is None


def test_histogram_switches_to_calibrated(tmp_path):
    s = seeded_settings(tmp_path)
    db = open_db(s.db_path)
    with db.tx() as c:
        c.execute("UPDATE classification_results SET confidence = 0.95 WHERE conversation_id = 'c-un-1'")
    h = services.confidence_histogram(db)
    assert h["basis"] == "calibrated" and h["bins"][9]["count"] == 1 and sum(b["count"] for b in h["bins"]) == 1


def test_status_shape(client):
    s = client.get("/api/status").json()
    assert s["mode"] == "dry_run"
    assert s["embeddings"] == {"model_id": "hashing:v1@512", "local": True}
    assert s["llm"]["configured"] is False and s["calibration_gate"]["open"] is False
    assert s["write_adapter"]["enabled"] is False
    assert s["scheduler"]["enabled"] is False
    assert s["last_import"]["source_name"] == "export.zip"
    assert s["live_sync"]["enabled"] is False and s["live_sync"]["last_run"] is None


def test_projects_list_and_detail(client):
    rows = {p["id"]: p for p in client.get("/api/projects").json()}
    assert len(rows) == 5
    fin = rows[FIN]
    assert fin["conversation_count"] == 3 and fin["purpose"] == "Personal finance" and fin["primary_topics"] == ["RSU", "tax"]
    assert fin["suggested_name"] == "Personal Finance & Investments"
    assert rows[EMPTY]["is_empty"] and rows[HOME]["name_known"] is False
    # no slug known -> no guessed project URL (execution.deep_links never guesses slugs)
    assert fin["deep_link"] is None or fin["deep_link"].startswith("https://chatgpt.com/")
    d = client.get(f"/api/projects/{FIN}").json()
    assert [c["id"] for c in d["representative"]] == ["c-fin-1"] and [c["id"] for c in d["outliers"]] == ["c-fin-3"]
    assert d["name_proposal"]["proposed_name"] == "Personal Finance & Investments"
    assert d["overlaps"][0]["project_b_name"].startswith("Project ")
    assert client.get("/api/projects/nope").status_code == 404


def test_patch_project_keeps_alias(client):
    r = client.patch(f"/api/projects/{FIN}", json={"name": "Money", "sharing_status": "private"}, headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["current_name"] == "Money" and body["aliases"] == ["Finance"] and body["sharing_status"] == "private"
    r = client.patch(f"/api/projects/{HOME}", json={"name": "Home buying"}, headers=H).json()
    assert r["name_known"] is True and r["aliases"] == []  # the placeholder was never a real name
    assert client.patch(f"/api/projects/{FIN}", json={"sharing_status": "public"}, headers=H).status_code == 422


def test_conversations_filters_sort_and_pages(client):
    page = client.get("/api/conversations").json()
    assert page["total"] == 14 and len(page["items"]) == 14
    un = client.get("/api/conversations", params={"project_id": "none"}).json()
    assert un["total"] == 5 and all(i["current_project_id"] is None for i in un["items"])
    rev = client.get("/api/conversations", params={"decision": "REVIEW", "sort": "confidence_desc"}).json()
    assert [i["id"] for i in rev["items"]] == ["c-un-1", "c-un-2"]
    assert rev["items"][0]["target_project_name"] == "Finance" and rev["items"][0]["raw_score"] == 0.78
    assert client.get("/api/conversations", params={"decision": "UNCLASSIFIED"}).json()["total"] == 6
    assert client.get("/api/conversations", params={"language": "he"}).json()["total"] == 3
    assert client.get("/api/conversations", params={"q": "RSU"}).json()["items"][0]["id"] == "c-fin-1"
    assert client.get("/api/conversations", params={"q": "100%_"}).json()["total"] == 0
    p2 = client.get("/api/conversations", params={"limit": 5, "offset": 10, "sort": "title"}).json()
    assert p2["total"] == 14 and len(p2["items"]) == 4
    assert client.get("/api/conversations", params={"decision": "BOGUS"}).status_code == 422
    assert client.get("/api/conversations", params={"sort": "nope"}).status_code == 422


def test_conversation_detail(client):
    d = client.get("/api/conversations/c-un-1").json()
    conv = d["conversation"]
    assert conv["membership_known"] is True and conv["deep_link"] == "https://chatgpt.com/c/c-un-1" or \
        conv["deep_link"].endswith("c-un-1")
    assert [m["role"] for m in d["messages"]] == ["user", "assistant"]
    r = d["result"]
    assert r["decision"] == "REVIEW" and r["target_project_name"] == "Finance" and r["confidence_basis"] == "raw"
    assert r["runner_up_project_name"] == "ProjectX"
    assert r["candidates"][0]["project_name"] == "Finance"
    assert [h["decision"] for h in d["history"]] == ["REVIEW", "NO_CHANGE"]
    assert client.get("/api/conversations/missing").status_code == 404


def test_search_lexical(client):
    items = client.get("/api/search", params={"q": "filament"}).json()["items"]
    assert items and items[0]["id"] in ("c-3d-1", "c-un-2") and items[0]["score"] == 1.0
    assert client.get("/api/search", params={"q": "nothing-matches-this"}).json() == {"items": []}


def test_names_and_decisions(client):
    names = client.get("/api/names").json()
    assert names[0]["project_name"] == "Finance" and names[0]["conversation_count"] == 3
    r = client.post(f"/api/names/{FIN}/decision", json={"action": "approve"}, headers=H).json()
    assert r["status"] == "approved" and r["proposed_name"] == "Personal Finance & Investments"
    r = client.post(f"/api/names/{FIN}/decision", json={"action": "approve", "name": "3D Printer"}, headers=H)
    assert r.status_code == 409  # collides with another project
    r = client.post(f"/api/names/{P3D}/decision", json={"action": "approve", "name": "3D Printing – Bambu"},
                    headers=H).json()
    assert r["status"] == "approved" and r["proposed_name"] == "3D Printing – Bambu"
    assert client.post(f"/api/names/{EMPTY}/decision", json={"action": "reject"}, headers=H).json()["status"] == "rejected"
    assert client.post(f"/api/names/{FIN}/decision", json={"action": "maybe"}, headers=H).status_code == 422
    assert client.get("/api/audit", params={"action": "name.*"}).json()["total"] == 3


def test_overlaps(client):
    ov = client.get("/api/overlaps").json()
    assert len(ov) == 1 and ov[0]["project_a_name"] == "Finance" and ov[0]["relation"] == "overlapping"


def test_review_queue(client):
    q = client.get("/api/review").json()
    assert q["total"] == 2
    first = q["items"][0]
    assert first["conversation"]["id"] == "c-un-1" and first["conversation"]["summary"].startswith("Summary")
    assert all(m["role"] == "user" for m in first["preview"]) and len(first["preview"]) == 1
    assert first["result"]["decision"] == "REVIEW"


def test_plans_detail_and_export(client):
    plans = client.get("/api/plans").json()
    assert plans[0]["id"] == "plan-1" and plans[0]["summary"] == {"moves": 1, "renames": 1}
    d = client.get("/api/plans/plan-1").json()
    move, rename = d["items"]
    assert move["entity_title"] == "Stock options question" and move["to_name"] == "Finance"
    assert move["from_name"] is None and move["deep_link"].endswith("c-un-1") and move["project_deep_link"] is None
    assert rename["from_name"] == "Finance" and rename["to_name"] == "Personal Finance & Investments"
    r = client.get("/api/plans/plan-1/export", params={"format": "csv"})
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert rows[0]["reason"] == "'=cmd|calc"  # spreadsheet formula injection neutralised
    md = client.get("/api/plans/plan-1/export", params={"format": "md"}).text
    assert "## Moves" in md and "[x]" in md
    assert json.loads(client.get("/api/plans/plan-1/export").text)["plan"]["id"] == "plan-1"
    assert client.get("/api/plans/plan-1/export", params={"format": "xml"}).status_code == 422
    assert client.get("/api/plans/nope").status_code == 404


def test_apply_is_refused_in_dry_run(client):
    r = client.post("/api/plans/plan-1/apply", headers=H)
    assert r.status_code == 409
    body = r.json()
    assert body["detail"] and body["reasons"]
    assert client.get("/api/audit", params={"action": "plan.apply_refused"}).json()["total"] >= 1


def test_operations_and_rollback_404(client):
    ops = client.get("/api/operations").json()
    assert ops["total"] == 1 and ops["items"][0]["new_state"] == {"project_id": FIN}
    assert client.post("/api/operations/nope/rollback", headers=H).status_code == 404


def test_audit_pagination(client):
    a = client.get("/api/audit", params={"limit": 1}).json()
    assert a["total"] == 2 and a["items"][0]["action"] == "test.two"
    assert client.get("/api/audit", params={"action": "test.one"}).json()["items"][0]["details"] == {"a": 1}


def test_imports_and_jobs(client):
    imps = client.get("/api/imports").json()
    assert imps[0]["id"] == "imp-1" and imps[0]["stats"] == {}
    assert client.get("/api/jobs").json() == []
    assert client.get("/api/jobs/nope").status_code == 404


def test_calibration_overview(client):
    c = client.get("/api/calibration").json()
    assert c["labels"] == {"total": 1, "by_source": {"review": 1}, "heldout_needed": 200}
    assert c["active_calibrator"] is None and c["runs"] == []


def test_settings_validation(client):
    r = client.put("/api/settings", json={"classification": {"auto_move_threshold": 0.85}}, headers=H)
    assert r.status_code == 422 and "auto_move_threshold" in r.json()["detail"]
    r = client.put("/api/settings", json={"classification": {"review_threshold": 0.96}}, headers=H)
    assert r.status_code == 422  # review threshold must stay below auto-move
    assert client.put("/api/settings", json={"execution": {"dry_run": False}}, headers=H).status_code == 422
    r = client.put("/api/settings", json={"classification": {"auto_move_threshold": 0.95},
                                          "sync": {"interval_minutes": 30}}, headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["classification"]["auto_move_threshold"] == 0.95 and body["sync"]["interval_minutes"] == 30
    assert body["overrides"] == {"classification": {"auto_move_threshold": 0.95}, "sync": {"interval_minutes": 30}}
    assert client.get("/api/settings").json()["classification"]["auto_move_threshold"] == 0.95


def test_settings_never_return_secrets(tmp_path):
    from pydantic import SecretStr

    s = seeded_settings(tmp_path)
    s.organizer.llm.api_key = SecretStr("sk-test-secret-value")
    with TestClient(create_app(s)) as c:
        body = c.get("/api/settings").text
    assert "sk-test-secret-value" not in body and '"api_key_configured":true' in body


def test_stored_override_below_minimum_is_ignored(tmp_path):
    s = seeded_settings(tmp_path)
    db = open_db(s.db_path)
    db.kv_set(services.SETTINGS_OVERRIDES_KEY, {"classification": {"auto_move_threshold": 0.5}})
    assert services.effective_settings(db, s).organizer.classification.auto_move_threshold == 0.90


def test_create_plan_needs_planner(client):
    try:
        services.lazy("execution.planner")
    except services.Unavailable:
        assert client.post("/api/plans", json={}, headers=H).status_code == 503
        return
    r = client.post("/api/plans", json={}, headers=H)
    assert r.status_code == 200 and r.json()["plan_id"]


def test_security_headers(client):
    r = client.get("/api/health")
    assert r.headers["x-frame-options"] == "DENY" and r.headers["referrer-policy"] == "no-referrer"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
