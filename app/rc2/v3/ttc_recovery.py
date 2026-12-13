"""Recovery planning by time-to-cash (approved 6 Dec 2026).

What is sold and how much, from the same calculation as the LTV and the monitoring levels.

* **Restoration** (urgent recovery, or a call not cured at grace end): sell the least
  collateral (by market value) after which the remaining loan is back at its restoration level,
  the obligation at which the 5-day margin-call notice clears. At that level the remaining loan
  would survive a 1-in-100 bad week without a formal call. The level is evaluated on the
  remaining holdings, which matters when selling the easy-to-sell holdings first leaves a
  harder-to-sell remainder.
* **What to sell** is chosen, not pro rata. Several sale strategies are sized and the one
  that restores the loan with the least collateral sold is kept:
  - pro rata;
  - each holding on its own;
  - fastest-to-sell first;
  - riskiest first (the largest bad-case contribution per unit of value).
* **Full recovery** (restoration impossible, or maturity without repayment) sells the
  fastest-to-sell, cheapest holdings first until the expected proceeds repay the obligation,
  and everything otherwise.
* **Proceeds** are the expected net of spread, fees and market impact, less one session's
  1-in-20 price move (the order is re-planned every session while it executes, so a larger
  cushion would only sell more than needed). Only what sells within 10 sessions at the
  participation cap counts. Interest runs until the last sale settles.

Advisory only: the product executes an approved order (two approvers) against observed
market data; nothing here places an order.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

import numpy as np

from app.rc2.v3 import ttc as T

SALE_SESSIONS = 10
CUSHION_Z = 1.645
SEARCH_PATHS = 4000
SEARCH_STEPS = 14


def _residual(p: T.Prepared, sold: np.ndarray) -> T.Prepared:
    hs = []
    for h, q in zip(p.holdings, sold, strict=True):
        left = max(0.0, h.shares - float(q))
        if left <= 1e-9:
            continue
        n_sell = math.inf if h.per_session <= 0 else left / h.per_session
        sellable = 1.0 if n_sell <= T.SALE_WINDOW else (T.SALE_WINDOW / n_sell if math.isfinite(n_sell) else 0.0)
        hs.append(replace(h, shares=left, value=h.value * left / h.shares, sessions_to_sell=n_sell, sellable=sellable))
    keep = [j for j, h in enumerate(p.holdings) if h.shares - float(sold[j]) > 1e-9]
    common = p.common[:, keep] if p.common is not None and keep else None
    joint = p.joint if len(hs) > 1 else "single holding"
    return replace(p, holdings=hs, common=common if len(hs) > 1 else None, joint=joint)


TARGETS = ("notice", "notice_1in10", "escalation")


class Planner:
    def __init__(self, p: T.Prepared, debt: float, next_obs_delay: int, pol: T.TTCPolicy = T.DEFAULT,
                 target: str = "notice", escalation_delay: int | None = None) -> None:
        if target not in TARGETS:
            raise ValueError(f"target must be one of {TARGETS}")
        self.target, self.d_esc = target, escalation_delay
        self.p, self.ob, self.d_next = p, float(debt), int(next_obs_delay)
        self.pol = pol
        self.search = replace(pol, paths=SEARCH_PATHS)
        hs = p.holdings
        self.price = np.array([h.value / max(h.shares, 1e-12) for h in hs])
        self.shares = np.array([h.shares for h in hs])
        self.per = np.array([h.per_session for h in hs])
        self.cap = np.minimum(self.shares, self.per * SALE_SESSIONS)
        self.unit_net = self.price * np.array([(1 - h.cost) * (1 - min(0.5, CUSHION_Z * h.sigma_start)) for h in hs])

    def owed_after(self, q: np.ndarray) -> float:
        days = float(np.max(np.where(self.per > 0, np.ceil(q / np.maximum(self.per, 1e-12) - 1e-12), 0.0))) if q.size \
            else 0.0
        interest = self.ob * self.p.rate * (days + self.p.settle) / self.p.spy
        return self.ob + interest - float((q * self.unit_net).sum())

    def restoration_level(self, q: np.ndarray, pol: T.TTCPolicy) -> float:
        r = _residual(self.p, q)
        if not r.holdings:
            return r.cash
        if self.target == "escalation":
            d = int(self.d_esc or self.d_next)
            return T.recoverable(r, [d], pol)[d]["recoverable"]
        call = T.recoverable(r, [self.d_next], pol)[self.d_next]["recoverable"]
        return T.notice_clear_level(r, call, quantile=0.10 if self.target == "notice_1in10" else 0.01, pol=pol)

    def restored(self, q: np.ndarray, pol: T.TTCPolicy) -> bool:
        return self.owed_after(q) <= self.restoration_level(q, pol) + 1e-6

    def _size(self, direction: Any, ok: Any) -> tuple[float, np.ndarray] | None:
        """The smallest t in [0, 1] with ok(direction(t)) (bisection; None if t=1 fails)."""
        if not ok(direction(1.0)):
            return None
        lo, hi = 0.0, 1.0
        if ok(direction(0.0)):
            return 0.0, direction(0.0)
        for _ in range(SEARCH_STEPS):
            mid = (lo + hi) / 2
            if ok(direction(mid)):
                hi = mid
            else:
                lo = mid
        return hi, direction(hi)

    def strategies(self) -> dict[str, Any]:
        n = len(self.p.holdings)
        cap = self.cap
        out: dict[str, Any] = {"pro rata": lambda t: np.minimum(cap, t * self.shares)}
        for j, h in enumerate(self.p.holdings):
            e = np.zeros(n)
            e[j] = 1.0
            out[f"only {h.key}"] = (lambda t, e=e: t * cap * e)

        def sequential(order: list[int]) -> Any:
            vals = cap * self.price
            total = float(vals.sum())

            def f(t: float) -> np.ndarray:
                need = t * total
                q = np.zeros(n)
                for j in order:
                    take = min(vals[j], need)
                    q[j] = take / max(self.price[j], 1e-12)
                    need -= take
                    if need <= 0:
                        break
                return q
            return f
        if n > 1:
            fast = sorted(range(n), key=lambda j: (self.p.holdings[j].sessions_to_sell, self.p.holdings[j].cost))
            risky = sorted(range(n), key=lambda j: -self.p.holdings[j].sigma_start * math.sqrt(
                max(1.0, min(self.p.holdings[j].sessions_to_sell, T.SALE_WINDOW))))
            out["fastest to sell first"] = sequential(fast)
            out["riskiest first"] = sequential(risky)
        return out

    def restore(self) -> dict[str, Any]:
        tried = []
        best: tuple[float, str, np.ndarray] | None = None
        for name, fn in self.strategies().items():
            r = self._size(fn, lambda q: self.restored(q, self.search))
            if r is None:
                tried.append({"strategy": name, "feasible": False})
                continue
            q = r[1]
            mv = float((q * self.price).sum())
            tried.append({"strategy": name, "feasible": True, "market_value_sold": mv})
            if best is None or mv < best[0] - 1e-6:
                best = (mv, name, q)
        if best is None:
            return {"feasible": False, "strategies": tried}
        mv, name, q = best
        # Verify at the full resampling; step up along the chosen strategy if needed.
        fn = self.strategies()[name]
        tt = 0.0 if mv <= 0 else min(1.0, self._t_of(fn, q))
        while not self.restored(q, self.pol) and tt < 1.0:
            tt = min(1.0, tt + 0.02)
            q = fn(tt)
        return {"feasible": self.restored(q, self.pol), "strategy": name, "quantities": q, "strategies": tried}

    def _t_of(self, fn: Any, q: np.ndarray) -> float:
        lo, hi = 0.0, 1.0
        target = float((q * self.price).sum())
        for _ in range(30):
            mid = (lo + hi) / 2
            if float((fn(mid) * self.price).sum()) < target - 1e-9:
                lo = mid
            else:
                hi = mid
        return hi

    def full(self) -> dict[str, Any]:
        n = len(self.p.holdings)
        order = sorted(range(n), key=lambda j: (self.p.holdings[j].sessions_to_sell, self.p.holdings[j].cost))
        q = np.zeros(n)
        for j in order:
            q[j] = self.shares[j]
            if self.owed_after(q) <= self.p.cash + 1e-6:
                lo, hi = 0.0, 1.0
                for _ in range(40):
                    mid = (lo + hi) / 2
                    q[j] = self.shares[j] * mid
                    if self.owed_after(q) <= self.p.cash + 1e-6:
                        hi = mid
                    else:
                        lo = mid
                q[j] = self.shares[j] * hi
                return {"feasible": True, "strategy": "fastest to sell first (full recovery)", "quantities": q}
        return {"feasible": False, "strategy": "sell all (proceeds do not cover the obligation)", "quantities": q}


def _exec_params(m: Any, key: str) -> dict[str, Any]:
    """The executor's parameters for a holding (the same the product's execution uses)."""
    for j, i in enumerate(m.ins):
        if str(i.key) == key:
            return {"participation": i.participation, "extra_cost": i.extra_cost, "spread": i.spread,
                    "impact_k": m.impact_k, "sigma": float(m.sc.sigma[0, 0, j]), "price": i.price,
                    "price_basis": "bid = close x (1 - spread / 2)"}
    return {}


def plan(m: Any, debt: float, delays: dict[str, int], kind: str = "restore", pending_proceeds: float = 0.0,
         pol: T.TTCPolicy = T.DEFAULT, target: str = "notice") -> dict[str, Any]:
    """The recovery order for a loan at its current state (advisory)."""
    if kind not in ("restore", "full"):
        raise ValueError("kind must be restore or full")
    ob = max(0.0, float(debt) - float(pending_proceeds))
    p = T.prepare(m, int(delays["call_and_grace"]))
    pl = Planner(p, ob, int(delays["next_observation"]), pol, target, delays.get("escalation"))
    keys = [h.key for h in p.holdings]
    if not p.holdings:
        return {"order_needed": False, "kind": kind, "obligation_used": ob, "reason": "no holdings to sell",
                "advisory_only": True, "method": T.METHOD}
    level_now = pl.restoration_level(np.zeros(len(keys)), pol)
    if kind == "restore" and ob <= level_now + 1e-6:
        return {"order_needed": False, "kind": kind, "obligation_used": ob, "restoration_level": level_now,
                "reason": "the obligation is within the restoration level (the 5-day notice clears): no sale",
                "advisory_only": True, "method": T.METHOD}
    res = pl.restore() if kind == "restore" else pl.full()
    mode = "restore"
    if kind == "restore" and not res["feasible"]:
        res = {**pl.full(), "restoration_infeasible": res.get("strategies")}
        mode = "repay in full"
    elif kind == "full":
        mode = "repay in full" if res["feasible"] else "sell all"
    q = np.asarray(res["quantities"], dtype=float)
    sched = []
    left = q.copy()
    k = 0
    while left.sum() > 1e-9 and k < T.SALE_WINDOW:
        fill = np.minimum(left, np.where(pl.per > 0, pl.per, left))
        sched.append({"session_offset": k, "fills": dict(zip(keys, fill.tolist(), strict=True)),
                      "net_proceeds": float((fill * pl.unit_net).sum()), "settles_after_sessions": int(p.settle)})
        left -= fill
        k += 1
    after = pl.owed_after(q)
    resid_level = pl.restoration_level(q, pol) if mode == "restore" else None
    return {"order_needed": bool(q.sum() > 0), "kind": kind, "obligation_used": ob, "order_session": 0,
            "order_quantity": dict(zip(keys, q.tolist(), strict=True)), "order_mode": mode,
            "strategy": res.get("strategy"), "strategies_compared": res.get("strategies"),
            "restoration_infeasible": res.get("restoration_infeasible"),
            "market_value_sold": float((q * pl.price).sum()),
            "expected_schedule_central_path": sched,
            "expected_net_proceeds_central_path": float((q * pl.unit_net).sum()),
            "expected_obligation_after": after, "restoration_level_now": level_now,
            "restoration_level_after": resid_level, "loss_on_central_path": max(0.0, after - p.cash)
            if mode != "restore" else 0.0,
            "execution_parameters": {h.key: {**_exec_params(m, h.key),
                                             "shares_per_session": float(pl.per[j]), "selling_cost": h.cost,
                                             "one_session_cushion": float(min(0.5, CUSHION_Z * h.sigma_start)),
                                             "settlement_sessions": p.settle}
                                     for j, h in enumerate(p.holdings)},
            "basis": ("time-to-cash: least collateral sold that brings the obligation back to the level where the "
                      "5-day margin-call notice clears, evaluated on the remaining holdings; expected proceeds less "
                      "one session's price cushion; re-planned every session while executing"),
            "advisory_only": True, "method": T.METHOD}
