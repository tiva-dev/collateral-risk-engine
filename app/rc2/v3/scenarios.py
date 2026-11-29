"""Joint market scenarios for RC2 v0.3.

Returns: RC1's estimated residual model (EWMA-standardised residuals, credible volatility,
Student-t tail mixing), bootstrapped by date jointly across instruments when they share
>= 60 residual dates. Price limits close the session at the band and carry the excess.

Volume: each drawn date also supplies, per instrument, its volume innovation eta and its
zero-volume indicator when that date is in the instrument's evidence; otherwise eta is
drawn from the instrument's own pool and zero volume at its observed rate. Executable
market volume is median volume x exp(x_t), zero on a zero-volume, suspended or
limit-locked session.

Suspensions: suspected-suspension spells (``market.classify``) give a start probability
per session and a mean duration; a suspended instrument neither moves nor trades and its
accumulated move is applied at resumption.

The generator can start from any state (volatility multiplier, log-volume state,
suspension), which is what the state-conditional recovery calculation needs.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy import stats

from app.candidate.engine import T4_SCALE
from app.rc2.v3.market import VolumeModel


@dataclass
class Instrument:
    key: str
    est: Any                          # RC1 InstrumentEstimate (returns model only)
    vol: VolumeModel
    limit: float | None
    p_susp_start: float
    susp_mean: float
    price: float                      # executable reference (bid)
    spread: float
    extra_cost: float                 # stressed half-spread beyond the bid + execution fee
    participation: float


@dataclass
class Scenarios:
    level: np.ndarray                 # (M, H+1, n) price multiplier
    sigma: np.ndarray                 # (M, H+1, n) daily volatility used for session t
    volume: np.ndarray                # (M, H+1, n) executable market volume (shares)
    susp: np.ndarray                  # (M, H+1, n) bool
    lock: np.ndarray                  # (M, H+1, n) bool, limit-locked (no sale)
    x: np.ndarray                     # (M, H+1, n) log-volume state
    horizon: int
    joint: bool


def simulate(ins: list[Instrument], m: int, horizon: int, rng: np.random.Generator,
             var_mult: np.ndarray | None = None, x0: np.ndarray | None = None, susp0: np.ndarray | None = None,
             susp_remaining: np.ndarray | None = None, lam: float = 0.94,
             reversion: float = 1.0 / 63.0, var_cap: float = 25.0) -> Scenarios:
    """``reversion``: per-session pull of the variance towards the credible level sigma_used^2
    (experimental, inventory A-21: RC1's EWMA has no mean reversion, which is harmless over
    its <= 150-session horizon but explosive over a loan term); ``var_cap``: variance never
    exceeds var_cap x sigma_used^2."""
    n = len(ins)
    res_dates = [list(i.est.dates[-i.est.residuals.size:]) for i in ins]
    common = sorted(set.intersection(*[set(d) for d in res_dates])) if n else []
    joint = len(common) >= 60
    z = np.empty((m, horizon, n))
    dates_drawn: np.ndarray | None = None
    if joint:
        pos = [{d: k for k, d in enumerate(ds)} for ds in res_dates]
        table = np.array([[i.est.residuals[pos[j][d]] for j, i in enumerate(ins)] for d in common])
        idx = rng.integers(0, len(common), size=(m, horizon))
        z[:] = table[idx]
        dates_drawn = idx
    else:
        u = rng.random((m, horizon))
        for j, i in enumerate(ins):
            z[:, :, j] = np.quantile(i.est.residuals, u)
    for j, i in enumerate(ins):
        if i.est.tail_weight < 1.0:
            pool = np.sort(i.est.residuals)
            ranks = (np.searchsorted(pool, z[:, :, j], side="left") + 0.5) / pool.size
            swap = rng.random((m, horizon)) >= i.est.tail_weight
            t = stats.t.ppf(np.clip(ranks, 1e-6, 1 - 1e-6), 4) * T4_SCALE
            z[:, :, j] = np.where(swap, t, z[:, :, j])
    # Volume innovations and zero-volume indicators, by the drawn date where available.
    eta = np.empty((m, horizon, n))
    zero = np.zeros((m, horizon, n), dtype=bool)
    for j, i in enumerate(ins):
        pool = i.vol.eta_pool if i.vol.eta_pool.size else np.zeros(1)
        eta[:, :, j] = pool[rng.integers(0, pool.size, size=(m, horizon))]
        zero[:, :, j] = rng.random((m, horizon)) < i.vol.zero_share
        if joint and dates_drawn is not None and i.vol.eta_by_date:
            e_d = np.array([i.vol.eta_by_date.get(d, np.nan) for d in common])
            z_d = np.array([i.vol.zero_by_date.get(d, False) for d in common])
            in_ev = np.array([(d in i.vol.zero_by_date) for d in common])
            e_draw, ev = e_d[dates_drawn], in_ev[dates_drawn]
            eta[:, :, j] = np.where(ev & np.isfinite(e_draw), e_draw, eta[:, :, j])
            zero[:, :, j] = np.where(ev, z_d[dates_drawn], zero[:, :, j])
    sig0 = np.array([i.est.sigma_used for i in ins])
    vm = np.ones(n) if var_mult is None else np.asarray(var_mult, dtype=float)
    var = np.broadcast_to((sig0 * vm) ** 2, (m, n)).copy()
    xs = np.broadcast_to(np.array([i.vol.x_last for i in ins]) if x0 is None else x0, (m, n)).copy()
    mu = np.array([i.vol.mu for i in ins])
    rho = np.array([i.vol.rho for i in ins])
    beta = np.array([i.vol.beta for i in ins])
    azm = np.array([i.vol.abs_z_mean for i in ins])
    med = np.array([i.vol.median_volume for i in ins])
    p_s = np.array([i.p_susp_start for i in ins])
    s_mean = np.array([max(1.0, i.susp_mean) for i in ins])
    lim = np.array([math.log(1 - i.limit) if i.limit else -np.inf for i in ins])
    lim_up = np.array([math.log(1 + i.limit) if i.limit else np.inf for i in ins])
    shape = (m, horizon + 1, n)
    level, sigma, volume, x_out = np.ones(shape), np.empty(shape), np.zeros(shape), np.empty(shape)
    susp_out, lock_out = np.zeros(shape, dtype=bool), np.zeros(shape, dtype=bool)
    sigma[:, 0] = np.sqrt(var)
    x_out[:, 0] = xs
    suspended = np.broadcast_to(np.zeros(n, bool) if susp0 is None else susp0, (m, n)).copy()
    remaining = np.broadcast_to(np.zeros(n) if susp_remaining is None else susp_remaining, (m, n)).copy()
    susp_out[:, 0] = suspended
    logp = np.zeros((m, n))
    carry = np.zeros((m, n))
    for t in range(horizon):
        s = np.sqrt(var)
        r = s * z[:, t] + carry
        carry = np.zeros((m, n))
        start = (~suspended) & (rng.random((m, n)) < p_s)
        remaining = np.where(start, rng.geometric(1.0 / s_mean, size=(m, n)).astype(float), remaining)
        suspended = suspended | start
        carry = np.where(suspended, r, carry)
        r = np.where(suspended, 0.0, r)
        locked = (r < lim) | (r > lim_up)
        carry = carry + np.where(r < lim, r - lim, 0.0) + np.where(r > lim_up, r - lim_up, 0.0)
        r = np.clip(r, lim, lim_up)
        logp = logp + r
        level[:, t + 1] = np.exp(np.clip(logp, -50, 13.8))
        sigma[:, t + 1] = s
        xs = mu + rho * (xs - mu) + beta * (np.abs(z[:, t]) - azm) + eta[:, t]
        x_out[:, t + 1] = xs
        tradeable = ~(suspended | locked | zero[:, t])
        volume[:, t + 1] = np.where(tradeable, med * np.exp(np.clip(xs, -20, 6)), 0.0)
        susp_out[:, t + 1] = suspended
        lock_out[:, t + 1] = locked
        remaining = np.where(suspended, remaining - 1, remaining)
        suspended = suspended & (remaining > 0)
        var = (1 - reversion) * (lam * var + (1 - lam) * (s * z[:, t]) ** 2) + reversion * sig0 ** 2
        var = np.minimum(var, var_cap * sig0 ** 2)
    return Scenarios(level, sigma, volume, susp_out, lock_out, x_out, horizon, joint)
