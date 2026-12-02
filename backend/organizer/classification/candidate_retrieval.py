"""Candidate retrieval (spec §6 step 3): top-k projects per conversation, plus the current project and NO_MATCH.

Signals, each computed per (conversation, project) and mapped to 0..1:

- ``semantic_alignment``: cosine between the conversation vector and the project vector. The profiler's
  ``owner_type='project'`` vector is preferred; without it (or for the conversation's own project, to avoid
  scoring a conversation against itself) the centroid of the member conversation vectors is used, leave-one-out.
- ``intent_alignment``: the conversation's intent/summary (analysis, or title + first user messages) against the
  project's purpose/topics/instructions (profile text), or else the mean intent of its members.
- ``representative_similarity``: kNN over member conversations (the profile's representative ones when known):
  ``0.5 * max + 0.5 * mean(top 3)`` cosine.
- ``unique_entities``: BM25-style lexical overlap with the project's name, aliases, profile topics/entities and
  member titles / user text (Hebrew prefix normalisation), blended with entity overlap when both sides have
  extracted entities.
- ``title_similarity``: character-trigram Dice between the title and the project name / aliases / member titles.

Raw similarities live on embedder-specific scales (hashing cosines are ~0.0-0.4, e5 cosines ~0.75-0.9), so each
feature is *anchored* on the current data: the raw value is compared with the distribution of similarities
between member conversations and projects they do NOT belong to (mean ``mu``, std ``sd``), and mapped to
``(raw - mu) / (3 * sd)`` clamped to 0..1: a typical non-member similarity scores 0, one three standard
deviations above it scores 1. Existing membership is only a weak label; it sets the feature scale and is never used
as a probability. With too little data (fewer than 10 member/other-project pairs) the raw value is clamped.

The fused ``retrieval_score`` is the weighted mean of these features with the spec weights (LLM weight dropped);
see ``scoring``. All scores are uncalibrated.

Vectors come from the ``embeddings`` table when present for the active embedder model and current content hash;
missing ones are computed on the fly (never written: the vector store belongs to the indexing stage).
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np

from ..llm.base import Embedder
from ..models import NO_MATCH, Candidate, ProjectProfile
from ..storage.db import Database
from . import _data
from ._lexical import LexicalIndex, dice, entity_overlap, term_counts, trigram_set
from .scoring import HEURISTIC_FEATURES, heuristic_score

log = logging.getLogger(__name__)

DEFAULT_K = 5
CLOSE_MARGIN = 0.03         # expand k while the next project is within this of the k-th
MAX_EXPANSION_FACTOR = 2    # ...up to 2k projects
ANCHOR_SAMPLE = 200
ANCHOR_SPAN_SD = 3.0       # raw similarity this many std above the non-member mean maps to 1.0
_MIN_ANCHOR_POINTS = 10
_MIN_ANCHOR_SD = 1e-3


@dataclass
class ProjectInfo:
    id: str
    display_name: str
    name_known: bool
    is_active: bool
    sharing_status: str
    profile_version: int
    instructions: str | None
    profile: ProjectProfile | None
    aliases: list[str] = field(default_factory=list)
    members: list[str] = field(default_factory=list)


@dataclass
class _Conv:
    view: _data.ConversationView
    vec: np.ndarray
    intent: np.ndarray
    terms: Counter[str]
    title_tri: set[str]
    entities: list[str]
    content_available: bool


def _unit(v: np.ndarray | None) -> np.ndarray | None:
    if v is None:
        return None
    n = float(np.linalg.norm(v))
    return None if n == 0.0 else (v / n).astype(np.float32)


def _cos(a: np.ndarray | None, b: np.ndarray | None) -> float:
    if a is None or b is None or a.shape != b.shape:
        return 0.0
    return float(a @ b)


class RetrievalContext:
    """Everything retrieval needs, loaded once per classification run (projects, vectors, lexical index,
    feature anchors). Reuse one context for many conversations; it is read-only towards the database."""

    def __init__(self, db: Database, embedder: Embedder, *, anchor_sample: int = ANCHOR_SAMPLE,
                 close_margin: float = CLOSE_MARGIN):
        self.db = db
        self.embedder = embedder
        self.close_margin = close_margin
        self._cache: dict[str, _Conv] = {}
        self.projects = self._load_projects()
        self._member_set = {p: set(info.members) for p, info in self.projects.items()}
        self._ensure([c for info in self.projects.values() for c in info.members])
        self._build_project_aggregates()
        self.anchors = self._compute_anchors(anchor_sample)

    # ------------------------------------------------------------------ loading
    def _load_projects(self) -> dict[str, ProjectInfo]:
        aliases = _data.project_aliases(self.db)
        members: dict[str, list[str]] = defaultdict(list)
        for r in self.db.query(
            "SELECT id, current_project_id FROM conversations WHERE current_project_id IS NOT NULL "
            "AND missing_in_source = 0 ORDER BY id"
        ):
            members[r["current_project_id"]].append(r["id"])
        out: dict[str, ProjectInfo] = {}
        for r in self.db.query("SELECT * FROM projects ORDER BY id"):
            out[r["id"]] = ProjectInfo(
                id=r["id"],
                display_name=r["current_name"],
                name_known=bool(r["name_known"]),
                is_active=bool(r["is_active"]),
                sharing_status=r["sharing_status"] or "unknown",
                profile_version=int(r["profile_version"] or 0),
                instructions=r["instructions"],
                profile=_data.load_profile(r["semantic_profile"]),
                aliases=aliases.get(r["id"], []),
                members=members.get(r["id"], []),
            )
        return out

    def _ensure(self, ids: Iterable[str]) -> None:
        """Load (and embed when needed) conversations not cached yet, in batches."""
        todo = sorted({i for i in ids if i not in self._cache})
        model = self.embedder.model_id
        for batch in _data.chunked(todo, 256):
            views = {i: v for i in batch if (v := _data.load_conversation(self.db, i)) is not None}
            stored = _data.read_vectors(self.db, "conversation", model, list(views))
            doc_hashes = _indexing_doc_hashes(self.db, list(views))
            msgs = {i: _data.active_messages(self.db, i) for i in views}
            vecs: dict[str, np.ndarray] = {}
            to_embed: list[str] = []
            for i, v in views.items():
                hit = stored.get(i)
                dim_ok = hit is not None and (not self.embedder.dim or hit[0].shape[0] == self.embedder.dim)
                if hit is not None and dim_ok and hit[1] in (v.content_hash, doc_hashes.get(i)):
                    vecs[i] = hit[0]
                else:
                    to_embed.append(i)
            if to_embed:
                emb = self.embedder.embed([_data.embedding_text(views[i], msgs[i]) for i in to_embed], "passage")
                vecs.update(zip(to_embed, emb, strict=True))
            ids_in = list(views)
            intent_map = _data.cached_embed(self.db, self.embedder, "intent",
                                            [(i, _data.intent_text(views[i], msgs[i])) for i in ids_in])
            for i in ids_in:
                intent = intent_map[i]
                v = views[i]
                user_text = [m.text for m in msgs[i] if m.role == "user"]
                a = v.analysis
                terms = term_counts([v.title] if not v.has_generic_title else [])
                terms.update(term_counts(user_text))
                if a is not None:
                    terms.update(term_counts([*a.secondary_topics, *a.entities], weight=2))
                self._cache[i] = _Conv(
                    view=v,
                    vec=np.asarray(vecs[i], dtype=np.float32),
                    intent=np.asarray(intent, dtype=np.float32),
                    terms=terms,
                    title_tri=set() if v.has_generic_title else trigram_set(v.title),
                    entities=list(a.entities) if a is not None else [],
                    content_available=any(m.text.strip() for m in msgs[i]),
                )

    def _profile_text(self, info: ProjectInfo) -> tuple[str, bool]:
        """(text, substantive): substantive when it holds a purpose, topics or instructions, not just a name."""
        prof = info.profile
        parts: list[str] = []
        if info.name_known:
            parts.append(info.display_name)
        parts += info.aliases
        substantive = False
        if prof is not None:
            if prof.purpose or prof.primary_topics:
                substantive = True
            parts += [prof.purpose or "", ", ".join(prof.primary_topics), ", ".join(prof.unique_entities)]
        if info.instructions and info.instructions.strip():
            substantive = True
            parts.append(info.instructions[:1500])
        return "\n".join(p for p in parts if p), substantive

    def _build_project_aggregates(self) -> None:
        model = self.embedder.model_id
        stored = _data.read_vectors(self.db, "project", model, list(self.projects))
        self._project_vec: dict[str, np.ndarray] = {}
        for pid, (vec, _h) in stored.items():
            if not self.embedder.dim or vec.shape[0] == self.embedder.dim:
                self._project_vec[pid] = vec
        self._member_ids: dict[str, list[str]] = {}
        self._member_matrix: dict[str, np.ndarray] = {}
        self._member_sum: dict[str, np.ndarray] = {}
        self._intent_sum: dict[str, np.ndarray] = {}
        self._profile_vec: dict[str, np.ndarray] = {}
        self._name_only_vec: dict[str, np.ndarray] = {}
        self._entities: dict[str, Counter[str]] = {}
        self._name_tris: dict[str, list[set[str]]] = {}
        self._member_title_tris: dict[str, dict[str, set[str]]] = {}
        docs: dict[str, Counter[str]] = {}

        texts: list[tuple[str, str, bool]] = []
        for pid, info in self.projects.items():
            mids = [m for m in info.members if m in self._cache]
            self._member_ids[pid] = mids
            if mids:
                m = np.stack([self._cache[c].vec for c in mids])
                self._member_matrix[pid] = m
                self._member_sum[pid] = m.sum(axis=0)
                self._intent_sum[pid] = np.stack([self._cache[c].intent for c in mids]).sum(axis=0)
            text, substantive = self._profile_text(info)
            if text:
                texts.append((pid, text, substantive))
            prof = info.profile
            doc: Counter[str] = Counter()
            names = ([info.display_name] if info.name_known else []) + info.aliases
            doc.update(term_counts(names, weight=3))
            if prof is not None:
                doc.update(term_counts([prof.purpose or ""]))
                doc.update(term_counts([*prof.primary_topics, *prof.unique_entities], weight=2))
            if info.instructions:
                doc.update(term_counts([info.instructions]))
            ents: Counter[str] = Counter(prof.unique_entities if prof is not None else [])
            title_tris: dict[str, set[str]] = {}
            for c in mids:
                cc = self._cache[c]
                doc.update(cc.terms)
                ents.update(cc.entities)
                if cc.title_tri:
                    title_tris[c] = cc.title_tri
            docs[pid] = doc
            self._entities[pid] = ents
            self._name_tris[pid] = [t for t in (trigram_set(n) for n in names) if t]
            self._member_title_tris[pid] = title_tris
        if texts:
            vec_map = _data.cached_embed(self.db, self.embedder, "project_text",
                                         [(f"{pid}:{int(sub)}", t) for pid, t, sub in texts])
            for pid, _t, substantive in texts:
                v = vec_map[f"{pid}:{int(substantive)}"]
                (self._profile_vec if substantive else self._name_only_vec)[pid] = np.asarray(v, np.float32)
        self._lex = LexicalIndex(docs)

    # ------------------------------------------------------------------ features
    def _raw(self, cid: str, pid: str) -> dict[str, float]:
        """Un-anchored similarities of one conversation to one project (leave-one-out for members)."""
        c = self._cache[cid]
        info = self.projects[pid]
        member = cid in self._member_set.get(pid, set())
        n = len(self._member_ids.get(pid, []))
        n_other = n - (1 if member else 0)

        # semantic alignment
        centroid: np.ndarray | None = None
        if not member and pid in self._project_vec:
            centroid = self._project_vec[pid]
        elif n_other > 0:
            s = self._member_sum[pid] - (c.vec if member else 0.0)
            centroid = _unit(s)
        if centroid is None:
            centroid = self._profile_vec.get(pid, self._name_only_vec.get(pid))
        semantic = _cos(c.vec, centroid)

        # intent alignment
        intent_target = self._profile_vec.get(pid)
        if intent_target is None and n_other > 0:
            intent_target = _unit(self._intent_sum[pid] - (c.intent if member else 0.0))
        if intent_target is None:
            intent_target = self._name_only_vec.get(pid)
        intent = _cos(c.intent, intent_target)

        # representative similarity (kNN over member conversations)
        rep = 0.0
        if n_other > 0:
            mids = self._member_ids[pid]
            sims = self._member_matrix[pid] @ c.vec
            prof = info.profile
            reps = set(prof.representative_conversation_ids) if prof is not None else set()
            outliers = set(prof.outlier_conversation_ids) if prof is not None else set()
            pool = [i for i, m in enumerate(mids) if m != cid and m in reps]
            if not pool:
                pool = [i for i, m in enumerate(mids) if m != cid and m not in outliers]
            if not pool:
                pool = [i for i, m in enumerate(mids) if m != cid]
            top = sorted((float(sims[i]) for i in pool), reverse=True)
            rep = 0.5 * top[0] + 0.5 * float(np.mean(top[:3]))

        # unique entities and terminology
        lex = self._lex.score(c.terms, pid, minus=c.terms if member else None)
        proj_ents = self._entities.get(pid, Counter())
        if member and c.entities:
            proj_ents = proj_ents - Counter(c.entities)
        ent = entity_overlap(c.entities, list(proj_ents))
        unique = lex if ent is None else 0.5 * lex + 0.5 * ent

        # title similarity
        title = 0.0
        if c.title_tri:
            name_sim = max((dice(c.title_tri, t) for t in self._name_tris.get(pid, [])), default=0.0)
            member_sims = sorted(
                (dice(c.title_tri, t) for m, t in self._member_title_tris.get(pid, {}).items() if m != cid),
                reverse=True,
            )
            member_sim = float(np.mean(member_sims[:2])) if member_sims else 0.0
            title = max(name_sim, member_sim)

        return {
            "semantic_alignment": semantic,
            "intent_alignment": intent,
            "representative_similarity": rep,
            "unique_entities": unique,
            "title_similarity": title,
        }

    def _compute_anchors(self, sample_size: int) -> dict[str, tuple[float, float] | None]:
        """Per feature: (mean, std) of raw similarities of member conversations to *other* active projects."""
        members = sorted(c for p in self.projects for c in self._member_ids.get(p, []))
        if len(members) > sample_size:
            step = -(-len(members) // sample_size)
            members = members[::step]
        active = [p for p, info in self.projects.items() if info.is_active]
        other: dict[str, list[float]] = defaultdict(list)
        for cid in members:
            p0 = self._cache[cid].view.current_project_id
            for pid in active:
                if pid != p0:
                    for f, v in self._raw(cid, pid).items():
                        other[f].append(v)
        anchors: dict[str, tuple[float, float] | None] = {}
        for f in HEURISTIC_FEATURES:
            vals = other[f]
            anchors[f] = None
            if len(vals) >= _MIN_ANCHOR_POINTS:
                mu, sd = float(np.mean(vals)), float(np.std(vals))
                if sd >= _MIN_ANCHOR_SD:
                    anchors[f] = (mu, sd)
        return anchors

    @staticmethod
    def _anchor(v: float, anchor: tuple[float, float] | None) -> float:
        if anchor is None:
            return max(0.0, min(1.0, v))
        mu, sd = anchor
        return max(0.0, min(1.0, (v - mu) / (ANCHOR_SPAN_SD * sd)))

    def features(self, cid: str, pid: str) -> dict[str, float]:
        """Anchored 0..1 features of one conversation for one project (spec §6 table, without `llm`)."""
        self._ensure([cid])
        raw = self._raw(cid, pid)
        out: dict[str, float] = {}
        for f, v in raw.items():
            out[f] = round(self._anchor(v, self.anchors.get(f)), 6)
        return out

    # ------------------------------------------------------------------ public
    def prefetch(self, conversation_ids: Iterable[str]) -> None:
        """Load and embed many conversations in batches (call before retrieving for them one by one)."""
        self._ensure(conversation_ids)

    def conversation(self, cid: str) -> _data.ConversationView:
        self._ensure([cid])
        if cid not in self._cache:
            raise LookupError(f"conversation {cid} not found")
        return self._cache[cid].view

    def content_available(self, cid: str) -> bool:
        self._ensure([cid])
        return cid in self._cache and self._cache[cid].content_available

    def examples(self, pid: str, *, exclude: str | None = None, n: int = 3) -> list[str]:
        """Representative conversation ids of a project (never `exclude`), most typical first."""
        info = self.projects.get(pid)
        if info is None:
            return []
        out: list[str] = []
        if info.profile is not None:
            out = [c for c in info.profile.representative_conversation_ids if c != exclude]
        if len(out) < n:
            mids = [m for m in self._member_ids.get(pid, []) if m != exclude and m not in out]
            centroid = self._project_vec.get(pid)
            if centroid is None and pid in self._member_sum:
                centroid = _unit(self._member_sum[pid])
            if centroid is not None and mids:
                mids.sort(key=lambda m: (-_cos(self._cache[m].vec, centroid), m))
            out += mids
        return out[:n]

    def candidates(self, cid: str, *, k: int = DEFAULT_K) -> list[Candidate]:
        conv = self.conversation(cid)
        current = conv.current_project_id
        pool = [p for p, info in self.projects.items() if info.is_active]
        if current is not None and current in self.projects and current not in pool:
            pool.append(current)
        feats = {p: self.features(cid, p) for p in pool}
        scores = {p: heuristic_score(feats[p]) for p in pool}
        ranked = sorted(pool, key=lambda p: (-scores[p], p))
        k = max(1, k)
        chosen = ranked[:k]
        limit = k * MAX_EXPANSION_FACTOR
        for p in ranked[k:]:
            if len(chosen) >= limit or scores[p] <= 0.0 or scores[p] < scores[chosen[-1]] - self.close_margin:
                break
            chosen.append(p)
        if current is not None and current in feats and current not in chosen:
            chosen.append(current)
        out = [
            Candidate(project_id=p, retrieval_score=round(scores[p], 6), features=feats[p], is_current=p == current)
            for p in chosen
        ]
        best = max((scores[p] for p in chosen), default=0.0)
        out.append(Candidate(project_id=NO_MATCH, retrieval_score=round(1.0 - best, 6), features={}))
        return out


def retrieve_candidates(
    db: Database,
    conv_id: str,
    embedder: Embedder,
    *,
    k: int = DEFAULT_K,
    context: RetrievalContext | None = None,
) -> list[Candidate]:
    """Top-k candidate projects for one conversation (ARCHITECTURE contract).

    Always includes the conversation's current project and NO_MATCH (last). Inactive projects are excluded
    unless they are the current one. k grows (up to 2k) while the next project's score is within
    ``CLOSE_MARGIN`` of the k-th. Pass a shared ``context`` when retrieving for many conversations.
    Raises LookupError for an unknown conversation.
    """
    ctx = context or RetrievalContext(db, embedder)
    return ctx.candidates(conv_id, k=k)


__all__ = ["DEFAULT_K", "ProjectInfo", "RetrievalContext", "retrieve_candidates"]


def _indexing_doc_hashes(db: Database, ids: list[str]) -> dict[str, str]:
    """Hashes under which indexing.vector_store stored current conversation vectors (content + analysis)."""
    try:
        from ..indexing.vector_store import _conversation_rows, document_hash
    except ImportError:  # indexing not installed: only content-hash matches count
        return {}
    return {r["id"]: document_hash(r) for r in _conversation_rows(db, ids)}
