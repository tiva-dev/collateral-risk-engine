"""Successor operational market-data path (F11), provider-independent.

Bars arrive from any provider adapter through one ingestion interface and are stored with
their provenance and three timestamps: when the market observed them (``observed_at``),
when the provider published them (``published_at``) and when CRI ingested them
(``ingested_at``). The store is append-only by revision:

* an identical payload for the same market, symbol and session is a duplicate (no new row);
* a different payload is a correction: revision + 1, the earlier revision kept;
* a session older than the latest stored one is accepted as a backfill and flagged
  (out-of-order arrival never overwrites a newer correction of the same session);
* volume status distinguishes reported volume, volume not reported (no execution evidence)
  and an observed no-trade session; trading status distinguishes normal trading, a verified
  suspension or halt and closes at a price limit;
* quality checks reject inconsistent bars (non-positive prices, high below low, volume on a
  suspended session) and flag late publication.

The product's valuation, execution evidence and freshness use the latest revision of an
ingested session in preference to the examined dataset. No paid feed or credential is
connected in this environment: ingestion is exercised by tests and the staging E2E.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from typing import Any

VOLUME_STATUS = ("reported", "not_reported", "no_trade")
TRADING_STATUS = ("normal", "suspended", "halted", "limit_up", "limit_down")
LATE_PUBLICATION_DAYS = 3

M15 = """
CREATE TABLE IF NOT EXISTS product_market_bars (
  market TEXT NOT NULL,
  symbol TEXT NOT NULL,
  bar_date TEXT NOT NULL,
  revision INTEGER NOT NULL,
  open DOUBLE PRECISION,
  high DOUBLE PRECISION,
  low DOUBLE PRECISION,
  close DOUBLE PRECISION NOT NULL,
  volume DOUBLE PRECISION,
  volume_status TEXT NOT NULL CHECK (volume_status IN ('reported','not_reported','no_trade')),
  trading_status TEXT NOT NULL CHECK (trading_status IN ('normal','suspended','halted','limit_up','limit_down')),
  source TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  published_at TEXT NOT NULL,
  ingested_at {TS} NOT NULL,
  ingested_by TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  flags TEXT NOT NULL,
  PRIMARY KEY (market, symbol, bar_date, revision)
);
CREATE INDEX IF NOT EXISTS product_market_bars_latest ON product_market_bars(market, symbol, bar_date, revision);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _ts(x: Any, name: str) -> str:
    if not isinstance(x, str):
        raise ValueError(f"{name} must be an ISO 8601 timestamp")  # noqa: TRY004 (input validation)
    try:
        datetime.fromisoformat(x)
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO 8601 timestamp") from exc
    return x


def _num(x: Any, name: str, allow_none: bool = False) -> float | None:
    if x is None and allow_none:
        return None
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise ValueError(f"{name} must be a number")  # noqa: TRY004 (input validation)
    return float(x)


def validate(bar: dict[str, Any]) -> dict[str, Any]:
    bad = sorted(set(bar) - {"market", "symbol", "bar_date", "open", "high", "low", "close", "volume", "volume_status",
                             "trading_status", "observed_at", "published_at"})
    if bad:
        raise ValueError(f"unknown bar fields: {bad}")
    m = str(bar.get("market", "")).upper()
    if m not in ("NGX", "US", "CRYPTO"):
        raise ValueError("market must be NGX, US or CRYPTO")
    sym = str(bar.get("symbol", "")).upper()
    if not sym or len(sym) > 20 or not sym.replace(".", "").replace("-", "").isalnum():
        raise ValueError("symbol must be a short alphanumeric code")
    try:
        d = date.fromisoformat(str(bar.get("bar_date")))
    except ValueError as exc:
        raise ValueError("bar_date must be an ISO date") from exc
    close = _num(bar.get("close"), "close")
    o, h, lo = (_num(bar.get(k), k, True) for k in ("open", "high", "low"))
    vol = _num(bar.get("volume"), "volume", True)
    vs, ts = bar.get("volume_status"), bar.get("trading_status", "normal")
    if vs not in VOLUME_STATUS:
        raise ValueError(f"volume_status must be one of {list(VOLUME_STATUS)}")
    if ts not in TRADING_STATUS:
        raise ValueError(f"trading_status must be one of {list(TRADING_STATUS)}")
    if close is None or close <= 0 or any(x is not None and x <= 0 for x in (o, h, lo)):
        raise ValueError("prices must be positive")
    if h is not None and lo is not None and h < lo:
        raise ValueError("high is below low")
    if vs == "reported" and (vol is None or vol < 0):
        raise ValueError("reported volume must be a non-negative number")
    if vs == "no_trade" and vol not in (None, 0.0):
        raise ValueError("a no-trade session has zero volume")
    if ts in ("suspended", "halted") and vol:
        raise ValueError("volume reported on a suspended or halted session")
    return {"market": m, "symbol": sym, "bar_date": d.isoformat(), "open": o, "high": h, "low": lo, "close": close,
            "volume": (0.0 if vs == "no_trade" else vol if vs == "reported" else None), "volume_status": vs,
            "trading_status": ts, "observed_at": _ts(bar.get("observed_at"), "observed_at"),
            "published_at": _ts(bar.get("published_at"), "published_at")}


def ingest(conn: Any, bars: list[dict[str, Any]], source: str, actor: str,
           tenant_id: str | None = None) -> dict[str, Any]:
    """Bars into Lombard's store or, with ``tenant_id``, into that institution's own store
    (its connected data source, used only for its account; ``app.product.datasources``)."""
    tb, tw, tv = (("product_client_bars", "tenant_id=%s AND ", (tenant_id,)) if tenant_id
                  else ("product_market_bars", "", ()))
    if not isinstance(source, str) or not 1 <= len(source) <= 64:
        raise ValueError("source must be a short identifier")
    if not isinstance(bars, list) or not 1 <= len(bars) <= 5000:
        raise ValueError("between 1 and 5000 bars per request")
    out: dict[str, Any] = {"inserted": 0, "duplicates": 0, "corrections": 0, "backfills": 0, "late_publications": 0,
                           "rejected": []}
    for i, raw in enumerate(bars):
        try:
            b = validate(raw if isinstance(raw, dict) else {})
        except ValueError as exc:
            out["rejected"].append({"index": i, "reason": str(exc)})
            continue
        payload = {k: b[k] for k in ("open", "high", "low", "close", "volume", "volume_status", "trading_status")}
        h = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        conn.advisory_lock(f"bars:{b['market']}:{b['symbol']}")
        cur = conn.fetchone(f"SELECT revision, payload_sha256 FROM {tb} WHERE {tw}market=%s AND symbol=%s AND "  # nosec B608
                            "bar_date=%s ORDER BY revision DESC LIMIT 1", (*tv, b["market"], b["symbol"], b["bar_date"]))
        if cur is not None and cur["payload_sha256"] == h:
            out["duplicates"] += 1
            continue
        flags = []
        last = conn.fetchone(f"SELECT MAX(bar_date) AS d FROM {tb} WHERE {tw}market=%s AND symbol=%s",  # nosec B608
                             (*tv, b["market"], b["symbol"]))
        if last and last["d"] and b["bar_date"] < last["d"]:
            flags.append("backfill")
            out["backfills"] += 1
        pub = datetime.fromisoformat(b["published_at"]).date()
        if (pub - date.fromisoformat(b["bar_date"])).days > LATE_PUBLICATION_DAYS:
            flags.append("late_publication")
            out["late_publications"] += 1
        rev = 1 if cur is None else int(cur["revision"]) + 1
        if rev > 1:
            flags.append("correction")
            out["corrections"] += 1
        conn.execute(f"INSERT INTO {tb} ({'tenant_id, ' if tenant_id else ''}market, symbol, bar_date, revision, "  # nosec B608
                     "open, high, low, close, volume, volume_status, trading_status, source, observed_at, published_at, "
                     f"ingested_at, ingested_by, payload_sha256, flags) VALUES ({'%s,' if tenant_id else ''}"
                     "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (*tv, b["market"], b["symbol"], b["bar_date"], rev, b["open"], b["high"], b["low"], b["close"],
                      b["volume"], b["volume_status"], b["trading_status"], source, b["observed_at"],
                      b["published_at"], _now(), actor, h, json.dumps(flags)))
        out["inserted"] += 1
    return out


def latest(conn: Any, market: str, symbol: str, on: date, exact: bool = True, tenant_id: str | None = None,
           source: str | None = None) -> dict[str, Any] | None:
    """The latest revision of the session ``on`` (``exact``) or of the last session on or
    before ``on``: from Lombard's store, or an institution's own (``tenant_id``); optionally
    from one source only."""
    op = "=" if exact else "<="
    tb, tw, tv = (("product_client_bars", "tenant_id=%s AND ", (tenant_id,)) if tenant_id
                  else ("product_market_bars", "", ()))
    sw, sv = ("source=%s AND ", (source,)) if source else ("", ())
    r = conn.fetchone(f"SELECT * FROM {tb} WHERE {tw}{sw}market=%s AND symbol=%s AND bar_date {op} %s "  # nosec B608
                      "ORDER BY bar_date DESC, revision DESC LIMIT 1", (*tv, *sv, market, symbol.upper(), on.isoformat()))
    return dict(r) if r else None


def status(conn: Any, market: str, sessions: list[date], as_of: date) -> dict[str, Any]:
    """Freshness and quality of the ingested feed: per symbol, the last session, sessions
    behind the current session, revisions and flags. Data freshness is reported separately
    from calculation frequency."""
    rows = conn.fetchall("SELECT symbol, MAX(bar_date) AS last, COUNT(*) AS n, MAX(revision) AS max_rev, "
                         "MAX(ingested_at) AS ingested FROM product_market_bars WHERE market=%s GROUP BY symbol",
                         (market,))
    out = {}
    for r in rows:
        last = date.fromisoformat(r["last"])
        behind = sum(1 for d in sessions if last < d <= as_of)
        out[r["symbol"]] = {"last_session": r["last"], "sessions_behind": behind, "rows": int(r["n"]),
                            "max_revision": int(r["max_rev"]), "last_ingested_at": str(r["ingested"]),
                            "fresh": behind == 0}
    return {"market": market, "as_of": as_of.isoformat(), "symbols": out,
            "source": "successor ingestion store (provider-independent)",
            "reading": "a symbol is fresh when its latest session is the current exchange session"}


# ------------------------------------------------------------------ live quotes (7 Dec 2026)
# Real-time bid and ask from a quote feed (a paid exchange or broker feed, Alpaca's crypto
# quotes). When a fresh quote exists the engine values the position at the mid and sells at
# the bid with the quoted spread; otherwise it uses the last close and the spread estimated
# from daily price ranges, and says so.

QUOTE_MAX_AGE_SECONDS = {"CRYPTO": 300, "US": 900, "NGX": 900}

M18 = """
CREATE TABLE IF NOT EXISTS product_market_quotes (
  market TEXT NOT NULL,
  symbol TEXT NOT NULL,
  quoted_at TEXT NOT NULL,
  source TEXT NOT NULL,
  bid DOUBLE PRECISION NOT NULL,
  ask DOUBLE PRECISION NOT NULL,
  last DOUBLE PRECISION,
  ingested_at {TS} NOT NULL,
  ingested_by TEXT NOT NULL,
  PRIMARY KEY (market, symbol, quoted_at, source)
);
CREATE INDEX IF NOT EXISTS product_market_quotes_latest ON product_market_quotes(market, symbol, quoted_at);
"""


def validate_quote(q: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(q, dict):
        raise ValueError("each quote must be an object")  # noqa: TRY004 (input validation)
    m = str(q.get("market", "")).upper()
    if m not in QUOTE_MAX_AGE_SECONDS:
        raise ValueError("market must be NGX, US or CRYPTO")
    sym = str(q.get("symbol", "")).upper().strip()
    if not sym:
        raise ValueError("symbol is required")
    at = _ts(q.get("quoted_at"), "quoted_at")
    if datetime.fromisoformat(at).tzinfo is None:
        raise ValueError("quoted_at must carry a time zone")
    bid, ask = _num(q.get("bid"), "bid"), _num(q.get("ask"), "ask")
    last = _num(q.get("last"), "last", allow_none=True)
    if not (bid and ask and bid > 0 and ask >= bid):
        raise ValueError("a quote needs 0 < bid <= ask")
    if (ask - bid) / ((ask + bid) / 2) > 0.5:
        raise ValueError("bid-ask spread above 50% of the mid: rejected as inconsistent")
    return {"market": m, "symbol": sym, "quoted_at": at, "bid": bid, "ask": ask, "last": last}


def ingest_quotes(conn: Any, quotes: list[dict[str, Any]], source: str, actor: str,
                  tenant_id: str | None = None) -> dict[str, Any]:
    tb, tw, tv = (("product_client_quotes", "tenant_id=%s AND ", (tenant_id,)) if tenant_id
                  else ("product_market_quotes", "", ()))
    if not isinstance(quotes, list) or not quotes:
        raise ValueError("quotes must be a non-empty list")
    if len(quotes) > 5000:
        raise ValueError("at most 5000 quotes per request")
    added, dup, rejected = 0, 0, []
    for k, raw in enumerate(quotes):
        try:
            q = validate_quote(raw)
        except ValueError as exc:
            rejected.append({"index": k, "reason": str(exc)})
            continue
        if conn.fetchone(f"SELECT 1 AS x FROM {tb} WHERE {tw}market=%s AND symbol=%s AND quoted_at=%s "  # nosec B608
                         "AND source=%s", (*tv, q["market"], q["symbol"], q["quoted_at"], source)):
            dup += 1
            continue
        conn.execute(f"INSERT INTO {tb} ({'tenant_id, ' if tenant_id else ''}market, symbol, quoted_at, source, "  # nosec B608
                     f"bid, ask, last, ingested_at, ingested_by) VALUES ({'%s,' if tenant_id else ''}"
                     "%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (*tv, q["market"], q["symbol"], q["quoted_at"], source, q["bid"], q["ask"], q["last"], _now(),
                      actor))
        added += 1
    return {"added": added, "duplicates": dup, "rejected": rejected}


def latest_quote(conn: Any, market: str, symbol: str, now: datetime | None = None, tenant_id: str | None = None,
                 source: str | None = None) -> dict[str, Any] | None:
    """The latest quote if it is fresh enough to act on (QUOTE_MAX_AGE_SECONDS), else None:
    from Lombard's store or an institution's own (``tenant_id``); optionally one source only."""
    tb, tw, tv = (("product_client_quotes", "tenant_id=%s AND ", (tenant_id,)) if tenant_id
                  else ("product_market_quotes", "", ()))
    sw, sv = ("source=%s AND ", (source,)) if source else ("", ())
    r = conn.fetchone(f"SELECT quoted_at, source, bid, ask, last FROM {tb} WHERE {tw}{sw}market=%s AND "  # nosec B608
                      "symbol=%s ORDER BY quoted_at DESC LIMIT 1", (*tv, *sv, market.upper(), symbol.upper()))
    if not r:
        return None
    t = datetime.fromisoformat(str(r["quoted_at"]))
    age = ((now or datetime.now(UTC)) - t).total_seconds()
    if age > QUOTE_MAX_AGE_SECONDS.get(market.upper(), 900) or age < -60:
        return None
    bid, ask = float(r["bid"]), float(r["ask"])
    mid = (bid + ask) / 2
    return {"bid": bid, "ask": ask, "mid": mid, "spread": (ask - bid) / mid, "last": r["last"],
            "quoted_at": str(r["quoted_at"]), "source": r["source"], "age_seconds": round(age, 1)}
