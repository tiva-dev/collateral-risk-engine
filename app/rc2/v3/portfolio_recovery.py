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
import os
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from app.rc2.v3 import recovery as _R
from app.rc2.v3.recovery import (
    CARRY_GRID,
    DX_GRID,
    Q_GRID,
    S_GRID,
    execute,
    pav,
)
from app.rc2.v3.scenarios import Instrument, simulate

# Probability levels of the stored quantiles: dense in the lower tail, where the alpha
# expected shortfall of the sum is decided.
LEVELS = np.array([0.002, 0.005, 0.01, 0.02, 0.035, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7,
                   0.8, 0.9, 0.95, 0.99])
COPULA_DRAWS = int(os.environ.get("CRI_PR_DRAWS", "512"))
# Importance sampling of the copula: draws shifted toward the joint lower tail along the
# direction of the sum, reweighted by the exact likelihood ratio (unbiased), so the alpha
# expected shortfall rests on many tail draws rather than (1 - alpha) of them.
COPULA_TILT = float(os.environ.get("CRI_PR_TILT", "1.0"))
# Stress regimes of the copula: instruments' proceeds co-move more when volatility is high
# (campaign v0.5.6: a copula calibrated only at the calm starting state overstated the
# diversification of a stressed diversified portfolio: +2 pp on average, misclassification
# 19% vs 7% noise). The correlation is calibrated on joint inner simulations at each level
# of the volatility multiplier; a state uses the first level at or above its own.
STRESS_LEVELS = (1.0, 2.0, 3.5)


def _cover_quantiles(ins: Instrument, qty: float, qscales: list[float], var_mult: np.ndarray, x0: np.ndarray,
                     susp0: bool, delays: list[int], settle: int, g_dist: np.ndarray, m_in: int, horizon: int,
                     impact_k: float, rng: np.random.Generator, lam: float, process: dict[str, Any] | None,
                     carry0: float, return_se: bool = False, _short: bool = True,
                     _need_complete: bool = False) -> Any:
    """Quantiles at ``LEVELS`` of one instrument's discounted recovery proceeds per unit of
    value, for B starting volatility multipliers ``var_mult`` (B,) at volume state ``x0`` (B,):
    (B, len(qscales), len(delays), len(LEVELS)). Inner paths are shared across remaining
    shares and delays (common paths)."""
    if _short and horizon > _R.SHORT_SALE_HORIZON:
        # Short sale window first; the full window if any inner path has not sold out in it.
        got = _cover_quantiles(ins, qty, qscales, var_mult, x0, susp0, delays, settle, g_dist, m_in,
                               _R.SHORT_SALE_HORIZON, impact_k, rng, lam, process, carry0, True, False, True)
        if got is not None:
            return got if return_se else got[0]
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
    disc = _R.session_discount(g_dist, settle, 0, sc.level.shape[1])
    out = np.empty((b, len(qscales), len(ds), LEVELS.size))
    se_max = 0.0
    for qi, qs in enumerate(qscales):
        for di, d in enumerate(ds):
            ex = execute(sc, [ins], np.array([qty * qs]), np.full(b * m_in, d + 1), impact_k, None, horizon,
                         disc)
            if _need_complete and not bool(np.all(ex.complete)):
                return None
            cover = np.asarray(ex.proceeds_disc, dtype=float) / max(v * qs, 1e-12)
            cv = cover.reshape(b, m_in)
            out[:, qi, di, :] = np.quantile(cv, LEVELS, axis=1).T
            k5 = max(2, math.ceil(0.05 * m_in))
            tail = np.sort(cv, axis=1)[:, :k5]
            se_max = max(se_max, float((tail.std(axis=1, ddof=1) / math.sqrt(k5)).max()))
    if return_se:
        return out, se_max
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
    copula_samples: list[list[np.ndarray]] | None = None      # empirical normal scores per stress level
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        corrs = self.meta.get("stress_corrs") or [self.corr]
        nd_ = len(self.delays)
        emp: list[Any] = list(self.copula_samples) if self.copula_samples else [None] * len(corrs)
        # Draws per stress level and per delay: regimes[level][delay] = (A, weights).
        self._regimes = [[self._draws(np.asarray(c, dtype=float), 31 * k + di,
                                      (emp[k][di] if isinstance(emp[k], list) else emp[k]))
                          for di in range(nd_)] for k, c in enumerate(corrs)]
        self._levels = np.asarray(self.meta.get("stress_levels") or [STRESS_LEVELS[0]], dtype=float)
        dsc = self.meta.get("discount_alignment") or [[1.0] * nd_ for _ in self._regimes]
        self._disc = [list(x) if isinstance(x, list) else [float(x)] * nd_ for x in dsc]
        if os.environ.get("CRI_PR_NO_DISC_ALIGN") == "1":          # diagnostic only
            self._disc = [[1.0] * nd_ for _ in self._regimes]
        self._tail = 1.0 - self.alpha

    def _draws(self, corr: np.ndarray, k: int, emp: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
        """Importance-sampled copula draws for one stress level: per-instrument interpolation
        matrices (n, L, K) and normalised likelihood-ratio weights (K,). With ``emp`` (the
        empirical copula's normal scores, (M, n)), the draws are resampled from it with
        probabilities tilted toward a low sum of scores, weighted by the exact ratio
        (1/M) / p; otherwise a Gaussian copula with ``corr``, mean-shifted likewise."""
        n = len(self.surfaces)
        rng = np.random.default_rng(int(self.meta.get("seed", 0)) + 977 + 101 * k)
        if emp is not None and len(emp) >= COPULA_DRAWS:
            score = emp.sum(axis=1) / math.sqrt(n)
            lp = -COPULA_TILT * score
            p_ = np.exp(lp - lp.max())
            p_ = p_ / p_.sum()
            idx = rng.choice(len(emp), size=COPULA_DRAWS, replace=True, p=p_)
            z = emp[idx]
            wts = (1.0 / len(emp)) / p_[idx]
            wts = wts / wts.sum()
        else:
            L = np.linalg.cholesky(corr + 1e-10 * np.eye(n))
            one = np.ones(n)
            mu = -COPULA_TILT * (corr @ one) / math.sqrt(float(one @ corr @ one))
            e = rng.standard_normal((COPULA_DRAWS, n))
            z = e @ L.T + mu
            # Likelihood ratio N(0, C) / N(mu, C): exp(-mu' C^-1 z + mu' C^-1 mu / 2).
            ci_mu = np.linalg.solve(corr + 1e-10 * np.eye(n), mu)
            lw_ = -(z @ ci_mu) + 0.5 * float(mu @ ci_mu)
            wts = np.exp(lw_ - lw_.max())
            wts = wts / wts.sum()
        # Interpolate each instrument's quantile function in normal-score space (the draw's
        # own z), extrapolating linearly below the lowest stored level rather than clamping
        # to it: the tilted draws reach far into the joint tail, and clamping them at the
        # 0.2% quantile overstated recovery (synthetic check, v0.5.7: +0.8 pp mean).
        from statistics import NormalDist
        zl = np.array([NormalDist().inv_cdf(float(p_)) for p_ in LEVELS])
        zc = np.minimum(z, zl[-1])
        li = np.clip(np.searchsorted(zl, zc) - 1, 0, LEVELS.size - 2)          # (K, n)
        lw = (zc - zl[li]) / (zl[li + 1] - zl[li])                              # < 0 below the lowest level
        # Interpolation in probability as one (L, K) matrix per instrument: x = Q @ A.
        A = np.zeros((n, LEVELS.size, COPULA_DRAWS))
        k_ = np.arange(COPULA_DRAWS)
        for i in range(n):
            np.add.at(A[i], (li[:, i], k_), 1.0 - lw[:, i])
            np.add.at(A[i], (li[:, i] + 1, k_), lw[:, i])
        return A, wts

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
        Qs: list[tuple[np.ndarray, np.ndarray]] = []
        for i, sf in enumerate(self.surfaces):
            live = w[:, i] > 1e-12
            if live.any():
                Q = sf.quantiles(idx, vm[live, i], xs[live, i], q[live, i], sus[live, i], c[live, i])   # (D, r, L)
                Qs.append((live, Q * w[live, i][None, :, None]))
            else:
                Qs.append((live, np.zeros((len(idx), 0, LEVELS.size))))
        # Stress regime of each row (v0.5.12): its value-weighted volatility multiplier
        # interpolated in log between the two bracketing calibrated levels (below the first or
        # above the last: that level alone). Snapping to the first level at or above it gave a
        # state at s 2.67 the 3.5 copula (qualification v0.5.11, diversified 25m).
        wsum = np.maximum(w.sum(axis=1), 1e-12)
        s_row = np.maximum((w * vm).sum(axis=1) / wsum, 1e-9)
        nl = len(self._regimes)
        lv = self._levels[:nl]
        wreg = np.zeros((nl, rows))
        if nl == 1:
            wreg[0] = 1.0
        else:
            hi = np.clip(np.searchsorted(lv, s_row), 1, nl - 1)
            lo = hi - 1
            f = np.clip((np.log(s_row) - np.log(lv[lo])) / (np.log(lv[hi]) - np.log(lv[lo])), 0.0, 1.0)
            np.add.at(wreg, (lo, np.arange(rows)), 1.0 - f)
            np.add.at(wreg, (hi, np.arange(rows)), f)
        for r, per_delay in enumerate(self._regimes):
            sel = wreg[r] > 1e-12
            if not sel.any():
                continue
            for jd, dix in enumerate(idx):
                A, wts = per_delay[dix]
                tot = np.zeros((int(sel.sum()), COPULA_DRAWS))
                for i, (live, Q) in enumerate(Qs):
                    if not live.any():
                        continue
                    pos = np.cumsum(live) - 1                    # row -> index among live rows
                    keep = sel & live
                    if not keep.any():
                        continue
                    tot[keep[sel], :] += Q[jd, pos[keep], :] @ A[i]
                # Weighted lower-tail mean of mass (1 - alpha): sort each row's sums,
                # accumulate the draw weights, take the weighted mean up to the tail mass.
                order = np.argsort(tot, axis=1)
                srt = np.take_along_axis(tot, order, axis=1)
                wt = wts[order]
                cum = np.cumsum(wt, axis=1)
                take = np.clip(self._tail - (cum - wt), 0.0, wt)
                out[jd, sel] += wreg[r, sel] * (srt * take).sum(axis=1) / self._tail * self._disc[r][dix]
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
                    args_ = (inst, float(qty[i]), list(Q_GRID), g_s, np.full(g_s.size, inst.vol.mu + dxs * sd_x),
                             sus, ds, settle, g_dist)
                    r, se_ = _cover_quantiles(*args_, m_in, horizon, impact_k, sub, lam, process, cv, return_se=True)
                    # Adaptive precision by measured tail noise, as for the summary surface
                    # (v0.5.9: diversified 250k misclassified 16.8% against 4.4% noise).
                    need = math.ceil((se_ / max(_R.SURFACE_SE_TARGET, 1e-9)) ** 2)
                    if need > 1:
                        f_ = int(min(4, 2 ** math.ceil(math.log2(need))))
                        r = _cover_quantiles(*args_, m_in * f_, horizon, impact_k, sub, lam, process, cv)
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
    # Copula: rank correlation of the instruments' discounted proceeds on joint inner
    # simulations of the whole portfolio, from its starting state and at each stress level
    # of the volatility multiplier (first delay).
    n = len(ins)
    m_c = max(4000, m_in)

    def calibrate(level: float) -> tuple[Any, Any]:
        # Per delay (v0.5.11): the dependence of the instruments' proceeds and the discounting
        # depend on how long the sale waits; calibrating only at the first delay biased the
        # longer call delay (diagnosis run 47447157630: diversified 250k -1.5 pp at the call).
        vmc = np.full((m_c, n), float(level))
        sc = simulate(ins, m_c, ds[-1] + horizon + 1, np.random.default_rng(rng.integers(2**62)), lam=lam,
                      var_mult=vmc, **(process or {}))
        from statistics import NormalDist
        nd = NormalDist()
        dsc = _R.session_discount(g_dist, settle, 0, sc.level.shape[1])
        emp_d, disc_d, cr0, rs0 = [], [], None, None
        for d in ds:
            ex = execute(sc, ins, np.asarray(qty, dtype=float), np.full(m_c, d + 1), impact_k, None, horizon, dsc)
            pb = np.asarray(ex.proceeds_disc_by, dtype=float)
            # v0.5.12: each sale's proceeds are discounted from their own settlement (as the
            # lifecycle applies them to the debt), so the instruments' discounted proceeds add
            # up exactly to the portfolio's and no discount alignment is needed (recorded as 1).
            disc_d.append(1.0)
            ranks = np.argsort(np.argsort(pb, axis=0), axis=0).astype(float)
            # Empirical copula: the instruments' joint ranks themselves (as normal scores), so
            # the dependence in the joint tail is the simulated one, crash clustering included.
            emp_d.append(np.vectorize(nd.inv_cdf)((ranks + 0.5) / m_c))
            if cr0 is None:
                rs = np.corrcoef(ranks.T) if n > 1 else np.ones((1, 1))
                rs = np.nan_to_num(rs, nan=0.0)
                np.fill_diagonal(rs, 1.0)
                cr = 2.0 * np.sin(np.pi * rs / 6.0)
                vals, vecs = np.linalg.eigh(cr)
                cr = vecs @ np.diag(np.maximum(vals, 1e-6)) @ vecs.T
                dd = np.sqrt(np.diag(cr))
                cr0, rs0 = cr / dd[:, None] / dd[None, :], rs
        emp.append(emp_d)
        disc.append(disc_d)
        return cr0, rs0
    disc: list[list[float]] = []
    emp: list[list[np.ndarray]] = []
    cal = [calibrate(lv) for lv in STRESS_LEVELS]
    corr, rs = cal[0]
    return PortfolioRecovery(surfs, ds, alpha, corr, np.asarray(qty, dtype=float), time.perf_counter() - t0,
                             emp,
                             {"seed": seed, "inner_paths": m_in, "copula_paths": m_c, "levels": LEVELS.tolist(),
                              "spearman": rs.tolist(), "stress_levels": list(STRESS_LEVELS),
                              "stress_corrs": [c_.tolist() for c_, _ in cal],
                              "stress_spearman": [r_.tolist() for _, r_ in cal],
                              "discount_alignment": disc})
