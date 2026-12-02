"""Per-instrument recoverable-value representation for multi-instrument collateral (v0.5.3).

The summary-state recovery surface indexes a portfolio by value-weighted summaries of its
instruments' states. Under stress those states disperse and the summary cannot represent
them (campaign 46668720586: up to 30 pp overestimation for a mixed portfolio; see
``docs/research/RECOVERY_REPRESENTATION_V053.md``). Here every instrument keeps its own state.

* For each instrument, alone at its own holding, a surface over its own state (volatility
  multiplier, standardised volume state, remaining share, carry, suspended or not) stores the
  distribution of its recovery proceeds per unit of current value (discounted by the distress
  obligation growth until its own last sale settles) as quantiles at ``LEVELS``. Instruments
  are sold in their own markets with their own volume, impact, limits and suspensions, so a
  full recovery's proceeds are the sum of the instruments' proceeds.
* The portfolio's alpha expected shortfall of that sum is computed with a Gaussian copula
  whose correlation is calibrated on a joint inner simulation of the whole portfolio at build
  time. The copula draws are fixed per model (common random numbers), so the estimator is a
  smooth, deterministic function of the state and the holdings.

The aggregation (copula, per-instrument discounting) is an approximation; its error is
measured against the direct nested simulation at the exact portfolio state by
``engine.recovery_validation``.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from app.rc2.v3.recovery import (
    CARRY_GRID,
    DX_GRID,
    Q_GRID,
    S_GRID,
    execute,
    growth_factor,
    pav,
)
from app.rc2.v3.scenarios import Instrument, simulate

# Probability levels of the stored quantiles: dense in the lower tail, where the alpha
# expected shortfall of the sum is decided.
LEVELS = np.array([0.002, 0.005, 0.01, 0.02, 0.035, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7,
                   0.8, 0.9, 0.95, 0.99])
COPULA_DRAWS = 256
# Importance sampling of the copula: draws shifted toward the joint lower tail along the
# direction of the sum, reweighted by the exact likelihood ratio (unbiased), so the alpha
# expected shortfall rests on many tail draws rather than (1 - alpha) of them.
COPULA_TILT = 1.5


def _cover_quantiles(ins: Instrument, qty: float, qscales: list[float], var_mult: np.ndarray, x0: np.ndarray,
                     susp0: bool, delays: list[int], settle: int, g_dist: np.ndarray, m_in: int, horizon: int,
                     impact_k: float, rng: np.random.Generator, lam: float, process: dict[str, Any] | None,
                     carry0: float) -> np.ndarray:
    """Quantiles at ``LEVELS`` of one instrument's discounted recovery proceeds per unit of
    value, for B starting volatility multipliers ``var_mult`` (B,) at volume state ``x0`` (B,):
    (B, len(qscales), len(delays), len(LEVELS)). Inner paths are shared across remaining
    shares and delays (common paths)."""
    vm = np.asarray(var_mult, dtype=float).reshape(-1, 1)
    xs = np.asarray(x0, dtype=float).reshape(-1, 1)
    b = vm.shape[0]
    ds = sorted({int(d) for d in delays})
    rem = np.array([[max(1.0, ins.susp_mean) if susp0 else 0.0]])
    sc = simulate([ins], b * m_in, ds[-1] + horizon + 1, rng, var_mult=np.repeat(vm, m_in, axis=0),
                  x0=np.repeat(xs, m_in, axis=0), susp0=np.full((b * m_in, 1), bool(susp0)),
                  susp_remaining=np.broadcast_to(rem, (b * m_in, 1)), lam=lam,
                  carry0=(np.full((b * m_in, 1), float(carry0)) if ins.limit else None), **(process or {}))
    v = qty * ins.price
    g0 = g_dist[0]
    out = np.empty((b, len(qscales), len(ds), LEVELS.size))
    for qi, qs in enumerate(qscales):
        for di, d in enumerate(ds):
            ex = execute(sc, [ins], np.array([qty * qs]), np.full(b * m_in, d + 1), impact_k, None, horizon)
            cover = ex.proceeds / (growth_factor(g_dist, ex.last_sale + settle) / g0) / max(v * qs, 1e-12)
            out[:, qi, di, :] = np.quantile(cover.reshape(b, m_in), LEVELS, axis=1).T
    return out


@dataclass
class InstrumentSurface:
    """One instrument's quantile surface: table (delays, susp 2, carry, s, dx, q, LEVELS)."""
    grid_s: np.ndarray
    grid_dx: np.ndarray
    grid_q: np.ndarray
    grid_c: np.ndarray
    delays: list[int]
    table: np.ndarray
    sd_x: float
    mu: float

    def quantiles(self, delay_idx: list[int], s: np.ndarray, dx: np.ndarray, q: np.ndarray, sus: np.ndarray,
                  carry: np.ndarray) -> np.ndarray:
        """Multilinear interpolation (clamped at the grid edges) of the quantile vectors at
        rows of states: (len(delay_idx), rows, len(LEVELS))."""
        def axis(g: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
            x = np.clip(x, g[0], g[-1])
            if g.size == 1:
                return np.zeros(x.shape, dtype=int), np.zeros(x.shape)
            i = np.clip(np.searchsorted(g, x) - 1, 0, g.size - 2)
            return i, (x - g[i]) / (g[i + 1] - g[i])
        ls, lg = np.log(np.clip(s, self.grid_s[0], self.grid_s[-1])), np.log(self.grid_s)
        si, sw = axis(lg, ls)
        di, dw = axis(self.grid_dx, dx)
        qi, qw = axis(self.grid_q, q)
        ci, cw = axis(self.grid_c, carry)
        su = (np.asarray(sus) > 0.5).astype(int)
        out = np.zeros((len(delay_idx), np.size(s), LEVELS.size))
        tab = self.table[delay_idx]
        es = (0, 1) if self.grid_c.size > 1 else (0,)
        for a in (0, 1):
            for bb in (0, 1):
                for c in (0, 1):
                    for e in es:
                        w = (sw if a else 1 - sw) * (dw if bb else 1 - dw) * (qw if c else 1 - qw)
                        if self.grid_c.size > 1:
                            w = w * (cw if e else 1 - cw)
                        sub = tab[:, su, ci + e, si + a, di + bb, qi + c]
                        out += w[None, :, None] * sub
        return out

    def beyond(self, s: np.ndarray, dx: np.ndarray, carry: np.ndarray) -> np.ndarray:
        out = (s < self.grid_s[0] - 1e-9) | (s > self.grid_s[-1] + 1e-9)
        out |= (dx < self.grid_dx[0] - 1e-9) | (dx > self.grid_dx[-1] + 1e-9)
        if self.grid_c.size > 1:
            out |= (carry < self.grid_c[0] - 1e-9) | (carry > self.grid_c[-1] + 1e-9)
        return out


@dataclass
class PortfolioRecovery:
    """Per-instrument quantile surfaces plus a Gaussian copula: the recoverable share of a
    multi-instrument portfolio at the alpha expected shortfall, from each instrument's own
    state."""
    surfaces: list[InstrumentSurface]
    delays: list[int]
    alpha: float
    corr: np.ndarray
    qty0: np.ndarray
    seconds: float
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        n = len(self.surfaces)
        rng = np.random.default_rng(int(self.meta.get("seed", 0)) + 977)
        L = np.linalg.cholesky(self.corr + 1e-10 * np.eye(n))
        one = np.ones(n)
        mu = -COPULA_TILT * (self.corr @ one) / math.sqrt(float(one @ self.corr @ one))
        e = rng.standard_normal((COPULA_DRAWS, n))
        z = e @ L.T + mu
        # Likelihood ratio N(0, C) / N(mu, C): exp(-mu' C^-1 z + mu' C^-1 mu / 2).
        ci_mu = np.linalg.solve(self.corr + 1e-10 * np.eye(n), mu)
        lw_ = -(z @ ci_mu) + 0.5 * float(mu @ ci_mu)
        wts = np.exp(lw_ - lw_.max())
        self._wts = wts / wts.sum()
        from math import erf, sqrt
        u = 0.5 * (1.0 + np.vectorize(lambda t: erf(t / sqrt(2.0)))(z))
        u = np.clip(u, LEVELS[0], LEVELS[-1])
        li = np.clip(np.searchsorted(LEVELS, u) - 1, 0, LEVELS.size - 2)      # (K, n)
        lw = (u - LEVELS[li]) / (LEVELS[li + 1] - LEVELS[li])
        # Interpolation in probability as one (L, K) matrix per instrument: x = Q @ A.
        self._A = np.zeros((n, LEVELS.size, COPULA_DRAWS))
        k_ = np.arange(COPULA_DRAWS)
        for i in range(n):
            np.add.at(self._A[i], (li[:, i], k_), 1.0 - lw[:, i])
            np.add.at(self._A[i], (li[:, i] + 1, k_), lw[:, i])
        self._tail = 1.0 - self.alpha

    def shares(self, delays: list[int], w: np.ndarray, vm: np.ndarray, xs: np.ndarray, q: np.ndarray,
               sus: np.ndarray, carry: np.ndarray | None) -> np.ndarray:
        """Recoverable share of current value at ``delays`` for rows of portfolio states:
        value weights ``w``, volatility multipliers ``vm``, standardised volume states ``xs``,
        remaining shares of the original holdings ``q``, suspension flags ``sus`` and carries
        (all (rows, n)). Returns (len(delays), rows)."""
        idx = [self.delays.index(int(d)) for d in delays]
        rows, n = w.shape
        c = np.zeros((rows, n)) if carry is None else carry
        out = np.zeros((len(idx), rows))
        tot = np.zeros((len(idx), rows, COPULA_DRAWS))
        for i, sf in enumerate(self.surfaces):
            live = w[:, i] > 1e-12
            if not live.any():
                continue
            Q = sf.quantiles(idx, vm[live, i], xs[live, i], q[live, i], sus[live, i], c[live, i])   # (D, r, L)
            Q = Q * w[live, i][None, :, None]
            if live.all():
                tot += Q @ self._A[i]
            else:
                tot[:, live, :] += Q @ self._A[i]
        # Weighted lower-tail mean of mass (1 - alpha): sort each row's sums, accumulate the
        # draw weights, take the weighted mean up to the tail mass (the boundary draw partly).
        order = np.argsort(tot, axis=2)
        srt = np.take_along_axis(tot, order, axis=2)
        wt = self._wts[order]
        cum = np.cumsum(wt, axis=2)
        take = np.clip(self._tail - (cum - wt), 0.0, wt)
        out[:] = (srt * take).sum(axis=2) / self._tail
        return out

    def beyond(self, vm: np.ndarray, xs: np.ndarray, carry: np.ndarray | None, w: np.ndarray) -> np.ndarray:
        """Rows with a held instrument beyond its grid (clamped; measured by the validation)."""
        c = np.zeros_like(vm) if carry is None else carry
        out = np.zeros(vm.shape[0], dtype=bool)
        for i, sf in enumerate(self.surfaces):
            out |= (w[:, i] > 1e-12) & sf.beyond(vm[:, i], xs[:, i], c[:, i])
        return out


def build_portfolio_recovery(ins: list[Instrument], qty: np.ndarray, delays: list[int], settle: int,
                             g_dist: np.ndarray, alpha: float, impact_k: float, seed: int, lam: float,
                             m_in: int = 1000, horizon: int = 120, process: dict[str, Any] | None = None,
                             grids: dict[str, list[float]] | None = None) -> PortfolioRecovery:
    """Per-instrument quantile surfaces at ``delays`` and the copula calibrated on a joint
    inner simulation of the portfolio at its starting state."""
    t0 = time.perf_counter()
    rng = np.random.default_rng(seed)
    ds = sorted({int(d) for d in delays})
    g_s = np.asarray((grids or {}).get("s", S_GRID), dtype=float)
    g_dx = np.asarray((grids or {}).get("dx", DX_GRID), dtype=float)
    surfs = []
    for i, inst in enumerate(ins):
        gc = np.asarray((grids or {}).get("carry", CARRY_GRID), dtype=float) if inst.limit else np.array([0.0])
        sd_x = float(np.std(inst.vol.eta_pool)) / math.sqrt(max(1e-6, 1 - inst.vol.rho ** 2))
        tab = np.empty((len(ds), 2, gc.size, g_s.size, g_dx.size, Q_GRID.size, LEVELS.size))
        for si, sus in enumerate((False, True)):
            for ci, cv in enumerate(gc):
                for b, dxs in enumerate(g_dx):
                    sub = np.random.default_rng(rng.integers(2**62))
                    r = _cover_quantiles(inst, float(qty[i]), list(Q_GRID), g_s, np.full(g_s.size, inst.vol.mu + dxs * sd_x),
                                         sus, ds, settle, g_dist, m_in, horizon, impact_k, sub, lam, process, cv)
                    tab[:, si, ci, :, b, :, :] = np.transpose(r, (2, 0, 1, 3))
        # Shape constraints per quantile level (as the summary surface): non-increasing in
        # volatility and remaining share, non-decreasing in volume state and carry, a
        # suspension never helps, waiting longer never helps; then quantiles re-sorted.
        for di in range(len(ds)):
            for lv in range(LEVELS.size):
                t_ = tab[di, ..., lv]
                for _ in range(3):
                    t_ = np.apply_along_axis(lambda y: -pav(-y), 2, t_)
                    t_ = np.apply_along_axis(pav, 3, t_)
                    t_ = np.apply_along_axis(lambda y: -pav(-y), 4, t_)
                    if gc.size > 1:
                        t_ = np.apply_along_axis(pav, 1, t_)
                    t_[1] = np.minimum(t_[1], t_[0])
                tab[di, ..., lv] = t_
        for di in range(1, len(ds)):
            tab[di] = np.minimum(tab[di], tab[di - 1])
        tab = np.sort(tab, axis=-1)
        surfs.append(InstrumentSurface(g_s, g_dx, Q_GRID, gc, ds, tab, sd_x, float(inst.vol.mu)))
    # Copula: rank correlation of the instruments' discounted proceeds on a joint inner
    # simulation of the whole portfolio from its starting state (first delay).
    n = len(ins)
    m_c = max(2000, m_in)
    sc = simulate(ins, m_c, ds[0] + horizon + 1, np.random.default_rng(rng.integers(2**62)), lam=lam,
                  **(process or {}))
    ex = execute(sc, ins, np.asarray(qty, dtype=float), np.full(m_c, ds[0] + 1), impact_k, None, horizon)
    pb = ex.proceeds_by if ex.proceeds_by is not None else np.repeat(ex.proceeds[:, None], n, axis=1)
    ranks = np.argsort(np.argsort(pb, axis=0), axis=0).astype(float)
    rs = np.corrcoef(ranks.T) if n > 1 else np.ones((1, 1))
    rs = np.nan_to_num(rs, nan=0.0)
    np.fill_diagonal(rs, 1.0)
    corr = 2.0 * np.sin(np.pi * rs / 6.0)
    vals, vecs = np.linalg.eigh(corr)
    corr = vecs @ np.diag(np.maximum(vals, 1e-6)) @ vecs.T
    dd = np.sqrt(np.diag(corr))
    corr = corr / dd[:, None] / dd[None, :]
    return PortfolioRecovery(surfs, ds, alpha, corr, np.asarray(qty, dtype=float), time.perf_counter() - t0,
                             {"seed": seed, "inner_paths": m_in, "copula_paths": m_c, "levels": LEVELS.tolist(),
                              "spearman": rs.tolist()})
