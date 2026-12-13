"""Stablecoins: the de-peg method and its tests (docs/research/STABLECOIN_DEPEG_PROTOCOL.md,
fixed 10 December 2026 before any result).

Data are fetched from public endpoints (no account) and cut at the examined-through boundary.
Every quantity used on a date comes only from data before that date.
"""
from __future__ import annotations

import bisect
import json
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np

BOUNDARY = datetime(2026, 11, 26, tzinfo=UTC)          # examined through 25 November 2026
START = datetime(2021, 1, 1, tzinfo=UTC)
COST = 0.005
H_DAYS = 5
TERM_DAYS = 30
SELL_BARS = 4                                         # one hour of 15-minute bars
BAR = 900
REFERENCE = ("USDT", "USDC")
DEPEGS = {"USDT May 2022": (datetime(2022, 5, 9, tzinfo=UTC), datetime(2022, 5, 15, tzinfo=UTC)),
          "USDC March 2023": (datetime(2023, 3, 10, tzinfo=UTC), datetime(2023, 3, 14, tzinfo=UTC))}


def _get(url: str, tries: int = 4) -> Any:
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cri-research/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(2 * (i + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if i < tries - 1:
                time.sleep(2 * (i + 1))
                continue
            raise
    return None


def coinbase_15m(product: str, start: datetime, end: datetime) -> list[tuple[int, float, float, float, float]]:
    out: dict[int, tuple[int, float, float, float, float]] = {}
    t = int(start.timestamp())
    stop = int(end.timestamp())
    while t < stop:
        z = min(t + 300 * BAR, stop)
        rows = _get(f"https://api.exchange.coinbase.com/products/{product}/candles?granularity={BAR}&start={t}&end={z - 1}")
        for r in rows or []:
            out[int(r[0])] = (int(r[0]), float(r[3]), float(r[2]), float(r[1]), float(r[4]))   # ts, o, h, l, c
        t = z
        time.sleep(0.12)
    return [out[k] for k in sorted(out)]


def bitstamp_15m(pair: str, start: datetime, end: datetime) -> list[tuple[int, float, float, float, float]]:
    out: dict[int, tuple[int, float, float, float, float]] = {}
    t = int(start.timestamp())
    stop = int(end.timestamp())
    while t < stop:
        d = _get(f"https://www.bitstamp.net/api/v2/ohlc/{pair}/?step={BAR}&limit=1000&start={t}")
        rows = ((d or {}).get("data") or {}).get("ohlc") or []
        for r in rows:
            ts = int(r["timestamp"])
            if ts < stop:
                out[ts] = (ts, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]))
        t = (max(int(r["timestamp"]) for r in rows) + BAR) if rows else t + 1000 * BAR
        time.sleep(0.25)
    return [out[k] for k in sorted(out)]


def okx_15m(inst: str, start: datetime, end: datetime) -> list[tuple[int, float, float, float, float]]:
    out: dict[int, tuple[int, float, float, float, float]] = {}
    after = int(end.timestamp() * 1000)
    lo = int(start.timestamp() * 1000)
    while after > lo:
        d = _get(f"https://www.okx.com/api/v5/market/history-candles?instId={inst}&bar=15m&after={after}&limit=100")
        rows = (d or {}).get("data") or []
        if not rows:
            break
        for r in rows:
            ts = int(r[0]) // 1000
            out[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        after = min(int(r[0]) for r in rows)
        time.sleep(0.11)
    return [out[k] for k in sorted(out) if k >= lo // 1000]


def kraken_daily(pair: str) -> list[tuple[int, float, float, float, float]]:
    d = _get(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=1440")
    res = (d or {}).get("result") or {}
    rows = next((v for k, v in res.items() if k != "last"), [])
    return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows
            if int(r[0]) < int(BOUNDARY.timestamp())]


class Series:
    def __init__(self, bars: list[tuple[int, float, float, float, float]]) -> None:
        a = np.array(bars, dtype=float) if bars else np.zeros((0, 5))
        self.ts, self.o, self.h, self.lo, self.c = (a[:, i] for i in range(5))

    def __len__(self) -> int:
        return len(self.ts)

    def idx(self, t: float) -> int:
        return int(np.searchsorted(self.ts, t, side="left"))


def hour_falls(s: Series) -> list[tuple[float, float]]:
    """(end time, fall) for every bar: the lowest low over the next four bars within the hour,
    relative to the bar's close."""
    out = []
    n = len(s)
    for i in range(n - 1):
        j = i + 1
        lo = np.inf
        while j < n and j <= i + SELL_BARS and s.ts[j] <= s.ts[i] + SELL_BARS * BAR:
            lo = min(lo, s.lo[j])
            j += 1
        if np.isfinite(lo) and s.c[i] > 0:
            out.append((s.ts[i] + SELL_BARS * BAR, lo / s.c[i] - 1.0))
    return out


def day_windows(s: Series, days: int = H_DAYS) -> list[tuple[float, float, float]]:
    """(start time, end time, lowest low over the next ``days`` days ÷ the price at 00:00 UTC − 1)."""
    if not len(s):
        return []
    out = []
    d0 = datetime.fromtimestamp(s.ts[0], UTC).date() + timedelta(days=1)
    d1 = datetime.fromtimestamp(s.ts[-1], UTC).date() - timedelta(days=days)
    d = d0
    while d <= d1:
        t = datetime.combine(d, datetime.min.time(), tzinfo=UTC).timestamp()
        i = s.idx(t)
        k = s.idx(t + days * 86400)
        if 0 < i < k and s.ts[i - 1] >= t - 6 * 3600:
            p0 = s.c[i - 1]
            out.append((t, t + days * 86400, float(np.min(s.lo[i:k]) / p0 - 1.0)))
        d += timedelta(days=1)
    return out


class Method:
    """D(t) and B(t) from the reference class, using only windows that ended before t."""

    def __init__(self, ref: dict[str, Series]) -> None:
        falls = sorted(f for s in ref.values() for f in hour_falls(s))
        self.f_end = [f[0] for f in falls]
        self.f_cummin = list(np.minimum.accumulate([f[1] for f in falls])) if falls else []
        wins = sorted((w[1], w[2]) for s in ref.values() for w in day_windows(s))
        self.w_end = [w[0] for w in wins]
        self.w_val = [w[1] for w in wins]

    def D(self, t: float) -> float | None:
        i = bisect.bisect_left(self.f_end, t)
        return float(self.f_cummin[i - 1]) if i > 0 else None

    def B(self, t: float, own: list[tuple[float, float, float]] | None = None) -> float | None:
        i = bisect.bisect_left(self.w_end, t)
        if i < 100:
            return None
        b = float(np.percentile(self.w_val[:i], 1))
        if own:
            ov = [w[2] for w in own if w[1] < t]
            if len(ov) >= 100:
                b = min(b, float(np.percentile(ov, 1)))
        return b

    def levels(self, t: float, own: list[tuple[float, float, float]] | None = None) -> tuple[float, float] | None:
        d, b = self.D(t), self.B(t, own)
        if d is None or b is None:
            return None
        s = (1 + d) * (1 - COST)
        return s, s * (1 + b)


def calibration(m: Method, s: Series) -> dict[str, Any]:
    wins = day_windows(s)
    if not wins:
        return {"dates": 0}
    first = s.ts[0] + 180 * 86400
    dates, exc, rows = 0, 0, []
    for k, (t, _end, rel) in enumerate(wins):
        if t < first or k % H_DAYS:
            continue
        b = m.B(t, wins)
        if b is None:
            continue
        dates += 1
        if rel < b:
            exc += 1
            rows.append({"date": datetime.fromtimestamp(t, UTC).date().isoformat(), "real": rel, "bad_case": b})
    return {"dates": dates, "exceeded": exc, "rate": exc / dates if dates else None, "exceedances": rows[:40]}


def replay(m: Method, s: Series, own_windows: bool = True) -> dict[str, Any]:
    wins = day_windows(s) if own_windows else None
    if not len(s):
        return {"loans": 0}
    first = s.ts[0] + 180 * 86400
    end = s.ts[-1] - TERM_DAYS * 86400
    loans = []
    t = datetime.fromtimestamp(first, UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + 86400
    while t <= end:
        lv = m.levels(t, wins)
        i = s.idx(t)
        if lv is None or i == 0 or i >= len(s):
            t += 86400
            continue
        sale_ltv, ltv0 = lv
        p0 = s.c[i - 1]
        debt = ltv0 * p0
        k = s.idx(t + TERM_DAYS * 86400)
        c = s.c[i:k]
        trig = np.nonzero(debt / np.maximum(c, 1e-12) >= sale_ltv)[0]
        rec = {"start": datetime.fromtimestamp(t, UTC).date().isoformat(), "ltv0": ltv0, "sale_ltv": sale_ltv,
               "sold": False, "loss": 0.0}
        if len(trig):
            j = i + int(trig[0])
            jj = [x for x in range(j + 1, min(j + 1 + SELL_BARS, len(s))) if s.ts[x] <= s.ts[j] + SELL_BARS * BAR]
            px = float(np.min(s.lo[jj])) if jj else float(s.c[j])
            proceeds = px * (1 - COST)
            rec.update({"sold": True, "sold_at": datetime.fromtimestamp(s.ts[j], UTC).isoformat(),
                        "loss": max(0.0, (debt - proceeds) / debt)})
        rec["during_depeg"] = [n for n, (a, z) in DEPEGS.items() if t < z.timestamp() and t + TERM_DAYS * 86400 > a.timestamp()]
        loans.append(rec)
        t += 86400
    lost = [x for x in loans if x["loss"] > 0]
    dep = [x for x in loans if x["during_depeg"]]
    return {"loans": len(loans), "lost": len(lost), "lost_share": len(lost) / len(loans) if loans else None,
            "max_loss": max((x["loss"] for x in loans), default=0.0), "sold": sum(1 for x in loans if x["sold"]),
            "depeg_loans": len(dep), "depeg_losses": sum(1 for x in dep if x["loss"] > 0),
            "worst": sorted(lost, key=lambda x: -x["loss"])[:15],
            "ltv0_by_month": {x["start"][:7]: round(x["ltv0"], 4) for x in loans[::30]},
            "mean_ltv0": float(np.mean([x["ltv0"] for x in loans])) if loans else None}


def verdict(cal: dict[str, Any], rep: dict[str, Any]) -> dict[str, Any]:
    if (cal.get("dates") or 0) < 50 or (rep.get("loans") or 0) < 50:
        return {"tested": False, "reason": "fewer than 50 test dates"}
    t1 = cal["rate"] <= 0.02
    t2 = rep["lost_share"] <= 0.005 and rep["max_loss"] <= 0.10 and rep["depeg_losses"] == 0
    return {"tested": True, "bad_case_check": "pass" if t1 else "fail", "replay": "pass" if t2 else "fail",
            "passes": t1 and t2}


def run() -> dict[str, Any]:
    t0 = time.time()
    data: dict[str, Series] = {}
    notes: dict[str, Any] = {}
    data["USDT"] = Series(coinbase_15m("USDT-USD", datetime(2021, 5, 1, tzinfo=UTC), BOUNDARY))
    data["USDC"] = Series(bitstamp_15m("usdcusd", START, BOUNDARY))
    data["USDG"] = Series(bitstamp_15m("usdgusd", datetime(2024, 11, 1, tzinfo=UTC), BOUNDARY))
    for k, s in data.items():
        notes[k] = {"bars": len(s), "first": datetime.fromtimestamp(s.ts[0], UTC).isoformat() if len(s) else None,
                    "last": datetime.fromtimestamp(s.ts[-1], UTC).isoformat() if len(s) else None,
                    "min_low": float(np.min(s.lo)) if len(s) else None}
        print(f"depeg data {k}: {json.dumps(notes[k])}", flush=True)
    ousd = kraken_daily("OUSDUSD")
    notes["OUSD"] = {"daily_bars": len(ousd), "min_low": min((r[3] for r in ousd), default=None),
                     "first": datetime.fromtimestamp(ousd[0][0], UTC).date().isoformat() if ousd else None}
    m = Method({k: data[k] for k in REFERENCE})
    out: dict[str, Any] = {"data": notes, "results": {}}
    for k in ("USDT", "USDC", "USDG"):
        cal = calibration(m, data[k])
        rep = replay(m, data[k])
        out["results"][k] = {"bad_case_check": cal, "replay": rep, "verdict": verdict(cal, rep)}
        print(f"depeg {k}: {json.dumps({'cal': {x: cal.get(x) for x in ('dates', 'exceeded', 'rate')}, 'rep': {x: rep.get(x) for x in ('loans', 'lost', 'max_loss', 'sold', 'depeg_loans', 'depeg_losses', 'mean_ltv0')}, 'verdict': out['results'][k]['verdict']}, default=str)}", flush=True)
    # Reported cross-check: USDC's March 2023 window priced from OKX (USDC-USDT x USDT-USD).
    try:
        a, z = datetime(2023, 1, 15, tzinfo=UTC), datetime(2023, 5, 15, tzinfo=UTC)
        okx = okx_15m("USDC-USDT", a, z)
        usdt = {int(t): c for t, c in zip(data["USDT"].ts, data["USDT"].c, strict=True)}
        cross = [(t, o * usdt[t], h * usdt[t], lo * usdt[t], c * usdt[t]) for (t, o, h, lo, c) in okx if t in usdt]
        cs = Series(cross)
        r = replay(m, cs, own_windows=False)
        out["usdc_okx_cross_check"] = {"bars": len(cs), "min_low": float(np.min(cs.lo)) if len(cs) else None,
                                       "replay": {x: r.get(x) for x in ("loans", "lost", "max_loss", "sold",
                                                                         "depeg_loans", "depeg_losses", "worst")}}
    except Exception as exc:  # noqa: BLE001 - a reported cross-check, not a test
        out["usdc_okx_cross_check"] = {"error": str(exc)[:300]}
    out["d_over_time"] = {datetime.fromtimestamp(t, UTC).date().isoformat(): m.D(t) for t in
                          (datetime(y, mo, 1, tzinfo=UTC).timestamp() for y in range(2021, 2027) for mo in (1, 7))}
    out["seconds"] = time.time() - t0
    return out


if __name__ == "__main__":
    print(json.dumps(run(), default=str)[:5000])
