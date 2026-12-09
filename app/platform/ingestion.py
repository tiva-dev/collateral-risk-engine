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
    """Instruments of ``market`` held by active product loans (all institutions)."""
    try:
        with db.transaction("*") as conn:
            rows = conn.fetchall("SELECT l.market AS m, p.holdings AS h FROM product_loans l JOIN product_portfolios p "
                                 "ON p.tenant_id=l.tenant_id AND p.portfolio_id=l.portfolio_id WHERE (l.market=%s OR "
                                 "l.market LIKE %s OR l.market LIKE %s) AND l.state IN ('active','in_recovery','settling')",
                                 (market, "%+%", "%@%"))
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
