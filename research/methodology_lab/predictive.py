"""Predictive risk intelligence, phase 1 (protocol: docs/research/PREDICTIVE_RISK_PROTOCOL.md).

Per instrument, one decision every 5 sessions, nothing after the decision date used:

* liquidity deterioration: median volume over the next 10 sessions < half the trailing 60-session
  median (only where volume is reported over the whole window; NGX from 1 August 2025);
* extreme move: 10-session return < -2.33 x EWMA volatility x sqrt(10);
* volatility regime change: realised volatility over the next 21 sessions > 1.5 x the trailing
  66-session realised volatility;

and per market, correlation breakdown: average pairwise correlation over the next 21 sessions above
the trailing 126-session average by more than 0.20.

Models: the trailing 3-year frequency (what CRI assumes today), a 3-signal logistic regression and
gradient-boosted trees, walk-forward by calendar year (train before Y with a 21-session purge,
test on Y). Metrics: log loss, Brier, AUC, calibration error, with month-block bootstrap intervals
for the paired log-loss differences.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

import numpy as np

H_LIQ, H_EXT, H_REG, H_COR = 10, 10, 21, 21
STEP = 5
MIN_HIST = 260
TEST_YEARS = (2022, 2023, 2024, 2025, 2026)
PURGE_DAYS = 31            # 21 sessions, in calendar days (conservative)
NGX_VOLUME_FROM = date(2025, 8, 1)
BOOT = 1000
TARGETS = ("liquidity", "extreme_move", "vol_regime")
SIMPLE = ("vol_ratio", "volume_ratio", "dd66")


def _features(pre: dict[str, np.ndarray], vol: np.ndarray, i: int, mkt: dict[str, float]) -> dict[str, float]:
    from app.intelligence.benchmark import row_features
    base = row_features(pre, i, mkt.get("rv22", math.nan))
    v60 = np.median(vol[max(0, i - 59):i + 1])
    v5 = np.median(vol[max(0, i - 4):i + 1])
    out = {f"f{k}": float(x) for k, x in enumerate(base)}
    out.update({"vol_ratio": math.log((pre["rv5"][i] + 1e-6) / (pre["rv66"][i] + 1e-6)),
                "volume_ratio": math.log((v5 + 1.0) / (v60 + 1.0)), "dd66": float(pre["dd66"][i]),
                "mkt_vol_ratio": mkt.get("vol_ratio", math.nan), "mkt_volume_ratio": mkt.get("volume_ratio", math.nan),
                "dispersion": mkt.get("dispersion", math.nan)})
    return out


def panel(market: str, bars: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Instrument-level rows (features, targets, dates) and the market-level correlation rows."""
    from app.intelligence.benchmark import instrument_series
    series = {}
    for s, rows in bars.items():
        rows = [r for r in rows if r.get("adj_close") and r["adj_close"] > 0]
        if len(rows) < MIN_HIST + 30:
            continue
        pre = instrument_series(rows)
        if pre is None:
            continue
        vol = np.array([float(r["volume"] or 0.0) for r in rows])
        vok = np.array([bool(r.get("volume_reported", True)) and (market != "NGX" or r["date"] >= NGX_VOLUME_FROM)
                        for r in rows])
        series[s] = (rows, pre, vol, vok, {r["date"]: k for k, r in enumerate(rows)})
    # Market state per date (cross-section at the date).
    by_day: dict[date, list[tuple[float, float, float, float]]] = {}
    for rows, pre, vol, _vok, _ix in series.values():
        for i in range(70, len(rows)):
            v60 = np.median(vol[max(0, i - 59):i + 1])
            v5 = np.median(vol[max(0, i - 4):i + 1])
            r5 = float(np.sum(pre["r"][max(0, i - 4):i + 1]))
            by_day.setdefault(rows[i]["date"], []).append((float(pre["rv22"][i]), math.log(
                (pre["rv5"][i] + 1e-6) / (pre["rv66"][i] + 1e-6)), math.log((v5 + 1.0) / (v60 + 1.0)), r5))
    mstate: dict[date, dict[str, float]] = {}
    for d, xs in by_day.items():
        a = np.array(xs)
        mstate[d] = {"rv22": float(np.nanmedian(a[:, 0])), "vol_ratio": float(np.nanmedian(a[:, 1])),
                     "volume_ratio": float(np.nanmedian(a[:, 2])),
                     "dispersion": float(np.nanstd(a[:, 3])) if len(xs) > 2 else math.nan}
    rows_out: list[dict[str, Any]] = []
    for s, (rows, pre, vol, vok, _ix) in series.items():
        r = pre["r"]
        for i in range(MIN_HIST, len(rows) - H_REG - 1, STEP):
            d = rows[i]["date"]
            x = _features(pre, vol, i, mstate.get(d, {}))
            if not all(math.isfinite(v) for k, v in x.items() if k.startswith("f") or k in SIMPLE):
                continue
            ew = float(pre["ew"][i])
            y: dict[str, float] = {}
            if vok[max(0, i - 59):i + H_LIQ + 1].all():
                trail = np.median(vol[max(0, i - 59):i + 1])
                y["liquidity"] = float(trail > 0 and np.median(vol[i + 1:i + 1 + H_LIQ]) < 0.5 * trail)
            y["extreme_move"] = float(np.sum(r[i + 1:i + 1 + H_EXT]) < -2.33 * ew * math.sqrt(H_EXT))
            rv66 = float(pre["rv66"][i])
            if rv66 > 0:
                y["vol_regime"] = float(np.std(r[i + 1:i + 1 + H_REG]) > 1.5 * rv66)
            rows_out.append({"symbol": s, "day": d, "end": rows[min(len(rows) - 1, i + H_REG)]["date"], "x": x, "y": y})
    corr = _corr_rows(series)
    return {"market": market, "rows": rows_out, "corr": corr, "instruments": len(series)}


def _corr_rows(series: dict[str, Any]) -> list[dict[str, Any]]:
    days = sorted(set.intersection(*[set(ix) for (_r, _p, _v, _o, ix) in series.values()])) if len(series) > 2 else []
    if len(days) < 200:
        return []
    syms = list(series)
    R = np.array([[series[s][1]["r"][series[s][4][d]] for s in syms] for d in days])
    out = []

    def avgcorr(block: np.ndarray) -> float:
        c = np.corrcoef(block.T)
        n = c.shape[0]
        return float((c.sum() - n) / (n * (n - 1)))
    for i in range(126, len(days) - H_COR - 1, STEP):
        past, fut = R[i - 125:i + 1], R[i + 1:i + 1 + H_COR]
        if np.any(np.std(past, axis=0) == 0) or np.any(np.std(fut, axis=0) == 0):
            continue
        c_past, c_fut, c_21 = avgcorr(past), avgcorr(fut), avgcorr(R[i - 20:i + 1])
        vol_s = float(np.mean(np.std(R[i - 4:i + 1], axis=0)))
        vol_l = float(np.mean(np.std(past, axis=0)))
        x = {"corr_past": c_past, "corr_21": c_21, "corr_change": c_21 - c_past,
             "vol_ratio": math.log((vol_s + 1e-6) / (vol_l + 1e-6)),
             "mkt_ret5": float(np.mean(np.sum(R[i - 4:i + 1], axis=0))),
             "dispersion": float(np.std(np.sum(R[i - 4:i + 1], axis=0))),
             "volume_ratio": 0.0, "dd66": float(np.mean(np.sum(R[i - 65:i + 1], axis=0)))}
        out.append({"day": days[i], "end": days[i + H_COR], "x": x, "y": {"corr_breakdown": float(c_fut - c_past > 0.2)}})
    return out


# --------------------------------------------------------------------------- models and tests

def _baseline(train_y: np.ndarray, train_day: np.ndarray, test_day: np.ndarray) -> np.ndarray:
    """Trailing 3-year event frequency among completed decisions (CRI's unconditional view)."""
    order = np.argsort(train_day)
    td, ty = train_day[order], train_y[order]
    cs = np.concatenate([[0.0], np.cumsum(ty)])
    out = np.empty(test_day.size)
    for k, d in enumerate(test_day):
        hi = np.searchsorted(td, d - PURGE_DAYS, side="right")
        lo = np.searchsorted(td, d - 3 * 365, side="left")
        n = hi - lo
        out[k] = (cs[hi] - cs[lo] + 0.5) / (n + 1.0) if n > 0 else 0.5
    return np.clip(out, 1e-4, 1 - 1e-4)


def _logloss(y: np.ndarray, p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def _ece(y: np.ndarray, p: np.ndarray, bins: int = 10) -> float:
    edges = np.quantile(p, np.linspace(0, 1, bins + 1))
    idx = np.clip(np.searchsorted(edges, p, side="right") - 1, 0, bins - 1)
    e = 0.0
    for b in range(bins):
        mk = idx == b
        if mk.any():
            e += mk.mean() * abs(float(y[mk].mean()) - float(p[mk].mean()))
    return e


def _auc(y: np.ndarray, p: np.ndarray) -> float:
    from sklearn.metrics import roc_auc_score
    return float(roc_auc_score(y, p)) if 0 < y.sum() < y.size else math.nan


def walk_forward(rows: list[dict[str, Any]], target: str, train_rows: list[dict[str, Any]] | None = None
                 ) -> dict[str, Any] | None:
    """Yearly walk-forward for one target. ``train_rows`` (transfer) replaces the training pool."""
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    data = [r for r in rows if target in r["y"]]
    pool = [r for r in (train_rows if train_rows is not None else rows) if target in r["y"]]
    if len(data) < 200:
        return None
    keys = sorted(data[0]["x"])
    X = np.array([[r["x"].get(k, math.nan) for k in keys] for r in data], dtype=float)
    y = np.array([r["y"][target] for r in data])
    day = np.array([r["day"].toordinal() for r in data])
    PX = np.array([[r["x"].get(k, math.nan) for k in keys] for r in pool], dtype=float)
    py = np.array([r["y"][target] for r in pool])
    pend = np.array([r["end"].toordinal() for r in pool])
    simple_ix = [keys.index(k) for k in SIMPLE if k in keys]
    preds = {"baseline": np.full(y.size, np.nan), "simple": np.full(y.size, np.nan),
             "challenger": np.full(y.size, np.nan)}
    years = np.array([date.fromordinal(int(d)).year for d in day])
    for Y in TEST_YEARS:
        te = years == Y
        cut = date(Y, 1, 1).toordinal() - PURGE_DAYS
        tr = pend < cut
        if te.sum() == 0 or tr.sum() < 200 or py[tr].sum() < 10:
            continue
        preds["baseline"][te] = _baseline(py[tr], pend[tr], day[te])
        if simple_ix:
            sm = make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000))
            sx = PX[tr][:, simple_ix]
            ok = np.all(np.isfinite(sx), axis=1)
            sm.fit(sx[ok], py[tr][ok])
            tx = np.nan_to_num(X[te][:, simple_ix])
            preds["simple"][te] = sm.predict_proba(tx)[:, 1]
        gb = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.05, max_depth=3, min_samples_leaf=50,
                                            random_state=7)
        cols = np.any(np.isfinite(PX[tr]), axis=0)      # a feature never observed in training is dropped
        gb.fit(PX[tr][:, cols], py[tr])
        preds["challenger"][te] = gb.predict_proba(X[te][:, cols])[:, 1]
    mask = np.all([np.isfinite(v) for v in preds.values()], axis=0)
    if mask.sum() < 100:
        return None
    y_t, d_t = y[mask], day[mask]
    out: dict[str, Any] = {"target": target, "test_rows": int(mask.sum()), "events": int(y_t.sum()),
                           "event_rate": float(y_t.mean()), "models": {}}
    ll = {}
    for name, p in preds.items():
        pt = np.clip(p[mask], 1e-4, 1 - 1e-4)
        ll[name] = _logloss(y_t, pt)
        out["models"][name] = {"log_loss": float(ll[name].mean()), "brier": float(np.mean((pt - y_t) ** 2)),
                               "auc": _auc(y_t, pt), "calibration_error": _ece(y_t, pt)}
    months = np.array([date.fromordinal(int(d)).year * 12 + date.fromordinal(int(d)).month for d in d_t])
    um = np.unique(months)
    rng = np.random.default_rng(1208)
    groups = {m: np.nonzero(months == m)[0] for m in um}
    for other in ("baseline", "simple"):
        diff = ll["challenger"] - ll[other]
        bs = []
        for _ in range(BOOT):
            pick = np.concatenate([groups[m] for m in rng.choice(um, size=um.size, replace=True)])
            bs.append(float(diff[pick].mean()))
        out[f"challenger_minus_{other}"] = {"log_loss": float(diff.mean()),
                                            "ci95": [float(np.quantile(bs, 0.025)), float(np.quantile(bs, 0.975))]}
    by_year = {}
    for Y in TEST_YEARS:
        k = (np.array([date.fromordinal(int(d)).year for d in d_t]) == Y)
        if k.sum():
            by_year[str(Y)] = {"rows": int(k.sum()), "events": int(y_t[k].sum()),
                               **{n: float(ll[n][k].mean()) for n in ll}}
    out["by_year"] = by_year
    c = out["models"]["challenger"]
    out["verdict"] = {
        "beats_baseline": out["challenger_minus_baseline"]["ci95"][1] < 0,
        "beats_simple": out["challenger_minus_simple"]["ci95"][1] < 0,
        "auc_ok": bool(c["auc"] >= 0.60),
        "calibrated": bool(c["calibration_error"] <= max(0.02, out["models"]["baseline"]["calibration_error"])),
        "enough_events": bool(out["events"] >= 50)}
    out["verdict"]["passes"] = all(out["verdict"].values())
    return out


def study(market: str, bars: dict[str, list[dict[str, Any]]],
          transfer_bars: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    pn = panel(market, bars)
    res: dict[str, Any] = {"market": market, "instruments": pn["instruments"], "rows": len(pn["rows"]),
                           "targets": {}}
    for tg in TARGETS:
        res["targets"][tg] = walk_forward(pn["rows"], tg)
    res["targets"]["corr_breakdown"] = walk_forward(pn["corr"], "corr_breakdown") if pn["corr"] else None
    if transfer_bars:
        tp = panel("US", transfer_bars)
        res["transfer_from_US"] = {tg: walk_forward(pn["rows"], tg, train_rows=tp["rows"]) for tg in TARGETS}
    return res
