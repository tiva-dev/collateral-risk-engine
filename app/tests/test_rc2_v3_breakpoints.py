"""Exact origination search when expected loss is not monotone in exposure."""
from __future__ import annotations

import numpy as np

from app.rc2.v3.breakpoints import FirstBreachModel, largest_feasible


def _constructed() -> FirstBreachModel:
    # One path, two sessions. Admissible obligation 0.8 then 0.3 (prices fall).
    # A large loan (B > 0.8) is called at session 1 while prices are high: recovery 0.9,
    # no loss. A medium loan (0.3 < B <= 0.8) is called later, at session 2: recovery
    # 0.35, loss. A small loan (B <= 0.3) is never called.
    return FirstBreachModel(admissible=np.array([[0.8, 0.3]]), c=np.ones((1, 2)), d=np.array([[0.9, 0.35]]))


def test_higher_exposure_can_trigger_earlier_recovery_and_lower_loss() -> None:
    m = _constructed()
    assert m.el_share(0.85) == 0.0
    assert m.el_share(0.5) > 0.2
    assert m.el_share(0.2) == 0.0
    r = largest_feasible(m, b_max=1.0, budget=0.01)
    # Loss share 1 - 0.9 / B <= 1% up to B = 0.9 / 0.99: the feasible region (0.8, 0.909]
    # lies above the infeasible middle (0.354, 0.8].
    assert abs(r["b"] - 0.9 / 0.99) < 1e-6


def test_bisection_under_monotonicity_would_miss_it() -> None:
    m = _constructed()
    lo, hi = 0.0, 1.0                         # the previous (invalid) search
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        lo, hi = (mid, hi) if m.el_share(mid) <= 0.01 else (lo, mid)
    assert lo < 0.36                          # it settles at 0.35 / 0.99, in the lower region only
    assert largest_feasible(m, 1.0, 0.01)["b"] > 0.89


def test_exact_search_matches_dense_scan_on_random_paths() -> None:
    rng = np.random.default_rng(4)
    M, T = 200, 30
    level = np.exp(np.cumsum(rng.normal(0, 0.03, (M, T)), axis=1))
    a = 0.7 * level
    c = np.ones((M, T)) * 1.01
    d = 0.75 * level * np.exp(rng.normal(0, 0.05, (M, T)))
    m = FirstBreachModel(a, c, d, cure=0.3)
    for budget in (1e-4, 1e-3, 5e-3):
        exact = largest_feasible(m, 1.0, budget)["b"]
        grid = np.linspace(1e-4, 1.0, 4001)
        feas = [b for b in grid if m.el_share(b) <= budget]
        best = max(feas) if feas else 0.0
        assert exact >= best - 1e-9           # never misses a better feasible amount
        assert m.el_share(exact) <= budget + 1e-12
