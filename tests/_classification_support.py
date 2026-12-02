"""Helpers for the classification / evaluation tests (synthetic data only)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any

from organizer.classification.confidence_calibrator import (
    Calibrator,
    scoring_fingerprint,
)
from organizer.classification.scoring import validate_weights
from organizer.config import ClassificationCfg
from organizer.llm.base import LLMError, Message, T
from organizer.models import NO_MATCH
from organizer.storage.db import Database, dumps, new_id, utcnow
from organizer.storage.repo import insert_simple_conversation, upsert_project

# A richer, coherent scenario: four projects with several on-topic conversations each.
R_FIN = "g-p-rfin0000000000000000000000000001"
R_PRN = "g-p-rprn0000000000000000000000000002"
R_GDN = "g-p-rgdn0000000000000000000000000003"
R_CAR = "g-p-rcar0000000000000000000000000004"

RICH_PROJECTS = {R_FIN: "Personal Finance", R_PRN: "3D Printing", R_GDN: "Garden", R_CAR: "Car maintenance"}

_TOPICS = {
    R_FIN: [
        ("Stock vesting", "my stock grant vesting schedule and the tax on vesting shares"),
        ("Budget plan", "monthly budget savings plan, expenses and income spreadsheet"),
        ("Tax refund", "tax refund on stock sale capital gains and savings account"),
        ("Pension fund", "pension fund fees, savings and stock index investment"),
    ],
    R_PRN: [
        ("Filament jam", "printer filament jam in the extruder nozzle with PLA"),
        ("First layer", "first layer adhesion on the printer bed with PLA filament"),
        ("Nozzle temp", "nozzle temperature for PETG filament on the printer"),
        ("Bed leveling", "printer bed leveling and nozzle height calibration"),
    ],
    R_GDN: [
        ("Tomato plants", "tomato plants watering schedule and garden soil compost"),
        ("Rose pruning", "pruning roses in the garden and compost for soil"),
        ("Lawn care", "lawn watering, garden soil and seeds in spring"),
        ("Herb garden", "herb garden basil watering and compost soil"),
    ],
    R_CAR: [
        ("Oil change", "car engine oil change interval and oil filter"),
        ("Tire pressure", "car tire pressure and tire rotation schedule"),
        ("Brake pads", "car brake pads squeaking and brake fluid"),
        ("Battery dead", "car battery dead in winter, engine will not start"),
    ],
}


def seed_rich(db: Database) -> dict[str, str]:
    """Seed the rich scenario. Returns {unassigned conversation id: expected project id or NO_MATCH}."""
    for pid, name in RICH_PROJECTS.items():
        upsert_project(db, pid, name)
    for pid, topics in _TOPICS.items():
        for i, (title, text) in enumerate(topics):
            insert_simple_conversation(db, f"r-{pid[4:8]}-{i}", title, pid,
                                       [("user", f"Question about {text}?"), ("assistant", f"Answer on {text}.")])
    unassigned = {
        "u-fin": ("Vesting question", "stock grant vesting tax and savings plan", R_FIN),
        "u-prn": ("Clogged nozzle", "printer nozzle clogged with PLA filament jam", R_PRN),
        "u-gdn": ("Watering", "garden tomato watering and compost soil", R_GDN),
        "u-car": ("Engine oil", "car engine oil filter change interval", R_CAR),
        "u-none": ("Opera tickets", "opera tickets for the symphony orchestra concert hall", NO_MATCH),
    }
    for cid, (title, text, _p) in unassigned.items():
        insert_simple_conversation(db, cid, title, None, [("user", f"Help with {text}"), ("assistant", "Sure.")])
    return {cid: p for cid, (_t, _x, p) in unassigned.items()}


# --------------------------------------------------------------------------- fake LLMs

_ALLOWED = re.compile(r"Allowed ids \(use them exactly\): (.+)")
_MSG_ID = re.compile(r"\[([\w-]+?)-m(\d+)\]")


def allowed_ids(messages: list[Message]) -> list[str]:
    m = _ALLOWED.search(messages[0]["content"])
    return [s.strip() for s in m.group(1).split(",")] if m else []


def conversation_of(messages: list[Message]) -> str | None:
    m = _MSG_ID.search(messages[-1]["content"])
    return m.group(1) if m else None


class RecordingLLM:
    """Async fake LLM: handler(purpose, messages, model) -> dict | Exception. Records every call (incl. model)
    and the maximum number of concurrent calls."""

    def __init__(self, handler: Callable[[str, list[Message], str | None], Any], *, delay: float = 0.0,
                 model_version: str = "fake:recording"):
        self.handler = handler
        self.delay = delay
        self.model_version = model_version
        self.calls: list[dict[str, Any]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def complete_json(self, messages: list[Message], schema: type[T], *, purpose: str,
                            model: str | None = None, temperature: float = 0.0,
                            metadata: dict[str, Any] | None = None) -> T:
        self.calls.append({"purpose": purpose, "messages": messages, "model": model})
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            out = self.handler(purpose, messages, model)
            if isinstance(out, BaseException):
                raise out
            try:
                return schema.model_validate(out)
            except Exception as e:
                raise LLMError(f"{purpose}: invalid") from e
        finally:
            self.in_flight -= 1

    def prompts(self, purpose: str) -> list[str]:
        return ["\n".join(m["content"] for m in c["messages"]) for c in self.calls if c["purpose"] == purpose]


def oracle_handler(truth: dict[str, str], *, verifier_conf: float = 0.95,
                   evidence: bool = True) -> Callable[[str, list[Message], str | None], dict[str, Any]]:
    """Classifier and verifier that both answer `truth[conversation]` (NO_MATCH when unknown/not allowed)."""

    def handler(purpose: str, messages: list[Message], model: str | None) -> dict[str, Any]:
        ids = allowed_ids(messages)
        conv = conversation_of(messages) or ""
        target = truth.get(conv, NO_MATCH)
        if target not in ids:
            target = NO_MATCH
        if purpose == "classify":
            others = [i for i in ids if i != target]
            probs = {target: 0.9, **{o: 0.1 / max(1, len(others)) for o in others}}
            ev = [{"message_id": f"{conv}-m0", "reason": "the user's question"}] if evidence else []
            return {"target_project_id": target, "probabilities": probs, "evidence": ev,
                    "contradictions": [], "reasoning_summary": "matches the project's topics"}
        return {"best_project_id": target, "confidence": verifier_conf, "contradictions": [], "notes": "fits"}

    return handler


# --------------------------------------------------------------------------- gate


HASHING_EMBED = "hashing:v1@512"
HEURISTIC_MODEL = f"heuristic; embed={HASHING_EMBED}"
RECORDING_MODEL = f"fake:recording; embed={HASHING_EMBED}"


def pipeline_fp(model_version: str = RECORDING_MODEL, cfg: ClassificationCfg | None = None) -> str:
    """The scoring fingerprint the classification pipeline computes for this model and default weights."""
    return scoring_fingerprint(model_version, validate_weights({}), cfg or ClassificationCfg())


def record_classification_run(db: Database, fingerprint: str | None) -> str:
    """A succeeded classification run row recording `fingerprint` (test-only)."""
    run_id = new_id("crun")
    stats = {"scoring_fingerprint": fingerprint} if fingerprint else {}
    with db.tx() as c:
        c.execute("INSERT INTO classification_runs (id, started_at, finished_at, status, model_version, stats) "
                  "VALUES (?,?,?,?,?,?)", (run_id, utcnow(), utcnow(), "succeeded", "test", dumps(stats)))
    return run_id


def open_gate(db: Database, *, a: float = 30.0, b: float = -10.0, n: int = 500,
              fingerprint: str | None = None) -> str:
    """Store a passing evaluation run and an active Platt calibrator tied to it (test-only shortcut). The run is
    validated for `fingerprint` (default: the RecordingLLM + hashing embedder pipeline)."""
    run_id = new_id("eval")
    metrics = {"n": n, "ece": 0.01, "precision_auto": 0.995, "precision_auto_ci": [0.98, 0.999], "n_auto": 300}
    config = {"scoring_fingerprint": fingerprint or pipeline_fp()}
    with db.tx() as c:
        c.execute("INSERT INTO evaluation_runs (id, created_at, dataset, split, metrics, reliability, gate_passed, "
                  "gate_reasons, config) VALUES (?,?,?,?,?,?,?,?,?)",
                  (run_id, utcnow(), "default", dumps({}), dumps(metrics), dumps([]), 1, dumps([]),
                   dumps(config)))
    Calibrator("platt", {"a": a, "b": b}, trained_on=n).save(db, evaluation_run_id=run_id, active=True)
    return run_id


def set_all_private(db: Database) -> None:
    with db.tx() as c:
        c.execute("UPDATE projects SET sharing_status = 'private'")
