"""What-if scenarios over the loan book (read-only, hypothetical).

A scenario is a structured spec, so any question ("a COVID-like crash", "the AI bubble bursts",
"Nigeria devalues again", "a major exchange is hacked") can be expressed with the same building
blocks, and the engine computes the consequences with the same monitor that runs the loans:

* ``historical``: replay any window of the examined data ("15 Feb to 23 Mar 2020"): each
  holding moves as it actually did (worst point or window end) and its volume changes as it
  did; a holding without data for the window takes the median of its sector, else its market;
* ``price_shocks``: stated moves for a symbol, a sector, a theme tag (e.g. ``ai``), an asset
  type, a market or everything; ``via: "beta"`` applies the move to the market benchmark and
  moves each holding by its measured beta (2 years of daily returns);
* ``volume_change`` / ``volume_shocks``: liquidity collapse (recent volumes scaled), which
  lengthens the time a recovery would take;
* ``scope``: chosen loans, one market or the whole book.

The most specific matching shock applies to a holding (symbol, then tag or sector, then asset
type, then market, then all); a shock overrides the historical move for the holdings it
matches. Each loan is evaluated twice at today's state (as is, and with the scenario) with the
advisory monitor; nothing is recorded and no loan changes. Results are labelled hypothetical.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

import numpy as np

SECTORS: dict[str, dict[str, tuple[str, tuple[str, ...]]]] = {
    # market: {symbol: (sector, theme tags)}
    "US": {"SPY": ("broad market", ("us_large_cap",)), "QQQ": ("technology", ("ai", "megacap_tech", "growth")),
           "IWM": ("small caps", ("us_small_cap",)), "TLT": ("government bonds", ("rates", "duration")),
           "HYG": ("high-yield credit", ("credit",)),
           "AAPL": ("technology", ("megacap_tech",)), "MSFT": ("technology", ("ai", "megacap_tech")),
           "NVDA": ("semiconductors", ("ai", "megacap_tech", "growth")),
           "TSLA": ("consumer discretionary", ("megacap_tech", "growth", "ev")),
           "JPM": ("banks", ("financials",)), "XOM": ("energy", ("oil",))},
    "NGX": {"MTNN": ("telecoms", ()), "AIRTELAFRI": ("telecoms", ()),
            "DANGCEM": ("construction materials", ("dangote",)), "BUACEMENT": ("construction materials", ("bua",)),
            "BUAFOODS": ("consumer staples", ("bua",)), "NESTLE": ("consumer staples", ("fx_sensitive",)),
            "NB": ("consumer staples", ("fx_sensitive",)), "DANGSUGAR": ("consumer staples", ("dangote", "fx_sensitive")),
            "GTCO": ("banks", ("tier1_bank",)), "ZENITHBANK": ("banks", ("tier1_bank",)),
            "ACCESSCORP": ("banks", ("tier1_bank",)), "UBA": ("banks", ("tier1_bank",)),
            "FIRSTHOLDCO": ("banks", ("tier1_bank",)), "SEPLAT": ("oil and gas", ("oil",)),
            "OANDO": ("oil and gas", ("oil",))},
    "CRYPTO": {"BTC": ("store of value", ("major",)), "ETH": ("smart-contract platforms", ("major", "layer1")),
               "SOL": ("smart-contract platforms", ("layer1", "alt")),
               "AVAX": ("smart-contract platforms", ("layer1", "alt")),
               "DOT": ("smart-contract platforms", ("layer1", "alt")), "XRP": ("payments", ("alt",)),
               "LTC": ("payments", ("alt",)), "BCH": ("payments", ("alt",)), "DOGE": ("meme", ("alt",)),
               "LINK": ("defi", ("alt", "defi")), "UNI": ("defi", ("alt", "defi")), "AAVE": ("defi", ("alt", "defi"))},
}
BENCHMARK = {"US": "SPY", "NGX": None, "CRYPTO": "BTC"}       # NGX: equal-weighted universe
BETA_SESSIONS = 504
MAX_LOANS = 40

_SEL = {"symbol": {"type": "string", "maxLength": 20}, "sector": {"type": "string", "maxLength": 40},
        "tag": {"type": "string", "maxLength": 40}, "asset_type": {"type": "string", "enum": ["listed_equity", "etf",
                                                                                              "crypto"]},
        "market": {"type": "string", "enum": ["US", "NGX", "CRYPTO"]}}
SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["name"],
    "properties": {
        "name": {"type": "string", "maxLength": 120},
        "description": {"type": "string", "maxLength": 600},
        "scope": {"type": "object", "additionalProperties": False, "properties": {
            "loan_ids": {"type": "array", "maxItems": 500, "items": {"type": "string", "maxLength": 64}},
            "market": {"type": "string", "enum": ["US", "NGX", "CRYPTO", "US+CRYPTO", "ALL"]},
            "borrowers": {"type": "array", "maxItems": 200, "items": {"type": "string", "maxLength": 120}},
            "min_stage": {"type": "integer", "minimum": 0, "maximum": 5},
            "min_ltv": {"type": "number", "minimum": 0, "maximum": 5},
            "max_ltv": {"type": "number", "minimum": 0, "maximum": 5},
            "min_outstanding": {"type": "number", "minimum": 0},
            "max_outstanding": {"type": "number", "minimum": 0},
            "maturing_by": {"type": "string", "format": "date"},
            "collateral": {"type": "object", "additionalProperties": False, "properties": {
                "symbols": {"type": "array", "maxItems": 50, "items": {"type": "string", "maxLength": 20}},
                "sectors": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 40}},
                "tags": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 40}},
                "min_share": {"type": "number", "minimum": 0, "maximum": 1}}}}},
        "historical": {"type": "object", "additionalProperties": False, "required": ["start", "end"], "properties": {
            "start": {"type": "string", "format": "date"}, "end": {"type": "string", "format": "date"},
            "measure": {"type": "string", "enum": ["trough", "end"]}}},
        "price_shocks": {"type": "array", "maxItems": 30, "items": {
            "type": "object", "additionalProperties": False, "required": ["change"],
            "properties": {**_SEL, "change": {"type": "number", "minimum": -0.95, "maximum": 3.0},
                           "via": {"type": "string", "enum": ["direct", "beta"]}}}},
        "volume_change": {"type": "number", "minimum": -0.95, "maximum": 5.0},
        "volume_shocks": {"type": "array", "maxItems": 30, "items": {
            "type": "object", "additionalProperties": False, "required": ["change"],
            "properties": {**_SEL, "change": {"type": "number", "minimum": -0.95, "maximum": 5.0}}}},
    },
}


class ScenarioError(ValueError):
    pass


def validate(spec: dict[str, Any]) -> dict[str, Any]:
    import jsonschema  # type: ignore[import-untyped]
    try:
        jsonschema.validate(spec, SCHEMA)
    except jsonschema.ValidationError as exc:
        raise ScenarioError(f"scenario: {exc.message}") from exc
    if not (spec.get("historical") or spec.get("price_shocks") or spec.get("volume_change")
            or spec.get("volume_shocks")):
        raise ScenarioError("scenario: give a historical window, price shocks or a volume change")
    h = spec.get("historical")
    if h:
        try:
            a, b = date.fromisoformat(h["start"]), date.fromisoformat(h["end"])
        except ValueError as exc:
            raise ScenarioError("scenario: historical dates must be YYYY-MM-DD") from exc
        if not a < b or (b - a).days > 730:
            raise ScenarioError("scenario: the historical window must run forward, at most 2 years")
    for s in spec.get("price_shocks", []) + spec.get("volume_shocks", []):
        if s.get("via") == "beta" and (s.get("symbol") or s.get("sector") or s.get("tag")):
            raise ScenarioError("scenario: via beta applies to a market, asset type or all holdings, not to a "
                                "symbol, sector or tag (give those a direct change)")
    return spec


def collateral_match(sel: dict[str, Any], market: str, symbol: str) -> bool:
    """A holding belongs to a collateral segment (any of its symbols, sectors or tags)."""
    c = classification(market, symbol)
    return (symbol.upper() in {x.upper() for x in sel.get("symbols", [])}
            or c["sector"] in {x.lower() for x in sel.get("sectors", [])}
            or bool(set(c["tags"]) & {x.lower() for x in sel.get("tags", [])}))


def classification(market: str, symbol: str) -> dict[str, Any]:
    sec, tags = SECTORS.get(market, {}).get(symbol.upper(), ("unclassified", ()))
    return {"sector": sec, "tags": list(tags)}


def _asset_type(market: str, symbol: str) -> str:
    from app.lab.data import asset_type
    return asset_type(market, symbol).value


def _specificity(s: dict[str, Any], market: str, symbol: str) -> int | None:
    """Rank of a matching selector (higher = more specific), None if it does not match."""
    c = classification(market, symbol)
    if s.get("market") and s["market"] != market:
        return None
    if s.get("asset_type") and s["asset_type"] != _asset_type(market, symbol):
        return None
    if s.get("symbol"):
        return 5 if s["symbol"].upper() == symbol.upper() else None
    if s.get("tag"):
        return 4 if s["tag"].lower() in c["tags"] else None
    if s.get("sector"):
        return 4 if s["sector"].lower() == c["sector"] else None
    if s.get("asset_type"):
        return 3
    return 2 if s.get("market") else 1


def _pick(shocks: list[dict[str, Any]], market: str, symbol: str) -> dict[str, Any] | None:
    best, rank = None, 0
    for s in shocks:
        r = _specificity(s, market, symbol)
        if r is not None and r > rank:
            best, rank = s, r
    return best


def _closes(market: str, symbol: str) -> list[tuple[date, float, float | None]]:
    from app.lab import data as labdata
    rows = labdata.dataset(market)["bars"].get(symbol.upper()) or []
    out = []
    for r in rows:
        px = r.get("adj_close") or r.get("close")
        if px and px > 0:
            v = r.get("volume")
            ok = r.get("volume_reported", True) and not (market == "NGX" and r["date"] < labdata.NGX_VOLUME_FROM)
            out.append((r["date"], float(px), float(v) if (ok and v is not None) else None))
    return out


def beta(market: str, symbol: str, as_of: date) -> float | None:
    """Beta of daily log returns to the market benchmark over the last 2 years (clipped to 0-3)."""
    def rets(sym: str) -> dict[date, float]:
        c = [x for x in _closes(market, sym) if x[0] <= as_of][-(BETA_SESSIONS + 1):]
        return {c[i][0]: math.log(c[i][1] / c[i - 1][1]) for i in range(1, len(c))}
    bm = BENCHMARK.get(market)
    if bm and bm == symbol.upper():
        return 1.0
    mine = rets(symbol)
    if bm:
        ref = rets(bm)
    else:
        from app.lab import data as labdata
        # The market's reference instruments: those it was tested on (instruments added later,
        # e.g. every NGX-listed company on 10 Dec 2026, do not change the market index).
        ds = labdata.dataset(market)
        added = set((ds["meta"].get("extends") or {}).get("added") or {})
        per = [rets(s) for s in [x for x in sorted(ds["bars"]) if x not in added][:60]]
        days = sorted({d for p in per for d in p})
        ref = {d: float(np.mean(v)) for d in days if len(v := [p[d] for p in per if d in p]) >= 3}
    common = sorted(set(mine) & set(ref))
    if len(common) < 120:
        return None
    x = np.array([ref[d] for d in common])
    y = np.array([mine[d] for d in common])
    var = float(np.var(x))
    return float(np.clip(np.cov(x, y)[0, 1] / var, 0.0, 3.0)) if var > 0 else None


def historical_move(market: str, symbol: str, start: date, end: date, measure: str) -> dict[str, Any] | None:
    """The instrument's own move over the window: price at the trough (or window end) against
    the last close on or before the start, and window median volume against the 60 sessions
    before. None when the instrument has no data at the start of the window."""
    c = _closes(market, symbol)
    before = [x for x in c if x[0] <= start]
    win = [x for x in c if start < x[0] <= end]
    if not before or not win or (start - before[-1][0]).days > 10:
        return None
    p0 = before[-1][1]
    path = [x[1] / p0 - 1.0 for x in win]
    k = int(np.argmin(path)) if measure == "trough" else len(path) - 1
    pre_v = [x[2] for x in before[-60:] if x[2] is not None]
    win_v = [x[2] for x in win[:k + 1] if x[2] is not None] or [x[2] for x in win if x[2] is not None]
    vchg = (float(np.median(win_v)) / float(np.median(pre_v)) - 1.0) if (len(pre_v) >= 20 and win_v
                                                                         and np.median(pre_v) > 0) else None
    return {"price_change": path[k], "on": win[k][0].isoformat(), "volume_change": vchg}


def data_window(market: str) -> dict[str, str] | None:
    from app.lab import data as labdata
    w = labdata.window_of(market)
    return {"first": w[0].isoformat(), "last": w[1].isoformat()} if w else None


def resolve(spec: dict[str, Any], market: str, symbols: list[str], as_of: date) -> dict[str, dict[str, Any]]:
    """Per-symbol price and volume changes the scenario implies, with their basis."""
    out: dict[str, dict[str, Any]] = {}
    h = spec.get("historical")
    hist: dict[str, dict[str, Any] | None] = {}
    if h:
        a, b, ms = date.fromisoformat(h["start"]), date.fromisoformat(h["end"]), h.get("measure", "trough")
        for x in set(symbols) | set(SECTORS.get(market, {})):
            hist[x] = historical_move(market, x, a, b, ms)
    for sym in symbols:
        rec: dict[str, Any] = {"symbol": sym, **classification(market, sym), "price_change": 0.0,
                               "volume_change": 0.0, "basis": "unchanged"}
        if h:
            own = hist.get(sym)
            if own:
                rec.update(price_change=own["price_change"], basis=f"historical ({own['on']})")
                if own["volume_change"] is not None:
                    rec["volume_change"] = own["volume_change"]
            else:
                c = classification(market, sym)
                peers = [m for s2, m in hist.items() if m and s2 != sym
                         and classification(market, s2)["sector"] == c["sector"]]
                basis = "historical proxy: sector median"
                if not peers:
                    peers = [m for s2, m in hist.items() if m and s2 != sym]
                    basis = "historical proxy: market median"
                if peers:
                    rec.update(price_change=float(np.median([m["price_change"] for m in peers])), basis=basis)
                    vs = [m["volume_change"] for m in peers if m["volume_change"] is not None]
                    if vs:
                        rec["volume_change"] = float(np.median(vs))
                else:
                    rec["basis"] = "no data for the window"
        shock = _pick(spec.get("price_shocks", []), market, sym)
        if shock is not None:
            if shock.get("via") == "beta":
                b_ = beta(market, sym, as_of)
                if b_ is None:
                    rec.update(price_change=float(shock["change"]),
                               basis="stated shock (beta unavailable, applied 1:1)")
                else:
                    rec.update(price_change=math.exp(b_ * math.log1p(float(shock["change"]))) - 1.0,
                               beta=round(b_, 2), basis="stated market shock x measured beta")
            else:
                rec.update(price_change=float(shock["change"]), basis="stated shock")
        if spec.get("volume_change") is not None:
            rec["volume_change"] = float(spec["volume_change"])
        v = _pick(spec.get("volume_shocks", []), market, sym)
        if v is not None:
            rec["volume_change"] = float(v["change"])
        rec["price_change"] = float(max(-0.95, rec["price_change"]))
        rec["volume_change"] = float(min(5.0, max(-0.95, rec["volume_change"])))
        out[sym] = rec
    return out


def note_for(spec: dict[str, Any], markets: list[str]) -> list[str]:
    notes = []
    h = spec.get("historical")
    if h:
        for m in markets:
            w = data_window(m)
            if w and h["start"] < w["first"]:
                notes.append(f"{m}: the examined data starts on {w['first']}, before which no {m} history "
                             "exists here; express that period as stated shocks instead")
    return notes
