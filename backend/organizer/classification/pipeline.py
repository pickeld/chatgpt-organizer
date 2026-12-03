"""Classification pipeline (spec §6 + §7): retrieve -> score -> LLM classify -> combine -> verify -> calibrate ->
policy -> store.

Read-only towards the account: it writes only ``classification_runs`` and ``classification_results`` (plus an
audit entry). Every decision comes from ``execution.policy_engine.evaluate``; the pipeline only adds facts and
conservative caps:

- calibrated confidence is set only while the release gate is open AND an active calibrator exists; otherwise it
  stays None and the policy engine cannot return AUTO_MOVE;
- a move is only verifiable when the LLM classifier agreed with the leader and cited real messages; otherwise a
  verifier PASS is downgraded to UNSURE (so the result can reach review at most);
- verification runs only for potential moves (leader is a project other than the current one).

Incremental runs (``only_changed=True``): a conversation whose latest result has the same content hash, was
produced under the same configuration fingerprint (project profile versions, names, models, weights) and for the
same membership (current project, membership known) is not re-classified; its stored raw scores are re-calibrated and its decision re-evaluated against the current world
state (sharing status, gate, applied plan items), and a new result row is written only if that changed.

Per-conversation errors never abort a run: the conversation gets a BLOCKED result explaining the failure (and is
retried on the next run).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..execution.policy_engine import evaluate
from ..llm.base import Embedder, LLMClient
from ..models import (
    NO_MATCH,
    Candidate,
    ClassificationResult,
    Decision,
    PolicyState,
    VerificationStatus,
)
from ..storage.db import Database, dumps, loads, new_id, utcnow
from . import _data
from .candidate_retrieval import RetrievalContext
from .confidence_calibrator import Calibrator, load_active, scoring_fingerprint
from .llm_classifier import ClassifierOutcome, classify_with_llm_detailed
from .results import (
    ERROR_NOTE,
    MEMBERSHIP_UNKNOWN_NOTE,
    NOTE,
    PROVISIONAL_PREFIX,
    latest_row,
    result_from_row,
    runner_up_probability,
    write_result,
)
from .scoring import HEURISTIC_FEATURES, combine, leader_and_runner_up, validate_weights
from .verifier import VerificationOutcome, verify_detailed

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None

_IN_FLIGHT_OPS = ("intent", "applying", "verifying", "succeeded", "unknown")


@dataclass
class _Work:
    conv: _data.ConversationView
    candidates: list[Candidate] = field(default_factory=list)
    content_available: bool = True
    profile_versions: dict[str, int] = field(default_factory=dict)
    classifier: ClassifierOutcome | None = None
    ranked: list[Candidate] = field(default_factory=list)
    verification: VerificationOutcome | None = None
    error: str | None = None


@dataclass
class _RunEnv:
    db: Database
    settings: Settings
    llm: LLMClient | None
    weights: dict[str, float]
    gate_open: bool
    calibrator: Calibrator | None
    model_version: str
    stats: dict[str, Any]


# ---------------------------------------------------------------------------------------------- helpers


def _model_version(settings: Settings, llm: LLMClient | None, embedder: Embedder) -> str:
    if llm is None:
        return f"heuristic; embed={embedder.model_id}"
    parts = [llm.model_version]
    vm = settings.organizer.llm.verifier_model
    if settings.organizer.classification.independent_verification and vm:
        parts.append(f"verifier={vm}")
    parts.append(f"embed={embedder.model_id}")
    return "; ".join(parts)


def config_fingerprint(db: Database, settings: Settings, llm: LLMClient | None, embedder: Embedder,
                       weights: Mapping[str, float]) -> str:
    """Hash of everything that changes classification output apart from the conversation itself."""
    cfg = settings.organizer.classification
    projects = [
        [r["id"], r["profile_version"], r["is_active"], r["name_known"], r["current_name"],
         hashlib.sha256((r["instructions"] or "").encode()).hexdigest()[:16]]
        for r in db.query("SELECT id, profile_version, is_active, name_known, current_name, instructions "
                          "FROM projects ORDER BY id")
    ]
    payload = {
        "projects": projects,
        "aliases": [[r[0], r[1]] for r in db.query("SELECT project_id, alias FROM project_aliases "
                                                   "ORDER BY project_id, alias")],
        "model": _model_version(settings, llm, embedder),
        "top_k": cfg.top_k_candidates,
        "allow_no_match": cfg.allow_no_match,
        "verification": cfg.independent_verification,
        "weights": dict(sorted(weights.items())),
        "version": 1,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _select(db: Database, settings: Settings, conversation_ids: list[str] | None, *,
            scan_rules: bool = False) -> list[str]:
    """Conversations to classify. Explicit ids are taken as they are, unless `scan_rules` applies the configured
    scan rules to them too (live previews select exactly what the ordinary pass would)."""
    cc = settings.organizer.conversations

    def wanted_by_rules(r: Any) -> bool:
        if r["current_project_id"] is None:
            return cc.scan_unassigned
        return cc.scan_existing_projects and cc.reclassify_existing

    if conversation_ids is not None:
        wanted = list(dict.fromkeys(conversation_ids))
        found = set()
        for batch in _data.chunked(wanted):
            for r in db.query(f"SELECT id, current_project_id, missing_in_source FROM conversations "  # noqa: S608
                              f"WHERE id IN ({','.join('?' * len(batch))})", batch):
                if not scan_rules or (not r["missing_in_source"] and wanted_by_rules(r)):
                    found.add(r["id"])
        return [c for c in wanted if c in found]
    return [r["id"] for r in db.query("SELECT id, current_project_id FROM conversations WHERE missing_in_source = 0 "
                                      "ORDER BY id") if wanted_by_rules(r)]


def _already_applied(db: Database, conv_id: str, target: str | None) -> bool:
    """A move of this conversation to `target` is already marked applied, verified, in flight or done."""
    if target is None:
        return False
    if db.scalar(
        "SELECT 1 FROM plan_items WHERE kind = 'move' AND entity_id = ? AND to_value = ? "
        "AND status IN ('marked_applied', 'verified') LIMIT 1", (conv_id, target)
    ):
        return True
    for r in db.query(
        f"SELECT new_state FROM operations WHERE entity_id = ? AND operation_type = 'move_conversation' "  # noqa: S608
        f"AND status IN ({','.join('?' * len(_IN_FLIGHT_OPS))})", (conv_id, *_IN_FLIGHT_OPS)
    ):
        try:
            state = loads(r["new_state"], {})
        except ValueError:
            state = r["new_state"]
        values = state.values() if isinstance(state, dict) else [state]
        if target in values:
            return True
    return False


def _same_membership(row: Any, live: Any) -> bool:
    """The stored result was produced for the conversation's current membership (project and whether it is known).

    Membership is not part of the content hash or the configuration fingerprint, but it changes the result: the
    verifier only runs for potential moves, and a conversation already in a project needs review rather than an
    automatic move. A conversation filed elsewhere since its last classification is therefore re-classified.
    """
    stored_unknown = any(r.startswith(MEMBERSHIP_UNKNOWN_NOTE) for r in loads(row["decision_reasons"], []) or [])
    return row["current_project_id"] == live["current_project_id"] and stored_unknown == (not live["membership_known"])


def _current(db: Database, conv_id: str, row: Any) -> bool:
    """The latest result `row` is current for the conversation (same content and membership, not an error): a live
    sync preview never replaces it."""
    if row is None:
        return False
    live = db.one("SELECT content_hash, current_project_id, membership_known FROM conversations WHERE id = ?",
                  (conv_id,))
    return (live is not None and row["content_hash"] == live["content_hash"] and _same_membership(row, live)
            and not any(r.startswith(ERROR_NOTE) for r in loads(row["decision_reasons"], []) or []))


def _policy_state(db: Database, conv: _data.ConversationView, result: ClassificationResult,
                  content_available: bool) -> tuple[PolicyState, list[str]]:
    target = result.target_project_id
    prow = db.one("SELECT is_active, sharing_status FROM projects WHERE id = ?", (target,)) if target else None
    sharing = (prow["sharing_status"] if prow is not None else None) or "unknown"
    private = sharing == "private"
    notes: list[str] = []
    if not conv.membership_known:
        notes.append(MEMBERSHIP_UNKNOWN_NOTE)
    current_hash = db.scalar("SELECT content_hash FROM conversations WHERE id = ?", (conv.id,))
    state = PolicyState(
        target_exists=prow is not None,
        target_active=bool(prow is not None and prow["is_active"]),
        target_shared=None if sharing == "unknown" else sharing == "shared",
        permissions_verified=private and conv.membership_known,
        privacy_verified=private,
        source_unchanged=result.content_hash == current_hash,
        already_applied=_already_applied(db, conv.id, target),
        content_available=content_available,
        snapshot_fresh=not conv.missing_in_source,
    )
    return state, notes


def _calibrate(env: _RunEnv, raw: float | None, runner_raw: float | None
               ) -> tuple[float | None, float | None, str | None]:
    """(calibrated confidence, runner-up confidence on the same basis, calibrator id).

    The runner-up's calibrated probability is bounded by ``1 - confidence`` (see
    ``results.runner_up_probability``); without a calibrator both stay raw scores.
    """
    if env.gate_open and env.calibrator is not None and raw is not None:
        conf = env.calibrator.predict(raw)
        runner = runner_up_probability(conf, env.calibrator.predict(runner_raw) if runner_raw is not None else None)
        return conf, runner, env.calibrator.id
    return None, runner_raw, None


def _log_failure(stage: str, conv_id: str, e: BaseException) -> None:
    """Log a per-conversation failure without the exception text (it could quote chat content)."""
    log.warning("%s for %s failed: %s", stage, conv_id, type(e).__name__)
    log.debug("%s for %s failed", stage, conv_id, exc_info=True)


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _decide(env: _RunEnv, conv: _data.ConversationView, result: ClassificationResult, content_available: bool,
            notes: list[str]) -> ClassificationResult:
    state, state_notes = _policy_state(env.db, conv, result, content_available)
    policy = evaluate(result, state, env.settings.organizer.classification, calibration_ready=env.gate_open)
    result.decision = policy.decision
    result.decision_reasons = _dedupe(policy.reasons + state_notes + notes)
    return result


def _content_available(db: Database, conv_id: str) -> bool:
    return bool(db.scalar(
        "SELECT 1 FROM messages WHERE conversation_id = ? AND on_active_branch = 1 AND TRIM(text) != '' LIMIT 1",
        (conv_id,)))


def _error_result(conv: _data.ConversationView, err: str, model_version: str) -> ClassificationResult:
    return ClassificationResult(
        conversation_id=conv.id,
        current_project_id=conv.current_project_id,
        target_project_id=None,
        calibrated_confidence=None,
        decision=Decision.BLOCKED,
        decision_reasons=[f"{ERROR_NOTE} ({err}); it will be retried on the next run"],
        model_version=model_version,
        content_hash=conv.content_hash,
    )


def _heuristic_summary(leader: Candidate) -> str:
    if leader.project_id == NO_MATCH:
        return "heuristic: no project resembles this conversation closely (retrieval features only)"
    feats = ", ".join(f"{f.replace('_', ' ')} {leader.features.get(f, 0.0):.2f}" for f in HEURISTIC_FEATURES)
    return f"heuristic: retrieval features only ({feats})"


# ---------------------------------------------------------------------------------------------- stages


async def _llm_stage(env: _RunEnv, ctx: RetrievalContext, w: _Work, sem: asyncio.Semaphore) -> None:
    """Classifier, combine, leader, verifier for one conversation. Never raises."""
    cfg = env.settings.organizer.classification
    try:
        probs = None
        if env.llm is not None and w.content_available:
            async with sem:
                w.classifier = await classify_with_llm_detailed(env.db, w.conv.id, w.candidates, env.llm,
                                                                context=ctx)
            if w.classifier.classification is not None:
                probs = w.classifier.classification.probabilities
        w.ranked = combine(w.candidates, probs, weights=env.weights)
        leader, _runner = leader_and_runner_up(w.ranked, allow_no_match=cfg.allow_no_match)
        if leader is None:
            raise RuntimeError("no candidates")
        is_move = leader.project_id != NO_MATCH and leader.project_id != w.conv.current_project_id
        if env.llm is None:
            w.verification = VerificationOutcome(VerificationStatus.SKIPPED, None, "offline mode: no verifier")
        elif not w.content_available:
            w.verification = VerificationOutcome(VerificationStatus.SKIPPED, None, "no content to verify")
        elif not is_move:
            w.verification = VerificationOutcome(VerificationStatus.SKIPPED, None,
                                                 "not verified: the leader is not a move")
        else:
            async with sem:
                w.verification = await verify_detailed(
                    env.db, w.conv.id, w.candidates, leader.project_id, env.llm,
                    model=env.settings.organizer.llm.verifier_model or None,
                    enabled=cfg.independent_verification, context=ctx,
                )
    except Exception as e:  # one conversation must never abort the run
        _log_failure("classification", w.conv.id, e)
        w.error = type(e).__name__


def _build_result(env: _RunEnv, w: _Work) -> ClassificationResult:
    cfg = env.settings.organizer.classification
    leader, runner = leader_and_runner_up(w.ranked, allow_no_match=cfg.allow_no_match)
    assert leader is not None
    target = None if leader.project_id == NO_MATCH else leader.project_id
    notes: list[str] = []
    ver = w.verification or VerificationOutcome(VerificationStatus.SKIPPED, None, "")
    status = ver.status

    cls = w.classifier.classification if w.classifier is not None else None
    evidence = []
    contradictions: list[str] = []
    summary = _heuristic_summary(leader)
    if env.llm is not None and w.content_available:
        if cls is None:
            reason = w.classifier.reason if w.classifier is not None else "no classifier output"
            notes.append(f"{NOTE}{reason}; scored without the LLM feature")
            env.stats["llm_rejected"] += 1
        elif cls.target_project_id == leader.project_id:
            evidence = cls.evidence
            contradictions = list(cls.contradictions)
            summary = cls.reasoning_summary or summary
            if w.classifier is not None and w.classifier.evidence_missing:
                notes.append(f"{NOTE}the LLM cited no message of this conversation as evidence")
                env.stats["evidence_missing"] += 1
            elif w.classifier is not None and w.classifier.dropped_evidence:
                notes.append(f"{NOTE}{w.classifier.reason}")
        else:
            notes.append(f"{NOTE}the LLM classifier preferred {cls.target_project_id}, not the leader")
            summary = f"combined scores chose a different candidate than the LLM; {summary}"
    is_move = target is not None and target != w.conv.current_project_id
    if status == VerificationStatus.PASS and is_move and (cls is None or cls.target_project_id != leader.project_id
                                                          or (w.classifier and w.classifier.evidence_missing)):
        status = VerificationStatus.UNSURE
        notes.append(f"{NOTE}verification capped at UNSURE: a move needs the LLM classifier's agreement and "
                     "evidence from the conversation")
    if ver.verification is not None:
        contradictions += [f"verifier: {c}" for c in ver.verification.contradictions]

    raw = leader.combined_score
    runner_raw = runner.combined_score if runner is not None else None
    conf, runner_conf, cal_id = _calibrate(env, raw, runner_raw)
    verifier_notes = ver.notes
    if ver.verification is not None and ver.verification.notes:
        verifier_notes = f"{ver.notes}: {ver.verification.notes}" if ver.notes else ver.verification.notes
    result = ClassificationResult(
        conversation_id=w.conv.id,
        current_project_id=w.conv.current_project_id,
        target_project_id=target,
        raw_score=round(raw, 6),
        calibrated_confidence=conf,
        runner_up_project_id=runner.project_id if runner is not None else None,
        runner_up_confidence=runner_conf,
        candidates=w.ranked,
        verification_status=status,
        verifier_notes=verifier_notes,
        evidence=evidence,
        contradictions=contradictions,
        reasoning_summary=summary,
        profile_version=w.profile_versions.get(target) if target else None,
        model_version=env.model_version,
        calibrator_id=cal_id,
        content_hash=w.conv.content_hash,
    )
    return _decide(env, w.conv, result, w.content_available, notes)


def _refresh(env: _RunEnv, run_id: str, row: Any) -> str:
    """Re-calibrate and re-decide a stored result without re-classifying. Returns 'refreshed' | 'unchanged'."""
    old = result_from_row(row)
    conv = _data.load_conversation(env.db, old.conversation_id)
    if conv is None:
        return "unchanged"
    runner = next((c for c in old.candidates if c.project_id == old.runner_up_project_id), None)
    conf, runner_conf, cal_id = _calibrate(env, old.raw_score, runner.combined_score if runner else None)
    new = old.model_copy(deep=True)
    new.id = None
    new.current_project_id = conv.current_project_id  # decide against the live membership, never a stale copy
    new.calibrated_confidence, new.runner_up_confidence, new.calibrator_id = conf, runner_conf, cal_id
    notes = [r for r in old.decision_reasons if r.startswith(NOTE) and "membership is unknown" not in r]
    new = _decide(env, conv, new, _content_available(env.db, conv.id), notes)
    same = (new.decision, new.calibrated_confidence, new.runner_up_confidence, new.decision_reasons,
            new.calibrator_id) == (old.decision, old.calibrated_confidence, old.runner_up_confidence,
                                   old.decision_reasons, old.calibrator_id)
    if same:
        return "unchanged"
    write_result(env.db, run_id, new)
    env.stats["decisions"][new.decision.value] += 1
    return "refreshed"


# ---------------------------------------------------------------------------------------------- entry points


async def classify_conversations(
    db: Database,
    settings: Settings,
    llm: LLMClient | None,
    embedder: Embedder,
    *,
    conversation_ids: list[str] | None = None,
    only_changed: bool = True,
    progress: Progress = None,
    weights: Mapping[str, float] | None = None,
    provisional: Mapping[str, Any] | None = None,
) -> str:
    """Classify conversations and store one result each; returns the classification run id.

    Async because it calls the LLM (bounded by ``llm.max_concurrency``). Use `run_classification` from
    synchronous code. With ``llm=None`` it runs in deterministic heuristic mode.

    ``provisional`` (``{"live_run_id", "import_id"}``) makes this a live sync preview of ``conversation_ids``: the
    heuristic scorer, uncalibrated (the policy engine still decides, and cannot auto-move), provisional retrieval,
    the configured scan rules, no refresh of other results, and nothing written for a conversation whose latest
    result is already current. The run's stats say ``provisional`` and carry a ``provisional:`` fingerprint from
    the start, so the ordinary pass replaces every preview; the batch's results are published in one transaction.
    """
    from ..evaluation.gate import release_gate_status  # local: evaluation imports classification modules

    def report(frac: float, msg: str) -> None:
        if progress is not None:
            progress(max(0.0, min(1.0, frac)), msg)

    if provisional is not None:
        llm = None
    w_table = validate_weights(weights or {})
    model_version = _model_version(settings, llm, embedder)
    run_id = new_id("crun")
    snapshot = db.scalar("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1")
    initial: dict[str, Any] = {}
    if provisional is not None:
        initial = {"provisional": True, "live_run_id": provisional.get("live_run_id"),
                   "import_id": provisional.get("import_id"),
                   "fingerprint": PROVISIONAL_PREFIX + config_fingerprint(db, settings, None, embedder, w_table)}
    with db.tx() as c:
        c.execute("INSERT INTO classification_runs (id, started_at, status, snapshot_id, model_version, stats, "
                  "provisional) VALUES (?,?,?,?,?,?,?)", (run_id, utcnow(), "running", snapshot, model_version,
                                                          dumps(initial), int(provisional is not None)))
    stats: dict[str, Any] = {
        "selected": 0, "classified": 0, "refreshed": 0, "unchanged": 0, "errors": 0,
        "llm_rejected": 0, "evidence_missing": 0, "mode": "llm" if llm is not None else "heuristic",
        "decisions": Counter(), "verification": Counter(), **initial,
    }
    if provisional is not None:
        stats["current"] = 0
    try:
        scoring_fp = scoring_fingerprint(model_version, w_table, settings.organizer.classification)
        if provisional is None:
            gate_open = bool(release_gate_status(db, settings, scoring_fingerprint=scoring_fp)["open"])
            calibrator = load_active(db) if gate_open else None
        else:
            gate_open, calibrator = False, None
        env = _RunEnv(db, settings, llm, w_table, gate_open and calibrator is not None, calibrator,
                      model_version, stats)
        fingerprint = (initial["fingerprint"] if provisional is not None
                       else config_fingerprint(db, settings, llm, embedder, w_table))
        stats.update(gate_open=env.gate_open, calibrator_id=calibrator.id if calibrator else None,
                     fingerprint=fingerprint, scoring_fingerprint=scoring_fp)

        ids = _select(db, settings, conversation_ids, scan_rules=provisional is not None)
        stats["selected"] = len(ids)
        run_fp: dict[str, str | None] = {}
        todo: list[str] = []
        refresh: list[Any] = []
        for cid in ids:
            row = latest_row(db, cid) if only_changed or provisional is not None else None
            live = db.one("SELECT content_hash, current_project_id, membership_known FROM conversations WHERE id = ?",
                          (cid,))
            conv_hash = live["content_hash"] if live is not None else None
            if provisional is not None:
                if _current(db, cid, row):
                    stats["current"] += 1  # never replace a current result just to show a preview
                else:
                    todo.append(cid)
                continue
            if row is not None and row["content_hash"] == conv_hash and row["run_id"] and _same_membership(row, live):
                if row["run_id"] not in run_fp:
                    st = loads(db.scalar("SELECT stats FROM classification_runs WHERE id = ?", (row["run_id"],)),
                               {}) or {}
                    run_fp[row["run_id"]] = st.get("fingerprint")
                errored = any(r.startswith(ERROR_NOTE) for r in loads(row["decision_reasons"], []) or [])
                if run_fp[row["run_id"]] == fingerprint and not errored:
                    refresh.append(row)
                    continue
            todo.append(cid)

        for i, row in enumerate(refresh):
            try:
                stats[_refresh(env, run_id, row)] += 1
            except Exception as e:
                _log_failure("refreshing the result", row["conversation_id"], e)
                stats["errors"] += 1
            report(0.05 * (i + 1) / len(refresh), "re-evaluating unchanged conversations")

        if todo:
            report(0.05, f"building retrieval context for {len(todo)} conversation(s)")
            ctx = RetrievalContext(db, embedder, provisional=provisional is not None)
            ctx.prefetch(todo)
            k = settings.organizer.classification.top_k_candidates
            work: list[_Work] = []
            for i, cid in enumerate(todo):
                conv = _data.load_conversation(db, cid)
                if conv is None:
                    continue
                w = _Work(conv=conv)
                try:
                    w.candidates = ctx.candidates(cid, k=k)
                    w.content_available = ctx.content_available(cid)
                    w.profile_versions = {p: info.profile_version for p, info in ctx.projects.items()}
                except Exception as e:
                    _log_failure("candidate retrieval", cid, e)
                    w.error = type(e).__name__
                work.append(w)
                report(0.05 + 0.35 * (i + 1) / len(todo), "retrieving candidates")

            sem = asyncio.Semaphore(max(1, settings.organizer.llm.max_concurrency))
            pending = [w for w in work if w.error is None]
            done = 0

            async def run_one(w: _Work) -> None:
                nonlocal done
                await _llm_stage(env, ctx, w, sem)
                done += 1
                report(0.4 + 0.5 * done / max(1, len(pending)), "classifying")

            await asyncio.gather(*(run_one(w) for w in pending))

            built: list[tuple[_Work, ClassificationResult]] = []
            for w in work:
                try:
                    result = (_error_result(w.conv, w.error, model_version) if w.error is not None
                              else _build_result(env, w))
                except Exception as e:
                    _log_failure("building the result", w.conv.id, e)
                    w.error = type(e).__name__
                    result = _error_result(w.conv, w.error, model_version)
                built.append((w, result))
            # A preview batch becomes visible at once (one transaction); the ordinary pass stores result by result.
            with db.tx() if provisional is not None else contextlib.nullcontext():
                for i, (w, result) in enumerate(built):
                    if provisional is not None and _current(db, w.conv.id, latest_row(db, w.conv.id)):
                        stats["current"] += 1  # a current result landed meanwhile (classify_one, another pass)
                        continue
                    write_result(db, run_id, result)
                    if w.error is not None:
                        stats["errors"] += 1
                    else:
                        stats["classified"] += 1
                    stats["decisions"][result.decision.value] += 1
                    stats["verification"][result.verification_status.value] += 1
                    if provisional is None:
                        report(0.9 + 0.1 * (i + 1) / len(built), "storing results")

        final = {**stats, "decisions": dict(stats["decisions"]), "verification": dict(stats["verification"])}
        with db.tx() as c:
            c.execute("UPDATE classification_runs SET finished_at = ?, status = 'succeeded', calibrator_id = ?, "
                      "stats = ? WHERE id = ?", (utcnow(), final.get("calibrator_id"), dumps(final), run_id))
        db.audit("system", "classify", "classification_run", run_id,
                 {k: final[k] for k in ("selected", "classified", "refreshed", "unchanged", "errors", "mode",
                                        "decisions", "gate_open")})
        report(1.0, "classification finished")
        return run_id
    except BaseException as e:
        final = {**stats, "decisions": dict(stats["decisions"]), "verification": dict(stats["verification"]),
                 "error": type(e).__name__}
        with db.tx() as c:
            c.execute("UPDATE classification_runs SET finished_at = ?, status = 'failed', stats = ? WHERE id = ?",
                      (utcnow(), dumps(final), run_id))
        raise


def run_classification(
    db: Database,
    settings: Settings,
    llm: LLMClient | None,
    embedder: Embedder,
    *,
    conversation_ids: list[str] | None = None,
    only_changed: bool = True,
    progress: Progress = None,
    weights: Mapping[str, float] | None = None,
) -> str:
    """Synchronous wrapper of `classify_conversations` (safe to call from inside a running event loop)."""
    coro_kwargs: dict[str, Any] = dict(conversation_ids=conversation_ids, only_changed=only_changed,
                                       progress=progress, weights=weights)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(classify_conversations(db, settings, llm, embedder, **coro_kwargs))
    with ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, classify_conversations(db, settings, llm, embedder, **coro_kwargs)).result()
