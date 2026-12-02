"""Project overlap detection (spec §9).

For every pair of non-empty projects: similarity of their (centred) centroids, Jaccard overlap of their core
topics and entities, and cross-membership (members that sit clearly near both projects). Each pair is
classified as ``duplicate`` (very similar and sharing entities/topics), ``parent_child`` (one project's core
topics are contained in the other's), ``overlapping`` or ``distinct``; only the first three are reported,
with a suggestion for clarifying the boundary. Nothing is ever merged, moved or renamed here.

Results replace the previous run's rows in ``overlaps`` (older rows keep ``is_latest = 0``). An LLM, when
configured, only writes the suggestion text; the relation is always decided by the deterministic rules.
"""

from __future__ import annotations

import json
import logging
from itertools import combinations

import numpy as np
from pydantic import BaseModel

from ..indexing.normalize import clean_text, clip_words
from ..llm.base import Embedder, LLMClient, LLMError
from ..llm.prompts import UNTRUSTED_RULES, fence
from ..models import OverlapReport, ProjectProfile
from ..storage.db import Database, dumps, loads, new_id, utcnow
from .evidence import EvidenceSet, ProjectEvidence, collect_evidence, leave_one_out_similarity, min_cover

log = logging.getLogger(__name__)

DUPLICATE_SIM = 0.6          # centred centroid cosine
OVERLAP_SIM = 0.35
DUPLICATE_SHARED = 0.3       # entity Jaccard (or topic Jaccard + 0.1) needed for 'duplicate'
OVERLAP_JACCARD = 0.25
CROSS_SHARE = 0.25
SUBSET_RATIO = 0.8


class LLMOverlapSuggestion(BaseModel):
    suggestion: str


_SYSTEM = (
    "You help a user keep two ChatGPT projects apart. " + UNTRUSTED_RULES + " Given both projects' profiles "
    "and how they relate (duplicate, parent_child or overlapping), write one short suggestion (max 60 words) "
    "that clarifies the boundary: what belongs in each. Never propose deleting anything and never claim that "
    "anything was or will be merged or moved automatically. Use only facts from the profiles."
)


def _core(cover: dict[str, int], n: int) -> set[str]:
    floor = min_cover(n)
    return {k for k, c in cover.items() if c >= floor}


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def _display(project: dict) -> str:
    return project["current_name"] if project["name_known"] else f"{project['current_name']} (name unknown)"


def _cross_members(a: ProjectEvidence, b: ProjectEvidence, ca: np.ndarray, cb: np.ndarray,
                   threshold: float) -> list[str]:
    """Members of either project that are clearly close to both projects."""
    out: list[str] = []
    for ev, other_c in ((a, cb), (b, ca)):
        if ev.n == 0:
            continue
        own = leave_one_out_similarity(ev) if ev.n > 1 else np.ones(1, np.float32)
        other = ev.centred @ other_c
        for i, cid in enumerate(ev.members):
            if (ev.n == 1 or own[i] >= threshold) and other[i] >= threshold:
                out.append(cid)
    return sorted(set(out))


def classify_pair(sim: float, topic_j: float, entity_j: float, cross_share: float,
                  subset: bool) -> str:
    """Deterministic relation rules (see module docstring)."""
    if sim >= DUPLICATE_SIM and (entity_j >= DUPLICATE_SHARED or topic_j >= DUPLICATE_SHARED + 0.1):
        return "duplicate"
    if subset and (sim >= OVERLAP_SIM / 2 or topic_j >= OVERLAP_JACCARD / 2):
        return "parent_child"
    if sim >= OVERLAP_SIM or topic_j >= OVERLAP_JACCARD or entity_j >= OVERLAP_JACCARD or cross_share >= CROSS_SHARE:
        return "overlapping"
    return "distinct"


def _heuristic_suggestion(relation: str, pa: dict, pb: dict, ev: dict) -> str:
    a, b = _display(pa), _display(pb)
    shared = ", ".join((ev["shared_topics"] + ev["shared_entities"])[:4]) or "similar content"
    only_a = ", ".join(ev["only_a_topics"][:3])
    only_b = ", ".join(ev["only_b_topics"][:3])
    if relation == "duplicate":
        text = (f"'{a}' and '{b}' look like duplicates (shared: {shared}). Decide which one is the home for "
                f"this subject and describe the other's distinct scope, or merge them by hand.")
    elif relation == "parent_child":
        parent, child = (a, b) if ev["parent"] == pa["id"] else (b, a)
        text = (f"'{child}' looks like a sub-theme of '{parent}' (shared: {shared}). Keep '{child}' for that "
                f"narrower subject and '{parent}' for the broader one.")
    else:
        text = f"'{a}' and '{b}' overlap on {shared}."
        if only_a or only_b:
            text += f" Boundary: '{a}' for {only_a or 'its own topics'}; '{b}' for {only_b or 'its own topics'}."
    return text + " Nothing is merged or moved automatically."


async def _llm_suggestion(llm: LLMClient, relation: str, pa: dict, pb: dict,
                          profiles: dict[str, ProjectProfile | None]) -> str | None:
    def brief(p: dict) -> dict:
        prof = profiles.get(p["id"])
        return {"name": _display(p), "purpose": prof.purpose if prof else None,
                "primary_topics": prof.primary_topics if prof else [],
                "unique_entities": prof.unique_entities if prof else []}

    body = {"relation": relation, "project_a": brief(pa), "project_b": brief(pb)}
    try:
        out = await llm.complete_json(
            [{"role": "system", "content": _SYSTEM},
             {"role": "user", "content": f"Profiles (JSON):\n{fence(json.dumps(body, ensure_ascii=False, indent=1), 'profiles')}"}],
            LLMOverlapSuggestion, purpose="overlap_suggestion", metadata={"project_a": pa["id"], "project_b": pb["id"]})
    except LLMError as e:
        log.warning("LLM overlap suggestion failed (%s); heuristic text used", type(e).__name__)
        return None
    text = clip_words(clean_text(out.suggestion, keep_newlines=False), 600)
    return text or None


def _pair_evidence(es: EvidenceSet, a: ProjectEvidence, b: ProjectEvidence) -> dict:
    ca, cb = a.centred_centroid(), b.centred_centroid()
    assert ca is not None and cb is not None
    sim = float(ca @ cb)
    ta, tb = _core(a.topic_cover, a.n), _core(b.topic_cover, b.n)
    ea, eb = _core(a.entity_cover, a.n), _core(b.entity_cover, b.n)
    cross = _cross_members(a, b, ca, cb, es.stats.link_threshold)
    small, large = (a, b) if (a.n, a.project_id) < (b.n, b.project_id) else (b, a)
    small_core = _core(small.topic_cover, small.n)
    contained = small_core & set(large.topic_cover)
    subset = (small.n < large.n and len(small_core) >= 2
              and len(contained) / len(small_core) >= SUBSET_RATIO)

    def surf(ev: ProjectEvidence, keys: set[str]) -> list[str]:
        ranked = sorted(keys, key=lambda k: (-ev.topic_cover.get(k, ev.entity_cover.get(k, 0)), k))
        return [ev.surface(k) for k in ranked]

    return {
        "similarity": round(sim, 4),
        "baseline_link_threshold": round(es.stats.link_threshold, 4),
        "topic_jaccard": round(_jaccard(ta, tb), 4),
        "entity_jaccard": round(_jaccard(ea, eb), 4),
        "shared_topics": surf(a, ta & tb)[:8],
        "shared_entities": surf(a, ea & eb)[:8],
        "only_a_topics": surf(a, ta - tb)[:8],
        "only_b_topics": surf(b, tb - ta)[:8],
        "cross_conversation_ids": cross[:20],
        "cross_share": round(len(cross) / max(1, a.n + b.n), 4),
        "subset": subset,
        "parent": large.project_id if subset else None,
        "member_counts": {a.project_id: a.n, b.project_id: b.n},
    }


async def detect_overlaps(db: Database, llm: LLMClient | None, embedder: Embedder) -> list[OverlapReport]:
    """Find duplicate / parent-child / overlapping project pairs and store them as the latest overlaps."""
    es = collect_evidence(db, embedder)
    projects = {r["id"]: dict(r) for r in db.query("SELECT * FROM projects WHERE is_active = 1 ORDER BY id")}
    profiles = {
        pid: ProjectProfile.model_validate(raw) if (raw := loads(p["semantic_profile"], None)) else None
        for pid, p in projects.items()
    }
    candidates = [pid for pid in projects if es.projects[pid].n > 0]

    reports: list[OverlapReport] = []
    for pa_id, pb_id in combinations(sorted(candidates), 2):
        ev = _pair_evidence(es, es.projects[pa_id], es.projects[pb_id])
        relation = classify_pair(ev["similarity"], ev["topic_jaccard"], ev["entity_jaccard"],
                                 ev["cross_share"], ev["subset"])
        if relation == "distinct":
            continue
        pa, pb = projects[pa_id], projects[pb_id]
        suggestion = _heuristic_suggestion(relation, pa, pb, ev)
        method = "heuristic"
        if llm is not None:
            text = await _llm_suggestion(llm, relation, pa, pb, profiles)
            if text:
                suggestion, method = text, "llm"
        ev["method"] = method
        reports.append(OverlapReport(project_a=pa_id, project_b=pb_id, similarity=ev["similarity"],
                                     relation=relation, suggestion=suggestion, evidence=ev))

    reports.sort(key=lambda r: (-r.similarity, r.project_a, r.project_b))
    now = utcnow()
    with db.tx() as conn:
        conn.execute("UPDATE overlaps SET is_latest = 0 WHERE is_latest = 1")
        conn.executemany(
            "INSERT INTO overlaps (id, project_a, project_b, similarity, relation, suggestion, evidence, "
            "created_at, is_latest) VALUES (?,?,?,?,?,?,?,?,1)",
            [(new_id("ov"), r.project_a, r.project_b, r.similarity, r.relation, r.suggestion, dumps(r.evidence), now)
             for r in reports])
    db.audit("system", "overlaps_detected", "project", None, {
        "pairs_checked": len(candidates) * (len(candidates) - 1) // 2, "reported": len(reports),
        "relations": {k: sum(r.relation == k for r in reports) for k in ("duplicate", "parent_child", "overlapping")}})
    return reports
