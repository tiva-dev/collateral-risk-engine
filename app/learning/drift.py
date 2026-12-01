"""Ongoing model validity (F55): assumption drift of the market inputs the engine depends
on, between the long estimation window and recent sessions.

The engine re-estimates volatility, volume and dependence at every decision (automatic
estimation of changing conditions). Drift beyond the stated bands does not change the
methodology automatically: it is recorded in the governance stream for human review, which
alone may promote a materially different methodology (four-eyes, signed approval)."""

from __future__ import annotations

import math
from datetime import date
from typing import Any

import numpy as np

BANDS = {"volatility_ratio": (0.5, 2.0), "volume_ratio": (0.33, 3.0), "correlation_change": (-0.3, 0.3)}


def _returns(rows: list[dict[str, Any]]) -> np.ndarray:
    px = np.array([float(r.get("adj_close") or r["close"]) for r in rows if (r.get("adj_close") or r.get("close"))])
    return np.diff(np.log(px)) if px.size > 1 else np.zeros(0)


def assumption_drift(market: str, as_of: date, symbols: list[str], long: int = 250, recent: int = 20
                     ) -> dict[str, Any]:
    from app.lab import data as labdata
    bars = labdata.dataset(market)["bars"]
    out: dict[str, Any] = {"market": market, "as_of": as_of.isoformat(), "windows": {"long": long, "recent": recent},
                           "bands": BANDS, "instruments": {}, "pairs": {}}
    rets: dict[str, np.ndarray] = {}
    for s in symbols:
        rows = [r for r in bars.get(s, []) if r["date"] <= as_of]
        r = _returns(rows[-(long + 1):])
        rets[s] = r
        if r.size < recent + 2:
            out["instruments"][s] = {"status": "insufficient history"}
            continue
        v_long, v_recent = float(np.std(r)), float(np.std(r[-recent:]))
        vols = [float(x["volume"]) for x in rows[-long:] if x.get("volume")]
        vr = (float(np.median(vols[-recent:])) / float(np.median(vols))) if len(vols) > recent and np.median(vols) > 0 \
            else None
        ratio = v_recent / v_long if v_long > 0 else None
        flags = []
        if ratio is not None and not BANDS["volatility_ratio"][0] <= ratio <= BANDS["volatility_ratio"][1]:
            flags.append("volatility")
        if vr is not None and not BANDS["volume_ratio"][0] <= vr <= BANDS["volume_ratio"][1]:
            flags.append("volume")
        out["instruments"][s] = {"volatility_long_daily": v_long, "volatility_recent_daily": v_recent,
                                 "volatility_ratio": ratio, "volume_ratio": vr, "drift": flags}
    syms = [s for s in symbols if rets.get(s) is not None and rets[s].size >= 60]
    for i, a in enumerate(syms):
        for b in syms[i + 1:]:
            n = min(rets[a].size, rets[b].size)
            if n < 60:
                continue
            ra, rb = rets[a][-n:], rets[b][-n:]
            c_long = float(np.corrcoef(ra, rb)[0, 1])
            c_recent = float(np.corrcoef(ra[-60:], rb[-60:])[0, 1])
            d = c_recent - c_long
            out["pairs"][f"{a}/{b}"] = {"correlation_long": c_long, "correlation_recent_60": c_recent, "change": d,
                                        "drift": not (BANDS["correlation_change"][0] <= d
                                                      <= BANDS["correlation_change"][1]) if math.isfinite(d) else None}
    out["material_drift"] = sorted([f"{s}:{f}" for s, v in out["instruments"].items() for f in v.get("drift", [])]
                                   + [p for p, v in out["pairs"].items() if v.get("drift")])
    out["governance"] = ("automatic re-estimation at every decision; material drift is recorded for human review; "
                         "methodology changes need signed four-eyes promotion")
    return out
