"""Test helpers for the execution part: seed results / reviews / names / snapshots and a fake write provider."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from organizer.execution import _provider_protocol as pp
from organizer.storage.db import Database, dumps, new_id, utcnow

FIN = "g-p-fin00000000000000000000000000001"
P3D = "g-p-3dp00000000000000000000000000002"
PRX = "g-p-prx00000000000000000000000000003"
HOME = "g-p-hom00000000000000000000000000004"
EMPTY = "g-p-emp00000000000000000000000000005"

def gate_open(db: Database, settings: Any) -> dict[str, Any]:
    return {"open": True, "reasons": []}


def gate_closed(db: Database, settings: Any) -> dict[str, Any]:
    return {"open": False, "reasons": ["only 0 held-out labels (need 200)"]}


def set_sharing(db: Database, project_id: str, status: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE projects SET sharing_status = ? WHERE id = ?", (status, project_id))


def insert_result(
    db: Database,
    conv_id: str,
    target: str | None,
    decision: str,
    *,
    confidence: float | None = 0.96,
    raw_score: float | None = 0.9,
    runner_up: float | None = 0.02,
    verification: str = "PASS",
    content_hash: str | None = None,
    current: Any = ...,
    created_at: str | None = None,
) -> str:
    conv = db.one("SELECT current_project_id, content_hash FROM conversations WHERE id = ?", (conv_id,))
    assert conv is not None, conv_id
    rid = new_id("res")
    with db.tx() as c:
        c.execute("UPDATE classification_results SET is_latest = 0 WHERE conversation_id = ?", (conv_id,))
        c.execute(
            "INSERT INTO classification_results (id, conversation_id, current_project_id, target_project_id, raw_score, "
            "confidence, runner_up_confidence, evidence, verification_status, decision, content_hash, is_latest, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?)",
            (rid, conv_id, conv["current_project_id"] if current is ... else current, target, raw_score, confidence,
             runner_up, dumps([{"message_id": f"{conv_id}-m0", "reason": "test evidence"}]), verification, decision,
             content_hash or conv["content_hash"], created_at or utcnow()),
        )
    return rid


def insert_review(db: Database, conv_id: str, result_id: str | None, action: str, chosen: str | None = None,
                  *, created_at: str | None = None) -> str:
    did = new_id("rev")
    with db.tx() as c:
        c.execute(
            "INSERT INTO review_decisions (id, conversation_id, result_id, action, chosen_project_id, reviewer, "
            "created_at) VALUES (?,?,?,?,?,?,?)",
            (did, conv_id, result_id, action, chosen, "user:tester", created_at or utcnow()),
        )
    return did


def insert_name_proposal(db: Database, project_id: str, name: str | None, status: str = "approved",
                         profile_version: int = 1) -> str:
    nid = new_id("np")
    cur = db.scalar("SELECT current_name FROM projects WHERE id = ?", (project_id,))
    with db.tx() as c:
        c.execute(
            "INSERT INTO name_proposals (id, project_id, current_name, proposed_name, confidence, evidence, rationale, "
            "status, blocked_reasons, profile_version, created_at, is_latest) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
            (nid, project_id, cur, name, 0.97, dumps(["evidence"]), "clearer", status, dumps([]), profile_version,
             utcnow()),
        )
    return nid


def make_snapshot(db: Database, memberships: dict[str, str | None], *, unknown: tuple[str, ...] = (),
                  created_at: str | None = None) -> str:
    sid = new_id("snap")
    with db.tx() as c:
        c.execute(
            "INSERT INTO snapshots (id, created_at, source, is_complete, conversation_count, project_count, checksum) "
            "VALUES (?,?,?,?,?,?,?)",
            (sid, created_at or utcnow(), "export", 1, len(memberships) + len(unknown), 0, "test"),
        )
        for cid, pid in memberships.items():
            h = c.execute("SELECT content_hash FROM conversations WHERE id = ?", (cid,)).fetchone()[0]
            c.execute("INSERT INTO snapshot_conversations (snapshot_id, conversation_id, content_hash, project_id, "
                      "membership_known) VALUES (?,?,?,?,1)", (sid, cid, h, pid))
        for cid in unknown:
            h = c.execute("SELECT content_hash FROM conversations WHERE id = ?", (cid,)).fetchone()[0]
            c.execute("INSERT INTO snapshot_conversations (snapshot_id, conversation_id, content_hash, project_id, "
                      "membership_known) VALUES (?,?,?,NULL,0)", (sid, cid, h))
    return sid


def items(db: Database, plan_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in db.query("SELECT * FROM plan_items WHERE plan_id = ? ORDER BY seq", (plan_id,))]


def audit_actions(db: Database) -> list[str]:
    return [r[0] for r in db.query("SELECT action FROM audit_log ORDER BY id")]


# --------------------------------------------------------------------------- fake provider


@dataclass
class Caps:
    read: bool = True
    move_conversation: bool = True
    remove_from_project: bool = True
    rename_project: bool = True
    verify: bool = True


@dataclass
class FakeProvider:
    """In-memory ChatGPT account with scriptable failures. Writes verify their postcondition like real adapters."""

    conversations: dict[str, str | None]
    projects: dict[str, dict[str, Any]]
    name: str = "fake-web"
    enabled: bool = True
    capabilities: Caps = field(default_factory=Caps)
    db: Database | None = None                       # to assert the intent was journaled before a write
    fail: dict[str, list[Exception | str]] = field(default_factory=dict)  # method -> queued failures
    writes: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    journal_seen: list[str] = field(default_factory=list)

    def _next_failure(self, method: str) -> Exception | str | None:
        q = self.fail.get(method)
        return q.pop(0) if q else None

    async def list_projects(self) -> list[dict[str, Any]]:
        return [{"id": k, **v} for k, v in self.projects.items()]

    async def list_conversations(self) -> list[dict[str, Any]]:
        return [{"id": k, "project_id": v} for k, v in self.conversations.items()]

    async def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        f = self._next_failure("get_conversation")
        if isinstance(f, Exception):
            raise f
        if conversation_id not in self.conversations:
            return None
        return {"id": conversation_id, "project_id": self.conversations[conversation_id], "membership_known": True}

    async def get_project(self, project_id: str) -> dict[str, Any] | None:
        f = self._next_failure("get_project")
        if isinstance(f, Exception):
            raise f
        p = self.projects.get(project_id)
        return None if p is None else {"id": project_id, **p}

    def _check_journal(self, entity_id: str) -> None:
        if self.db is not None:
            st = self.db.scalar("SELECT status FROM operations WHERE entity_id = ? ORDER BY created_at DESC, rowid DESC "
                                "LIMIT 1", (entity_id,))
            self.journal_seen.append(st)

    async def _write(self, method: str, apply: Any, *args: Any) -> None:
        self._check_journal(args[0])
        self.writes.append((method, args))
        f = self._next_failure(method)
        if f == "apply_then_unknown":
            apply()
            raise pp.UnknownOutcome("timeout after send")
        if f == "lie":
            return  # claims success, changes nothing
        if isinstance(f, Exception):
            raise f
        apply()

    async def move_conversation(self, conversation_id: str, project_id: str) -> None:
        await self._write("move_conversation",
                          lambda: self.conversations.__setitem__(conversation_id, project_id),
                          conversation_id, project_id)

    async def remove_from_project(self, conversation_id: str) -> None:
        await self._write("remove_from_project",
                          lambda: self.conversations.__setitem__(conversation_id, None), conversation_id)

    async def rename_project(self, project_id: str, new_name: str) -> None:
        await self._write("rename_project",
                          lambda: self.projects[project_id].__setitem__("name", new_name), project_id, new_name)


class ManualProvider(FakeProvider):
    """Stand-in for integrations.provider.ManualProvider (detected by class name and by name 'manual')."""


def provider_from_db(db: Database, **kw: Any) -> FakeProvider:
    convs = {r["id"]: r["current_project_id"] for r in db.query("SELECT id, current_project_id FROM conversations")}
    projs = {r["id"]: {"name": r["current_name"], "sharing_status": r["sharing_status"]}
             for r in db.query("SELECT id, current_name, sharing_status FROM projects")}
    return FakeProvider(conversations=convs, projects=projs, db=db, **kw)
