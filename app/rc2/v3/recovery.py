"""Recovery execution and state-conditional recoverable obligation (RC2 v0.3).

Execution: from a start session (per path), each instrument sells at most
participation x executable market volume per session; nothing sells on a zero-volume,
suspended or limit-locked session; a low positive volume sells partially. The net price
is P x level x (1 - extra_cost - k x sigma_t x sqrt(sold / volume)): stressed spread
beyond the bid, execution fee and square-root impact at the actual participation.
Proceeds settle ``settle`` sessions after the sale. A target value stops the sale once
cumulative net proceeds reach it (selective recovery); without a target the whole
remaining collateral is sold. Quantity unsold within the recovery horizon has no
recovery value (stated assumption; inventory A-12).

Recoverable obligation at a state: the alpha expected shortfall, over continuation
scenarios started from that state, of (cash + net proceeds) divided by the distress
obligation growth until settlement, as a share of current market value. This is the
direct calculation the review asked for; it replaces RC1's

    1 - H0 x sigma_t / sigma_0 x sqrt(1 / nu_t)

which multiplies an already-stressed haircut by further risk factors. ``RecoverySurface``
tabulates the direct calculation on a grid of portfolio states (volatility multiplier,
volume state, suspension, remaining-quantity share) and interpolates; ``validate``
measures the interpolation, and RC1's formula, against direct nested simulation at
actual simulated states.
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from app.rc2.v3.scenarios import Instrument, Scenarios, simulate


@dataclass
class Execution:
    proceeds: np.ndarray        # (M,) net proceeds
    gross: np.ndarray           # (M,) value at the reference price before costs
    sold: np.ndarray            # (M, n) quantity sold
    last_sale: np.ndarray       # (M,) session of the last sale (start if nothing sold)
    complete: np.ndarray        # (M,) bool: target or full quantity reached
    proceeds_by: np.ndarray | None = None   # (M, n) net proceeds per instrument
    # With per-session discount factors: each session's proceeds discounted from its own
    # settlement (the debt is reduced when they settle), total and per instrument.
    proceeds_disc: np.ndarray | None = None
    proceeds_disc_by: np.ndarray | None = None


def execute(sc: Scenarios, ins: list[Instrument], qty: np.ndarray, start: np.ndarray, impact_k: float,
            target: np.ndarray | None = None, max_sessions: int = 120, disc: np.ndarray | None = None) -> Execution:
    m = sc.level.shape[0]
    n = len(ins)
    q = np.broadcast_to(np.asarray(qty, dtype=float), (m, n)).copy() if np.ndim(qty) == 1 else np.asarray(qty).copy()
    start = np.asarray(start, dtype=int)
    price = np.array([i.price for i in ins])
    extra = np.array([i.extra_cost for i in ins])
    part = np.array([i.participation for i in ins])
    tgt = np.full(m, np.inf) if target is None else np.asarray(target, dtype=float)
    got = np.zeros(m)
    gross = np.zeros(m)
    sold = np.zeros((m, n))
    got_by = np.zeros((m, n))
    got_d = np.zeros(m)
    got_d_by = np.zeros((m, n))
    last = start.copy()
    rem = q.copy()
    t_end = min(sc.horizon, int(start.max()) + max_sessions) if m else 0
    rows = np.arange(m)
    for t in range(int(start.min()) if m else 0, t_end + 1):
        active = (t >= start) & (t < start + max_sessions) & (got < tgt - 1e-12) & (rem.sum(axis=1) > 1e-12)
        if not active.any():
            if t > int(start.max()):
                break
            continue
        vol = sc.volume[:, t]
        cap = np.minimum(rem, part * vol)
        cap = np.where(active[:, None], cap, 0.0)
        frac = np.where(vol > 0, cap / np.maximum(vol, 1e-12), 0.0)
        px = price * sc.level[:, t]
        net = px * np.maximum(0.0, 1 - extra - impact_k * sc.sigma[:, t] * np.sqrt(frac))
        val = (cap * net).sum(axis=1)
        need = tgt - got
        scale = np.ones_like(val)
        over = val > need
        scale[over] = np.where(val[over] > 0, np.maximum(need[over], 0.0) / np.maximum(val[over], 1e-300), 0.0)
        cap = cap * scale[:, None]
        got += (cap * net).sum(axis=1)
        got_by += cap * net
        if disc is not None:
            got_d += (cap * net).sum(axis=1) * disc[t]
            got_d_by += cap * net * disc[t]
        gross += (cap * px).sum(axis=1)
        sold += cap
        rem -= cap
        last = np.where(cap.sum(axis=1) > 0, t, last)
    done = (got >= tgt - 1e-9) | (rem.sum(axis=1) <= 1e-9)
    del rows
    return Execution(got, gross, sold, last, done, got_by, got_d if disc is not None else None,
                     got_d_by if disc is not None else None)


def session_discount(g_dist: np.ndarray, settle: int, growth_from: int, sessions: int) -> np.ndarray:
    """Discount factor per session of an inner simulation for proceeds received then: the
    distress obligation's growth from the state to that session's settlement (v0.5.12: the
    recoverable value discounts each sale's proceeds from its own settlement, not all
    proceeds to the last sale of the whole recovery)."""
    g0 = g_dist[min(growth_from, g_dist.size - 1)]
    return np.asarray(g0 / growth_factor(g_dist, growth_from + np.arange(sessions) + settle))


def growth_factor(g: np.ndarray, sessions: np.ndarray) -> np.ndarray:
    return g[np.clip(sessions, 0, g.size - 1)]


@dataclass
class RecoverySurface:
    grid_s: np.ndarray
    grid_dx: np.ndarray
    grid_q: np.ndarray
    table: np.ndarray            # (2 susp, s, dx, q), or (2 susp, carry, s, dx, q) with ``grid_c``
    grace: int
    alpha: float
    inner_paths: int
    seconds: float
    meta: dict[str, Any] = field(default_factory=dict)
    grid_c: np.ndarray | None = None     # outstanding carry (weighted log move), ascending, both signs

    def in_domain(self, s: np.ndarray, dx: np.ndarray, qmax: np.ndarray, qmin: np.ndarray, susp: np.ndarray,
                  carry: np.ndarray | None = None) -> np.ndarray:
        """True where the summary state lies inside the tabulated grid: volatility and volume
        state within range, outstanding carry (from a limit close or a suspension, either
        sign) within the tabulated range, residual legs proportional within a factor 1.5 and
        suspension all-or-nothing. Outside it the surface clips, and decisions that matter
        are made by the direct computation (``recoverable_direct_multi``)."""
        ok = (s >= self.grid_s[0] - 1e-9) & (s <= self.grid_s[-1] + 1e-9)
        ok &= (dx >= self.grid_dx[0] - 1e-9) & (dx <= self.grid_dx[-1] + 1e-9)
        ok &= (qmin >= qmax / 1.5 - 1e-12)
        ok &= (susp <= 1e-9) | (susp >= 1 - 1e-9)
        if self.grid_c is not None and carry is not None:
            ok &= (carry >= self.grid_c[0] - 1e-9) & (carry <= self.grid_c[-1] + 1e-9)
        elif carry is not None:
            ok &= np.abs(carry) <= 1e-9
        return np.asarray(ok)

    def weights(self, s: np.ndarray, dx: np.ndarray, qshare: np.ndarray, susp: np.ndarray,
                carry: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
        """Flat table indices and weights of the multilinear interpolation (log volatility,
        volume state, remaining share, carry when tabulated; suspension blended linearly):
        value = (table.ravel()[idx] * w).sum(axis=1). Identical to the nested form, and
        reusable across surfaces with the same grids (``stack_eval``)."""
        s = np.atleast_1d(np.asarray(s, dtype=float))
        m = s.size
        ls = np.log(np.clip(s, self.grid_s[0], self.grid_s[-1]))
        lg = np.log(self.grid_s)
        d = np.clip(np.broadcast_to(dx, (m,)), self.grid_dx[0], self.grid_dx[-1])
        qq = np.clip(np.broadcast_to(qshare, (m,)), self.grid_q[0], self.grid_q[-1])
        f = np.clip(np.broadcast_to(susp, (m,)), 0.0, 1.0)
        i = np.clip(np.searchsorted(lg, ls) - 1, 0, lg.size - 2)
        j = np.clip(np.searchsorted(self.grid_dx, d) - 1, 0, self.grid_dx.size - 2)
        k = np.clip(np.searchsorted(self.grid_q, qq) - 1, 0, self.grid_q.size - 2)
        a = (ls - lg[i]) / (lg[i + 1] - lg[i])
        b = (d - self.grid_dx[j]) / (self.grid_dx[j + 1] - self.grid_dx[j])
        c = (qq - self.grid_q[k]) / (self.grid_q[k + 1] - self.grid_q[k])
        axes: list[tuple[np.ndarray, np.ndarray]] = [(np.zeros(m, dtype=int), 1 - f)]   # susp corner 0 ...
        axes_hi: list[tuple[np.ndarray, np.ndarray]] = [(np.ones(m, dtype=int), f)]
        if self.grid_c is not None:
            cv = np.clip(np.zeros(m) if carry is None else np.broadcast_to(carry, (m,)), self.grid_c[0],
                         self.grid_c[-1])
            ci = np.clip(np.searchsorted(self.grid_c, cv) - 1, 0, self.grid_c.size - 2)
            wc = (cv - self.grid_c[ci]) / (self.grid_c[ci + 1] - self.grid_c[ci])
            axes.append((ci, 1 - wc))
            axes_hi.append((ci + 1, wc))
        for lo_i, w in ((i, a), (j, b), (k, c)):
            axes.append((lo_i, 1 - w))
            axes_hi.append((lo_i + 1, w))
        shape = self.table.shape
        strides = [int(np.prod(shape[ax + 1:])) for ax in range(len(shape))]
        idx = np.zeros((m, 1), dtype=np.int64)
        wt = np.ones((m, 1))
        for ax in range(len(axes)):
            lo_i, w_lo = axes[ax]
            hi_i, w_hi = axes_hi[ax]
            idx = np.concatenate([idx + (lo_i * strides[ax])[:, None], idx + (hi_i * strides[ax])[:, None]], axis=1)
            wt = np.concatenate([wt * w_lo[:, None], wt * w_hi[:, None]], axis=1)
        return idx, wt

    def __call__(self, s: np.ndarray, dx: np.ndarray, qshare: np.ndarray, susp: np.ndarray,
                 carry: np.ndarray | None = None) -> np.ndarray:
        shape = np.shape(s)
        idx, w = self.weights(s, dx, qshare, susp, carry)
        return (self.table.reshape(-1)[idx] * w).sum(axis=1).reshape(shape)

    def _call_nested(self, s: np.ndarray, dx: np.ndarray, qshare: np.ndarray, susp: np.ndarray,
                     carry: np.ndarray | None = None) -> np.ndarray:
        """Reference implementation (nested loops), kept for the equivalence test."""
        if self.grid_c is not None:
            c = np.clip(np.zeros_like(np.asarray(s, dtype=float)) if carry is None else carry,
                        self.grid_c[0], self.grid_c[-1])
            ci = np.clip(np.searchsorted(self.grid_c, c) - 1, 0, self.grid_c.size - 2)
            w = (c - self.grid_c[ci]) / (self.grid_c[ci + 1] - self.grid_c[ci])
            out = np.zeros(np.shape(c))
            for dc, wc in ((0, 1 - w), (1, w)):
                tabs = self.table[:, ci + dc]                     # (2, M, s, dx, q) via fancy index
                out = out + wc * self._interp_rows(np.broadcast_to(s, c.shape), np.broadcast_to(dx, c.shape),
                                                   np.broadcast_to(qshare, c.shape),
                                                   np.broadcast_to(susp, c.shape), tabs)
            return out
        return self._interp(s, dx, qshare, susp, self.table)

    def _interp_rows(self, s: np.ndarray, dx: np.ndarray, qshare: np.ndarray, susp: np.ndarray,
                     tabs: np.ndarray) -> np.ndarray:
        """Like ``_interp`` with a per-row table (tabs: (2, M, s, dx, q))."""
        ls = np.log(np.clip(s, self.grid_s[0], self.grid_s[-1]))
        lg = np.log(self.grid_s)
        d = np.clip(dx, self.grid_dx[0], self.grid_dx[-1])
        qq = np.clip(qshare, self.grid_q[0], self.grid_q[-1])
        i = np.clip(np.searchsorted(lg, ls) - 1, 0, lg.size - 2)
        j = np.clip(np.searchsorted(self.grid_dx, d) - 1, 0, self.grid_dx.size - 2)
        k = np.clip(np.searchsorted(self.grid_q, qq) - 1, 0, self.grid_q.size - 2)
        a = (ls - lg[i]) / (lg[i + 1] - lg[i])
        b = (d - self.grid_dx[j]) / (self.grid_dx[j + 1] - self.grid_dx[j])
        cc = (qq - self.grid_q[k]) / (self.grid_q[k + 1] - self.grid_q[k])
        r = np.arange(np.size(ls))
        res = []
        for sus in (0, 1):
            out = 0.0
            for di, wa in ((0, 1 - a), (1, a)):
                for dj, wb in ((0, 1 - b), (1, b)):
                    for dk, wcq in ((0, 1 - cc), (1, cc)):
                        out = out + wa * wb * wcq * tabs[sus][r, i + di, j + dj, k + dk]
            res.append(np.asarray(out))
        f = np.clip(susp, 0.0, 1.0)
        return (1 - f) * res[0] + f * res[1]

    def _interp(self, s: np.ndarray, dx: np.ndarray, qshare: np.ndarray, susp: np.ndarray,
                table: np.ndarray) -> np.ndarray:
        ls = np.log(np.clip(s, self.grid_s[0], self.grid_s[-1]))
        lg = np.log(self.grid_s)
        d = np.clip(dx, self.grid_dx[0], self.grid_dx[-1])
        qq = np.clip(qshare, self.grid_q[0], self.grid_q[-1])

        def interp3(tab: np.ndarray) -> np.ndarray:
            i = np.clip(np.searchsorted(lg, ls) - 1, 0, lg.size - 2)
            j = np.clip(np.searchsorted(self.grid_dx, d) - 1, 0, self.grid_dx.size - 2)
            k = np.clip(np.searchsorted(self.grid_q, qq) - 1, 0, self.grid_q.size - 2)
            a = (ls - lg[i]) / (lg[i + 1] - lg[i])
            b = (d - self.grid_dx[j]) / (self.grid_dx[j + 1] - self.grid_dx[j])
            c = (qq - self.grid_q[k]) / (self.grid_q[k + 1] - self.grid_q[k])
            out = 0.0
            for di, wa in ((0, 1 - a), (1, a)):
                for dj, wb in ((0, 1 - b), (1, b)):
                    for dk, wc in ((0, 1 - c), (1, c)):
                        out = out + wa * wb * wc * tab[i + di, j + dj, k + dk]
            return np.asarray(out)
        f = np.clip(susp, 0.0, 1.0)
        return (1 - f) * interp3(table[0]) + f * interp3(table[1])


def stack_eval(surfaces: list[RecoverySurface], s: np.ndarray, dx: np.ndarray, qshare: np.ndarray,
               susp: np.ndarray, carry: np.ndarray | None = None) -> np.ndarray:
    """Values of several surfaces with identical grids at the same states: (len(surfaces), m)."""
    first = surfaces[0]
    idx, w = first.weights(s, dx, qshare, susp, carry)
    tabs = np.stack([sf.table.reshape(-1) for sf in surfaces])
    return np.asarray((tabs[:, idx] * w[None]).sum(axis=2))


def recoverable_direct(ins: list[Instrument], qty: np.ndarray, var_mult: np.ndarray, x0: np.ndarray,
                       susp0: np.ndarray, grace: int, settle: int, g_dist: np.ndarray, alpha: float, m_in: int,
                       horizon: int, impact_k: float, rng: np.random.Generator, lam: float,
                       process: dict[str, Any] | None = None, susp_remaining: np.ndarray | None = None,
                       carry0: np.ndarray | None = None, growth_from: int = 0) -> float:
    """Direct nested calculation at one state: share of current value recoverable at alpha ES.
    ``susp_remaining`` (default: the mean suspension length), ``carry0`` (outstanding limit
    carry) and ``growth_from`` (sessions of debt growth already elapsed) describe a mid-path
    state exactly, for validating the surface."""
    rem = np.where(susp0, np.array([max(1.0, i.susp_mean) for i in ins]), 0.0) if susp_remaining is None \
        else susp_remaining
    sc = simulate(ins, m_in, grace + horizon + 1, rng, var_mult=var_mult, x0=x0, susp0=susp0,
                  susp_remaining=rem, lam=lam, carry0=carry0, **(process or {}))
    ex = execute(sc, ins, qty, np.full(m_in, grace + 1), impact_k, None, horizon,
                 session_discount(g_dist, settle, growth_from, sc.level.shape[1]))
    v = float(qty @ np.array([i.price for i in ins]))
    cover = np.asarray(ex.proceeds_disc, dtype=float) / max(v, 1e-12)
    k = max(1, math.ceil((1 - alpha) * cover.size))
    return float(np.sort(cover)[:k].mean())


def recoverable_direct_block(ins: list[Instrument], qty: np.ndarray, qscales: list[float], var_mult: np.ndarray,
                             x0: np.ndarray, susp0: np.ndarray, delays: list[int], settle: int, g_dist: np.ndarray,
                             alpha: float, m_in: int, horizon: int, impact_k: float, rng: np.random.Generator,
                             lam: float, process: dict[str, Any] | None = None,
                             susp_remaining: np.ndarray | None = None, carry0: np.ndarray | None = None,
                             growth_from: int = 0, return_se: bool = False, _short: bool = True,
                             _need_complete: bool = False) -> Any:
    """Direct nested recoverable share for a block of ``B`` starting states at once.

    ``var_mult`` and ``x0`` are (B, n): each state gets its own ``m_in`` inner paths (one
    vectorised simulation for the block). Within a state the same inner paths serve every
    remaining-share scale in ``qscales`` and every action delay (the market evolution does
    not depend on the quantity sold, so quantity and delay comparisons are exact common-path
    comparisons). Returns (B, len(qscales), len(delays)), delays sorted ascending."""
    if _short and horizon > SHORT_SALE_HORIZON:
        # Sales of liquid holdings finish within a few sessions: try a short sale window and
        # keep it only if every inner path sold out within it; otherwise the full window.
        got = recoverable_direct_block(ins, qty, qscales, var_mult, x0, susp0, delays, settle, g_dist, alpha, m_in,
                                       SHORT_SALE_HORIZON, impact_k, rng, lam, process, susp_remaining, carry0,
                                       growth_from, True, False, True)
        if got is not None:
            return got if return_se else got[0]
    vm = np.atleast_2d(np.asarray(var_mult, dtype=float))
    xs = np.atleast_2d(np.asarray(x0, dtype=float))
    b = vm.shape[0]
    n = len(ins)
    rem = np.where(susp0, np.array([max(1.0, i.susp_mean) for i in ins]), 0.0) if susp_remaining is None \
        else susp_remaining
    ds = sorted({int(d) for d in delays})
    sc = simulate(ins, b * m_in, ds[-1] + horizon + 1, rng, var_mult=np.repeat(vm, m_in, axis=0),
                  x0=np.repeat(xs, m_in, axis=0), susp0=np.broadcast_to(susp0, (b * m_in, n)),
                  susp_remaining=np.broadcast_to(rem, (b * m_in, n)), lam=lam,
                  carry0=(None if carry0 is None else np.broadcast_to(carry0, (b * m_in, n))), **(process or {}))
    v = float(qty @ np.array([i.price for i in ins]))
    k = max(1, math.ceil((1 - alpha) * m_in))
    disc = session_discount(g_dist, settle, growth_from, sc.level.shape[1])
    out = np.empty((b, len(qscales), len(ds)))
    se = np.empty((b, len(qscales), len(ds)))
    for qi, qs in enumerate(qscales):
        for di, d in enumerate(ds):
            ex = execute(sc, ins, qty * qs, np.full(b * m_in, d + 1), impact_k, None, horizon, disc)
            if _need_complete and not bool(np.all(ex.complete)):
                return None
            cover = np.asarray(ex.proceeds_disc, dtype=float) / max(v * qs, 1e-12)
            tail = np.sort(cover.reshape(b, m_in), axis=1)[:, :k]
            out[:, qi, di] = tail.mean(axis=1)
            # Standard error of the tail mean (the spread of the tail samples over their
            # count): the estimate's own noise, used for adaptive precision.
            se[:, qi, di] = tail.std(axis=1, ddof=1) / math.sqrt(k) if k > 1 else 0.0
    if return_se:
        return out, se
    return out


def recoverable_direct_multi(ins: list[Instrument], qty: np.ndarray, var_mult: np.ndarray, x0: np.ndarray,
                             susp0: np.ndarray, delays: list[int], settle: int, g_dist: np.ndarray, alpha: float,
                             m_in: int, horizon: int, impact_k: float, rng: np.random.Generator, lam: float,
                             process: dict[str, Any] | None = None, susp_remaining: np.ndarray | None = None,
                             carry0: np.ndarray | None = None, growth_from: int = 0,
                             adaptive: bool = False) -> dict[int, float]:
    """Direct nested recoverable share at several action delays from one set of inner paths
    (the same market evolution, sale starting after each delay): consistent across delays
    and one simulation instead of one per delay. With ``adaptive``, recomputed on more paths
    (at most x4) when the measured tail noise exceeds the target, as the lifecycle's own
    direct estimates are."""
    ds = sorted({int(d) for d in delays})
    r, se = recoverable_direct_block(ins, qty, [1.0], np.asarray(var_mult, dtype=float)[None, :],
                                     np.asarray(x0, dtype=float)[None, :], susp0, ds, settle, g_dist, alpha, m_in,
                                     horizon, impact_k, rng, lam, process, susp_remaining, carry0, growth_from,
                                     return_se=True)
    if adaptive:
        need = math.ceil((float(se.max()) / max(SURFACE_SE_TARGET, 1e-9)) ** 2)
        if need > 1:
            f_ = int(min(4, 2 ** math.ceil(math.log2(need))))
            r = recoverable_direct_block(ins, qty, [1.0], np.asarray(var_mult, dtype=float)[None, :],
                                         np.asarray(x0, dtype=float)[None, :], susp0, ds, settle, g_dist, alpha,
                                         m_in * f_, horizon, impact_k, rng, lam, process, susp_remaining, carry0,
                                         growth_from)
    return {d: float(r[0, 0, i]) for i, d in enumerate(ds)}


def recoverable_direct_states(ins: list[Instrument], q: np.ndarray, level: np.ndarray, var_mult: np.ndarray,
                              x0: np.ndarray, susp0: np.ndarray, carry0: np.ndarray | None, delays: list[int],
                              settle: int, g_dist: np.ndarray, alpha: float, m_in: int, horizon: int,
                              impact_k: float, rng: np.random.Generator, lam: float,
                              process: dict[str, Any] | None = None, growth_from: int = 0,
                              max_rows: int = 8000, adaptive: bool = False) -> np.ndarray:
    """Direct nested recoverable share of current value for ``B`` arbitrary states at once:
    each state has its own residual holdings ``q`` (B, n) (heterogeneous residuals are exact),
    current price levels ``level`` (B, n) relative to ``ins`` prices, volatility multipliers,
    volume states, suspension flags and outstanding carry. Returns (B, len(delays)), delays
    ascending. This is the direct estimator the lifecycle falls back to wherever the surface
    cannot represent the state (directive section 4.3)."""
    q = np.atleast_2d(np.asarray(q, dtype=float))
    b = q.shape[0]
    ds = sorted({int(d) for d in delays})
    out = np.empty((b, len(ds)))
    se = np.zeros((b, len(ds)))
    per = max(1, max_rows // max(1, m_in))
    price = np.array([i.price for i in ins])
    rem_default = np.array([max(1.0, i.susp_mean) for i in ins])
    k = max(1, math.ceil((1 - alpha) * m_in))
    for a in range(0, b, per):
        sl = slice(a, min(b, a + per))
        nb = sl.stop - sl.start
        su = np.asarray(susp0, dtype=bool)[sl]
        sc = simulate(ins, nb * m_in, ds[-1] + horizon + 1, rng,
                      var_mult=np.repeat(np.asarray(var_mult, dtype=float)[sl], m_in, axis=0),
                      x0=np.repeat(np.asarray(x0, dtype=float)[sl], m_in, axis=0),
                      susp0=np.repeat(su, m_in, axis=0),
                      susp_remaining=np.repeat(np.where(su, rem_default, 0.0), m_in, axis=0), lam=lam,
                      carry0=(None if carry0 is None else np.repeat(np.asarray(carry0, dtype=float)[sl], m_in,
                                                                    axis=0)),
                      **(process or {}))
        lv = np.repeat(np.asarray(level, dtype=float)[sl], m_in, axis=0)
        sc.level = sc.level * lv[:, None, :]
        qq = np.repeat(q[sl], m_in, axis=0)
        v = (q[sl] * price * np.asarray(level, dtype=float)[sl]).sum(axis=1)
        for di, d in enumerate(ds):
            ex = execute(sc, ins, qq, np.full(nb * m_in, d + 1), impact_k, None, horizon,
                         session_discount(g_dist, settle, growth_from, sc.level.shape[1]))
            cover = np.asarray(ex.proceeds_disc, dtype=float).reshape(nb, m_in)
            cover = cover / np.maximum(v, 1e-12)[:, None]
            tail = np.sort(cover, axis=1)[:, :k]
            out[sl, di] = tail.mean(axis=1)
            if adaptive:
                se[sl, di] = tail.std(axis=1, ddof=1) / math.sqrt(k) if k > 1 else 0.0
    if adaptive:
        # Adaptive precision by measured noise, as for the surface grid points: states whose
        # tail estimate is noisier than the target are recomputed on (SE/target)^2 more paths,
        # rounded to a power of two, at most x4 (v0.5.9: AIRTELAFRI's extreme directly
        # computed states were 5.5 pp off at 4,000 paths).
        se_row = se.max(axis=1)
        need = np.ceil((se_row / max(SURFACE_SE_TARGET, 1e-9)) ** 2)
        fac = np.where(need <= 1, 1, np.minimum(4, 2 ** np.ceil(np.log2(np.maximum(need, 1)))))
        for f_ in np.unique(fac[fac > 1]).astype(int):
            rows_ = np.flatnonzero(fac == f_)
            out[rows_] = recoverable_direct_states(
                ins, q[rows_], np.asarray(level, dtype=float)[rows_], np.asarray(var_mult, dtype=float)[rows_],
                np.asarray(x0, dtype=float)[rows_], np.asarray(susp0, dtype=bool)[rows_],
                None if carry0 is None else np.asarray(carry0, dtype=float)[rows_], delays, settle, g_dist, alpha,
                int(m_in * f_), horizon, impact_k, rng, lam, process, growth_from=growth_from, max_rows=max_rows)
    return out


@dataclass
class DirectFallback:
    """Direct resolution of lifecycle states the recovery surface cannot represent.

    Used by ``lifecycle.run``: a live state outside the surface domain (volatility, volume
    state or carry beyond the grid, heterogeneous residual legs, a partial suspension) is
    first bracketed by the surface's monotone shape. Where the bracket already decides the
    comparison with the obligation, nothing more is needed; otherwise (and wherever the
    recoverable value itself is used as an amount) the state is computed directly with the
    surface's own precision. Results for full-holding states are cached by (path, session),
    so repeated evaluations of the same model (the amount search) reuse them. The budget
    bounds the work per lifecycle run; states left unresolved when it is exhausted are
    counted and reported, never silently treated as resolved."""
    ins: list[Instrument]
    qty0: np.ndarray
    settle: int
    g_dist: np.ndarray
    alpha: float
    m_in: int
    horizon: int
    impact_k: float
    lam: float
    process: dict[str, Any]
    seed: int
    budget_states: int = 4000
    cache: dict[tuple[int, int, tuple[int, ...]], np.ndarray] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=lambda: {"ambiguous": 0, "direct": 0, "cache_hits": 0,
                                                            "unresolved": 0, "bracket_decided": 0})

    def reset_run(self) -> dict[str, int]:
        old = dict(self.stats)
        self.stats.update({k: 0 for k in self.stats})
        self._used = 0
        return old

    def shares(self, sc: Any, rows: np.ndarray, t: int, q: np.ndarray, delays: list[int], sigma0: np.ndarray
               ) -> tuple[np.ndarray, np.ndarray]:
        """Direct shares (len(rows), len(delays)) and a resolved flag per row (False where
        the budget ran out)."""
        ds = sorted({int(d) for d in delays})
        key_d = tuple(ds)
        out = np.full((rows.size, len(ds)), np.nan)
        full = np.all(np.abs(q - self.qty0[None, :]) <= 1e-9 * np.maximum(1.0, self.qty0[None, :]), axis=1)
        todo = []
        for j, i in enumerate(rows):
            if full[j]:
                hit = self.cache.get((int(i), int(t), key_d))
                if hit is not None:
                    out[j] = hit
                    self.stats["cache_hits"] += 1
                    continue
            todo.append(j)
        used = getattr(self, "_used", 0)
        room = max(0, self.budget_states - used)
        run, skip = todo[:room], todo[room:]
        if run:
            rr = rows[run]
            rng = np.random.default_rng([self.seed, int(t), int(rr[0]), len(rr)])
            car = sc.carry[rr, t] if sc.carry is not None else None
            vmr = sc.sigma[rr, t] / np.maximum(sigma0, 1e-12)
            mult = precision_multiplier(vmr.max(axis=1) if vmr.ndim > 1 else vmr)
            vals = np.empty((len(run), len(ds)))
            run_a = np.asarray(run)
            for mk in np.unique(mult):
                sel = np.flatnonzero(mult == mk)
                vals[sel] = recoverable_direct_states(
                    self.ins, q[run_a[sel]], sc.level[rr[sel], t], vmr[sel], sc.x[rr[sel], t], sc.susp[rr[sel], t],
                    None if car is None else car[sel], ds, self.settle, self.g_dist, self.alpha, int(self.m_in * mk),
                    self.horizon, self.impact_k, rng, self.lam, self.process, growth_from=int(t), adaptive=True)
            out[run] = vals
            for jj, j in enumerate(run):
                if full[j]:
                    self.cache[(int(rows[j]), int(t), key_d)] = vals[jj]
            self._used = used + len(run)
            self.stats["direct"] += len(run)
        self.stats["unresolved"] += len(skip)
        ok = np.ones(rows.size, dtype=bool)
        ok[skip] = False
        return out, ok


# Summary fidelity (computational settings, validated by ``engine.recovery_validation``): the
# surface represents a portfolio by value-weighted summaries of volatility, volume state and
# carry. Where the instruments' own states disperse around those summaries by more than this,
# the summary cannot represent the state (campaign 46668720586: a mixed portfolio under stress
# was overestimated by up to 30 pp) and the state is computed directly.
SUMMARY_DISPERSION = {"s_rel": 0.25, "dx": 0.75, "carry": 0.05}


def summary_faithful(w: np.ndarray, vm: np.ndarray, xs: np.ndarray, carry: np.ndarray | None) -> np.ndarray:
    """True where per-instrument states ((rows, n) volatility multipliers, standardised volume
    states, carries; weights ``w``) lie close enough to their value-weighted summaries."""
    w = np.atleast_2d(w)
    vm, xs = np.atleast_2d(vm), np.atleast_2d(xs)
    s = (w * vm).sum(axis=1)
    ok = (w * np.abs(vm - s[:, None])).sum(axis=1) <= SUMMARY_DISPERSION["s_rel"] * np.maximum(s, 1e-12)
    d = (w * xs).sum(axis=1)
    ok &= (w * np.abs(xs - d[:, None])).sum(axis=1) <= SUMMARY_DISPERSION["dx"]
    if carry is not None:
        c = np.atleast_2d(carry)
        cm = (w * c).sum(axis=1)
        ok &= (w * np.abs(c - cm[:, None])).sum(axis=1) <= SUMMARY_DISPERSION["carry"]
    return ok


# Outstanding carry (weighted log move still to be realised after a limit close or a
# suspension). Both signs: a limit-up or a suspension during a rise carries a positive move
# (SRC-1 qualification: clipping it to 0 underestimated recovery by up to 69 pp).
CARRY_GRID = np.array([-2.5, -1.2, -0.5, -0.15, 0.0, 0.15, 0.5, 1.2])
S_GRID = np.array([0.6, 0.85, 1.2, 1.7, 2.4, 3.4, 5.0])          # 5.0 = sqrt(var_cap): the simulator's maximum
DX_GRID = np.array([-3.0, -2.0, -1.0, -0.4, 0.2, 0.8, 1.6, 2.8])
Q_GRID = np.array([0.25, 0.5, 1.0])


def _extend(base: np.ndarray, lo: float, hi: float, step: float, lattice: float) -> np.ndarray:
    """``base`` extended so that it covers [lo, hi]: points ``step`` apart beyond each end,
    the last one at or beyond the extreme, rounded outward to ``lattice`` (so builds whose
    scenarios reach similar extremes share the same grid)."""
    pts = [float(v) for v in base]
    if np.isfinite(lo) and lo < base[0] - 1e-12:
        end = math.floor(lo / lattice) * lattice
        x = float(base[0])
        while x > end + 1e-12:
            x = max(end, x - step)
            pts.append(x)
    if np.isfinite(hi) and hi > base[-1] + 1e-12:
        end = math.ceil(hi / lattice) * lattice
        x = float(base[-1])
        while x < end - 1e-12:
            x = min(end, x + step)
            pts.append(x)
    return np.array(sorted({round(v, 6) for v in pts}))


def support_grids(sc: Any, ins: list[Instrument], sigma0: np.ndarray, sd_x: np.ndarray) -> dict[str, list[float]]:
    """Surface grids covering the state support of the model's own scenarios (directive
    section 4.3: out-of-domain clamping is corrected by expanding the domain, not tolerated).

    The portfolio state is a value-weighted average of per-instrument states, so the
    per-instrument extremes over every simulated path and session bound it. Volatility is
    tabulated in logs (extended by factors of 1.4), the volume state in standard deviations
    (steps of 1) and outstanding limit carry in log units (steps of 1). States beyond even
    these grids (other path sets) are resolved by the direct estimator in the lifecycle."""
    mu = np.array([i.vol.mu for i in ins])
    s_rel = sc.sigma / np.maximum(np.asarray(sigma0), 1e-12)
    dx = (sc.x - mu) / np.maximum(np.asarray(sd_x), 1e-9)
    s_lo, s_hi = float(np.nanmin(s_rel)), float(np.nanmax(s_rel))
    gs = [float(v) for v in S_GRID]
    while s_lo < gs[0] - 1e-9:
        gs.insert(0, round(max(gs[0] / 1.4, math.floor(s_lo * 0.98 * 20) / 20), 4))
        if gs[0] <= 0.05:
            break
    while s_hi > gs[-1] + 1e-9:
        gs.append(round(min(gs[-1] * 1.4, math.ceil(s_hi * 1.02 * 20) / 20), 4))
    out = {"s": gs,
           "dx": _extend(DX_GRID, float(np.nanmin(dx)), float(np.nanmax(dx)), 1.0, 0.5).tolist()}
    if any(i.limit for i in ins) and sc.carry is not None:
        out["carry"] = _extend(CARRY_GRID, float(np.nanmin(sc.carry)), float(np.nanmax(sc.carry)), 1.0,
                               0.5).tolist()
    # Diagnostic only (CRI_GRID_REFINE=1): midpoints between grid points in s and dx, to
    # measure interpolation error separately from grid-point error. Not used in decisions.
    if os.environ.get("CRI_GRID_REFINE") == "1":
        gs_ = np.asarray(out["s"], dtype=float)
        out["s"] = sorted({*out["s"], *np.sqrt(gs_[:-1] * gs_[1:]).round(4).tolist()})
        gd_ = np.asarray(out["dx"], dtype=float)
        out["dx"] = sorted({*out["dx"], *(0.5 * (gd_[:-1] + gd_[1:])).round(4).tolist()})
    return out


# Sale window tried first by the surface estimators (sessions); the full window is used for
# any block in which an inner path has not sold out within it.
SHORT_SALE_HORIZON = 30

# Target standard error of a surface grid point's tail estimate (share of value): 1 pp.
SURFACE_SE_TARGET = float(os.environ.get("CRI_SURFACE_SE_TARGET", "0.01"))


def precision_multiplier(s: np.ndarray | float) -> np.ndarray:
    """Adaptive simulation precision (directive section 5): the noise of a tail expected
    shortfall grows about in proportion to volatility, so inner paths grow with its square
    (x1 up to 1.7 times normal volatility, x2, then x4 from about 3.4 times), keeping the
    estimate's noise roughly level across states. Campaign v0.5.5: at the volatility cap a
    1,000-path direct estimate deviated by up to 13 pp from 8,000-path references (DANGCEM)."""
    r = (np.asarray(s, dtype=float) / 1.7) ** 2
    return np.where(r <= 1.0, 1, np.where(r <= 2.5, 2, 4))


def build_surfaces(ins: list[Instrument], qty: np.ndarray, delays: list[int], settle: int, g_dist: np.ndarray,
                   alpha: float, impact_k: float, seed: int, lam: float, m_in: int = 1000, horizon: int = 120,
                   process: dict[str, Any] | None = None, grids: dict[str, list[float]] | None = None
                   ) -> dict[int, RecoverySurface]:
    """Recovery surfaces at all ``delays`` on a shared grid (volatility multiplier up to the
    simulator's cap, volume state +/-3 sd, remaining share, suspension, and outstanding limit
    carry for instruments with price limits). Each grid state is one nested simulation used
    for every delay. Shape constraints are imposed per delay (isotonic, see ``build_surface``)."""
    t0 = time.perf_counter()
    rng = np.random.default_rng(seed)
    limited = any(i.limit for i in ins)
    g_s = np.asarray((grids or {}).get("s", S_GRID), dtype=float)
    g_dx = np.asarray((grids or {}).get("dx", DX_GRID), dtype=float)
    gc = np.asarray((grids or {}).get("carry", CARRY_GRID), dtype=float) if limited else np.array([0.0])
    sd_x = [float(np.std(i.vol.eta_pool)) / math.sqrt(max(1e-6, 1 - i.vol.rho ** 2)) for i in ins]
    mu = np.array([i.vol.mu for i in ins])
    has_lim = np.array([1.0 if i.limit else 0.0 for i in ins])
    ds = sorted({int(d) for d in delays})
    tab = np.empty((len(ds), 2, gc.size, g_s.size, g_dx.size, Q_GRID.size))
    n = len(ins)
    vm_rows = np.repeat(g_s[:, None], n, axis=1)                          # one block: every s at one dx
    for si, sus in enumerate((False, True)):
        for ci, cv in enumerate(gc):
            for b, dxs in enumerate(g_dx):
                x0 = np.broadcast_to(mu + dxs * np.array(sd_x), (g_s.size, n))
                sub = np.random.default_rng(rng.integers(2**62))
                # Grid points at high volatility get proportionally more inner paths.
                mult = precision_multiplier(g_s)
                for mk in np.unique(mult):
                    sel = np.flatnonzero(mult == mk)
                    r, se = recoverable_direct_block(ins, qty, list(Q_GRID), vm_rows[sel], x0[sel], np.full(n, sus),
                                                     ds, settle, g_dist, alpha, int(m_in * mk), horizon, impact_k, sub,
                                                     lam, process, carry0=cv * has_lim, return_se=True)
                    # Adaptive precision by measured noise: grid rows whose tail estimate is
                    # noisier than SURFACE_SE_TARGET are recomputed on x4, then x16, the paths
                    # (diagnosis v0.5.7, AIRTELAFRI: x4 surface paths cut the error 7.0 -> 3.0 pp).
                    # The tail mean's error falls with the square root of the paths, so the
                    # factor needed is (measured / target)^2, rounded up to a power of two
                    # (at most x4); one recomputation instead of stepwise escalation.
                    # Only where the summary surface carries the decision: for several
                    # instruments the per-instrument representation does (portfolio_recovery,
                    # refined there), and this surface is reported for comparison only.
                    se_row = se.reshape(len(sel), -1).max(axis=1) if len(ins) == 1 else np.zeros(len(sel))
                    need = np.ceil((se_row / max(SURFACE_SE_TARGET, 1e-9)) ** 2)
                    fac = np.where(need <= 1, 1, np.minimum(4, 2 ** np.ceil(np.log2(np.maximum(need, 1)))))
                    for f_ in np.unique(fac[fac > 1]).astype(int):
                        noisy = fac == f_
                        rows_ = sel[noisy]
                        r2, se2 = recoverable_direct_block(ins, qty, list(Q_GRID), vm_rows[rows_], x0[rows_],
                                                           np.full(n, sus), ds, settle, g_dist, alpha,
                                                           int(m_in * mk * f_), horizon, impact_k, sub, lam, process,
                                                           carry0=cv * has_lim, return_se=True)
                        r[noisy], se[noisy] = r2, se2
                    # r: (s, q, delay) -> tab[delay, sus, carry, s, dx, q]
                    tab[:, si, ci, sel, b, :] = np.transpose(r, (2, 0, 1))
    raw = tab.copy()
    for di in range(len(ds)):
        t_ = tab[di]
        for _ in range(4):
            t_ = np.apply_along_axis(lambda y: -pav(-y), 2, t_)       # non-increasing in s
            t_ = np.apply_along_axis(pav, 3, t_)                      # non-decreasing in dx
            t_ = np.apply_along_axis(lambda y: -pav(-y), 4, t_)       # non-increasing in remaining share
            t_ = np.apply_along_axis(pav, 1, t_)                      # non-decreasing in carry (less adverse)
            t_[1] = np.minimum(t_[1], t_[0])
        tab[di] = t_
    # Across delays (same inner paths): waiting longer never helps recovery.
    for di in range(1, len(ds)):
        tab[di] = np.minimum(tab[di], tab[di - 1])
    secs = time.perf_counter() - t0
    out = {}
    for di, d in enumerate(ds):
        out[d] = RecoverySurface(g_s, g_dx, Q_GRID, tab[di] if limited else tab[di][:, 0], d, alpha, m_in,
                                 secs / len(ds), {"sd_x": sd_x, "horizon": horizon, "process": dict(process or {}),
                                                  "shape_adjustment_max": float(np.abs(tab[di] - raw[di]).max()),
                                                  "shared_build_delays": ds, "build_seconds_total": secs,
                                                  "seed": seed}, gc if limited else None)
    return out


def build_surface(ins: list[Instrument], qty: np.ndarray, grace: int, settle: int, g_dist: np.ndarray, alpha: float,
                  impact_k: float, seed: int, lam: float, m_in: int = 256, horizon: int = 120,
                  process: dict[str, Any] | None = None) -> RecoverySurface:
    t0 = time.perf_counter()
    rng = np.random.default_rng(seed)
    gs = np.array([0.6, 0.85, 1.2, 1.7, 2.4, 3.4])
    sd_x = [float(np.std(i.vol.eta_pool)) / math.sqrt(max(1e-6, 1 - i.vol.rho ** 2)) for i in ins]
    gdx = np.array([-2.0, -1.0, -0.4, 0.2, 0.8])
    gq = np.array([0.25, 0.5, 1.0])
    tab = np.empty((2, gs.size, gdx.size, gq.size))
    mu = np.array([i.vol.mu for i in ins])
    for si, sus in enumerate((False, True)):
        for a, s in enumerate(gs):
            for b, dxs in enumerate(gdx):
                x0 = mu + dxs * np.array(sd_x)
                susp0 = np.full(len(ins), sus)
                for c, qs in enumerate(gq):
                    sub = np.random.default_rng(rng.integers(2**62))
                    tab[si, a, b, c] = recoverable_direct(ins, qty * qs, np.full(len(ins), s), x0, susp0, grace,
                                                          settle, g_dist, alpha, m_in, horizon, impact_k, sub, lam,
                                                          process)
    raw = tab.copy()
    # Shape constraints implied by the economics (Monte Carlo noise in a 99% ES can violate
    # them): recoverability never rises with volatility, never falls with more volume,
    # never falls for a smaller remaining quantity, and suspension never helps. Imposed by
    # isotonic regression along each axis (alternating projections), which, unlike running
    # maxima, is not biased upward by noise.
    for _ in range(4):
        tab = np.apply_along_axis(lambda y: -pav(-y), 1, tab)           # non-increasing in s
        tab = np.apply_along_axis(pav, 2, tab)                          # non-decreasing in dx
        tab = np.apply_along_axis(lambda y: -pav(-y), 3, tab)           # non-increasing in remaining share
        tab[1] = np.minimum(tab[1], tab[0])
    return RecoverySurface(gs, gdx, gq, tab, grace, alpha, m_in, time.perf_counter() - t0,
                           {"sd_x": sd_x, "horizon": horizon, "process": dict(process or {}),
                            "shape_adjustment_max": float(np.abs(tab - raw).max())})


def pav(y: np.ndarray) -> np.ndarray:
    """Least-squares non-decreasing fit (pool adjacent violators)."""
    vals: list[float] = []
    wts: list[int] = []
    for v in np.asarray(y, dtype=float):
        vals.append(float(v))
        wts.append(1)
        while len(vals) > 1 and vals[-2] > vals[-1]:
            w = wts[-2] + wts[-1]
            vals[-2] = (vals[-2] * wts[-2] + vals[-1] * wts[-1]) / w
            wts[-2] = w
            vals.pop()
            wts.pop()
    return np.repeat(vals, wts)


def rc1_approximation(h0: float, s: np.ndarray, nu: np.ndarray) -> np.ndarray:
    """RC1's state rescaling of the stressed haircut (for comparison only)."""
    return 1.0 - np.clip(h0 * s * np.sqrt(1.0 / np.maximum(nu, 0.05)), 0.0, 0.99)


def validate(surface: RecoverySurface, ins: list[Instrument], qty: np.ndarray, states: list[dict[str, Any]],
             settle: int, g_dist: np.ndarray, impact_k: float, h0: float, seed: int, lam: float,
             m_direct: int = 1000) -> dict[str, Any]:
    """Direct nested recovery at actual simulated states vs the surface and RC1's formula."""
    rng = np.random.default_rng(seed)
    rows = []
    t0 = time.perf_counter()
    for st in states:
        d = recoverable_direct(ins, qty * st["qshare"], st["var_mult"], st["x0"], st["susp0"], surface.grace, settle,
                               g_dist, surface.alpha, m_direct, surface.meta["horizon"], impact_k,
                               np.random.default_rng(rng.integers(2**62)), lam)
        su = float(surface(np.array([st["s"]]), np.array([st["dx"]]), np.array([st["qshare"]]),
                           np.array([st["susp_frac"]]))[0])
        rc = float(rc1_approximation(h0, np.array([st["s"]]), np.array([st["nu"]]))[0])
        rows.append({"direct": d, "surface": su, "rc1_formula": rc, "stressed": bool(st.get("stressed")),
                     **{k: st[k] for k in ("s", "dx", "qshare", "susp_frac", "nu")}})
    secs = time.perf_counter() - t0
    err_s = np.array([r["surface"] - r["direct"] for r in rows])
    err_r = np.array([r["rc1_formula"] - r["direct"] for r in rows])
    def errs(sel: list[dict[str, Any]], key: str) -> dict[str, float]:
        e = np.array([r[key] - r["direct"] for r in sel]) if sel else np.zeros(1)
        return {"mean": float(e.mean()), "mean_abs": float(np.abs(e).mean()), "max_abs": float(np.abs(e).max())}
    stressed = [r for r in rows if r["stressed"]]
    calm = [r for r in rows if not r["stressed"]]
    return {"states": len(rows), "direct_seconds_per_state": secs / max(1, len(rows)),
            "by_state": {"stressed": {"n": len(stressed), "surface": errs(stressed, "surface"),
                                      "rc1_formula": errs(stressed, "rc1_formula")},
                         "calm": {"n": len(calm), "surface": errs(calm, "surface"),
                                  "rc1_formula": errs(calm, "rc1_formula")}},
            "surface_build_seconds": surface.seconds,
            "surface_error": {"mean": float(err_s.mean()), "mean_abs": float(np.abs(err_s).mean()),
                              "max_abs": float(np.abs(err_s).max())},
            "rc1_formula_error": {"mean": float(err_r.mean()), "mean_abs": float(np.abs(err_r).mean()),
                                  "max_abs": float(np.abs(err_r).max())},
            "rows": rows}
