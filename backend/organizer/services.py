"""Service layer: the ONE implementation behind the HTTP API, the CLI and the MCP server.

Read paths are plain SQL over the shared schema (`storage/migrations`). Everything that classifies, plans or
writes delegates to the module contracts in docs/ARCHITECTURE.md. Those modules are imported lazily, so this
file imports (and its read paths work) even before every part of the system is installed.

Functions return plain JSON-able dicts in the shapes documented in docs/API.md and raise `ServiceError`
subclasses that the API maps to HTTP status codes (the CLI and MCP turn them into messages).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import csv
import importlib
import inspect
import io
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable
from functools import lru_cache
from importlib import metadata
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import Settings
from .models import Decision, SharingStatus
from .storage.db import Database, dumps, loads, utcnow

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None

SETTINGS_OVERRIDES_KEY = "settings_overrides"
AUTO_MOVE_HARD_MINIMUM = 0.90  # user requirement (spec §1, §7): never configurable below this
DECISIONS = [d.value for d in Decision]
LANGUAGES = ["he", "en", "mixed", "unknown"]
PLAN_MARK_STATUSES = {"marked_applied", "skipped", "pending"}
REVIEW_ACTIONS = {"accept", "choose", "no_match", "skip"}
CONVERSATION_SORTS = {"updated_desc", "confidence_desc", "title"}
MAX_PAGE = 500


# --------------------------------------------------------------------------- errors


class ServiceError(Exception):
    """Base error; `status` is the HTTP status the API answers with."""

    status = 400

    def __init__(self, detail: str, **extra: Any):
        super().__init__(detail)
        self.detail = detail
        self.extra = extra


class NotFound(ServiceError):
    status = 404


class Conflict(ServiceError):
    status = 409


class Invalid(ServiceError):
    status = 422


class Unavailable(ServiceError):
    """A module this feature needs is not installed (yet)."""

    status = 503

    def __init__(self, module: str):
        super().__init__(f"feature unavailable: module organizer.{module} is not installed")
        self.module = module


class CoolingDown(ServiceError):
    """A remembered upstream rate limit is still active: answered locally with 429 and `Retry-After`."""

    status = 429

    def __init__(self, detail: str, retry_after_seconds: int, retry_at: str):
        super().__init__(detail, retry_at=retry_at)
        self.headers = {"Retry-After": str(max(1, int(retry_after_seconds)))}


class Refused(ServiceError):
    """The executor (or rollback) refused; `reasons` lists every failed condition."""

    status = 409

    def __init__(self, detail: str, reasons: list[str]):
        super().__init__(detail, reasons=reasons)
        self.reasons = reasons


def lazy(module: str) -> Any:
    """Import `organizer.<module>`; `Unavailable` when that module itself is missing.

    A missing *dependency inside* an installed module still raises the original ImportError (a real bug).
    """
    full = f"organizer.{module}"
    try:
        return importlib.import_module(full)
    except ModuleNotFoundError as e:
        if e.name and (full == e.name or full.startswith(e.name + ".")):
            raise Unavailable(module) from e
        raise


def module_available(module: str) -> bool:
    try:
        lazy(module)
    except Unavailable:
        return False
    return True


def as_dict(v: Any) -> dict[str, Any]:
    """Normalise a contract return value (Pydantic model, dataclass-like or dict) to a dict."""
    if v is None:
        return {}
    if isinstance(v, BaseModel):
        return v.model_dump(mode="json")
    if isinstance(v, dict):
        return v
    if hasattr(v, "__dict__"):
        return {k: val for k, val in vars(v).items() if not k.startswith("_")}
    return {"value": v}


def version() -> str:
    try:
        return metadata.version("chatgpt-organizer")
    except metadata.PackageNotFoundError:  # pragma: no cover - running from a source tree without install
        return os.environ.get("ORGANIZER_VERSION", "0.0.0")


def _page(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(int(limit), MAX_PAGE)), max(0, int(offset))


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# --------------------------------------------------------------------------- settings overrides


class ClassificationOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_threshold: float | None = Field(None, ge=0.0, le=1.0)
    minimum_candidate_margin: float | None = Field(None, ge=0.0, le=1.0)
    auto_move_threshold: float | None = Field(
        None, ge=AUTO_MOVE_HARD_MINIMUM, le=1.0,
        description="Hard minimum 0.90 (user requirement); lower values are rejected.",
    )


class SyncOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interval_minutes: int | None = Field(None, ge=5, le=7 * 24 * 60)


class SettingsUpdate(BaseModel):
    """Body of PUT /api/settings: the only runtime-tunable settings."""

    model_config = ConfigDict(extra="forbid")
    classification: ClassificationOverrides | None = None
    sync: SyncOverrides | None = None


def _clean_overrides(raw: Any) -> dict[str, dict[str, Any]]:
    try:
        upd = SettingsUpdate.model_validate(raw or {})
    except ValidationError:
        log.warning("ignoring invalid stored settings overrides")
        return {}
    out: dict[str, dict[str, Any]] = {}
    for section in ("classification", "sync"):
        sub = getattr(upd, section)
        if sub is not None:
            vals = {k: v for k, v in sub.model_dump().items() if v is not None}
            if vals:
                out[section] = vals
    return out


def get_overrides(db: Database) -> dict[str, dict[str, Any]]:
    return _clean_overrides(db.kv_get(SETTINGS_OVERRIDES_KEY, {}))


def apply_overrides(base: Settings, overrides: dict[str, dict[str, Any]]) -> Settings:
    s = base.model_copy(deep=True)
    for section, vals in overrides.items():
        setattr(s.organizer, section, getattr(s.organizer, section).model_copy(update=vals))
    # Defence in depth: whatever config.yaml says, the hard minimum holds.
    if s.organizer.classification.auto_move_threshold < AUTO_MOVE_HARD_MINIMUM:
        log.warning("auto_move_threshold below 0.90 in config; clamped to 0.90")
        s.organizer.classification.auto_move_threshold = AUTO_MOVE_HARD_MINIMUM
    return s


def effective_settings(db: Database, base: Settings) -> Settings:
    """`base` (config.yaml + env) with the overrides saved through PUT /api/settings."""
    return apply_overrides(base, get_overrides(db))


def settings_view(db: Database, settings: Settings) -> dict[str, Any]:
    """Effective `organizer` config without secrets, plus the stored overrides."""
    org = settings.organizer.model_dump(mode="json", exclude={"llm": {"api_key"}, "embeddings": {"api_key"}})
    org["llm"]["api_key_configured"] = bool(
        settings.organizer.llm.api_key and settings.organizer.llm.api_key.get_secret_value())
    org["embeddings"]["api_key_configured"] = bool(
        settings.organizer.embeddings.api_key and settings.organizer.embeddings.api_key.get_secret_value())
    org["overrides"] = get_overrides(db)
    return org


def update_settings(db: Database, base: Settings, update: SettingsUpdate | dict[str, Any], *,
                    actor: str) -> Settings:
    """Validate and store overrides; returns the new effective settings. Raises Invalid."""
    try:
        upd = update if isinstance(update, SettingsUpdate) else SettingsUpdate.model_validate(update)
    except ValidationError as e:
        raise Invalid(_validation_message(e)) from e
    current = get_overrides(db)
    merged = {k: dict(v) for k, v in current.items()}
    for section in ("classification", "sync"):
        sub = getattr(upd, section)
        if sub is not None:
            merged.setdefault(section, {}).update({k: v for k, v in sub.model_dump().items() if v is not None})
    merged = {k: v for k, v in merged.items() if v}
    eff = apply_overrides(base, merged)
    c = eff.organizer.classification
    if c.review_threshold >= c.auto_move_threshold:
        raise Invalid(f"review_threshold ({c.review_threshold}) must be below auto_move_threshold "
                      f"({c.auto_move_threshold})")
    db.kv_set(SETTINGS_OVERRIDES_KEY, merged)
    db.audit(actor, "settings.update", "settings", None, {"overrides": merged})
    return eff


def _validation_message(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        parts.append(f"{loc}: {err.get('msg')}")
    return "; ".join(parts) or "invalid settings"


# --------------------------------------------------------------------------- links & names


@lru_cache(maxsize=1)
def _deep_links_module() -> Any | None:
    try:
        return lazy("execution.deep_links")
    except Unavailable:
        return None


_SAFE_LINK = re.compile(r"^https://chatgpt\.com/[A-Za-z0-9/_-]+$")


def conversation_link(conv_id: str) -> str | None:
    """``https://chatgpt.com/c/<id>`` for a valid id; None for an id that is not URL safe (imported ids are
    untrusted: a crafted one must never become a link, e.g. in the Markdown checklist)."""
    mod = _deep_links_module()
    if mod is None:
        return None
    try:
        link = str(mod.conversation_link(conv_id))
    except Exception:  # noqa: BLE001 - invalid id: no link rather than an unvalidated one
        log.debug("deep_links.conversation_link refused an id")
        return None
    return link if _SAFE_LINK.match(link) else None


def project_link(project_id: str, slug: str | None) -> str | None:
    """Project page URL, only when the real slug is known (from a user-supplied project URL); never guessed."""
    mod = _deep_links_module()
    if mod is None:
        return None
    try:
        link = mod.project_link(project_id, None, slug=slug)
    except Exception:  # noqa: BLE001 - invalid id or slug: no link
        log.debug("deep_links.project_link refused an id")
        return None
    return str(link) if link and _SAFE_LINK.match(str(link)) else None


def _slug_of(metadata_json: str | None) -> str | None:
    meta = loads(metadata_json, {}) or {}
    slug = meta.get("url_slug") or meta.get("slug")
    return slug if isinstance(slug, str) and slug else None


def _project_slugs(db: Database) -> dict[str, str | None]:
    return {r["id"]: _slug_of(r["metadata"]) for r in db.query("SELECT id, metadata FROM projects")}


def _project_names(db: Database) -> dict[str, str]:
    return {r["id"]: r["current_name"] for r in db.query("SELECT id, current_name FROM projects")}


# --------------------------------------------------------------------------- latest results

# A result row `r` from a live sync preview run (classification.results.provisional_sql: a primary-key lookup).
_PROVISIONAL = ("(r.run_id IS NOT NULL AND COALESCE((SELECT pr.provisional FROM classification_runs pr "
                "WHERE pr.id = r.run_id), 0) = 1)")

# One row per conversation: its latest classification result. SQLite returns the bare columns of the row
# holding MAX(created_at) within each group.
_LATEST = (
    "latest AS (SELECT r.*, MAX(r.created_at) AS _mx, " + _PROVISIONAL + " AS _provisional "
    "FROM classification_results r WHERE r.is_latest = 1 GROUP BY r.conversation_id)"
)

_CONV_SELECT = (
    "SELECT c.id, c.title, c.current_project_id, cp.current_name AS current_project_name, c.language, "
    "c.created_at, c.updated_at, c.message_count, c.summary, l.decision, l.target_project_id, "
    "tp.current_name AS target_project_name, l.confidence, l.raw_score, l.verification_status, "
    "l._provisional AS provisional "
    "FROM conversations c "
    "LEFT JOIN projects cp ON cp.id = c.current_project_id "
    "LEFT JOIN latest l ON l.conversation_id = c.id "
    "LEFT JOIN projects tp ON tp.id = l.target_project_id "
)


def _conv_row(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "title": r["title"],
        "current_project_id": r["current_project_id"],
        "current_project_name": r["current_project_name"],
        "language": r["language"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        "message_count": r["message_count"],
        "decision": r["decision"],
        "target_project_id": r["target_project_id"],
        "target_project_name": r["target_project_name"],
        "confidence": r["confidence"],
        "raw_score": r["raw_score"],
        "verification_status": r["verification_status"],
        "provisional": bool(r["provisional"]),
        "deep_link": conversation_link(r["id"]),
    }


def _result_dict(r: sqlite3.Row, names: dict[str, str]) -> dict[str, Any]:
    candidates = loads(r["candidates"], []) or []
    for c in candidates:
        if isinstance(c, dict):
            c["project_name"] = names.get(c.get("project_id") or "")
    return {
        "id": r["id"],
        "run_id": r["run_id"],
        "conversation_id": r["conversation_id"],
        "current_project_id": r["current_project_id"],
        "current_project_name": names.get(r["current_project_id"] or ""),
        "target_project_id": r["target_project_id"],
        "target_project_name": names.get(r["target_project_id"] or ""),
        "raw_score": r["raw_score"],
        "calibrated_confidence": r["confidence"],
        "confidence_basis": "calibrated" if r["confidence"] is not None else "raw",
        "runner_up_project_id": r["runner_up_project_id"],
        "runner_up_project_name": names.get(r["runner_up_project_id"] or ""),
        "runner_up_confidence": r["runner_up_confidence"],
        "candidates": candidates,
        "features": loads(r["features"], {}) or {},
        "verification_status": r["verification_status"],
        "verifier_notes": r["verifier_notes"] or "",
        "evidence": loads(r["evidence"], []) or [],
        "contradictions": loads(r["contradictions"], []) or [],
        "reasoning_summary": r["reasoning_summary"] or "",
        "decision": r["decision"],
        "decision_reasons": loads(r["decision_reasons"], []) or [],
        "profile_version": r["profile_version"],
        "model_version": r["model_version"] or "",
        "calibrator_id": r["calibrator_id"],
        "content_hash": r["content_hash"],
        "created_at": r["created_at"],
        "provisional": bool(r["_provisional"]),
    }


# --------------------------------------------------------------------------- stats


def get_stats(db: Database, settings: Settings) -> dict[str, Any]:
    """Dashboard counts (docs/API.md `Stats`). Real counts only."""
    p = db.one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(name_known = 1), 0) AS named, "
        "COALESCE(SUM(NOT EXISTS (SELECT 1 FROM conversations c WHERE c.current_project_id = projects.id "
        "AND c.missing_in_source = 0)), 0) AS empty FROM projects"
    )
    c = db.one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(current_project_id IS NOT NULL), 0) AS assigned, "
        "COALESCE(SUM(current_project_id IS NULL AND membership_known = 1), 0) AS unassigned, "
        "COALESCE(SUM(current_project_id IS NULL AND membership_known = 0), 0) AS unknown, "
        "COALESCE(SUM(analyzed_hash IS NOT NULL), 0) AS analyzed "
        "FROM conversations WHERE missing_in_source = 0"
    )
    assert p is not None and c is not None
    decisions = dict.fromkeys(DECISIONS, 0)
    classified = 0
    for r in db.query(
        f"WITH {_LATEST} SELECT l.decision, COUNT(*) AS n FROM latest l "  # noqa: S608
        "JOIN conversations c ON c.id = l.conversation_id WHERE c.missing_in_source = 0 GROUP BY l.decision"
    ):
        decisions[r["decision"]] = r["n"]
        classified += r["n"]
    languages = dict.fromkeys(LANGUAGES, 0)
    for r in db.query(
        "SELECT COALESCE(language, 'unknown') AS lang, COUNT(*) AS n FROM conversations "
        "WHERE missing_in_source = 0 GROUP BY lang"
    ):
        key = r["lang"] if r["lang"] in languages else "unknown"
        languages[key] += r["n"]

    plan = plan_counts(db)

    last_eval = db.one("SELECT created_at, metrics, gate_passed FROM evaluation_runs ORDER BY created_at DESC LIMIT 1")
    return {
        "projects_total": p["total"],
        "projects_named": p["named"],
        "projects_unnamed": p["total"] - p["named"],
        "projects_empty": p["empty"],
        "conversations_total": c["total"],
        "assigned": c["assigned"],
        "unassigned": c["unassigned"],
        "membership_unknown": c["unknown"],
        "analyzed": c["analyzed"],
        "classified": classified,
        "unclassified": max(0, c["total"] - classified),
        "decisions": decisions,
        "rename_proposals": db.scalar(
            "SELECT COUNT(*) FROM name_proposals WHERE is_latest = 1 AND proposed_name IS NOT NULL "
            "AND status IN ('review', 'auto_eligible', 'approved')"),
        "overlaps": db.scalar("SELECT COUNT(*) FROM overlaps WHERE is_latest = 1 AND relation != 'distinct'"),
        "review_open": review_queue(db, limit=1, offset=0)["total"],
        "plan": plan,
        "operations_failed": db.scalar("SELECT COUNT(*) FROM operations WHERE status IN ('failed', 'unknown')"),
        "labels": db.scalar("SELECT COUNT(*) FROM labels"),
        "languages": languages,
        "confidence_histogram": confidence_histogram(db),
        "last_evaluation": None if last_eval is None else {
            "created_at": last_eval["created_at"],
            "metrics": loads(last_eval["metrics"], {}),
            "gate_passed": bool(last_eval["gate_passed"]),
        },
    }


def plan_counts(db: Database) -> dict[str, int]:
    """Dashboard plan progress across organize plans: ``pending`` = open items of the current (newest
    non-superseded) organize plan; ``marked_applied`` / ``verified`` = items in that state in ANY organize plan,
    superseded ones included (regenerating a plan does not undo the user's marks, and verification still runs on
    them). Manual rollback plans are not counted."""
    out = {"pending": 0, "marked_applied": 0, "verified": 0}
    current = db.one("SELECT id FROM plans WHERE kind = 'organize' AND status != 'superseded' "
                     "ORDER BY created_at DESC, rowid DESC LIMIT 1")
    if current is not None:
        out["pending"] = int(db.scalar("SELECT COUNT(*) FROM plan_items WHERE plan_id = ? AND status = 'pending'",
                                       (current["id"],)) or 0)
    for r in db.query("SELECT i.status, COUNT(*) AS n FROM plan_items i JOIN plans p ON p.id = i.plan_id "
                      "WHERE p.kind = 'organize' AND i.status IN ('marked_applied', 'verified') GROUP BY i.status"):
        out[r["status"]] = int(r["n"])
    return out


def confidence_histogram(db: Database, bins: int = 10) -> dict[str, Any]:
    """10 bins over the latest results: calibrated confidence when any exists, else the raw score."""
    calibrated = db.scalar(f"WITH {_LATEST} SELECT COUNT(*) FROM latest WHERE confidence IS NOT NULL") or 0  # noqa: S608
    col = "confidence" if calibrated else "raw_score"
    counts = [0] * bins
    for (v,) in db.query(f"WITH {_LATEST} SELECT {col} FROM latest WHERE {col} IS NOT NULL"):  # noqa: S608
        idx = min(bins - 1, max(0, int(float(v) * bins)))
        counts[idx] += 1
    return {
        "basis": "calibrated" if calibrated else "raw",
        "bins": [{"lo": round(i / bins, 2), "hi": round((i + 1) / bins, 2), "count": counts[i]} for i in range(bins)],
    }


# --------------------------------------------------------------------------- status


def embedder_info(settings: Settings) -> dict[str, Any]:
    """Which embedder the pipeline uses, without loading a model just to answer."""
    try:
        from .llm import factory

        c = settings.organizer.embeddings
        for key, emb in factory._embedder_cache.items():  # noqa: SLF001 - already-built instance, if any
            if key.startswith(f"{c.provider}:{c.model}:"):
                mid = str(emb.model_id)
                return {"model_id": mid, "local": mid.startswith(("fastembed:", "hashing:"))}
    except Exception:  # noqa: BLE001
        log.debug("embedder cache lookup failed", exc_info=True)
    c = settings.organizer.embeddings
    llm_key = settings.organizer.llm.api_key
    key = c.api_key or (llm_key if c.base_url == settings.organizer.llm.base_url else None)
    remote_ok = bool(c.base_url and c.model) and (c.provider == "ollama" or bool(key and key.get_secret_value()))
    if c.provider == "hashing":
        return {"model_id": "hashing:v1@512", "local": True}
    if c.provider == "fastembed" or not remote_ok:
        model = c.model if c.provider == "fastembed" and c.model else c.local_fallback_model
        return {"model_id": f"fastembed:{model}", "local": True}
    label = "ollama" if c.provider == "ollama" else "openrouter"
    return {"model_id": f"{label}:{c.model}" + (f"@{c.dimensions}" if c.dimensions else ""),
            "local": c.provider == "ollama"}


def gate_status(db: Database, settings: Settings) -> dict[str, Any]:
    try:
        gate = lazy("evaluation.gate")
    except Unavailable:
        return {"open": False, "reasons": ["evaluation module not installed: calibration gate closed"]}
    res = as_dict(gate.release_gate_status(db, settings))
    return {"open": bool(res.get("open")), "reasons": list(res.get("reasons") or [])}


def write_adapter_status(settings: Settings) -> dict[str, Any]:
    fallback = {
        "name": "manual",
        "enabled": False,
        "kill_switch": not settings.web_adapter.enabled,
        "capabilities": {"read": True, "move_conversation": False, "rename_project": False},
        "reason": "no authorized write adapter; dry-run manifest only",
    }
    try:
        provider = lazy("integrations.provider")
    except Unavailable:
        return fallback
    fn = getattr(provider, "capabilities_report", None)
    if fn is None:
        return fallback
    try:
        return {**fallback, **as_dict(fn(settings))}
    except Exception:  # noqa: BLE001 - status must always answer
        log.warning("capabilities_report failed", exc_info=True)
        return fallback


def last_import(db: Database) -> dict[str, Any] | None:
    r = db.one("SELECT id, imported_at, source_name, status FROM imports ORDER BY imported_at DESC LIMIT 1")
    return None if r is None else dict(r)


def get_status(db: Database, settings: Settings, scheduler: dict[str, Any] | None = None) -> dict[str, Any]:
    from .llm.factory import llm_status

    if scheduler is None:
        scheduler = {
            "enabled": False,
            "interval_minutes": settings.organizer.sync.interval_minutes,
            "next_run": None,
            "next_run_reason": None,
            "last_run": last_job_run(db, "sync"),
        }
    return {
        "version": version(),
        "mode": "dry_run" if settings.organizer.execution.dry_run else "live",
        "llm": llm_status(settings),
        "embeddings": embedder_info(settings),
        "calibration_gate": gate_status(db, settings),
        "write_adapter": write_adapter_status(settings),
        "scheduler": scheduler,
        "last_import": last_import(db),
        "live_sync": live_sync_status(db, settings),
    }


def live_sync_status(db: Database, settings: Settings) -> dict[str, Any]:
    """`LiveSyncStatus` (docs/API.md): local state only, never a credential."""
    fallback = {"enabled": settings.live_sync.enabled, "configured": False, "auth_mode": settings.live_sync.auth_mode,
                "probe_modes": [], "last_run": None, "retry_at": None,
                "last_probe": {"bearer_only": None, "session_context": None}, "paused": False, "running": None,
                "classification_revision": None, "next_run": None, "backlog": None}
    try:
        return as_dict(lazy("discovery.chatgpt_sync").live_sync_status(db, settings))
    except Unavailable:
        return fallback
    except Exception:  # noqa: BLE001 - status must always answer
        log.warning("live sync status failed", extra={"error_type": "live_sync_status"})
        return fallback


def last_job_run(db: Database, kind: str) -> dict[str, Any] | None:
    r = db.one("SELECT created_at, started_at, finished_at, status FROM jobs WHERE kind = ? "
               "ORDER BY created_at DESC LIMIT 1", (kind,))
    if r is None:
        return None
    return {"at": r["finished_at"] or r["started_at"] or r["created_at"], "status": r["status"]}


# --------------------------------------------------------------------------- projects


def _project_row(r: sqlite3.Row, aliases: list[str], proposal_name: str | None) -> dict[str, Any]:
    prof = loads(r["semantic_profile"], {}) or {}
    count = r["conversation_count"]
    return {
        "id": r["id"],
        "current_name": r["current_name"],
        "name_known": bool(r["name_known"]),
        "suggested_name": r["suggested_name"] or proposal_name,
        "conversation_count": count,
        "profile_confidence": r["profile_confidence"],
        "profile_version": r["profile_version"],
        "is_empty": count == 0,
        "is_ambiguous": bool(prof.get("is_ambiguous", False)),
        "sharing_status": r["sharing_status"],
        "purpose": prof.get("purpose"),
        "primary_topics": list(prof.get("primary_topics") or []),
        "aliases": aliases,
        "deep_link": project_link(r["id"], _slug_of(r["metadata"])),
    }


_PROJECT_SELECT = (
    "SELECT p.*, (SELECT COUNT(*) FROM conversations c WHERE c.current_project_id = p.id "
    "AND c.missing_in_source = 0) AS conversation_count FROM projects p"
)


def _aliases(db: Database, project_id: str | None = None) -> dict[str, list[dict[str, str]]]:
    sql = "SELECT project_id, alias, source FROM project_aliases"
    params: tuple[Any, ...] = ()
    if project_id:
        sql += " WHERE project_id = ?"
        params = (project_id,)
    out: dict[str, list[dict[str, str]]] = {}
    for r in db.query(sql + " ORDER BY created_at", params):
        out.setdefault(r["project_id"], []).append({"alias": r["alias"], "source": r["source"]})
    return out


def _latest_proposed_names(db: Database) -> dict[str, str]:
    return {
        r["project_id"]: r["proposed_name"]
        for r in db.query("SELECT project_id, proposed_name FROM name_proposals WHERE is_latest = 1 "
                          "AND proposed_name IS NOT NULL AND status NOT IN ('rejected', 'keep') "
                          "ORDER BY created_at")
    }


def list_projects(db: Database) -> list[dict[str, Any]]:
    aliases = _aliases(db)
    proposals = _latest_proposed_names(db)
    rows = db.query(_PROJECT_SELECT + " ORDER BY p.name_known DESC, p.current_name COLLATE NOCASE")
    return [_project_row(r, [a["alias"] for a in aliases.get(r["id"], [])], proposals.get(r["id"])) for r in rows]


def _require_project(db: Database, project_id: str) -> sqlite3.Row:
    r = db.one(_PROJECT_SELECT + " WHERE p.id = ?", (project_id,))
    if r is None:
        raise NotFound(f"project {project_id} not found")
    return r


def get_project(db: Database, project_id: str) -> dict[str, Any]:
    r = _require_project(db, project_id)
    aliases = _aliases(db, project_id).get(project_id, [])
    return _project_row(r, [a["alias"] for a in aliases], _latest_proposed_names(db).get(project_id))


def project_detail(db: Database, project_id: str) -> dict[str, Any]:
    r = _require_project(db, project_id)
    aliases = _aliases(db, project_id).get(project_id, [])
    proposal = next(iter(list_names(db, project_id=project_id)), None)
    row = _project_row(r, [a["alias"] for a in aliases], (proposal or {}).get("proposed_name"))
    profile = loads(r["semantic_profile"], None)
    rep_ids = list((profile or {}).get("representative_conversation_ids") or [])
    out_ids = list((profile or {}).get("outlier_conversation_ids") or [])
    return {
        "project": row,
        "profile": profile,
        "aliases": aliases,
        "representative": _conv_rows_by_ids(db, rep_ids),
        "outliers": _conv_rows_by_ids(db, out_ids),
        "name_proposal": proposal,
        "overlaps": list_overlaps(db, project_id=project_id),
    }


def _conv_rows_by_ids(db: Database, ids: list[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = {r["id"]: r for r in db.query(f"WITH {_LATEST} {_CONV_SELECT} WHERE c.id IN ({marks})", ids)}  # noqa: S608
    return [_conv_row(rows[i]) for i in ids if i in rows]


class ProjectUpdate(BaseModel):
    """PATCH /api/projects/{id}: facts the user knows and the export lacks."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(None, min_length=1, max_length=200)
    instructions: str | None = Field(None, max_length=20000)
    sharing_status: SharingStatus | None = None


def update_project(db: Database, project_id: str, update: ProjectUpdate, *, actor: str) -> dict[str, Any]:
    """Record user-provided project facts. A changed known name keeps the previous one as an alias."""
    cur = _require_project(db, project_id)
    changes: dict[str, Any] = {}
    now = utcnow()
    meta = loads(cur["metadata"], {}) or {}
    meta_before = dict(meta)
    with db.tx() as c:
        if update.name is not None:
            name = update.name.strip()
            if not name:
                raise Invalid("name must not be blank")
            # User provenance, also for an explicit same-value edit: a live sync then never overrides the name.
            meta["name_source"] = "user"
            if name != cur["current_name"] or not cur["name_known"]:
                meta["name_updated_at"] = now
                if cur["name_known"] and name != cur["current_name"]:
                    c.execute("INSERT OR IGNORE INTO project_aliases (project_id, alias, source, created_at) "
                              "VALUES (?,?,?,?)", (project_id, cur["current_name"], "previous_name", now))
                if cur["name_known"]:
                    c.execute("UPDATE projects SET current_name = ? WHERE id = ?", (name, project_id))
                else:  # first real name we learn: it is also the original name
                    c.execute("UPDATE projects SET original_name = ?, current_name = ?, name_known = 1 WHERE id = ?",
                              (name, name, project_id))
                changes["name"] = {"from": cur["current_name"] if cur["name_known"] else None, "to": name}
        if update.instructions is not None:
            c.execute("UPDATE projects SET instructions = ? WHERE id = ?", (update.instructions, project_id))
            meta["instructions_source"] = "user"
            changes["instructions"] = "updated"
        if update.sharing_status is not None:
            c.execute("UPDATE projects SET sharing_status = ? WHERE id = ?", (update.sharing_status.value, project_id))
            changes["sharing_status"] = {"from": cur["sharing_status"], "to": update.sharing_status.value}
        if meta != meta_before:
            c.execute("UPDATE projects SET metadata = ? WHERE id = ?", (dumps(meta), project_id))
    if changes:
        db.audit(actor, "project.update", "project", project_id, changes)
    if "name" in changes:
        _retire_stale_names(db, [project_id])
    return get_project(db, project_id)


def _retire_stale_names(db: Database, project_ids: list[str] | None = None) -> int:
    """Name proposals made for a name the project no longer has are retired (see project_namer)."""
    try:
        namer = lazy("intelligence.project_namer")
    except Unavailable:
        return 0
    return int(namer.retire_stale_proposals(db, project_ids))


def apply_project_metadata(db: Database, entries: list[dict[str, Any]], *, actor: str) -> dict[str, Any]:
    importer = lazy("integrations.export_importer")
    res = as_dict(importer.apply_project_metadata(db, entries, actor=actor))
    _retire_stale_names(db)  # supplied names make proposals for the old (or unknown) names stale
    return {"updated": res.get("updated", 0), "created": res.get("created", 0), "errors": list(res.get("errors") or [])}


# --------------------------------------------------------------------------- conversations


class ConversationFilters(BaseModel):
    q: str | None = None
    project_id: str | None = None       # "none" = unassigned (membership known), "unknown" = membership unknown
    decision: str | None = None         # a Decision, or "UNCLASSIFIED"
    language: str | None = None
    limit: int = 50
    offset: int = 0
    sort: str = "updated_desc"


def list_conversations(db: Database, filters: ConversationFilters | None = None) -> dict[str, Any]:
    f = filters or ConversationFilters()
    if f.sort not in CONVERSATION_SORTS:
        raise Invalid(f"sort must be one of {sorted(CONVERSATION_SORTS)}")
    limit, offset = _page(f.limit, f.offset)
    where = ["c.missing_in_source = 0"]
    params: list[Any] = []
    if f.q:
        like = _like(f.q.strip())
        where.append("(c.title LIKE ? ESCAPE '\\' OR c.summary LIKE ? ESCAPE '\\' OR c.id = ?)")
        params += [like, like, f.q.strip()]
    if f.project_id:
        if f.project_id == "none":  # same definition as stats.unassigned
            where.append("c.current_project_id IS NULL AND c.membership_known = 1")
        elif f.project_id == "unknown":  # same definition as stats.membership_unknown
            where.append("c.current_project_id IS NULL AND c.membership_known = 0")
        else:
            where.append("c.current_project_id = ?")
            params.append(f.project_id)
    if f.decision:
        d = f.decision.upper()
        if d == "UNCLASSIFIED":
            where.append("l.id IS NULL")
        elif d in DECISIONS:
            where.append("l.decision = ?")
            params.append(d)
        else:
            raise Invalid(f"decision must be one of {DECISIONS + ['UNCLASSIFIED']}")
    if f.language:
        if f.language == "unknown":
            where.append("(c.language IS NULL OR c.language = 'unknown')")
        else:
            where.append("c.language = ?")
            params.append(f.language)
    order = {
        "updated_desc": "COALESCE(c.updated_at, c.created_at) DESC, c.id",
        "confidence_desc": "COALESCE(l.confidence, l.raw_score) DESC NULLS LAST, c.id",
        "title": "c.title COLLATE NOCASE, c.id",
    }[f.sort]
    w = " AND ".join(where)
    total = db.scalar(
        f"WITH {_LATEST} SELECT COUNT(*) FROM conversations c LEFT JOIN latest l ON l.conversation_id = c.id "  # noqa: S608
        f"WHERE {w}", params)
    rows = db.query(f"WITH {_LATEST} {_CONV_SELECT} WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?",  # noqa: S608
                    [*params, limit, offset])
    return {"total": total, "items": [_conv_row(r) for r in rows]}


def _messages(db: Database, conv_id: str, *, role: str | None = None, limit: int | None = None,
              clip_chars: int | None = None) -> list[dict[str, Any]]:
    sql = ("SELECT id, role, text, created_at, position, content_type FROM messages "
           "WHERE conversation_id = ? AND on_active_branch = 1")
    params: list[Any] = [conv_id]
    if role:
        sql += " AND role = ?"
        params.append(role)
    sql += " ORDER BY position, created_at"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    out = []
    for r in db.query(sql, params):
        text = r["text"]
        if clip_chars and len(text) > clip_chars:
            text = text[:clip_chars] + "…"
        out.append({"id": r["id"], "role": r["role"], "text": text, "created_at": r["created_at"],
                    "position": r["position"], "content_type": r["content_type"]})
    return out


def conversation_detail(db: Database, conv_id: str) -> dict[str, Any]:
    r = db.one(f"WITH {_LATEST} {_CONV_SELECT} WHERE c.id = ?", (conv_id,))  # noqa: S608
    if r is None:
        raise NotFound(f"conversation {conv_id} not found")
    extra = db.one("SELECT summary, primary_intent, topics, entities, branch_count, is_archived, membership_known, "
                   "content_hash FROM conversations WHERE id = ?", (conv_id,))
    assert extra is not None
    detail = {
        **_conv_row(r),
        "summary": extra["summary"],
        "primary_intent": extra["primary_intent"],
        "topics": loads(extra["topics"], []) or [],
        "entities": loads(extra["entities"], []) or [],
        "branch_count": extra["branch_count"],
        "is_archived": None if extra["is_archived"] is None else bool(extra["is_archived"]),
        "membership_known": bool(extra["membership_known"]),
        "content_hash": extra["content_hash"],
    }
    names = _project_names(db)
    results = db.query(f"SELECT r.*, {_PROVISIONAL} AS _provisional FROM classification_results r "  # noqa: S608
                       "WHERE r.conversation_id = ? ORDER BY r.created_at DESC, r.is_latest DESC LIMIT 50", (conv_id,))
    history = [_result_dict(x, names) for x in results]
    latest = next((h for h, x in zip(history, results, strict=True) if x["is_latest"]), None)
    return {"conversation": detail, "messages": _messages(db, conv_id), "result": latest, "history": history}


def search(db: Database, settings: Settings, q: str, *, limit: int = 20) -> dict[str, Any]:
    """Semantic (vector store) + lexical search, fused with reciprocal rank fusion."""
    q = (q or "").strip()
    if not q:
        return {"items": []}
    limit = max(1, min(int(limit), 100))
    k = 60.0
    scores: dict[str, float] = {}

    like = _like(q)
    lexical = db.query(
        "SELECT c.id FROM conversations c WHERE c.missing_in_source = 0 AND (c.title LIKE ? ESCAPE '\\' "
        "OR c.summary LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id "
        "AND m.on_active_branch = 1 AND m.text LIKE ? ESCAPE '\\')) "
        "ORDER BY (c.title LIKE ? ESCAPE '\\') DESC, COALESCE(c.updated_at, c.created_at) DESC LIMIT ?",
        (like, like, like, like, limit * 3),
    )
    for rank, r in enumerate(lexical):
        scores[r["id"]] = scores.get(r["id"], 0.0) + 1.0 / (k + rank + 1)

    try:
        vs_mod = lazy("indexing.vector_store")
        from .llm.factory import make_embedder

        embedder = make_embedder(settings)
        vec = embedder.embed([q], kind="query")[0]
        hits = vs_mod.VectorStore(db).search("conversation", vec, model=embedder.model_id, k=limit * 3)
        for rank, (cid, _sim) in enumerate(hits):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank + 1)
    except Unavailable:
        pass
    except Exception:  # noqa: BLE001 - semantic search is best effort; lexical still answers
        log.warning("semantic search failed; lexical results only", exc_info=True)

    top = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    rows = {r["id"]: r for r in _conv_rows_by_ids(db, [cid for cid, _ in top])}
    best = top[0][1] if top else 1.0
    return {"items": [{**rows[cid], "score": round(s / best, 4)} for cid, s in top if cid in rows]}


# --------------------------------------------------------------------------- names & overlaps


def _name_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "project_id": r["project_id"],
        "current_name": r["current_name"],
        "proposed_name": r["proposed_name"],
        "confidence": r["confidence"] if r["confidence"] is not None else 0.0,
        "calibrated_confidence": r["calibrated_confidence"],
        "evidence": loads(r["evidence"], []) or [],
        "rationale": r["rationale"] or "",
        "status": r["status"],
        "blocked_reasons": loads(r["blocked_reasons"], []) or [],
        "created_at": r["created_at"],
    }


def list_names(db: Database, *, project_id: str | None = None) -> list[dict[str, Any]]:
    sql = ("SELECT n.*, p.current_name AS project_name, (SELECT COUNT(*) FROM conversations c "
           "WHERE c.current_project_id = n.project_id AND c.missing_in_source = 0) AS conversation_count "
           "FROM name_proposals n JOIN projects p ON p.id = n.project_id WHERE n.is_latest = 1")
    params: tuple[Any, ...] = ()
    if project_id:
        sql += " AND n.project_id = ?"
        params = (project_id,)
    sql += " ORDER BY (n.proposed_name IS NULL), n.confidence DESC, n.created_at DESC"
    return [{**_name_dict(r), "project_name": r["project_name"], "conversation_count": r["conversation_count"]}
            for r in db.query(sql, params)]


def name_decision(db: Database, project_id: str, action: str, *, name: str | None = None,
                  actor: str) -> dict[str, Any]:
    """Approve or reject a rename proposal. Approval only queues a plan item; nothing is renamed here."""
    if action not in ("approve", "reject"):
        raise Invalid("action must be 'approve' or 'reject'")
    proj = _require_project(db, project_id)
    row = db.one("SELECT * FROM name_proposals WHERE project_id = ? AND is_latest = 1 "
                 "ORDER BY created_at DESC LIMIT 1", (project_id,))
    new_name = name.strip() if name else None
    if name is not None and not new_name:
        raise Invalid("name must not be blank")
    if new_name and len(new_name) > 200:
        raise Invalid("name is too long (max 200 characters)")
    stale = row is not None and row["current_name"] != proj["current_name"]
    if action == "approve":
        if stale and not new_name:
            raise Conflict(f"the proposal was made for the name {row['current_name']!r}, but the project is now "
                           f"called {proj['current_name']!r}: run naming again, or pass `name`")
        final = new_name or (row["proposed_name"] if row else None)
        if not final:
            raise Invalid("nothing to approve: no proposed name; pass `name`")
        if (other := _name_taken(db, project_id, final)) is not None:
            raise Conflict(f"the name {final!r} is already used by project {other!r} "
                           "(its name, an alias or an approved rename)")
    now = utcnow()
    with db.tx() as c:
        if stale and action == "approve":  # a user name for the current name: start a fresh proposal
            c.execute("UPDATE name_proposals SET is_latest = 0 WHERE project_id = ?", (project_id,))
            row = None
        if row is None:
            if action == "reject":
                raise NotFound(f"no name proposal for project {project_id}")
            pid = f"np_{os.urandom(8).hex()}"
            c.execute(
                "INSERT INTO name_proposals (id, project_id, current_name, proposed_name, confidence, evidence, "
                "rationale, status, blocked_reasons, profile_version, created_at, is_latest) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
                (pid, project_id, proj["current_name"], new_name, None, dumps([]), "provided by the user",
                 "approved", dumps([]), proj["profile_version"], now),
            )
            prop_id = pid
        else:
            prop_id = row["id"]
            if action == "approve":
                c.execute("UPDATE name_proposals SET status = 'approved', proposed_name = ? WHERE id = ?",
                          (new_name or row["proposed_name"], prop_id))
            else:
                c.execute("UPDATE name_proposals SET status = 'rejected' WHERE id = ?", (prop_id,))
    db.audit(actor, f"name.{action}", "project", project_id,
             {"proposal_id": prop_id, "name": new_name or (row["proposed_name"] if row else None)})
    r = db.one("SELECT * FROM name_proposals WHERE id = ?", (prop_id,))
    assert r is not None
    return _name_dict(r)


def _name_key(name: str) -> str:
    try:
        return str(lazy("intelligence.project_namer").normalise_name(name))
    except Unavailable:
        return " ".join(re.sub(r"[\W_]+", " ", name.casefold()).split())


def _name_taken(db: Database, project_id: str, name: str) -> str | None:
    """Display name of another project already using `name` (normalised): its current name, one of its aliases,
    or an approved rename not applied yet. None when free."""
    key = _name_key(name)
    for r in db.query("SELECT id, current_name FROM projects WHERE id != ?", (project_id,)):
        if _name_key(r["current_name"]) == key:
            return str(r["current_name"])
    for r in db.query("SELECT a.alias, p.current_name FROM project_aliases a JOIN projects p ON p.id = a.project_id "
                      "WHERE a.project_id != ?", (project_id,)):
        if _name_key(r["alias"]) == key:
            return str(r["current_name"])
    for r in db.query("SELECT n.proposed_name, p.current_name FROM name_proposals n JOIN projects p "
                      "ON p.id = n.project_id WHERE n.project_id != ? AND n.is_latest = 1 AND n.status = 'approved' "
                      "AND n.proposed_name IS NOT NULL", (project_id,)):
        if _name_key(r["proposed_name"]) == key:
            return str(r["current_name"])
    return None


def list_overlaps(db: Database, *, project_id: str | None = None) -> list[dict[str, Any]]:
    sql = ("SELECT o.*, pa.current_name AS a_name, pb.current_name AS b_name FROM overlaps o "
           "JOIN projects pa ON pa.id = o.project_a JOIN projects pb ON pb.id = o.project_b WHERE o.is_latest = 1")
    params: tuple[Any, ...] = ()
    if project_id:
        sql += " AND (o.project_a = ? OR o.project_b = ?)"
        params = (project_id, project_id)
    sql += " ORDER BY o.similarity DESC"
    return [{
        "id": r["id"],
        "project_a": r["project_a"],
        "project_b": r["project_b"],
        "project_a_name": r["a_name"],
        "project_b_name": r["b_name"],
        "similarity": r["similarity"],
        "relation": r["relation"],
        "suggestion": r["suggestion"] or "",
        "evidence": loads(r["evidence"], {}) or {},
        "created_at": r["created_at"],
    } for r in db.query(sql, params)]


# --------------------------------------------------------------------------- review


def _review_where() -> str:
    """Open REVIEW results: no accept / choose / no_match on this result, on a result with the same content (a
    replaced preview, a re-run), or (decisions without a result) since this result was created."""
    return (
        "l.decision = 'REVIEW' AND c.missing_in_source = 0 AND NOT EXISTS (SELECT 1 FROM review_decisions d "
        "WHERE d.conversation_id = c.id AND d.action != 'skip' AND (d.result_id = l.id "
        "OR (d.result_id IS NULL AND d.created_at >= l.created_at) "
        "OR EXISTS (SELECT 1 FROM classification_results r2 WHERE r2.id = d.result_id "
        "AND r2.content_hash = l.content_hash)))"
    )


def review_queue(db: Database, *, limit: int = 50, offset: int = 0, preview: bool = False) -> dict[str, Any]:
    """Open REVIEW results (no accept/choose/no_match decision since); skipped items sort last."""
    limit, offset = _page(limit, offset)
    w = _review_where()
    total = db.scalar(f"WITH {_LATEST} SELECT COUNT(*) FROM latest l JOIN conversations c ON c.id = l.conversation_id "  # noqa: S608
                      f"WHERE {w}")
    if not preview:
        ids = db.query(
            f"WITH {_LATEST} SELECT l.conversation_id FROM latest l JOIN conversations c ON c.id = l.conversation_id "  # noqa: S608
            f"WHERE {w} ORDER BY EXISTS (SELECT 1 FROM review_decisions s WHERE s.conversation_id = c.id "
            "AND s.action = 'skip' AND s.created_at >= l.created_at), COALESCE(l.confidence, l.raw_score) DESC, c.id "
            "LIMIT ? OFFSET ?", (limit, offset))
        return {"total": total, "items": [{"conversation_id": r[0]} for r in ids]}
    rows = db.query(
        f"WITH {_LATEST} {_CONV_SELECT} WHERE {w} ORDER BY EXISTS (SELECT 1 FROM review_decisions s "  # noqa: S608
        "WHERE s.conversation_id = c.id AND s.action = 'skip' AND s.created_at >= l.created_at), "
        "COALESCE(l.confidence, l.raw_score) DESC, c.id LIMIT ? OFFSET ?", (limit, offset))
    names = _project_names(db)
    items = []
    for r in rows:
        res = db.one(f"SELECT r.*, {_PROVISIONAL} AS _provisional FROM classification_results r "  # noqa: S608
                     "WHERE r.conversation_id = ? AND r.is_latest = 1 ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
                     (r["id"],))
        assert res is not None
        items.append({
            "conversation": {**_conv_row(r), "summary": r["summary"]},
            "result": _result_dict(res, names),
            "preview": _messages(db, r["id"], role="user", limit=3, clip_chars=400),
        })
    return {"total": total, "items": items}


def submit_review(db: Database, conversation_id: str, action: str, *, project_id: str | None = None,
                  note: str | None = None, reviewer: str, result_id: str | None = None) -> dict[str, Any]:
    """Record a review decision. With `result_id`, `Conflict` (409) when that result is no longer current."""
    if action not in REVIEW_ACTIONS:
        raise Invalid(f"action must be one of {sorted(REVIEW_ACTIONS)}")
    if db.one("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)) is None:
        raise NotFound(f"conversation {conversation_id} not found")
    if action == "choose":
        if not project_id:
            raise Invalid("action 'choose' needs project_id")
        _require_project(db, project_id)
    labels = lazy("evaluation.labels")
    try:
        res = as_dict(labels.submit_review(db, conversation_id, action, project_id=project_id, reviewer=reviewer,
                                           note=note, result_id=result_id))
    except labels.StaleResult as e:
        raise Conflict(str(e), result_id=result_id) from None
    nxt = next((i["conversation_id"] for i in review_queue(db, limit=2)["items"]
                if i["conversation_id"] != conversation_id), None)
    return {"ok": True, "label_id": res.get("label_id"), "next_conversation_id": nxt}


# --------------------------------------------------------------------------- plans


def _plan_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {"id": r["id"], "created_at": r["created_at"], "mode": r["mode"], "status": r["status"],
            "snapshot_id": r["snapshot_id"], "summary": loads(r["summary"], {}) or {}}


def list_plans(db: Database) -> list[dict[str, Any]]:
    return [_plan_dict(r) for r in db.query("SELECT * FROM plans ORDER BY created_at DESC LIMIT 200")]


def _require_plan(db: Database, plan_id: str) -> sqlite3.Row:
    r = db.one("SELECT * FROM plans WHERE id = ?", (plan_id,))
    if r is None:
        raise NotFound(f"plan {plan_id} not found")
    return r


def _plan_item_row(r: sqlite3.Row, names: dict[str, str], titles: dict[str, str | None],
                   slugs: dict[str, str | None] | None = None) -> dict[str, Any]:
    if r["kind"] == "move":
        entity_title = titles.get(r["entity_id"])
        from_name = names.get(r["from_value"] or "") if r["from_value"] else None
        to_name = names.get(r["to_value"] or "") if r["to_value"] else None
        target = r["to_value"]
    else:
        entity_title = names.get(r["entity_id"])
        from_name, to_name = r["from_value"], r["to_value"]
        target = r["entity_id"]
    return {
        "id": r["id"],
        "plan_id": r["plan_id"],
        "seq": r["seq"],
        "kind": r["kind"],
        "entity_id": r["entity_id"],
        "from_value": r["from_value"],
        "to_value": r["to_value"],
        "confidence": r["confidence"],
        "reason": r["reason"] or "",
        "evidence": loads(r["evidence"], []) or [],
        "idempotency_key": r["idempotency_key"],
        "deep_link": r["deep_link"] or (conversation_link(r["entity_id"]) if r["kind"] == "move" else None),
        "status": r["status"],
        "marked_at": r["marked_at"],
        "verified_at": r["verified_at"],
        "operation_id": r["operation_id"],
        "entity_title": entity_title,
        "from_name": from_name,
        "to_name": to_name,
        "project_deep_link": project_link(target, (slugs or {}).get(target)) if target else None,
    }


def _plan_items(db: Database, plan_id: str, item_id: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM plan_items WHERE plan_id = ?"
    params: list[Any] = [plan_id]
    if item_id:
        sql += " AND id = ?"
        params.append(item_id)
    rows = db.query(sql + " ORDER BY seq", params)
    names = _project_names(db)
    conv_ids = [r["entity_id"] for r in rows if r["kind"] == "move"]
    titles: dict[str, str | None] = {}
    for i in range(0, len(conv_ids), 500):
        chunk = conv_ids[i:i + 500]
        for t in db.query(f"SELECT id, title FROM conversations WHERE id IN ({','.join('?' * len(chunk))})",  # noqa: S608
                          chunk):
            titles[t["id"]] = t["title"]
    slugs = _project_slugs(db)
    return [_plan_item_row(r, names, titles, slugs) for r in rows]


def plan_detail(db: Database, plan_id: str) -> dict[str, Any]:
    r = _require_plan(db, plan_id)
    plan = {**_plan_dict(r), "config": loads(r["config"], {}) or {}}
    return {"plan": plan, "items": _plan_items(db, plan_id)}


def create_plan(db: Database, settings: Settings, *, actor: str) -> str:
    _retire_stale_names(db)  # never plan a rename approved for a name the project no longer has
    planner = lazy("execution.planner")
    return str(planner.generate_plan(db, settings, actor=actor))


def mark_plan_item(db: Database, plan_id: str, item_id: str, status: str, *, actor: str) -> dict[str, Any]:
    if status not in PLAN_MARK_STATUSES:
        raise Invalid(f"status must be one of {sorted(PLAN_MARK_STATUSES)}")
    _require_plan(db, plan_id)
    if not _plan_items(db, plan_id, item_id):
        raise NotFound(f"plan item {item_id} not found in plan {plan_id}")
    executor = lazy("execution.executor")
    try:
        executor.mark_item(db, plan_id, item_id, status, actor=actor)
    except (ValueError, LookupError) as e:
        raise Conflict(str(e)) from e
    return _plan_items(db, plan_id, item_id)[0]


def _csv_safe(v: Any) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s  # no spreadsheet formula injection


def export_plan(db: Database, plan_id: str, fmt: str = "json") -> tuple[str, str, str]:
    """Render a plan as (content, media type, file name)."""
    detail = plan_detail(db, plan_id)
    plan, items = detail["plan"], detail["items"]
    if fmt == "json":
        return json.dumps(detail, ensure_ascii=False, indent=2), "application/json", f"{plan_id}.json"
    if fmt == "csv":
        buf = io.StringIO()
        cols = ["seq", "kind", "status", "entity_id", "entity_title", "from_name", "to_name", "confidence",
                "deep_link", "project_deep_link", "reason", "id"]
        w = csv.writer(buf)
        w.writerow(cols)
        for it in items:
            w.writerow([_csv_safe(it.get(c)) for c in cols])
        return buf.getvalue(), "text/csv", f"{plan_id}.csv"
    if fmt == "md":
        lines = [
            f"# Organization plan {plan_id}",
            "",
            f"Created {plan['created_at']} · mode **{plan['mode']}** · status {plan['status']}",
            "",
            "Dry-run manifest: apply each item by hand in ChatGPT, then mark it as applied. The next import",
            "verifies it.",
            "",
        ]
        for kind, heading in (("move", "Moves"), ("rename", "Renames")):
            sel = [i for i in items if i["kind"] == kind]
            if not sel:
                continue
            lines += [f"## {heading}", ""]
            for it in sel:
                box = "x" if it["status"] in ("marked_applied", "verified") else " "
                conf = f" ({it['confidence']:.2f})" if isinstance(it.get("confidence"), int | float) else ""
                title = _md_escape(it.get("entity_title") or it["entity_id"])
                if kind == "move":
                    link = it.get("deep_link")
                    label = f"[{title}]({link})" if isinstance(link, str) and _SAFE_LINK.match(link) else title
                    lines.append(f"- [{box}] {label} → **{_md_escape(it.get('to_name') or '')}**"
                                 f"{conf} · {it['status']}")
                else:
                    lines.append(f"- [{box}] **{_md_escape(it.get('from_name') or '')}** → "
                                 f"**{_md_escape(it.get('to_name') or '')}**{conf} · {it['status']}")
            lines.append("")
        return "\n".join(lines), "text/markdown", f"{plan_id}.md"
    raise Invalid("format must be json, md or csv")


def _md_escape(s: str) -> str:
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", s.replace("\n", " "))


def await_result(value: Any) -> Any:
    """Run a coroutine to completion from sync code, also when called inside a running event loop."""
    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)  # type: ignore[arg-type]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, value).result()  # type: ignore[arg-type]


def apply_plan(db: Database, settings: Settings, plan_id: str, *, actor: str) -> dict[str, Any]:
    """The ONLY apply path (API, CLI, MCP): executor + provider + policy engine. Raises Refused."""
    _require_plan(db, plan_id)
    try:
        executor = lazy("execution.executor")
        provider_mod = lazy("integrations.provider")
    except Unavailable as e:
        reasons = [f"organizer.{e.module} is not installed: no execution path", "dry-run manifest only"]
        db.audit(actor, "plan.apply_refused", "plan", plan_id, {"reasons": reasons})
        raise Refused("plan cannot be applied", reasons) from e
    provider = provider_mod.get_write_provider(settings)
    try:
        result = await_result(executor.apply_plan(db, settings, plan_id, provider, actor=actor))
    except Exception as e:
        reasons = getattr(e, "reasons", None)
        if reasons is not None:
            reasons = [str(r) for r in reasons]
            db.audit(actor, "plan.apply_refused", "plan", plan_id, {"reasons": reasons})
            raise Refused(str(e.args[0]) if e.args and isinstance(e.args[0], str) else "apply refused",
                          reasons) from e
        raise
    return as_dict(result)


# --------------------------------------------------------------------------- operations & audit


def _operation_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "idempotency_key": r["idempotency_key"],
        "plan_item_id": r["plan_item_id"],
        "operation_type": r["operation_type"],
        "entity_id": r["entity_id"],
        "adapter": r["adapter"],
        "previous_state": loads(r["previous_state"], None),
        "new_state": loads(r["new_state"], None),
        "status": r["status"],
        "rollback_status": r["rollback_status"],
        "error": r["error"],
        "created_at": r["created_at"],
        "executed_at": r["executed_at"],
        "verified_at": r["verified_at"],
    }


def list_operations(db: Database, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    limit, offset = _page(limit, offset)
    total = db.scalar("SELECT COUNT(*) FROM operations")
    rows = db.query("SELECT * FROM operations ORDER BY created_at DESC, id LIMIT ? OFFSET ?", (limit, offset))
    return {"total": total, "items": [_operation_dict(r) for r in rows]}


def get_operation(db: Database, operation_id: str) -> dict[str, Any]:
    r = db.one("SELECT * FROM operations WHERE id = ?", (operation_id,))
    if r is None:
        raise NotFound(f"operation {operation_id} not found")
    return _operation_dict(r)


def rollback(db: Database, settings: Settings, operation_id: str, *, actor: str) -> dict[str, Any]:
    """Roll back one operation through execution.rollback (same provider/policy path). Raises Refused."""
    get_operation(db, operation_id)
    try:
        rb = lazy("execution.rollback")
        provider_mod = lazy("integrations.provider")
    except Unavailable as e:
        raise Refused("rollback unavailable", [f"organizer.{e.module} is not installed"]) from e
    provider = provider_mod.get_write_provider(settings)
    try:
        res = as_dict(await_result(rb.rollback_operation(db, settings, operation_id, provider, actor=actor)))
    except Exception as e:
        reasons = getattr(e, "reasons", None)
        if reasons is not None or isinstance(e, ValueError | LookupError | PermissionError | NotImplementedError):
            rs = [str(r) for r in reasons] if reasons is not None else [str(e) or type(e).__name__]
            db.audit(actor, "operation.rollback_refused", "operation", operation_id, {"reasons": rs})
            raise Refused("rollback refused", rs) from e
        raise
    if res.get("status") in ("conflict", "failed", "unknown"):
        detail = res.get("error") or (res.get("conflict") or {}).get("reason") or res["status"]
        raise Refused(f"rollback {res['status']}", [str(detail)])
    out = get_operation(db, operation_id)
    out["rollback"] = {k: res.get(k) for k in ("status", "instruction")}
    return out


def list_audit(db: Database, *, limit: int = 50, offset: int = 0, action: str | None = None) -> dict[str, Any]:
    limit, offset = _page(limit, offset)
    where, params = "", []
    if action:
        if action.endswith("*"):
            where = " WHERE action LIKE ? ESCAPE '\\'"
            params.append(_like(action[:-1])[1:])  # prefix match
        else:
            where = " WHERE action = ?"
            params.append(action)
    total = db.scalar("SELECT COUNT(*) FROM audit_log" + where, params)  # noqa: S608
    rows = db.query("SELECT * FROM audit_log" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",  # noqa: S608
                    [*params, limit, offset])
    return {"total": total, "items": [
        {"id": r["id"], "ts": r["ts"], "actor": r["actor"], "action": r["action"], "entity_type": r["entity_type"],
         "entity_id": r["entity_id"], "details": loads(r["details"], {}) or {}} for r in rows]}


# --------------------------------------------------------------------------- imports & jobs


def list_imports(db: Database) -> list[dict[str, Any]]:
    return [{
        "id": r["id"], "source_name": r["source_name"], "imported_at": r["imported_at"], "status": r["status"],
        "snapshot_id": r["snapshot_id"], "stats": loads(r["stats"], {}) or {},
        "missing_fields": loads(r["missing_fields"], {}) or {}, "error": r["error"],
    } for r in db.query("SELECT * FROM imports ORDER BY imported_at DESC LIMIT 200")]


def job_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {"id": r["id"], "kind": r["kind"], "status": r["status"], "stage": r["stage"], "progress": r["progress"],
            "message": r["message"], "created_at": r["created_at"], "started_at": r["started_at"],
            "finished_at": r["finished_at"], "error": r["error"], "result": loads(r["result"], None)}


def list_jobs(db: Database, *, limit: int = 50) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), MAX_PAGE))
    return [job_dict(r) for r in db.query("SELECT * FROM jobs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                          (limit,))]


def get_job(db: Database, job_id: str) -> dict[str, Any]:
    r = db.one("SELECT * FROM jobs WHERE id = ?", (job_id,))
    if r is None:
        raise NotFound(f"job {job_id} not found")
    return job_dict(r)


def import_and_process(db: Database, settings: Settings, path: Path, *, actor: str,
                       source_name: str | None = None, pipeline: bool = True,
                       progress: Progress = None) -> dict[str, Any]:
    """Import an export file, verify marked plan items against the new snapshot, then run the pipeline."""
    importer = lazy("integrations.export_importer")

    def sub(lo: float, hi: float) -> Progress:
        if progress is None:
            return None
        return lambda f, m: progress(lo + (hi - lo) * max(0.0, min(1.0, f)), m)

    imp_hi = 0.3 if pipeline else 0.9
    res = as_dict(importer.import_export(db, path, actor=actor, progress=sub(0.0, imp_hi), source_name=source_name))
    verification: dict[str, Any]
    try:
        executor = lazy("execution.executor")
        verification = as_dict(executor.verify_against_snapshot(db, res.get("snapshot_id"))) \
            if res.get("snapshot_id") else {"skipped": "no snapshot"}
    except Unavailable:
        verification = {"skipped": "execution module not installed"}
    out: dict[str, Any] = {"import": res, "verification": verification}
    if pipeline:
        from .pipeline import run_pipeline

        out["pipeline"] = run_pipeline(db, settings, only_changed=True, progress=sub(imp_hi, 1.0), actor=actor)
    if progress:
        progress(1.0, "done")
    return out


# --------------------------------------------------------------------------- calibration


def calibration_overview(db: Database, settings: Settings) -> dict[str, Any]:
    by_source = {r["source"]: r["n"] for r in db.query("SELECT source, COUNT(*) AS n FROM labels GROUP BY source")}
    cal = db.one("SELECT id, method, trained_on, created_at FROM calibrators WHERE is_active = 1 "
                 "ORDER BY created_at DESC LIMIT 1")
    runs = [_eval_run(r) for r in db.query("SELECT * FROM evaluation_runs ORDER BY created_at DESC LIMIT 20")]
    return {
        "gate": gate_status(db, settings),
        "labels": {"total": sum(by_source.values()), "by_source": by_source,
                   "heldout_needed": settings.organizer.calibration.min_heldout_labels},
        "active_calibrator": None if cal is None else dict(cal),
        "last_run": runs[0] if runs else None,
        "runs": runs,
    }


def _eval_run(r: sqlite3.Row) -> dict[str, Any]:
    return {"id": r["id"], "created_at": r["created_at"], "dataset": r["dataset"],
            "split": loads(r["split"], {}) or {}, "metrics": loads(r["metrics"], {}) or {},
            "reliability": loads(r["reliability"], []) or [], "gate_passed": bool(r["gate_passed"]),
            "gate_reasons": loads(r["gate_reasons"], []) or []}


def import_labels(db: Database, path: Path, *, dataset: str = "default") -> dict[str, Any]:
    labels = lazy("evaluation.labels")
    res = as_dict(labels.import_labels(db, path, dataset=dataset))
    return {"imported": res.get("imported", 0), "skipped": res.get("skipped", 0),
            "errors": list(res.get("errors") or [])}


def run_evaluation(db: Database, settings: Settings, *, dataset: str = "default",
                   progress: Progress = None) -> dict[str, Any]:
    runner = lazy("evaluation.runner")
    run_id = str(runner.run_evaluation(db, settings, dataset=dataset, progress=progress))
    r = db.one("SELECT * FROM evaluation_runs WHERE id = ?", (run_id,))
    return {"evaluation_run_id": run_id, "run": _eval_run(r) if r else None}


# --------------------------------------------------------------------------- misc helpers for CLI / MCP


CLASSIFY_ONE_GUARD_TIMEOUT = 30.0  # seconds `classify_one` waits for a running pipeline pass, then answers 409


def classify_one(db: Database, settings: Settings, conversation_id: str, *,
                 guard_timeout: float = CLASSIFY_ONE_GUARD_TIMEOUT) -> dict[str, Any] | None:
    """Classify a single conversation now (read-only with respect to the account) and return its result.

    Raises `Conflict` when another pipeline pass (a full pass or a live sync preview batch) still holds the guard
    after `guard_timeout` seconds, so an MCP client gets an answer instead of waiting out the whole pass."""
    if db.one("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)) is None:
        raise NotFound(f"conversation {conversation_id} not found")
    from .pipeline import PipelineBusy, call_maybe_async, pipeline_guard

    cls = lazy("classification.pipeline")
    from .llm.factory import make_embedder, make_llm

    try:
        with pipeline_guard(db, timeout=guard_timeout):  # never interleaved with a preview batch or another pass
            call_maybe_async(cls.classify_conversations, db, settings, make_llm(settings), make_embedder(settings),
                             conversation_ids=[conversation_id], only_changed=False)
    except PipelineBusy:
        raise Conflict("a classification pass is running; try again when it finishes") from None
    return conversation_detail(db, conversation_id)["result"]

