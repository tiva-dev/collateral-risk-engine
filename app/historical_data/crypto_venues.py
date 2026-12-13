"""Crypto market data from the exchanges' public APIs: Coinbase Exchange and Kraken.

Why (9 Dec 2026): Alpaca's crypto volume covers Alpaca's own venue only, and Alpha Vantage's
volume does not say which venues it covers. Coinbase and Kraken are the largest regulated USD
spot venues, the ones a lender would actually sell on, so their reported volume and order books
are the right measure of how fast and at what cost collateral can be sold. Their market data is
public: no account and no key. Use is subject to each exchange's market data terms.

* Coinbase: daily candles (full history, 300 per request), level-2 order book, ticker, 24h stats.
* Kraken: ticker (24h volume), order book (up to 500 levels a side), daily candles (latest 720).

Symbols are base assets (``BTC``) quoted in USD.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .alpaca_crypto import QUOTE_CCY, identity
from .models import (
    PROVENANCE_REPORTED,
    TRADE_STATUS_NO_TRADE,
    TRADE_STATUS_TRADED,
    HistoricalBar,
    HistoricalSeries,
)
from .providers import ProviderError, validate_provider_url

COINBASE = "https://api.exchange.coinbase.com"
KRAKEN = "https://api.kraken.com/0/public"
BITSTAMP = "https://www.bitstamp.net/api/v2"
HOSTS = {"api.exchange.coinbase.com", "api.kraken.com", "www.bitstamp.net"}
USER_AGENT = "tiva-cri/1.0 (collateral risk research)"
KRAKEN_PAIR = {"BTC": "XBTUSD", "DOGE": "XDGUSD"}
# Stablecoins accepted as crypto collateral: USDT (9 Dec 2026); USDC, USDG and OUSD (Open USD)
# (10 Dec 2026). Coinbase quotes only USDT against USD, so the others come from Bitstamp (USDC from
# 2021, through its March 2023 de-peg; USDG from August 2025) and Kraken (OUSD, launched 30 September
# 2026: too little history for the data contract yet). docs/research/STABLECOIN_DEPEG_PROTOCOL.md.
STABLECOINS = ("USDT", "USDC", "USDG", "OUSD")
DAILY_VENUE = {"USDC": "bitstamp", "USDG": "bitstamp", "OUSD": "kraken"}     # default: coinbase
SPACING_SECONDS = {"coinbase": 0.15, "kraken": 1.05, "bitstamp": 0.25}    # public rate limits
DEPTH_BPS = (10, 50, 100, 200, 500)
_last: dict[str, float] = {}


def _get(venue: str, url: str) -> Any:
    validate_provider_url(url, HOSTS)
    wait = SPACING_SECONDS[venue] - (time.monotonic() - _last.get(venue, 0.0))
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    for attempt in range(3):
        try:
            # URL scheme and host are validated above.
            with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310
                _last[venue] = time.monotonic()
                payload = json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            _last[venue] = time.monotonic()
            if exc.code == 429 and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise ProviderError(f"{venue} HTTP {exc.code}", provider=venue) from exc
        except Exception as exc:
            if attempt < 2:
                time.sleep(1.0 + attempt)
                continue
            raise ProviderError(f"{venue} request failed: {type(exc).__name__}", provider=venue) from exc
        if venue == "kraken":
            if payload.get("error"):
                raise ProviderError(f"kraken: {'; '.join(payload['error'])[:160]}", provider=venue)
            return payload.get("result") or {}
        return payload
    raise ProviderError(f"{venue}: rate limited", provider=venue)


# --------------------------------------------------------------------------- order books

def book_metrics(bids: list[tuple[float, float]], asks: list[tuple[float, float]],
                 sells_usd: tuple[float, ...] = (250_000.0, 1_000_000.0, 2_500_000.0)) -> dict[str, Any]:
    """Visible liquidity on the bid side (what a seller meets): USD within N bps of the mid, and
    the cost of selling a USD amount at once against the visible book (bps from the mid)."""
    bids = sorted(((p, q) for p, q in bids if p > 0 and q > 0), reverse=True)
    asks = sorted((p, q) for p, q in asks if p > 0 and q > 0)
    if not bids or not asks:
        return {"ok": False}
    mid = 0.5 * (bids[0][0] + asks[0][0])
    depth = {str(b): sum(p * q for p, q in bids if p >= mid * (1 - b / 1e4)) for b in DEPTH_BPS}
    cost: dict[str, float | None] = {}
    for amt in sells_usd:
        left, got_qty, got_usd = amt, 0.0, 0.0
        for p, q in bids:
            take = min(q, left / p)
            got_qty += take
            got_usd += take * p
            left -= take * p
            if left <= 1e-6:
                break
        cost[str(int(amt))] = None if left > 1e-6 else 1e4 * (1 - (got_usd / got_qty) / mid)
    return {"ok": True, "mid": mid, "spread_bps": 1e4 * (asks[0][0] - bids[0][0]) / mid,
            "bid_depth_usd_within_bps": depth, "visible_bid_usd": sum(p * q for p, q in bids),
            "sell_cost_bps": cost, "levels": [len(bids), len(asks)]}


def coinbase_book(symbol: str) -> dict[str, Any]:
    b = _get("coinbase", f"{COINBASE}/products/{symbol.upper()}-{QUOTE_CCY}/book?level=2")
    out = book_metrics([(float(p), float(q)) for p, q, *_ in b.get("bids", [])],
                       [(float(p), float(q)) for p, q, *_ in b.get("asks", [])])
    return {"venue": "coinbase", "symbol": symbol.upper(), "at": datetime.now(UTC).isoformat(), **out}


def kraken_pair(symbol: str) -> str:
    return KRAKEN_PAIR.get(symbol.upper(), f"{symbol.upper()}USD")


def kraken_book(symbol: str) -> dict[str, Any]:
    r = _get("kraken", f"{KRAKEN}/Depth?" + urllib.parse.urlencode({"pair": kraken_pair(symbol), "count": 500}))
    v: dict[str, Any] = next(iter(r.values()), {}) if r else {}
    out = book_metrics([(float(p), float(q)) for p, q, *_ in v.get("bids", [])],
                       [(float(p), float(q)) for p, q, *_ in v.get("asks", [])])
    return {"venue": "kraken", "symbol": symbol.upper(), "at": datetime.now(UTC).isoformat(), **out}


# --------------------------------------------------------------------------- tickers and volume

def coinbase_quote(symbol: str) -> dict[str, Any]:
    t = _get("coinbase", f"{COINBASE}/products/{symbol.upper()}-{QUOTE_CCY}/ticker")
    s = _get("coinbase", f"{COINBASE}/products/{symbol.upper()}-{QUOTE_CCY}/stats")
    last = float(t.get("price") or s.get("last") or 0)
    return {"venue": "coinbase", "symbol": symbol.upper(), "bid": float(t["bid"]), "ask": float(t["ask"]),
            "last": last, "quoted_at": str(t.get("time") or datetime.now(UTC).isoformat()),
            "volume_24h_base": float(s.get("volume") or 0), "volume_24h_usd": float(s.get("volume") or 0) * last,
            "volume_30d_base": float(s.get("volume_30day") or 0)}


def kraken_quote(symbol: str) -> dict[str, Any]:
    r = _get("kraken", f"{KRAKEN}/Ticker?" + urllib.parse.urlencode({"pair": kraken_pair(symbol)}))
    v: dict[str, Any] = next(iter(r.values()), {}) if r else {}
    vwap = float(v["p"][1])
    return {"venue": "kraken", "symbol": symbol.upper(), "bid": float(v["b"][0]), "ask": float(v["a"][0]),
            "last": float(v["c"][0]), "quoted_at": datetime.now(UTC).isoformat(),
            "volume_24h_base": float(v["v"][1]), "volume_24h_usd": float(v["v"][1]) * vwap}


def quotes(symbols: list[str] | tuple[str, ...], venue: str = "coinbase") -> list[dict[str, Any]]:
    """Latest bid and ask per symbol as product quote records (failures are skipped)."""
    def cb_ticker(sym: str) -> dict[str, Any]:
        t = _get("coinbase", f"{COINBASE}/products/{sym.upper()}-{QUOTE_CCY}/ticker")
        return {"symbol": sym.upper(), "bid": float(t["bid"]), "ask": float(t["ask"]),
                "quoted_at": str(t.get("time") or datetime.now(UTC).isoformat())}
    fn = cb_ticker if venue == "coinbase" else kraken_quote
    out = []
    for s in symbols:
        try:
            q = fn(s)
        except (ProviderError, KeyError, TypeError, ValueError):
            continue
        out.append({"market": "CRYPTO", "symbol": q["symbol"], "bid": q["bid"], "ask": q["ask"],
                    "quoted_at": q["quoted_at"]})
    return out


# --------------------------------------------------------------------------- daily history

def _bar(sym: str, d: date, o: float, h: float, lo: float, c: float, vol: float, provider: str) -> HistoricalBar:
    return HistoricalBar(
        instrument=sym, timestamp=datetime(d.year, d.month, d.day, tzinfo=UTC), open=o, high=h, low=lo, close=c,
        volume=vol, currency=QUOTE_CCY, provider_name=provider, instrument_identity=identity(sym), raw_metadata={},
        field_provenance={k: PROVENANCE_REPORTED for k in ("open", "high", "low", "close", "volume")},
        trade_status=TRADE_STATUS_TRADED if vol > 0 else TRADE_STATUS_NO_TRADE)


def coinbase_daily(symbol: str, start: date, end: date) -> list[HistoricalBar]:
    """Daily UTC candles (volume in base units, Coinbase only), oldest first."""
    sym = symbol.upper()
    rows: dict[date, HistoricalBar] = {}
    a = start
    while a <= end:
        b = min(end, a + timedelta(days=299))
        q = urllib.parse.urlencode({"granularity": 86400, "start": f"{a.isoformat()}T00:00:00Z",
                                    "end": f"{b.isoformat()}T23:59:59Z"})
        for t, lo, h, o, c, vol in _get("coinbase", f"{COINBASE}/products/{sym}-{QUOTE_CCY}/candles?{q}") or []:
            d = datetime.fromtimestamp(int(t), UTC).date()
            if start <= d <= end and float(c) > 0:
                rows[d] = _bar(sym, d, float(o), float(h), float(lo), float(c), float(vol), "coinbase_exchange")
        a = b + timedelta(days=1)
    return [rows[d] for d in sorted(rows)]


def kraken_daily(symbol: str) -> list[HistoricalBar]:
    """The latest 720 daily candles (Kraken's limit), oldest first; volume in base units."""
    sym = symbol.upper()
    r = _get("kraken", f"{KRAKEN}/OHLC?" + urllib.parse.urlencode({"pair": kraken_pair(sym), "interval": 1440}))
    key = next((k for k in r if k != "last"), None)
    out = []
    for t, o, h, lo, c, _vwap, vol, _n in (r.get(key) or []) if key else []:
        d = datetime.fromtimestamp(int(t), UTC).date()
        out.append(_bar(sym, d, float(o), float(h), float(lo), float(c), float(vol), "kraken"))
    return out


def _day(ts: datetime | date) -> date:
    return ts.date() if isinstance(ts, datetime) else ts


def bitstamp_daily(symbol: str, start: date, end: date) -> list[HistoricalBar]:
    """Bitstamp daily UTC candles against USD (volume in base units), oldest first."""
    sym = symbol.upper()
    rows: dict[date, HistoricalBar] = {}
    t = int(datetime(start.year, start.month, start.day, tzinfo=UTC).timestamp())
    stop = int(datetime(end.year, end.month, end.day, tzinfo=UTC).timestamp()) + 86400
    while t < stop:
        q = urllib.parse.urlencode({"step": 86400, "limit": 1000, "start": t})
        data = ((_get("bitstamp", f"{BITSTAMP}/ohlc/{sym.lower()}usd/?{q}") or {}).get("data") or {}).get("ohlc") or []
        for r in data:
            d = datetime.fromtimestamp(int(r["timestamp"]), UTC).date()
            if start <= d <= end and float(r["close"]) > 0:
                rows[d] = _bar(sym, d, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                               float(r["volume"]), "bitstamp")
        nxt = (max(int(r["timestamp"]) for r in data) + 86400) if data else 0
        t = nxt if nxt > t else t + 1000 * 86400          # always forward, even if a page repeats
    return [rows[d] for d in sorted(rows)]


def fetch_daily(symbols: list[str] | tuple[str, ...], start: date, end: date) -> dict[str, HistoricalSeries]:
    """Daily history per symbol: Coinbase (the crypto research dataset's ``coinbase`` source), or
    the venue listed in DAILY_VENUE for a stablecoin Coinbase does not quote against USD."""
    out: dict[str, HistoricalSeries] = {}
    for s in symbols:
        sym = s.upper()
        venue = DAILY_VENUE.get(sym, "coinbase")
        try:
            bars = (bitstamp_daily(sym, start, end) if venue == "bitstamp" else
                    [b for b in kraken_daily(sym) if start <= _day(b.timestamp) <= end] if venue == "kraken" else
                    coinbase_daily(sym, start, end))
            warn: list[str] = [] if bars else [f"No {venue} daily bars for {sym}"]
        except ProviderError as exc:
            bars, warn = [], [str(exc)]
        name = {"coinbase": "coinbase_exchange"}.get(venue, venue)
        out[sym] = HistoricalSeries(sym, bars, name, datetime.now(UTC), start, end, "1d",
                                    warnings=warn, data_quality_summary={
                                        "bar_count": len(bars), "volume_scope": f"{name} reported volume"},
                                    instrument_identity=identity(sym))
    return out
