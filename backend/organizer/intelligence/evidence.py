"""Project evidence from a frozen snapshot: who belongs where, their vectors, terms, topics and entities.

Shared by the project profiler and the overlap detector so both reason over exactly the same facts.

Membership comes from the latest (or a given) snapshot, never from the live table, so profiles are built
before the current batch is classified (no feedback loop, spec §4). Existing membership is a weak label:
conversations that landed in a project through an *applied* move are only trusted when that move was
backed by a calibrated confidence >= the auto-move threshold or by a human review decision.

Similarities are computed on *centred* vectors (corpus mean subtracted) and judged against the corpus
baseline of random conversation pairs, so thresholds work for embedders with very different similarity
ranges (hashing ~0, e5 ~0.75).
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from ..indexing.normalize import Msg
from ..indexing.vector_store import VectorStore, ensure_conversation_vectors
from ..llm.base import Embedder, l2_normalise
from ..storage.db import Database, loads
from .conversation_analyzer import conversation_bag, heuristic_analysis, load_corpus_messages
from .keywords import KeywordModel, TermBag, topic_key

DEFAULT_MIN_APPLIED_CONFIDENCE = 0.90
_BASELINE_SAMPLE = 1500


@dataclass
class Membership:
    snapshot_id: str | None                      # None = no snapshot yet; live membership was used
    by_project: dict[str, list[str]]             # project id -> member conversation ids (sorted)
    excluded: dict[str, str] = field(default_factory=dict)  # conversation id -> reason


def latest_snapshot_id(db: Database) -> str | None:
    return db.scalar("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1")


def _applied_move_trusted(db: Database, conv_id: str, project_id: str, min_conf: float) -> bool:
    """An applied move counts as membership only with calibrated confidence >= min_conf or a human label."""
    human = db.scalar(
        "SELECT 1 FROM review_decisions WHERE conversation_id = ? AND chosen_project_id = ? "
        "AND action IN ('accept', 'choose') LIMIT 1",
        (conv_id, project_id),
    ) or db.scalar(
        "SELECT 1 FROM labels WHERE conversation_id = ? AND project_id = ? AND source IN ('review', 'import') LIMIT 1",
        (conv_id, project_id),
    )
    if human:
        return True
    conf = db.scalar(
        "SELECT MAX(confidence) FROM classification_results WHERE conversation_id = ? AND target_project_id = ?",
        (conv_id, project_id),
    )
    return conf is not None and float(conf) >= min_conf


def frozen_membership(db: Database, snapshot_id: str | None = None, *,
                      min_applied_confidence: float = DEFAULT_MIN_APPLIED_CONFIDENCE) -> Membership:
    """Project membership as of `snapshot_id` (default: the latest snapshot; live table if none exists)."""
    if snapshot_id is not None and db.scalar("SELECT 1 FROM snapshots WHERE id = ?", (snapshot_id,)) is None:
        raise ValueError(f"unknown snapshot {snapshot_id}")
    snapshot_id = snapshot_id or latest_snapshot_id(db)
    if snapshot_id is not None:
        rows = db.query(
            "SELECT sc.conversation_id AS cid, sc.project_id AS pid, c.membership_source AS src, "
            "c.current_project_id AS cur FROM snapshot_conversations sc "
            "JOIN conversations c ON c.id = sc.conversation_id "
            "WHERE sc.snapshot_id = ? AND sc.membership_known = 1 AND sc.project_id IS NOT NULL "
            "ORDER BY sc.conversation_id",
            (snapshot_id,),
        )
    else:
        rows = db.query(
            "SELECT id AS cid, current_project_id AS pid, membership_source AS src, current_project_id AS cur "
            "FROM conversations WHERE membership_known = 1 AND current_project_id IS NOT NULL "
            "AND missing_in_source = 0 ORDER BY id"
        )
    by_project: dict[str, list[str]] = {}
    excluded: dict[str, str] = {}
    for r in rows:
        if r["src"] == "applied" and r["cur"] == r["pid"] and not _applied_move_trusted(
                db, r["cid"], r["pid"], min_applied_confidence):
            excluded[r["cid"]] = "membership from an applied low-confidence move"
            continue
        by_project.setdefault(r["pid"], []).append(r["cid"])
    return Membership(snapshot_id, {p: sorted(ids) for p, ids in by_project.items()}, excluded)


LINK_SPREADS = 1.5  # robust spreads above the median random-pair similarity that count as "clearly related"
LINK_CAP = 0.5      # a centred cosine this high always counts as related (guards tiny / clustered corpora)


@dataclass
class CorpusStats:
    """Corpus mean vector and the (robust) similarity distribution of random centred conversation pairs.

    `base_mean` is the median pair similarity and `base_std` the MAD-based spread (1.4826 * MAD), so a
    corpus made of a few tight clusters does not inflate the threshold.
    """

    mean: np.ndarray
    base_mean: float
    base_std: float
    n: int

    @property
    def link_threshold(self) -> float:
        """Centred similarity above which two conversations are 'clearly related'."""
        return min(self.base_mean + LINK_SPREADS * self.base_std, LINK_CAP)

    def centre(self, m: np.ndarray) -> np.ndarray:
        return l2_normalise(np.asarray(m, np.float32) - self.mean)


def corpus_stats(store: VectorStore, model: str) -> CorpusStats:
    ids, m = store.matrix("conversation", model=model)
    if m.shape[0] == 0:
        return CorpusStats(np.zeros(0, np.float32), 0.0, 0.1, 0)
    mean = m.mean(axis=0).astype(np.float32)
    if m.shape[0] < 3:
        return CorpusStats(mean, 0.0, 0.1, m.shape[0])
    sample = m
    if m.shape[0] > _BASELINE_SAMPLE:
        rng = np.random.default_rng(0)
        sample = m[np.sort(rng.choice(m.shape[0], _BASELINE_SAMPLE, replace=False))]
    c = l2_normalise(sample - mean)
    sims = c @ c.T
    tri = sims[np.triu_indices(sims.shape[0], k=1)]
    median = float(np.median(tri))
    spread = 1.4826 * float(np.median(np.abs(tri - median)))
    return CorpusStats(mean, median, max(spread, 0.02), m.shape[0])


@dataclass
class ConvFacts:
    id: str
    title: str
    content_hash: str
    summary: str | None
    intent: str | None
    topics: list[str]
    entities: list[str]
    bag: TermBag


@dataclass
class ProjectEvidence:
    """Everything known about one project's members (empty when the project has no members)."""

    project_id: str
    members: list[str]
    vectors: np.ndarray                          # (n, d) raw, L2-normalised
    centred: np.ndarray                          # (n, d) centred, L2-normalised
    facts: dict[str, ConvFacts]
    topic_cover: Counter[str] = field(default_factory=Counter)   # topic key -> members mentioning it
    topic_weight: Counter[str] = field(default_factory=Counter)  # rank-weighted mentions (entities count too)
    entity_cover: Counter[str] = field(default_factory=Counter)  # entity key -> members mentioning it
    surfaces: dict[str, Counter[str]] = field(default_factory=dict)
    terms: set[str] = field(default_factory=set)  # every normalised term in member text

    @property
    def n(self) -> int:
        return len(self.members)

    def surface(self, key: str) -> str:
        s = self.surfaces.get(key)
        return s.most_common(1)[0][0] if s else key

    def centred_centroid(self) -> np.ndarray | None:
        if self.n == 0:
            return None
        return l2_normalise(self.centred.mean(axis=0))[0]

    def raw_centroid(self) -> np.ndarray | None:
        if self.n == 0:
            return None
        return l2_normalise(self.vectors.mean(axis=0))[0]


@dataclass
class EvidenceSet:
    membership: Membership
    projects: dict[str, ProjectEvidence]
    stats: CorpusStats
    keywords: KeywordModel
    model: str
    distinctive_df: int                          # a shared term with df <= this links two conversations


def _conv_facts(db: Database, ids: list[str], corpus: dict[str, tuple[str, list[Msg]]],
                keywords: KeywordModel) -> dict[str, ConvFacts]:
    out: dict[str, ConvFacts] = {}
    if not ids:
        return out
    rows = {}
    for i in range(0, len(ids), 500):
        part = ids[i : i + 500]
        marks = ",".join("?" * len(part))
        for r in db.query(
            "SELECT id, title, content_hash, analyzed_hash, summary, primary_intent, topics, entities "  # noqa: S608
            f"FROM conversations WHERE id IN ({marks})", part):
            rows[r["id"]] = r
    for cid in ids:
        r = rows.get(cid)
        if r is None:
            continue
        title, msgs = corpus.get(cid, ("", []))
        bag = conversation_bag(title, msgs)
        if r["analyzed_hash"] and r["analyzed_hash"] == r["content_hash"]:
            topics = list(loads(r["topics"], []) or [])
            entities = list(loads(r["entities"], []) or [])
            summary, intent = r["summary"], r["primary_intent"]
        else:  # not analysed (yet): same heuristic the analyzer would use, not stored
            h = heuristic_analysis(title, msgs, keywords)
            topics, entities, summary, intent = h.secondary_topics, h.entities, None, h.primary_intent
        out[cid] = ConvFacts(cid, title, r["content_hash"], summary, intent, topics, entities, bag)
    return out


def min_cover(n: int) -> int:
    """Members a topic must appear in to count as one of the project's core / primary topics."""
    return 1 if n <= 3 else max(2, math.ceil(0.1 * n))


def _rank_weight(rank: int) -> float:
    return 1.0 / (1.0 + 0.25 * rank)


def _add_member_terms(ev: ProjectEvidence, f: ConvFacts) -> None:
    """Fold one member's topics and entities into the project's coverage counters.

    Topics count by their rank in the member's list; named entities (not bare numbers) also count as
    topics at a discount, so a code name or product shared by several members surfaces as a topic.
    """
    ev.terms |= f.bag.terms
    topic_seen: set[str] = set()
    entity_seen: set[str] = set()
    for rank, item in enumerate(f.topics):
        key = topic_key(item)
        if key and key not in topic_seen:
            topic_seen.add(key)
            ev.topic_weight[key] += _rank_weight(rank)
            ev.surfaces.setdefault(key, Counter())[item] += 1
    for rank, item in enumerate(f.entities):
        key = topic_key(item)
        if not key or key in entity_seen:
            continue
        entity_seen.add(key)
        ev.entity_cover[key] += 1
        ev.surfaces.setdefault(key, Counter())[item] += 1
        if any(ch.isalpha() for ch in item) and key not in topic_seen:
            topic_seen.add(key)
            ev.topic_weight[key] += 0.75 * _rank_weight(rank)
        elif key in topic_seen:
            ev.topic_weight[key] += 0.25 * _rank_weight(rank)
    for key in topic_seen:
        ev.topic_cover[key] += 1


def collect_evidence(db: Database, embedder: Embedder, *, snapshot_id: str | None = None,
                     min_applied_confidence: float = DEFAULT_MIN_APPLIED_CONFIDENCE) -> EvidenceSet:
    """Build the evidence for every active project from the frozen snapshot membership."""
    membership = frozen_membership(db, snapshot_id, min_applied_confidence=min_applied_confidence)
    active = [r[0] for r in db.query("SELECT id FROM projects WHERE is_active = 1 ORDER BY id")]
    all_members = sorted({c for p in active for c in membership.by_project.get(p, [])})
    vectors = ensure_conversation_vectors(db, embedder, all_members)
    store = VectorStore(db)
    stats = corpus_stats(store, embedder.model_id)
    corpus = load_corpus_messages(db)
    keywords = KeywordModel(conversation_bag(t, m) for t, m in corpus.values())
    facts = _conv_facts(db, all_members, corpus, keywords)

    projects: dict[str, ProjectEvidence] = {}
    dim = next(iter(vectors.values())).shape[0] if vectors else 0
    for pid in active:
        members = [c for c in membership.by_project.get(pid, []) if c in vectors and c in facts]
        v = np.stack([vectors[c] for c in members]) if members else np.zeros((0, dim), np.float32)
        ev = ProjectEvidence(pid, members, v, stats.centre(v) if members else v, {c: facts[c] for c in members})
        for c in members:
            _add_member_terms(ev, facts[c])
        projects[pid] = ev
    distinctive_df = max(2, int(0.02 * max(1, keywords.n_docs)))
    return EvidenceSet(membership, projects, stats, keywords, embedder.model_id, distinctive_df)


def links(ev: ProjectEvidence, es: EvidenceSet) -> np.ndarray:
    """Boolean (n, n) matrix: members clearly related by embedding or by a shared distinctive term."""
    n = ev.n
    if n == 0:
        return np.zeros((0, 0), bool)
    sims = ev.centred @ ev.centred.T
    linked = sims >= es.stats.link_threshold
    # Inverted index over distinctive terms: each posting list is short (df <= distinctive_df).
    postings: dict[str, list[int]] = {}
    for i, c in enumerate(ev.members):
        for t in ev.facts[c].bag.terms:
            if es.keywords.df.get(t, 0) <= es.distinctive_df:
                postings.setdefault(t, []).append(i)
    for idx in postings.values():
        for a in idx:
            for b in idx:
                if a != b:
                    linked[a, b] = True
    np.fill_diagonal(linked, False)
    return linked


def leave_one_out_similarity(ev: ProjectEvidence) -> np.ndarray:
    """Centred cosine of each member to the centroid of the *other* members (1.0 for a single member)."""
    n = ev.n
    if n <= 1:
        return np.ones(n, np.float32)
    total = ev.centred.sum(axis=0)
    others = l2_normalise(total[None, :] - ev.centred)
    return np.einsum("ij,ij->i", ev.centred, others).astype(np.float32)
