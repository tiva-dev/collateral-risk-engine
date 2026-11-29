"""Market-process validation against held-out history (review #71 §3).

For an instrument and a set of origination dates, the scenario process is estimated from
data on or before each date (exactly as ``engine.build`` does) and simulated forward. The
realised history after the date is the held-out outcome. Out-of-time relative to the
estimate; previously examined (category A) data, never locked data. For each statistic
the probability integral transform PIT = P_sim(stat <= realised) is recorded. Across dates,
a calibrated process gives uniform PITs. The financially relevant checks are the lower
tails: the share of realised drawdowns and cumulative returns below the simulated 5% and
10% quantiles should be about 5% and 10%. Every process variant is simulated with **common
randomness** (the same generator seed per date), so differences between variants come from
the process and not from Monte Carlo noise. Overlapping windows are dependent: the
calibration statistics are descriptive, with that caveat stated in every output.

Statistics over the horizon ``h`` sessions:
- ``cum_return``: log price change;
- ``max_drawdown``: worst peak-to-trough fall of the close;
- ``realised_vol``: standard deviation of daily log returns;
- ``limit_down_run``: longest run of consecutive closes at the lower price limit;
- ``limit_down_share``: share of sessions closing at the lower limit;
- ``mean_log_volume``: mean log(volume / median) on sessions with volume;
- ``vol_volume_corr``: correlation of |return| and log volume.

Pre-declared selection rule (recorded before results are seen, in
``docs/research/PROCESS_VALIDATION.md``): the default process changes only if the base
process fails lower-tail calibration of drawdown or cumulative return and an alternative
passes on the same dates. The DANGCEM LTV is never a criterion.
"""
from __future__ import annotations

import math
from datetime import date
from typing import Any

import numpy as np

VARIANTS: dict[str, dict[str, Any]] = {
    "base": {},
    "no_carry": {"carry": False},
    "no_variance_ratio": {"vr_scaling": False},
    "no_carry_no_variance_ratio": {"carry": False, "vr_scaling": False},
    "centered_residuals": {"z_mode": "centered"},
    "raw_returns": {"z_mode": "raw"},
    "ewma_without_reversion": {"vol_dynamics": "ewma"},
    "constant_volatility": {"vol_dynamics": "constant"},
    "limit_down_zero_volume": {"limit_volume": "zero"},
}
STATS = ("cum_return", "max_drawdown", "realised_vol", "limit_down_run", "limit_down_share", "mean_log_volume",
         "vol_volume_corr")
LOWER_TAIL_STATS = ("cum_return", "max_drawdown")


def _longest_run(mask: np.ndarray) -> np.ndarray:
    """Longest run of True along the last axis."""
    run = np.zeros(mask.shape[:-1])
    best = np.zeros(mask.shape[:-1])
    for k in range(mask.shape[-1]):
        run = np.where(mask[..., k], run + 1, 0)
        best = np.maximum(best, run)
    return best


def path_stats(level: np.ndarray, volume: np.ndarray, median_volume: float, limit: float | None) -> dict[str, np.ndarray]:
    """level: (M, h+1) price path from 1; volume: (M, h+1) (index 0 unused)."""
    lr = np.diff(np.log(np.maximum(level, 1e-300)), axis=1)
    peak = np.maximum.accumulate(level, axis=1)
    dd = (level / peak - 1).min(axis=1)
    dn = lr <= (math.log(1 - limit) + 0.0025) if limit else np.zeros_like(lr, dtype=bool)
    v = volume[:, 1:]
    pos: np.ndarray = np.asarray(v > 0, dtype=bool)
    lv = np.where(pos, np.log(np.maximum(v, 1e-300) / max(median_volume, 1e-300)), np.nan)
    has_any: np.ndarray = np.asarray(pos.any(axis=1), dtype=bool).reshape(-1, 1)
    mlv = np.nanmean(np.where(has_any, lv, 0.0), axis=1)
    a = np.abs(lr)
    corr = np.full(lr.shape[0], np.nan)
    for i in range(lr.shape[0]):
        ok = pos[i]
        if ok.sum() >= 10 and a[i, ok].std() > 0 and np.nanstd(lv[i, ok]) > 0:
            corr[i] = float(np.corrcoef(a[i, ok], lv[i, ok])[0, 1])
    return {"cum_return": lr.sum(axis=1), "max_drawdown": dd, "realised_vol": lr.std(axis=1, ddof=1),
            "limit_down_run": _longest_run(dn), "limit_down_share": dn.mean(axis=1), "mean_log_volume": mlv,
            "vol_volume_corr": corr}


def realised(bars_after: list[dict[str, Any]], p0: float, h: int, median_volume: float, limit: float | None
             ) -> dict[str, float] | None:
    rows = bars_after[:h]
    if len(rows) < h:
        return None
    lv = np.array([1.0] + [float(b["close"]) / p0 for b in rows])[None, :]
    vol = np.array([0.0] + [float(b["volume"]) if b.get("volume_source") in ("observed", "observed_no_trade")
                            else np.nan for b in rows])[None, :]
    vol = np.where(np.isnan(vol), 0.0, vol)
    st = path_stats(lv, vol, median_volume, limit)
    return {k: float(v[0]) for k, v in st.items()}


def pit(sim: np.ndarray, x: float, rng: np.random.Generator) -> float | None:
    s = sim[np.isfinite(sim)]
    if not s.size or not math.isfinite(x):
        return None
    lo, hi = float((s < x).mean()), float((s <= x).mean())
    return lo + (hi - lo) * float(rng.random())       # randomised for ties (discrete statistics)


def calibrate(position_factory: Any, symbol: str, bars_all: list[dict[str, Any]], dates: list[date], h: int = 63,
              paths: int = 500, variants: dict[str, dict[str, Any]] | None = None, seed: int = 7) -> dict[str, Any]:
    """``position_factory(d)`` returns ``(Position, ContractTerms, LenderPolicy)`` with bars on or
    before d (the same inputs as an admissible assessment); ``bars_all``: the instrument's engine
    bars including those after the dates (the held-out outcomes)."""
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as E
    from app.rc2.v3.scenarios import simulate
    variants = variants or VARIANTS
    rng_pit = np.random.default_rng(seed + 1)
    rows: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for d in dates:
        pos, c, lp = position_factory(d)
        try:
            m = E.build(pos, c, lp, paths=10, build_surfaces=False)
        except UnsupportedData as exc:
            excluded.append({"date": d.isoformat(), "reason": str(exc)[:200]})
            continue
        except ValueError as exc:
            excluded.append({"date": d.isoformat(), "reason": str(exc)[:200]})
            continue
        ins = m.ins[0]
        after = [b for b in bars_all if b["bar_date"] > d]
        p0 = next(float(b["close"]) for b in reversed(bars_all) if b["bar_date"] <= d)
        act = realised(after, p0, h, ins.vol.median_volume, ins.limit)
        if act is None:
            excluded.append({"date": d.isoformat(), "reason": f"fewer than {h} sessions after the date"})
            continue
        row: dict[str, Any] = {"date": d.isoformat(), "realised": act, "pit": {}, "sim_quantiles": {}}
        for name, proc in variants.items():
            sc = simulate(m.ins, paths, h, np.random.default_rng(seed + d.toordinal()), lam=m.surface_args["lam"],
                          **{"limit_volume": "empirical", "carry": True, **proc})
            st = path_stats(sc.level[:, :, 0], sc.volume[:, :, 0], ins.vol.median_volume, ins.limit)
            row["pit"][name] = {k: pit(v, act[k], rng_pit) for k, v in st.items()}
            row["sim_quantiles"][name] = {k: [float(np.nanquantile(st[k], q)) for q in (0.05, 0.1, 0.5, 0.9, 0.95)]
                                          for k in ("cum_return", "max_drawdown", "realised_vol")}
        rows.append(row)
    return {"symbol": symbol, "horizon_sessions": h, "paths": paths, "dates_evaluated": len(rows),
            "excluded_dates": excluded, "rows": rows, "summary": summarise(rows, list(variants)),
            "caveat": "overlapping windows are dependent; previously examined data (category A), out-of-time "
                      "relative to each estimate; not validation evidence for RC1"}


def summarise(rows: list[dict[str, Any]], variants: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for v in variants:
        sv: dict[str, Any] = {}
        for k in STATS:
            p = np.array([r["pit"][v][k] for r in rows if r["pit"][v].get(k) is not None], dtype=float)
            if not p.size:
                continue
            ks = float(np.max(np.abs(np.sort(p) - (np.arange(1, p.size + 1) - 0.5) / p.size)))
            sv[k] = {"n": int(p.size), "mean_pit": float(p.mean()), "ks": ks,
                     "below_5pct": float((p < 0.05).mean()), "below_10pct": float((p < 0.10).mean()),
                     "above_95pct": float((p > 0.95).mean()), "central_90_coverage": float(((p >= 0.05) & (p <= 0.95)).mean())}
        out[v] = sv
    return out
