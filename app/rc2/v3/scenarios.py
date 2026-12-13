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
from dataclasses import dataclass, field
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
    lock: np.ndarray                  # (M, H+1, n) bool, closed at a price limit (either direction)
    x: np.ndarray                     # (M, H+1, n) log-volume state
    horizon: int
    joint: bool
    lock_dn: np.ndarray | None = None  # closed at the lower limit
    meta: dict[str, Any] = field(default_factory=dict)
    carry: np.ndarray | None = None    # outstanding limit carry after session t


def simulate(ins: list[Instrument], m: int, horizon: int, rng: np.random.Generator,
             var_mult: np.ndarray | None = None, x0: np.ndarray | None = None, susp0: np.ndarray | None = None,
             susp_remaining: np.ndarray | None = None, lam: float = 0.94,
             reversion: float = 1.0 / 63.0, var_cap: float = 25.0, limit_volume: str = "empirical",
             carry: bool = True, carry0: np.ndarray | None = None, z_mode: str = "standardized",
             carry_fraction: float = 1.0,
             vol_dynamics: str = "ewma_reversion", vr_scaling: bool = True) -> Scenarios:
    """``reversion``: per-session pull of the variance towards the credible level sigma_used^2
    (experimental, inventory A-21: RC1's EWMA has no mean reversion, which is harmless over
    its <= 150-session horizon but explosive over a loan term); ``var_cap``: variance never
    exceeds var_cap x sigma_used^2.

    Price limits: a latent move beyond the limit closes at the limit. ``carry``: the excess
    is carried to the next session (v0.3 rule; tested against held-out history, not
    assumed). ``limit_volume`` sets executable volume on sessions closing at the *lower*
    limit: ``empirical`` scales the simulated volume by a ratio drawn from the instrument's
    observed limit-down sessions (reported volume / median; pooled across the position's
    instruments when the instrument has fewer than 5 such sessions; zero, labelled, when no
    instrument has any), ``zero`` (v0.3 rule, comparator) or ``unrestricted``. A close at the
    upper limit never restricts a sale. ``carry0``: outstanding carry at the start (nested
    recovery from a mid-path state)."""
    if limit_volume not in ("empirical", "zero", "unrestricted"):
        raise ValueError("limit_volume must be empirical, zero or unrestricted")
    if z_mode not in ("standardized", "centered", "raw"):
        raise ValueError("z_mode must be standardized, centered or raw")
    if vol_dynamics not in ("ewma_reversion", "ewma", "constant"):
        raise ValueError("vol_dynamics must be ewma_reversion, ewma or constant")
    # Process alternatives, for validation under common randomness (review #71 §3):
    # ``z_mode`` standardized (EWMA-standardised residuals, uncentred; default), centered
    # (residuals demeaned), raw (the historical returns themselves, by drawn date, no
    # volatility scaling); ``vol_dynamics`` the variance recursion (EWMA with reversion,
    # EWMA only, constant); ``vr_scaling`` whether the stale-price variance-ratio scaling of
    # the volatility level is applied (it and explicit limit carry both create multi-session
    # dependence: testing them separately detects double counting).
    carry_on = bool(carry)
    # Independent named streams per mechanism, so a variant that skips one mechanism (for
    # example the tail swap under raw returns) leaves every other draw unchanged: common
    # randomness across process variants.
    (rng_z, rng_tail, rng_eta, rng_zero, rng_susp, rng_ratio) = (
        np.random.default_rng(int(x)) for x in rng.integers(0, 2**63 - 1, size=6))
    if vol_dynamics == "ewma":
        reversion = 0.0
    if vol_dynamics == "constant":
        lam, reversion = 1.0, 0.0
    n = len(ins)
    res_dates = [list(i.est.dates[-i.est.residuals.size:]) for i in ins]
    common = sorted(set.intersection(*[set(d) for d in res_dates])) if n else []
    joint = len(common) >= 60
    z = np.empty((m, horizon, n))
    dates_drawn: np.ndarray | None = None
    def src(i: Instrument) -> np.ndarray:
        if z_mode == "raw":
            return np.asarray(i.est.returns[-i.est.residuals.size:], dtype=float)
        if z_mode == "centered":
            return i.est.residuals - float(np.mean(i.est.residuals))
        return i.est.residuals
    srcs = [src(i) for i in ins]
    if joint:
        pos = [{d: k for k, d in enumerate(ds)} for ds in res_dates]
        table = np.array([[srcs[j][pos[j][d]] for j, i in enumerate(ins)] for d in common])
        idx = rng_z.integers(0, len(common), size=(m, horizon))
        z[:] = table[idx]
        dates_drawn = idx
    else:
        u = rng_z.random((m, horizon))
        for j, i in enumerate(ins):
            z[:, :, j] = np.quantile(srcs[j], u)
    for j, i in enumerate(ins):
        if i.est.tail_weight < 1.0 and z_mode != "raw":
            pool = np.sort(i.est.residuals)
            ranks = (np.searchsorted(pool, z[:, :, j], side="left") + 0.5) / pool.size
            swap = rng_tail.random((m, horizon)) >= i.est.tail_weight
            t = stats.t.ppf(np.clip(ranks, 1e-6, 1 - 1e-6), 4) * T4_SCALE
            z[:, :, j] = np.where(swap, t, z[:, :, j])
    # Volume innovations and zero-volume indicators, by the drawn date where available.
    eta = np.empty((m, horizon, n))
    zero = np.zeros((m, horizon, n), dtype=bool)
    for j, i in enumerate(ins):
        pool = i.vol.eta_pool if i.vol.eta_pool.size else np.zeros(1)
        eta[:, :, j] = pool[rng_eta.integers(0, pool.size, size=(m, horizon))]
        zero[:, :, j] = rng_zero.random((m, horizon)) < i.vol.zero_share
        if joint and dates_drawn is not None and i.vol.eta_by_date:
            e_d = np.array([i.vol.eta_by_date.get(d, np.nan) for d in common])
            z_d = np.array([i.vol.zero_by_date.get(d, False) for d in common])
            in_ev = np.array([(d in i.vol.zero_by_date) for d in common])
            e_draw, ev = e_d[dates_drawn], in_ev[dates_drawn]
            eta[:, :, j] = np.where(ev & np.isfinite(e_draw), e_draw, eta[:, :, j])
            zero[:, :, j] = np.where(ev, z_d[dates_drawn], zero[:, :, j])
    sig0 = np.array([i.est.sigma_used / (1.0 if vr_scaling else math.sqrt(max(i.est.variance_ratio, 1.0)))
                     for i in ins])
    # Long-run level the variance reverts toward and the cap is set from: sigma_used itself
    # under the stacked method; the central method's long-run anchor otherwise.
    sig_lr = np.array([(getattr(i.est, "sigma_anchor", None) or i.est.sigma_used)
                       / (1.0 if vr_scaling else math.sqrt(max(i.est.variance_ratio, 1.0))) for i in ins])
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
    cv = np.zeros((m, n)) if carry0 is None else np.broadcast_to(np.asarray(carry0, dtype=float), (m, n)).copy()
    lock_dn_out = np.zeros(shape, dtype=bool)
    carry_out = np.zeros(shape, dtype=np.float32)
    # Limit-down executable-volume ratios (evidence), per instrument.
    own = [np.asarray((i.vol.limit_down or {}).get("ratios") or [], dtype=float) for i in ins]
    pooled_r = np.concatenate([r for r in own if r.size]) if any(r.size for r in own) else np.zeros(0)
    ratio_src, ratio_pool = [], []
    for r in own:
        if r.size >= 5:
            ratio_src.append(f"own limit-down sessions ({r.size})")
            ratio_pool.append(r)
        elif pooled_r.size:
            ratio_src.append(f"pooled across the position's instruments ({pooled_r.size})")
            ratio_pool.append(pooled_r)
        else:
            ratio_src.append("no limit-down evidence: zero executable volume on limit-down sessions (stated)")
            ratio_pool.append(np.zeros(1))
    for t in range(horizon):
        s = np.sqrt(var)
        r = (z[:, t] if z_mode == "raw" else s * z[:, t]) + cv
        cv = np.zeros((m, n))
        start = (~suspended) & (rng_susp.random((m, n)) < p_s)
        remaining = np.where(start, rng_susp.geometric(1.0 / s_mean, size=(m, n)).astype(float), remaining)
        suspended = suspended | start
        cv = np.where(suspended, r, cv)
        r = np.where(suspended, 0.0, r)
        dn_hit, up_hit = r < lim, r > lim_up
        locked = dn_hit | up_hit
        if carry_on:            # suspension catch-up is always carried; limit excess only under ``carry``
            cv = cv + carry_fraction * (np.where(dn_hit, r - lim, 0.0) + np.where(up_hit, r - lim_up, 0.0))
        r = np.clip(r, lim, lim_up)
        logp = logp + r
        level[:, t + 1] = np.exp(np.clip(logp, -50, 13.8))
        sigma[:, t + 1] = s
        xs = mu + rho * (xs - mu) + beta * (np.abs(z[:, t] / sig0 if z_mode == "raw" else z[:, t]) - azm) + eta[:, t]
        x_out[:, t + 1] = xs
        tradeable = ~(suspended | zero[:, t])
        base_v = np.where(tradeable, med * np.exp(np.clip(xs, -20, 6)), 0.0)
        if limit_volume == "zero":
            base_v = np.where(dn_hit, 0.0, base_v)
        elif limit_volume == "empirical" and dn_hit.any():
            mult = np.ones((m, n))
            for j in range(n):
                hit = dn_hit[:, j]
                if hit.any():
                    pool = ratio_pool[j]
                    mult[hit, j] = pool[rng_ratio.integers(0, pool.size, size=int(hit.sum()))]
            base_v = base_v * mult
        volume[:, t + 1] = base_v
        susp_out[:, t + 1] = suspended
        lock_out[:, t + 1] = locked
        lock_dn_out[:, t + 1] = dn_hit
        carry_out[:, t + 1] = cv
        remaining = np.where(suspended, remaining - 1, remaining)
        suspended = suspended & (remaining > 0)
        shock = z[:, t] if z_mode == "raw" else s * z[:, t]
        var = (1 - reversion) * (lam * var + (1 - lam) * shock ** 2) + reversion * sig_lr ** 2
        var = np.minimum(var, var_cap * np.maximum(sig0, sig_lr) ** 2)
    return Scenarios(level, sigma, volume, susp_out, lock_out, x_out, horizon, joint, lock_dn_out,
                     {"limit_volume": limit_volume, "carry": carry_on, "carry_fraction": carry_fraction,
                      "z_mode": z_mode,
                      "vol_dynamics": vol_dynamics, "vr_scaling": vr_scaling,
                      "limit_down_volume_basis": dict(zip([i.key for i in ins], ratio_src, strict=True))},
                     carry_out)
