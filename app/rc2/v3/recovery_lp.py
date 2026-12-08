"""Recovery planner, version 2 (research only, 8 Dec 2026; not used by the product).

Protocol: ``docs/research/RECOVERY_SEQUENCING_PROTOCOL.md``, addendum A. Version 1
(``recovery_opt``) searched hundreds of candidate orders against the same simulated paths that
judged them safe, allowed slower selling, and assumed holdings offset each other during the sale;
on real crypto history it failed more restorations than the incumbent. Version 2:

* **Scenario linear programme.** Variables: shares of each holding sold in each session of the
  sale window (at most the allowed share of volume, non-increasing over the window, at most the
  holding). Proceeds on every simulated path are linear in them. At two checkpoints, when the last
  sale settles and ``AFTER`` sessions later, the shortfall on a path is the obligation with
  interest, less proceeds and cash, less what remains valued at each holding's **own** bad-case
  recoverable fraction (no diversification assumed). Its expected value in the worst ``alpha`` of
  paths (Rockafellar-Uryasev) must be at most zero. ``alpha`` is the incumbent's own failure rate
  on the search paths (equal safety), never above 5%, never below 0.5%. Objective: the least value
  given up (market value sold plus selling cost). Solved exactly by HiGHS.
* **Verification on independent paths** (seed and size independent of the search): the order must
  restore the loan at least as often as the incumbent's order on those same paths; otherwise it is
  scaled up along its own direction until it does.
* **Full pace always**; the product's calibrated tails (crypto) through ``ttc.prepare``.
* **Full recovery:** the least expected shortfall in the worst 1% of paths over the full sale
  window; then the least value given up within 0.5% of the obligation of that minimum.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import numpy as np
from scipy.optimize import linprog
from scipy.sparse import coo_matrix

from app.rc2.v3 import recovery_opt as RO
from app.rc2.v3 import ttc as T
from app.rc2.v3 import ttc_recovery as TR

METHOD = "recovery_lp_v2"
SEARCH_PATHS = 3000
VERIFY_PATHS = 20000
FULL_SEARCH_PATHS = 1500
AFTER = RO.AFTER
ALPHA_MIN, ALPHA_MAX = 0.005, 0.05
FULL_ALPHA = 0.01
FULL_TOLERANCE = 0.005
STEP = 0.02


def _haircuts(p: T.Prepared, d_next: int, pol: T.TTCPolicy) -> np.ndarray:
    """Each holding's own bad-case recoverable value per unit of value (alone, no diversification)."""
    out = []
    for h in p.holdings:
        single = replace(p, holdings=[h], common=None, cash=0.0, joint="single holding")
        rec = T.recoverable(single, [d_next], pol)[d_next]["recoverable"]
        out.append(max(0.0, rec) / max(h.value, 1e-12))
    return np.array(out)


def _diversification(p: T.Prepared, q_ref: np.ndarray, hc: np.ndarray, d_next: int, pol: T.TTCPolicy,
                     sim: RO.Simulator) -> float:
    """The portfolio's own call level for the incumbent's remaining holdings, over the sum of
    their stand-alone bad-case levels (>= 1): the haircuts are scaled so that the programme holds
    the loan to the product's standard at that composition, not to a stricter one."""
    resid = np.array([h.shares for h in p.holdings]) - q_ref
    if resid.sum() <= 1e-9 or len(p.holdings) < 2:
        return 1.0
    rp = TR._residual(p, q_ref)
    keep = [j for j in range(len(p.holdings)) if resid[j] > 1e-9]
    rec = T.recoverable(rp, [d_next], pol, cum=sim.cum[:, :, keep])[d_next]["recoverable"] - p.cash
    alone = float((resid[keep] * sim.price[keep] * hc[keep]).sum())
    return float(np.clip(rec / max(alone, 1e-12), 1.0, 1.0 / max(float(hc[keep].max()), 1e-6)))


class LP:
    """The scenario LP over a sale window of ``window`` sessions."""

    def __init__(self, p: T.Prepared, obligation: float, window: int, growth: np.ndarray, haircut: np.ndarray,
                 cost: np.ndarray) -> None:
        self.p, self.ob, self.K = p, float(obligation), int(window)
        self.G = growth                       # (M, H, n) price multipliers
        self.n = len(p.holdings)
        self.price = np.array([h.value / max(h.shares, 1e-12) for h in p.holdings])
        self.shares = np.array([h.shares for h in p.holdings])
        self.per = np.array([h.per_session for h in p.holdings])
        self.h, self.c = haircut, cost

    def _idx(self, j: int, k: int) -> int:
        return j * self.K + k

    def _shortfall_rows(self, t: int) -> tuple[np.ndarray, np.ndarray]:
        """Shortfall on each path at checkpoint t as const - A @ x."""
        p, G = self.p, self.G
        m = G.shape[0]
        tt = min(t, G.shape[1]) - 1
        owed = self.ob * (1 + p.rate * t / p.spy)
        resid0 = (self.shares[None, :] * self.price[None, :] * G[:, tt, :] * self.h[None, :]).sum(axis=1)
        const = owed - p.cash - resid0
        A = np.zeros((m, self.n * self.K))
        for j in range(self.n):
            for k in range(self.K):
                A[:, self._idx(j, k)] = (self.price[j] * (1 - self.c[j]) * G[:, k, j]
                                         - self.price[j] * self.h[j] * G[:, tt, j])
        return const, A

    def solve_restore(self, alpha: float, settle: int) -> np.ndarray | None:
        nx = self.n * self.K
        m = self.G.shape[0]
        checkpoints = [self.K + settle, self.K + settle + AFTER]
        nz = len(checkpoints) * (m + 1)                 # per checkpoint: eta, z_1..z_m
        nv = nx + nz
        cobj = np.zeros(nv)
        for j in range(self.n):
            for k in range(self.K):
                cobj[self._idx(j, k)] = self.price[j] * (1 + self.c[j])
        rows, cols, vals, rhs = [], [], [], []
        r = 0
        for ci, t in enumerate(checkpoints):
            const, A = self._shortfall_rows(t)
            base = nx + ci * (m + 1)
            eta = base
            # z_m >= const_m - A_m x - eta  ->  -A_m x - eta - z_m <= -const_m
            for i in range(m):
                nzc = np.nonzero(A[i])[0]
                rows += [r] * (len(nzc) + 2)
                cols += list(nzc) + [eta, base + 1 + i]
                vals += list(-A[i, nzc]) + [-1.0, -1.0]
                rhs.append(-const[i])
                r += 1
            # eta + 1/(alpha m) sum z <= 0
            rows += [r] * (m + 1)
            cols += [eta] + list(range(base + 1, base + 1 + m))
            vals += [1.0] + [1.0 / (alpha * m)] * m
            rhs.append(0.0)
            r += 1
        # sum_k x_jk <= shares_j ; x_j,k+1 - x_jk <= 0
        for j in range(self.n):
            rows += [r] * self.K
            cols += [self._idx(j, k) for k in range(self.K)]
            vals += [1.0] * self.K
            rhs.append(float(self.shares[j]))
            r += 1
            for k in range(self.K - 1):
                rows += [r, r]
                cols += [self._idx(j, k + 1), self._idx(j, k)]
                vals += [1.0, -1.0]
                rhs.append(0.0)
                r += 1
        A_ub = coo_matrix((vals, (rows, cols)), shape=(r, nv)).tocsr()
        bounds: list[tuple[float | None, float | None]] = [(0.0, float(self.per[j])) for j in range(self.n)
                                                          for _ in range(self.K)]
        for _ in checkpoints:
            bounds += [(None, None)] + [(0.0, None)] * m
        res = linprog(cobj, A_ub=A_ub, b_ub=np.array(rhs), bounds=bounds, method="highs")
        if res.status != 0:
            return None
        x = res.x[:nx].reshape(self.n, self.K)
        return np.minimum(self.shares, x.sum(axis=1))

    def solve_full(self, alpha: float, settle: int, cap_cvar: float | None = None) -> tuple[np.ndarray, float] | None:
        """Minimise the tail shortfall (cap_cvar None) or the value given up with the tail shortfall
        capped."""
        nx = self.n * self.K
        m = self.G.shape[0]
        t = self.K + settle
        owed = self.ob * (1 + self.p.rate * t / self.p.spy)
        # shortfall = owed - cash - sum x * price * (1-c) * G[:,k,j]
        P = np.zeros((m, nx))
        for j in range(self.n):
            for k in range(self.K):
                P[:, self._idx(j, k)] = self.price[j] * (1 - self.c[j]) * self.G[:, k, j]
        const = owed - self.p.cash
        nv = nx + m + 1
        eta = nx
        rows, cols, vals, rhs = [], [], [], []
        r = 0
        for i in range(m):
            nzc = np.nonzero(P[i])[0]
            rows += [r] * (len(nzc) + 2)
            cols += list(nzc) + [eta, nx + 1 + i]
            vals += list(-P[i, nzc]) + [-1.0, -1.0]
            rhs.append(-const)
            r += 1
        cobj = np.zeros(nv)
        if cap_cvar is None:
            cobj[eta] = 1.0
            cobj[nx + 1:] = 1.0 / (alpha * m)
            # tie-break towards less value given up
            for j in range(self.n):
                for k in range(self.K):
                    cobj[self._idx(j, k)] = 1e-9 * self.price[j]
        else:
            for j in range(self.n):
                for k in range(self.K):
                    cobj[self._idx(j, k)] = self.price[j] * (1 + self.c[j])
            rows += [r] * (m + 1)
            cols += [eta] + list(range(nx + 1, nx + 1 + m))
            vals += [1.0] + [1.0 / (alpha * m)] * m
            rhs.append(cap_cvar)
            r += 1
        for j in range(self.n):
            rows += [r] * self.K
            cols += [self._idx(j, k) for k in range(self.K)]
            vals += [1.0] * self.K
            rhs.append(float(self.shares[j]))
            r += 1
            for k in range(self.K - 1):
                rows += [r, r]
                cols += [self._idx(j, k + 1), self._idx(j, k)]
                vals += [1.0, -1.0]
                rhs.append(0.0)
                r += 1
        A_ub = coo_matrix((vals, (rows, cols)), shape=(r, nv)).tocsr()
        bounds: list[tuple[float | None, float | None]] = [(0.0, float(self.per[j])) for j in range(self.n)
                                                          for _ in range(self.K)]
        bounds += [(None, None)] + [(0.0, None)] * m
        res = linprog(cobj, A_ub=A_ub, b_ub=np.array(rhs), bounds=bounds, method="highs")
        if res.status != 0:
            return None
        x = res.x[:nx].reshape(self.n, self.K)
        cvar = float(res.x[eta] + res.x[nx + 1:].sum() / (alpha * m))
        return np.minimum(self.shares, x.sum(axis=1)), cvar


def _size(sim: RO.Simulator, q: np.ndarray, ok: Any) -> np.ndarray | None:
    """The smallest order along q's mix (up to what can be sold) for which ``ok`` holds."""
    ones = np.ones(sim.n)
    fn = RO.Optimizer._scale(q, sim.cap(ones))
    opt = RO.Optimizer(sim, None)
    r = opt._smallest(fn, ones, ok)
    return r[0] if r is not None else q


def _step_up(sim: RO.Simulator, q: np.ndarray, ok: Any) -> np.ndarray:
    """Scale the order up along its own direction (within what can be sold) until ``ok``."""
    ones = np.ones(sim.n)
    cap = sim.cap(ones)
    s = 1.0
    while not ok(sim.run(np.minimum(cap, q * s), ones)):
        if np.all(np.minimum(cap, q * s) >= cap - 1e-9) or s > 50:
            break
        s *= 1 + STEP
        if q.sum() <= 0:
            q = cap * 0.01
    return np.minimum(cap, q * s)


def plan(m: Any, debt: float, delays: dict[str, int], kind: str = "restore", pending_proceeds: float = 0.0,
         pol: T.TTCPolicy = T.DEFAULT, target: str = "notice", seed: int = 11) -> dict[str, Any]:
    """Version 2's recovery order (advisory), comparable field by field with ``ttc_recovery.plan``."""
    inc = TR.plan(m, debt, delays, kind, pending_proceeds, pol, target)
    if not inc.get("order_needed"):
        return {**inc, "method": METHOD, "incumbent": {"order_needed": False}}
    ob = max(0.0, float(debt) - float(pending_proceeds))
    p = T.prepare(m, int(delays["call_and_grace"]))
    keys = [h.key for h in p.holdings]
    n = len(keys)
    ones = np.ones(n)
    d_next = int(delays["next_observation"])
    q_inc = np.array([float(inc["order_quantity"].get(k, 0.0)) for k in keys])
    cost = np.array([h.cost for h in p.holdings])
    restore = inc["order_mode"] == "restore"
    mode = "restore"
    q: np.ndarray | None = None
    info: dict[str, Any] = {}
    if restore:
        search = RO.Simulator(m, p, ob, d_next, pol, paths=SEARCH_PATHS, seed=seed)
        p_inc_search = search.run(q_inc, ones).p_success
        alpha = float(np.clip(1.0 - p_inc_search, ALPHA_MIN, ALPHA_MAX))
        hc = _haircuts(p, d_next, replace(pol, paths=SEARCH_PATHS))
        hc = hc * _diversification(p, q_inc, hc, d_next, replace(pol, paths=SEARCH_PATHS), search)
        lp = LP(p, ob, TR.SALE_SESSIONS, search.growth, hc, cost)
        q = lp.solve_restore(alpha, p.settle)
        if q is not None and q.sum() > 0:
            # The programme sets the mix; its size is the smallest along that mix that matches the
            # incumbent's safety on the search paths (CVaR alone is a conservative stand-in).
            q = _size(search, q, lambda o: o.p_success >= p_inc_search - 1e-12)
        verify = RO.Simulator(m, p, ob, d_next, pol, paths=VERIFY_PATHS, seed=seed + 7919)
        need = verify.run(q_inc, ones).p_success
        if q is not None:
            q = _step_up(verify, q, lambda o: o.p_success >= need - 1e-12)
            if verify.run(q, ones).p_success < need - 1e-12:
                q = None
        info = {"alpha": alpha, "incumbent_p_success_verification": need}
        sim = verify
        if q is None:
            # Never worse than the incumbent: its restoration order stands when the programme cannot
            # match its safety.
            q, info["fallback"] = q_inc.copy(), "incumbent order (the programme could not match its safety)"
    if q is None:
        mode = "repay in full"
        fsearch = RO.Simulator(m, p, ob, d_next, pol, paths=FULL_SEARCH_PATHS, seed=seed, window=T.SALE_WINDOW,
                               check_residual=False)
        need_sessions = max(float(h.shares / max(h.per_session, 1e-12)) for h in p.holdings)
        window = int(min(T.SALE_WINDOW, max(1, np.ceil(need_sessions))))
        lp = LP(p, ob, window, fsearch.growth, np.zeros(n), cost)
        o_inc_s = fsearch.run(q_inc, ones)
        p_inc_search = o_inc_s.p_full
        alpha = float(np.clip(1.0 - p_inc_search, ALPHA_MIN, 0.5))
        got = lp.solve_full(alpha, p.settle, cap_cvar=0.0)
        if got is None:                                # equal safety unreachable: least tail shortfall
            got = lp.solve_full(alpha, p.settle)
        q = got[0] if got is not None else None
        if q is not None and q.sum() > 0:
            q = _size(fsearch, q, lambda o: o.p_full >= p_inc_search - 1e-12
                      and o.expected_shortfall <= o_inc_s.expected_shortfall + 1e-6)
        fver = RO.Simulator(m, p, ob, d_next, pol, paths=VERIFY_PATHS, seed=seed + 7919, window=T.SALE_WINDOW,
                            check_residual=False)
        o_inc = fver.run(q_inc, ones)
        if q is not None:
            q = _step_up(fver, q, lambda o: o.p_full >= o_inc.p_full - 1e-12
                         and o.expected_shortfall <= o_inc.expected_shortfall + 1e-6)
        else:
            q = fver.cap(ones)
        info = {"full_alpha": alpha}
        sim = fver
        o = fver.run(q, ones)
        if not (o.p_full >= o_inc.p_full - 1e-12 and o.expected_shortfall <= o_inc.expected_shortfall + 1e-6):
            q, info["fallback"] = q_inc.copy(), "incumbent order (the programme could not match it)"
            o = fver.run(q, ones)
        mode = "repay in full" if o.p_full >= 0.5 else "sell all"
    o = sim.run(q, ones)
    o_inc = sim.run(q_inc, ones)
    return {"order_needed": bool(q.sum() > 0), "kind": kind, "obligation_used": ob, "order_session": 0,
            "order_quantity": dict(zip(keys, q.tolist(), strict=True)), "pace": dict.fromkeys(keys, 1.0),
            "order_mode": mode, "strategy": "scenario LP (CVaR) + independent verification",
            "market_value_sold": o.market_value_sold, "expected_selling_cost": o.selling_cost,
            "sessions_to_cash": o.sessions_to_cash, "p_success_verified": o.p_success, "p_full_verified": o.p_full,
            "expected_shortfall": o.expected_shortfall, **info,
            "incumbent": {"order_quantity": inc["order_quantity"], "order_mode": inc["order_mode"],
                          "strategy": inc.get("strategy"), "market_value_sold": o_inc.market_value_sold,
                          "expected_selling_cost": o_inc.selling_cost, "p_success": o_inc.p_success,
                          "p_full": o_inc.p_full, "sessions_to_cash": o_inc.sessions_to_cash,
                          "expected_shortfall": o_inc.expected_shortfall},
            "advisory_only": True, "method": METHOD}
