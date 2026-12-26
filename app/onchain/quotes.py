"""Prices the keeper may use, each with the time it was made.

A price without its time is worthless on chain: pushed again after the source stopped, it looks new. So the
watcher hands the keeper ``Quote``s, never bare numbers, and the oracle stores the quote's own time.
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from typing import Any, NamedTuple

MAX_ACT_AGE = 900            # seconds: the keeper calls and sells only on a price seen in the last 15 minutes
MAX_SPREAD = 0.01            # a wider bid and ask say nothing about the price between them
QUIET, QUIET_FOR = 300, 6 * 3_600        # seconds since a coin's last trade: from when, and until when, two live quotes can stand in for one
SAME = 0.01                  # how close those two have to be
AGREE = 0.03                 # how far two sources may be apart (a tokenized share also carries its reinvested dividends)


class Quote(NamedTuple):
    price: float
    at: float                # unix seconds


def tight(bid: float, ask: float) -> bool:
    return 0 < bid <= ask and (ask - bid) / ((ask + bid) / 2) <= MAX_SPREAD


def unix(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def live_coin(symbol: str, now: float) -> Quote | None:
    """A coin the watcher isn't streaming, from Coinbase's ticker, dated by its last trade. A small coin can go half an hour
    without one at a weekend while its bid and ask stand. If another exchange's bid and ask, live too, say the same within
    a hundredth, the price is of now, or of a minute ago, which is how long that second answer is kept."""
    from app.historical_data.crypto_venues import coinbase_quote
    q = coinbase_quote(symbol)
    bid, ask = float(q["bid"]), float(q["ask"])
    if not tight(bid, ask):
        return None
    mid, at = (bid + ask) / 2, min(now, unix(q["quoted_at"])) if q.get("quoted_at") else now
    if QUIET < now - at < QUIET_FOR and (other := second_source("CRYPTO", symbol, now)) and abs(mid / other - 1) <= SAME:
        at = now - 60
    return Quote(mid, at)


_second: dict[tuple[str, str], tuple[float, float | None]] = {}


def second_source(market: str, symbol: str, now: float | None = None, keep: float = 60) -> float | None:
    """The same asset's price from an unrelated venue (Kraken: coins, and tokenized shares for US stocks), kept a
    minute. None if there is none: a large move, or any price where money is real, then waits."""
    now = now or time.time()
    hit = _second.get((market, symbol))
    if hit and now - hit[0] < keep:
        return hit[1]
    px: float | None = None
    try:
        from app.historical_data import crypto_venues as cv
        if market == "CRYPTO":
            q: dict[str, Any] = cv.kraken_quote(symbol)
            bid, ask = float(q["bid"]), float(q["ask"])
        else:
            r = cv._get("kraken", f"{cv.KRAKEN}/Ticker?pair={symbol}xUSD&asset_class=tokenized_asset")
            v = next(iter(r.values()))
            bid, ask = float(v["b"][0]), float(v["a"][0])
        px = (bid + ask) / 2 if tight(bid, ask) else None
    except Exception:  # noqa: BLE001 - no second opinion: the caller waits
        px = None
    _second[(market, symbol)] = (now, px)
    return px


_last: dict[str, tuple[float, Quote | None]] = {}


def last_trade(symbol: str, now: float) -> Quote | None:
    """A US stock's last trade, whenever it was, read here (kept a minute). The stream says nothing until the first trade
    after a restart; over a weekend that would leave a stock without any price."""
    hit = _last.get(symbol)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        q = own({symbol}).get(symbol) if os.environ.get("ALPACA_API_KEY") else None
    except Exception:  # noqa: BLE001 - the provider is down: what is known already, with its own time
        q = None
    _last[symbol] = (now, q)
    return q


_known: dict[tuple[str, str], Quote] = {}
_closes: dict[tuple[str, str], tuple[float, Quote | None]] = {}
closes: Any = None                   # (market, symbol) -> the last close Lombard has stored; set by the service that has a database


def newest(market: str, symbol: str, now: float, *quotes: Quote | None) -> Quote | None:
    """The latest of these and of all that were seen here before. One request that fails must not leave the keeper with
    nothing but the price on chain, which may be a thief's."""
    k = (market, symbol)
    best = max((q for q in (*quotes, _known.get(k)) if q is not None and q.at <= now + 60), key=lambda q: q.at, default=None)
    if best is not None:
        _known[k] = best
    return best


def last_close(market: str, symbol: str, now: float) -> Quote | None:
    """For an asset not seen since this service started. Kept an hour."""
    if closes is None:
        return None
    k = (market, symbol)
    hit = _closes.get(k)
    if hit is None or now - hit[0] > 3_600:
        try:
            _closes[k] = hit = (now, closes(market, symbol))
        except Exception:  # noqa: BLE001 - no database: then there is none
            return hit[1] if hit else None
    return hit[1]


def agree(a: float, b: float | None) -> bool:
    return b is not None and b > 0 and abs(a - b) / b <= AGREE


def own(symbols: set[str]) -> dict[str, Quote]:
    """US stocks' last trades, read here and not taken from the watcher, each with the trade's own time. The keeper on its
    own service compares the price on chain with these; coins are read one by one (``live_coin``)."""
    from app.platform.ingestion import _alpaca_latest_trades
    syms = sorted(symbols)
    out: dict[str, Quote] = {}
    for i in range(0, len(syms), 100):
        for s, (px, at) in _alpaca_latest_trades(syms[i:i + 100]).items():
            out[s] = Quote(px, at.timestamp())
    return out
