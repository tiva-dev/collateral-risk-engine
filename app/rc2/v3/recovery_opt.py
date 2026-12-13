"""Recovery-optimized sequencing (research challenger, 8 Dec 2026; not used by the product).

Protocol: ``docs/research/RECOVERY_SEQUENCING_PROTOCOL.md``. The incumbent
(``ttc_recovery``) sizes four fixed sale patterns on the central path and keeps the one that
restores the loan with the least collateral sold. This planner chooses each holding's quantity
and selling pace by sample-average stochastic optimisation on joint simulated paths of all the
holdings (the time-to-cash return model: each holding's own shocks on common dates, its
volatility path, price limits):

* a candidate sale is executed session by session on every path: fills at the allowed share of
  volume (or a slower pace), each session's price, spread, fees and market impact at that
  pace, interest until the last sale settles;
* the remaining holdings are then followed for ``AFTER`` sessions against their own margin-call
  level (the bad-case recoverable value of what is left, the same function as the product's);
* **restoration**: the loan must stay clear of a new formal call on at least as many paths as
  the incumbent's own order (never fewer than ``SAFETY_FLOOR``); among those sales, the one that
  gives up the least value (market value sold plus expected selling cost) is chosen;
* **full recovery**: the highest chance that the proceeds repay the obligation; among sales
  within ``FULL_TOLERANCE`` of it, the least value given up.

Candidates: the incumbent's four patterns, random mixes of the holdings, a local search that
moves value between holdings, and a slower pace per holding. Common random numbers make the
objective a deterministic function of the order, so the search is reproducible.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from app.rc2.v3 import ttc as T
from app.rc2.v3 import ttc_recovery as TR

METHOD = "recovery_optimized_sequencing"
SEARCH_PATHS = 4000
AFTER = 5
SLOW_PACE = 0.5
RANDOM_MIXES = 24
SAFETY_FLOOR = 0.95
FULL_TOLERANCE = 0.005
STEPS = 16


@dataclass
class Outcome:
    p_success: float          # restoration: clear of a new call through AFTER sessions after settlement
    p_full: float             # proceeds repay the obligation
    market_value_sold: float
    selling_cost: float       # expected, currency
    sessions_to_cash: int
    expected_shortfall: float  # E[max(0, obligation left - cash)] after the sale (full recovery)

    @property
    def given_up(self) -> float:
        return self.market_value_sold + self.selling_cost


class Simulator:
    """Executes candidate orders on fixed joint paths (common random numbers)."""

    def __init__(self, m: Any, p: T.Prepared, obligation: float, next_obs_delay: int, pol: T.TTCPolicy,
                 paths: int = SEARCH_PATHS, seed: int = 11, sampling: str | None = None,
                 volume_scale: float = 1.0, cum: np.ndarray | None = None, window: int = TR.SALE_SESSIONS,
                 check_residual: bool = True) -> None:
        self.p, self.ob, self.d_next = p, float(obligation), int(next_obs_delay)
        self.window, self.check_residual = int(window), bool(check_residual)
        self.pol = replace(pol, paths=paths)
        hs = p.holdings
        ins = {str(i.key): i for i in getattr(m, "ins", [])}
        self.n = len(hs)
        self.price = np.array([h.value / max(h.shares, 1e-12) for h in hs])
        self.shares = np.array([h.shares for h in hs])
        self.per = np.array([h.per_session for h in hs]) * float(volume_scale)
        self.part = np.array([float(getattr(ins.get(h.key), "participation", 0.1) or 0.1) for h in hs])
        self.extra = np.array([float(getattr(ins.get(h.key), "extra_cost", h.cost) or 0.0) for h in hs])
        self.sig = np.array([math.sqrt((h.sigma_start ** 2 + h.sigma_anchor ** 2) / 2) for h in hs])
        self.k = float(getattr(m, "impact_k", 0.0) or 0.0)
        self.horizon = self.window + p.settle + AFTER + 2
        if cum is None:
            pp = p if sampling is None else replace(p, sampling=sampling)
            cum = T._paths(pp, paths, self.horizon, np.random.default_rng(seed)) if hs else np.zeros((paths, 1, 0))
        self.cum = cum
        self.growth = np.exp(cum) if hs else cum

    def cost(self, pace: np.ndarray) -> np.ndarray:
        return np.minimum(0.99, self.extra + self.k * self.sig * np.sqrt(np.minimum(1.0, pace * self.part)))

    def cap(self, pace: np.ndarray) -> np.ndarray:
        """The most of each holding that can be sold within the sale window at this pace."""
        return np.minimum(self.shares, pace * self.per * self.window)

    def run(self, q: np.ndarray, pace: np.ndarray) -> Outcome:
        p = self.p
        q = np.clip(np.asarray(q, dtype=float), 0.0, self.shares)
        if self.n == 0:
            left = self.ob - p.cash
            return Outcome(float(left <= 0), float(left <= 0), 0.0, 0.0, 0, max(0.0, left))
        rate = np.maximum(pace * self.per, 1e-12)
        n_sess = np.where(q > 1e-12, np.ceil(q / rate - 1e-9), 0).astype(int)
        s_used = int(n_sess.max()) if q.sum() > 1e-12 else 0
        c = self.cost(pace)
        net = np.zeros(self.cum.shape[0])
        cost_cash = np.zeros(self.cum.shape[0])
        for j in range(self.n):
            left = q[j]
            for t in range(min(n_sess[j], self.horizon)):
                f = min(left, rate[j])
                if f <= 0:
                    break
                gross = f * self.price[j] * self.growth[:, t, j]
                net += gross * (1 - c[j])
                cost_cash += gross * c[j]
                left -= f
        to_cash = s_used + p.settle if s_used else 0
        owed = self.ob * (1 + p.rate * to_cash / p.spy) - net
        resid = self.shares - q
        p_full = float((owed <= p.cash + 1e-6).mean())
        shortfall = float(np.maximum(0.0, owed - p.cash).mean())
        if not self.check_residual or resid.sum() <= 1e-9 * max(1.0, self.shares.sum()):
            ok = owed <= p.cash + 1e-6
        else:
            rp = TR._residual(p, q)
            keep = [j for j in range(self.n) if resid[j] > 1e-9]
            rec = T.recoverable(rp, [self.d_next], self.pol, cum=self.cum[:, :, keep])[self.d_next]["recoverable"]
            v0 = float((resid * self.price).sum())
            ratio = max(0.0, rec - p.cash) / max(v0, 1e-12)
            ok = np.ones(self.cum.shape[0], dtype=bool)
            for t in range(to_cash, min(to_cash + AFTER + 1, self.horizon)):
                vt = (resid[None, :] * self.price[None, :] * self.growth[:, max(t - 1, 0), :]).sum(axis=1) \
                    if t > 0 else np.full(self.cum.shape[0], v0)
                owed_t = owed + np.maximum(owed, 0) * p.rate * (t - to_cash) / p.spy
                ok &= owed_t <= p.cash + ratio * vt + 1e-6
        return Outcome(float(ok.mean()), p_full, float((q * self.price).sum()), float(cost_cash.mean()),
                       int(to_cash), shortfall)


class Optimizer:
    def __init__(self, sim: Simulator, incumbent: TR.Planner | None, seed: int = 5) -> None:
        self.sim, self.inc = sim, incumbent
        self.rng = np.random.default_rng(seed)
        self.evals = 0

    def _out(self, q: np.ndarray, pace: np.ndarray) -> Outcome:
        self.evals += 1
        return self.sim.run(q, pace)

    def directions(self) -> dict[str, Any]:
        """Order families q(t), t in [0, 1]: the incumbent's patterns and random mixes."""
        n = self.sim.n
        if self.inc is not None:
            out = dict(self.inc.strategies())
        else:
            out = self._patterns()
        if n > 1:
            for i in range(RANDOM_MIXES):
                w = self.rng.dirichlet(np.ones(n))
                out[f"mix {i + 1}"] = self._mix(w)
        return out

    def _patterns(self) -> dict[str, Any]:
        """The incumbent's four patterns over this simulator's sale window."""
        sim, n = self.sim, self.sim.n
        cap = sim.cap(np.ones(n))
        hs = sim.p.holdings
        out: dict[str, Any] = {"pro rata": lambda t: np.minimum(cap, t * cap)}
        for j, h in enumerate(hs):
            e = np.zeros(n)
            e[j] = 1.0
            out[f"only {h.key}"] = (lambda t, e=e: t * cap * e)

        def sequential(order: list[int]) -> Any:
            vals = cap * sim.price
            total = float(vals.sum())

            def f(t: float) -> np.ndarray:
                need, q = t * total, np.zeros(n)
                for j in order:
                    take = min(vals[j], need)
                    q[j] = take / max(sim.price[j], 1e-12)
                    need -= take
                    if need <= 0:
                        break
                return q
            return f
        if n > 1:
            out["fastest to sell first"] = sequential(sorted(range(n), key=lambda j: (hs[j].sessions_to_sell,
                                                                                         hs[j].cost)))
            out["riskiest first"] = sequential(sorted(range(n), key=lambda j: -hs[j].sigma_start * math.sqrt(
                max(1.0, min(hs[j].sessions_to_sell, T.SALE_WINDOW)))))
        return out

    def _mix(self, w: np.ndarray) -> Any:
        sim = self.sim
        cap = sim.cap(np.ones(sim.n))
        vals = cap * sim.price
        total = float(vals.sum())

        def f(t: float, w: np.ndarray = w) -> np.ndarray:
            return np.minimum(cap, t * total * w / np.maximum(sim.price, 1e-12))
        return f

    def _smallest(self, fn: Any, pace: np.ndarray, ok: Any) -> tuple[np.ndarray, Outcome] | None:
        top = self._out(fn(1.0), pace)
        if not ok(top):
            return None
        lo, hi, best = 0.0, 1.0, (fn(1.0), top)
        z = self._out(fn(0.0), pace)
        if ok(z):
            return fn(0.0), z
        for _ in range(STEPS):
            mid = (lo + hi) / 2
            o = self._out(fn(mid), pace)
            if ok(o):
                hi, best = mid, (fn(mid), o)
            else:
                lo = mid
        return best

    def search(self, ok: Any) -> tuple[str, np.ndarray, np.ndarray, Outcome, list[dict[str, Any]]] | None:
        n = self.sim.n
        full_pace = np.ones(n)
        tried, best = [], None
        for name, fn in self.directions().items():
            r = self._smallest(fn, full_pace, ok)
            tried.append({"strategy": name, "feasible": r is not None,
                          **({"value_given_up": r[1].given_up} if r else {})})
            if r and (best is None or r[1].given_up < best[3].given_up - 1e-6):
                best = (name, r[0], full_pace, r[1])
        if best is None:
            return None
        name, q, pace, o = best
        # Local search: move value between holdings, then rescale to the constraint.
        for frac in (0.2, 0.1, 0.05, 0.02):
            improved = True
            while improved:
                improved = False
                mv = float((q * self.sim.price).sum())
                for a in range(n):
                    for b in range(n):
                        if a == b or q[a] <= 0:
                            continue
                        d = min(q[a] * self.sim.price[a], frac * mv)
                        q2 = q.copy()
                        q2[a] -= d / self.sim.price[a]
                        q2[b] += d / self.sim.price[b]
                        cap = self.sim.cap(pace)
                        if q2[b] > cap[b] + 1e-9:
                            continue
                        r = self._smallest(self._scale(q2, cap), pace, ok)
                        if r and r[1].given_up < o.given_up - 1e-6:
                            q, o, improved, name = r[0], r[1], True, f"{name} + local search"
        # Slower pace per holding (less impact, more time at risk).
        for j in range(n):
            pace2 = pace.copy()
            pace2[j] = SLOW_PACE
            cap = self.sim.cap(pace2)
            if q[j] > cap[j] + 1e-9:
                continue
            r = self._smallest(self._scale(q, cap), pace2, ok)
            if r and r[1].given_up < o.given_up - 1e-6:
                q, o, pace = r[0], r[1], pace2
        return name, q, pace, o, tried

    @staticmethod
    def _scale(q: np.ndarray, cap: np.ndarray) -> Any:
        """Proportional family through q: t = 1 sells up to the cap along q's direction."""
        ratio = float(np.min(np.where(q > 1e-12, cap / np.maximum(q, 1e-12), np.inf))) if q.sum() > 0 else 1.0
        top = q * max(1.0, ratio)

        def f(t: float) -> np.ndarray:
            return np.minimum(cap, t * top)
        return f


def plan(m: Any, debt: float, delays: dict[str, int], kind: str = "restore", pending_proceeds: float = 0.0,
         pol: T.TTCPolicy = T.DEFAULT, target: str = "notice", paths: int = SEARCH_PATHS,
         seed: int = 11) -> dict[str, Any]:
    """The challenger's recovery order (advisory), comparable field by field with
    ``ttc_recovery.plan``."""
    inc = TR.plan(m, debt, delays, kind, pending_proceeds, pol, target)
    if not inc.get("order_needed"):
        return {**inc, "method": METHOD, "incumbent": {"order_needed": False}}
    ob = max(0.0, float(debt) - float(pending_proceeds))
    p = T.prepare(m, int(delays["call_and_grace"]))
    keys = [h.key for h in p.holdings]
    sim = Simulator(m, p, ob, int(delays["next_observation"]), pol, paths=paths, seed=seed)
    planner = TR.Planner(p, ob, int(delays["next_observation"]), pol, target, delays.get("escalation"))
    opt = Optimizer(sim, planner)
    q_inc = np.array([float(inc["order_quantity"].get(k, 0.0)) for k in keys])
    o_inc = sim.run(q_inc, np.ones(len(keys)))
    restore = inc["order_mode"] == "restore" or kind == "restore"
    res = None
    mode = "restore"
    if restore:
        need = max(SAFETY_FLOOR, o_inc.p_success) if inc["order_mode"] == "restore" else 0.99
        res = opt.search(lambda o: o.p_success >= need - 1e-12)
        target_used = need
    if res is None:
        # Full recovery over the full sale window (as the incumbent's full recovery).
        mode = "repay in full"
        fsim = Simulator(m, p, ob, int(delays["next_observation"]), pol, paths=paths, seed=seed,
                         window=T.SALE_WINDOW, check_residual=False)
        fopt = Optimizer(fsim, None)
        ones = np.ones(len(keys))
        o_inc = fsim.run(q_inc, ones)
        o_all = fsim.run(fsim.cap(ones), ones)
        best_p = max(o_all.p_full, o_inc.p_full)
        best_s = min(o_all.expected_shortfall, o_inc.expected_shortfall)
        need = max(0.0, best_p - FULL_TOLERANCE)
        slack = FULL_TOLERANCE * ob
        res = fopt.search(lambda o: o.p_full >= need - 1e-12 and o.expected_shortfall <= best_s + slack)
        target_used = need
        opt.evals += fopt.evals
        sim = fsim
        if res is None:
            q = fsim.cap(ones)
            res = ("sell all within the window", q, ones, o_all, [])
        mode = "repay in full" if res[3].p_full >= 0.5 else "sell all"
    name, q, pace, o, tried = res
    rate = np.maximum(pace * sim.per, 1e-12)
    sched, left, k = [], q.copy(), 0
    while left.sum() > 1e-9 and k < T.SALE_WINDOW:
        fill = np.minimum(left, rate)
        sched.append({"session_offset": k, "fills": dict(zip(keys, fill.tolist(), strict=True)),
                      "settles_after_sessions": int(p.settle)})
        left -= fill
        k += 1
    return {"order_needed": bool(q.sum() > 0), "kind": kind, "obligation_used": ob, "order_session": 0,
            "order_quantity": dict(zip(keys, q.tolist(), strict=True)),
            "pace": dict(zip(keys, pace.tolist(), strict=True)), "order_mode": mode, "strategy": name,
            "strategies_compared": tried, "market_value_sold": o.market_value_sold,
            "expected_selling_cost": o.selling_cost, "sessions_to_cash": o.sessions_to_cash,
            "p_success_planned": o.p_success, "p_full_planned": o.p_full, "target_used": target_used,
            "expected_shortfall": o.expected_shortfall,
            "expected_schedule": sched, "evaluations": opt.evals,
            "incumbent": {"order_quantity": inc["order_quantity"], "order_mode": inc["order_mode"],
                          "strategy": inc.get("strategy"), "market_value_sold": o_inc.market_value_sold,
                          "expected_selling_cost": o_inc.selling_cost, "p_success": o_inc.p_success,
                          "p_full": o_inc.p_full, "sessions_to_cash": o_inc.sessions_to_cash,
                          "expected_shortfall": o_inc.expected_shortfall},
            "basis": ("recovery-optimized sequencing: quantities and pace chosen on joint simulated paths; "
                      "restoration at the incumbent's own safety on the same paths, least value given up"),
            "advisory_only": True, "method": METHOD}
