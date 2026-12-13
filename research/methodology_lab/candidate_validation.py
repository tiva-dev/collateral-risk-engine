"""Extended lifecycle validation of the candidate engine (research evidence).

Inputs: the dataset of an Official Provider Validation Run (checksummed
snapshot verified by the workflow). No provider calls. Every number in the
output is labelled by what it rests on:

* observed     daily bars from the providers, as delivered (coverage is
               reported per symbol; nothing is claimed beyond it);
* estimated    statistics the engine estimates from observed bars;
* assumption   stated assumptions (e.g. NGX volume before August 2025 is
               not reported; historical NGX runs use a stated liquidity
               scenario: the retail position sells in 20 sessions at 10%);
* synthetic    simulated stress paths appended after an observed origination.

Design
* Matched initial exposure and common random numbers across variants
  (app.candidate.lifecycle.run_cohort).
* Held-out periods: the window 2026-02-16 onward was examined in the
  previous round (staging lifecycle run); everything before it is reported
  separately as held out. Engine parameters are research defaults authorised
  before this run, not fitted here.
* Overlapping cohorts: 95% intervals from a moving-block bootstrap over
  origination order with block = term / spacing.
* Priors for hierarchical pooling are point in time: other instruments of the
  same market with >= 250 sessions before the origination date.

Usage (workflow): python -m research.methodology_lab.candidate_validation MANIFEST --part hist-US --out out
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import os
from datetime import date, timedelta
from multiprocessing import Pool
from pathlib import Path
from typing import Any

import numpy as np

from app.candidate.config import CandidateConfig
from app.candidate.engine import data_key
from app.candidate.estimation import group_prior, raw_daily_vol
from app.candidate.lifecycle import (
    DEFAULT_VARIANTS,
    RESEARCH_VARIANTS,
    STRESS_VARIANTS,
    Variant,
    aggregate,
    clustered_interval,
    cure_sensitivity,
    metrics,
    run_cohort,
    simulated_bars,
    variant_rows,
    zero_event_bound,
)
from app.candidate.rc import RC_OVERRIDES
from app.core.enums import AssetType
from app.core.models import Holding, Policy
from app.credit.interest import InterestPolicy
from app.liquidation.policy import LiquidationExecutionPolicy

DEV_START = date(2026, 2, 16)
# Data tiers (docs/governance/DATA_TIERS.md). Every historical session in this
# dataset has been examined in earlier CRI research, so none of it is locked
# unseen validation data. Locked data begins after LOCK_DATE and is reserved.
LOCK_DATE = date(2026, 11, 26)
ALL_VARIANTS = DEFAULT_VARIANTS + RESEARCH_VARIANTS
COMPARE = (DEFAULT_VARIANTS[0], DEFAULT_VARIANTS[1], DEFAULT_VARIANTS[2], RESEARCH_VARIANTS[-1])
# 27 Nov ablation set: v2026.11.6 baseline, fixed references, the rejected hysteresis/staged
# reference, and each 2026.11.7 mechanism alone and combined (rc_candidate).
RC_SET = (DEFAULT_VARIANTS[0], DEFAULT_VARIANTS[1], DEFAULT_VARIANTS[2], RESEARCH_VARIANTS[4]) + STRESS_VARIANTS
# Frozen RC confirmation set (CRI-1.0.0-rc1 at its own utilisation) against the
# v2026.11.6 baseline and the fixed references, all at matched exposure.
RC1_SET = (DEFAULT_VARIANTS[0], DEFAULT_VARIANTS[1], DEFAULT_VARIANTS[2],
           Variant("rc1", "adaptive", engine=tuple((k, v) for k, v in RC_OVERRIDES if k != "capacity_utilisation")))
# Policy-originated subset: each adaptive variant lends its own capacity.
POLICY_SET = (DEFAULT_VARIANTS[0], DEFAULT_VARIANTS[2]) + tuple(
    v for v in STRESS_VARIANTS if v.name in ("adaptive_headroom_cal", "adaptive_concentration_cal",
                                             "adaptive_suspension_value", "rc_candidate"))
# External rule benchmarks (Report 18 review, section 5): transparent reference
# implementations of public rules, each mapping stated in docs/research/BENCHMARK_SUITE.md.
_SQ2 = math.sqrt(2.0)   # Basel CRE22: 10-day haircuts scaled to the 20-day secured-lending period
BENCH_VARIANTS = (
    Variant("bench_regT_finra4210", "fixed", fixed_ltv=0.50, maintenance_ltv=0.75),
    Variant("bench_tims_pm15", "fixed", fixed_ltv=0.80, maintenance_ltv=0.85),
    Variant("bench_basel_cre22_main_index", "fixed", fixed_ltv=1 - 0.15 * _SQ2, maintenance_ltv=0.85),
    Variant("bench_basel_cre22_other_listed", "fixed", fixed_ltv=1 - 0.25 * _SQ2, maintenance_ltv=0.75),
)
CFG = CandidateConfig(n_paths=400)
# Principal scales (multiples of RC1's approved credit under --variant-set rc1) for the
# full-lifecycle frontier; --scales overrides.
FRONTIER_SCALES: tuple[float, ...] = (0.85, 0.925, 1.0, 1.15)
# Frontier v2 (RC2 research, Report 17 review): fine grid around the promising region,
# common random numbers across scales and cases, contractual ceiling enforced,
# point-in-time settlement, retail and institutional positions.
WORKOUT_SCALES: tuple[float, ...] = (1.0, 1.25)
WSTRESS_CASES = tuple(("default_zero_cure", "default", 0.0, "refuse", wp) for wp in ("sell_all", "planner", "selective")) \
    + (("refinance", "refinance", 0.5, "refuse", "sell_all"), ("refinance", "refinance", 0.5, "refuse", "selective"))
FRONTIER2_SCALES: tuple[float, ...] = (0.9, 1.0, 1.1, 1.2, 1.25, 1.3, 1.4, 1.5)
FRONTIER2_TERM_SCALES: tuple[float, ...] = (1.0, 1.25)
FRONTIER2_TERMS: tuple[int, ...] = (21, 126)
FSTRESS_SCALES: tuple[float, ...] = (1.0, 1.1, 1.25, 1.5)
FSTRESS_KINDS = ("base", "combined", "correlated_drawdown", "prolonged_suspension", "execution_failure",
                 "settlement_delay")
SETTLEMENT_DELAY_STRESS = 5          # extra sessions before proceeds settle
EXCH = {"US": "NYSE", "NGX": "NGX", "CRYPTO": "CRYPTO"}
CCY = {"US": "USD", "NGX": "NGN", "CRYPTO": "USD"}
RATE = {"US": 0.10, "NGX": 0.25, "CRYPTO": 0.10}
SPY_ = {"US": 252, "NGX": 252, "CRYPTO": 365}      # sessions per year (crypto trades every day)
POSITION = {"US": {"retail": 250e3, "institutional": 25e6}, "NGX": {"retail": 50e6, "institutional": 2e9}}
NGX_VOLUME_FROM = date(2025, 8, 1)
US_ETF = {"SPY", "QQQ", "IWM", "TLT", "HYG"}
PORTFOLIOS = {
    "US": {"concentrated_TSLA": {"TSLA": 1.0}, "concentrated_NVDA": {"NVDA": 1.0},
           "diversified": {"AAPL": .2, "MSFT": .2, "JPM": .2, "XOM": .2, "SPY": .2},
           "etf": {"SPY": .5, "QQQ": .3, "TLT": .2}},
    "NGX": {"banks": {"GTCO": .25, "ZENITHBANK": .25, "ACCESSCORP": .25, "UBA": .25},
            "mixed": {"MTNN": .25, "DANGCEM": .25, "GTCO": .25, "SEPLAT": .25},
            "telco": {"MTNN": .6, "AIRTELAFRI": .4}},
    "CRYPTO": {"majors": {"BTC": .6, "ETH": .4}, "basket": {"BTC": .4, "ETH": .3, "SOL": .15, "XRP": .15}},
}
STRESS = ("base", "overnight_gap", "consecutive_adverse", "suspension", "liquidity_collapse", "combined",
          "correlated_drawdown", "short_history")


def to_bar_dicts(market: str, symbol: str, bars: list[Any], liquidity_sessions: int | None,
                 position_value: float) -> list[dict[str, Any]]:
    out = []
    for b in bars:
        d = b.timestamp.date() if hasattr(b.timestamp, "date") else b.timestamp
        close = float(b.adjusted_close or b.close)
        vol = float(b.volume or 0.0)
        reported = vol > 0 and not (market == "NGX" and d < NGX_VOLUME_FROM)
        src = "observed"
        if not reported and liquidity_sessions:
            # Stated assumption: the position sells in `liquidity_sessions` sessions at 10%.
            vol = position_value / close / (liquidity_sessions * 0.10)
            reported, src = True, f"assumption_liq{liquidity_sessions}d"
        hi, lo = float(b.high or close), float(b.low or close)
        out.append({"bar_date": d, "open": float(b.open or close), "high": hi, "low": lo, "close": close,
                    "volume": vol, "volume_reported": reported, "range_reported": hi > lo > 0,
                    "volume_source": src})
    return out


def coverage(bars_by_symbol: dict[str, list[Any]], market: str) -> dict[str, Any]:
    out = {}
    for s, v in bars_by_symbol.items():
        if not v:
            continue
        ds = [b.timestamp.date() if hasattr(b.timestamp, "date") else b.timestamp for b in v]
        vol = [d for d, b in zip(ds, v, strict=True) if (b.volume or 0) > 0
               and not (market == "NGX" and d < NGX_VOLUME_FROM)]
        out[s] = {"first": min(ds).isoformat(), "last": max(ds).isoformat(), "sessions": len(ds),
                  "volume_reported_sessions": len(vol), "provider": getattr(v[0], "provider_name", "?")}
    return out


def priors_at(market: str, all_bars: dict[str, list[dict[str, Any]]], d: date) -> dict[str, Any]:
    lv = []
    for v in all_bars.values():
        vis = [b for b in v if b["bar_date"] <= d]
        x = raw_daily_vol(vis[-501:], CFG)
        if x:
            lv.append(math.log(x))
    p = group_prior(lv, f"{market} dataset instruments with >= 250 sessions to {d}")
    if p:

        from app.rc2.v3.market import pooled_limit_down_ratios, with_limit_down
        lim = 0.10 if market == "NGX" else None
        p = with_limit_down(p, pooled_limit_down_ratios(
            {k: [b for b in v if b["bar_date"] <= d] for k, v in all_bars.items()}, lim))
    return {market: p} if p else {}


def holdings_for(market: str, weights: dict[str, float], prices: dict[str, float], size: str) -> list[Holding]:
    total = POSITION[market][size]
    out = []
    for s, w in weights.items():
        at = AssetType.ETF if s in US_ETF else AssetType.LISTED_EQUITY
        out.append(Holding(s, at, total * w / prices[s], CCY[market], EXCH[market]))
    return out


# --------------------------------------------------------------- synthetic

def stress_paths(hist: dict[str, list[dict[str, Any]]], keys: list[str], kind: str, days: int,
                 rng: np.random.Generator) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
    """SYNTHETIC future log returns and volume multipliers per instrument.

    base: block bootstrap (10-session blocks) of the joint observed returns of
    the last 500 sessions. Overlays are added to the same base path, so every
    stress scenario differs from base only by the overlay."""
    rets = {}
    common = sorted(set.intersection(*[{b["bar_date"] for b in hist[k]} for k in keys]))[-501:]
    for k in keys:
        by = {b["bar_date"]: b["close"] for b in hist[k]}
        c = np.array([by[d] for d in common])
        rets[k] = np.diff(np.log(c))
    n = len(next(iter(rets.values())))
    blocks = math.ceil(days / 10)
    starts = rng.integers(0, max(1, n - 10), size=blocks)
    idx = np.concatenate([np.arange(s, s + 10) for s in starts])[:days]
    sig = {k: float(np.std(rets[k][-250:])) for k in keys}
    port = sum(rets[k] for k in keys) / len(keys)
    worst = float(np.min(port))
    out = {k: rets[k][idx].copy() for k in keys}
    vm = {k: np.ones(days) for k in keys}
    t0 = int(rng.integers(3, 25))
    if kind == "overnight_gap":
        g = min(-0.10, 1.5 * worst)
        for k in keys:
            out[k][t0] += g
    elif kind == "consecutive_adverse":
        for k in keys:
            out[k][t0:t0 + 5] = -2.5 * sig[k]
    elif kind == "suspension":
        big = keys[0]
        cum = float(out[big][t0:t0 + 10].sum()) - 3 * sig[big] * math.sqrt(10)
        out[big][t0:t0 + 10] = np.nan
        out[big][min(days - 1, t0 + 10)] += cum
    elif kind == "liquidity_collapse":
        for k in keys:
            vm[k][t0:t0 + 30] = 0.1
            out[k][t0:t0 + 5] -= 1.5 * sig[k]
    elif kind == "correlated_drawdown":
        for k in keys:
            out[k][t0:t0 + 20] = out[k][t0:t0 + 20] * 2 + math.log(0.7) / 20
            vm[k][t0:t0 + 20] = 0.5
    elif kind == "prolonged_suspension":
        # The largest holding cannot trade for 30 sessions and reopens 3 sigma*sqrt(30) lower.
        big = keys[0]
        cum = float(out[big][t0:t0 + 30].sum()) - 3 * sig[big] * math.sqrt(30)
        out[big][t0:t0 + 30] = np.nan
        out[big][min(days - 1, t0 + 30)] += cum
    elif kind == "execution_failure":
        # No executable volume for 20 sessions while prices drift down 1.5 sigma per session for 5.
        for k in keys:
            vm[k][t0:t0 + 20] = 0.0
            out[k][t0:t0 + 5] -= 1.5 * sig[k]
    elif kind == "combined":
        # Gap, then a correlated drawdown with collapsing liquidity, and a suspension
        # of the largest holding in the middle of it.
        g = min(-0.10, 1.5 * worst)
        for k in keys:
            out[k][t0] += g
            out[k][t0 + 1:t0 + 21] = out[k][t0 + 1:t0 + 21] * 2 + math.log(0.75) / 20
            vm[k][t0:t0 + 30] = 0.2
        big = keys[0]
        s0 = t0 + 5
        cum = float(np.nansum(out[big][s0:s0 + 8])) - 2 * sig[big] * math.sqrt(8)
        out[big][s0:s0 + 8] = np.nan
        out[big][min(days - 1, s0 + 8)] += cum
    return out, vm


# --------------------------------------------------------------- tasks

def run_task(t: dict[str, Any]) -> dict[str, Any]:
    try:
        ex = LiquidationExecutionPolicy()
        if t.get("settlement_delay"):
            from dataclasses import replace as _replace
            ex = _replace(ex, settlement_delay_observations=int(t["settlement_delay"]))
        res = run_cohort(holdings=t["holdings"], bars=t["bars"], origination=t["origination"],
                         term_sessions=t["term"], variants=t["variants"], policy=Policy.default(),
                         interest=InterestPolicy(t["rate"], accrual_frequency="monthly", compounding="compound"),
                         execution=ex, cure_probability=t.get("cure", 0.5),
                         ceiling_cap=t.get("ceiling_cap", False), settlement=t.get("settlement", "fixed"),
                         seed=t["seed"], config=CFG, priors=t["priors"], workout_sessions=40,
                         maturity=t.get("maturity", "repay"), principal_scale=t.get("scale", 1.0),
                         origination_mode=t.get("origination_mode", "matched"),
                         origination_engine=t.get("origination_engine", ()),
                         workout_policy=t.get("workout_policy", "sell_all"),
                         refinance_policy=t.get("refinance_policy", "refuse"))
    except ValueError as exc:
        res = {"origination": t["origination"].isoformat(), "skipped": str(exc)}
    res["group"] = t["group"]
    res["labels"] = t["labels"]
    return res


LVATTR_SPACING = 126


def stale_trading_diagnostic(market: str, bars_by_symbol: dict[str, list[Any]]) -> dict[str, Any]:
    """Aggregate counts only: of sessions with no close-to-close price change ("stale"),
    how many had reported positive volume (trades occurred), on sessions where volume is
    reported. RC1 sets the no-fill probability to 0.5 x the stale share."""
    from app.historical_data.calendars import ngx_calendar, nyse_calendar
    from app.simulations.config.official_validation_universe import (
        NGX_UNIVERSE,
        US_UNIVERSE,
    )
    universe = set(US_UNIVERSE if market == "US" else NGX_UNIVERSE)
    bars_by_symbol = {s: v for s, v in bars_by_symbol.items() if s in universe}   # this market only
    out: dict[str, Any] = {"_symbols": sorted(bars_by_symbol)}
    tot = {"sessions": 0, "stale": 0, "stale_with_volume": 0, "nonstale_with_volume": 0, "nonstale": 0}
    rows_quality = {"rows": 0, "weekend_rows": 0, "calendar_non_session_rows": 0, "zero_volume_rows": 0,
                    "stale_on_non_session": 0, "stale_zero_volume_on_session": 0, "by_year_stale_share": {}}
    by_year: dict[int, list[int]] = {}
    for s, bars in sorted(bars_by_symbol.items()):
        rows = []
        ds = [b.timestamp.date() if hasattr(b.timestamp, "date") else b.timestamp for b in bars]
        cal = (nyse_calendar if market == "US" else ngx_calendar)(min(ds), max(ds)) if ds else None
        prev = None
        for b, d in zip(bars, ds, strict=True):
            px, vol = float(b.adjusted_close or b.close), float(b.volume or 0.0)
            sess = cal.is_session(d) if cal else True
            rows_quality["rows"] += 1
            rows_quality["weekend_rows"] += int(d.weekday() >= 5)
            rows_quality["calendar_non_session_rows"] += int(not sess)
            rows_quality["zero_volume_rows"] += int(vol <= 0)
            if prev is not None and abs(px - prev) < 1e-12:
                rows_quality["stale_on_non_session"] += int(not sess)
                rows_quality["stale_zero_volume_on_session"] += int(sess and vol <= 0)
                by_year.setdefault(d.year, [0, 0])[0] += 1
            if prev is not None:
                by_year.setdefault(d.year, [0, 0])[1] += 1
            prev = px
            if market == "NGX" and d < NGX_VOLUME_FROM:
                continue
            rows.append((px, vol))
        c = {"sessions": 0, "stale": 0, "stale_with_volume": 0, "nonstale_with_volume": 0, "nonstale": 0}
        for (p0, _), (p1, v1) in itertools.pairwise(rows):
            c["sessions"] += 1
            if abs(p1 - p0) < 1e-12:
                c["stale"] += 1
                c["stale_with_volume"] += int(v1 > 0)
            else:
                c["nonstale"] += 1
                c["nonstale_with_volume"] += int(v1 > 0)
        if c["sessions"]:
            out[s] = {**c, "stale_share": round(c["stale"] / c["sessions"], 4),
                      "traded_share_of_stale": round(c["stale_with_volume"] / c["stale"], 4) if c["stale"] else None}
            for k in tot:
                tot[k] += c[k]
    rows_quality["by_year_stale_share"] = {y: round(a / max(1, n), 4) for y, (a, n) in sorted(by_year.items())}
    out["_rows_quality"] = rows_quality
    out["_total"] = {**tot, "stale_share": round(tot["stale"] / max(1, tot["sessions"]), 4),
                     "traded_share_of_stale": round(tot["stale_with_volume"] / max(1, tot["stale"]), 4),
                     "window": f"volume reported from {NGX_VOLUME_FROM}" if market == "NGX" else "all"}
    return out


def lvattr_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """RC2 lendable-value attribution: single securities and the runner's portfolios, retail
    and institutional, one decision date every LVATTR_SPACING sessions after 250 warm-up."""
    syms = sorted({s for p in PORTFOLIOS[market].values() for s in p})
    positions = {f"single_{s}": {s: 1.0} for s in syms if bars_by_symbol.get(s)}
    positions.update({k: v for k, v in PORTFOLIOS[market].items() if len(v) > 1
                      and all(bars_by_symbol.get(s) for s in v)})
    all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in syms if bars_by_symbol.get(s)}
    tasks = []
    for pname, weights in positions.items():
        for size in ("retail", "institutional"):
            def bars_with(liq: int | None, weights: dict[str, float] = weights, size: str = size) -> dict[str, Any]:
                hs0 = holdings_for(market, weights, {s: 1.0 for s in weights}, size)
                return {data_key(h): to_bar_dicts(market, h.asset_id, bars_by_symbol[h.asset_id], liq,
                                                  POSITION[market][size] * weights[h.asset_id]) for h in hs0}
            base = bars_with(20 if market == "NGX" else None)
            alts = ({"ngx_volume_assumption_10d": bars_with(10), "ngx_volume_assumption_60d": bars_with(60),
                     "ngx_observed_volume_only": bars_with(None)} if market == "NGX" else {})
            hs0 = holdings_for(market, weights, {s: 1.0 for s in weights}, size)
            refs = {h.asset_id: data_key(h) for h in hs0}
            dates = sorted(set.intersection(*[{b["bar_date"] for b in base[refs[s]]} for s in weights]))
            for oi in range(250, len(dates), LVATTR_SPACING):
                d = dates[oi]
                prices = {s: next(b["close"] for b in reversed(base[refs[s]]) if b["bar_date"] <= d) for s in weights}
                hs = holdings_for(market, weights, prices, size)
                window = [b for s in weights for b in base[refs[s]] if b["bar_date"] <= d][-60 * len(weights):]
                assumed = sum(b.get("volume_source", "observed") != "observed" for b in window) / max(1, len(window))
                cut = {k: [b for b in v if b["bar_date"] <= d] for k, v in base.items()}
                alt_cut = {n: {k: [b for b in v if b["bar_date"] <= d] for k, v in ab.items()} for n, ab in alts.items()}
                tasks.append({"kind": "lvattr", "holdings": hs, "bars": cut, "extra_bars": alt_cut, "prices": prices,
                              "origination": d, "rate": RATE[market], "ccy": CCY[market],
                              "priors": priors_at(market, all_market, d),
                              "seed": 70_000_000 + int(hashlib.sha256(f"{market}|{pname}|{size}|{d}".encode())
                                                       .hexdigest()[:7], 16),
                              "group": f"lvattr|{pname}|{size}",
                              "labels": {"market": market, "position": pname, "size": size,
                                         "position_value": POSITION[market][size],
                                         "single_security": pname.startswith("single_"),
                                         "volume_assumed_share_60s": round(assumed, 3),
                                         "volume_rule": ("missing NGX volume (and all before "
                                                         f"{NGX_VOLUME_FROM}) = position sells in 20 sessions at 10%")
                                         if market == "NGX" else "observed"}})
    return tasks


def run_lvattr(t: dict[str, Any]) -> dict[str, Any]:
    from app.rc2.lendable_value import attribute
    res = attribute(t["holdings"], t["bars"], t["prices"], t["origination"], t["priors"], t["rate"], t["ccy"],
                    t["seed"], CFG.n_paths, extra_bars=t["extra_bars"])
    return {"origination": t["origination"].isoformat(), "group": t["group"], "labels": t["labels"],
            "variants": res}


# ------------------------------------------------- RC2 origination (Report 20)

RC2_ORIG_METHODS = ("rc1", "rc2", "rc2_no_liquidity_rescale", "fixed_regT_50")
MATRIX_SIZES = {"US": (25e3, 250e3, 2.5e6, 25e6, 250e6), "NGX": (500e3, 1e6, 5e6, 10e6, 50e6, 100e6, 2e9)}
MATRIX_CONTRACTS = {
    "one_year_capitalised": {"tenor_days": 365, "interest_treatment": "capitalised"},
    "short_term_serviced": {"tenor_days": 90, "interest_treatment": "serviced"},
    "one_year_capitalised_high_rate": {"tenor_days": 365, "interest_treatment": "capitalised", "rate_x": 1.6},
}


def _slim(r: dict[str, Any], keep_path: bool) -> dict[str, Any]:
    out = {k: r.get(k) for k in ("method", "error", "data_status", "collateral_value", "risk_supported_ltv",
                                 "institutional_ceiling_ltv", "approved_ltv", "binding", "thresholds_ltv",
                                 "intervention", "first_passage", "near_term_capacity_ltv", "reasons",
                                 "evidence_basis")}
    life = r.get("lifetime") or {}
    out["lifetime"] = {k: life.get(k) for k in ("capacity_share", "binding", "intervention_rule", "at_approved",
                                                "term_sessions")} if life else None
    out["no_fill"] = {k: {kk: v.get(kk) for kk in ("basis", "observed_sessions", "no_trade_sessions",
                                                   "thin_or_no_trade_sessions", "share", "p_used",
                                                   "rc1_stale_equivalent", "used")}
                      for k, v in (r.get("no_fill") or {}).items()} or None
    ex = r.get("execution") or {}
    out["execution"] = {k: ex.get(k) for k in ("sessions_median_at_margin_call", "sessions_p95_at_margin_call",
                                               "headroom_sessions")}
    tr = r.get("trace")
    if tr:
        out["trace"] = {"h0": tr["h0"], "margin_call_level": tr["margin_call_level"], "capacity": tr["capacity"],
                        "shares": tr["shares"], "confidence": tr["confidence"], "sessions": tr["sessions"]}
        if keep_path:
            out["trace"]["quantile_path"] = tr["quantile_path"]
    inst = r.get("instruments") or []
    out["instruments"] = [{k: i.get(k) for k in ("key", "stale_share", "missing_share", "volume_reported_share",
                                                 "annual_vol_used", "adv_shares", "spread")} for i in inst]
    out["config_sha256"] = (r.get("reproducibility") or {}).get("config_sha256")
    return out


_RC2_BARS: dict[tuple[str, str, int | None, float], list[dict[str, Any]]] = {}


def _rc2_bars(market: str, bars_by_symbol: dict[str, list[Any]], holdings: list[Holding], prices: dict[str, float],
              assume: int | None, d: date) -> dict[str, list[dict[str, Any]]]:
    """RC2 bars (app/rc2/bars.py: observed, observed no-trade, missing, assumption kept
    apart) for the same holdings, cut at the decision date."""
    from app.rc2.bars import engine_bars, rows_from_historical
    out = {}
    for h in holdings:
        val = round(h.quantity * prices[h.asset_id], 2)
        key = (market, h.asset_id, assume, val, d)
        if key not in _RC2_BARS:
            _RC2_BARS.clear() if len(_RC2_BARS) > 64 else None
            _RC2_BARS[key] = engine_bars(market, rows_from_historical(market, bars_by_symbol[h.asset_id]), assume, val,
                                         anchor=d)
        out[data_key(h)] = [b for b in _RC2_BARS[key] if b["bar_date"] <= d]
    return out


def rc2orig_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """Exactly the Report 19 attribution positions, dates, sizes, data and seeds (RC1 on
    its own bars); RC2 methods on RC2 bars with the same volume scenario."""
    out = []
    for t in lvattr_tasks(market, bars_by_symbol):
        assume = 20 if market == "NGX" else None
        out.append(dict(t, kind="rc2orig", group=t["group"].replace("lvattr|", "rc2orig|"),
                        bars_rc2=_rc2_bars(market, bars_by_symbol, t["holdings"], t["prices"], assume,
                                           t["origination"]),
                        extra_bars={}))
    return out


def run_rc2orig(t: dict[str, Any]) -> dict[str, Any]:
    from app.rc2.assess import LenderPolicy, Position, assess
    from app.rc2.contract import ContractTerms
    pos1 = Position(t["holdings"], t["bars"], t["prices"], t["origination"], t["priors"], t["ccy"])
    pos2 = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    c = ContractTerms(annual_rate=t["rate"])
    res = [_slim(assess(pos1 if m == "rc1" else pos2, m, c, LenderPolicy(), n_paths=CFG.n_paths, seed=t["seed"],
                        trace=True), keep_path=m in ("rc1", "rc2")) for m in RC2_ORIG_METHODS]
    return {"origination": t["origination"].isoformat(), "group": t["group"], "labels": t["labels"],
            "seed": t["seed"], "results": res}


def rc2matrix_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """Commercial test matrix: single securities and portfolios across sizes, decision
    dates every LVATTR_SPACING sessions; NGX with observed volume only and with the
    stated 20-session assumption, reported separately."""
    syms = sorted({s for p in PORTFOLIOS[market].values() for s in p})
    positions = {f"single_{s}": {s: 1.0} for s in syms if bars_by_symbol.get(s)}
    positions.update({k: v for k, v in PORTFOLIOS[market].items() if len(v) > 1
                      and all(bars_by_symbol.get(s) for s in v)})
    all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in syms if bars_by_symbol.get(s)}
    vol_modes = ((None, "observed_only"), (20, "assume_20d")) if market == "NGX" else ((None, "observed"),)
    tasks = []
    for pname, weights in positions.items():
        for size in MATRIX_SIZES[market]:
            for liq, vlabel in vol_modes:
                bars = {}
                hs0 = [Holding(s, AssetType.ETF if s in US_ETF else AssetType.LISTED_EQUITY, 1.0, CCY[market],
                               EXCH[market]) for s in weights]
                for h in hs0:
                    bars[data_key(h)] = to_bar_dicts(market, h.asset_id, bars_by_symbol[h.asset_id], liq,
                                                     size * weights[h.asset_id])
                refs = {h.asset_id: data_key(h) for h in hs0}
                dates = sorted(set.intersection(*[{b["bar_date"] for b in bars[refs[s]]} for s in weights]))
                for oi in range(250, len(dates), LVATTR_SPACING):
                    d = dates[oi]
                    prices = {s: next(b["close"] for b in reversed(bars[refs[s]]) if b["bar_date"] <= d)
                              for s in weights}
                    hs = [Holding(s, AssetType.ETF if s in US_ETF else AssetType.LISTED_EQUITY,
                                  size * w / prices[s], CCY[market], EXCH[market]) for s, w in weights.items()]
                    cut = {k: [b for b in v if b["bar_date"] <= d] for k, v in bars.items()}
                    window = [b for k in cut for b in cut[k][-60:]]
                    observed = sum(b["volume_source"] == "observed" and b["volume_reported"] for b in window)
                    tasks.append({"kind": "rc2matrix", "holdings": hs, "bars": cut, "prices": prices,
                                  "bars_rc2": _rc2_bars(market, bars_by_symbol, hs, prices, liq, d),
                                  "origination": d, "rate": RATE[market], "ccy": CCY[market],
                                  "priors": priors_at(market, all_market, d),
                                  "seed": 80_000_000 + int(hashlib.sha256(f"{market}|{pname}|{size}|{vlabel}|{d}"
                                                                          .encode()).hexdigest()[:7], 16),
                                  "group": f"rc2matrix|{pname}|{size:g}|{vlabel}",
                                  "labels": {"market": market, "position": pname, "position_value": size,
                                             "single_security": pname.startswith("single_"), "volume": vlabel,
                                             "observed_volume_share_60s": round(observed / max(1, len(window)), 3)}})
    return tasks


def run_rc2matrix(t: dict[str, Any]) -> dict[str, Any]:
    from dataclasses import replace as _replace

    from app.rc2.assess import LenderPolicy, Position, assess
    from app.rc2.contract import ContractTerms
    pos = Position(t["holdings"], t["bars"], t["prices"], t["origination"], t["priors"], t["ccy"])
    pos2 = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    base = ContractTerms(annual_rate=t["rate"])
    res = [_slim(assess(pos, "rc1", base, LenderPolicy(), n_paths=CFG.n_paths, seed=t["seed"]), False),
           _slim(assess(pos2, "fixed_regT_50", base, LenderPolicy(), n_paths=CFG.n_paths, seed=t["seed"]), False)]
    for name, spec in MATRIX_CONTRACTS.items():
        spec = dict(spec)
        c = _replace(base, annual_rate=t["rate"] * spec.pop("rate_x", 1.0), **spec)
        r = _slim(assess(pos2, "rc2", c, LenderPolicy(), n_paths=CFG.n_paths, seed=t["seed"]), False)
        r["contract"] = name
        res.append(r)
    return {"origination": t["origination"].isoformat(), "group": t["group"], "labels": t["labels"],
            "seed": t["seed"], "results": res}


# ------------------------------------------------- RC2 v0.3 cases (Report 21)

V3_CASES = {
    "NGX": {"positions": {"GTCO": {"GTCO": 1.0}, "DANGCEM": {"DANGCEM": 1.0}, "MTNN": {"MTNN": 1.0},
                          "ZENITHBANK": {"ZENITHBANK": 1.0}, "UBA": {"UBA": 1.0}, "ACCESSCORP": {"ACCESSCORP": 1.0},
                          "banks": {"GTCO": .25, "ZENITHBANK": .25, "ACCESSCORP": .25, "UBA": .25},
                          # Not previously qualified (F04: unseen instruments and combinations,
                          # assessed by the same framework with no manual exceptions).
                          "SEPLAT": {"SEPLAT": 1.0}, "AIRTELAFRI": {"AIRTELAFRI": 1.0},
                          "mixed": {"MTNN": .25, "DANGCEM": .25, "GTCO": .25, "SEPLAT": .25}},
            "sizes": (5e6, 100e6, 2e9), "dates": ("2026-07-07", "2026-11-25")},
    "US": {"positions": {"TSLA": {"TSLA": 1.0}, "AAPL": {"AAPL": 1.0}, "SPY": {"SPY": 1.0}, "QQQ": {"QQQ": 1.0},
                         "diversified": {"AAPL": .2, "MSFT": .2, "JPM": .2, "XOM": .2, "SPY": .2},
                         # Standalone qualification of the instruments the runtime scope admits
                         # (directive §6: runtime scope must match the qualified scope).
                         "MSFT": {"MSFT": 1.0}, "JPM": {"JPM": 1.0}, "XOM": {"XOM": 1.0},
                         "AAPL_plus_cash": {"AAPL": 1.0},
                         # Not previously qualified (F04).
                         "NVDA": {"NVDA": 1.0}, "TLT": {"TLT": 1.0}, "etf": {"SPY": .5, "QQQ": .3, "TLT": .2}},
           "sizes": (250e3, 25e6), "dates": ("2026-07-07", "2026-11-25")},
}
V3_SCENARIO_CASES = [  # the review's case: no NGX volume evidence before 1 Aug 2025
    {"market": "NGX", "position": "DANGCEM", "weights": {"DANGCEM": 1.0}, "size": 100e6, "date": "2020-01-13",
     "scenarios": {"observed_era_median": 1.0, "half_observed_era_median": 0.5}}]


def _observed_era_median(market: str, bars: list[Any]) -> float | None:
    from app.rc2.bars import NGX_VOLUME_FROM, rows_from_historical
    v = [float(r["volume"]) for r in rows_from_historical(market, bars)
         if r["volume_reported"] and r["volume"] and (market != "NGX" or r["date"] >= NGX_VOLUME_FROM)]
    return float(np.median(v)) if len(v) >= 30 else None


def rc2v3_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    syms = sorted({s for p in PORTFOLIOS[market].values() for s in p} | {s for p in V3_CASES[market]["positions"].values()
                                                                       for s in p})
    all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in syms if bars_by_symbol.get(s)}
    out = []

    def add(pname: str, weights: dict[str, float], size: float, d: date, liquidity: dict[str, float] | None,
            label: str) -> None:
        if not all(bars_by_symbol.get(s) for s in weights):
            return
        refs = {s: [b for b in bars_by_symbol[s] if b.timestamp.date() <= d] for s in weights}
        if not all(refs.values()):
            return
        prices = {s: float(refs[s][-1].close or refs[s][-1].adjusted_close) for s in weights}   # F10: traded close
        cash = size * 0.3 if pname.endswith("_plus_cash") else 0.0
        sec = size - cash
        hs = [Holding(s, AssetType.ETF if s in US_ETF else AssetType.LISTED_EQUITY, sec * w / prices[s], CCY[market],
                      EXCH[market]) for s, w in weights.items()]
        out.append({"kind": "rc2v3", "holdings": hs, "prices": prices, "origination": d, "rate": RATE[market],
                    "ccy": CCY[market], "cash": cash, "liquidity": liquidity,
                    "bars_rc2": _rc2_bars(market, bars_by_symbol, hs, prices, None, d),
                    "priors": priors_at(market, all_market, d),
                    "seed": 60_000_000 + int(hashlib.sha256(f"{market}|{pname}|{size}|{d}|{label}".encode())
                                             .hexdigest()[:7], 16),
                    "group": f"rc2v3|{pname}|{size:g}|{d}|{label}",
                    "labels": {"market": market, "position": pname, "position_value": size, "date": d.isoformat(),
                               "liquidity": label}})
    spec = V3_CASES[market]
    for pname, w in spec["positions"].items():
        for size in spec["sizes"]:
            for ds in spec["dates"]:
                add(pname, w, size, date.fromisoformat(ds), None, "observed")
    for sc in V3_SCENARIO_CASES:
        if sc["market"] != market:
            continue
        for label, mult in sc["scenarios"].items():
            liq = {}
            for s in sc["weights"]:
                med = _observed_era_median(market, bars_by_symbol.get(s, []))
                if med:
                    liq[s] = med * mult
            add(sc["position"], sc["weights"], sc["size"], date.fromisoformat(sc["date"]), liq,
                f"scenario:{label} (look-ahead: median volume observed Aug 2025-Nov 2026 x {mult})")
    return out


def run_rc2v3(t: dict[str, Any]) -> dict[str, Any]:
    import time as _t

    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    t0 = _t.perf_counter()
    pos = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    base = {"origination": t["origination"].isoformat(), "group": t["group"], "labels": t["labels"],
            "seed": t["seed"]}
    try:
        m = V3.build(pos, ContractTerms(annual_rate=t["rate"]), LenderPolicy(), paths=3000, seed=t["seed"],
                     cash=t["cash"], liquidity=t["liquidity"])
    except ValueError as exc:
        return {**base, "error": str(exc)[:400]}
    econ = LC.Economics(funding_rate=0.20 if t["ccy"] == "NGN" else 0.05)
    dec = V3.decision(m, V3.Appetite(), LC.Borrower(), LC.Policy(), econ, LenderPolicy())
    rv = V3.recovery_validation(m, k=16)
    dense = (V3.dense_check(m, V3.Appetite(), LC.Borrower(), LC.Policy(), econ, dec["risk_capacity_sup"], points=60)
             if t["labels"]["position_value"] in (100e6, 25e6) else None)
    # The same decision under other borrower scenarios (conditional results, common paths).
    alt = {}
    for name, bor in V3.conservative_scenarios().items():
        if name == "base":
            continue
        sel = dec["policy_comparison"][dec["policy_selected"]]["policy"]
        r = V3.search(m, V3.Appetite(), bor, LC.Policy(**sel), econ)
        alt[name] = {"final_ltv": r.final / m.value, "verified": r.verified["all_satisfied"]}
    keep = {k: dec[k] for k in ("collateral_value", "institutional_ceiling_ltv", "risk_capacity_ltv", "final_ltv",
                                "final_amount", "binding", "status", "constraint_satisfaction", "at_final", "frontier",
                                "comparison", "evidence", "session_audit", "policy_selected", "policy_comparison")}
    keep["low_ltv_explanation"] = dec.get("low_ltv_explanation")
    keep["search"] = {k: dec["search"][k] for k in ("evaluations", "tolerance", "grid_step")}
    return {**base, **keep, "recovery_validation": {k: rv[k] for k in ("by_state", "direct_seconds_per_state",
                                                                         "surface_build_seconds")},
            "dense_check": dense, "borrower_scenarios": alt, "seconds": _t.perf_counter() - t0,
            "timings": m.timings}


# ------------------------------------------------- RC2 v0.3.1 (review #71, gate #69)

PROC_SYMBOLS = {"NGX": ("DANGCEM", "GTCO", "MTNN", "ZENITHBANK", "UBA", "ACCESSCORP"),
                "US": ("TSLA", "AAPL", "SPY", "QQQ")}
TRACE_CASES = ("DANGCEM", "GTCO")
V31_PATHS = int(os.environ.get("CRI_V31_PATHS", "2000"))
V31_SURFACE_PATHS = int(os.environ.get("CRI_V31_SURFACE_PATHS", "1000"))


def _full_rc2_bars(market: str, bars_by_symbol: dict[str, list[Any]], sym: str, anchor: date | None = None
                   ) -> list[dict[str, Any]]:
    from app.rc2.bars import engine_bars, rows_from_historical
    return engine_bars(market, rows_from_historical(market, bars_by_symbol[sym]), None, 1.0, anchor=anchor)


def rc2v31_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """The v0.3 case set, observed data only (admissible: gate #69 enforced inside the engine),
    plus the review's 2020 DANGCEM case as a separately labelled hypothetical stress run.
    Seeds: the engine's common seed (instruments and date only), identical across sizes."""
    syms = sorted({s for p in PORTFOLIOS[market].values() for s in p} | {s for p in V3_CASES[market]["positions"].values()
                                                                       for s in p})
    all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in syms if bars_by_symbol.get(s)}
    out = []

    def add(pname: str, weights: dict[str, float], size: float, d: date, liquidity: dict[str, float] | None,
            label: str, mode: str) -> None:
        if not all(bars_by_symbol.get(s) for s in weights):
            return
        refs = {s: [b for b in bars_by_symbol[s] if b.timestamp.date() <= d] for s in weights}
        if not all(refs.values()):
            return
        prices = {s: float(refs[s][-1].close or refs[s][-1].adjusted_close) for s in weights}   # F10: traded close
        cash = size * 0.3 if pname.endswith("_plus_cash") else 0.0
        sec = size - cash
        hs = [Holding(s, AssetType.ETF if s in US_ETF else AssetType.LISTED_EQUITY, sec * w / prices[s], CCY[market],
                      EXCH[market]) for s, w in weights.items()]
        full = {data_key(h): [b for b in _full_rc2_bars(market, bars_by_symbol, h.asset_id, anchor=d)] for h in hs}
        out.append({"kind": "rc2v31", "holdings": hs, "prices": prices, "origination": d, "rate": RATE[market],
                    "ccy": CCY[market], "cash": cash, "liquidity": liquidity, "mode": mode, "market": market,
                    "bars_rc2": _rc2_bars(market, bars_by_symbol, hs, prices, None, d),
                    "future": {k: [b for b in v if b["bar_date"] > d] for k, v in full.items()},
                    "priors": priors_at(market, all_market, d),
                    "group": f"rc2v31|{pname}|{size:g}|{d}|{label}",
                    "labels": {"market": market, "position": pname, "position_value": size, "date": d.isoformat(),
                               "liquidity": label, "mode": mode}})
    spec = V3_CASES[market]
    for pname, w in spec["positions"].items():
        for size in spec["sizes"]:
            for ds in spec["dates"]:
                add(pname, w, size, date.fromisoformat(ds), None, "observed", "admissible")
    for sc in V3_SCENARIO_CASES:
        if sc["market"] != market:
            continue
        for label, mult in sc["scenarios"].items():
            liq = {}
            for s in sc["weights"]:
                med = _observed_era_median(market, bars_by_symbol.get(s, []))
                if med:
                    liq[s] = med * mult
            add(sc["position"], sc["weights"], sc["size"], date.fromisoformat(sc["date"]), liq,
                f"HYPOTHETICAL:{label} (look-ahead: median volume observed Aug 2025-Nov 2026 x {mult}; not an "
                "empirical cohort)", "hypothetical_stress")
    return out


def _compact_trace(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    first = next((k for k, r in enumerate(rows) if r["status"] != 0 or r["stage"] >= 2), None)
    if first is None:
        return []
    end = next((k for k, r in enumerate(rows) if k > first and r["status"] == 9), len(rows) - 1)
    keep = rows[max(0, first - 3): end + 1]
    return [{k: (round(v, 6) if isinstance(v, float) else ([round(x, 6) for x in v] if isinstance(v, list) else v))
             for k, v in r.items()} for r in keep]


def run_rc2v31(t: dict[str, Any]) -> dict[str, Any]:
    import time as _t

    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    t0 = _t.perf_counter()
    pos = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    base = {"origination": t["origination"].isoformat(), "group": t["group"], "labels": t["labels"]}
    try:
        m = V3.build(pos, ContractTerms(annual_rate=t["rate"]), LenderPolicy(), paths=V31_PATHS, cash=t["cash"],
                     liquidity=t["liquidity"], mode=t["mode"], surface_paths=V31_SURFACE_PATHS)
    except UnsupportedData as exc:
        return {**base, "unsupported": exc.payload()}
    except ValueError as exc:
        return {**base, "error": str(exc)[:400]}
    econ = LC.Economics(funding_rate=0.20 if t["ccy"] == "NGN" else 0.05)
    pol = LC.Policy()
    ap = V3.Appetite()
    lp = LenderPolicy()
    dec = V3.decision(m, ap, LC.Borrower(), pol, econ, lp, requested_amount=0.5 * m.value,
                      escalate=t["mode"] == "admissible")
    rv = V3.recovery_validation(m, k=12, m_direct=3 * V31_SURFACE_PATHS, policy=pol)
    big = t["labels"]["position_value"] in (100e6, 25e6)
    dense = V3.dense_check(m, ap, LC.Borrower(), pol, econ, dec["risk_capacity_sup"], points=60) if big else None
    # Robustness: the recommended amount held fixed under other borrower scenarios (not
    # re-optimised), and the re-optimised capacity reported separately.
    robust = {}
    scen = {**V3.conservative_scenarios(), "no_cure": LC.Borrower(p_cure_full=0.0, p_cure_partial=0.0,
                                                                   label="no cure (unvalidated)")}
    for name, bor in scen.items():
        if name == "base":
            continue
        at = V3.evaluate(m, dec["final_amount"], bor, pol, econ) if dec["final_amount"] > 0 else {}
        r2 = V3.search(m, ap, bor, pol, econ)
        robust[name] = {"at_recommended_amount": {k: at.get(k) for k in (
            "expected_loss_lifetime", "expected_loss_se", "p_first_call_5_sessions", "p_margin_call", "p_sale",
            "p_full_recovery", "p_loss", "loss_es")},
            "constraints_at_recommended": ap.check(at) if at else {},
            "reoptimised_final_ltv": r2.final / m.value, "reoptimised_verified": r2.verified["all_satisfied"]}
    traces = None
    if t["labels"]["position"] in TRACE_CASES or dec["final_ltv"] < 0.05:
        traces = {}
        for share in (max(dec["final_ltv"], 0.01), 0.25):
            b = share * m.value
            res = V3.run(m, b, LC.Borrower(), pol, econ)
            worst = [int(i) for i in np.argsort(-res.loss)[:5] if res.loss[i] > 0]
            if not worst:
                worst = [int(i) for i in np.flatnonzero(res.first["formal_call"] >= 0)[:3]]
            tr = V3.run(m, b, LC.Borrower(), pol, econ, trace_paths=worst)
            traces[f"ltv_{share:.4f}"] = {
                "amount": b, "paths": {str(i): {"loss": float(tr.loss[i]), "cause": int(tr.details["loss_by_cause"][i]
                                                                                          .argmax()),
                                                "trace": _compact_trace(tr.details["trace"][i])} for i in worst},
                "loss_share_by_cause": tr.summary().get("loss_share_by_cause"),
                "scenario_process": m.sc.meta}
    replay = None
    if t["mode"] == "admissible" and dec["final_amount"] > 0 and any(t["future"].values()):
        replay = {"recommended": V3.replay(m, t["future"], t["market"], t["origination"], dec["final_amount"],
                                           LC.Borrower(), pol, econ),
                  "requested_50pct": V3.replay(m, t["future"], t["market"], t["origination"], 0.5 * m.value,
                                               LC.Borrower(), pol, econ)}
    drop = ("evidence",)
    keep = {k: v for k, v in dec.items() if k not in drop}
    keep["evidence"] = {k: {q: w for q, w in v.items()} for k, v in dec["evidence"].items()}
    keep["search"] = {k: dec["search"][k] for k in ("evaluations", "tolerance", "grid_step")}
    return {**base, **keep, "recovery_validation": rv, "dense_check": dense, "robust_borrower": robust,
            "traces": traces, "historical_replay": replay, "seconds": _t.perf_counter() - t0, "timings": m.timings}


SRC1_CONTRACT_CASES = {"NGX": (("GTCO", 100e6, "2026-11-25"), ("banks", 100e6, "2026-11-25"),
                                ("MTNN", 5e6, "2026-07-07")),
                        "US": (("AAPL", 25e6, "2026-11-25"), ("diversified", 25e6, "2026-11-25"),
                               ("SPY", 250e3, "2026-07-07"))}
SRC1_TENORS = (91, 182, 365)


def src1_tasks(market: str, bars_by_symbol: dict[str, list[Any]], kind: str) -> list[dict[str, Any]]:
    """SRC-1 qualification: ``src1q`` every admissible v0.3 case (F1.2, F1.3, F2.1, F2.2,
    F4.1, F4.2, F5.1, F5.2); ``src1c`` contract coverage on representative cases (F5.4)."""
    base = [t for t in rc2v31_tasks(market, bars_by_symbol) if t["mode"] == "admissible"]
    if kind == "src1q":
        # Optional subset by position (request field `positions`), e.g. to re-qualify the
        # cases a change can affect; the full qualification runs without it.
        only = {p_ for p_ in os.environ.get("CRI_SRC1_POSITIONS", "").split(",") if p_}
        sel = [dict(t, kind="src1q", group=t["group"].replace("rc2v31|", "src1q|")) for t in base
               if not only or t["labels"]["position"] in only]
        if os.environ.get("CRI_SRC1_SPLIT", "1") == "1":
            # Components of each case as separate tasks (merged by the analysis).
            sel = [dict(t, component=c, group=t["group"] + f"|c={c}") for t in sel
                   for c in ("decision", "repro1", "repro2", "rv")]
        return sel
    want = {(p, float(sz), d) for p, sz, d in SRC1_CONTRACT_CASES[market]}
    out = []
    for t in base:
        lab = t["labels"]
        if (lab["position"], float(lab["position_value"]), lab["date"]) not in want:
            continue
        for tenor in SRC1_TENORS:
            for interest in ("capitalised", "serviced"):
                for refi in (True, False):
                    out.append(dict(t, kind="src1c", contract={"tenor_days": tenor, "interest_treatment": interest,
                                                               "refinancing_allowed": refi},
                                    group=f"src1c|{lab['position']}|{lab['position_value']:g}|{lab['date']}|"
                                          f"{tenor}|{interest}|refi={refi}",
                                    labels={**lab, "tenor_days": tenor, "interest_treatment": interest,
                                            "refinancing_allowed": refi}))
        # F18: every structure the single accounting model advertises, plus irregular terms.
        for name, cx in (("prepaid", {"tenor_days": 182, "interest_treatment": "prepaid"}),
                         ("financed_fee_2pct", {"tenor_days": 182, "upfront_fee_rate": 0.02, "fee_financed": True}),
                         ("cash_fee_2pct", {"tenor_days": 182, "upfront_fee_rate": 0.02, "fee_financed": False}),
                         ("periodic_fee_1pct", {"tenor_days": 182, "periodic_fee_rate": 0.01}),
                         ("linear_amortisation", {"tenor_days": 365, "interest_treatment": "serviced",
                                                  "amortisation": "linear"}),
                         ("accrued_simple", {"tenor_days": 182, "interest_treatment": "accrued_simple"}),
                         ("irregular_120d", {"tenor_days": 120}), ("irregular_270d", {"tenor_days": 270})):
            out.append(dict(t, kind="src1c", contract=cx,
                            group=f"src1c|{lab['position']}|{lab['position_value']:g}|{lab['date']}|{name}",
                            labels={**lab, "structure": name, **cx}))
    return out


# Recovery-validation diagnosis (qualification failures): the failing cases rebuilt in
# variants that separate grid-point precision from grid interpolation, each measured by the
# engine's own recovery validation against direct nested simulation. Diagnostic only.
RVDIAG_CASES = {"NGX": [("AIRTELAFRI", 5e6, "2026-07-07")],
                "US": [("diversified", 250000.0, "2026-11-25"), ("diversified", 2.5e7, "2026-07-07")]}
RVDIAG_VARIANTS = {"NGX": ("default", "surface_paths_x4", "grid_refined"),
                   # Portfolio recovery bias (v0.5.9): one suspected source switched off at a time.
                   "US": ("default", "pr_no_tilt_2048_draws", "pr_no_discount_alignment", "surface_paths_x4")}
RVDIAG_ENV = {"pr_no_tilt_2048_draws": {"CRI_PR_TILT": "0", "CRI_PR_DRAWS": "2048"},
              "pr_no_discount_alignment": {"CRI_PR_NO_DISC_ALIGN": "1"}}


def rvdiag_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    want = {(p_, float(sz), d) for p_, sz, d in RVDIAG_CASES[market]}
    out = []
    for t in src1_tasks(market, bars_by_symbol, "src1q"):
        lab = t["labels"]
        if (lab["position"], float(lab["position_value"]), lab["date"]) not in want:
            continue
        for v in RVDIAG_VARIANTS[market]:
            out.append(dict(t, kind="rvdiag", variant=v, group=t["group"].replace("src1q|", "rvdiag|") + f"|{v}"))
    return out


def run_rvdiag(t: dict[str, Any]) -> dict[str, Any]:
    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    v = t["variant"]
    os.environ["CRI_GRID_REFINE"] = "1" if v == "grid_refined" else "0"
    # Portfolio-recovery switches are read at import: set them, then reload the module.
    import importlib
    for k_ in ("CRI_PR_TILT", "CRI_PR_DRAWS", "CRI_PR_NO_DISC_ALIGN"):
        os.environ.pop(k_, None)
    os.environ.update(RVDIAG_ENV.get(v, {}))
    import app.rc2.v3.portfolio_recovery as _pr
    importlib.reload(_pr)
    from app.rc2.v3 import engine as _eng
    _eng._SURFACE_CACHE.data.clear()          # no variant may reuse another variant's surfaces
    pos = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    m = V3.build(pos, ContractTerms(annual_rate=t["rate"]), LenderPolicy(), paths=V31_PATHS, cash=t["cash"],
                 liquidity=t["liquidity"], mode=t["mode"],
                 surface_paths=V31_SURFACE_PATHS * (4 if v == "surface_paths_x4" else 1))
    rv = V3.recovery_validation(m, k=96, m_direct=4000)
    os.environ["CRI_GRID_REFINE"] = "0"
    return {"group": t["group"], "labels": {**t["labels"], "variant": v}, "recovery_validation": rv,
            "grids": m.surface_args.get("grids")}


def _src1_model(t: dict[str, Any], seed: int | None = None, contract: dict[str, Any] | None = None,
                lp: Any = None) -> Any:
    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    pos = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    c = ContractTerms(annual_rate=t["rate"], **(contract or {}))
    return V3.build(pos, c, lp or LenderPolicy(), paths=V31_PATHS, seed=seed, cash=t["cash"], liquidity=t["liquidity"],
                    mode=t["mode"], surface_paths=V31_SURFACE_PATHS)


_SRC1_KEYS = ("expected_loss_lifetime", "expected_loss_se", "loss_es", "p_loss", "p_first_call_5_sessions",
              "surface_beyond_grid_share", "direct_fallback", "net_economic_cash_flow", "return_on_assets_annualised",
              "p_margin_call", "p_sale", "p_in_term_sale", "p_maturity_sale", "p_full_recovery_order",
              "p_complete_liquidation", "p_settled_repayment", "borrower_execution_cost", "reconciliation_max_error",
              "unresolved_paths", "executable_sessions_lost_to_replanning", "surface_out_of_domain_share",
              "p_restoration_failed")


def run_src1(t: dict[str, Any]) -> dict[str, Any]:
    import time as _t
    from dataclasses import replace as _replace

    from app.rc2.assess import LenderPolicy
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    t0 = _t.perf_counter()
    base = {"origination": t["origination"].isoformat(), "group": t["group"], "labels": t["labels"],
            "engine": V3.ENGINE}
    econ = LC.Economics(funding_rate=0.20 if t["ccy"] == "NGN" else 0.05)
    pol, ap, lp = LC.Policy(), V3.Appetite(), LenderPolicy()

    def decide(m: Any) -> dict[str, Any]:
        d = V3.decision(m, ap, LC.Borrower(), pol, econ, lp, requested_amount=0.5 * m.mv, with_frontier=False,
                        with_compare=False, with_comparators=False)
        return {"decision_status": d["decision_status"], "final_amount": d["final_amount"],
                "final_ltv": d["final_ltv"], "ceiling_ltv": d["institutional_maximum_ltv"],
                "cri_amount": d["cri_amount"], "cri_ltv": d["cri_ltv"], "approved_ltv": d["approved_ltv"],
                "binding_rule": (d.get("approval") or {}).get("binding_rule"),
                "risk_capacity_ltv": d["risk_capacity_ltv"], "binding": d["binding"], "seed": m.seed,
                "cri_capacity_verified_ltv": d.get("cri_capacity_verified_ltv"),
                "cri_capacity_confirmed": (d.get("cri_capacity_verification") or {}).get("confirmed"),
                "assessment_outcome": (d.get("assessment_outcome") or {}).get("code"),
                "verification_resolution": d.get("verification_resolution") and {
                    k: d["verification_resolution"].get(k) for k in ("start", "amount", "confirmed")},
                "low_ltv_explanation": d.get("low_ltv_explanation"),
                "surface_fingerprints": m.surface_fingerprints, "timings": m.timings,
                "at_final": {k: (d.get("at_final") or {}).get(k) for k in _SRC1_KEYS}}
    try:
        m = _src1_model(t, contract=t.get("contract"))
    except UnsupportedData as exc:
        return {**base, "unsupported": exc.payload()}
    except ValueError as exc:
        return {**base, "error": str(exc)[:400]}
    # A qualification case may run as separate components (decision; reproducibility builds 1
    # and 2; recovery validation), each with the same model construction and seeds as the
    # whole case, merged by the analysis (`component` in the result): a heavy case then no
    # longer has to fit one 350-minute job.
    comp = t.get("component", "all")
    if comp in ("repro1", "repro2"):
        k = int(comp[-1])
        mk = _src1_model(t, seed=m.seed + 7919 * k)
        return {**base, "component": comp, "build": decide(mk), "seconds": _t.perf_counter() - t0}
    if comp == "rv":
        rv = V3.recovery_validation(m, m_direct=4000, policy=pol)
        rv_slim = {k_: ({q: w for q, w in v.items() if q != "rows"} if isinstance(v, dict) else v)
                   for k_, v in rv.items()}
        rv_slim["worst_rows"] = {lab: sorted(rv[lab]["rows"], key=lambda r: -abs(r["decision"] - r["direct_a"]))[:4]
                                 for lab in ("call", "urgent")}
        return {**base, "component": "rv", "recovery_validation": rv_slim, "seconds": _t.perf_counter() - t0}
    d0 = decide(m)
    if t["kind"] == "src1c":
        return {**base, "contract": t["contract"], "decision": d0, "seconds": _t.perf_counter() - t0}
    # F5.1: two further independent builds (fresh outer paths and fresh surface inner seeds).
    builds = [d0]
    for k in ((1, 2) if comp == "all" else ()):
        mk = _src1_model(t, seed=m.seed + 7919 * k)
        builds.append(decide(mk))
    ltvs = [b["final_ltv"] for b in builds]
    cri = [b["cri_ltv"] for b in builds]
    # F5.1 (v0.4.0): reproducibility of the INDEPENDENT CRI amount (no ceiling in the search) and
    # of the approved amount; a ceiling-bound approved amount no longer hides CRI variation.
    at_ceiling = all(str(b.get("binding_rule") or "").startswith("institutional maximum") for b in builds)
    repro = {"final_ltvs": ltvs, "cri_ltvs": cri, "range_pp": 100 * (max(ltvs) - min(ltvs)),
             "cri_range_pp": 100 * (max(cri) - min(cri)), "all_at_ceiling": at_ceiling,
             "statuses": [b["decision_status"] for b in builds],
             "passes": bool(max(ltvs) - min(ltvs) <= 0.05 and max(cri) - min(cri) <= 0.05
                            and all(str(b["decision_status"]).startswith("CONFIRMED") for b in builds))}
    if comp != "all":
        repro = None          # from the merged components (decision + repro1 + repro2), not one build
    # F2.1/F2.2: accuracy of the recoverable value used for decisions.
    rv_slim: dict[str, Any] | None = None
    if comp == "all":
        rv = V3.recovery_validation(m, m_direct=4000, policy=pol)
        rv_slim = {k: ({q: w for q, w in v.items() if q != "rows"} if isinstance(v, dict) else v)
                   for k, v in rv.items()}
        rv_slim["worst_rows"] = {lab: sorted(rv[lab]["rows"], key=lambda r: -abs(r["decision"] - r["direct_a"]))[:4]
                                 for lab in ("call", "urgent")}
    # F4.1: stress at the same exposure (the recommended amount of build 1).
    b = d0["final_amount"]
    stress: dict[str, Any] = {}
    if b > 0:
        nc = LC.Borrower(p_cure_full=0.0, p_cure_partial=0.0, label="no cure")
        ncr = LC.Borrower(p_cure_full=0.0, p_cure_partial=0.0, p_repay_maturity=0.0, p_refinance_maturity=0.0,
                          p_paydown_refinance=0.0, label="no cure, no repayment or refinancing at maturity")
        for name, bor in (("no_cure", nc), ("no_cure_no_repay_no_refi", ncr)):
            e = V3.evaluate(m, b, bor, pol, econ)
            stress[name] = {k: e.get(k) for k in _SRC1_KEYS} | {"constraints": ap.check(e)}
        c2 = {"liquidation_delay_sessions": m.contract.liquidation_delay_sessions + 2}
        lp2 = _replace(lp, max_participation_rate=0.5 * lp.max_participation_rate)
        try:
            mx = _src1_model(t, seed=m.seed, contract=c2, lp=lp2)
            e = V3.evaluate(mx, b, LC.Borrower(), pol, econ)
            stress["execution_restricted"] = {k: e.get(k) for k in _SRC1_KEYS} | {
                "constraints": ap.check(e), "participation": lp2.max_participation_rate,
                "liquidation_delay_sessions": c2["liquidation_delay_sessions"]}
        except Exception as exc:  # noqa: BLE001 - reported
            stress["execution_restricted"] = {"error": str(exc)[:300]}
    # F1.2/F1.3: scheduler counterfactual (the GTCO adverse path) on identical paths.
    sched = None
    lab = t["labels"]
    if lab["position"] == "GTCO" and float(lab["position_value"]) == 100e6 and lab["date"] == "2026-11-25":
        sched = {}
        for share in (max(d0["final_ltv"], 0.01), 0.25):
            amt = share * m.value
            row = {}
            for legacy in (False, True):
                pl = _replace(pol, legacy_v031_scheduler=legacy)
                r = V3.run(m, amt, LC.Borrower(), pl, econ, trace_paths=[829] if m.paths > 829 else [])
                key = "v0.3.1_scheduler" if legacy else "v0.3.2"
                row[key] = {"path_829": ({"loss": float(r.loss[829]), "sold_net": float(r.sold_net[829]),
                                          "lost_sessions": int(r.details["lost_executable_sessions"][829])}
                                         if m.paths > 829 else None),
                            "path_829_note": "current-engine paths; the original v0.3.1 path 829 is reproduced by "
                                             "research/methodology_lab/attr829.py on the original code",
                            "lost_sessions_all_paths": int(r.details["lost_executable_sessions"].sum()),
                            "paths_with_lost_sessions": int((r.details["lost_executable_sessions"] > 0).sum()),
                            "expected_loss_lifetime": r.summary()["expected_loss_lifetime"]}
            sched[f"ltv_{share:.4f}"] = row
    lost = (d0["at_final"] or {}).get("executable_sessions_lost_to_replanning")
    return {**base, "component": comp, "decision": d0, "reproducibility": repro, "builds": builds[1:],
            "recovery_validation": rv_slim,
            "stress_at_recommended": stress, "scheduler_counterfactual": sched,
            "lost_executable_sessions_at_final": lost, "seconds": _t.perf_counter() - t0}


def rc2adm_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """Admissible comparison (gate #69): the commercial matrix on observed data only, every
    method on the same eligible cohort; ineligible dates are excluded and counted."""
    out = []
    for t in rc2matrix_tasks(market, bars_by_symbol):
        if t["labels"]["volume"] not in ("observed_only", "observed"):
            continue
        out.append(dict(t, kind="rc2adm", group=t["group"].replace("rc2matrix|", "rc2adm|")))
    return out


def run_rc2adm(t: dict[str, Any]) -> dict[str, Any]:
    from app.rc2.assess import LenderPolicy, Position, assess
    from app.rc2.contract import ContractTerms
    from app.rc2.eligibility import check_instrument
    market = t["labels"]["market"]
    base = {"origination": t["origination"].isoformat(), "group": t["group"], "labels": t["labels"],
            "seed": t["seed"]}
    el = [check_instrument(h.asset_id, market, t["bars_rc2"].get(data_key(h), []), t["origination"], h.currency,
                           t["ccy"]).as_dict() for h in t["holdings"]]
    if not all(e["eligible"] for e in el):
        return {**base, "excluded": [{"instrument": e["instrument"], "reasons": [r["code"] for r in e["reasons"]]}
                                     for e in el if not e["eligible"]]}
    pos1 = Position(t["holdings"], t["bars"], t["prices"], t["origination"], t["priors"], t["ccy"])
    pos2 = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    c = ContractTerms(annual_rate=t["rate"])
    res = []
    for method, pos in (("rc1", pos1), ("fixed_regT_50", pos2), ("rc2", pos2)):
        try:
            res.append(_slim(assess(pos, method, c, LenderPolicy(), n_paths=CFG.n_paths, seed=t["seed"]), False))
        except Exception as exc:  # noqa: BLE001 - counted: a failed method breaks the pair
            res.append({"method": method, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    # The successor engine (v0.4.0) on the same eligible case: independent CRI LTV, institutional
    # maximum and approved LTV reported separately (directive §6: historical comparisons).
    try:
        from app.rc2.v3 import engine as V3
        from app.rc2.v3 import lifecycle as LC
        m = V3.build(pos2, c, LenderPolicy(), paths=V31_PATHS, seed=t["seed"], cash=t.get("cash", 0.0),
                     liquidity=t.get("liquidity"), mode="admissible", surface_paths=V31_SURFACE_PATHS)
        d = V3.decision(m, V3.Appetite(), LC.Borrower(), LC.Policy(),
                        LC.Economics(funding_rate=0.20 if t["ccy"] == "NGN" else 0.05), LenderPolicy(),
                        requested_amount=0.5 * m.mv, with_frontier=False, with_compare=False, with_comparators=False)
        res.append({"method": "rc2_v050", "risk_supported_ltv": d["cri_ltv"], "approved_ltv": d["approved_ltv"],
                    "institutional_ceiling_ltv": d["institutional_maximum_ltv"], "decision_status": d["decision_status"],
                    "assessment_outcome": d.get("assessment_outcome"), "binding": d["binding"],
                    "cri_capacity_verification": (d.get("cri_capacity_verification") or {}).get("confirmed"),
                    "cri_capacity_verified_ltv": d.get("cri_capacity_verified_ltv"),
                    "collateral_market_value": d["collateral_value"],
                    "low_ltv_explanation": d.get("low_ltv_explanation"),
                    "at_approved": {k: (d.get("at_final") or {}).get(k) for k in _FIN_KEYS}})
    except Exception as exc:  # noqa: BLE001 - counted: a failed method breaks the pair
        res.append({"method": "rc2_v050", "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    completed = [r.get("error") is None and r.get("risk_supported_ltv") is not None for r in res]
    # F01: numerical completion is not financial confirmation. A pair counts as a successful
    # comparison only when every method completed AND the successor's decision is confirmed by
    # independent paths; unconfirmed decisions stay in the denominator accounting as such.
    confirmed = bool(completed[-1] and str(res[-1].get("decision_status", "")).startswith("CONFIRMED"))
    return {**base, "eligibility": "eligible", "results": res, "numerically_completed": all(completed),
            "financially_confirmed": confirmed, "paired_success": all(completed) and confirmed,
            "method_success": dict(zip(["rc1", "fixed_regT_50", "rc2_v02_legacy", "rc2_v050"], completed, strict=True))}


def _attribution(t: dict[str, Any], factory: Any) -> list[dict[str, Any]]:
    """Step-by-step attribution of the change from v0.3 to v0.3.1 on identical data and
    common random paths: each step adds one correction and reports the capacity at the
    provisional 10 bp lifetime EL appetite (and, at the last step, with the five-session
    first-call limit). Step A reproduces the v0.3 defects (labelled; attribution only)."""
    from app.markets.profiles import profile_for_exchange
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    market = t["market"]
    static = profile_for_exchange(EXCH[market]).settlement_days
    el_only = V3.Appetite(p_first_call_5_sessions=None)
    legacy = LC.Policy(monitoring="cri_fixed_grace", legacy_v03_restoration=True)
    fixed = LC.Policy(monitoring="cri_fixed_grace")
    steps = [(("A: v0.3 (external-cure sale target, no verification; zero volume at limits; static settlement; "
               "fixed grace)"), legacy, {"limit_volume": "zero"}, static, el_only),
             ("B: + unified-planner restoration on the residual, verified", fixed, {"limit_volume": "zero"}, static,
              el_only),
             ("C: + empirical limit-down volume, upper limits unrestricted", fixed, {}, static, el_only),
             ("D: + point-in-time settlement", fixed, {}, None, el_only),
             ("E: + approved five-stage CRI policy (dynamic waiting, escalation-clear restoration)", LC.Policy(), {},
              None, el_only),
             ("F: + five-session first-formal-call limit 5% (v0.3.1 decision)", LC.Policy(), {}, None, V3.Appetite())]
    rows = []
    for label, pol, proc, settle, ap in steps:
        pos, c, lp = factory(t["date"], t["size"])
        try:
            m = V3.build(pos, c, lp, paths=V31_PATHS, process=proc, policy=pol, settlement_override=settle,
                         surface_paths=V31_SURFACE_PATHS)
        except Exception as exc:  # noqa: BLE001 - reported per step
            rows.append({"step": label, "error": str(exc)[:200]})
            continue
        econ = LC.Economics(funding_rate=0.20 if market == "NGX" else 0.05)
        r = V3.search(m, ap, LC.Borrower(), pol, econ)
        at = V3.evaluate(m, r.final, LC.Borrower(), pol, econ) if r.final > 0 else {}
        probe = V3.evaluate(m, 0.3 * m.value, LC.Borrower(), pol, econ)
        rows.append({"step": label, "settlement_days": m.settle, "final_ltv": r.final / m.value,
                     "verified": r.verified["all_satisfied"],
                     "at_final": {k: at.get(k) for k in ("expected_loss_lifetime", "p_first_call_5_sessions",
                                                         "p_margin_call", "p_sale", "p_full_recovery",
                                                         "p_restoration_failed", "loss_share_by_cause")},
                     "at_30pct": {k: probe.get(k) for k in ("expected_loss_lifetime", "p_margin_call", "p_sale",
                                                            "p_full_recovery", "p_restoration_failed", "mean_calls",
                                                            "loss_share_by_cause")}})
    return rows


def procdiag_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    syms = [s for s in PROC_SYMBOLS[market] if bars_by_symbol.get(s)]
    all_syms = sorted({s for p in PORTFOLIOS[market].values() for s in p} | set(syms))
    all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in all_syms if bars_by_symbol.get(s)}
    out = []
    for s in syms:
        full = _full_rc2_bars(market, bars_by_symbol, s)
        dts = [b["bar_date"] for b in full if b["bar_date"] <= LOCK_DATE - timedelta(days=1)]
        step = 21 if market == "NGX" else 63
        first = date(2025, 9, 1) if market == "NGX" else date(2019, 1, 1)
        cand = [d for d in dts[::step] if d >= first]
        out.append({"kind": "procdiag", "symbol": s, "market": market, "full": full, "dates": cand,
                    "priors": {d.isoformat(): priors_at(market, all_market, d) for d in cand},
                    "group": f"procdiag|{s}", "labels": {"market": market, "symbol": s}})
    attrib = {"NGX": (("DANGCEM", 100e6, date(2026, 7, 7)), ("DANGCEM", 100e6, date(2026, 11, 25)),
                      ("GTCO", 100e6, date(2026, 7, 7)), ("UBA", 2e9, date(2026, 7, 7))),
              "US": (("AAPL", 25e6, date(2026, 7, 7)), ("TSLA", 25e6, date(2026, 7, 7)))}[market]
    for s, size, d in attrib:
        if bars_by_symbol.get(s):
            out.append({"kind": "attrib", "symbol": s, "market": market, "size": size,
                        "full": _full_rc2_bars(market, bars_by_symbol, s), "date": d,
                        "priors": priors_at(market, all_market, d),
                        "group": f"attrib|{s}|{size:g}|{d}", "labels": {"market": market, "symbol": s, "size": size,
                                                                       "date": d.isoformat()}})
    for s in ("DANGCEM", "GTCO") if market == "NGX" else ("TSLA",):
        if bars_by_symbol.get(s):
            out.append({"kind": "procvar", "symbol": s, "market": market,
                        "full": _full_rc2_bars(market, bars_by_symbol, s), "date": date(2026, 11, 25),
                        "priors": priors_at(market, all_market, date(2026, 11, 25)),
                        "group": f"procvar|{s}", "labels": {"market": market, "symbol": s}})
    return out


def run_procdiag(t: dict[str, Any]) -> dict[str, Any]:
    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import diagnostics as D
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    market, sym = t["market"], t["symbol"]
    h = Holding(sym, AssetType.ETF if sym in US_ETF else AssetType.LISTED_EQUITY, 1.0, CCY[market], EXCH[market])
    key = data_key(h)

    def factory(d: date, value: float = 100e6 if market == "NGX" else 25e6) -> Any:
        bars = [b for b in t["full"] if b["bar_date"] <= d]
        px = float(bars[-1]["close"])
        hh = Holding(sym, h.asset_type, value / px, CCY[market], EXCH[market])
        pri = t["priors"][d.isoformat()] if isinstance(t["priors"], dict) and d.isoformat() in t["priors"] \
            else t["priors"]
        return (Position([hh], {key: bars}, {sym: px}, d, pri, CCY[market]), ContractTerms(annual_rate=RATE[market]),
                LenderPolicy())
    base = {"group": t["group"], "labels": t["labels"]}
    if t["kind"] == "attrib":
        return {**base, "attribution": _attribution(t, factory)}
    if t["kind"] == "procdiag":
        return {**base, "calibration": D.calibrate(lambda d: factory(d), sym, t["full"], t["dates"], h=63, paths=500)}
    # Decision sensitivity to each process variant, common randomness (same seed, same data).
    rows = {}
    for name, proc in D.VARIANTS.items():
        pos, c, lp = factory(t["date"])
        try:
            m = V3.build(pos, c, lp, paths=1500, process=proc)
        except Exception as exc:  # noqa: BLE001 - reported per variant
            rows[name] = {"error": str(exc)[:200]}
            continue
        econ = LC.Economics(funding_rate=0.20 if market == "NGX" else 0.05)
        r = V3.search(m, V3.Appetite(), LC.Borrower(), LC.Policy(), econ)
        at = V3.evaluate(m, r.final, LC.Borrower(), LC.Policy(), econ) if r.final > 0 else {}
        el_only = V3.search(m, V3.Appetite(p_first_call_5_sessions=None), LC.Borrower(), LC.Policy(), econ)
        rows[name] = {"final_ltv": r.final / m.value, "final_ltv_el_only": el_only.final / m.value,
                      "verified": r.verified["all_satisfied"], "sigma_daily_used": m.evidence[sym]["return_model"][
                          "sigma_daily_used"], "process": m.sc.meta,
                      **{k: at.get(k) for k in ("expected_loss_lifetime", "p_first_call_5_sessions", "p_margin_call",
                                                "loss_share_by_cause")}}
    return {**base, "date": t["date"].isoformat(), "variants": rows}


# Attribution of the stacked conservatism layers (5 Dec): one AIRTELAFRI loan as of 2026-07-07
# (CRI LTV 3.6% at ₦5m, 0.5% at ₦2bn; about 69% / 25% as of 2026-11-25), each layer removed
# alone and cumulatively, on identical data and common random paths. Diagnostic only.
LAYERS: tuple[tuple[str, dict[str, Any], dict[str, Any]], ...] = (
    ("central_volatility (no +1 posterior sd)", {"uncertainty_z": 0.0}, {}),
    ("no_longrun_floor (EWMA, not max with 252-session vol)", {"longrun_vol_floor": False}, {}),
    ("no_variance_ratio_multiplier", {"variance_ratio_correction": False}, {}),
    ("no_suspensions_inferred_from_missing_data", {"suspension_inference": False}, {}),
    ("no_limit_carry", {}, {"carry": False}),
    ("centered_returns", {}, {"z_mode": "centered"}),
    ("limit_down_volume_unrestricted (bounding only)", {}, {"limit_volume": "unrestricted"}),
)
LAYER_CASES = {"NGX": (("AIRTELAFRI", 5e6, date(2026, 7, 7), True), ("AIRTELAFRI", 2e9, date(2026, 7, 7), False)),
               "US": ()}


def layers_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    syms = {c[0] for c in LAYER_CASES[market]}
    all_syms = sorted({s for p in PORTFOLIOS[market].values() for s in p} | syms)
    all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in all_syms if bars_by_symbol.get(s)}
    out = []
    for s, size, d, singles in LAYER_CASES[market]:
        if not bars_by_symbol.get(s):
            continue
        specs = [("base", ())]
        if singles:
            specs += [(f"only:{LAYERS[k][0]}", (k,)) for k in range(len(LAYERS))]
        specs += [(f"cumulative:{k + 1}", tuple(range(k + 1))) for k in range(1, len(LAYERS))]
        common = {"kind": "layers", "symbol": s, "market": market, "size": size, "date": d,
                  "full": _full_rc2_bars(market, bars_by_symbol, s), "priors": priors_at(market, all_market, d)}
        for name, ks in specs:
            out.append({**common, "variant": name, "layers": ks, "group": f"layers|{s}|{size:g}|{d}|{name}",
                        "labels": {"market": market, "symbol": s, "size": size, "date": d.isoformat(),
                                   "variant": name, "removed": [LAYERS[k][0] for k in ks]}})
    return out


# Loan term and rate (5 Dec): the qualification cases were all 365-day loans with a one-session
# cure. AIRTELAFRI ₦5m under the stacked and the central volatility methods, 5-session cure.
TENORS = (30, 90, 180, 365)
TENOR_VARIANTS = (("central", 0.25), ("stacked", 1.0))
TENOR_CASES = {"NGX": (("AIRTELAFRI", 5e6, date(2026, 7, 7), TENORS), ("AIRTELAFRI", 5e6, date(2026, 11, 25), TENORS),
                       ("AIRTELAFRI", 2e9, date(2026, 7, 7), (30, 365)), ("DANGCEM", 5e6, date(2026, 7, 7), (30, 365)),
                       ("GTCO", 5e6, date(2026, 7, 7), (30, 365))), "US": (), "CRYPTO": ()}
# Calibration of the volatility methods against what happened (5 Dec): for each instrument and
# date, the simulated distribution of the h-session return and of the lowest price within h
# sessions, against the realised outcome (outcomes before the lock date only).
VOLCAL_SYMBOLS = {"NGX": PROC_SYMBOLS["NGX"] + ("AIRTELAFRI", "SEPLAT"), "US": PROC_SYMBOLS["US"] + ("NVDA", "JPM"),
                  "CRYPTO": ("BTC", "ETH", "SOL", "XRP", "DOGE", "LTC")}
VOLCAL_H = (5, 10, 21)
VOLCAL_PATHS = 2000
VOLCAL_METHODS = ("stacked", "central|carry0.33", "central|carry0.25")


def market_universe(market: str) -> list[str]:
    only = [x.strip().upper() for x in os.environ.get("CRI_METHOD_SYMBOLS", "").split(",") if x.strip()]
    if only and market == "CRYPTO":
        return only                      # e.g. a new instrument's own validation (stablecoins, 9 Dec 2026)
    if market == "CRYPTO":
        from app.historical_data.alpaca_crypto import UNIVERSE
        return list(UNIVERSE)
    from research.methodology_lab.real_data import NGX as NGX_ALL
    from research.methodology_lab.real_data import US as US_ALL
    return list(NGX_ALL if market == "NGX" else US_ALL)


def _asset_type(market: str, sym: str) -> AssetType:
    if market == "CRYPTO":
        return AssetType.CRYPTO
    return AssetType.ETF if sym in US_ETF else AssetType.LISTED_EQUITY


def method_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    kinds = [k for k in os.environ.get("CRI_METHOD_TASKS", "layers").split(",") if k]
    out: list[dict[str, Any]] = []
    if "layers" in kinds:
        out += layers_tasks(market, bars_by_symbol)
    if "tenor" in kinds or "volcal" in kinds:
        syms = {c[0] for c in TENOR_CASES[market]} | set(VOLCAL_SYMBOLS[market])
        all_syms = sorted({s for p in PORTFOLIOS[market].values() for s in p} | syms)
        all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in all_syms
                      if bars_by_symbol.get(s)}
    if "tenor" in kinds:
        for s, size, d, tenors in TENOR_CASES[market]:
            if not bars_by_symbol.get(s):
                continue
            full = _full_rc2_bars(market, bars_by_symbol, s)
            pri = priors_at(market, all_market, d)
            for method, kf in TENOR_VARIANTS:
                for ten in tenors:
                    name = f"{method}|carry{kf}|{ten}d"
                    out.append({"kind": "layers", "symbol": s, "market": market, "size": size, "date": d,
                                "full": full, "priors": pri, "method": method, "carry_fraction": kf,
                                "contract": {"tenor_days": ten, "margin_call_grace_sessions": 5},
                                "group": f"tenor|{s}|{size:g}|{d}|{name}",
                                "labels": {"market": market, "symbol": s, "size": size, "date": d.isoformat(),
                                           "method": method, "carry_fraction": kf, "tenor_days": ten,
                                           "cure_sessions": 5}})
    if "recovery_bt" in kinds:
        from research.methodology_lab.real_data import NGX as NGX_ALL
        uni = [x for x in market_universe(market) if bars_by_symbol.get(x)]
        all_r = {x: to_bar_dicts(market, x, bars_by_symbol[x], None, 1.0) for x in
                 sorted(set(uni) | {s for p in PORTFOLIOS[market].values() for s in p}) if bars_by_symbol.get(x)}
        cases = {x: {x: 1.0} for x in uni}
        cases.update({k: dict(v) for k, v in PORTFOLIOS[market].items()})
        for name, w in cases.items():
            if not all(bars_by_symbol.get(x) for x in w):
                continue
            fulls = {x: [b for b in _full_rc2_bars(market, bars_by_symbol, x) if b["bar_date"] < LOCK_DATE] for x in w}
            dts = sorted(set.intersection(*[{b["bar_date"] for b in v} for v in fulls.values()]))
            step = 5 if market == "NGX" else 10
            cand = [dts[k] for k in range(300, len(dts) - RECOVERY_BT_WALK - 70, step)]
            pri = {d.isoformat(): priors_at(market, all_r, d) for d in cand}
            out.append({"kind": "recovery_bt", "market": market, "weights": w, "fulls": fulls, "dates": cand,
                        "priors": pri, "group": f"recovery_bt|{name}", "labels": {"market": market, "case": name}})
    if "compare" in kinds or "backtest" in kinds:
        from research.methodology_lab.real_data import NGX as NGX_ALL
        uni = [x for x in market_universe(market) if bars_by_symbol.get(x)]
        all_c = {x: to_bar_dicts(market, x, bars_by_symbol[x], None, 1.0) for x in
                 sorted(set(uni) | {s for p in PORTFOLIOS[market].values() for s in p}) if bars_by_symbol.get(x)}
        for x in uni:
            full = [b for b in _full_rc2_bars(market, bars_by_symbol, x) if b["bar_date"] < LOCK_DATE]
            if "compare" in kinds:
                for d in COMPARE_DATES:
                    out.append({"kind": "compare", "symbol": x, "market": market, "size": COMPARE_SIZE[market],
                                "date": d, "full": full, "priors": priors_at(market, all_c, d), "method": "central",
                                "carry_fraction": 0.25, "contract": {"tenor_days": 30, "margin_call_grace_sessions": CURE},
                                "group": f"compare|{x}|{d}", "labels": {"market": market, "symbol": x, "size":
                                                                       COMPARE_SIZE[market], "date": d.isoformat()}})
            if "backtest" in kinds:
                dts = [b["bar_date"] for b in full]
                step = 5 if market == "NGX" else 10
                cand = [dts[k] for k in range(300, len(dts) - BACKTEST_TENOR - 130, step)]
                out.append({"kind": "backtest", "symbol": x, "market": market, "full": full, "dates": cand,
                            "priors": {d.isoformat(): priors_at(market, all_c, d) for d in cand},
                            "group": f"backtest|{x}", "labels": {"market": market, "symbol": x}})
    if "ttccal" in kinds:
        # Calibration of time-to-cash's own bad case (7 Dec): its 1-in-100 and 1-in-20 falls over
        # 1, 5 and 10 sessions against what followed, for independent and block sampling.
        for x in [y for y in market_universe(market) if bars_by_symbol.get(y)]:
            full = [b for b in _full_rc2_bars(market, bars_by_symbol, x) if b["bar_date"] < LOCK_DATE]
            dts = [b["bar_date"] for b in full]
            cand = [dts[k] for k in range(300, len(dts) - 12, 5)]
            all_x = {x: to_bar_dicts(market, x, bars_by_symbol[x], None, 1.0)}
            for j in range(0, len(cand), 80):
                cj = cand[j:j + 80]
                out.append({"kind": "ttccal", "symbol": x, "market": market, "full": full, "dates": cj,
                            "priors": {d.isoformat(): priors_at(market, all_x, d) for d in cj},
                            "group": f"ttccal|{x}|{j // 80}", "labels": {"market": market, "symbol": x}})
    if "ttcltv" in kinds:
        # 13 Dec 2026: the starting LTV and margin-call level the production time-to-cash engine
        # gives with today's bad-case calibration and with the proposed one (US and NGX), on the same
        # real dates (every 25 sessions; data before the lock date only).
        for x in [y for y in market_universe(market) if bars_by_symbol.get(y)]:
            full = [b for b in _full_rc2_bars(market, bars_by_symbol, x) if b["bar_date"] < LOCK_DATE]
            dts = [b["bar_date"] for b in full]
            cand = [dts[k] for k in range(300, len(dts), 25)]
            all_x = {x: to_bar_dicts(market, x, bars_by_symbol[x], None, 1.0)}
            out.append({"kind": "ttcltv", "symbol": x, "market": market, "full": full, "dates": cand,
                        "priors": {d.isoformat(): priors_at(market, all_x, d) for d in cand},
                        "group": f"ttcltv|{x}", "labels": {"market": market, "symbol": x}})
    if "replay" in kinds:
        # The CRI's own monitoring replayed on real history (research/methodology_lab/replay.py):
        # a loan every 10 sessions per asset, 40 loans per task.
        for x in [y for y in market_universe(market) if bars_by_symbol.get(y)]:
            dts = sorted({(b.timestamp.date() if hasattr(b.timestamp, "date") else b.timestamp)
                          for b in bars_by_symbol[x]})
            dts = [d for d in dts if d < LOCK_DATE]
            cand = [dts[k] for k in range(300, len(dts) - 45, 10)]
            for j in range(0, len(cand), 40):
                out.append({"kind": "replay", "symbol": x, "market": market, "dates": cand[j:j + 40],
                            "group": f"replay|{x}|{j // 40}", "labels": {"market": market, "symbol": x}})
    if any(k in kinds for k in ("seqreplay", "seqsim", "seqreplay2", "seqsim2")):
        # Recovery sequencing comparison (docs/research/RECOVERY_SEQUENCING_PROTOCOL.md):
        # 2-4 holding baskets drawn with a fixed seed, a loan every 20th common session; one
        # task per basket and test.
        import numpy as _np
        rng = _np.random.default_rng(20261208 + {"US": 1, "NGX": 2, "CRYPTO": 3}[market])
        uni = [y for y in market_universe(market) if bars_by_symbol.get(y)]
        sizes = SEQ_SIZES[market]
        for b in range(SEQ_BASKETS):
            k = int(rng.integers(2, 5))
            if len(uni) < k:
                break
            syms = sorted(rng.choice(uni, size=k, replace=False).tolist())
            w = rng.dirichlet(_np.full(k, 2.0))
            size = sizes[b % len(sizes)]
            sets = [{(x.timestamp.date() if hasattr(x.timestamp, "date") else x.timestamp) for x in bars_by_symbol[y]}
                    for y in syms]
            dts = sorted(d for d in set.intersection(*sets) if d < LOCK_DATE)
            cand = [dts[j] for j in range(300, len(dts) - 45, 40 if market == "CRYPTO" else 20)]
            if not cand:
                continue
            weights = {y: float(v) for y, v in zip(syms, w, strict=True)}
            for kind in ("seqreplay", "seqsim", "seqreplay2", "seqsim2"):
                if kind in kinds:
                    out.append({"kind": kind, "market": market, "weights": weights, "size": size,
                                "dates": cand if kind.startswith("seqreplay") else cand[::2],
                                "group": f"{kind}|{b}", "labels": {"market": market, "basket": b,
                                                                  "symbols": syms, "size": size}})
    if ("fxcal" in kinds or "fxreplay" in kinds) and market == "US":
        # Cross-currency, step 2a (docs/research/CROSS_CURRENCY_PROTOCOL.md): naira loans on US,
        # crypto and US+crypto collateral; one decision date every 10 US sessions from 2021.
        days = sorted({(b.timestamp.date() if hasattr(b.timestamp, "date") else b.timestamp)
                       for rows in bars_by_symbol.values() for b in rows})
        days = [d for d in days if date(2021, 1, 4) <= d <= LOCK_DATE - timedelta(days=45)][::10]
        for kind in ("fxcal", "fxreplay"):
            if kind in kinds:
                for j in range(0, len(days), 4):
                    out.append({"kind": kind, "market": "US", "dates": days[j:j + 4], "k0": j,
                                "group": f"{kind}|{j:04d}", "labels": {"market": "@NGN", "task": kind}})
    if ("mixcal" in kinds or "mixreplay" in kinds) and market == "US":
        # Multi-market collateral, step 1 (docs/research/MULTI_MARKET_PROTOCOL.md): US and crypto
        # in one USD loan; one decision date every 10 US sessions from 2021, 4 dates per task.
        days = sorted({(b.timestamp.date() if hasattr(b.timestamp, "date") else b.timestamp)
                       for rows in bars_by_symbol.values() for b in rows})
        days = [d for d in days if date(2021, 1, 4) <= d <= LOCK_DATE - timedelta(days=45)][::10]
        for kind in ("mixcal", "mixreplay"):
            if kind in kinds:
                for j in range(0, len(days), 4):
                    out.append({"kind": kind, "market": "US", "dates": days[j:j + 4], "k0": j,
                                "group": f"{kind}|{j:04d}", "labels": {"market": "US+CRYPTO", "task": kind}})
    if "predict" in kinds:
        # Predictive risk intelligence, phase 1 (docs/research/PREDICTIVE_RISK_PROTOCOL.md): one
        # task per target; NGX also tests models trained on US data alone (transfer).
        from research.methodology_lab import predictive as PR
        for tg in PR.TARGETS + ("corr_breakdown",):
            out.append({"kind": "predict", "market": market, "target": tg, "group": f"predict|{tg}",
                        "labels": {"market": market, "target": tg}})
        if market == "NGX":
            for tg in PR.TARGETS:
                out.append({"kind": "predict", "market": market, "target": tg, "transfer": "US",
                            "group": f"predict_transfer|{tg}", "labels": {"market": market, "target": tg,
                                                                          "trained_on": "US"}})
    if "limits" in kinds and market == "NGX":
        from research.methodology_lab.real_data import NGX as NGX_ALL
        syms_l = [x for x in NGX_ALL if bars_by_symbol.get(x)]
        all_l = {x: to_bar_dicts(market, x, bars_by_symbol[x], None, 1.0) for x in
                 sorted(set(syms_l) | {s for p in PORTFOLIOS[market].values() for s in p}) if bars_by_symbol.get(x)}
        fulls = {x: [b for b in _full_rc2_bars(market, bars_by_symbol, x) if b["bar_date"] < LOCK_DATE]
                 for x in syms_l}
        pooled = [r for x in syms_l for r in _ld_history(fulls[x], 0.10)["volume_ratios"]]
        pri = {d.isoformat(): priors_at(market, all_l, d) for d in LIMITS_DATES}
        for x in syms_l:
            out.append({"kind": "limits", "symbol": x, "market": market, "full": fulls[x], "priors": pri,
                        "pooled_ratios": pooled, "group": f"limits|{x}", "labels": {"market": market, "symbol": x,
                                                                                   "pooled_ld_sessions": len(pooled)}})
    if "volcal" in kinds:
        for s in VOLCAL_SYMBOLS[market]:
            if not bars_by_symbol.get(s):
                continue
            full = [b for b in _full_rc2_bars(market, bars_by_symbol, s) if b["bar_date"] < LOCK_DATE]
            dts = [b["bar_date"] for b in full]
            step = 5 if market == "NGX" else 10
            last = len(dts) - 1 - max(VOLCAL_H)
            cand = [dts[k] for k in range(250, max(250, last), step)]
            out.append({"kind": "volcal", "symbol": s, "market": market, "full": full, "dates": cand,
                        "priors": {d.isoformat(): priors_at(market, all_market, d) for d in cand},
                        "group": f"volcal|{s}", "labels": {"market": market, "symbol": s}})
    return out


def run_volcal(t: dict[str, Any]) -> dict[str, Any]:
    import time

    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    from app.rc2.v3.config import CENTRAL_METHOD, with_method
    from app.rc2.v3.scenarios import simulate
    t0 = time.perf_counter()
    market, sym = t["market"], t["symbol"]
    full = t["full"]
    idx = {b["bar_date"]: k for k, b in enumerate(full)}
    hmax = max(VOLCAL_H)
    rows = []
    for d in t["dates"]:
        k0 = idx[d]
        p0 = float(full[k0]["close"])
        fut = np.array([float(b["close"]) for b in full[k0 + 1:k0 + 1 + hmax]])
        if fut.size < hmax:
            continue
        real_ret = {h: math.log(fut[h - 1] / p0) for h in VOLCAL_H}
        real_low = {h: math.log(float(fut[:h].min()) / p0) for h in VOLCAL_H}
        bars = full[:k0 + 1]
        h_ = Holding(sym, _asset_type(market, sym), 1e6 / p0, CCY[market], EXCH[market])
        pos = Position([h_], {data_key(h_): bars}, {sym: p0}, d, t["priors"][d.isoformat()], CCY[market])
        row: dict[str, Any] = {"date": d.isoformat(), "ret": real_ret, "low": real_low, "methods": {}}
        for method in VOLCAL_METHODS:
            cfg = with_method(V3.rc_config(n_paths=10),
                                      **(CENTRAL_METHOD if method.startswith("central") else {}))
            try:
                m = V3.build(pos, ContractTerms(annual_rate=RATE[market], tenor_days=30), LenderPolicy(), paths=10,
                             cfg=cfg, build_surfaces=False)
            except Exception as exc:  # noqa: BLE001 - ineligible dates are recorded
                row["methods"][method] = {"error": str(exc)[:120]}
                continue
            kf_ = float(method.split("carry")[1]) if "carry" in method else 1.0
            sc = simulate(m.ins, VOLCAL_PATHS, hmax + 1, np.random.default_rng(1000 + d.toordinal()),
                          lam=m.surface_args["lam"], **{**m.surface_args["process"], "carry_fraction": kf_})
            lv = np.log(np.maximum(sc.level[:, 1:hmax + 1, 0], 1e-12))
            res = {"sigma_daily": m.ins[0].est.sigma_used}
            for h in VOLCAL_H:
                ret = lv[:, h - 1]
                low = lv[:, :h].min(axis=1)
                res[str(h)] = {"ret_q01": float(np.quantile(ret, 0.01)), "ret_q05": float(np.quantile(ret, 0.05)),
                               "low_q01": float(np.quantile(low, 0.01)), "low_q05": float(np.quantile(low, 0.05)),
                               "ret_pit": float((ret < real_ret[h]).mean()), "low_pit": float((low < real_low[h]).mean())}
            row["methods"][method] = res
        rows.append(row)
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": time.perf_counter() - t0}


# Limit-down behaviour (5 Dec): what NGX stocks actually did on sessions that closed at the
# lower price limit (how much traded, how often the next session closed there too, how long
# streaks lasted), against the simulation with the excess fall carried in full or in part and
# with the stock's own or the market's pooled limit-down trading. Outcomes before the lock date.
LIMIT_TOL = 0.0025
LIMITS_DATES = (date(2026, 7, 7), date(2026, 11, 25))
CARRY_FRACTIONS = (1.0, 0.5, 0.33, 0.25, 0.0)


def _ld_history(bars: list[dict[str, Any]], limit: float) -> dict[str, Any]:
    dn = math.log(1 - limit)
    pos_vol = [float(b["volume"]) for b in bars if (b.get("volume") or 0) > 0]
    med = float(np.median(pos_vol)) if pos_vol else 0.0
    flags, ratios, nxt = [], [], []
    days_: list[dict[str, Any]] = []
    prev_ld = None
    for p_, c in itertools.pairwise(bars):
        contiguous = int(np.busday_count(p_["bar_date"], c["bar_date"])) == 1
        r = math.log(max(float(c["close"]), 1e-12) / max(float(p_["close"]), 1e-12))
        ld = contiguous and r <= dn + LIMIT_TOL
        flags.append(ld if contiguous else None)
        if ld and med > 0:
            ratios.append(float(c.get("volume") or 0.0) / med)
        if ld:
            days_.append({"date": str(c["bar_date"]), "return": r, "volume": float(c.get("volume") or 0.0),
                          "prev_volume": float(p_.get("volume") or 0.0), "volume_source": c.get("volume_source"),
                          "median_volume": med})
        if prev_ld and contiguous:
            nxt.append(r)
        prev_ld = ld if contiguous else None
    obs = [f for f in flags if f is not None]
    runs, cur = [], 0
    for f in flags:
        if f:
            cur += 1
        else:
            if cur:
                runs.append(cur)
            cur = 0
    if cur:
        runs.append(cur)
    pairs = [(a_, b_) for a_, b_ in itertools.pairwise(flags) if a_ is not None and b_ is not None]
    after = [b_ for a_, b_ in pairs if a_]
    return {"sessions": len(obs), "ld_sessions": int(sum(obs)), "ld_freq": (sum(obs) / len(obs)) if obs else None,
            "p_ld_after_ld": (sum(after) / len(after)) if after else None, "ld_followed": len(after),
            "runs": runs, "volume_ratios": ratios,
            "zero_volume_share": (sum(1 for x in ratios if x <= 0) / len(ratios)) if ratios else None,
            "next_return_after_ld": nxt, "days": days_}


def _ld_sim(sc: Any, limit: float, med: float) -> dict[str, Any]:
    lv = np.log(np.maximum(sc.level[:, :, 0], 1e-12))
    r = np.diff(lv, axis=1)
    ld = r <= math.log(1 - limit) + LIMIT_TOL
    vol = sc.volume[:, 1:, 0]
    after = ld[:, 1:][ld[:, :-1]]
    best = np.zeros(ld.shape[0])
    run = np.zeros(ld.shape[0])
    for k in range(ld.shape[1]):
        run = np.where(ld[:, k], run + 1, 0)
        best = np.maximum(best, run)
    low21 = (lv[:, 1:22] - lv[:, :1]).min(axis=1) if lv.shape[1] > 21 else lv.min(axis=1)
    return {"ld_freq": float(ld.mean()), "p_ld_after_ld": float(after.mean()) if after.size else None,
            "p_path_run_ge_3": float((best >= 3).mean()), "p_path_run_ge_10": float((best >= 10).mean()),
            "zero_volume_share_on_ld": float((vol[ld] <= 0).mean()) if ld.any() else None,
            "median_volume_ratio_on_ld": float(np.median(vol[ld] / max(med, 1e-12))) if ld.any() and med > 0
            else None,
            "fall_21_sessions_q01": float(np.quantile(low21, 0.01)),
            "fall_21_sessions_q001": float(np.quantile(low21, 0.001))}


def run_limits(t: dict[str, Any]) -> dict[str, Any]:
    import time

    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    from app.rc2.v3.scenarios import simulate
    t0 = time.perf_counter()
    market, sym = t["market"], t["symbol"]
    full = t["full"]
    out: dict[str, Any] = {"group": t["group"], "labels": t["labels"],
                           "history": _ld_history(full, 0.10), "simulated": {}}
    for d in LIMITS_DATES:
        bars = [b for b in full if b["bar_date"] <= d]
        if len(bars) < 300:
            continue
        p0 = float(bars[-1]["close"])
        h_ = Holding(sym, AssetType.LISTED_EQUITY, 1e6 / p0, CCY[market], EXCH[market])
        pos = Position([h_], {data_key(h_): bars}, {sym: p0}, d, t["priors"][d.isoformat()], CCY[market])

        from app.rc2.v3.config import CENTRAL_METHOD, with_method
        cfg_l = with_method(V3.rc_config(n_paths=10),
                                    **(CENTRAL_METHOD if t.get("method", "central") == "central" else {}))
        try:
            m = V3.build(pos, ContractTerms(annual_rate=RATE[market], tenor_days=30), LenderPolicy(), paths=10,
                         build_surfaces=False, cfg=cfg_l)
        except Exception as exc:  # noqa: BLE001 - ineligible dates recorded
            out["simulated"][d.isoformat()] = {"error": str(exc)[:160]}
            continue
        ins = m.ins[0]
        lim = ins.limit or 0.10
        med = ins.vol.median_volume
        own = dict(ins.vol.limit_down or {})
        res: dict[str, Any] = {"own_limit_down_sessions": len(own.get("ratios") or []),
                               "sigma_daily": ins.est.sigma_used, "grid": {}}
        for vsrc in ("own", "market_pooled"):
            if vsrc == "market_pooled":
                ins.vol.limit_down = {**own, "ratios": list(t["pooled_ratios"])}
            for kf in CARRY_FRACTIONS:
                sc = simulate(m.ins, 2000, 253, np.random.default_rng(77 + d.toordinal()), lam=m.surface_args["lam"],
                              **{**m.surface_args["process"], "carry_fraction": kf})
                res["grid"][f"{vsrc}|carry{kf}"] = _ld_sim(sc, lim, med)
            ins.vol.limit_down = own
        out["simulated"][d.isoformat()] = res
    out["seconds"] = time.perf_counter() - t0
    return out


# Side-by-side (6 Dec): the corrected CRI engine (central volatility, a quarter of an over-limit
# fall carried, the market's record of trading on full -10% sessions) against the time-to-cash
# method (research/methodology_lab/ttc.py) on every single stock, and both against what
# happened next. Fixed-LTV baselines in the backtest. 30-day loans, 5-session cure.
COMPARE_SIZE = {"NGX": 5e6, "US": 2.5e5, "CRYPTO": 2.5e5}
COMPARE_DATES = (date(2026, 7, 7), date(2026, 11, 25))
BACKTEST_SIZES = {"NGX": (5e6, 5e8), "US": (2.5e5, 2.5e7), "CRYPTO": (2.5e4, 2.5e5, 2.5e6)}
BACKTEST_TENOR = 21
FIXED_BASELINES = ((0.50, 0.65), (0.70, 0.80))   # (starting LTV, call LTV)
# Published rules on the same real-price loans (13 Dec 2026, release item A5): the four public
# methods of docs/research/BENCHMARK_SUITE.md, each as (starting LTV, margin-call LTV).
PUBLIC_BENCHMARKS = (("regT_finra4210", 0.50, 0.75), ("tims_pm15", 0.80, 0.85),
                     ("basel_cre22_main_index", 1 - 0.15 * _SQ2, 0.85), ("basel_cre22_other_listed", 1 - 0.25 * _SQ2, 0.75))
CURE = 5


def _realised(fut: list[dict[str, Any]], shares: float, p0: float, ltv0: float, call: float, rate: float,
              cost: float, per_session_fallback: float, participation: float, tenor: int,
              spy: int = 252, cure: int | None = None) -> dict[str, Any]:
    """What would have happened: daily checks for `tenor` sessions; at a call the borrower is
    assumed not to top up (the stress case); after the cure the shares are sold at the allowed
    share of each session's reported volume (the typical session's where none is reported) at
    the close less costs, until the debt is repaid. A loss is debt not covered when the shares
    run out or the history ends (remaining shares then valued at the last close)."""
    debt0 = ltv0 * shares * p0
    cure_ = CURE if cure is None else int(cure)
    if debt0 <= 0:
        return {"called": False, "loss": 0.0}
    for k, b in enumerate(fut[:tenor]):
        debt = debt0 * (1 + rate * (k + 1) / spy)
        if debt > call * shares * float(b["close"]):
            rem, cash = shares, 0.0
            j = k + 1 + cure_
            while rem > 1e-9 and j < len(fut) and cash < debt * (1 + rate * (j - k) / spy):
                v = float(fut[j].get("volume") or 0.0) if fut[j].get("volume_source") == "observed" else per_session_fallback
                q = min(rem, participation * v)
                cash += q * float(fut[j]["close"]) * (1 - cost)
                rem -= q
                j += 1
            owed = debt * (1 + rate * (j - k) / spy)
            left = rem * float(fut[min(j, len(fut) - 1)]["close"]) * (1 - cost) if rem > 1e-9 else 0.0
            return {"called": True, "call_session": k + 1, "loss": max(0.0, owed - cash - left) / debt0,
                    "sale_sessions": j - (k + 1 + cure_), "history_ended": j >= len(fut) and rem > 1e-9,
                    "fall_to_sale_start": 1 - float(fut[min(k + 1 + cure_, len(fut) - 1)]["close"]) / float(b["close"])}
    return {"called": False, "loss": 0.0}


def _light_model(t: dict[str, Any], d: date, size: float, bars: list[dict[str, Any]], priors: Any) -> Any:

    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    from app.rc2.v3.config import CENTRAL_METHOD, with_method
    market, sym = t["market"], t["symbol"]
    p0 = float(bars[-1]["close"])
    h_ = Holding(sym, _asset_type(market, sym), size / p0, CCY[market], EXCH[market])
    pos = Position([h_], {data_key(h_): bars}, {sym: p0}, d, priors, CCY[market])
    cfg = with_method(V3.rc_config(n_paths=10), **CENTRAL_METHOD)
    return V3.build(pos, ContractTerms(annual_rate=RATE[market], tenor_days=30, margin_call_grace_sessions=CURE),
                    LenderPolicy(), paths=10, cfg=cfg, process={"carry_fraction": 0.25}, build_surfaces=False)


def run_compare(t: dict[str, Any]) -> dict[str, Any]:
    from research.methodology_lab.ttc import inputs_from_model, ttc
    cri = run_layers(t)
    d = t["date"]
    full = t["full"]
    bars = [b for b in full if b["bar_date"] <= d]
    fut = [b for b in full if b["bar_date"] > d]
    try:
        m = _light_model(t, d, t["size"], bars, t["priors"])
        i = inputs_from_model(m, RATE[t["market"]], CURE, 21)
        tt = ttc(i)
    except Exception as exc:  # noqa: BLE001 - reported
        return {**cri, "ttc_error": str(exc)[:200]}
    per = i.median_volume * (1 - i.zero_share)
    p0 = float(bars[-1]["close"])
    out = {**cri, "ttc": tt}
    if len(fut) >= BACKTEST_TENOR:
        liq = cri.get("liquidity") or {}
        if cri.get("final_ltv") is not None and liq.get("call_threshold_ltv"):
            out["cri_realised"] = _realised(fut, i.shares, p0, cri["final_ltv"], liq["call_threshold_ltv"],
                                            i.annual_rate, tt["selling_cost"], per, i.participation, BACKTEST_TENOR)
        out["ttc_realised"] = _realised(fut, i.shares, p0, tt["starting_ltv"], tt["call_ltv"], i.annual_rate,
                                        tt["selling_cost"], per, i.participation, BACKTEST_TENOR)
    return out


# Reverse stress (13 Dec 2026, release item A4, framework component 6): for a time-to-cash loan,
# the smallest price fall over the sale that leaves the lender short, under joint shocks to delay
# and volume, and how often a fall that large happened before the decision date (the stock's own
# history; data before the lock date only). Nothing is tuned on the result.
REVERSE_STRESS = (("base", 0, 1.0), ("delay_2", 2, 1.0), ("volume_half", 0, 0.5), ("volume_quarter", 0, 0.25),
                  ("delay_2_volume_quarter", 2, 0.25))


def _reverse_stress(tt: dict[str, Any], i: Any, closes: list[float]) -> dict[str, Any]:
    from research.methodology_lab.ttc import SALE_WINDOW
    out = {}
    for name, delay, vm in REVERSE_STRESS:
        per = i.participation * i.median_volume * max(0.0, 1.0 - i.zero_share) * vm
        n_sell = math.inf if per <= 0 else i.shares / per
        sellable = 1.0 if n_sell <= SALE_WINDOW else (SALE_WINDOW / n_sell if math.isfinite(n_sell) else 0.0)
        n_eff = min(n_sell, SALE_WINDOW)
        h = max(1, math.ceil(i.cure + delay + (n_eff + 1) / 2))
        interest = i.annual_rate * (i.cure + delay + math.ceil(n_eff) + i.settle) / 252
        denom = sellable * max(0.0, 1 - tt["selling_cost"])
        fall_star = 1 - tt["call_ltv"] * (1 + interest) / denom if denom > 0 else -1.0
        falls = [1 - closes[k + h] / closes[k] for k in range(len(closes) - h) if closes[k] > 0]
        out[name] = {"loss_if_fall_over": round(fall_star, 4), "sessions": h,
                     "past_frequency": round(sum(f >= fall_star for f in falls) / len(falls), 5) if falls else None}
    return out


def run_backtest(t: dict[str, Any]) -> dict[str, Any]:
    import time

    from research.methodology_lab.ttc import inputs_from_model, ttc
    t0 = time.perf_counter()
    if t["market"] == "CRYPTO":
        return run_backtest_product(t)
    full = t["full"]
    idx = {b["bar_date"]: k for k, b in enumerate(full)}
    rows = []
    for d in t["dates"]:
        k0 = idx[d]
        bars, fut = full[:k0 + 1], full[k0 + 1:]
        for size in BACKTEST_SIZES[t["market"]]:
            try:
                m = _light_model(t, d, size, bars, t["priors"][d.isoformat()])
                i = inputs_from_model(m, RATE[t["market"]], CURE, 21)
                tt = ttc(i, m=4000)
            except Exception as exc:  # noqa: BLE001 - ineligible dates recorded
                rows.append({"date": d.isoformat(), "size": size, "error": str(exc)[:120]})
                continue
            per = i.median_volume * (1 - i.zero_share)
            p0 = float(bars[-1]["close"])
            row = {"date": d.isoformat(), "size": size, "ttc_ltv": tt["starting_ltv"], "ttc_call": tt["call_ltv"],
                   "sessions_to_sell": tt["sessions_to_sell"], "bad_case_fall": tt["bad_case_fall"],
                   "ttc": _realised(fut, i.shares, p0, tt["starting_ltv"], tt["call_ltv"], i.annual_rate,
                                    tt["selling_cost"], per, i.participation, BACKTEST_TENOR)}
            for l0, lc in FIXED_BASELINES:
                row[f"fixed_{l0:.2f}"] = _realised(fut, i.shares, p0, l0, lc, i.annual_rate, tt["selling_cost"], per,
                                                   i.participation, BACKTEST_TENOR)
            for name, l0, lc in PUBLIC_BENCHMARKS:
                row[f"bench_{name}"] = {**_realised(fut, i.shares, p0, l0, lc, i.annual_rate, tt["selling_cost"], per,
                                                    i.participation, BACKTEST_TENOR), "ltv": l0}
            row["reverse_stress"] = _reverse_stress(tt, i, [float(b["close"]) for b in bars])
            rows.append(row)
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": time.perf_counter() - t0}


REPLAY_SIZE = {"US": 2.5e5, "NGX": 5e6, "CRYPTO": 2.5e5}
# Recovery sequencing comparison: total basket sizes (one where liquidity rarely binds, one where
# it does) and the number of baskets per market.
SEQ_SIZES = {"US": (5e5, 2.5e7), "NGX": (1e7, 5e8), "CRYPTO": (5e5, 2.5e7)}
SEQ_BASKETS = 24
TTCCAL_H = (1, 5, 10)


def run_ttccal(t: dict[str, Any]) -> dict[str, Any]:
    import math
    import time

    from app.rc2.v3 import ttc as T
    t0 = time.perf_counter()
    full = t["full"]
    idx = {b["bar_date"]: k for k, b in enumerate(full)}
    rows = []
    for d in t["dates"]:
        k0 = idx[d]
        bars, fut = full[:k0 + 1], full[k0 + 1:k0 + 1 + max(TTCCAL_H)]
        if len(fut) < max(TTCCAL_H):
            continue
        try:
            m = _light_model(t, d, REPLAY_SIZE[t["market"]], bars, t["priors"][d.isoformat()])
        except Exception as exc:  # noqa: BLE001 - ineligible dates recorded
            rows.append({"date": d.isoformat(), "error": str(exc)[:120]})
            continue
        p0 = float(bars[-1]["close"])
        lr = [math.log(float(b["close"]) / p0) for b in fut]
        real = {str(h): {"ret": lr[h - 1], "low": min(lr[:h])} for h in TTCCAL_H}
        row: dict[str, Any] = {"date": d.isoformat(), "real": real}
        for smp in ("iid", "feedback"):
            prep = T.prepare(m, sampling=smp)
            cum = T._paths(prep, 20000, max(TTCCAL_H), np.random.default_rng(11))[:, :, 0]
            low = np.minimum.accumulate(cum, axis=1)
            row[smp + "_pit"] = {str(h): {"ret": float(np.mean(cum[:, h - 1] <= real[str(h)]["ret"])),
                                          "low": float(np.mean(low[:, h - 1] <= real[str(h)]["low"]))}
                                 for h in TTCCAL_H}
            row[smp] = {str(h): {"ret_q01": float(np.quantile(cum[:, h - 1], 0.01)),
                                 "ret_q05": float(np.quantile(cum[:, h - 1], 0.05)),
                                 "low_q01": float(np.quantile(low[:, h - 1], 0.01)),
                                 "low_q05": float(np.quantile(low[:, h - 1], 0.05))} for h in TTCCAL_H}
        rows.append(row)
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": time.perf_counter() - t0}


PROPOSED_TAIL = {"US": {"sampling": "feedback", "level": 0.0055}, "NGX": {"sampling": "feedback", "level": 0.0052}}


def run_ttcltv(t: dict[str, Any]) -> dict[str, Any]:
    import time

    from app.rc2.v3 import ttc as T
    t0 = time.perf_counter()
    full = t["full"]
    idx = {b["bar_date"]: k for k, b in enumerate(full)}
    rows = []
    for d in t["dates"]:
        bars = full[:idx[d] + 1]
        try:
            m = _light_model(t, d, REPLAY_SIZE[t["market"]], bars, t["priors"][d.isoformat()])
        except Exception as exc:  # noqa: BLE001 - ineligible dates recorded
            rows.append({"date": d.isoformat(), "error": str(exc)[:120]})
            continue
        row: dict[str, Any] = {"date": d.isoformat(), "market_code": T._market_code(m)}
        saved = dict(T.TAIL_CALIBRATION)
        try:
            for name, cal in (("now", saved), ("proposed", {**saved, **PROPOSED_TAIL})):
                T.TAIL_CALIBRATION.clear()
                T.TAIL_CALIBRATION.update(cal)
                a = T.decide(T.prepare(m))
                row[name] = {"starting_ltv": a.get("starting_ltv"), "call_ltv": a.get("call_ltv"), "bad_case_fall": a.get("bad_case_fall")}
        finally:
            T.TAIL_CALIBRATION.clear()
            T.TAIL_CALIBRATION.update(saved)
        rows.append(row)
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": time.perf_counter() - t0}


def run_replay(t: dict[str, Any]) -> dict[str, Any]:
    import time

    from research.methodology_lab import replay as RP
    t0 = time.perf_counter()
    m = t["market"]
    intraday = None
    if m == "CRYPTO" and os.environ.get("CRI_REPLAY_INTRADAY") and t["dates"]:
        # Live monitoring inside the day (15-minute prices, Alpaca, from January 2021).
        from app.historical_data import alpaca_crypto as AC
        lo = max(min(t["dates"]), date(2021, 1, 1))
        hi = min(max(t["dates"]) + timedelta(days=40), LOCK_DATE - timedelta(days=1))
        if lo < hi:
            try:
                intraday = AC.fetch_intraday([t["symbol"]], lo, hi).get(t["symbol"].upper()) or None
            except Exception as exc:  # noqa: BLE001 - recorded; the task then runs on daily data
                intraday = None
                print(f"INTRADAY_UNAVAILABLE {t['group']} {type(exc).__name__}", flush=True)
    rows = RP.replay_symbol(m, t["symbol"], t["dates"], REPLAY_SIZE[m], os.environ.get("CRI_REPLAY_DS_DIR"),
                            spy=SPY_[m], rate=RATE[m], intraday=intraday)
    return {"group": t["group"], "labels": {**t["labels"], "intraday_observations": bool(intraday)}, "rows": rows,
            "summary": RP.summarise(rows), "seconds": time.perf_counter() - t0}


_MIX_LAB: list[Any] = []


_FX: list[dict[str, float]] = []


def run_fx(t: dict[str, Any]) -> dict[str, Any]:
    """Cross-currency (naira loans on dollar collateral): calibration or replay."""
    import time

    import app.lab.data as labdata
    from research.methodology_lab import crosscurrency as CC
    from research.methodology_lab import multimarket as MM
    t0 = time.perf_counter()
    if not _MIX_LAB:
        _MIX_LAB.append(MM.setup_lab(os.environ["CRI_REPLAY_DS_DIR"], os.environ["CRI_MIX_CRYPTO_DIR"]))
    if not _FX:
        fx = CC.fetch_fx()
        _FX.append({k: v for k, v in fx.items() if k < LOCK_DATE.isoformat()})
    us = sorted(labdata.dataset("US")["bars"])
    cr = sorted(labdata.dataset("CRYPTO")["bars"])
    rows = (CC.fxcal(t["dates"], us, cr, t["k0"], _FX[0]) if t["kind"] == "fxcal"
            else CC.fxreplay(_MIX_LAB[0], t["dates"], us, cr, t["k0"], _FX[0]))
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": round(time.perf_counter() - t0, 1),
            "fx_points": len(_FX[0]), "fx_first": min(_FX[0]) if _FX[0] else None}


def run_mix(t: dict[str, Any]) -> dict[str, Any]:
    """Multi-market collateral (US+CRYPTO): calibration or replay for a few decision dates."""
    import time

    import app.lab.data as labdata
    from research.methodology_lab import multimarket as MM
    t0 = time.perf_counter()
    if not _MIX_LAB:
        _MIX_LAB.append(MM.setup_lab(os.environ["CRI_REPLAY_DS_DIR"], os.environ["CRI_MIX_CRYPTO_DIR"]))
    lab = _MIX_LAB[0]
    us = sorted(labdata.dataset("US")["bars"])
    cr = sorted(labdata.dataset("CRYPTO")["bars"])
    rows = (MM.mixcal(t["dates"], us, cr, t["k0"]) if t["kind"] == "mixcal"
            else MM.mixreplay(lab, t["dates"], us, cr, t["k0"]))
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": round(time.perf_counter() - t0, 1)}


def run_predict(t: dict[str, Any]) -> dict[str, Any]:
    """One predictive-risk target for one market, walk-forward by year (examined data only)."""
    import time

    from app.learning.datasets import load_research_dataset
    from research.methodology_lab import predictive as PR
    t0 = time.perf_counter()

    def bars_of(ds_dir: str) -> dict[str, list[dict[str, Any]]]:
        ds = load_research_dataset(Path(ds_dir))
        return {s: [r for r in rows if r["date"] < LOCK_DATE] for s, rows in ds.bars.items()}
    bars = bars_of(os.environ["CRI_REPLAY_DS_DIR"])
    pn = PR.panel(t["market"], bars)
    rows = pn["corr"] if t["target"] == "corr_breakdown" else pn["rows"]
    train = None
    if t.get("transfer"):
        train = PR.panel("US", bars_of(os.environ["CRI_PREDICT_US_DIR"]))["rows"]
    try:
        res = PR.walk_forward(rows, t["target"], train_rows=train)
    except Exception as exc:  # noqa: BLE001 - recorded
        res = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    return {"group": t["group"], "labels": t["labels"], "instruments": pn["instruments"], "rows": len(rows),
            "result": res, "seconds": round(time.perf_counter() - t0, 1)}


def run_seq(t: dict[str, Any]) -> dict[str, Any]:
    """Recovery sequencing comparison: one basket, every date, both planners."""
    import time

    import app.lab.data as labdata
    from research.methodology_lab import replay as RP
    from research.methodology_lab import seqcompare as SQ
    t0 = time.perf_counter()
    m = t["market"]
    lab = RP._lab_with_dataset(m, os.environ.get("CRI_REPLAY_DS_DIR"))
    SQ.CHALLENGER = "v2" if t["kind"].endswith("2") else "v1"
    rows: list[dict[str, Any]] = []
    if t["kind"].startswith("seqsim"):
        for d in t["dates"]:
            try:
                rows.extend(SQ.sim_cases(lab, m, t["weights"], d, t["size"], rate=RATE[m]))
            except Exception as exc:  # noqa: BLE001 - recorded per date
                rows.append({"date": d.isoformat(), "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    else:
        bars = labdata.dataset(m)["bars"]
        closes = {s: {r["date"]: float(r["close"] or r["adj_close"]) for r in bars.get(s, [])
                      if (r["close"] or r["adj_close"])} for s in t["weights"]}
        vols = {s: {r["date"]: float(r["volume"] or 0.0) for r in bars.get(s, [])} for s in t["weights"]}
        sessions = sorted(set.intersection(*[set(c) for c in closes.values()]))
        for d in t["dates"]:
            if not all(d in c for c in closes.values()):
                continue
            for planner in ("incumbent", "challenger"):
                try:
                    rows.append(SQ.replay_basket(lab, m, t["weights"], d, sessions, closes, vols, t["size"], planner,
                                                 rate=RATE[m], spy=SPY_[m]))
                except Exception as exc:  # noqa: BLE001 - recorded per loan
                    rows.append({"date": d.isoformat(), "planner": planner,
                                 "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": time.perf_counter() - t0}


def run_backtest_product(t: dict[str, Any]) -> dict[str, Any]:
    """The product's time-to-cash (app.rc2.v3.ttc, as deployed) on real history: loans at its
    starting amount and call level, walked forward on the real prices and volumes (the borrower
    assumed not to top up), against fixed-LTV lenders. Sessions are the market's own (every
    calendar day for crypto); a month is 30 days and the term 30 days."""
    import time

    from app.rc2.v3 import ttc as T
    t0 = time.perf_counter()
    market = t["market"]
    spy = SPY_[market]
    tenor = round(30 * spy / 365)
    full = t["full"]
    idx = {b["bar_date"]: k for k, b in enumerate(full)}
    rows = []
    pol = T.TTCPolicy(paths=4000)
    for d in t["dates"]:
        k0 = idx[d]
        bars, fut = full[:k0 + 1], full[k0 + 1:]
        for size in BACKTEST_SIZES[market]:
            try:
                m = _light_model(t, d, size, bars, t["priors"][d.isoformat()])
                p = T.prepare(m)
                tt = T.decide(p, pol)
            except Exception as exc:  # noqa: BLE001 - ineligible dates recorded
                rows.append({"date": d.isoformat(), "size": size, "error": str(exc)[:120]})
                continue
            h = p.holdings[0]
            p0 = float(bars[-1]["close"])
            row = {"date": d.isoformat(), "size": size, "ttc_ltv": tt["starting_ltv"], "ttc_call": tt["call_ltv"],
                   "p_call_term_model": tt["p_call_during_term"], "sessions_to_sell": h.sessions_to_sell,
                   "bad_case_fall": tt["bad_case_fall"], "daily_vol": h.sigma_start,
                   "ttc": _realised(fut, h.shares, p0, tt["starting_ltv"], tt["call_ltv"], RATE[market], h.cost,
                                    h.per_session / max(1e-12, float(m.ins[0].participation)), m.ins[0].participation,
                                    tenor, spy)}
            for l0, lc in FIXED_BASELINES + ((0.20, 0.35),):
                row[f"fixed_{l0:.2f}"] = _realised(fut, h.shares, p0, l0, lc, RATE[market], h.cost,
                                                   h.per_session / max(1e-12, float(m.ins[0].participation)),
                                                   m.ins[0].participation, tenor, spy)
            # The same loans if the lender acts sooner after the call (0, 1 or 2 days instead of
            # 5): isolates how much of any loss comes from waiting.
            for c in (0, 1, 2):
                row[f"ttc_cure{c}"] = _realised(fut, h.shares, p0, tt["starting_ltv"], tt["call_ltv"], RATE[market],
                                                h.cost, h.per_session / max(1e-12, float(m.ins[0].participation)),
                                                m.ins[0].participation, tenor, spy, cure=c)
                row[f"fixed_0.50_cure{c}"] = _realised(fut, h.shares, p0, 0.50, 0.65, RATE[market], h.cost,
                                                       h.per_session / max(1e-12, float(m.ins[0].participation)),
                                                       m.ins[0].participation, tenor, spy, cure=c)
            rows.append(row)
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": time.perf_counter() - t0}


# Recovery on real crashes (6 Dec): loans at the time-to-cash starting amount (30-day terms,
# 5-session cure) walked forward on real prices; at the first session the obligation passes the
# call level (the borrower assumed not to cure), the old and the new recovery rules size an
# order on the data to that session and both are executed on the real subsequent prices and
# reported volumes. Old rule (approximated with time-to-cash levels): pro rata, the 1.645 sigma
# sqrt(days) price-risk buffer (2% to 50%), restore to the escalation-clear level. New rule
# (app/rc2/v3/ttc_recovery.py): chosen holdings, one session's cushion, restore to the level
# where the 5-day notice clears. Outcomes: collateral sold, proceeds, collateral kept, loss, and
# whether the restored loan was called again within 21 sessions.
RECOVERY_BT_SIZES = {"NGX": 5e6, "US": 2.5e5, "CRYPTO": 2.5e5}
RECOVERY_BT_WALK = 63


def _bt_model(t: dict[str, Any], d: date, qty: dict[str, float], fulls: dict[str, list[dict[str, Any]]],
              priors: Any) -> Any:
    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    market = t["market"]
    hs, bars, px = [], {}, {}
    for sym, q in qty.items():
        if q <= 1e-9:
            continue
        b = [x for x in fulls[sym] if x["bar_date"] <= d]
        h_ = Holding(sym, AssetType.ETF if sym in US_ETF else AssetType.LISTED_EQUITY, q, CCY[market], EXCH[market])
        hs.append(h_)
        bars[data_key(h_)] = b
        px[sym] = float(b[-1]["close"])
    pos = Position(hs, bars, px, d, priors, CCY[market])
    return V3.build(pos, ContractTerms(annual_rate=RATE[market], tenor_days=30, margin_call_grace_sessions=CURE),
                    LenderPolicy(), paths=50, build_surfaces=False)


def _old_rule(m: Any, debt: float, delays: dict[str, int]) -> np.ndarray:
    """The previous planner's sizing, with time-to-cash levels: pro rata over what sells in 10
    sessions, proceeds less the 1.645 sigma sqrt(days) buffer (2% to 50%), restored when the
    obligation is within the residual's recoverable amount at the escalation delay."""
    from app.rc2.v3 import ttc as T
    from app.rc2.v3 import ttc_recovery as TR
    p = T.prepare(m, int(delays["call_and_grace"]))
    pl = TR.Planner(p, debt, int(delays["next_observation"]))
    sig = np.array([h.sigma_start for h in p.holdings])
    cost = np.array([h.cost for h in p.holdings])

    def ok(f: float) -> bool:
        q = np.minimum(pl.cap, f * pl.shares)
        days = np.where(pl.per > 0, q / np.maximum(pl.per, 1e-12), 60.0) + p.settle
        buf = np.clip(1.645 * sig * np.sqrt(np.maximum(1.0, days)), 0.02, 0.5)
        net = float((q * pl.price * (1 - cost) * (1 - buf)).sum())
        owed = debt * (1 + p.rate * (float(days.max()) if q.sum() > 0 else 0.0) / 252) - net
        r = TR._residual(p, q)
        lvl = r.cash if not r.holdings else T.recoverable(r, [int(delays["escalation"])], pl.search)[
            int(delays["escalation"])]["recoverable"]
        return owed <= lvl + 1e-6
    if not ok(1.0):
        return pl.shares.copy()
    lo, hi = 0.0, 1.0
    for _ in range(14):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if ok(mid) else (mid, hi)
    return np.minimum(pl.cap, hi * pl.shares)


def _execute_real(fulls: dict[str, list[dict[str, Any]]], keys: list[str], syms: list[str], q: np.ndarray,
                  start: date, params: dict[str, Any], rate: float, debt: float) -> dict[str, Any]:
    """Sell ``q`` from the session after ``start`` at the allowed share of each session's
    reported volume (the typical session's where none is reported), at the close less costs."""
    rem = {s_: float(x) for s_, x in zip(syms, q, strict=True)}
    cash, days, k = 0.0, 0, 0
    fut = {s_: [b for b in fulls[s_] if b["bar_date"] > start] for s_ in syms}
    n = min(len(v) for v in fut.values()) if fut else 0
    while any(v > 1e-9 for v in rem.values()) and k < min(n, 40):
        for key, s_ in zip(keys, syms, strict=True):
            if rem[s_] <= 1e-9:
                continue
            b = fut[s_][k]
            pr = params[key]
            vol = float(b.get("volume") or 0.0) if b.get("volume_source") == "observed" else pr["typical"]
            fill = min(rem[s_], pr["participation"] * vol)
            cash += fill * float(b["close"]) * (1 - pr["selling_cost"])
            rem[s_] -= fill
        k += 1
    days = k
    return {"proceeds": cash, "sessions": days, "unsold": rem, "debt_after": debt * (1 + rate * days / 252) - cash}


def run_recovery_bt(t: dict[str, Any]) -> dict[str, Any]:
    import time

    from app.rc2.v3 import lifecycle as LC
    from app.rc2.v3 import ttc as T
    from app.rc2.v3 import ttc_recovery as TR
    t0 = time.perf_counter()
    market, fulls, weights = t["market"], t["fulls"], t["weights"]
    syms = sorted(weights)
    common = sorted(set.intersection(*[{b["bar_date"] for b in fulls[s_]} for s_ in syms]))
    rows = []
    for d in t["dates"]:
        try:
            px0 = {s_: float([b for b in fulls[s_] if b["bar_date"] <= d][-1]["close"]) for s_ in syms}
            qty = {s_: RECOVERY_BT_SIZES[market] * w / px0[s_] for s_, w in weights.items()}
            m0 = _bt_model(t, d, qty, fulls, t["priors"][d.isoformat()])
            a = T.assess(m0, action_delay=CURE + 1)
        except Exception as exc:  # noqa: BLE001 - ineligible dates recorded
            rows.append({"date": d.isoformat(), "error": str(exc)[:120]})
            continue
        debt0, call_ltv = a["starting_amount"], a["call_ltv"]
        walk = [x for x in common if x > d][:RECOVERY_BT_WALK]
        event = None
        for k, x in enumerate(walk):
            val = sum(qty[s_] * float(next(b for b in fulls[s_] if b["bar_date"] == x)["close"]) for s_ in syms)
            debt = debt0 * (1 + RATE[market] * (k + 1) / 252)
            if debt > call_ltv * val:
                event = (x, debt)
                break
        row: dict[str, Any] = {"date": d.isoformat(), "starting_ltv": a["starting_ltv"], "called": event is not None}
        if event is None:
            rows.append(row)
            continue
        de, debt_e = event
        try:
            me = _bt_model(t, de, qty, fulls, t["priors"].get(de.isoformat()) or t["priors"][d.isoformat()])
        except Exception as exc:  # noqa: BLE001
            rows.append({**row, "error": str(exc)[:120]})
            continue
        delays = LC.Policy().delays(me.contract)
        keys = [i.key for i in me.ins]
        ksym = {i.key: i.key.split(":")[1] for i in me.ins}
        pe = T.prepare(me, CURE + 1)
        params = {h.key: {"participation": float(me.ins[j].participation), "selling_cost": h.cost,
                          "typical": float(me.ins[j].vol.median_volume)} for j, h in enumerate(pe.holdings)}
        val_e = sum(h.value for h in pe.holdings)
        variants = {}
        plans = {}
        for name, target in (("new", "notice"), ("new_1in10", "notice_1in10"), ("new_escalation", "escalation")):
            pl_ = TR.plan(me, debt_e, delays, "restore", target=target)
            plans[name] = pl_
            variants[name] = (np.array([pl_["order_quantity"].get(k_, 0.0) for k_ in keys])
                              if pl_.get("order_needed") else np.zeros(len(keys)))
        variants["old"] = _old_rule(me, debt_e, delays)
        out = {}
        for name, q in variants.items():
            ex = _execute_real(fulls, keys, [ksym[k_] for k_ in keys], q, de, params, RATE[market], debt_e)
            left = {ksym[k_]: me.qty[j] - q[j] + ex["unsold"][ksym[k_]] for j, k_ in enumerate(keys)}
            # Called again within 21 sessions after the sale, at the same call LTV.
            later = [x for x in common if x > de][ex["sessions"]:ex["sessions"] + 21]
            recall = False
            for k, x in enumerate(later):
                v = sum(left[s_] * float(next(b for b in fulls[s_] if b["bar_date"] == x)["close"]) for s_ in left)
                if ex["debt_after"] * (1 + RATE[market] * (k + 1) / 252) > call_ltv * v:
                    recall = True
                    break
            end_v = sum(left[s_] * float(next(b for b in fulls[s_] if b["bar_date"] == (later[-1] if later else de))[
                "close"]) for s_ in left)
            out[name] = {"market_value_sold": float((q * np.array([h.value / h.shares for h in pe.holdings])).sum()),
                         "share_of_collateral_sold": float((q * np.array([h.value / h.shares for h in pe.holdings])
                                                            ).sum()) / max(val_e, 1e-12),
                         "proceeds": ex["proceeds"], "debt_after": ex["debt_after"],
                         "called_again_21": recall, "loss": max(0.0, ex["debt_after"] - end_v) / max(debt_e, 1e-12),
                         "strategy": plans[name].get("strategy") if name in plans else "pro rata"}
        rows.append({**row, "event_date": de.isoformat(), "debt_at_event": debt_e, "collateral_at_event": val_e,
                     **out})
    return {"group": t["group"], "labels": t["labels"], "rows": rows, "seconds": time.perf_counter() - t0}


def run_method(t: dict[str, Any]) -> dict[str, Any]:
    if t["kind"] == "recovery_bt":
        return run_recovery_bt(t)
    if t["kind"] == "compare":
        return run_compare(t)
    if t["kind"] == "replay":
        return run_replay(t)
    if t["kind"] in ("seqreplay", "seqsim", "seqreplay2", "seqsim2"):
        return run_seq(t)
    if t["kind"] == "predict":
        return run_predict(t)
    if t["kind"] in ("mixcal", "mixreplay"):
        return run_mix(t)
    if t["kind"] in ("fxcal", "fxreplay"):
        return run_fx(t)
    if t["kind"] == "ttccal":
        return run_ttccal(t)
    if t["kind"] == "ttcltv":
        return run_ttcltv(t)
    if t["kind"] == "backtest":
        return run_backtest(t)
    if t["kind"] == "limits":
        return run_limits(t)
    return run_volcal(t) if t["kind"] == "volcal" else run_layers(t)


def run_layers(t: dict[str, Any]) -> dict[str, Any]:
    import time

    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    t0 = time.perf_counter()
    market, sym = t["market"], t["symbol"]
    bars = [b for b in t["full"] if b["bar_date"] <= t["date"]]
    px = float(bars[-1]["close"])
    h = Holding(sym, AssetType.LISTED_EQUITY, t["size"] / px, CCY[market], EXCH[market])
    pos = Position([h], {data_key(h): bars}, {sym: px}, t["date"], t["priors"], CCY[market])
    from app.rc2.v3.config import CENTRAL_METHOD, with_method
    cfg_kw: dict[str, Any] = dict(CENTRAL_METHOD) if t.get("method") == "central" else {}
    proc: dict[str, Any] = {}
    for k in t.get("layers", ()):
        cfg_kw.update(LAYERS[k][1])
        proc.update(LAYERS[k][2])
    if t.get("carry_fraction") is not None:
        proc["carry_fraction"] = float(t["carry_fraction"])
    cfg = with_method(V3.rc_config(n_paths=V31_PATHS), **cfg_kw)
    base = {"group": t["group"], "labels": t["labels"]}
    try:
        m = V3.build(pos, ContractTerms(annual_rate=RATE[market], **t.get("contract", {})), LenderPolicy(),
                     paths=V31_PATHS, cfg=cfg,
                     process=proc or None, surface_paths=V31_SURFACE_PATHS)
    except Exception as exc:  # noqa: BLE001 - reported per variant
        return {**base, "error": str(exc)[:300]}
    econ = LC.Economics(funding_rate=0.20 if market == "NGX" else 0.05)
    r = V3.search(m, V3.Appetite(), LC.Borrower(), LC.Policy(), econ)
    keys = ("expected_loss_lifetime", "expected_loss_se", "p_loss", "loss_es", "p_margin_call",
            "p_first_call_5_sessions", "p_sale", "loss_share_by_cause")
    at = {}
    for lv in (r.final / m.value, 0.30, 0.50, 0.65):
        if lv > 0:
            ev = V3.evaluate(m, lv * m.value, LC.Borrower(), LC.Policy(), econ)
            at[f"{lv:.4f}"] = {k: ev.get(k) for k in keys}
    ins = m.ins[0]
    est = ins.est
    vmod = getattr(ins, "vol", None)
    liq: dict[str, Any] = {}
    try:
        mon = V3.monitor(m, max(r.final, 0.05 * m.value))
        liq["call_threshold_ltv"] = float(mon["call_threshold"]) / m.value
        liq["recoverable_by_action"] = {k: float(v["recoverable_obligation"]) / m.value
                                        for k, v in mon["recoverable_by_action_delay"].items()}
    except Exception as exc:  # noqa: BLE001 - diagnostic only
        liq["monitor_error"] = str(exc)[:160]
    if vmod is not None:
        shares = float(m.qty[0])
        per_day = ins.participation * vmod.median_volume * max(1e-9, 1 - vmod.zero_share)
        liq.update({"median_daily_volume_shares": vmod.median_volume, "zero_volume_share": vmod.zero_share,
                    "participation": ins.participation, "position_shares": shares,
                    "sessions_to_sell_at_median_volume": shares / per_day if per_day > 0 else None,
                    "limit_day_volume_basis": (vmod.limit_down or {}).get("basis"),
                    "limit_day_median_ratio": (vmod.limit_down or {}).get("median_ratio")})
    return {**base, "final_ltv": r.final / m.value, "verified": r.verified.get("all_satisfied"), "liquidity": liq,
            "binding": {k: getattr(r, k) for k in ("binding_rule", "binding") if hasattr(r, k)},
            "sigma_daily": {"start": est.sigma_start, "anchor": est.sigma_anchor,
                            "ewma_or_longrun_max": est.sigma_raw, "variance_ratio": est.variance_ratio,
                            "own": est.sigma_own, "posterior": est.sigma_posterior, "used": est.sigma_used,
                            "annual_used": est.sigma_used * math.sqrt(252)},
            "p_suspension_start": ins.p_susp_start, "suspension_mean_sessions": ins.susp_mean,
            "stale_share": est.stale_share, "missing_share": est.missing_share,
            "process": m.sc.meta, "at": at, "seconds": time.perf_counter() - t0}


def build_tasks(part: str, bars_by_symbol: dict[str, list[Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    market = part.split("-")[1]
    mode = part.split("-")[0]
    if mode == "lvattr":
        return lvattr_tasks(market, bars_by_symbol), {"mode": "lvattr", "spacing_sessions": LVATTR_SPACING}
    if mode == "rc2orig":
        return rc2orig_tasks(market, bars_by_symbol), {"mode": "rc2orig", "methods": RC2_ORIG_METHODS}
    if mode == "rc2v3":
        return rc2v3_tasks(market, bars_by_symbol), {"mode": "rc2v3", "cases": V3_CASES[market]}
    if mode == "rc2v31":
        return rc2v31_tasks(market, bars_by_symbol), {"mode": "rc2v31", "cases": V3_CASES[market]}
    if mode == "rc2adm":
        return rc2adm_tasks(market, bars_by_symbol), {"mode": "rc2adm", "sizes": MATRIX_SIZES[market]}
    if mode == "fin":
        return fin_tasks(market, bars_by_symbol), {"mode": "fin", "base": FIN_BASE[market], "tail": FIN_TAIL[market]}
    if mode in ("src1q", "src1c"):
        return src1_tasks(market, bars_by_symbol, mode), {"mode": mode, "cases": V3_CASES[market],
                                                          "contract_cases": SRC1_CONTRACT_CASES[market]}
    if mode == "procdiag":
        return procdiag_tasks(market, bars_by_symbol), {"mode": "procdiag", "symbols": PROC_SYMBOLS[market]}
    if mode == "layers":
        return method_tasks(market, bars_by_symbol), {"mode": "layers", "layers": [x[0] for x in LAYERS],
                                                      "kinds": os.environ.get("CRI_METHOD_TASKS", "layers")}
    if mode == "rvdiag":
        return rvdiag_tasks(market, bars_by_symbol), {"mode": "rvdiag", "cases": RVDIAG_CASES[market]}
    if mode == "mmv":
        return mmv_tasks(market, bars_by_symbol), {"mode": "mmv", "horizons": MMV_HORIZONS, "spacing": MMV_SPACING}
    if mode == "cert":
        return cert_tasks(market, bars_by_symbol), {"mode": "cert", "dense_points": 60}
    if mode == "rc2matrix":
        return rc2matrix_tasks(market, bars_by_symbol), {"mode": "rc2matrix", "sizes": MATRIX_SIZES[market],
                                                         "contracts": MATRIX_CONTRACTS}
    if mode == "diag":
        return [], {"mode": "diag", "stale_trading": stale_trading_diagnostic(market, bars_by_symbol)}
    syms = sorted({s for p in PORTFOLIOS[market].values() for s in p})
    missing = [s for s in syms if not bars_by_symbol.get(s)]
    tasks: list[dict[str, Any]] = []
    seed = 1000
    for pname, weights in PORTFOLIOS[market].items():
        if any(s in missing for s in weights):
            continue
        sizes = (("retail", "institutional") if mode in ("hist", "sim", "frontier2", "fstress", "workout", "bench",
                                                       "wstress")
                 else ("retail",))
        for size in sizes:
            liq = 20 if market == "NGX" else None
            bars = {}
            hs0 = holdings_for(market, weights, {s: 1.0 for s in weights}, size)
            for h in hs0:
                bars[data_key(h)] = to_bar_dicts(market, h.asset_id, bars_by_symbol[h.asset_id], liq,
                                                 POSITION[market][size] * weights[h.asset_id])
            refs = {h.asset_id: data_key(h) for h in hs0}
            dates = sorted(set.intersection(*[{b["bar_date"] for b in bars[refs[s]]} for s in weights]))
            all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in syms
                          if bars_by_symbol.get(s)}
            spacing, warm = 21, 250
            orig_idx = list(range(warm, len(dates) - 63, spacing))
            for oi in orig_idx:
                d = dates[oi]
                prices = {s: next(b["close"] for b in reversed(bars[refs[s]]) if b["bar_date"] <= d) for s in weights}
                hs = holdings_for(market, weights, prices, size)
                period = ("previously_examined_2026" if d >= DEV_START else "previously_examined_pre_2026_02_16")
                pri = priors_at(market, all_market, d)
                base_labels = {"market": market, "portfolio": pname, "size": size, "period": period,
                               "data": "observed" + ("+assumption_liq20d" if market == "NGX" else "")}
                if mode == "hist":
                    seed += 1
                    tasks.append({"holdings": hs, "bars": bars, "origination": d, "term": 63, "rate": RATE[market],
                                  "variants": RC_SET, "seed": seed, "priors": pri,
                                  "group": f"hist|{pname}|{size}|{period}", "labels": base_labels})
                    tasks.append({"holdings": hs, "bars": bars, "origination": d, "term": 63, "rate": RATE[market],
                                  "variants": POLICY_SET, "seed": seed, "priors": pri, "origination_mode": "policy",
                                  "group": f"histpolicy|{pname}|{size}|{period}",
                                  "labels": {**base_labels, "origination": "policy"}})
                elif mode == "repay" and pname in ("concentrated_TSLA", "diversified", "banks", "mixed"):
                    for mat, cure in (("default", 0.5), ("partial:0.5", 0.5), ("refinance", 0.5), ("default", 0.0)):
                        seed += 1
                        tag = "zero_voluntary" if cure == 0.0 else mat
                        tasks.append({"holdings": hs, "bars": bars, "origination": d, "term": 63,
                                      "rate": RATE[market], "variants": RC_SET, "seed": seed, "priors": pri,
                                      "maturity": mat, "cure": cure, "group": f"repay|{tag}|{pname}|{period}",
                                      "labels": {**base_labels, "maturity": tag}})
                elif mode == "frontier":
                    for scale in FRONTIER_SCALES:
                        seed += 1
                        tasks.append({"holdings": hs, "bars": bars, "origination": d, "term": 63,
                                      "rate": RATE[market], "variants": RC_SET, "seed": seed, "priors": pri,
                                      "maturity": "refinance", "scale": scale,
                                      "group": f"frontier|scale{scale}|{pname}|{size}",
                                      "labels": {**base_labels, "principal_scale": scale, "maturity": "refinance"}})
                elif mode == "frontier2":
                    cid = f"{market}|{pname}|{size}|{d.isoformat()}"
                    cseed = 50_000_000 + int(hashlib.sha256(cid.encode()).hexdigest()[:7], 16)  # CRN per cohort
                    common = {"holdings": hs, "bars": bars, "origination": d, "rate": RATE[market],
                              "variants": RC_SET, "seed": cseed, "priors": pri, "ceiling_cap": True,
                              "settlement": "point_in_time"}
                    cases = [("base", 63, "refinance", 0.5, s_) for s_ in FRONTIER2_SCALES]
                    cases += [("adverse_maturity_zero_cure", 63, "default", 0.0, s_) for s_ in FRONTIER2_SCALES]
                    cases += [("term", tm, "refinance", 0.5, s_) for tm in FRONTIER2_TERMS
                              for s_ in FRONTIER2_TERM_SCALES if oi + tm < len(dates)]
                    for case, term, mat, cure, scale in cases:
                        tasks.append({**common, "term": term, "maturity": mat, "cure": cure, "scale": scale,
                                      "group": f"f2|{case}|term{term}|scale{scale}|{pname}|{size}",
                                      "labels": {**base_labels, "principal_scale": scale, "case": case,
                                                 "term": term, "maturity": mat, "cure": cure, "cohort_id": cid,
                                                 "settlement": "point_in_time", "ceiling": "enforced"}})
                elif mode == "bench":
                    cid = f"{market}|{pname}|{size}|{d.isoformat()}"
                    cseed = 80_000_000 + int(hashlib.sha256(cid.encode()).hexdigest()[:7], 16)   # CRN
                    rc1v = Variant("rc1", "adaptive", engine=tuple((k, v) for k, v in RC_OVERRIDES
                                                                    if k != "capacity_utilisation"))
                    util = dict(RC_OVERRIDES)["capacity_utilisation"]
                    for case, mat, cure in (("base", "refinance", 0.5), ("adverse_zero_cure", "default", 0.0)):
                        for omode in ("policy", "matched"):
                            tasks.append({"holdings": hs, "bars": bars, "origination": d, "term": 63,
                                          "rate": RATE[market], "variants": (rc1v, *BENCH_VARIANTS), "seed": cseed,
                                          "priors": pri, "maturity": mat, "cure": cure, "scale": util,
                                          "origination_mode": omode,
                                          # matched exposure = RC1's approved credit: size it with RC1's engine
                                          "origination_engine": tuple((k, v) for k, v in RC_OVERRIDES
                                                                      if k != "capacity_utilisation"),
                                          "settlement": "point_in_time", "workout_policy": "sell_all",
                                          "group": f"bench|{omode}|{case}|{pname}|{size}",
                                          "labels": {**base_labels, "case": case, "maturity": mat, "cure": cure,
                                                     "origination": omode, "cohort_id": cid,
                                                     "exposure": "own rule LTV" if omode == "policy"
                                                     else "RC1 approved credit for every method"}})
                elif mode == "workout":
                    # RC2 maturity-workout optimisation: every policy on the same cohort, path and
                    # seed (common random numbers), point-in-time settlement, contractual ceiling.
                    cid = f"{market}|{pname}|{size}|{d.isoformat()}"
                    cseed = 60_000_000 + int(hashlib.sha256(cid.encode()).hexdigest()[:7], 16)
                    common = {"holdings": hs, "bars": bars, "origination": d, "rate": RATE[market], "term": 63,
                              "variants": RC_SET, "seed": cseed, "priors": pri, "ceiling_cap": True,
                              "settlement": "point_in_time"}
                    cases = [("default_zero_cure", "default", 0.0, "refuse", wp)
                             for wp in ("sell_all", "selective", "planner")]
                    cases += [("refinance", "refinance", 0.5, rp, wp)
                              for rp, wp in (("refuse", "sell_all"), ("refuse", "selective"), ("paydown", "selective"))]
                    for scale in WORKOUT_SCALES:
                        for case, mat, cure, rp, wp in cases:
                            tasks.append({**common, "maturity": mat, "cure": cure, "scale": scale,
                                          "workout_policy": wp, "refinance_policy": rp,
                                          "group": f"wo|{case}|{rp}|{wp}|scale{scale}|{pname}|{size}",
                                          "labels": {**base_labels, "principal_scale": scale, "case": case,
                                                     "maturity": mat, "cure": cure, "cohort_id": cid,
                                                     "workout_policy": wp, "refinance_policy": rp,
                                                     "settlement": "point_in_time", "ceiling": "enforced"}})
                elif mode == "sens" and pname in ("concentrated_TSLA", "diversified", "banks", "mixed"):
                    for rate, term in ((0.05, 63), (0.30, 63), (RATE[market], 21), (RATE[market], 126)):
                        if oi + term >= len(dates):
                            continue
                        seed += 1
                        tasks.append({"holdings": hs, "bars": bars, "origination": d, "term": term, "rate": rate,
                                      "variants": DEFAULT_VARIANTS, "seed": seed, "priors": pri,
                                      "group": f"sens|{pname}|rate{rate}|term{term}|{period}", "labels": base_labels})
                    seed += 1
                    tasks.append({"holdings": hs, "bars": bars, "origination": d, "term": 63, "rate": RATE[market],
                                  "variants": cure_sensitivity(), "seed": seed, "priors": pri, "maturity": "refinance",
                                  "group": f"cure|{pname}|{period}", "labels": base_labels})
            if mode in ("fstress", "wstress"):
                rng = np.random.default_rng(97 + 1000 * list(PORTFOLIOS[market]).index(pname)
                                            + (0 if size == "retail" else 1))
                held = [oi for oi in orig_idx if dates[oi] < DEV_START]
                picks = [held[i] for i in np.linspace(0, len(held) - 1, min(10, len(held))).astype(int)] if held else []
                for oi in picks:
                    d = dates[oi]
                    prices = {s: next(b["close"] for b in reversed(bars[refs[s]]) if b["bar_date"] <= d)
                              for s in weights}
                    hs = holdings_for(market, weights, prices, size)
                    pri = priors_at(market, all_market, d)
                    keys = [refs[s] for s in weights]
                    for rep_ in range(2):
                        path_seed = int(rng.integers(0, 2**31))
                        cid = f"{market}|{pname}|{size}|{d.isoformat()}|rep{rep_}"
                        cseed = 60_000_000 + path_seed % 10**7                   # CRN per stress cohort
                        kinds = FSTRESS_KINDS + (("liquidity_collapse",) if mode == "wstress"
                                                 and "liquidity_collapse" not in FSTRESS_KINDS else ())
                        for kind in kinds:
                            prng = np.random.default_rng(path_seed)               # same base path for every overlay
                            r, vm = stress_paths(bars, keys, "base" if kind == "settlement_delay" else kind, 130, prng)
                            sb = {k: simulated_bars(bars[k], r[k], d, vm[k]) for k in keys}
                            if mode == "wstress":
                                # RC2 selective-recovery validation under stress (Report 18 review, s.1):
                                # every policy on the same stressed path, seed and exposure (RC1 credit).
                                for case, mat, cure, rp, wp in WSTRESS_CASES:
                                    lab = {**base_labels, "period": "held_out_origination",
                                           "data": "observed history + synthetic future", "scenario": kind,
                                           "case": case, "path_seed": path_seed, "principal_scale": 1.0,
                                           "cohort_id": cid, "workout_policy": wp, "refinance_policy": rp,
                                           "settlement": "point_in_time", "ceiling": "enforced"}
                                    tasks.append({"holdings": hs, "bars": sb, "origination": d, "term": 63,
                                                  "rate": RATE[market], "variants": RC_SET, "seed": cseed,
                                                  "priors": pri, "maturity": mat, "cure": cure, "scale": 1.0,
                                                  "ceiling_cap": True, "settlement": "point_in_time",
                                                  "settlement_delay": SETTLEMENT_DELAY_STRESS
                                                  if kind == "settlement_delay" else 0,
                                                  "workout_policy": wp, "refinance_policy": rp,
                                                  "group": f"ws|{kind}|{case}|{rp}|{wp}|{pname}|{size}",
                                                  "labels": lab})
                                continue
                            for beh, mat, cure in (("refinance_cure50", "refinance", 0.5),
                                                   ("default_zero_cure", "default", 0.0)):
                                for scale in FSTRESS_SCALES:
                                    lab = {**base_labels, "period": "held_out_origination",
                                           "data": "observed history + synthetic future", "scenario": kind,
                                           "behaviour": beh, "path_seed": path_seed, "principal_scale": scale,
                                           "cohort_id": cid, "settlement": "point_in_time", "ceiling": "enforced"}
                                    tasks.append({"holdings": hs, "bars": sb, "origination": d, "term": 63,
                                                  "rate": RATE[market], "variants": RC_SET, "seed": cseed,
                                                  "priors": pri, "maturity": mat, "cure": cure, "scale": scale,
                                                  "ceiling_cap": True, "settlement": "point_in_time",
                                                  "settlement_delay": SETTLEMENT_DELAY_STRESS
                                                  if kind == "settlement_delay" else 0,
                                                  "group": f"fs|{kind}|{beh}|scale{scale}|{pname}|{size}",
                                                  "labels": lab})
            if mode == "sim":
                rng = np.random.default_rng(7 + len(tasks))
                held = [oi for oi in orig_idx if dates[oi] < DEV_START]
                picks = [held[i] for i in np.linspace(0, len(held) - 1, min(10, len(held))).astype(int)] if held else []
                for oi in picks:
                    d = dates[oi]
                    prices = {s: next(b["close"] for b in reversed(bars[refs[s]]) if b["bar_date"] <= d)
                              for s in weights}
                    hs = holdings_for(market, weights, prices, size)
                    pri = priors_at(market, all_market, d)
                    keys = [refs[s] for s in weights]
                    for rep in range(2):
                        path_seed = int(rng.integers(0, 2**31))
                        for kind in STRESS:
                            prng = np.random.default_rng(path_seed)   # same base path for every overlay
                            r, vm = stress_paths(bars, keys, "base" if kind == "short_history" else kind, 130, prng)
                            sb = {k: simulated_bars(bars[k], r[k], d, vm[k]) for k in keys}
                            if kind == "short_history":
                                k0 = keys[0]
                                # Short-history instrument: only 40 observed sessions at origination.
                                sb[k0] = ([b for b in sb[k0] if b["bar_date"] <= d][-40:]
                                          + [b for b in sb[k0] if b["bar_date"] > d])
                            seed += 1
                            lab = {**base_labels, "period": "held_out_origination",
                                   "data": "observed history + synthetic future", "scenario": kind,
                                   "path_seed": path_seed}
                            tasks.append({"holdings": hs, "bars": sb, "origination": d, "term": 63,
                                          "rate": RATE[market], "variants": RC_SET, "seed": seed,
                                          "priors": pri, "group": f"sim|{kind}|{pname}|{size}", "labels": lab})
                            tasks.append({"holdings": hs, "bars": sb, "origination": d, "term": 63,
                                          "rate": RATE[market], "variants": POLICY_SET, "seed": seed,
                                          "priors": pri, "origination_mode": "policy",
                                          "group": f"simpolicy|{kind}|{pname}|{size}",
                                          "labels": {**lab, "origination": "policy"}})
    info = {"market": market, "mode": mode, "missing_symbols": missing,
            "coverage": coverage({s: bars_by_symbol.get(s, []) for s in syms}, market)}
    return tasks, info


def crypto_bars(end: date) -> dict[str, list[Any]]:
    """Crypto bars as provider bars: from the research dataset in CRI_CRYPTO_DATASET_DIR (the
    publish run's artifact, checksum-verified on load) or, without one, from Alpaca."""
    from datetime import UTC, datetime

    from app.historical_data import alpaca_crypto as AC
    from app.historical_data.models import HistoricalBar
    d = os.environ.get("CRI_CRYPTO_DATASET_DIR")
    if not d:
        ser = AC.fetch_daily(AC.UNIVERSE, date(2021, 1, 1), end)
        return {k: v.bars for k, v in ser.items() if v.bars}
    from app.learning.datasets import load_research_dataset
    ds = load_research_dataset(Path(d))
    print("CRYPTO_DATASET " + json.dumps({k: ds.meta.get(k) for k in ("dataset_id", "rows", "first_date",
                                                                       "last_date", "source")}), flush=True)
    out: dict[str, list[Any]] = {}
    for sym, rows in ds.bars.items():
        ident = AC.identity(sym)
        out[sym] = [HistoricalBar(instrument=sym, timestamp=datetime(r["date"].year, r["date"].month, r["date"].day,
                                                                     tzinfo=UTC),
                                  open=r["open"], high=r["high"], low=r["low"], close=r["close"], volume=r["volume"],
                                  currency="USD", provider_name="crypto_dataset", instrument_identity=ident)
                    for r in rows if r["date"] <= end]
    return out


def main() -> None:
    from app.simulations.run_official_validation import _load_replay_inputs

    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("--part", required=True, choices=[f"{m}-{k}" for m in ("hist", "sens", "sim", "repay", "frontier",
                                                                          "frontier2", "fstress", "workout",
                                                                          "bench", "lvattr", "diag", "wstress",
                                                                          "rc2orig", "rc2matrix", "rc2v3",
                                                                          "rc2v31", "rc2adm", "procdiag", "src1q",
                                                                          "src1c", "fin", "mmv", "cert", "rvdiag", "layers")
                                                       for k in ("US", "NGX", "CRYPTO")])
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--variant-set", default="ablation", choices=["ablation", "rc1"])
    ap.add_argument("--shard", default="0/1", help="i/n: run every n-th task starting at i (partitioned jobs)")
    ap.add_argument("--paths", type=int, default=0, help="Monte Carlo paths (default: the runner's 400)")
    ap.add_argument("--scales", default="", help="frontier principal scales, comma-separated")
    a = ap.parse_args()
    if a.scales:
        global FRONTIER_SCALES
        FRONTIER_SCALES = tuple(float(x) for x in a.scales.split(","))
    if a.part.endswith("-CRYPTO"):
        # Crypto is not in the RC1 provider snapshot: the published crypto research dataset (Alpha
        # Vantage prices and market volume; the publish run's artifact), or Alpaca when none is
        # given; outcomes before the lock date only (as for US and NGX).
        bars = crypto_bars(LOCK_DATE - timedelta(days=1))
        print("CRYPTO_COVERAGE " + json.dumps(coverage(bars, "CRYPTO")), flush=True)
        if os.environ.get("CRI_CRYPTO_DATASET_DIR"):
            os.environ["CRI_REPLAY_DS_DIR"] = os.environ["CRI_CRYPTO_DATASET_DIR"]
    else:
        manifest = json.loads(Path(a.manifest).read_text())
        bars, _fx = _load_replay_inputs(manifest)
        if any(k in os.environ.get("CRI_METHOD_TASKS", "") for k in ("replay", "seqsim", "predict", "mix", "fx")):
            # The replay values positions with the Lab: the market's research dataset built from
            # the same provider snapshot (as published for the product), cut at its boundary.
            import tempfile

            from app.learning.datasets import build_research_dataset
            mk = a.part.rsplit("-", 1)[-1]
            out_ds = Path(tempfile.mkdtemp(prefix="replay_")) / mk
            build_research_dataset(Path(a.manifest), mk, out_ds, source_run="validation", snapshot_id="validation")
            os.environ["CRI_REPLAY_DS_DIR"] = str(out_ds)
            if mk == "US" and any(k in os.environ.get("CRI_METHOD_TASKS", "") for k in ("mix", "fx")):
                os.environ["CRI_MIX_CRYPTO_DIR"] = os.environ["CRI_CRYPTO_DATASET_DIR"]
            if mk == "NGX" and "predict" in os.environ.get("CRI_METHOD_TASKS", ""):
                us_ds = out_ds.parent / "US"
                build_research_dataset(Path(a.manifest), "US", us_ds, source_run="validation", snapshot_id="validation")
                os.environ["CRI_PREDICT_US_DIR"] = str(us_ds)
    tasks, info = build_tasks(a.part, bars)
    if a.variant_set == "rc1" and not a.part.startswith(("bench", "rc2orig", "rc2matrix", "rc2v3", "rc2adm",
                                                          "procdiag", "mmv", "cert", "rvdiag", "layers")):   # own variants
        # Confirmation of the frozen RC: matched exposure at the RC's utilisation (0.925),
        # one variant set, no policy-originated duplicates.
        util = dict(RC_OVERRIDES)["capacity_utilisation"]
        rc_engine = tuple((k, v) for k, v in RC_OVERRIDES if k != "capacity_utilisation")
        only_rc1 = a.part.startswith(("frontier2", "fstress", "workout", "wstress"))        # v2: the RC1 variant alone
        tasks = [dict(t, variants=(RC1_SET[-1],) if only_rc1 else RC1_SET, scale=t.get("scale", 1.0) * util,
                      origination_engine=rc_engine,
                      labels={**t["labels"], "scale_of_rc_credit": t.get("scale", 1.0),
                              "effective_scale_of_capacity": t.get("scale", 1.0) * util})
                 for t in tasks if t.get("origination_mode", "matched") == "matched"]
        info["variant_set"] = "rc1"
        info["origination"] = "every policy lends RC1's own approved credit (RC1 engine capacity x 0.925)"
    # "i/n" runs every n-th task from i; "i/n:j/k" splits that shard again (a shard that
    # exceeded the runner's time limit is re-run in k parts covering exactly its tasks).
    for part_ in a.shard.split(":"):
        si, sn = (int(x) for x in part_.split("/"))
        tasks = tasks[si::sn]
    info["shard"] = a.shard
    if a.paths:
        global CFG
        CFG = CandidateConfig(n_paths=a.paths)
        info["n_paths"] = a.paths
    else:
        info["n_paths"] = CFG.n_paths
    if a.limit:
        tasks = tasks[: a.limit]
    print(json.dumps({"part": a.part, "tasks": len(tasks), **info}, default=str)[:4000], flush=True)
    if a.part.startswith("diag"):
        print("DIAG " + json.dumps(info, default=str), flush=True)
        return
    if a.part.startswith(("lvattr", "rc2orig", "rc2matrix", "rc2v3", "rc2adm", "procdiag", "src1q", "src1c", "fin",
                          "mmv", "cert", "rvdiag", "layers")):
        import base64
        import gzip
        fn = {"lvattr": run_lvattr, "rc2orig": run_rc2orig, "rc2matrix": run_rc2matrix,
              "rc2v3": run_rc2v3, "rc2v31": run_rc2v31, "rc2adm": run_rc2adm,
              "procdiag": run_procdiag, "src1q": run_src1, "src1c": run_src1, "fin": run_fin,
              "mmv": run_mmv, "cert": run_cert, "rvdiag": run_rvdiag,
              "layers": run_method}[a.part.split("-")[0]]
        with Pool(a.workers) as pool:
            att = pool.map(fn, tasks, chunksize=1)
        Path(a.out).mkdir(parents=True, exist_ok=True)
        (Path(a.out) / f"{a.part}_attribution.json").write_text(json.dumps(att, default=str))
        for j in range(0, len(att), 100):
            blob = base64.b64encode(gzip.compress(json.dumps(att[j:j + 100], default=str).encode())).decode()
            print(f"COHORTS {a.part} {a.shard} {j} {blob}", flush=True)
        return
    with Pool(a.workers) as pool:
        results = pool.map(run_task, tasks, chunksize=1)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        groups.setdefault(r["group"], []).append(r)
    summary = {}
    for g, rows in sorted(groups.items()):
        rows.sort(key=lambda x: x["origination"])
        spacing = 21 if g.startswith(("hist", "sens", "cure", "f2", "bench")) else 63
        term = next((x["term_sessions"] for x in rows if "term_sessions" in x), 63)
        summary[g] = {"labels": rows[0]["labels"], **aggregate(rows, spacing_sessions=spacing, term_sessions=term),
                      "window": [rows[0]["origination"], rows[-1]["origination"]],
                      "skipped_reasons": sorted({x.get("skipped", "") for x in rows if "skipped" in x})[:5]}
    (out / f"{a.part}_summary.json").write_text(json.dumps({"info": info, "groups": summary}, default=str, indent=1))
    (out / f"{a.part}_cohorts.json").write_text(json.dumps(results, default=str))
    # One compact line per group (artifact storage may be unreachable for readers).
    keep = ("loans", "mean_capacity_share_of_principal", "loss_probability", "loss_probability_ci95", "expected_loss",
            "expected_loss_ci95", "es99_loss", "worst_loss", "margin_calls_per_loan", "liquidation_frequency",
            "liquidation_frequency_ci95", "unnecessary_liquidation_share", "borrower_execution_cost_share",
            "executed_share_of_principal", "realized_recovery_share", "cure_payments_share",
            "recovery_sessions_median", "recovery_sessions_p95", "recovery_completion",
            "residual_after_recovery_share", "time_restricted", "repeated_margin_call_share",
            "time_margin_call_or_forced", "data_review_sessions", "no_fill_sessions", "censored",
            "censored_outstanding_share", "censored_loss_lower_bound_mean", "es95_loss", "completed",
            "expected_loss_conservative_upper", "loss_probability_conservative_upper", "pending_at_cutoff_share",
            "initial_ltv_mean", "clusters", "clusters_with_loss", "cluster_loss_probability_upper95", "note")

    def rnd(x: Any) -> Any:
        if isinstance(x, float):
            return round(x, 5)
        if isinstance(x, list):
            return [rnd(v) for v in x]
        return x

    for g, sm in summary.items():
        line = {"group": g, "labels": sm["labels"], "cohorts": sm["cohorts"], "skipped": sm["skipped"],
                "eff": round(sm["effective_independent_cohorts"], 1), "window": sm["window"],
                "skipped_reasons": sm["skipped_reasons"][:2],
                "v": {n: {k: rnd(m[k]) for k in keep if k in m} for n, m in sm["variants"].items()}}
        print("RESULT " + json.dumps(line, default=str), flush=True)

    # Pooled across portfolios and sizes, with intervals that resample clusters of
    # loans originated in the same quarter (shared shocks, same paths, overlaps).
    pools: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        parts = r["group"].split("|")
        key = "|".join(parts[:2]) if parts[0] in ("sim", "simpolicy", "repay", "frontier", "f2", "fs") else \
            f"{parts[0]}|{parts[-1]}" if parts[0] in ("hist", "histpolicy") else \
            "|".join(parts[:5]) if parts[0] in ("wo", "ws") else \
            "|".join(parts[:3]) if parts[0] == "bench" else parts[0]   # wo|case|refi|workout|scale; bench|mode|case
        pools.setdefault(key, []).append(r)
    # Compact per-cohort records (no event logs), gzip+base64, so partitioned jobs can be
    # pooled exactly in analysis: one COHORTS line per 200 cohorts.
    import base64
    import gzip
    compact = []
    for c in results:
        c2 = {k: v for k, v in c.items() if k != "variants"}
        c2["variants"] = {n: ({k: v for k, v in vv.items() if k != "events"} if isinstance(vv, dict) else vv)
                          for n, vv in c.get("variants", {}).items()}
        compact.append(c2)
    for j in range(0, len(compact), 200):
        blob = base64.b64encode(gzip.compress(json.dumps(compact[j:j + 200], default=str).encode())).decode()
        print(f"COHORTS {a.part} {a.shard} {j} {blob}", flush=True)
    for key, rows in sorted(pools.items()):
        names = sorted({n for c in rows if "variants" in c for n in c["variants"]})
        line = {"pool": key, "part": a.part, "cohorts": sum(1 for c in rows if "variants" in c), "v": {}}
        for n in names:
            vr = variant_rows(rows, n)
            m = metrics(vr)
            m.update(zero_event_bound(vr))
            m["loss_probability_ci95"] = clustered_interval(vr, "loss_event")
            m["expected_loss_ci95"] = clustered_interval(vr, "loss")
            m["liquidation_frequency_ci95"] = clustered_interval(vr, "liquidation")
            line["v"][n] = {k: rnd(m[k]) for k in keep if k in m}
        print("POOLED " + json.dumps(line, default=str), flush=True)



# ---------------------------------------------------------------- final acceptance (v0.4.0)
# Studies required by the Final Completion and Acceptance Directive, on the qualified
# admissible cases (observed data only), with the corrected origination rule
# (approved = MIN(CRI, institutional maximum), no utilisation, LTV on market value).
FIN_BASE = {"NGX": (("GTCO", 100e6, "2026-11-25"), ("banks", 100e6, "2026-11-25")),
            "US": (("AAPL", 25e6, "2026-11-25"), ("diversified", 25e6, "2026-11-25"))}
FIN_TAIL = {"NGX": (("GTCO", 100e6, "2026-11-25"), ("banks", 100e6, "2026-11-25"), ("ZENITHBANK", 100e6, "2026-11-25"),
                    ("MTNN", 100e6, "2026-11-25"), ("GTCO", 2e9, "2026-11-25")),
            "US": (("AAPL", 25e6, "2026-11-25"), ("diversified", 25e6, "2026-11-25"), ("SPY", 25e6, "2026-11-25"),
                   ("TSLA", 25e6, "2026-11-25"))}
FIN_BENCH = {"NGX": (("GTCO", 100e6, "2026-11-25"), ("banks", 100e6, "2026-11-25"), ("DANGCEM", 100e6, "2026-11-25"),
                     ("MTNN", 100e6, "2026-11-25"), ("GTCO", 2e9, "2026-11-25"), ("ZENITHBANK", 5e6, "2026-07-07"),
                     ("SEPLAT", 100e6, "2026-11-25"), ("mixed", 100e6, "2026-11-25")),
             "US": (("AAPL", 25e6, "2026-11-25"), ("diversified", 25e6, "2026-11-25"), ("MSFT", 25e6, "2026-11-25"),
                    ("QQQ", 25e6, "2026-11-25"), ("TSLA", 25e6, "2026-11-25"), ("SPY", 250e3, "2026-07-07"),
                    ("NVDA", 25e6, "2026-11-25"), ("etf", 25e6, "2026-11-25"))}
FIN_GTCO_OAT = (("size", 5e6), ("size", 2e9), ("date", "2026-07-07"), ("grace", 1), ("grace", 5),
                ("latency", 2), ("latency", 3), ("participation", 0.5))


FIN_SENS_VARIANTS = ("impact_x0.5", "impact_x1.5", "cure_0", "cure_0.8", "funding_x2", "appetite_el_x0.5",
                     "appetite_el_x2", "five_session_limit_1pct")
FIN_MONITOR_EVERY = (1, 2, 5)


def fin_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    base = [t for t in rc2v31_tasks(market, bars_by_symbol) if t["mode"] == "admissible"]
    by = {(t["labels"]["position"], float(t["labels"]["position_value"]), t["labels"]["date"]): t for t in base}
    out: list[dict[str, Any]] = []

    def add(study: str, key: tuple[str, float, str], **kw: Any) -> None:
        t = by.get(key)
        if t is None:
            out.append({"kind": "fin", "study": study, "missing": list(key), "group": f"fin|{study}|{key}|missing",
                        "labels": {"position": key[0], "position_value": key[1], "date": key[2]}})
            return
        tag = "|".join(f"{k}={v}" for k, v in sorted(kw.items()))
        out.append(dict(t, kind="fin", study=study, params=kw,
                        group=f"fin|{study}|{key[0]}|{key[1]:g}|{key[2]}|{tag}"))
    ref = FIN_BASE[market][0]
    # GTCO (NGX) / AAPL (US) reconciliation and controlled comparisons.
    for ceiling in (0.50, 0.65):
        add("recon", ref, ceiling=ceiling)
    for tenor in (91, 182, 365):
        for interest in ("capitalised", "serviced"):
            for ceiling in (0.50, 0.65):
                add("ctrl", ref, tenor=tenor, interest=interest, ceiling=ceiling)
    for k, v in FIN_GTCO_OAT:
        if k == "size":
            sz = v if market == "NGX" else (250e3 if v < 1e8 else 250e6)
            add("ctrl", (ref[0], float(sz), ref[2]), oat=k, value=v)
        elif k == "date":
            add("ctrl", (ref[0], ref[1], str(v)), oat=k, value=v)
        else:
            add("ctrl", ref, oat=k, value=v)
    for key in FIN_BASE[market]:
        # One task per sensitivity variant and per monitoring frequency: a single task holding
        # every variant of a diversified case exceeded the 350-minute job limit (campaign
        # 46668720586). The rows are computed exactly as before and are merged by the analysis.
        for name in FIN_SENS_VARIANTS:
            add("sens", key, variant=name)
        for every in FIN_MONITOR_EVERY:
            add("monfreq", key, every=every)
        add("mpc", key)
        add("frontier", key)
    for key in FIN_TAIL[market]:
        add("tail", key)
    # Integrated comparison campaign (section 10, F34/F35): fair benchmarks on identical paths,
    # matched and max-equivalent exposures, and per-loss-path attribution (section 6).
    for key in FIN_BENCH[market]:
        add("bench", key)
    # Root-cause investigations of the SRC-1 failures (NGX): DANGCEM (F2.2) and the 2bn July case.
    if market == "NGX":
        for key in (("DANGCEM", 100e6, "2026-11-25"), ("DANGCEM", 100e6, "2026-07-07"), ("DANGCEM", 5e6, "2026-11-25"),
                    ("UBA", 2e9, "2026-07-07"), ("UBA", 2e9, "2026-11-25"), ("GTCO", 2e9, "2026-07-07"),
                    ("banks", 2e9, "2026-07-07")):
            add("rootcause", key)
    return out


def _fin_model(t: dict[str, Any], contract: dict[str, Any] | None = None, lp: Any = None, seed: int | None = None,
               surface_paths: int | None = None) -> Any:
    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as V3
    pos = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    c = ContractTerms(annual_rate=t["rate"], **(contract or {}))
    return V3.build(pos, c, lp or LenderPolicy(), paths=V31_PATHS, seed=seed, cash=t["cash"], liquidity=t["liquidity"],
                    mode=t["mode"], surface_paths=surface_paths or V31_SURFACE_PATHS)


_FIN_KEYS = ("expected_loss_lifetime", "expected_loss_se", "loss_es", "p_loss", "p_first_call_5_sessions",
             "p_first_sale_5_sessions", "p_margin_call", "p_sale", "p_full_recovery_order", "p_complete_liquidation",
             "p_settled_repayment", "mean_recovery_duration_sessions", "excess_collateral_sold",
             "borrower_execution_cost", "net_income", "return_on_capital_annualised", "p_restoration_failed",
             "surface_out_of_domain_share", "unresolved_paths")


def _decide_fin(m: Any, lp: Any, econ: Any, pol: Any = None, ap: Any = None, bor: Any = None) -> dict[str, Any]:
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    d = V3.decision(m, ap or V3.Appetite(), bor or LC.Borrower(), pol or LC.Policy(), econ, lp,
                    requested_amount=0.5 * m.mv, with_frontier=False, with_compare=False, with_comparators=False)
    keep = ("decision_status", "cri_amount", "cri_ltv", "institutional_maximum", "institutional_maximum_ltv",
            "approved_amount", "approved_ltv", "binding", "approval", "valuation", "search_domain",
            "cri_capacity_verified_amount", "cri_capacity_verified_ltv", "cri_capacity_verification",
            "assessment_outcome", "verification_resolution", "granularity")
    out = {k: d.get(k) for k in keep}
    out["at_approved"] = {k: (d.get("at_final") or {}).get(k) for k in _FIN_KEYS}
    out["profiles"] = {k: {q: (v or {}).get(q) for q in ("amount", "ltv", "hypothetical", *_FIN_KEYS)}
                       for k, v in (d.get("profiles") or {}).items()
                       if k in ("cri_capacity", "requested", "institutional_maximum", "approved")}
    out["constraint_satisfaction"] = d.get("constraint_satisfaction")
    return out


def _stressed(m: Any, price_drop: float, volume_mult: float) -> Any:
    import copy
    from dataclasses import replace as _r
    lvl = m.sc.level.copy()
    lvl[:, 1:, :] *= (1.0 - price_drop)
    vol = m.sc.volume.copy()
    vol[:, 1:, :] *= volume_mult
    m2 = copy.copy(m)
    m2.sc = _r(m.sc, level=lvl, volume=vol)
    m2.cache = {}
    return m2


def run_fin(t: dict[str, Any]) -> dict[str, Any]:
    import time as _t
    from dataclasses import replace as _r

    from app.rc2.assess import LenderPolicy
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    t0 = _t.perf_counter()
    base = {"study": t["study"], "group": t["group"], "labels": t["labels"], "engine": V3.ENGINE,
            "params": t.get("params")}
    if t.get("missing"):
        return {**base, "missing_case": t["missing"]}
    econ = LC.Economics(funding_rate=0.20 if t["ccy"] == "NGN" else 0.05)
    lp, pol, ap = LenderPolicy(), LC.Policy(), V3.Appetite()
    p = t.get("params") or {}
    study = t["study"]
    try:
        contract: dict[str, Any] = {}
        if "ceiling" in p:              # institutional maximum LTV for listed equity and ETFs
            lp = _r(lp, listed_equity_ltv=float(p["ceiling"]), etf_ltv=float(p["ceiling"]))
        if study == "ctrl":
            if "tenor" in p:
                contract.update(tenor_days=p["tenor"], interest_treatment=p["interest"])
            if p.get("oat") == "grace":
                contract["margin_call_grace_sessions"] = int(p["value"])
            if p.get("oat") == "latency":
                contract["liquidation_delay_sessions"] = int(p["value"])
            if p.get("oat") == "participation":
                lp = _r(lp, max_participation_rate=lp.max_participation_rate * float(p["value"]))
        m = _fin_model(t, contract=contract or None, lp=lp)
    except UnsupportedData as exc:
        return {**base, "unsupported": exc.payload()}
    except ValueError as exc:
        return {**base, "error": str(exc)[:400]}
    out: dict[str, Any] = {**base, "valuation": {"market_value": m.mv, "executable_value": m.value},
                           "institutional_policy": {"base_ltv": {str(k): v for k, v in lp.to_policy().base_ltv.items()},
                                                    "portfolio_cap": lp.portfolio_cap,
                                                    "participation": lp.max_participation_rate},
                           "contract": {"tenor_days": m.contract.tenor_days,
                                        "interest_treatment": getattr(m.contract, "interest_treatment", None),
                                        "grace": m.contract.margin_call_grace_sessions,
                                        "latency": m.contract.liquidation_delay_sessions}}
    d = _decide_fin(m, lp, econ)
    out["decision"] = d
    b = float(d["approved_amount"] or 0.0)
    if study == "recon":
        # Reproduce SRC-1's reported assessment under identical inputs: the v0.3.2 rule (search
        # bounded by the ceiling, 92.5% utilisation, LTV on executable value) vs v0.4.0.
        r_old = V3.search(m, ap, LC.Borrower(), pol, econ, top=m.ceiling)
        old_amt = math.floor(0.925 * r_old.final / 1000.0) * 1000.0
        out["src1_rule_reproduced"] = {"risk_capacity_sup_capped": r_old.final, "utilised": old_amt,
                                       "ltv_on_executable_value": old_amt / m.value,
                                       "ceiling_ltv_on_executable_value": m.ceiling / m.value,
                                       "ceiling_ltv_on_market_value": m.ceiling / m.mv}
        out["differences"] = {"cri_minus_src1_capped_capacity": (d["cri_amount"] or 0) - r_old.final,
                              "approved_minus_src1_utilised": b - old_amt}
    elif study == "ctrl":
        if b > 0:
            for name, bor in (("base", LC.Borrower()), ("no_cure", LC.Borrower(p_cure_full=0.0, p_cure_partial=0.0))):
                e = V3.evaluate(m, b, bor, pol, econ)
                out.setdefault("lifecycle_at_approved", {})[name] = {k: e.get(k) for k in _FIN_KEYS}
    elif study == "sens":
        rows = {}
        variants = {"impact_x0.5": {"impact": 0.5}, "impact_x1.5": {"impact": 1.5},
                    "cure_0": {"bor": LC.Borrower(p_cure_full=0.0, p_cure_partial=0.0)},
                    "cure_0.8": {"bor": LC.Borrower(p_cure_full=0.8, p_cure_partial=0.1)},
                    "funding_x2": {"econ": _r(econ, funding_rate=econ.funding_rate * 2)},
                    "appetite_el_x0.5": {"ap": _r(ap, expected_loss_lifetime=0.0005)},
                    "appetite_el_x2": {"ap": _r(ap, expected_loss_lifetime=0.002)},
                    "five_session_limit_1pct": {"ap": _r(ap, p_first_call_5_sessions=0.01)}}
        assert tuple(variants) == FIN_SENS_VARIANTS
        for name, v in variants.items():
            if p.get("variant") is not None and name != p["variant"]:
                continue
            mm = m
            if "impact" in v:
                import copy
                mm = copy.copy(m)
                mm.impact_k = m.impact_k * v["impact"]
                mm.cache = {}
            r = V3.search(mm, v.get("ap", ap), v.get("bor", LC.Borrower()), pol, v.get("econ", econ))
            at_b = V3.evaluate(mm, b, v.get("bor", LC.Borrower()), pol, v.get("econ", econ)) if b > 0 else {}
            rows[name] = {"cri_amount": r.final, "cri_ltv": r.final / m.mv, "verified": r.verified["all_satisfied"],
                          "at_base_approved": {k: at_b.get(k) for k in _FIN_KEYS}}
        out["sensitivity"] = rows
    elif study == "monfreq":
        rows = {}
        for every in ((int(p["every"]),) if p.get("every") is not None else FIN_MONITOR_EVERY):
            for grace in (1, 3, 5, 10):
                try:
                    mm = _fin_model(t, contract={"margin_call_grace_sessions": grace}, lp=lp, seed=m.seed)
                except ValueError as exc:
                    rows[f"every={every}|grace={grace}"] = {"error": str(exc)[:200]}
                    continue
                pl = _r(pol, monitor_every=every)
                r = V3.search(mm, ap, LC.Borrower(), pl, econ)
                at_b = V3.evaluate(mm, b, LC.Borrower(), pl, econ) if b > 0 else {}
                rows[f"every={every}|grace={grace}"] = {
                    "cri_amount": r.final, "cri_ltv": r.final / mm.mv, "verified": r.verified["all_satisfied"],
                    "at_base_approved": {k: at_b.get(k) for k in _FIN_KEYS}}
        out["monitoring_frequency_and_cure_period"] = rows
    elif study == "mpc":
        rows = {}
        for amt_label, amt in (("approved", b), ("ltv_0.25", 0.25 * m.mv)):
            if amt <= 0:
                continue
            pols = {"selective_max (approved)": pol, "sell_all": _r(pol, recovery="sell_all")}
            for k_ in (0.1, 0.3, 1.0, 3.0):
                pols[f"mpc_ac_k={k_}"] = _r(pol, pacing="ac", ac_urgency=k_)
            res = {name: V3.evaluate(m, amt, LC.Borrower(), pl, econ) for name, pl in pols.items()}
            rows[amt_label] = {name: {k: e.get(k) for k in _FIN_KEYS} for name, e in res.items()}
            mpc_only = {n: e for n, e in res.items() if n.startswith("mpc")}
            best = min(mpc_only, key=lambda n: mpc_only[n].get("expected_loss_lifetime") or 0.0)
            rows[amt_label]["constrained_optimum_in_sample"] = {
                "policy": best, "note": "best AC urgency chosen on the same paths (an optimistic, in-sample bound "
                                        "for constrained stochastic optimisation over the pacing family)",
                "el": mpc_only[best].get("expected_loss_lifetime"),
                "selective_el": res["selective_max (approved)"].get("expected_loss_lifetime")}
        out["recovery_comparison"] = rows
    elif study == "frontier":
        fr = V3.experience_frontier(m, ap, LC.Borrower(), econ, {"selected": pol})
        out["experience_frontier"] = [{k: r.get(k) for k in ("el_appetite", "first_call_5_sessions_limit",
                                                             "cri_amount", "ltv", "verified", *_FIN_KEYS)} for r in fr]
        at = {}
        for el in (0.00025, 0.001, 0.0025, 0.01):
            e = V3.evaluate(m, b, LC.Borrower(), pol, econ) if b > 0 else {}
            at[str(el)] = {k: e.get(k) for k in _FIN_KEYS}
            break
        out["at_matched_exposure_approved"] = at
        # Profit curve on the successor engine for the book allocator (app.optimizer.allocate):
        # every point is a lifecycle evaluation; the allocator's per-loan maximum is the
        # APPROVED amount (MIN of CRI and the institutional maximum), never the CRI amount.
        cri_amt = float(d["cri_amount"] or 0.0)
        curve = []
        for f in (0.2, 0.4, 0.6, 0.8, 1.0):
            amt = f * cri_amt
            if amt <= 0:
                continue
            e = V3.evaluate(m, amt, LC.Borrower(), pol, econ)
            curve.append({"amount": amt, "net_income": e.get("net_income"),
                          "expected_loss_currency": e.get("expected_loss_currency"),
                          "within_approved": amt <= b + 1e-6})
        out["profit_curve"] = curve
    elif study == "bench":
        out.update(_bench(m, b, d, econ, pol, ap))
    elif study == "tail":
        out["tail"] = _tail(m, b, econ, pol)
        out["reverse_stress"] = _reverse(m, b, econ, pol, ap)
    elif study == "rootcause":
        rv = V3.recovery_validation(m, k=48, m_direct=4000, policy=pol)
        out["recovery_validation"] = _rv_breakdown(rv)
        m2 = _fin_model(t, lp=lp, seed=m.seed, surface_paths=4000)
        rv2 = V3.recovery_validation(m2, k=48, m_direct=4000, policy=pol)
        out["recovery_validation_surface_4000"] = _rv_breakdown(rv2)
        out["decision_surface_4000"] = _decide_fin(m2, lp, econ)
    out["seconds"] = _t.perf_counter() - t0
    return out


_BENCH_KEYS = ("obligation", "ltv", "expected_loss_lifetime", "expected_loss_se", "expected_loss_currency", "loss_es",
               "p_loss", "principal_loss_mean", "interest_fee_loss_mean", "p_first_call_5_sessions", "p_margin_call",
               "p_sale", "p_in_term_sale", "p_maturity_sale", "p_complete_liquidation", "excess_collateral_sold",
               "borrower_execution_cost", "mean_recovery_duration_sessions", "interest_income", "fee_income",
               "funding_cost", "servicing_cost", "recovery_cost", "net_economic_cash_flow",
               "return_on_assets_annualised", "cash_disbursed", "unresolved_paths")


def _bench(m: Any, b: float, d: dict[str, Any], econ: Any, pol: Any, ap: Any) -> dict[str, Any]:
    """Section 10 / F34: fair benchmarks on the SAME paths, contract, borrower and execution
    constraints. Each alternative is evaluated (a) at its own exposure (max-equivalent: the
    benchmark's own LTV rule, or the largest amount its policy can lend within the SAME
    appetite: the optimised conventional benchmark) and (b) at the CRI approved exposure
    (matched exposure). Per-loss-path attribution (section 6): a loss path of the CRI policy is
    avoidable when some admissible, non-hindsight policy in the comparison family incurs no
    loss on the same path; the hindsight bound (the minimum loss over the family per path) is a
    diagnostic only."""
    from dataclasses import replace as _r

    import numpy as np

    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    bor = LC.Borrower()
    mv = m.mv
    sig = float(np.sqrt(np.sum((m.qty * np.array([i.price for i in m.ins]) / max(m.value, 1e-12)) ** 2
                               * np.array([i.est.sigma_used for i in m.ins]) ** 2)))
    vol_ltv = float(max(0.0, min(0.9, 1.0 - 2.33 * sig * math.sqrt(10.0))))
    conv = {f"conventional_{int(mt * 100)}": LC.Policy(monitoring="conventional", maintenance_ltv=mt)
            for mt in (0.65, 0.75, 0.85)}
    family = {"cri": pol, **conv, "cri_sell_all": _r(pol, recovery="sell_all"),
              "cri_mpc_ac_k=1": _r(pol, pacing="ac", ac_urgency=1.0)}

    def ev(amount: float, policy: Any) -> dict[str, Any]:
        if amount <= 0:
            return {}
        e = V3.evaluate(m, amount, bor, policy, econ)
        return {k: e.get(k) for k in _BENCH_KEYS} | {"constraints_ok": all(x["ok"] for x in ap.check(e).values())}
    bench: dict[str, Any] = {}
    rules = {"fixed_50": (0.50, 0.75), "fixed_70": (0.70, 0.85), "volatility_based": (vol_ltv, min(0.95, vol_ltv + 0.15))}
    for name, (ltv, maint) in rules.items():
        pl = LC.Policy(monitoring="conventional", maintenance_ltv=maint)
        bench[name] = {"ltv_rule": ltv, "maintenance_ltv": maint, "own_exposure": ev(ltv * mv, pl),
                       "at_cri_approved_exposure": ev(b, pl)}
    bench["volatility_based"]["rule"] = "LTV = 1 - 2.33 x portfolio daily sigma x sqrt(10 sessions)"
    opt = {}
    for name, pl in conv.items():
        r = V3.search(m, ap, bor, pl, econ)
        opt[name] = {"max_amount_same_appetite": r.final, "ltv": r.final / max(mv, 1e-12),
                     "verified_in_sample": r.verified["all_satisfied"], "at_own_max": ev(r.final, pl),
                     "at_cri_approved_exposure": ev(b, pl)}
    best = max(opt, key=lambda k: opt[k]["max_amount_same_appetite"]) if opt else None
    bench["optimised_conventional"] = {"by_maintenance": opt, "best": best}
    out: dict[str, Any] = {"cri": {"approved": ev(b, pol), "cri_capacity": ev(float(d.get("cri_amount") or 0.0), pol),
                                   "decision_status": d.get("decision_status")},
                           "benchmarks": bench}
    # Per-loss-path attribution at the CRI approved exposure.
    if b > 0:
        losses = {k: V3.run(m, b, bor, p_, econ).loss for k, p_ in family.items()}
        cri_l = losses["cri"]
        lossy = np.flatnonzero(cri_l > 1e-9)
        others = np.stack([v for k, v in losses.items() if k != "cri"])
        avoid = lossy[(others[:, lossy] <= 1e-9).any(axis=0)] if lossy.size else lossy
        hind = np.minimum(cri_l, others.min(axis=0))
        out["loss_path_attribution"] = {
            "paths": int(cri_l.size), "loss_paths": int(lossy.size),
            "avoidable_loss_paths": int(avoid.size), "unavoidable_loss_paths": int(lossy.size - avoid.size),
            "avoidable_loss_share_of_cri_loss": float(cri_l[avoid].sum() / max(cri_l.sum(), 1e-12)) if lossy.size else 0.0,
            "cri_expected_loss_currency": float(cri_l.mean()), "hindsight_bound_expected_loss_currency": float(hind.mean()),
            "by_alternative_zero_loss_on_cri_loss_paths": {k: int((v[lossy] <= 1e-9).sum()) for k, v in losses.items()
                                                           if k != "cri"},
            "family": list(family), "loss_paths_sample": [
                {"path": int(i), "cri_loss": float(cri_l[i]), **{k: float(v[i]) for k, v in losses.items() if k != "cri"}}
                for i in lossy[:12]],
            "reading": ("avoidable: another admissible policy in the family (same paths, no hindsight) had no loss on "
                        "that path; the hindsight bound picks the best policy per path after the fact (diagnostic "
                        "only, not achievable)")}
    return out


def _rv_breakdown(rv: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"passes": rv.get("passes")}
    for lab in ("call", "urgent"):
        x = rv[lab]
        rows = x["rows"]
        err = np.array([r["decision"] - r["direct_a"] for r in rows])
        noise = np.array([r["direct_b"] - r["direct_a"] for r in rows])
        by = {}
        for name, mask in (("random", [r["sample"] == "random" for r in rows]),
                           ("stressed", [r["sample"] == "stressed" for r in rows]),
                           ("out_of_domain", [not r["in_domain"] for r in rows]),
                           ("suspended", [r["susp_frac"] > 0 for r in rows]),
                           ("carry_nonzero", [abs(r["carry"]) > 0.05 for r in rows]),
                           ("partial_residual", [r["qshare_max"] < 0.75 for r in rows])):
            mk = np.array(mask, dtype=bool)
            if mk.any():
                by[name] = {"n": int(mk.sum()), "mean_abs_error": float(np.abs(err[mk]).mean()),
                            "max_over": float(max(err[mk].max(), 0)), "max_under": float(max(-err[mk].min(), 0)),
                            "noise_mean_abs": float(np.abs(noise[mk]).mean())}
        out[lab] = {k: x[k] for k in ("criteria", "passes", "decision_error", "direct_noise",
                                      "near_threshold_misclassification", "out_of_domain_states",
                                      "out_of_domain_error")} | {"by_state": by,
                                                                 "worst": sorted(rows, key=lambda r: -abs(
                                                                     r["decision"] - r["direct_a"]))[:4]}
    return out


def _tail(m: Any, b: float, econ: Any, pol: Any) -> dict[str, Any]:
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    if b <= 0:
        return {"note": "no approved exposure"}
    r = V3.run(m, b, LC.Borrower(), pol, econ)
    loss = np.asarray(r.loss, dtype=float) / b
    pos = np.sort(loss[loss > 0])
    out: dict[str, Any] = {"paths": int(loss.size), "paths_with_loss": int(pos.size),
                           "empirical": {"var99": float(np.quantile(loss, 0.99)),
                                         "es99": float(loss[loss >= np.quantile(loss, 0.99)].mean()),
                                         "var999": float(np.quantile(loss, 0.999)), "max": float(loss.max())}}
    if pos.size < 50:
        out["evt"] = {"justified": False, "reason": f"only {pos.size} loss paths of {loss.size}: too few exceedances "
                                                    "for a peaks-over-threshold fit; the empirical tail is reported"}
        return out
    from scipy.stats import genpareto, kstest
    u = float(np.quantile(pos, 0.5))
    ex = pos[pos > u] - u
    xi, _loc, beta = genpareto.fit(ex, floc=0.0)
    ks = kstest(ex, "genpareto", args=(xi, 0.0, beta))
    pu = ex.size / loss.size

    def var(q: float) -> float:
        return u + beta / xi * (((1 - q) / pu) ** (-xi) - 1) if abs(xi) > 1e-9 else u - beta * math.log((1 - q) / pu)
    v99 = var(0.99) if 1 - 0.99 < pu else None
    es99 = (v99 + beta - xi * u) / (1 - xi) if v99 is not None and xi < 1 else None
    out["evt"] = {"justified": bool(ks.pvalue > 0.05), "threshold": u, "exceedances": int(ex.size), "xi": float(xi),
                  "beta": float(beta), "ks_pvalue": float(ks.pvalue), "var99": v99, "es99": es99,
                  "note": "POT/GPD on per-path loss as a share of the drawdown; justified only if the GPD fit is not "
                          "rejected (KS p > 0.05)"}
    return out


def _reverse(m: Any, b: float, econ: Any, pol: Any, ap: Any) -> dict[str, Any]:
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    if b <= 0:
        return {"note": "no approved exposure"}
    out: dict[str, Any] = {}
    targets = {"el_exceeds_appetite": lambda e: (e.get("expected_loss_lifetime") or 0) > (ap.expected_loss_lifetime or 1),
               "p_loss_ge_10pct": lambda e: (e.get("p_loss") or 0) >= 0.10,
               "el_ge_5pct": lambda e: (e.get("expected_loss_lifetime") or 0) >= 0.05}
    for vm in (1.0, 0.25):
        for name, hit in targets.items():
            lo, hi = 0.0, 0.9
            e_hi = V3.evaluate(_stressed(m, hi, vm), b, LC.Borrower(), pol, econ)
            if not hit(e_hi):
                out[f"{name}|volume_x{vm}"] = {"price_drop": None, "note": "not reached with a 90% instantaneous drop"}
                continue
            e_lo = V3.evaluate(_stressed(m, 0.0, vm), b, LC.Borrower(), pol, econ)
            if hit(e_lo):
                out[f"{name}|volume_x{vm}"] = {"price_drop": 0.0, "note": "already met without a price shock"}
                continue
            for _ in range(8):
                mid = (lo + hi) / 2
                if hit(V3.evaluate(_stressed(m, mid, vm), b, LC.Borrower(), pol, econ)):
                    hi = mid
                else:
                    lo = mid
            e = V3.evaluate(_stressed(m, hi, vm), b, LC.Borrower(), pol, econ)
            out[f"{name}|volume_x{vm}"] = {"price_drop": hi, "bracket": [lo, hi],
                                           "at_breakpoint": {k: e.get(k) for k in _FIN_KEYS}}
    out["definition"] = ("instantaneous common price drop applied to every simulated path from session 1 (and executable "
                         "volume scaled as stated), at the approved exposure; bisection to 0.35pp")
    return out




# ---------------------------------------------------------------- market-model validity (F09)

MMV_HORIZONS = (1, 5, 20)
MMV_SPACING = 42           # sessions between decision dates of one instrument (no overlap at 20 sessions)
MMV_BASKETS = {"NGX": {"banks": ("GTCO", "ZENITHBANK", "ACCESSCORP", "UBA")},
               "US": {"tech": ("AAPL", "MSFT", "QQQ"), "mixed": ("SPY", "TLT", "XOM")}}


def mmv_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """F09: rolling-origin validation of the scenario model against what happened next.

    For every instrument with enough history and every decision date ``MMV_SPACING``
    sessions apart (the 20-session horizons of one instrument never overlap), the engine's
    scenario model is built on the data up to that date only and its simulated distribution
    is compared with the realised path that followed: multi-session returns, the worst
    drawdown, volume and no-trade sessions; baskets add the joint (portfolio) return and
    joint distress. No parameter is tuned on the outcome."""
    from app.simulations.config.official_validation_universe import (
        NGX_UNIVERSE,
        US_UNIVERSE,
    )
    universe = set(US_UNIVERSE if market == "US" else NGX_UNIVERSE)
    # This market's instruments only: the bar store holds both markets, and an instrument
    # evaluated under the other market's exchange, calendar and currency is not a test of
    # the model (the first mmv run made that error; its results are superseded).
    syms = sorted(s for s, b in bars_by_symbol.items() if s in universe and b and len(b) >= 400)
    all_market = {s: to_bar_dicts(market, s, bars_by_symbol[s], None, 1.0) for s in syms}
    groups: list[tuple[str, tuple[str, ...]]] = [(s, (s,)) for s in syms]
    groups += [(f"basket:{k}", v) for k, v in MMV_BASKETS[market].items() if all(s in syms for s in v)]
    out = []
    for name, members in groups:
        ref = bars_by_symbol[members[0]]
        dates = [b.timestamp.date() if hasattr(b.timestamp, "date") else b.timestamp for b in ref]
        for k in range(300, len(dates) - 25, MMV_SPACING):
            d = dates[k]
            refs = {s: [b for b in bars_by_symbol[s] if (b.timestamp.date() if hasattr(b.timestamp, "date")
                                                          else b.timestamp) <= d] for s in members}
            if not all(len(v) >= 300 for v in refs.values()):
                continue
            prices = {s: float(refs[s][-1].adjusted_close or refs[s][-1].close) for s in members}
            hs = [Holding(s, AssetType.ETF if s in US_ETF else AssetType.LISTED_EQUITY, 1e7 / len(members) / prices[s],
                          CCY[market], EXCH[market]) for s in members]
            full = {data_key(h): _full_rc2_bars(market, bars_by_symbol, h.asset_id) for h in hs}
            out.append({"kind": "mmv", "holdings": hs, "prices": prices, "origination": d, "rate": RATE[market],
                        "ccy": CCY[market], "market": market,
                        "bars_rc2": _rc2_bars(market, bars_by_symbol, hs, prices, None, d),
                        "future": {kk: [b for b in v if b["bar_date"] > d][:25] for kk, v in full.items()},
                        # The realised returns use one series: the full series' close at the decision date.
                        "anchor": {kk: [b for b in v if b["bar_date"] <= d][-1]["close"] for kk, v in full.items()},
                        "priors": priors_at(market, all_market, d), "group": f"mmv|{name}|{d}",
                        "labels": {"market": market, "name": name, "date": d.isoformat(), "members": list(members)}})
    return out


def run_mmv(t: dict[str, Any]) -> dict[str, Any]:
    import numpy as np

    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    base = {"group": t["group"], "labels": t["labels"], "engine": V3.ENGINE}
    pos = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    try:
        m = V3.build(pos, ContractTerms(annual_rate=t["rate"], tenor_days=30), LenderPolicy(), paths=2000,
                     build_surfaces=False, mode="admissible")
    except UnsupportedData as exc:
        return {**base, "unsupported": str(exc)[:200]}
    except ValueError as exc:
        return {**base, "error": str(exc)[:200]}
    keys = [i.key for i in m.ins]
    fut = {k: t["future"].get(k, []) for k in keys}
    hmax = max(MMV_HORIZONS)
    if not all(len(v) >= hmax for v in fut.values()):
        return {**base, "skipped": "fewer than 20 realised sessions after the decision date"}
    lv = m.sc.level                                               # (M, H+1, n), relative to the decision price
    adj0 = {k: float(t["anchor"][k]) for k in keys}

    def pit(sim: np.ndarray, x: float) -> float:
        return float((sim < x).mean() + 0.5 * (sim == x).mean())
    res: dict[str, Any] = {"instruments": {}}
    w = np.array([h.quantity * t["prices"][h.asset_id] for h in t["holdings"]], dtype=float)
    w = w / w.sum()
    real_port: dict[int, float] = {}
    sim_port: dict[int, np.ndarray] = {}
    for i, k in enumerate(keys):
        f = fut[k]
        r: dict[str, Any] = {}
        for h in MMV_HORIZONS:
            x = float(np.log(f[h - 1]["close"] / adj0[k]))
            s_ = np.log(np.maximum(lv[:, h, i], 1e-12))
            r[f"pit_{h}"] = pit(s_, x)
            r[f"realised_{h}"] = x
            real_port[h] = real_port.get(h, 0.0) + w[i] * (np.exp(x) - 1)
            sim_port[h] = sim_port.get(h, 0.0) + w[i] * (lv[:, h, i] - 1)
        path_real = np.log(np.array([b["close"] for b in f[:hmax]]) / adj0[k])
        path_sim = np.log(np.maximum(lv[:, 1:hmax + 1, i], 1e-12))
        r["pit_drawdown_20"] = pit(path_sim.min(axis=1), float(path_real.min()))
        vol_real = float(np.median([b["volume"] for b in f[:hmax] if b.get("volume_reported")] or [np.nan]))
        if np.isfinite(vol_real):
            r["pit_volume_median_20"] = pit(np.median(m.sc.volume[:, 1:hmax + 1, i], axis=1), vol_real)
        r["no_trade_share_real"] = float(np.mean([not b.get("volume_reported") or float(b["volume"]) <= 0
                                                 for b in f[:hmax]]))
        r["no_trade_share_sim"] = float(m.sc.susp[:, 1:hmax + 1, i].mean())
        res["instruments"][k] = r
    if len(keys) > 1:
        res["portfolio"] = {f"pit_{h}": pit(sim_port[h], real_port[h]) for h in MMV_HORIZONS}
        q05 = {i: np.quantile(lv[:, hmax, i], 0.05) for i in range(len(keys))}
        real_hits = sum(1 for i, k in enumerate(keys) if np.exp(res["instruments"][k]["realised_20"]) <= q05[i])
        sim_hits = np.stack([lv[:, hmax, i] <= q05[i] for i in range(len(keys))], axis=1).sum(axis=1)
        res["joint_distress"] = {"realised_members_below_own_5pct": real_hits,
                                 "p_sim_at_least_that_many": float((sim_hits >= real_hits).mean()),
                                 "p_sim_two_or_more": float((sim_hits >= 2).mean())}
    return {**base, **res, "paths": int(m.paths), "data_until": t["origination"].isoformat()}




# ---------------------------------------------------------------- search and surface independence (F07, F06)

def cert_tasks(market: str, bars_by_symbol: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """The src1q qualification cases (same data, dates and seeds)."""
    return [dict(t, kind="cert", group=t["group"].replace("src1q|", "cert|"))
            for t in src1_tasks(market, bars_by_symbol, "src1q")]


def run_cert(t: dict[str, Any]) -> dict[str, Any]:
    """F07: the search's largest feasible amount against a dense scan of the whole range
    (a feasible region the grid-and-bisection search missed would show as a larger dense
    amount). F06: the CRI capacity re-assessed on a model with fresh outer paths AND freshly
    built recovery surfaces (independent inner seeds), so the confirmation does not rest on
    the surfaces used to select it."""
    import time as _t

    from app.rc2.assess import LenderPolicy, Position
    from app.rc2.contract import ContractTerms
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    t0 = _t.perf_counter()
    base = {"group": t["group"], "labels": t["labels"], "engine": V3.ENGINE}
    econ = LC.Economics(funding_rate=0.20 if t["ccy"] == "NGN" else 0.05)
    pol, ap, lp = LC.Policy(), V3.Appetite(), LenderPolicy()
    try:
        m = _src1_model(t)
    except (UnsupportedData, ValueError) as exc:
        return {**base, "unsupported": str(exc)[:200]}
    d = V3.decision(m, ap, LC.Borrower(), pol, econ, lp, with_frontier=False, with_compare=False,
                    with_comparators=False)
    dense = V3.dense_check(m, ap, LC.Borrower(), pol, econ, d["risk_capacity_sup"], points=60)
    pos = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
    mi = V3.build(pos, ContractTerms(annual_rate=t["rate"]), lp, paths=V31_PATHS, seed=m.seed + 104729, cash=t["cash"],
                  liquidity=t["liquidity"], mode=t["mode"], surface_paths=V31_SURFACE_PATHS, inner_seed_offset=7)
    cri = float(d["cri_amount"])
    verified = d.get("cri_capacity_verified_amount")
    indep = None

    def assess(amount: float) -> dict[str, Any]:
        e = V3.evaluate(mi, amount, LC.Borrower(), pol, econ)
        chk = ap.check(e)
        cons = {k: {"value": v["value"], "limit": v["limit"], "ok": v["ok"], "monte_carlo_se": v.get("monte_carlo_se"),
                    "excess_z": ((v["value"] - v["limit"]) / v["monte_carlo_se"]) if v.get("monte_carlo_se") else None}
                for k, v in chk.items()}
        zs = [c["excess_z"] for c in cons.values() if c["excess_z"] is not None]
        return {"amount": amount, "confirmed": all(x["ok"] for x in chk.values()), "constraints": cons,
                "max_excess_z": max(zs) if zs else None,
                # Pre-specified F06 criterion (set before the v0.5.2 results): an amount chosen as
                # the largest that passes its own path sets sits at their boundary, so a further
                # independent estimate exceeds the limit about half the time by sampling noise
                # alone; a capacity that depends on its surfaces shows as an excess beyond 2 SE.
                "within_sampling_noise_2se": (max(zs) if zs else 0.0) <= 2.0}
    if cri > 0:
        # The capacity the engine reports as confirmed (v0.5.2: verified on rebuilt surfaces),
        # re-assessed on a third, separately built model; the raw in-sample amount is kept for
        # comparison with the v0.5.0 certification.
        indep = {"verified_capacity": assess(float(verified)) if verified else None,
                 "verified_capacity_amount": verified,
                 "in_sample_capacity": assess(cri),
                 "surface_fingerprints_differ": sorted(mi.surface_fingerprints.values())
                 != sorted(m.surface_fingerprints.values())}
    return {**base, "decision_status": d["decision_status"], "cri_amount": cri, "cri_ltv": d["cri_ltv"],
            "search": {"tolerance": (d.get("granularity") or {}).get("search_tolerance"),
                       "risk_capacity_sup": d["risk_capacity_sup"]},
            "dense_check": dense, "independent_surfaces": indep, "seconds": _t.perf_counter() - t0}


if __name__ == "__main__":      # last: every part's functions are defined above
    main()
