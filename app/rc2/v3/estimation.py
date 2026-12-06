"""RC2 instrument estimator (5-6 Dec): RC1's estimator (app.candidate.estimation, frozen) with
the RC2 switches of app.rc2.v3.config. With RC2Config defaults it reproduces RC1 exactly; with
CENTRAL_METHOD it is the approved central-estimate methodology:

* returns across sessions without price information (no trades and an unchanged close, or on
  the NGX an unchanged close on volume below the exchange's price-movement minimum) are scaled
  to one session, and the window is the last `history` informative sessions;
* a two-sided variance ratio shrunk toward 1 by its sampling noise (no 1-6 clip);
* no credible-bound uplift; residuals centred (no historical drift carried forward);
* the simulation starts at the current level (sigma_start) and reverts toward the long-run
  level (sigma_anchor) instead of the larger of the two throughout.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from datetime import date
from typing import Any

import numpy as np

from app.candidate.config import CandidateConfig
from app.candidate.estimation import InstrumentEstimate as _RC1Estimate
from app.candidate.estimation import _as_date, corwin_schultz, ewma, variance_ratio
from app.markets.hierarchical import Prior, log_sd_sampling_variance


@dataclass
class InstrumentEstimate(_RC1Estimate):
    # Central method only: the simulation starts at sigma_start and reverts toward
    # sigma_anchor (both None under the stacked method: sigma_used throughout).
    sigma_start: float | None = None
    sigma_anchor: float | None = None





def variance_ratio_central(r: np.ndarray, q: int) -> float:
    """The q-session variance ratio without the 1-6 clip, shrunk toward 1 (an efficient market)
    by its sampling noise under the null (Lo-MacKinlay overlapping-return variance): a ratio
    within noise of 1 is treated as 1, a clear departure is kept in proportion to its evidence.
    Below 1 (mean reversion, bid-ask bounce) it lowers multi-session risk as above 1 raises it."""
    n = r.size
    if n < 3 * q:
        return 1.0
    v1 = float(r.var(ddof=1))
    if v1 <= 0:
        return 1.0
    c = np.concatenate([[0.0], np.cumsum(r - r.mean())])
    vq = float(((c[q:] - c[:-q]) ** 2).mean())
    vr = vq / (q * v1)
    se2 = 2.0 * (2 * q - 1) * (q - 1) / (3.0 * q * n)
    d = vr - 1.0
    shrink = max(0.0, 1.0 - se2 / max(d * d, 1e-12))
    return float(np.clip(1.0 + d * shrink, 0.25, 6.0))




def estimate_instrument(
    key: str,
    bars: list[dict[str, Any]],
    as_of: date,
    prior: Prior | None,
    spread_floor: float,
    spread_fallback: float,
    cfg: CandidateConfig,
    quote_spread: float | None = None,
) -> InstrumentEstimate:
    rows_all = sorted((b for b in bars if _as_date(b["bar_date"]) <= as_of and b.get("close")),
                      key=lambda b: _as_date(b["bar_date"]))
    rows = rows_all[-(cfg.history + 1):]
    reasons: list[str] = []
    dates = [_as_date(b["bar_date"]) for b in rows]
    closes = np.array([float(b["close"]) for b in rows])
    n = max(0, closes.size - 1)
    if n < 2:
        return InstrumentEstimate(
            key, n, dates, np.zeros(0), np.zeros(0), math.nan, 1.0, math.nan, math.nan, math.nan, 0.0,
            math.inf, 0.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0, None, spread_fallback, "profile_fallback", False,
            [f"only {n} stored sessions; no lending value"])
    r = np.diff(np.log(closes))
    # Missing sessions: weekdays between first and last bar with no bar.
    span = int(np.busday_count(dates[0], dates[-1])) + 1
    missing_share = float(max(0, span - len(dates)) / max(span, 1))
    stale_share = float(np.mean(np.abs(r) < 1e-12))
    range_ok = np.array([bool(b.get("range_reported")) for b in rows])
    vol_ok = np.array([bool(b.get("volume_reported")) and (b.get("volume") or 0) > 0 for b in rows])
    range_share, volume_share = float(range_ok.mean()), float(vol_ok.mean())

    central = getattr(cfg, "volatility_method", "stacked") == "central"
    dates_k = dates
    if central:
        # Sessions without a trade (no volume and an unchanged close) carry no price
        # information: they are skipped, not counted as zero moves, so a stock that has not
        # traded for weeks does not look calm. A return across k sessions (skipped or missing in
        # the provider's data) is k sessions of variance: it is scaled to one session.
        # The window is the last `history` informative sessions (going further back when many
        # sessions are skipped), so a rarely priced stock is measured on enough real prices.
        d_all = [_as_date(b["bar_date"]) for b in rows_all]
        c_all = np.array([float(b["close"]) for b in rows_all])
        vol_ = [float(b.get("volume") or 0.0) for b in rows_all]
        # On the NGX an unchanged close on volume below the exchange's price-movement minimum
        # is not an observation of the price either (app.markets.ngx_rules).
        ngx = key.split(":")[0].upper() in ("NGX", "XNSA")
        if ngx:
            from app.markets.ngx_rules import min_units_to_move_price
            keep = [0] + [k for k in range(1, len(rows_all)) if c_all[k] != c_all[k - 1]
                          or vol_[k] >= min_units_to_move_price(d_all[k], float(c_all[k - 1]))]
        else:
            keep = [0] + [k for k in range(1, len(rows_all)) if vol_[k] > 0 or c_all[k] != c_all[k - 1]]
        keep = keep[-(cfg.history + 1):]
        dates_k = [d_all[k] for k in keep]
        ck = c_all[keep]
        r_k = np.diff(np.log(ck))
        span_k = np.array([max(1, int(np.busday_count(a_, b_))) for a_, b_ in itertools.pairwise(dates_k)],
                          dtype=float) if r_k.size else np.ones(0)
        r_est = r_k / np.sqrt(span_k)
    else:
        r_est = r
    n_k = r_est.size
    prev, now = ewma(r_est, cfg.ewma_lambda)
    long = float(r_est[-252:].std(ddof=1)) if n_k >= 3 else now
    if central:
        sigma_raw = max(long, 1e-6)                 # the pooled level is the long-run anchor
        vr = variance_ratio_central(r_est, cfg.multi_session_lag) if getattr(cfg, "variance_ratio_correction", True) else 1.0
    else:
        sigma_raw = max(now, long, 1e-6) if getattr(cfg, "longrun_vol_floor", True) else max(now, 1e-6)
        vr = variance_ratio(r, cfg.multi_session_lag) if getattr(cfg, "variance_ratio_correction", True) else 1.0
    sigma_own = sigma_raw * math.sqrt(vr)
    resid = np.clip(r_est / np.maximum(prev, 1e-8), -10.0, 10.0)
    if n_k > 60:
        resid = resid[60:]
    if central and resid.size > 1:
        resid = resid - float(resid.mean())        # no historical drift carried into the future
    # Effective observations: non-stale returns, deflated by serial dependence.
    n_eff = max(1.0, n * (1 - stale_share) / max(vr, 1.0))
    v = log_sd_sampling_variance(round(n_eff))
    if prior is not None:
        w = prior.tau2 / (prior.tau2 + v)
        mu_post = w * math.log(sigma_own) + (1 - w) * prior.mu_log_vol
        var_post = 1.0 / (1.0 / v + 1.0 / prior.tau2)
    else:
        w, mu_post, var_post = 1.0, math.log(sigma_own), v
        reasons.append("no group prior available: own estimate with its full sampling uncertainty")
    sd_post = math.sqrt(var_post)
    sigma_post = math.exp(mu_post)
    sigma_used = math.exp(mu_post + cfg.uncertainty_z * sd_post)
    sigma_start = sigma_anchor = None
    if central:
        # Start at the current level (EWMA relative to long-run, applied to the pooled
        # long-run anchor); revert toward the anchor in the simulation.
        sigma_anchor = sigma_used
        sigma_start = sigma_used * max(now, 1e-8) / max(long, 1e-8)
        sigma_used = sigma_start
    tail_weight = float(min(1.0, resid.size / cfg.full_tail_sessions))

    # Liquidity: median reported shares volume over the last 20 sessions.
    vols = [float(b["volume"]) for b, ok in zip(rows[-20:], vol_ok[-20:], strict=True) if ok]
    adv = float(np.median(vols)) if len(vols) >= 10 else None
    if adv is None:
        reasons.append("fewer than 10 of the last 20 sessions report volume")

    highs = np.array([float(b.get("high") or 0) for b in rows])
    lows = np.array([float(b.get("low") or 0) for b in rows])
    cs = corwin_schultz(highs, lows, range_ok)[-21:]
    cs = cs[~np.isnan(cs)]
    if cs.size >= 5:
        spread, source = max(spread_floor, float(np.median(cs))), "estimated_from_range"
    else:
        spread, source = spread_fallback, "profile_fallback"
    if quote_spread is not None and quote_spread > spread:
        spread, source = quote_spread, "current_quote"

    dq = (1 - missing_share) * (0.5 + 0.5 * range_share) * (0.5 + 0.5 * volume_share)
    eligible = True
    if n < cfg.min_sessions:
        eligible = False
        reasons.append(f"{n} sessions is below the {cfg.min_sessions}-session minimum")
    if dq < cfg.min_data_quality:
        eligible = False
        reasons.append(f"data quality {dq:.2f} below {cfg.min_data_quality}")
    if adv is None:
        eligible = False
    if w < 0.5:
        reasons.append(f"short or stale history: own estimate weighted {w:.0%}, group prior {1 - w:.0%}")
    if tail_weight < 1:
        reasons.append(f"empirical tail weighted {tail_weight:.0%}; remainder Student-t(4)")
    if vr > 1.2:
        reasons.append(f"variance ratio {vr:.2f}: daily volatility scaled for multi-session dependence")
    gaps = [int(np.busday_count(a, b)) - 1 for a, b in itertools.pairwise(dates)]
    spells = [g for g in gaps if g > 0]
    return InstrumentEstimate(
        key, n, dates_k, r_est, resid, sigma_raw, vr, sigma_own, sigma_post, sigma_used, w, sd_post, n_eff,
        stale_share, missing_share, range_share, volume_share, dq, tail_weight, adv, spread, source,
        eligible, reasons, long_ratio=float(min(1.0, long / sigma_raw)),
        worst_day_loss=float(max(0.0, -float(np.min(r[-250:])))) if r.size else 0.0,
        mean_gap_spell=float(np.mean(spells)) if spells else 1.0, sigma_start=sigma_start,
        sigma_anchor=sigma_anchor)


