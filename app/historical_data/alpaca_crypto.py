"""Alpaca crypto market data (daily bars and latest trades) for USD pairs.

Crypto trades every calendar day; Alpaca publishes one daily bar per UTC day. Volume is
Alpaca's own crypto venue only (a small part of the global market), so the liquidity CRI
derives from it is understated: selling times are conservative. Prices are not adjusted
(crypto has no splits or dividends). Symbols are the base asset (``BTC``); the pair is
``BTC/USD``. Stable key: ``CRYPTO:BTC:USD``.
"""

from __future__ import annotations

import random
import time
import urllib.parse
from datetime import UTC, date, datetime
from typing import Any

from app.core.enums import AssetType
from app.market_data.identity import InstrumentIdentity

from .alpaca import AlpacaTradingHistoricalProvider
from .models import (
    PROVENANCE_REPORTED,
    TRADE_STATUS_NO_TRADE,
    TRADE_STATUS_TRADED,
    TRADE_STATUS_UNKNOWN,
    HistoricalBar,
    HistoricalSeries,
    ohlc_with_provenance,
)

MARKET = "CRYPTO"
EXCHANGE = "CRYPTO"
QUOTE_CCY = "USD"
# Liquid USD pairs on Alpaca's crypto venue (research universe; any listed pair is accepted).
UNIVERSE = ("BTC", "ETH", "SOL", "XRP", "DOGE", "LTC", "BCH", "LINK", "AVAX", "DOT", "UNI", "AAVE")
PATH = "/v1beta3/crypto/us/bars"


def identity(symbol: str) -> InstrumentIdentity:
    s = symbol.upper()
    return InstrumentIdentity(f"{EXCHANGE}:{s}:{QUOTE_CCY}", s, EXCHANGE, QUOTE_CCY, AssetType.CRYPTO,
                              provider_symbol=f"{s}/{QUOTE_CCY}")


def parse(symbol: str, raw: list[dict[str, Any]]) -> list[HistoricalBar]:
    ident = identity(symbol)
    out: list[HistoricalBar] = []
    for b in raw:
        try:
            ts = datetime.fromisoformat(str(b.get("t")))
        except ValueError:
            continue
        parsed = ohlc_with_provenance(b, {"open": "o", "high": "h", "low": "l", "close": "c"})
        if parsed is None:
            continue
        values, prov = parsed
        vol = b.get("v")
        prov["volume"] = PROVENANCE_REPORTED if vol not in (None, "") else "missing"
        out.append(HistoricalBar(
            instrument=ident.symbol, timestamp=ts, open=values["open"], high=values["high"], low=values["low"],
            close=values["close"], volume=float(vol or 0), currency=QUOTE_CCY, provider_name="alpaca_crypto",
            instrument_identity=ident, raw_metadata=b, field_provenance=prov,
            trade_status=(TRADE_STATUS_UNKNOWN if vol is None else
                          TRADE_STATUS_TRADED if float(vol) > 0 else TRADE_STATUS_NO_TRADE)))
    return out


def fetch_daily(symbols: list[str] | tuple[str, ...], start: date, end: date,
                provider: AlpacaTradingHistoricalProvider | None = None) -> dict[str, HistoricalSeries]:
    """Daily bars for each base symbol (USD pair), all pages."""
    prov = provider or AlpacaTradingHistoricalProvider()
    pairs = [f"{s.upper()}/{QUOTE_CCY}" for s in symbols]
    raw: dict[str, list[dict[str, Any]]] = {p: [] for p in pairs}
    token = None
    while True:
        q: dict[str, Any] = {"symbols": ",".join(pairs), "timeframe": "1Day", "start": start.isoformat(),
                             "end": end.isoformat(), "limit": 10000}
        if token:
            q["page_token"] = token
        payload = prov._request_json(prov.config.alpaca_base_url.rstrip("/") + PATH + "?" + urllib.parse.urlencode(q))
        for pair, rows in (payload.get("bars") or {}).items():
            raw.setdefault(pair, []).extend(rows or [])
        token = payload.get("next_page_token")
        if not token:
            break
    out = {}
    for pair, rows in raw.items():
        sym = pair.split("/")[0]
        bars = parse(sym, rows)
        out[sym] = HistoricalSeries(sym, bars, "alpaca_crypto", datetime.now(UTC), start, end, "1d",
                                    warnings=[] if bars else [f"No Alpaca crypto bars for {pair}"],
                                    data_quality_summary={"bar_count": len(bars),
                                                          "volume_scope": "Alpaca crypto venue only"},
                                    instrument_identity=identity(sym))
    return out


def latest_trades(symbols: list[str] | tuple[str, ...],
                  provider: AlpacaTradingHistoricalProvider | None = None) -> dict[str, tuple[float, datetime]]:
    """Latest trade price and time per base symbol (USD pair)."""
    prov = provider or AlpacaTradingHistoricalProvider()
    q = urllib.parse.urlencode({"symbols": ",".join(f"{s.upper()}/{QUOTE_CCY}" for s in symbols)})
    payload = prov._request_json(prov.config.alpaca_base_url.rstrip("/") + "/v1beta3/crypto/us/latest/trades?" + q)
    out = {}
    for pair, t in (payload.get("trades") or {}).items():
        try:
            out[pair.split("/")[0]] = (float(t["p"]), datetime.fromisoformat(str(t["t"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def latest_quotes(symbols: list[str] | tuple[str, ...],
                  provider: AlpacaTradingHistoricalProvider | None = None) -> list[dict[str, Any]]:
    """Latest bid and ask per base symbol (USD pair), as product quote records."""
    prov = provider or AlpacaTradingHistoricalProvider()
    q = urllib.parse.urlencode({"symbols": ",".join(f"{s.upper()}/{QUOTE_CCY}" for s in symbols)})
    payload = prov._request_json(prov.config.alpaca_base_url.rstrip("/") + "/v1beta3/crypto/us/latest/quotes?" + q)
    out = []
    for pair, t in (payload.get("quotes") or {}).items():
        try:
            out.append({"market": MARKET, "symbol": pair.split("/")[0], "bid": float(t["bp"]), "ask": float(t["ap"]),
                        "quoted_at": datetime.fromisoformat(str(t["t"])).isoformat()})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def fetch_intraday(symbols: list[str] | tuple[str, ...], start: date, end: date, timeframe: str = "15Min",
                   provider: AlpacaTradingHistoricalProvider | None = None) -> dict[str, list[tuple[datetime, float]]]:
    """Intraday closes (UTC times) per base symbol, for replaying monitoring inside a day.
    Alpaca's crypto history starts in January 2021."""
    prov = provider or AlpacaTradingHistoricalProvider()
    out: dict[str, list[tuple[datetime, float]]] = {}
    for s in symbols:
        pair = f"{s.upper()}/{QUOTE_CCY}"
        rows: list[tuple[datetime, float]] = []
        token = None
        while True:
            q: dict[str, Any] = {"symbols": pair, "timeframe": timeframe, "start": start.isoformat(),
                                 "end": end.isoformat(), "limit": 10000}
            if token:
                q["page_token"] = token
            url = prov.config.alpaca_base_url.rstrip("/") + PATH + "?" + urllib.parse.urlencode(q)
            for attempt in range(8):
                try:
                    payload = prov._request_json(url)
                    break
                except Exception as exc:  # noqa: BLE001 - rate limits are retried with backoff
                    if "429" not in f"{exc} {exc.__cause__}" or attempt == 7:
                        raise
                    time.sleep(min(60.0, 2.0 ** attempt) * (1 + random.random()))
            for b in (payload.get("bars") or {}).get(pair) or []:
                try:
                    rows.append((datetime.fromisoformat(str(b["t"])), float(b["c"])))
                except (KeyError, TypeError, ValueError):
                    continue
            token = payload.get("next_page_token")
            if not token:
                break
        out[s.upper()] = sorted(rows)
    return out
