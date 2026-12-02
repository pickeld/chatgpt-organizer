"""Gate table for execution/policy_engine.py (spec §7)."""

from __future__ import annotations

import itertools
import math
import random

import pytest
from organizer.config import ClassificationCfg
from organizer.execution.policy_engine import eligible, evaluate
from organizer.models import (
    NO_MATCH,
    ClassificationResult,
    Decision,
    PolicyState,
    VerificationStatus,
)

FIN = "g-p-fin00000000000000000000000000001"
P3D = "g-p-3dp00000000000000000000000000002"
POLICY = ClassificationCfg()


def result(conf: float | None = 0.96, runner: float | None = 0.02, *, target: str | None = FIN,
           current: str | None = None, vs: VerificationStatus = VerificationStatus.PASS,
           raw: float | None = 0.8) -> ClassificationResult:
    return ClassificationResult(conversation_id="c1", current_project_id=current, target_project_id=target,
                                raw_score=raw, calibrated_confidence=conf, runner_up_confidence=runner,
                                verification_status=vs, content_hash="sha256:x")


def state(**kw: object) -> PolicyState:
    base = {"target_exists": True, "target_active": True, "target_shared": False, "permissions_verified": True,
                "privacy_verified": True, "source_unchanged": True, "already_applied": False, "content_available": True,
                "snapshot_fresh": True}
    base.update(kw)
    return PolicyState(**base)


def decide(r: ClassificationResult, s: PolicyState | None = None, ready: bool = True):
    return evaluate(r, s or state(), POLICY, calibration_ready=ready)


def test_all_gates_pass_is_auto_move():
    d = decide(result())
    assert d.decision == Decision.AUTO_MOVE and d.eligible
    assert eligible(result(), state(), POLICY)


@pytest.mark.parametrize("conf,expected", [
    (0.90, Decision.AUTO_MOVE),      # threshold is inclusive
    (0.95, Decision.AUTO_MOVE),
    (0.8999, Decision.REVIEW),
    (0.89, Decision.REVIEW),
    (0.70, Decision.REVIEW),         # review threshold inclusive
    (0.6999, Decision.NO_CHANGE),
    (0.10, Decision.NO_CHANGE),
])
def test_confidence_bands(conf, expected):
    d = decide(result(conf, runner=0.0))
    assert d.decision == expected
    if expected == Decision.REVIEW:
        assert any("calibrated confidence" in r for r in d.reasons)
    if expected == Decision.NO_CHANGE:
        assert "below review threshold" in d.reasons[0]


@pytest.mark.parametrize("conf,runner,expected", [
    (0.95, 0.80, Decision.AUTO_MOVE),   # margin exactly 0.15 (0.95 - 0.80 == 0.1499999999999999 in floats)
    (0.90, 0.75, Decision.AUTO_MOVE),
    (0.96, 0.82, Decision.REVIEW),      # margin 0.14
    (0.99, 0.90, Decision.REVIEW),
    (0.99, None, Decision.AUTO_MOVE),   # no runner-up
])
def test_margin_gate(conf, runner, expected):
    d = decide(result(conf, runner))
    assert d.decision == expected
    if expected == Decision.REVIEW:
        assert any(r.startswith("margin") for r in d.reasons)


@pytest.mark.parametrize("vs", [VerificationStatus.FAIL, VerificationStatus.UNSURE, VerificationStatus.SKIPPED])
def test_verification_must_pass(vs):
    d = decide(result(vs=vs))
    assert d.decision == Decision.REVIEW and not d.eligible
    assert f"independent verification {vs.value}" in d.reasons


def test_shared_target_blocked():
    d = decide(result(), state(target_shared=True))
    assert d.decision == Decision.REVIEW
    assert any("shared" in r for r in d.reasons)
    assert not eligible(result(), state(target_shared=True), POLICY)


def test_unknown_sharing_blocked():
    d = decide(result(), state(target_shared=None))
    assert d.decision == Decision.REVIEW
    assert "target sharing status unknown" in d.reasons
    assert not eligible(result(), state(target_shared=None), POLICY)


@pytest.mark.parametrize("field,reason", [
    ("source_unchanged", "conversation changed since classification"),
    ("permissions_verified", "permissions not verified"),
    ("privacy_verified", "privacy not verified"),
    ("target_exists", "target project missing or inactive"),
    ("target_active", "target project missing or inactive"),
])
def test_state_gates(field, reason):
    d = decide(result(), state(**{field: False}))
    assert d.decision == Decision.REVIEW
    assert reason in d.reasons


def test_stale_snapshot_and_missing_content_block():
    assert decide(result(), state(snapshot_fresh=False)).decision == Decision.BLOCKED
    assert decide(result(), state(content_available=False)).decision == Decision.BLOCKED


def test_already_applied_is_no_change():
    d = decide(result(), state(already_applied=True))
    assert d.decision == Decision.NO_CHANGE and not d.eligible
    assert "already applied" in d.reasons


def test_no_match():
    assert decide(result(target=None)).decision == Decision.NO_MATCH


def test_no_match_sentinel_string_is_not_a_project():
    # Regression: a NO_MATCH candidate id must never be treated as a destination.
    r = result(target=NO_MATCH)
    assert decide(r).decision == Decision.NO_MATCH
    assert not eligible(r, state(), POLICY)


def test_already_correct():
    d = decide(result(target=FIN, current=FIN))
    assert d.decision == Decision.ALREADY_CORRECT


def test_conflicting_existing_assignment_goes_to_review():
    d = decide(result(target=FIN, current=P3D))
    assert d.decision == Decision.REVIEW
    assert any("already in another project" in r for r in d.reasons)


@pytest.mark.parametrize("conf", [0.90, 0.95, 0.99, 1.0])
def test_calibration_not_ready_never_auto_moves(conf):
    d = decide(result(conf, 0.0), ready=False)
    assert d.decision == Decision.REVIEW and not d.eligible
    assert any("calibration not validated" in r for r in d.reasons)


def test_uncalibrated_raw_score_never_auto_moves():
    d = decide(result(conf=None, runner=0.0, raw=0.99))
    assert d.decision == Decision.REVIEW
    assert not eligible(result(conf=None, raw=0.99), state(), POLICY)


def test_nan_confidence_never_auto_moves():
    d = decide(result(conf=math.nan, runner=0.0))
    assert d.decision != Decision.AUTO_MOVE and not d.eligible


def test_stricter_configured_threshold():
    strict = ClassificationCfg(auto_move_threshold=0.97)
    assert evaluate(result(0.96), state(), strict, calibration_ready=True).decision == Decision.REVIEW
    assert evaluate(result(0.97), state(), strict, calibration_ready=True).decision == Decision.AUTO_MOVE


def test_auto_move_implies_every_gate_sweep():
    """Exhaustive-ish sweep: AUTO_MOVE only when every spec §7 condition holds."""
    rng = random.Random(7)
    confs = [None, 0.5, 0.69, 0.7, 0.85, 0.9, 0.93, 1.0]
    runners = [None, 0.0, 0.1, 0.76, 0.8]
    bools = [True, False]
    n_auto = 0
    for _ in range(3000):
        conf, runner = rng.choice(confs), rng.choice(runners)
        vs = rng.choice(list(VerificationStatus))
        shared = rng.choice([True, False, None])
        current = rng.choice([None, None, P3D, FIN])
        target = rng.choice([FIN, FIN, FIN, None])
        flags = {k: rng.choice(bools) for k in ("target_exists", "permissions_verified", "privacy_verified",
                                                 "source_unchanged")}
        applied, ready = rng.random() < 0.2, rng.random() < 0.8
        r = result(conf, runner, target=target, current=current, vs=vs)
        s = state(target_shared=shared, already_applied=applied, **flags)
        d = evaluate(r, s, POLICY, calibration_ready=ready)
        if d.decision == Decision.AUTO_MOVE:
            n_auto += 1
            assert d.eligible and ready and target is not None and current is None
            assert conf is not None and conf >= 0.9 and conf - (runner or 0.0) >= 0.15 - 1e-9
            assert vs == VerificationStatus.PASS and shared is False and not applied
            assert all(flags.values())
        else:
            assert not d.eligible
    assert n_auto > 0


def test_reasons_list_every_failed_gate():
    d = decide(result(0.92, 0.85, vs=VerificationStatus.FAIL), state(target_shared=None, permissions_verified=False))
    joined = " | ".join(d.reasons)
    for frag in ("margin", "verification FAIL", "sharing status unknown", "permissions not verified"):
        assert frag in joined


@pytest.mark.parametrize("ready,shared", list(itertools.product([True, False], [True, None])))
def test_never_auto_move_into_shared_or_unknown(ready, shared):
    assert decide(result(0.99, 0.0), state(target_shared=shared), ready=ready).decision != Decision.AUTO_MOVE
