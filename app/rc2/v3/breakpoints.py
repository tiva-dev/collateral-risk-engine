"""Exact largest feasible exposure for a first-breach intervention model.

On path i the first intervention for drawdown obligation B is the first session t with
B > a_i(t) (a = admissible obligation: the intervention threshold divided by the
obligation growth). As B falls, the first intervention moves later, but only at the
record lows of a_i (its running minimum). Between consecutive breakpoints (taken over
all paths) the first intervention is fixed on every path, and the loss on path i is
max(0, B c_i - d_i) with c_i (obligation growth to settlement) and d_i (recovered value)
fixed. The expected loss *share* (1 - cure) mean_i max(0, c_i - d_i / B) is then
continuous and non-decreasing in B inside each interval, but can jump down at a
breakpoint: more exposure can mean an earlier, cheaper recovery. So the largest
feasible B is found by scanning the intervals from the top and solving inside the first
interval whose lower end is feasible: exact, with no monotonicity assumption overall.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass

import numpy as np


@dataclass
class FirstBreachModel:
    admissible: np.ndarray        # (M, T): a_i(t)
    c: np.ndarray                 # (M, T): loss coefficient if the first intervention is at t
    d: np.ndarray                 # (M, T): recovered value if the first intervention is at t
    cure: float = 0.0

    def tau(self, b: float) -> np.ndarray:
        """First intervention session index (0-based) per path, or -1."""
        hit = b > self.admissible
        return np.where(hit.any(axis=1), hit.argmax(axis=1), -1)

    def el_share(self, b: float) -> float:
        if b <= 0:
            return 0.0
        tau = self.tau(b)
        rows = np.arange(tau.size)
        ok = tau >= 0
        loss = np.zeros(tau.size)
        loss[ok] = np.maximum(0.0, b * self.c[rows[ok], tau[ok]] - self.d[rows[ok], tau[ok]])
        return (1.0 - self.cure) * float(loss.mean()) / b

    def p_intervention(self, b: float) -> float:
        return float((self.tau(b) >= 0).mean())

    def breakpoints(self) -> np.ndarray:
        run = np.minimum.accumulate(self.admissible, axis=1)
        vals = []
        for i in range(run.shape[0]):
            r = run[i]
            keep = np.concatenate([[True], r[1:] < r[:-1]])
            vals.append(r[keep])
        return np.unique(np.concatenate(vals)) if vals else np.zeros(0)


def largest_feasible(model: FirstBreachModel, b_max: float, budget: float, max_p: float | None = None,
                     tol: float = 1e-9) -> dict[str, float | int | bool]:
    """Exact sup of {B in (0, b_max] : EL share(B) <= budget and P(intervention) <= max_p}."""
    bp = model.breakpoints()
    edges = np.unique(np.concatenate([[0.0, b_max], bp[(bp > 0) & (bp < b_max)]]))[::-1]   # descending

    def ok(b: float) -> bool:
        return model.el_share(b) <= budget + 1e-15 and (max_p is None or model.p_intervention(b) <= max_p + 1e-15)
    checked = 0
    for hi, lo in itertools.pairwise(edges):
        # Interval (lo, hi]: the first intervention is constant on (lo, hi]; probe just above lo.
        probe = lo + max(tol, (hi - lo) * 1e-9)
        checked += 1
        if not ok(probe):
            continue
        if ok(hi):
            return {"b": float(hi), "intervals_checked": checked, "exact": True}
        a, z = probe, hi                    # ok(a), not ok(z): EL share non-decreasing inside
        for _ in range(80):
            mid = 0.5 * (a + z)
            if ok(mid):
                a = mid
            else:
                z = mid
            if z - a <= tol * max(1.0, z):
                break
        return {"b": float(a), "intervals_checked": checked, "exact": True}
    return {"b": 0.0, "intervals_checked": checked, "exact": True}
