"""Alpha Vantage daily crypto bars (USD market): prices and the market's daily volume.

Why (6 Dec 2026): Alpaca's crypto volume covers Alpaca's own venue only. Over 1 Sep to
25 Nov 2026 Alpha Vantage reported about 3,200 to 5,500 times Alpaca's daily volume (ETH,
SOL, DOGE). With venue-only volume a $2.5m BTC position appeared to take 188 days to sell,
which is a data artefact, not illiquidity. Alpha Vantage does not document which venues its
volume covers; it remains a fraction of worldwide trading, so selling times stay conservative.

One request per symbol returns its full daily history. The free key allows 25 requests a day
and one per second: requests are spaced, and a rate-limit answer is retried once.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime
from typing import Any

from .alpaca_crypto import QUOTE_CCY, identity
from .config import load_config
from .models import (
    PROVENANCE_REPORTED,
    TRADE_STATUS_NO_TRADE,
    TRADE_STATUS_TRADED,
    HistoricalBar,
    HistoricalSeries,
)
from .providers import ProviderError, validate_provider_url

SERIES_KEY = "Time Series (Digital Currency Daily)"
SPACING_SECONDS = 1.5


def parse(symbol: str, payload: dict[str, Any], start: date, end: date) -> list[HistoricalBar]:
    ident = identity(symbol)
    out: list[HistoricalBar] = []
    for k, v in sorted((payload.get(SERIES_KEY) or {}).items()):
        try:
            d = date.fromisoformat(k)
            o, h, lo, c, vol = (float(v[f]) for f in ("1. open", "2. high", "3. low", "4. close", "5. volume"))
        except (KeyError, TypeError, ValueError):
            continue
        if not (start <= d <= end) or c <= 0:
            continue
        out.append(HistoricalBar(
            instrument=ident.symbol, timestamp=datetime(d.year, d.month, d.day, tzinfo=UTC), open=o, high=h, low=lo,
            close=c, volume=vol, currency=QUOTE_CCY, provider_name="alpha_vantage_crypto", instrument_identity=ident,
            raw_metadata={}, field_provenance={"open": PROVENANCE_REPORTED, "high": PROVENANCE_REPORTED,
                                               "low": PROVENANCE_REPORTED, "close": PROVENANCE_REPORTED,
                                               "volume": PROVENANCE_REPORTED},
            trade_status=TRADE_STATUS_TRADED if vol > 0 else TRADE_STATUS_NO_TRADE))
    return out


def _get(symbol: str) -> dict[str, Any]:
    cfg = load_config()
    q = {"function": "DIGITAL_CURRENCY_DAILY", "symbol": symbol.upper(), "market": QUOTE_CCY,
         "apikey": cfg.alpha_vantage_api_key or ""}
    url = cfg.alpha_vantage_base_url + "?" + urllib.parse.urlencode(q)
    validate_provider_url(url, {"www.alphavantage.co"})
    for attempt in range(2):
        try:
            # URL scheme and host are validated immediately above.
            with urllib.request.urlopen(url, timeout=60) as r:  # nosec B310
                payload = json.loads(r.read().decode())
        except Exception as exc:
            raise ProviderError("Alpha Vantage crypto request failed (credentials redacted)",
                                provider="alpha_vantage") from exc
        if SERIES_KEY in payload:
            return payload
        if attempt == 0 and (payload.get("Information") or payload.get("Note")):
            time.sleep(5)
            continue
        msg = str(payload.get("Information") or payload.get("Note") or payload.get("Error Message") or "no series")
        raise ProviderError(f"Alpha Vantage crypto {symbol}: {msg[:160]}", provider="alpha_vantage")
    raise ProviderError(f"Alpha Vantage crypto {symbol}: rate limited", provider="alpha_vantage")


def fetch_daily(symbols: list[str] | tuple[str, ...], start: date, end: date) -> dict[str, HistoricalSeries]:
    out: dict[str, HistoricalSeries] = {}
    for k, s in enumerate(symbols):
        if k:
            time.sleep(SPACING_SECONDS)
        sym = s.upper()
        try:
            bars = parse(sym, _get(sym), start, end)
            warn: list[str] = [] if bars else [f"No Alpha Vantage crypto bars for {sym}"]
        except ProviderError as exc:
            bars, warn = [], [str(exc)]
        out[sym] = HistoricalSeries(sym, bars, "alpha_vantage_crypto", datetime.now(UTC), start, end, "1d",
                                    warnings=warn,
                                    data_quality_summary={"bar_count": len(bars),
                                                          "volume_scope": "Alpha Vantage reported daily volume"},
                                    instrument_identity=identity(sym))
    return out
