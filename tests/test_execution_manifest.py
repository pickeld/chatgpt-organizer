"""execution/manifest.py: JSON / Markdown / CSV plan exports."""

from __future__ import annotations

import csv
import io
import json
import re

import pytest
from _exec_helpers import (
    FIN,
    HOME,
    P3D,
    gate_open,
    insert_name_proposal,
    insert_result,
    insert_review,
    items,
    set_sharing,
)
from organizer.execution.executor import mark_item
from organizer.execution.manifest import (
    CSV_COLUMNS,
    csv_cell,
    export_csv,
    export_json,
    export_markdown,
    export_plan,
    md_text,
    plan_item_rows,
)
from organizer.execution.planner import generate_plan
from organizer.storage.db import dumps
from organizer.storage.repo import insert_simple_conversation

FSI, PDI = "\u2068", "\u2069"
EVIL = "[click](https://evil.example) <img src=x> =HYPERLINK(\"x\")"


@pytest.fixture
def plan(seeded_db, settings):
    for p in (FIN, P3D):
        set_sharing(seeded_db, p, "private")
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET metadata = ? WHERE id = ?", (dumps({"slug": "finance"}), FIN))
    insert_simple_conversation(seeded_db, "c-evil", EVIL, None, [("user", "budget question about savings")])
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE", confidence=0.97)
    insert_result(seeded_db, "c-un-5", FIN, "AUTO_MOVE", confidence=0.95)    # Hebrew/English title
    insert_result(seeded_db, "c-evil", FIN, "AUTO_MOVE", confidence=0.93)
    insert_result(seeded_db, "c-un-2", P3D, "AUTO_MOVE", confidence=0.99)
    r = insert_result(seeded_db, "c-fin-3", HOME, "REVIEW", confidence=0.8)  # into the unnamed project
    insert_review(seeded_db, "c-fin-3", r, "accept")
    insert_name_proposal(seeded_db, P3D, "הדפסת תלת מימד – Bambu")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    its = {i["entity_id"]: i for i in items(seeded_db, pid)}
    mark_item(seeded_db, pid, its["c-un-2"]["id"], "marked_applied", actor="user:dana")
    return pid


def test_plan_item_rows(seeded_db, plan):
    rows = {r["entity_id"]: r for r in plan_item_rows(seeded_db, plan)}
    r = rows["c-un-1"]
    assert r["entity_title"] == "Stock options question" and r["from_name"] == "No project"
    assert r["to_name"] == "Finance" and r["project_deep_link"].endswith(f"/g/{FIN}-finance/project")
    assert rows["c-fin-3"]["from_name"] == "Finance" and rows["c-fin-3"]["to_name"].endswith("(name unknown)")
    assert rows["c-fin-3"]["project_deep_link"] is None
    ren = rows[P3D]
    assert ren["kind"] == "rename" and ren["from_name"] == "3D Printer" and ren["to_name"] == "הדפסת תלת מימד – Bambu"


def test_json_export(seeded_db, plan):
    data = json.loads(export_json(seeded_db, plan))
    assert data["plan"]["id"] == plan and isinstance(data["plan"]["summary"], dict)
    assert len(data["items"]) == 6
    assert "הדפסת תלת מימד" in export_json(seeded_db, plan)  # not \u-escaped


def test_markdown_checklist(seeded_db, plan):
    md = export_markdown(seeded_db, plan)
    assert md.startswith(f"# Organization plan `{plan}`")
    assert "Nothing has been changed in your ChatGPT account" in md
    # grouped by target project, with the project link when the slug is known
    assert f"## Move to {FSI}Finance{PDI} ([open project](https://chatgpt.com/g/{FIN}-finance/project))" in md
    assert f"## Move to {FSI}3D Printer{PDI}" in md
    fin_section = md.split("## Move to " + FSI + "Finance")[1].split("##")[0]
    assert fin_section.count("- [ ]") == 3
    assert "[open conversation](https://chatgpt.com/c/c-un-1)" in md
    # Hebrew text is direction-isolated
    assert f"{FSI}Mixed עברית English{PDI}" in md
    assert f"Rename {FSI}3D Printer{PDI} → {FSI}הדפסת תלת מימד – Bambu{PDI}" in md
    # marked item is checked and labelled
    assert "- [x] " + FSI + "Nozzle clog" in md and "**marked applied**" in md
    # untrusted title cannot inject a link or HTML
    assert not re.search(r"(?<!\\)\[click", md) and not re.search(r"(?<!\\)<img", md)
    assert "\\[click\\]" in md and "\\<img" in md


def test_markdown_empty_plan(seeded_db, settings):
    md = export_markdown(seeded_db, generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open))
    assert "Nothing to do" in md


def test_md_text_strips_bidi_controls():
    assert md_text("a\u202eb\nc") == f"{FSI}a b c{PDI}"


def test_csv_export(seeded_db, plan):
    out = export_csv(seeded_db, plan)
    assert out.startswith("\ufeff")
    rows = list(csv.DictReader(io.StringIO(out.lstrip("\ufeff"))))
    assert list(rows[0].keys()) == CSV_COLUMNS and len(rows) == 6
    by = {r["entity_id"]: r for r in rows}
    assert by["c-un-5"]["entity_title"] == "Mixed עברית English"
    assert by["c-un-2"]["status"] == "marked_applied"
    assert by["c-un-1"]["deep_link"] == "https://chatgpt.com/c/c-un-1"
    assert by["c-un-1"]["confidence"] == "0.97"
    assert not export_csv(seeded_db, plan, bom=False).startswith("\ufeff")


@pytest.mark.parametrize("raw,expected", [("=1+1", "'=1+1"), ("+x", "'+x"), ("-2", "'-2"), ("@SUM", "'@SUM"),
                                          ("ok", "ok"), (None, ""), (0.5, "0.5")])
def test_csv_formula_injection(raw, expected):
    assert csv_cell(raw) == expected


def test_export_plan_dispatch(seeded_db, plan):
    content, media, name = export_plan(seeded_db, plan, "md")
    assert media.startswith("text/markdown") and name == f"{plan}.md" and content.startswith("# ")
    with pytest.raises(ValueError):
        export_plan(seeded_db, plan, "xlsx")
    with pytest.raises(LookupError):
        export_plan(seeded_db, "plan_missing", "json")
