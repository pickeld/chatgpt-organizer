from __future__ import annotations

import numpy as np
import pytest
from organizer.classification.confidence_calibrator import (
    Calibrator,
    deactivate_all,
    fit_isotonic,
    load_active,
    load_calibrator,
    log_loss,
)


def _data(n: int = 400, seed: int = 0):
    rng = np.random.default_rng(seed)
    x = rng.uniform(0, 1, n)
    y = (rng.uniform(0, 1, n) < x**2).astype(float)  # true P(correct | x) = x^2
    return x, y


@pytest.mark.parametrize("method", ["platt", "isotonic"])
def test_monotone_and_in_range(method):
    x, y = _data()
    cal = Calibrator(method).fit(x, y)
    grid = np.linspace(-0.5, 1.5, 201)
    p = cal.predict(grid)
    assert np.all(np.diff(p) >= -1e-12)
    assert np.all((p >= 0) & (p <= 1))
    assert cal.predict(0.95) > cal.predict(0.2)
    assert cal.trained_on == 400


@pytest.mark.parametrize("method", ["platt", "isotonic"])
def test_calibrates_towards_true_probability(method):
    x, y = _data(4000, seed=1)
    cal = Calibrator(method).fit(x, y)
    for v in (0.3, 0.6, 0.9):
        assert cal.predict(v) == pytest.approx(v**2, abs=0.08)


def test_platt_slope_is_never_negative():
    x = np.linspace(0, 1, 50)
    y = (x < 0.5).astype(float)  # anti-correlated
    cal = Calibrator("platt").fit(x, y)
    assert cal.params["a"] == 0.0
    assert cal.predict(0.1) == pytest.approx(cal.predict(0.9))


def test_platt_single_class_is_finite():
    cal = Calibrator("platt").fit([0.2, 0.5, 0.9], [1, 1, 1])
    p = cal.predict([0.0, 1.0])
    assert np.all(np.isfinite(p)) and np.all(p < 1.0)


def test_pav_known_example():
    xs, ys = fit_isotonic(np.array([1.0, 2.0, 3.0, 4.0]), np.array([1.0, 0.0, 1.0, 1.0]))
    assert xs == [1.0, 2.0, 3.0, 4.0]
    assert ys == [0.5, 0.5, 1.0, 1.0]
    cal = Calibrator("isotonic", {"x": xs, "y": ys})
    assert cal.predict(1.5) == pytest.approx(0.5)
    assert cal.predict(2.5) == pytest.approx(0.75)  # linear between blocks
    assert cal.predict(10) == pytest.approx(1.0)


def test_pav_handles_ties_in_x():
    xs, ys = fit_isotonic(np.array([0.5, 0.5, 0.5, 0.7]), np.array([1.0, 0.0, 0.0, 1.0]))
    assert xs == [0.5, 0.7]
    assert ys[0] == pytest.approx(1 / 3) and ys[1] == 1.0


@pytest.mark.parametrize("method", ["platt", "isotonic"])
def test_round_trip(method):
    x, y = _data(100)
    cal = Calibrator(method).fit(x, y)
    again = Calibrator.from_dict(cal.to_dict())
    assert again.method == method and again.trained_on == 100
    np.testing.assert_allclose(again.predict(x), cal.predict(x))


def test_validation_errors():
    with pytest.raises(ValueError):
        Calibrator("magic")
    with pytest.raises(RuntimeError):
        Calibrator("platt").predict(0.5)
    with pytest.raises(ValueError):
        Calibrator("platt").fit([], [])
    with pytest.raises(ValueError):
        Calibrator("platt").fit([0.1, 0.2], [1])
    with pytest.raises(ValueError):
        Calibrator("platt").fit([0.1], [2])
    with pytest.raises(ValueError):
        Calibrator.from_dict({"method": "platt", "params": {"a": "x", "b": 1}})
    with pytest.raises(ValueError):
        Calibrator.from_dict({"method": "isotonic", "params": {"x": [0.5, 0.1], "y": [0, 1]}})


def test_storage_and_activation(db):
    x, y = _data(50)
    assert load_active(db) is None
    first = Calibrator("platt").fit(x, y)
    id1 = first.save(db, active=True)
    assert load_active(db).id == id1
    second = Calibrator("isotonic").fit(x, y)
    id2 = second.save(db, evaluation_run_id="eval_x", active=True)
    active = load_active(db)
    assert active.id == id2 and active.method == "isotonic" and active.is_active
    assert db.scalar("SELECT COUNT(*) FROM calibrators WHERE is_active = 1") == 1
    assert load_calibrator(db, id1).method == "platt"
    np.testing.assert_allclose(active.predict(x), second.predict(x))
    deactivate_all(db)
    assert load_active(db) is None
    with pytest.raises(RuntimeError):
        Calibrator("platt").save(db)


def test_log_loss():
    assert log_loss([0.5, 0.5], [1, 0]) == pytest.approx(np.log(2))
    assert log_loss([1.0], [1]) == pytest.approx(0.0, abs=1e-5)
    assert np.isnan(log_loss([], []))
