"""Engine bars with the volume evidence kept explicit (RC2).

Each session's volume is one of:

* ``observed``           provider reported a volume and it is positive;
* ``observed_no_trade``  provider reported the volume field and it is zero: a genuine
                         session without trades, which is evidence about execution;
* ``missing``            the volume is absent or unreported (for NGX, every session
                         before 1 August 2025): no evidence either way;
* ``assumption_liq<N>d`` a stated scenario, never evidence: the position sells in N
                         sessions at 10% of volume, applied only where the volume is
                         missing and only when the caller asks for it.

RC1's validation conversion treated a reported zero as missing; RC2 does not.
"""
from __future__ import annotations

from datetime import date
from typing import Any

NGX_VOLUME_FROM = date(2025, 8, 1)
EVIDENCE_SOURCES = ("observed", "observed_no_trade")


def adjustment_factor(rows: list[dict[str, Any]], anchor: date | None) -> float:
    """Point-in-time anchor (F10): the provider's adjusted closes embed corporate actions up
    to the END of the dataset, so their level at an earlier decision date is not a traded
    price. Rescaling the adjusted series by actual/adjusted at the decision date keeps every
    return (corporate actions adjusted) and makes the decision-date level the actual traded
    close, compatible with unadjusted quantities and volumes."""
    ref = None
    for r in rows:
        if anchor is None or r["date"] <= anchor:
            ref = r
        else:
            break
    if ref is None:
        return 1.0
    adj, close = ref.get("adj_close"), ref.get("close")
    if not adj or not close:
        return 1.0
    return float(close) / float(adj)


def engine_bars(market: str, rows: list[dict[str, Any]], assume_sessions: int | None, position_value: float,
                volume_multiplier: float = 1.0, anchor: date | None = None) -> list[dict[str, Any]]:
    """rows: {"date", "open", "high", "low", "close", "adj_close", "volume", "volume_reported"}.

    Prices: the corporate-action-adjusted series (returns comparable across actions),
    anchored so that the level at ``anchor`` (default: the last row) is the ACTUAL traded
    close (``adjustment_factor``). Open/high/low are adjusted by the same per-row factor as
    the close. ``close_actual`` keeps the unadjusted traded close of every row."""
    out = []
    k = adjustment_factor(rows, anchor)
    for r in rows:
        d = r["date"]
        raw_close = float(r["close"]) if r.get("close") else float(r.get("adj_close") or 0.0)
        a = (float(r["adj_close"]) / raw_close) if (r.get("adj_close") and raw_close) else 1.0
        close = raw_close * a * k
        raw = r.get("volume")
        reported = bool(r.get("volume_reported", raw is not None)) and raw is not None \
            and not (market == "NGX" and d < NGX_VOLUME_FROM)
        vol = float(raw or 0.0) * volume_multiplier if reported else 0.0
        if reported:
            src = "observed" if vol > 0 else "observed_no_trade"
        elif assume_sessions:
            vol = position_value / close / (assume_sessions * 0.10)
            reported, src = True, f"assumption_liq{assume_sessions}d"
        else:
            src = "missing"
        f = a * k
        hi = float(r["high"]) * f if r.get("high") else close
        lo = float(r["low"]) * f if r.get("low") else close
        out.append({"bar_date": d, "open": (float(r["open"]) * f if r.get("open") else close), "high": hi, "low": lo,
                    "close": close, "close_actual": raw_close, "volume": vol, "volume_reported": reported,
                    "range_reported": hi > lo > 0, "volume_source": src})
    return out


def rows_from_historical(market: str, bars: list[Any]) -> list[dict[str, Any]]:
    """HistoricalBar (validation snapshot) -> rows, using the adapter's field provenance."""
    out = []
    for b in bars:
        d = b.timestamp.date() if hasattr(b.timestamp, "date") else b.timestamp
        prov = getattr(b, "field_provenance", {}) or {}
        vol_rep = prov.get("volume", "reported") == "reported" and b.volume is not None
        out.append({"date": d, "open": b.open, "high": b.high, "low": b.low, "close": b.close,
                    "adj_close": b.adjusted_close or b.close, "volume": b.volume if vol_rep else None,
                    "volume_reported": vol_rep})
    return out


def volume_evidence(bars: list[dict[str, Any]], window: int = 60) -> dict[str, Any]:
    last = bars[-window:]
    c = {s: 0 for s in ("observed", "observed_no_trade", "missing", "assumption")}
    for b in last:
        s = str(b.get("volume_source", "observed"))
        key = "assumption" if s.startswith("assumption") else s
        c[key] = c.get(key, 0) + 1
    basis = ("observed" if c["assumption"] == 0 and c["missing"] < len(last) / 2
             else "assumption scenario" if c["assumption"] else "insufficient volume evidence")
    return {"window_sessions": len(last), **c, "evidence_basis": basis}
