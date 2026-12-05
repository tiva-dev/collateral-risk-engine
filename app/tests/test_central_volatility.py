"""5 Dec: the central volatility method replaces the stacked adjustments (the larger of current
and long-run volatility, an upward-only stale-price multiplier clipped at 1-6, a one-standard-
deviation credible bound) with one central estimate. Caution belongs in the decision's stated
confidence level, not in the inputs."""

from __future__ import annotations

import dataclasses
import math
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from app.candidate.config import CENTRAL_METHOD, CandidateConfig
from app.candidate.estimation import (
    estimate_instrument,
    variance_ratio,
    variance_ratio_central,
)


def _bars(closes: np.ndarray, dates: list[date]) -> list[dict]:
    return [{"bar_date": d, "close": float(c), "high": float(c) * 1.01, "low": float(c) * 0.99, "volume": 1e5,
             "volume_reported": True, "range_reported": True} for c, d in zip(closes, dates, strict=True)]


def _weekdays(n: int, start: date = date(2023, 1, 2)) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_central_variance_ratio_is_two_sided_and_shrunk_toward_one() -> None:
    rng = np.random.default_rng(3)
    iid = rng.standard_normal(500) * 0.01
    assert abs(variance_ratio_central(iid, 10) - 1.0) < 0.15
    # Smoothed (stale) prices: positively autocorrelated returns raise multi-session variance.
    e = rng.standard_normal(520) * 0.01
    smooth = np.convolve(e, np.ones(5) / 5, mode="valid")[:500]
    assert variance_ratio_central(smooth, 10) > 1.5
    # Bid-ask bounce: negatively autocorrelated returns lower it, which the clipped ratio cannot.
    bounce = e[1:501] - 0.6 * e[:500]
    assert variance_ratio_central(bounce, 10) < 0.8
    assert variance_ratio(bounce, 10) == 1.0


def test_returns_across_missing_sessions_are_scaled_to_one_session() -> None:
    rng = np.random.default_rng(5)
    days = _weekdays(1000)
    closes = 100 * np.exp(np.cumsum(rng.standard_normal(1000) * 0.01))
    keep = np.arange(0, 1000, 2)                       # the provider reports every other session
    bars = _bars(closes[keep], [days[k] for k in keep])
    stacked = estimate_instrument("k", bars, days[-1], None, 0.001, 0.01, CandidateConfig())
    central = estimate_instrument("k", bars, days[-1], None, 0.001, 0.01,
                                  dataclasses.replace(CandidateConfig(), **CENTRAL_METHOD))
    # Each observed return spans two sessions: the stacked estimate reads it as one session.
    assert stacked.sigma_raw > 0.0125
    assert abs(central.sigma_anchor / 0.01 - 1.0) < 0.15
    assert central.sigma_start is not None and central.sigma_used == central.sigma_start


def test_central_estimate_is_not_raised_to_the_larger_level_or_a_credible_bound() -> None:
    rng = np.random.default_rng(9)
    days = _weekdays(600)
    r = np.concatenate([rng.standard_normal(540) * 0.02, rng.standard_normal(59) * 0.005])   # calm lately
    bars = _bars(100 * np.exp(np.concatenate([[0.0], np.cumsum(r)])), days)
    stacked = estimate_instrument("k", bars, days[-1], None, 0.001, 0.01, CandidateConfig())
    central = estimate_instrument("k", bars, days[-1], None, 0.001, 0.01,
                                  dataclasses.replace(CandidateConfig(), **CENTRAL_METHOD))
    # Stacked: max(current, long-run) and then the credible bound; central: starts at the calm
    # current level and reverts toward the long-run level in the simulation.
    assert central.sigma_start < 0.6 * central.sigma_anchor
    assert central.sigma_anchor < stacked.sigma_used
    assert math.isclose(central.sigma_posterior, central.sigma_anchor, rel_tol=1e-9)


def test_simulated_volatility_reverts_from_the_current_level_toward_the_long_run() -> None:
    import app.lab.data as labdata
    from app.lab.data import build_position
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as E
    from app.tests.test_intelligence import write_dataset
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=1, start=date(2024, 1, 2), seed=7)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        pos = build_position("NGX", [{"symbol": "S0", "market_value": 5e6}], date(2026, 7, 7), "observed_only")
        cfg = dataclasses.replace(E.rc_config(n_paths=400), **CENTRAL_METHOD)
        m = E.build(pos, ContractTerms(annual_rate=0.25, tenor_days=90), LenderPolicy(), paths=400, cfg=cfg,
                    build_surfaces=False)
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()
    est = m.ins[0].est
    assert est.sigma_start is not None and est.sigma_anchor is not None
    s = m.sc.sigma[:, :, 0]
    assert math.isclose(float(s[:, 1].mean()), est.sigma_start, rel_tol=1e-6)
    late = float(np.sqrt((s[:, 150:200] ** 2).mean()))
    assert abs(late - est.sigma_anchor) < abs(est.sigma_start - est.sigma_anchor) + 0.25 * est.sigma_anchor


def test_sessions_without_trades_do_not_make_a_stock_look_calm() -> None:
    rng = np.random.default_rng(11)
    days = _weekdays(700)
    r = rng.standard_normal(699) * 0.02
    r[-80:] = 0.0                                       # no trades for the last 80 sessions
    closes = 100 * np.exp(np.concatenate([[0.0], np.cumsum(r)]))
    bars = _bars(closes, days)
    for b in bars[-80:]:
        b["volume"] = 0.0
    central = estimate_instrument("k", bars, days[-1], None, 0.001, 0.01,
                                  dataclasses.replace(CandidateConfig(), **CENTRAL_METHOD))
    # Counted as zero moves, 80 quiet sessions would pull the current (EWMA) level to ~0.2%.
    assert central.sigma_start > 0.012


def test_market_record_of_trading_on_full_limit_days_is_pooled_from_reported_volume() -> None:
    from app.rc2.v3.market import pooled_limit_down_ratios
    days = _weekdays(60)
    closes = np.full(60, 100.0)
    closes[30:] = 90.0                                  # one full -10% session
    bars = _bars(closes, days)
    for b in bars:
        b["volume_source"] = "observed"
    bars[30]["volume"] = 2e5                            # twice the usual volume at the limit
    missing = [dict(b, volume_source="missing", volume=0.0) for b in bars]
    out = pooled_limit_down_ratios({"A": bars, "B": missing}, 0.10)
    assert out == (2.0,)                                # the unreported market's session is not a zero


def test_ngx_closes_pinned_by_the_price_movement_minimum_are_not_read_as_calm() -> None:
    rng = np.random.default_rng(13)
    days = _weekdays(700)
    r = rng.standard_normal(699) * 0.02
    r[-80:] = 0.0                                       # price pinned: trades below the minimum
    closes = 2000 * np.exp(np.concatenate([[0.0], np.cumsum(r)]))
    bars = _bars(closes, days)
    for b in bars[-80:]:
        b["volume"] = 1300.0                            # ~AIRTELAFRI's typical NGX session
    cfg = dataclasses.replace(CandidateConfig(), **CENTRAL_METHOD)
    ngx = estimate_instrument("NGX:X:NGN", bars, days[-1], None, 0.001, 0.01, cfg)
    other = estimate_instrument("XNYS:X:USD", bars, days[-1], None, 0.001, 0.01, cfg)
    assert ngx.sigma_start > 0.012
    assert other.sigma_start < 0.006                    # elsewhere a traded unchanged close is a price
