"""Continuous market-data ingestion for monitored instruments.

The instrument universe is every instrument held by a monitored account in
any tenant, plus an optional watchlist. US equities come from Alpaca (latest
trade plus daily bars); NGX equities from NGNMarket daily bars. Volatility and
average volume are computed from observed bars only. Bid/ask are not observed
from these feeds, so they are left empty and flagged rather than synthesised;
the engine then applies its documented spread assumptions.
"""

from __future__ import annotations

import json
import math
import os
import uuid
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

from app.core.enums import AssetType
from app.market_data.identity import InstrumentIdentity
from app.market_data.providers import RawQuote
from app.platform.db import Database

US_EXCHANGES = {"NASDAQ", "NYSE", "ARCA", "NYSEARCA", "BATS", "AMEX", "US", "IEX"}
NGX_EXCHANGES = {"NGX", "NGSE", "NSE"}
CRYPTO_EXCHANGES = {"CRYPTO", "ALPACA_CRYPTO"}


def _annualised_vol(returns: list[float], window: int, per_year: int = 252) -> float | None:
    vals = [r for r in returns[-window:] if r is not None]
    if len(vals) < max(5, window // 3):
        return None
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)
    return math.sqrt(var) * math.sqrt(per_year)


def parse_stable_key(key: str) -> InstrumentIdentity | None:
    parts = key.split(":")
    if len(parts) != 4:
        return None
    exchange, symbol, currency, asset_type = parts
    try:
        at = AssetType(asset_type.lower())
    except ValueError:
        return None
    return InstrumentIdentity(asset_id=f"{exchange}:{symbol}:{currency}", symbol=symbol, exchange=exchange,
                              currency=currency, asset_type=at)


def universe(db: Database) -> list[InstrumentIdentity]:
    with db.transaction("*") as conn:
        rows = conn.fetchall(
            "SELECT DISTINCT i.instrument_key FROM account_instruments i JOIN monitored_accounts a "
            "ON a.tenant_id=i.tenant_id AND a.account_ref=i.account_ref WHERE a.monitoring_status='active'")
    keys = {r["instrument_key"] for r in rows}
    keys |= {k.strip() for k in os.environ.get("CRI_WATCHLIST", "").split(",") if k.strip()}
    out = {}
    for k in keys:
        ident = parse_stable_key(k)
        if ident is not None:
            out[ident.stable_key] = ident
    return [out[k] for k in sorted(out)]


def quote_from_bars(identity: InstrumentIdentity, bars: list[Any], provider: str,
                    latest_price: float | None = None, latest_time: datetime | None = None,
                    now: datetime | None = None) -> RawQuote:
    now = now or datetime.now(UTC)
    closes = [float(b.adjusted_close or b.close) for b in bars if (b.adjusted_close or b.close)]
    if not closes:
        raise ValueError(f"no bars for {identity.stable_key}")
    returns = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
    vols = [float(b.volume or 0.0) for b in bars[-20:]]
    observed_volumes = [v for v in vols if v > 0]
    adv = sum(observed_volumes) / len(observed_volumes) if observed_volumes else None
    last_bar = bars[-1]
    bar_ts = last_bar.timestamp
    if not isinstance(bar_ts, datetime):
        # Daily bars carry a date only: stamp them at the exchange close, but
        # never later than now (today's bar may still be forming).
        close_utc = time(13, 30) if identity.exchange.upper() in NGX_EXCHANGES else time(21, 0)
        bar_ts = datetime.combine(bar_ts, close_utc, tzinfo=UTC)
    elif bar_ts.tzinfo is None:
        bar_ts = bar_ts.replace(tzinfo=UTC)
    bar_ts = min(bar_ts, now)
    price = latest_price if latest_price and latest_price > 0 else closes[-1]
    ts = latest_time if latest_price and latest_time else bar_ts
    warnings = ["bid_ask_not_observed"]
    spy = 365 if identity.exchange.upper() in CRYPTO_EXCHANGES else 252
    if adv is None:
        warnings.append("volume_not_observed")
    age_days = (now - ts).total_seconds() / 86400
    quality = 1.0 if age_days <= 4 else max(0.3, 1.0 - 0.1 * age_days)
    if age_days > 4:
        warnings.append(f"price_age_days={age_days:.1f}")
    return RawQuote(
        instrument=identity,
        local_price=price,
        average_daily_volume=adv,
        average_dollar_volume=adv * price if adv else None,
        volatility_30d=_annualised_vol(returns, 30, spy),
        volatility_90d=_annualised_vol(returns, 90, spy),
        recent_return_1d=(math.exp(returns[-1]) - 1) if returns else None,
        timestamp=ts,
        source="provided_by_us",
        provider_name=provider,
        data_quality_score=round(quality, 3),
        warnings=warnings,
        metadata={"bars_used": len(bars), "price_basis": "latest_trade" if latest_price else "daily_close",
                  "last_bar_date": str(last_bar.timestamp)},
    )


def us_stock_feed() -> str:
    """Alpaca's US stock feed: ``iex`` (free plan, one exchange) or ``sip`` (the paid plan's
    consolidated feed of every US exchange). Upgrading is this one setting."""
    import os
    f = os.environ.get("CRI_ALPACA_STOCK_FEED", "iex").strip().lower()
    return f if f in ("iex", "sip") else "iex"


def _alpaca_latest_trades(symbols: list[str]) -> dict[str, tuple[float, datetime]]:
    from app.historical_data.alpaca import AlpacaTradingHistoricalProvider

    prov = AlpacaTradingHistoricalProvider()
    url = (prov.config.alpaca_base_url.rstrip("/") + f"/v2/stocks/trades/latest?feed={us_stock_feed()}&symbols="
           + ",".join(symbols))
    payload = prov._request_json(url)
    out = {}
    for sym, t in (payload.get("trades") or {}).items():
        try:
            out[sym] = (float(t["p"]), datetime.fromisoformat(t["t"]))
        except (KeyError, ValueError, TypeError):
            continue
    return out


HISTORY_DAYS = 460  # about 300 sessions: enough for 260-session shadow-model estimation


def fetch_quotes(instruments: list[InstrumentIdentity], today: date | None = None,
                 bars_out: dict[str, list[Any]] | None = None, crypto_daily: bool = True,
                 stored: dict[str, list[Any]] | None = None) -> tuple[dict[str, RawQuote], list[dict[str, str]]]:
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=HISTORY_DAYS)
    quotes: dict[str, RawQuote] = {}
    errors: list[dict[str, str]] = []
    us = [i for i in instruments if i.exchange.upper() in US_EXCHANGES]
    ngx = [i for i in instruments if i.exchange.upper() in NGX_EXCHANGES]
    cry = [i for i in instruments if i.exchange.upper() in CRYPTO_EXCHANGES]
    for i in instruments:
        if i not in us and i not in ngx and i not in cry:
            errors.append({"instrument": i.stable_key, "error": "no live provider for exchange"})
    if us:
        from app.historical_data.alpaca import AlpacaTradingHistoricalProvider

        prov = AlpacaTradingHistoricalProvider()
        try:
            latest = _alpaca_latest_trades([i.symbol for i in us])
        except Exception as exc:  # noqa: BLE001 - fall back to daily closes, flagged
            latest = {}
            errors.append({"instrument": "alpaca:latest_trades", "error": str(exc)[:300]})
        for ident in us:
            try:
                # Daily bars from the consolidated SIP feed (free beyond the 15-minute embargo,
                # handled by sip_safe_end): the same feed as the examined dataset the models were
                # validated on. The IEX feed's volume covers one venue (a few percent of the
                # market) and understated US liquidity after ingestion (fixed 9 Dec 2026).
                series = prov.fetch_equity_history(ident.symbol, start, today, force_refresh=True, feed="sip")
                lp = latest.get(ident.symbol)
                quotes[ident.stable_key] = quote_from_bars(ident, series.bars, "alpaca",
                                                           lp[0] if lp else None, lp[1] if lp else None)
                if bars_out is not None:
                    bars_out[ident.stable_key] = list(series.bars)
            except Exception as exc:  # noqa: BLE001 - isolate per instrument
                errors.append({"instrument": ident.stable_key, "error": str(exc)[:300]})
    if ngx:
        from app.historical_data.ngnmarket import NGNMarketHistoricalProvider

        nprov = NGNMarketHistoricalProvider()
        for ident in ngx:
            try:
                series = nprov.fetch_equity_history(ident.symbol, start, today, force_refresh=True)
                quotes[ident.stable_key] = quote_from_bars(ident, series.bars, "ngnmarket")
                if bars_out is not None:
                    bars_out[ident.stable_key] = list(series.bars)
            except Exception as exc:  # noqa: BLE001
                errors.append({"instrument": ident.stable_key, "error": str(exc)[:300]})
    if cry:
        # Crypto: daily bars (prices and volume) from Coinbase Exchange's public data (9 Dec 2026;
        # the data-source study found Alpha Vantage's crypto series identical to Coinbase's, so
        # the values are unchanged and the 25-request limit no longer applies); otherwise the
        # stored bars. The live price is Alpaca's latest crypto trade.
        from app.historical_data import alpaca_crypto as AC
        from app.historical_data import crypto_venues as CV
        cbars: dict[str, list[Any]] = {}
        if crypto_daily:
            for sym, ser in CV.fetch_daily([i.symbol for i in cry], start, today).items():
                if ser.bars:
                    cbars[sym] = list(ser.bars)
                else:
                    errors.append({"instrument": f"CRYPTO:{sym}:USD", "error": "; ".join(ser.warnings)[:300]})
        for k, srows in (stored or {}).items():
            cbars.setdefault(k.split(":")[1], srows)
        try:
            latest = AC.latest_trades([i.symbol for i in cry])
        except Exception as exc:  # noqa: BLE001 - the daily close is used, flagged
            latest = {}
            errors.append({"instrument": "alpaca:crypto_latest_trades", "error": str(exc)[:300]})
        for ident in cry:
            crow = cbars.get(ident.symbol.upper())
            if not crow:
                continue
            lp = latest.get(ident.symbol.upper())
            quotes[ident.stable_key] = quote_from_bars(ident, crow, "coinbase_exchange",
                                                       lp[0] if lp else None, lp[1] if lp else None)
            if bars_out is not None and crypto_daily:
                bars_out[ident.stable_key] = crow
    return quotes, errors


def record_run(db: Database, started: datetime, n_instruments: int, n_quotes: int,
               errors: list[dict[str, str]]) -> str:
    run_id = "ing_" + uuid.uuid4().hex[:16]
    with db.transaction("*") as conn:
        conn.execute(
            "INSERT INTO ingestion_runs (run_id, started_at, finished_at, instruments, quotes_written, errors) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (run_id, started.isoformat(), datetime.now(UTC).isoformat(), n_instruments, n_quotes,
             json.dumps(errors)))
    return run_id


def _range_reported(bar: Any) -> int:
    fn = getattr(bar, "has_reported_range", None)
    return int(bool(fn())) if callable(fn) else int(bool(bar.high and bar.low))


def _volume_reported(bar: Any) -> int:
    prov = getattr(bar, "field_provenance", None) or {}
    return int(prov.get("volume", "reported") == "reported" and bool(bar.volume))


def store_bars(db: Database, bars: dict[str, list[Any]], provider_by_key: dict[str, str]) -> int:
    """Upsert observed daily bars. Only fields the provider reported are stored."""
    now = datetime.now(UTC).isoformat()
    n = 0
    with db.transaction("*") as conn:
        for key, series in bars.items():
            for b in series:
                d = b.timestamp.date() if isinstance(b.timestamp, datetime) else b.timestamp
                conn.execute(
                    "INSERT INTO market_bars (stable_key, bar_date, open, high, low, close, volume, range_reported, "
                    "volume_reported, provider, ingested_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (stable_key, bar_date) DO UPDATE SET open=excluded.open, high=excluded.high, "
                    "low=excluded.low, close=excluded.close, volume=excluded.volume, "
                    "range_reported=excluded.range_reported, volume_reported=excluded.volume_reported, "
                    "provider=excluded.provider, ingested_at=excluded.ingested_at",
                    (key, d.isoformat(), b.open, b.high, b.low, float(b.adjusted_close or b.close),
                     float(b.volume) if b.volume else None, _range_reported(b), _volume_reported(b),
                     provider_by_key.get(key, "unknown"), now))
                n += 1
    return n


def stored_series(db: Database, keys: list[str], limit: int = 320) -> dict[str, list[Any]]:
    """Stored daily bars as provider-like bars (for quotes between daily fetches)."""
    from types import SimpleNamespace
    out: dict[str, list[Any]] = {}
    with db.transaction("*") as conn:
        for k in keys:
            rows = conn.fetchall("SELECT bar_date, open, high, low, close, volume FROM market_bars WHERE stable_key=%s "
                                 "ORDER BY bar_date DESC LIMIT %s", (k, limit))
            out[k] = [SimpleNamespace(timestamp=date.fromisoformat(str(r["bar_date"])[:10]), open=r["open"],
                                      high=r["high"], low=r["low"], close=r["close"], adjusted_close=None,
                                      volume=r["volume"] or 0.0) for r in reversed(rows)]
    return out


def product_crypto_symbols(db: Database) -> list[str]:
    """Crypto held by active product loans (all institutions; operations read), plus every
    eligible crypto instrument (9 Dec 2026): a borrower may convert into any of them, so each
    needs current prices and quotes before it is held. Crypto market data is public and free."""
    from app.historical_data import alpaca_crypto as AC
    from app.historical_data import crypto_venues as CV
    return sorted(set(product_symbols(db, "CRYPTO")) | set(AC.UNIVERSE) | set(CV.STABLECOINS))


def product_symbols(db: Database, market: str) -> list[str]:
    """Instruments of ``market`` held by active product loans (all institutions), and those of
    portfolios created in the last three days (a borrower being evaluated)."""
    since = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    try:
        with db.transaction("*") as conn:
            rows = conn.fetchall("SELECT l.market AS m, p.holdings AS h FROM product_loans l JOIN product_portfolios p "
                                 "ON p.tenant_id=l.tenant_id AND p.portfolio_id=l.portfolio_id WHERE (l.market=%s OR "
                                 "l.market LIKE %s OR l.market LIKE %s) AND l.state IN ('active','in_recovery','settling')",
                                 (market, "%+%", "%@%"))
            rows += conn.fetchall("SELECT market AS m, holdings AS h FROM product_portfolios WHERE status='active' AND "
                                  "created_at >= %s AND (market=%s OR market LIKE %s OR market LIKE %s)",
                                  (since, market, "%+%", "%@%"))
    except Exception:  # noqa: BLE001 - no product tables in this deployment
        return []
    syms: set[str] = set()
    for r in rows:
        try:
            # Multi-market collateral: only the holdings of this market (each records its own).
            syms |= {str(h["symbol"]).upper() for h in json.loads(r["h"] or "[]")
                     if str(h.get("market") or str(r["m"]).split("@")[0]) == market}
        except (ValueError, TypeError, KeyError):
            continue
    return sorted(syms)


def parse_us_quotes(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Alpaca latest stock quotes as product quote records; one-sided or crossed quotes are
    dropped (IEX often has no bid or no ask for a moment)."""
    out = []
    for sym, q in (payload.get("quotes") or {}).items():
        try:
            bid, ask, t = float(q["bp"]), float(q["ap"]), str(q["t"])
        except (KeyError, TypeError, ValueError):
            continue
        if bid > 0 and ask > bid:
            out.append({"market": "US", "symbol": sym.upper(), "bid": bid, "ask": ask, "quoted_at": t})
    return out


def push_us_quotes(db: Database, symbols: list[str]) -> dict[str, Any]:
    """Alpaca's latest US bid/ask (IEX on the free plan, the consolidated SIP quote on the paid
    plan) into the product's live-quote store, stored under the feed's name."""
    if not symbols:
        return {"added": 0}
    from app.historical_data.alpaca import AlpacaTradingHistoricalProvider
    from app.product import marketfeed
    prov = AlpacaTradingHistoricalProvider()
    feed = us_stock_feed()
    qs: list[dict[str, Any]] = []
    for k in range(0, len(symbols), 100):
        url = (prov.config.alpaca_base_url.rstrip("/") + f"/v2/stocks/quotes/latest?feed={feed}&symbols="
               + ",".join(symbols[k:k + 100]))
        qs += parse_us_quotes(prov._request_json(url))
    if not qs:
        return {"added": 0, "feed": feed}
    with db.transaction("*") as conn:
        return {**marketfeed.ingest_quotes(conn, qs, f"alpaca_{feed}", "cri_ingestion"), "feed": feed}


def push_crypto_quotes(db: Database, symbols: list[str]) -> dict[str, Any]:
    """Alpaca's latest crypto bid/ask into the product's live-quote store."""
    if not symbols:
        return {"added": 0}
    from app.historical_data import alpaca_crypto as AC
    from app.product import marketfeed
    qs = AC.latest_quotes(symbols)
    if not qs:
        return {"added": 0}
    with db.transaction("*") as conn:
        return marketfeed.ingest_quotes(conn, qs, "alpaca_crypto", "cri_ingestion")


# ------------------------------------------------------------------ Lombard's price store (10 Dec 2026)
# Daily prices reach the store Lombard values loans from (product_market_bars) for every
# eligible instrument and every instrument held in a loan. Before this, scheduled ingestion
# wrote only the platform's own table, so loans were valued at the examined dataset's last
# session. The eligible lists mirror the examined datasets (app/tests check they agree with the
# research universes).
FEED_UNIVERSE: dict[str, tuple[str, ...]] = {
    "US": ("SPY", "QQQ", "IWM", "TLT", "HYG", "AAPL", "MSFT", "NVDA", "TSLA", "JPM", "XOM"),
    "NGX": ("MTNN", "AIRTELAFRI", "DANGCEM", "BUACEMENT", "BUAFOODS", "GTCO", "ZENITHBANK", "ACCESSCORP", "UBA",
            "FIRSTHOLDCO", "SEPLAT", "OANDO", "NESTLE", "DANGSUGAR"),
}
FEED_LOOKBACK_DAYS = 7          # sessions just before the examined boundary are sent too, so the feed joins it
NGX_SESSION_UTC = (time(9, 0), time(14, 0))   # 10:00-15:00 Lagos: the trading session and its closing minutes


def feed_since() -> date:
    from app.platform.governance.data_lock import EXAMINED_THROUGH
    return EXAMINED_THROUGH - timedelta(days=FEED_LOOKBACK_DAYS)


def feed_symbols(db: Database, market: str) -> list[str]:
    """The instruments whose prices Lombard needs: every eligible one, and every one held."""
    if market == "CRYPTO":
        return product_crypto_symbols(db)
    return sorted(set(FEED_UNIVERSE.get(market, ())) | set(product_symbols(db, market)))


def _close_utc(market: str) -> time:
    return {"NGX": time(13, 30), "US": time(21, 0)}.get(market, time(23, 59))


def feed_records(market: str, symbol: str, bars: list[Any], since: date,
                 now: datetime | None = None) -> list[dict[str, Any]]:
    """Provider daily bars as Lombard price-store records (raw close; volume as reported; an
    observed no-trade session as such)."""
    now = now or datetime.now(UTC)
    out = []
    for b in bars:
        d = b.timestamp.date() if isinstance(b.timestamp, datetime) else b.timestamp
        if d < since or d > now.date():
            continue
        close = float(b.close or b.adjusted_close or 0.0)
        if close <= 0:
            continue
        vol = float(b.volume) if b.volume is not None else None
        if getattr(b, "trade_status", None) == "no_trade" or (vol == 0.0 and market == "NGX"):
            vs, vol = "no_trade", 0.0
        elif vol is None:
            vs = "not_reported"
        else:
            vs = "reported"
        o, h, lo = (float(x) if x else None for x in (b.open, b.high, b.low))
        if h is not None and lo is not None and h < lo:
            h, lo = None, None
        observed = min(datetime.combine(d, _close_utc(market), tzinfo=UTC), now)
        out.append({"market": market, "symbol": symbol.upper(), "bar_date": d.isoformat(), "open": o, "high": h,
                    "low": lo, "close": close, "volume": vol, "volume_status": vs, "trading_status": "normal",
                    "observed_at": observed.isoformat(), "published_at": now.isoformat()})
    return out


def push_feed(db: Database, records: list[dict[str, Any]], source: str) -> dict[str, Any]:
    if not records:
        return {"inserted": 0}
    from app.product import marketfeed
    out: dict[str, Any] = {"inserted": 0, "duplicates": 0, "corrections": 0, "rejected": []}
    for i in range(0, len(records), 2000):
        with db.transaction("*") as conn:
            r = marketfeed.ingest(conn, records[i:i + 2000], source, "cri_ingestion")
        for k in ("inserted", "duplicates", "corrections"):
            out[k] += r.get(k, 0)
        out["rejected"] += r.get("rejected", [])[:5]
    return out


def feed_last_dates(db: Database, market: str, source: str | None = None) -> dict[str, str]:
    with db.transaction("*") as conn:
        if source:
            rows = conn.fetchall("SELECT symbol, MAX(bar_date) AS d FROM product_market_bars WHERE market=%s AND "
                                 "source=%s GROUP BY symbol", (market, source))
        else:
            rows = conn.fetchall("SELECT symbol, MAX(bar_date) AS d FROM product_market_bars WHERE market=%s "
                                 "GROUP BY symbol", (market,))
    return {r["symbol"]: str(r["d"])[:10] for r in rows}


def feed_us(db: Database, today: date | None = None) -> dict[str, Any]:
    """US daily bars (consolidated SIP feed, raw prices) for Lombard's store, every run: today's
    bar is revised as the session goes on."""
    from app.historical_data.alpaca import AlpacaTradingHistoricalProvider
    today = today or datetime.now(UTC).date()
    since = feed_since()
    prov = AlpacaTradingHistoricalProvider()
    recs: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for sym in feed_symbols(db, "US"):
        try:
            ser = prov.fetch_equity_history(sym, since, today, force_refresh=True, adjustment="raw", feed="sip")
            recs += feed_records("US", sym, list(ser.bars), since)
        except Exception as exc:  # noqa: BLE001 - isolate per instrument
            errors.append({"instrument": f"feed:US:{sym}", "error": str(exc)[:300]})
    return {**push_feed(db, recs, "alpaca_sip"), "errors": errors}


def ensure_prices(db: Database, market: str, holdings: list[dict[str, Any]], max_symbols: int = 10,
                  now: datetime | None = None) -> dict[str, Any]:
    """Prices on demand (10 Dec 2026, founder: do not store live prices for every stock). When a
    portfolio brings a stock Lombard's store has no recent bar for (nobody has pledged it yet),
    its recent daily bars are fetched now, so the valuation and checks use current prices. Stocks
    already pledged are priced by the scheduled feeds and the live watcher."""
    now = now or datetime.now(UTC)
    base = market.split("@")[0]
    by_market: dict[str, list[str]] = {}
    for h in holdings:
        m_ = str(h.get("market") or base).upper()
        if m_ in ("US", "NGX", "CRYPTO"):
            by_market.setdefault(m_, []).append(str(h["symbol"]).upper())
    fresh_after = (now.date() - timedelta(days=4)).isoformat()
    out: dict[str, Any] = {"fetched": [], "errors": []}
    since = feed_since()
    for m_, syms in by_market.items():
        have = feed_last_dates(db, m_)
        want = [s_ for s_ in dict.fromkeys(syms) if have.get(s_, "") < fresh_after][:max_symbols]
        if not want:
            continue
        recs: list[dict[str, Any]] = []
        if m_ == "CRYPTO":
            from app.lab import data as labdata
            pairs = labdata.tokenized_pairs()
            for s_ in [x for x in want if x in pairs]:
                try:
                    recs += feed_records("CRYPTO", s_, kraken_tokenized_bars(pairs[s_]), since, now)
                    out["fetched"].append(f"CRYPTO:{s_}")
                except Exception as exc:  # noqa: BLE001
                    out["errors"].append({"instrument": f"CRYPTO:{s_}", "error": str(exc)[:200]})
            src = "kraken"
        elif m_ == "US":
            from app.historical_data.alpaca import AlpacaTradingHistoricalProvider
            prov_us = AlpacaTradingHistoricalProvider()
            for s_ in want:
                try:
                    ser = prov_us.fetch_equity_history(s_, since, now.date(), force_refresh=True, adjustment="raw",
                                                       feed="sip")
                    recs += feed_records("US", s_, list(ser.bars), since, now)
                    out["fetched"].append(f"US:{s_}")
                except Exception as exc:  # noqa: BLE001 - the data checks then say the price is stale
                    out["errors"].append({"instrument": f"US:{s_}", "error": str(exc)[:200]})
            src = "alpaca_sip"
        else:
            from app.historical_data.ngnmarket import NGNMarketHistoricalProvider
            prov_ngx = NGNMarketHistoricalProvider()
            for s_ in want:
                try:
                    ser = prov_ngx.fetch_equity_history(s_, since, now.date(), force_refresh=True)
                    recs += feed_records("NGX", s_, list(ser.bars), since, now)
                    out["fetched"].append(f"NGX:{s_}")
                except Exception as exc:  # noqa: BLE001
                    out["errors"].append({"instrument": f"NGX:{s_}", "error": str(exc)[:200]})
            src = "ngnmarket"
        if recs:
            push_feed(db, recs, src)
    return out


def feed_ngx_daily(db: Database, now: datetime | None = None) -> dict[str, Any]:
    """NGX daily bars from NGNMarket's REST history for Lombard's store: for an instrument with
    no stored history yet, and once after each close (the REST quota is monthly, so not every run)."""
    from app.historical_data.ngnmarket import NGNMarketHistoricalProvider
    now = now or datetime.now(UTC)
    today = now.date()
    since = feed_since()
    have = feed_last_dates(db, "NGX", "ngnmarket")
    # Once after the close (the 14:30 UTC run), not every later run: today's bar for every listed
    # company also comes from the company list (``feed_ngx_list``), and the REST quota is monthly.
    after_close = now.weekday() < 5 and time(14, 30) <= now.time() < time(14, 45)
    want = [s for s in feed_symbols(db, "NGX") if s not in have or (after_close and have[s] < today.isoformat())
            or have[s] < (today - timedelta(days=4)).isoformat()]
    if not want:
        return {"inserted": 0, "fetched": 0, "errors": []}
    prov = NGNMarketHistoricalProvider()
    recs: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for sym in want:
        try:
            ser = prov.fetch_equity_history(sym, since, today, force_refresh=True)
            recs += feed_records("NGX", sym, list(ser.bars), since, now)
        except Exception as exc:  # noqa: BLE001 - isolate per instrument
            errors.append({"instrument": f"feed:NGX:{sym}", "error": str(exc)[:300]})
    return {**push_feed(db, recs, "ngnmarket"), "fetched": len(want), "errors": errors}


def parse_ngx_stream(message: str | bytes, now: datetime | None = None) -> list[dict[str, Any]]:
    """NGNMarket's prices-channel snapshot as today's NGX bars (only instruments that have
    traded today: day_high and day_low stay null until the first trade)."""
    now = now or datetime.now(UTC)
    data = json.loads(message)
    if not isinstance(data, dict) or data.get("type") not in ("snapshot", "update"):
        raise ValueError(f"unexpected NGNMarket stream message: {str(data)[:200]}")
    lagos = timedelta(hours=1)
    today = (now + lagos).date()
    out = []
    for e in data.get("prices") or []:
        try:
            price = float(e["price"])
            hi, lo = e.get("day_high"), e.get("day_low")
            seen = datetime.fromisoformat(str(e["last_updated"]))
        except (KeyError, TypeError, ValueError):
            continue
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=UTC)
        if price <= 0 or hi is None or lo is None or (seen + lagos).date() != today:
            continue
        hi, lo = float(hi), float(lo)
        if hi < lo:
            continue
        vol = e.get("volume")
        out.append({"market": "NGX", "symbol": str(e["symbol"]).upper(), "bar_date": today.isoformat(),
                    "open": float(e["open"]) if e.get("open") else None, "high": max(hi, price), "low": min(lo, price),
                    "close": price, "volume": float(vol) if isinstance(vol, (int, float)) else None,
                    "volume_status": "reported" if isinstance(vol, (int, float)) else "not_reported",
                    "trading_status": "normal", "observed_at": seen.astimezone(UTC).isoformat(),
                    "published_at": now.isoformat()})
    return out


def ngx_stream_snapshot(symbols: list[str], api_key: str, timeout: float = 20.0) -> list[str]:
    """One snapshot from NGNMarket's prices channel (wss://api.ngnmarket.com/v1/ws/prices): connect
    with the symbol list, read the first message, close. Refused for too many symbols, the list is
    retried in chunks of 10 (the smallest plan's limit), one connection at a time."""
    import importlib
    import urllib.parse

    # websockets comes with uvicorn[standard] (pinned in requirements.txt); imported by name so the
    # module loads where it is absent (tests, research).
    connect = importlib.import_module("websockets.sync.client").connect
    InvalidStatus = importlib.import_module("websockets.exceptions").InvalidStatus

    def one(chunk: list[str]) -> str:
        q = urllib.parse.urlencode({"api_key": api_key, "symbols": ",".join(chunk)})
        with connect(f"wss://api.ngnmarket.com/v1/ws/prices?{q}", open_timeout=timeout, close_timeout=5) as ws:
            msg = ws.recv(timeout=timeout)
        return msg if isinstance(msg, str) else msg.decode()
    try:
        return [one(symbols)]
    except InvalidStatus as exc:
        if exc.response.status_code != 429 or len(symbols) <= 10:
            raise RuntimeError(f"NGNMarket stream refused the connection: HTTP {exc.response.status_code}") from None
    return [one(symbols[i:i + 10]) for i in range(0, len(symbols), 10)]


def feed_ngx_intraday(db: Database, now: datetime | None = None) -> dict[str, Any]:
    """During the NGX session, today's prices from NGNMarket's stream revise today's bar in
    Lombard's store (NGNMarket refreshes NGX prices about every 20 minutes)."""
    now = now or datetime.now(UTC)
    if now.weekday() >= 5 or not (NGX_SESSION_UTC[0] <= now.time() < NGX_SESSION_UTC[1]):
        return {"skipped": "outside the NGX session"}
    from app.historical_data.ngnmarket import NGNMarketHistoricalProvider
    key = NGNMarketHistoricalProvider()._api_key()
    recs: list[dict[str, Any]] = []
    syms = sorted(set(product_symbols(db, "NGX")) | set(FEED_UNIVERSE["NGX"]))[:NGX_STREAM_MAX]
    for msg in ngx_stream_snapshot(syms, key):
        recs += parse_ngx_stream(msg, now)
    return {**push_feed(db, recs, "ngnmarket_stream"), "traded_today": len(recs)}


NGX_STREAM_MAX = 30     # NGNMarket Hobby plan: 30 symbols per WebSocket connection


def ngx_list_due(now: datetime) -> bool:
    """When the company-list feed runs (the ingest schedule fires every 15 minutes): every 30
    minutes during the NGX session and twice after the close; about 45 list calls a day."""
    if now.weekday() >= 5:
        return False
    t = now.time()
    if NGX_SESSION_UTC[0] <= t < NGX_SESSION_UTC[1]:
        return now.minute < 15 or 30 <= now.minute < 45
    return (t.hour == 14 and 30 <= now.minute < 45) or (t.hour == 16 and now.minute < 15)


def parse_ngx_list(companies: list[dict[str, Any]], now: datetime | None = None) -> list[dict[str, Any]]:
    """NGNMarket's company list (price, day high and low, volume and the update time for every
    listed company) as today's NGX bars; the same reading as the price stream's snapshot."""
    return parse_ngx_stream(json.dumps({"type": "snapshot", "prices": companies}), now)


def feed_ngx_list(db: Database, now: datetime | None = None) -> dict[str, Any]:
    """Today's bar for every NGX-listed company from NGNMarket's company list (four calls for all
    of them), so every stock Lombard can value is priced during the day and after the close."""
    now = now or datetime.now(UTC)
    if not ngx_list_due(now):
        return {"skipped": "not a list window"}
    from app.historical_data.ngnmarket import NGNMarketHistoricalProvider
    prov = NGNMarketHistoricalProvider()
    comps = prov.fetch_company_list(force_refresh=True)
    recs = parse_ngx_list(comps, now)
    return {**push_feed(db, recs, "ngnmarket_list"), "listed": len(comps), "traded_today": len(recs),
            "quota": {k: v for k, v in prov.quota_metadata.items() if k in ("plan", "calls_used", "calls_remaining")}}


def feed_crypto(db: Database, bars: dict[str, list[Any]]) -> dict[str, Any]:
    """Crypto daily bars fetched this run (Coinbase) into Lombard's store."""
    since = feed_since()
    want = set(product_crypto_symbols(db))
    recs: list[dict[str, Any]] = []
    for key, series in bars.items():
        parts = key.split(":")
        if parts and parts[0].upper() in CRYPTO_EXCHANGES and len(parts) > 1 and parts[1].upper() in want:
            recs += feed_records("CRYPTO", parts[1], list(series), since)
    return push_feed(db, recs, "coinbase")


def kraken_tokenized_bars(pair: str) -> list[Any]:
    """Kraken daily bars for one tokenized stock (public market data)."""
    import urllib.request
    url = f"https://api.kraken.com/0/public/OHLC?asset_class=tokenized_asset&pair={pair}&interval=1440"
    with urllib.request.urlopen(url, timeout=30) as r:  # nosec B310 - fixed public endpoint
        res = json.loads(r.read().decode())
    if res.get("error"):
        raise RuntimeError(f"Kraken {pair}: {res['error']}")
    rows = next(v for k, v in res["result"].items() if k != "last")
    return [SimpleNamespace(timestamp=datetime.fromtimestamp(int(b[0]), UTC).date(), open=float(b[1]), high=float(b[2]),
                            low=float(b[3]), close=float(b[4]), adjusted_close=None, volume=float(b[6]),
                            trade_status="traded" if float(b[6]) > 0 else "no_trade") for b in rows[-10:]]


def feed_tokenized(db: Database, now: datetime | None = None, per_run: int = 20) -> dict[str, Any]:
    """Tokenized stocks' daily bars from Kraken (11 Dec 2026): every held one each run, and the
    rest in turns of ``per_run`` (each about once an hour) so all are current."""
    from app.lab import data as labdata
    now = now or datetime.now(UTC)
    pairs = labdata.tokenized_pairs()
    if not pairs:
        return {"skipped": "no tokenized stocks in the crypto dataset"}
    held = set(product_symbols(db, "CRYPTO")) & set(pairs)
    have = feed_last_dates(db, "CRYPTO", "kraken")
    yday = (now.date() - timedelta(days=1)).isoformat()
    stale = sorted((s_ for s_ in pairs if s_ not in held and have.get(s_, "") < yday), key=lambda s_: have.get(s_, ""))
    want = sorted(held) + stale[:per_run]
    since = feed_since()
    recs: list[dict[str, Any]] = []
    errors = []
    for s_ in want:
        try:
            recs += feed_records("CRYPTO", s_, kraken_tokenized_bars(pairs[s_]), since, now)
        except Exception as exc:  # noqa: BLE001
            errors.append({"instrument": f"kraken:{s_}", "error": str(exc)[:200]})
    return {**push_feed(db, recs, "kraken"), "held": len(held), "fetched": len(want), "errors": errors[:5]}


def push_venue_quotes(db: Database, symbols: list[str], venue: str = "coinbase") -> dict[str, Any]:
    """One venue's public bid/ask (Coinbase), stored under the venue's name so institutions
    that choose ``venue:coinbase`` value on it; Lombard's default quotes are unchanged."""
    if not symbols:
        return {"added": 0}
    from app.historical_data import crypto_venues as CV
    from app.product import marketfeed
    qs = CV.quotes(symbols, venue)
    if not qs:
        return {"added": 0}
    with db.transaction("*") as conn:
        return marketfeed.ingest_quotes(conn, qs, venue, "cri_ingestion")


FX_WINDOWS_UTC = (9, 13, 17)         # hours: Lombard's exchange rates are refreshed up to three times a day


def fx_needs_refresh(db: Database, now: datetime | None = None) -> bool:
    t = now or datetime.now(UTC)
    if t.hour not in FX_WINDOWS_UTC or t.minute >= 5:
        return False
    with db.transaction("*") as conn:
        try:
            r = conn.fetchone("SELECT MAX(ingested_at) AS at FROM product_fx_rates WHERE tenant_id='lombard'")
        except Exception:  # noqa: BLE001 - older schema
            return False
    if not r or not r["at"]:
        return True
    return (t - datetime.fromisoformat(str(r["at"]))).total_seconds() > 3 * 3600


def backfill_fx(db: Database) -> dict[str, Any]:
    """Once: the full official USD/NGN history (CBN central rates and NFEM) that values naira loans
    on dollar collateral; later refreshes add the latest days."""
    from app.historical_data import fx_sources
    from app.product import datasources
    with db.transaction("*") as conn:
        try:
            r = conn.fetchone("SELECT COUNT(*) AS n FROM product_fx_rates WHERE tenant_id='lombard' AND base='USD' "
                              "AND quote='NGN'")
            n = r["n"] if r else 0
        except Exception:  # noqa: BLE001 - older schema
            return {"skipped": "schema"}
    if int(n or 0) >= 1000:
        return {"skipped": "present", "rows": int(n)}
    got = {"cbn_central": [r for r in fx_sources.cbn_central() if r["base"] == "USD"],
           "cbn_nfem": [{k: v for k, v in r.items() if k != "detail"} for r in fx_sources.cbn_nfem()]}
    added = {}
    for source, rates in got.items():
        added[source] = 0
        for k in range(0, len(rates), 2000):
            with db.transaction("*") as conn:
                added[source] += datasources.ingest_fx(conn, rates[k:k + 2000], source, "cri_ingestion")["added"]
    return {"added": added}


def ingest_fx(db: Database) -> dict[str, Any]:
    """Lombard's exchange rates: CBN NFEM (official USD/NGN), CBN central rates and ECB
    reference rates, each stored with its source (duplicates skipped)."""
    from app.historical_data import fx_sources
    from app.product import datasources
    got, errors = fx_sources.daily_lombard()
    added = {}
    with db.transaction("*") as conn:
        for source, rates in got.items():
            if rates:
                added[source] = datasources.ingest_fx(conn, rates[-2000:], source, "cri_ingestion")["added"]
    return {"added": added, "errors": errors}


CRYPTO_DAILY_WINDOWS_UTC = (1, 7)   # hours: the daily crypto bars are fetched at most twice a day


def crypto_needs_daily(db: Database, keys: list[str], today: date | None = None,
                       now: datetime | None = None) -> bool:
    """True when a crypto key lacks yesterday's (UTC) daily bar and this run falls in one of the
    two daily fetch windows (the first run of 01:00 or 07:00 UTC), so the 25-request daily
    Alpha Vantage quota is never exceeded by the 5-minute schedule."""
    if not keys:
        return False
    t = now or datetime.now(UTC)
    y0 = (today or t.date()) - timedelta(days=1)
    try:
        # Lombard's price store lacks yesterday for an eligible coin: fetch now (Coinbase's public
        # data has no daily quota), not only in the two daily windows.
        last = feed_last_dates(db, "CRYPTO")
        if any(last.get(k.split(":")[1], "") < y0.isoformat() for k in keys if ":" in k):
            return True
    except Exception:  # noqa: BLE001, S110 - no product tables in this deployment: the windows apply
        pass
    if t.hour not in CRYPTO_DAILY_WINDOWS_UTC or t.minute >= 5:
        return False
    y = (today or datetime.now(UTC).date()) - timedelta(days=1)
    with db.transaction("*") as conn:
        for k in keys:
            r = conn.fetchone("SELECT MAX(bar_date) AS d FROM market_bars WHERE stable_key=%s", (k,))
            if not r or not r["d"] or str(r["d"])[:10] < y.isoformat():
                return True
    return False


def load_bars(stable_key: str, limit: int = 320) -> list[dict[str, Any]]:
    from app.platform.db import current_connection

    rows = current_connection().fetchall(
        "SELECT bar_date, open, high, low, close, volume, range_reported, volume_reported FROM market_bars WHERE stable_key=%s "
        "ORDER BY bar_date DESC LIMIT %s", (stable_key, limit))
    return list(reversed(rows))
