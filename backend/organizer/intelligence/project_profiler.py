"""Project semantic profiles (spec §4).

`build_profiles` derives, for every active project, from a FROZEN snapshot of its membership:
representative conversations (closest to the centroid), robust outliers, primary topics that distinguish it
from the other projects, unique entities, topics excluded because they belong to neighbouring projects, a
purpose, and a profile confidence. Empty projects get `is_empty`; projects with fewer than two members or
members that do not hang together get `is_ambiguous` (the namer never renames either).

Writes `projects.semantic_profile` (ProjectProfile JSON plus a `stats` block), `profile_confidence`, a
centroid vector (`owner_type='project'`) and, only when the profile actually changed, a new
`profile_version` with a `project_profiles` history row.

With an LLM the purpose (and extra topics) is summarised from representative conversations and the
project's instructions; the output must cite member conversation ids and topics must be grounded in the
members' text, otherwise the heuristic purpose stands.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Callable

import numpy as np
from pydantic import BaseModel, Field

from ..indexing.normalize import clean_text, clip_words
from ..indexing.vector_store import VectorStore
from ..llm.base import Embedder, LLMClient, LLMError
from ..llm.prompts import UNTRUSTED_RULES, fence
from ..models import ProjectProfile
from ..storage.db import Database, dumps, loads, utcnow
from .evidence import (
    EvidenceSet,
    ProjectEvidence,
    collect_evidence,
    leave_one_out_similarity,
    links,
    min_cover,
)
from .keywords import topic_key

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None

MAX_TOPICS = 8
MAX_ENTITIES = 10
MAX_EXCLUDED = 6
N_REPRESENTATIVES = 3
N_NEIGHBOURS = 2
OUTLIER_MIN_MEMBERS = 4
OUTLIER_K = 2.5
OUTLIER_MIN_SPREAD = 0.05  # floor for the MAD spread (near-identical members have MAD ~ 0)
AMBIGUOUS_MIN_LINKED_SHARE = 0.5
# Fields that do not make a profile "different" (versioning compares everything else).
_UNVERSIONED = {"profile_version", "snapshot_id", "suggested_name"}


class LLMProjectProfile(BaseModel):
    """Structured output for the profile purpose."""

    purpose: str
    primary_topics: list[str] = Field(default_factory=list)
    evidence_conversation_ids: list[str] = Field(default_factory=list)


_SYSTEM = (
    "You describe the purpose of one ChatGPT project for a personal history organiser, using only the "
    "evidence given: summaries of its representative conversations, its instructions (if any) and its "
    "frequent topics. " + UNTRUSTED_RULES + " Return purpose (one sentence, max 25 words, what this project "
    "is for), primary_topics (up to 8 short noun phrases that appear in the evidence) and "
    "evidence_conversation_ids (ids of the conversations your purpose is based on; ONLY ids given). "
    "Do not invent facts, people, brands or scope that the evidence does not show; do not broaden the scope."
)


def _ranked(cover: dict[str, int], n: int, project_df: dict[str, int], n_projects: int,
            weight: dict[str, float] | None = None) -> list[tuple[str, float]]:
    """Keys ranked by (rank-weighted) member coverage x inverse project frequency (TF-IDF across projects)."""
    floor = min_cover(n)
    scored = []
    for key, c in cover.items():
        if c < floor:
            continue
        idf = math.log((1 + n_projects) / (1 + project_df.get(key, 0))) + 1.0
        tf = weight.get(key, 0.0) if weight is not None else float(c)
        scored.append((key, (tf / n) * idf))
    return sorted(scored, key=lambda kv: (-kv[1], kv[0]))


def _grounded(text: str, terms: set[str]) -> bool:
    """True when at least one content word of `text` occurs in the members' text."""
    return any(tok in terms for tok in topic_key(text).split())


class _Draft:
    """Intermediate per-project computation (before LLM and versioning)."""

    def __init__(self, ev: ProjectEvidence):
        self.ev = ev
        self.representatives: list[str] = []
        self.outliers: list[str] = []
        self.topics: list[str] = []
        self.topic_keys: list[str] = []
        self.unique_entities: list[str] = []
        self.excluded: list[str] = []
        self.linked_share = 0.0
        self.cohesion: float | None = None
        self.confidence = 0.0
        self.ambiguous = False


def _structure(ev: ProjectEvidence, es: EvidenceSet) -> _Draft:
    """Representatives, outliers, cohesion and confidence of one project."""
    d = _Draft(ev)
    n = ev.n
    if n == 0:
        return d
    loo = leave_one_out_similarity(ev)
    linked = links(ev, es)
    if n >= 2:
        sims = ev.centred @ ev.centred.T
        d.cohesion = float(sims[np.triu_indices(n, k=1)].mean())
        d.linked_share = float(linked.any(axis=1).mean())

    if n >= OUTLIER_MIN_MEMBERS:
        med = float(np.median(loo))
        mad = max(float(np.median(np.abs(loo - med))) * 1.4826, OUTLIER_MIN_SPREAD)
        cut = min(med - OUTLIER_K * mad, es.stats.link_threshold)
        d.outliers = [ev.members[i] for i in range(n) if loo[i] < cut]

    order = sorted(range(n), key=lambda i: (-float(loo[i]), ev.members[i]))
    d.representatives = [ev.members[i] for i in order if ev.members[i] not in d.outliers][:N_REPRESENTATIVES]

    size = 1.0 - math.exp(-n / 4.0)
    cohesion_factor = 0.4 + 0.6 * d.linked_share
    outlier_share = len(d.outliers) / n
    d.confidence = round(min(0.99, size * cohesion_factor * (1.0 - outlier_share)), 3)
    d.ambiguous = n < 2 or d.linked_share < AMBIGUOUS_MIN_LINKED_SHARE
    return d


def _topics(drafts: dict[str, _Draft], es: EvidenceSet, neighbours: dict[str, list[str]]) -> None:
    """Primary topics, unique entities and excluded topics, distinct against the other projects."""
    non_empty = [d for d in drafts.values() if d.ev.n > 0]
    topic_df: dict[str, int] = {}
    entity_df: dict[str, int] = {}
    for d in non_empty:
        for k in d.ev.topic_cover:
            topic_df[k] = topic_df.get(k, 0) + 1
        for k in d.ev.entity_cover:
            entity_df[k] = entity_df.get(k, 0) + 1
    p = len(non_empty)
    for d in non_empty:
        ranked = _ranked(d.ev.topic_cover, d.ev.n, topic_df, p, d.ev.topic_weight)[:MAX_TOPICS]
        d.topic_keys = [k for k, _ in ranked]
        d.topics = [d.ev.surface(k) for k in d.topic_keys]
        uniq = [(k, s) for k, s in _ranked(d.ev.entity_cover, d.ev.n, entity_df, p) if entity_df.get(k, 0) == 1]
        d.unique_entities = [d.ev.surface(k) for k, _ in uniq[:MAX_ENTITIES]]
    for d in non_empty:
        own = set(d.ev.topic_cover) | set(d.ev.entity_cover)
        excluded: list[str] = []
        for other in neighbours.get(d.ev.project_id, []):
            od = drafts[other]
            for key, surface in zip(od.topic_keys[:5], od.topics[:5], strict=False):
                if key in own or _grounded(key, d.ev.terms) or surface in excluded:
                    continue
                excluded.append(surface)
        d.excluded = excluded[:MAX_EXCLUDED]


def _neighbours(drafts: dict[str, _Draft], es: EvidenceSet) -> dict[str, list[str]]:
    """Up to N_NEIGHBOURS most similar other projects (centred centroids clearly above the random baseline)."""
    cents = {pid: d.ev.centred_centroid() for pid, d in drafts.items() if d.ev.n > 0}
    out: dict[str, list[str]] = {}
    for pid, c in cents.items():
        sims = sorted(((float(c @ oc), opid) for opid, oc in cents.items() if opid != pid), reverse=True)
        out[pid] = [opid for s, opid in sims if s >= es.stats.link_threshold][:N_NEIGHBOURS]
    return out


def _heuristic_purpose(topics: list[str]) -> str | None:
    return f"Conversations about {', '.join(topics[:4])}" if topics else None


async def _llm_purpose(llm: LLMClient, project: dict, d: _Draft) -> tuple[str, list[str]] | None:
    """Ask the model for a purpose grounded in members. None when the output is unusable."""
    ev = d.ev
    shown = list(dict.fromkeys(d.representatives + [m for m in ev.members if m not in d.outliers]))[:8]
    convs = [
        {"id": cid, "title": ev.facts[cid].title,
         "summary": clip_words(ev.facts[cid].summary or ev.facts[cid].intent or "", 400)}
        for cid in shown
    ]
    name = project["current_name"] if project["name_known"] else "(unknown: the export has no project names)"
    parts = [
        f"Project name: {fence(name, 'name')}",
        f"Project instructions: {fence(project['instructions'] or '(none)', 'instructions')}",
        f"Frequent topics: {fence(', '.join(d.topics) or '(none)', 'topics')}",
        f"Representative conversations (JSON):\n{fence(json.dumps(convs, ensure_ascii=False, indent=1), 'conversations')}",
    ]
    try:
        out = await llm.complete_json(
            [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": "\n\n".join(parts)}],
            LLMProjectProfile, purpose="profile_project", metadata={"project_id": ev.project_id})
    except LLMError as e:
        log.warning("LLM profile of %s failed (%s); heuristic purpose kept", ev.project_id, type(e).__name__)
        return None
    cited = [c for c in out.evidence_conversation_ids if c in ev.facts]
    purpose = clip_words(clean_text(out.purpose, keep_newlines=False), 300)
    if not cited or not purpose:
        log.warning("LLM profile of %s cited no member conversation; rejected", ev.project_id)
        return None
    topics = [clip_words(clean_text(t, keep_newlines=False), 60) for t in out.primary_topics]
    return purpose, [t for t in topics if t and _grounded(t, ev.terms)]


def _merge_topics(first: list[str], then: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for t in first + then:
        k = topic_key(t)
        if k and k not in seen:
            seen.add(k)
            out.append(t)
    return out[:MAX_TOPICS]


def _aliases(db: Database, project: dict) -> list[str]:
    names = [r[0] for r in db.query(
        "SELECT alias FROM project_aliases WHERE project_id = ? ORDER BY created_at, alias", (project["id"],))]
    if project["name_known"] and project["original_name"] != project["current_name"]:
        names.append(project["original_name"])
    return [a for a in dict.fromkeys(names) if a != project["current_name"]]


def _comparable(p: ProjectProfile) -> dict:
    return p.model_dump(exclude=_UNVERSIONED)


def _centroid_hash(ev: ProjectEvidence, model: str) -> str:
    payload = [model, [(c, ev.facts[c].content_hash) for c in ev.members]]
    return "sha256:" + hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def _save(db: Database, store: VectorStore, es: EvidenceSet, project: dict, profile: ProjectProfile,
          d: _Draft) -> tuple[ProjectProfile, bool]:
    """Version and persist a profile. Returns (stored profile, bumped)."""
    stored = loads(project["semantic_profile"], None)
    old_version = int(project["profile_version"] or 0)
    changed = True
    if stored is not None and old_version >= 1:
        try:
            changed = _comparable(ProjectProfile.model_validate(stored)) != _comparable(profile)
        except ValueError:
            changed = True
    version = old_version + 1 if changed or old_version < 1 else old_version
    profile = profile.model_copy(update={"profile_version": version})
    payload = profile.model_dump()
    payload["stats"] = {
        "cohesion": None if d.cohesion is None else round(d.cohesion, 4),
        "linked_share": round(d.linked_share, 4),
        "baseline": {"mean": round(es.stats.base_mean, 4), "std": round(es.stats.base_std, 4),
                     "conversations": es.stats.n},
        "embedding_model": es.model,
        "built_at": utcnow(),
    }
    ev = d.ev
    with db.tx() as conn:
        conn.execute(
            "UPDATE projects SET semantic_profile = ?, profile_confidence = ?, profile_version = ? WHERE id = ?",
            (dumps(payload), profile.profile_confidence, version, profile.project_id))
        if changed:
            conn.execute(
                "INSERT OR REPLACE INTO project_profiles (project_id, version, snapshot_id, profile, created_at) "
                "VALUES (?,?,?,?,?)",
                (profile.project_id, version, es.membership.snapshot_id, dumps(profile.model_dump()), utcnow()))
    centroid = ev.raw_centroid()
    if centroid is None:
        store.delete("project", [profile.project_id], model=es.model)
    else:
        store.upsert("project", profile.project_id, centroid, model=es.model,
                     content_hash=_centroid_hash(ev, es.model))
    return profile, changed


async def build_profiles(
    db: Database,
    llm: LLMClient | None,
    embedder: Embedder,
    *,
    snapshot_id: str | None = None,
    progress: Progress = None,
    min_applied_confidence: float = 0.90,
) -> list[ProjectProfile]:
    """Build (and version) the profile of every active project from a frozen snapshot."""

    def report(frac: float, msg: str) -> None:
        if progress:
            progress(min(1.0, max(0.0, frac)), msg)

    report(0.0, "collecting project evidence")
    es = collect_evidence(db, embedder, snapshot_id=snapshot_id, min_applied_confidence=min_applied_confidence)
    projects = {r["id"]: dict(r) for r in db.query("SELECT * FROM projects WHERE is_active = 1 ORDER BY id")}
    drafts = {pid: _structure(es.projects[pid], es) for pid in projects}
    _topics(drafts, es, _neighbours(drafts, es))
    store = VectorStore(db)

    out: list[ProjectProfile] = []
    bumped = 0
    for i, (pid, project) in enumerate(projects.items()):
        d = drafts[pid]
        ev = d.ev
        purpose = _heuristic_purpose(d.topics)
        topics = d.topics
        method = "heuristic"
        if llm is not None and ev.n > 0:
            res = await _llm_purpose(llm, project, d)
            if res is not None:
                purpose, llm_topics = res
                topics = _merge_topics(llm_topics, d.topics)
                method = "llm"
        profile = ProjectProfile(
            project_id=pid,
            current_name=project["current_name"],
            name_known=bool(project["name_known"]),
            suggested_name=project["suggested_name"],
            purpose=purpose if ev.n > 0 else None,
            primary_topics=topics,
            excluded_topics=d.excluded,
            unique_entities=d.unique_entities,
            aliases=_aliases(db, project),
            representative_conversation_ids=d.representatives,
            outlier_conversation_ids=d.outliers,
            conversation_count=ev.n,
            is_empty=ev.n == 0,
            is_ambiguous=ev.n > 0 and d.ambiguous,
            profile_confidence=d.confidence,
            snapshot_id=es.membership.snapshot_id,
            method=method,
        )
        profile, changed = _save(db, store, es, project, profile, d)
        bumped += int(changed)
        out.append(profile)
        report((i + 1) / max(1, len(projects)), f"profiled {i + 1}/{len(projects)} projects")

    db.audit("system", "profiles_built", "project", None, {
        "projects": len(out), "versions_bumped": bumped, "snapshot_id": es.membership.snapshot_id,
        "excluded_conversations": len(es.membership.excluded), "method": "llm" if llm else "heuristic"})
    return out


def load_profile(db: Database, project_id: str) -> ProjectProfile | None:
    """The stored profile of a project (None before the first build)."""
    raw = db.scalar("SELECT semantic_profile FROM projects WHERE id = ?", (project_id,))
    data = loads(raw, None)
    return ProjectProfile.model_validate(data) if data else None
