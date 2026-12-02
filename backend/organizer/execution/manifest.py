"""Plan export: JSON (machine), Markdown (human checklist), CSV (spreadsheet).

Conversation titles and project names are untrusted (they come from chat history), so:
* Markdown escapes link/emphasis/HTML syntax and wraps every name in Unicode directional isolates
  (U+2068 ... U+2069) so Hebrew / mixed RTL text does not scramble the surrounding LTR layout;
* CSV neutralises spreadsheet formulas (cells starting with ``= + - @``) and starts with a UTF-8 BOM by default
  so Excel opens Hebrew correctly.

:func:`plan_item_rows` builds the API's ``PlanItemRow`` shape (``PlanItem`` + ``entity_title``, ``from_name``,
``to_name``, ``project_deep_link``) and is shared by the API and the exports.
"""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any

from ..storage.db import Database, loads
from ._common import MARKED_APPLIED, VERIFIED, item_dict, project_names
from .deep_links import project_link_from_db

FORMATS = {
    "json": "application/json",
    "md": "text/markdown; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
}
CSV_COLUMNS = [
    "seq", "status", "kind", "entity_id", "entity_title", "from_value", "from_name", "to_value", "to_name",
    "confidence", "reason", "deep_link", "project_deep_link", "status_reason", "idempotency_key", "item_id",
]

_FSI, _PDI = "\u2068", "\u2069"
_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>|#!~{}])")
_CTRL = re.compile(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def get_plan(db: Database, plan_id: str) -> dict[str, Any]:
    row = db.one("SELECT * FROM plans WHERE id = ?", (plan_id,))
    if row is None:
        raise LookupError(f"plan {plan_id} not found")
    plan = dict(row)
    plan["summary"] = loads(plan.get("summary"), {})
    plan["config"] = loads(plan.get("config"), {})
    return plan


def _display_name(names: dict[str, tuple[str, bool]], pid: str | None) -> str:
    if not pid:
        return "No project"
    name, known = names.get(pid, (pid, False))
    return name if known else f"{name} (name unknown)"


def plan_item_rows(db: Database, plan_id: str) -> list[dict[str, Any]]:
    """Plan items enriched for display (API ``PlanItemRow``)."""
    names = project_names(db)
    titles = {r["id"]: r["title"] for r in db.query(
        "SELECT c.id, c.title FROM conversations c JOIN plan_items pi ON pi.entity_id = c.id "
        "WHERE pi.plan_id = ? AND pi.kind = 'move'", (plan_id,))}
    out: list[dict[str, Any]] = []
    for row in db.query("SELECT * FROM plan_items WHERE plan_id = ? ORDER BY seq", (plan_id,)):
        it = item_dict(row)
        assert it is not None
        if it["kind"] == "move":
            it["entity_title"] = titles.get(it["entity_id"]) or it["entity_id"]
            it["from_name"] = _display_name(names, it["from_value"])
            it["to_name"] = _display_name(names, it["to_value"])
            it["project_deep_link"] = project_link_from_db(db, it["to_value"])
        else:
            it["entity_title"] = _display_name(names, it["entity_id"])
            it["from_name"] = it["from_value"]
            it["to_name"] = it["to_value"]
            it["project_deep_link"] = project_link_from_db(db, it["entity_id"])
        out.append(it)
    return out


# --------------------------------------------------------------------------- JSON


def export_json(db: Database, plan_id: str) -> str:
    return json.dumps({"plan": get_plan(db, plan_id), "items": plan_item_rows(db, plan_id)},
                      ensure_ascii=False, indent=2, sort_keys=True, default=str)


# --------------------------------------------------------------------------- Markdown


def md_text(text: Any) -> str:
    """Escape untrusted text for inline Markdown and isolate its direction (Hebrew-safe)."""
    s = _CTRL.sub(" ", "" if text is None else str(text)).strip()
    s = _MD_SPECIAL.sub(r"\\\1", s)
    return f"{_FSI}{s}{_PDI}"


def _md_link(label: str, url: str | None) -> str:
    # Our links are built from validated ids (deep_links), but never trust a stored value blindly.
    if not url or not url.startswith("https://chatgpt.com/") or any(ch in url for ch in " ()<>[]"):
        return ""
    return f"[{label}]({url})"


def _checkbox(status: str) -> str:
    return "[x]" if status in (VERIFIED, MARKED_APPLIED) else "[ ]"


def _status_note(it: dict[str, Any]) -> str:
    if it["status"] == "pending":
        return ""
    note = f" · **{it['status'].replace('_', ' ')}**"
    if it.get("status_reason"):
        note += f" ({md_text(it['status_reason'])})"
    return note


def _conf(v: Any) -> str:
    return "" if v is None else f" · confidence {float(v):.2f}"


def export_markdown(db: Database, plan_id: str) -> str:
    """A checklist grouped by target project, with deep links."""
    plan = get_plan(db, plan_id)
    rows = plan_item_rows(db, plan_id)
    summary = plan.get("summary") or {}
    lines: list[str] = [f"# Organization plan `{plan_id}`", ""]
    lines.append(f"- Created: {plan['created_at']}")
    lines.append(f"- Mode: {'dry run (manual)' if plan['mode'] == 'dry_run' else 'live'}")
    lines.append(f"- Status: {plan['status']}")
    moves = [r for r in rows if r["kind"] == "move"]
    renames = [r for r in rows if r["kind"] == "rename"]
    lines.append(f"- Items: {len(rows)} ({len(moves)} moves, {len(renames)} renames)")
    if summary.get("overflow"):
        lines.append(f"- Not in this batch: {summary['overflow']} more item(s) "
                     f"(max {summary.get('max_operations_per_batch')} per plan); generate a new plan afterwards")
    lines.append("")
    if plan["mode"] == "dry_run":
        lines += [
            "> Nothing has been changed in your ChatGPT account. Open each link, make the change by hand, then",
            "> mark the item as applied. The next import verifies it.",
            "",
        ]
    if not rows:
        lines += ["Nothing to do: every conversation is where it belongs.", ""]

    groups: dict[str, list[dict[str, Any]]] = {}
    for r in moves:
        groups.setdefault(r["to_value"] or "", []).append(r)
    for target in sorted(groups, key=lambda t: (groups[t][0]["to_name"].casefold(), t)):
        items = groups[target]
        first = items[0]
        heading = f"## Move to {md_text(first['to_name'])}"
        if link := _md_link("open project", first.get("project_deep_link")):
            heading += f" ({link})"
        lines += [heading, ""]
        for r in items:
            line = (f"- {_checkbox(r['status'])} {md_text(r['entity_title'])} — from {md_text(r['from_name'])}")
            if link := _md_link("open conversation", r.get("deep_link")):
                line += f" · {link}"
            line += _conf(r.get("confidence"))
            line += f" · {md_text(r.get('reason') or '')}"
            line += _status_note(r)
            lines.append(line)
        lines.append("")
    if renames:
        lines += ["## Project renames", ""]
        for r in renames:
            line = (f"- {_checkbox(r['status'])} Rename {md_text(r['from_name'])} → {md_text(r['to_name'])}")
            if link := _md_link("open project", r.get("deep_link") or r.get("project_deep_link")):
                line += f" · {link}"
            line += _conf(r.get("confidence"))
            line += _status_note(r)
            lines.append(line)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------- CSV


def csv_cell(v: Any) -> str:
    """Stringify and neutralise spreadsheet formula injection."""
    if v is None:
        return ""
    s = str(v)
    if s and s[0] in "=+-@\t\r":
        s = "'" + s
    return s


def export_csv(db: Database, plan_id: str, *, bom: bool = True) -> str:
    get_plan(db, plan_id)  # raises LookupError for an unknown plan
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    for r in plan_item_rows(db, plan_id):
        row = {**r, "item_id": r["id"]}
        w.writerow([csv_cell(row.get(c)) for c in CSV_COLUMNS])
    return ("\ufeff" if bom else "") + buf.getvalue()


def export_plan(db: Database, plan_id: str, fmt: str) -> tuple[str, str, str]:
    """``(content, media_type, filename)`` for ``fmt`` in json | md | csv."""
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    content = {"json": export_json, "md": export_markdown, "csv": export_csv}[fmt](db, plan_id)
    return content, FORMATS[fmt], f"{plan_id}.{fmt}"
