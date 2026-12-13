"""Data sources: Lombard's defaults and each institution's own (9 Dec 2026).

Lombard keeps a default source per market and data type (prices, live quotes, exchange
rates), shared by every institution. An institution can instead use:

* ``venue:<name>``: one venue's data that Lombard collects (for example ``venue:coinbase``), or
* ``client``: its own data, pushed through the API for its account only (an exchange using its
  own prices, a bank using its treasury FX rate).

Each choice says whether Lombard's data fills in when the chosen source has nothing fresh
(``fallback``); without fallback a missing value stays missing (fail closed) and the engine says
so. An institution's own data is stored per institution under row-level security and is never
used for another. Every value read says which source it came from. Choices are append-only
(a change is a new row), so the source behind any past assessment can be reconstructed.

Exchange rates live in one table: Lombard's rows (``tenant_id = 'lombard'``) are readable by
every institution; an institution's own rows only by itself.

New markets (a client connecting London or Johannesburg data) are not enabled by a data source
alone: a market needs its calendar, settlement and currency profile, enough history for the risk
models and a passed calibration check before lending against it (see
docs/product/DATA_SOURCES.md).
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

LOMBARD = "lombard"
DATA_TYPES = ("prices", "quotes", "fx")
MARKETS = ("NGX", "US", "CRYPTO", "FX")
FX_KINDS = ("official", "reference", "market", "client")
DEFAULTS = {  # Lombard's default source per market and data type (documentation and the API)
    ("NGX", "prices"): "NGX market data feed", ("US", "prices"): "Alpaca (US equities)",
    ("CRYPTO", "prices"): "Alpha Vantage daily (moving to Coinbase Exchange after the data-source study)",
    ("NGX", "quotes"): "none yet (closes and estimated spreads)", ("US", "quotes"): "Alpaca",
    ("CRYPTO", "quotes"): "Alpaca crypto", ("FX", "fx"): "CBN NFEM official rate for NGN; ECB reference rates",
}
_CHOICE = re.compile(r"^(lombard|client|venue:[a-z0-9_\-]{2,32})$")
_CCY = re.compile(r"^[A-Z]{3}$")

M22 = """
CREATE TABLE IF NOT EXISTS product_data_sources (
  tenant_id TEXT NOT NULL,
  market TEXT NOT NULL,
  data_type TEXT NOT NULL CHECK (data_type IN ('prices','quotes','fx')),
  choice TEXT NOT NULL,
  fallback INTEGER NOT NULL,
  label TEXT,
  reason TEXT,
  set_by TEXT NOT NULL,
  set_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, market, data_type, set_at)
);
CREATE TABLE IF NOT EXISTS product_client_bars (
  tenant_id TEXT NOT NULL,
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
  ingested_at TEXT NOT NULL,
  ingested_by TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  flags TEXT NOT NULL,
  PRIMARY KEY (tenant_id, market, symbol, bar_date, revision)
);
CREATE TABLE IF NOT EXISTS product_client_quotes (
  tenant_id TEXT NOT NULL,
  market TEXT NOT NULL,
  symbol TEXT NOT NULL,
  quoted_at TEXT NOT NULL,
  source TEXT NOT NULL,
  bid DOUBLE PRECISION NOT NULL,
  ask DOUBLE PRECISION NOT NULL,
  last DOUBLE PRECISION,
  ingested_at TEXT NOT NULL,
  ingested_by TEXT NOT NULL,
  PRIMARY KEY (tenant_id, market, symbol, quoted_at, source)
);
CREATE TABLE IF NOT EXISTS product_fx_rates (
  tenant_id TEXT NOT NULL,
  base TEXT NOT NULL,
  quote TEXT NOT NULL,
  rate_date TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('official','reference','market','client')),
  source TEXT NOT NULL,
  rate DOUBLE PRECISION NOT NULL,
  observed_at TEXT NOT NULL,
  ingested_at TEXT NOT NULL,
  ingested_by TEXT NOT NULL,
  PRIMARY KEY (tenant_id, base, quote, rate_date, source)
);
CREATE INDEX IF NOT EXISTS product_fx_rates_latest ON product_fx_rates(tenant_id, base, quote, rate_date);
"""

TABLES = ("product_data_sources", "product_client_bars", "product_client_quotes")


def rls() -> str:
    out = []
    for table in TABLES:
        out += [f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;", f"DROP POLICY IF EXISTS tenant_isolation ON {table};",
                (f"CREATE POLICY tenant_isolation ON {table} USING (current_setting('cri.tenant_id', true) = '*' OR "
                 "tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK (current_setting('cri.tenant_id', true) "
                 "= '*' OR tenant_id = current_setting('cri.tenant_id', true));")]
    # Exchange rates: Lombard's rows are readable by everyone, written only by operations.
    out += ["ALTER TABLE product_fx_rates ENABLE ROW LEVEL SECURITY;",
            "DROP POLICY IF EXISTS tenant_isolation ON product_fx_rates;",
            ("CREATE POLICY tenant_isolation ON product_fx_rates USING (current_setting('cri.tenant_id', true) = '*' OR "
             "tenant_id = 'lombard' OR tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK ("
             "current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true));")]
    return "\n".join(out)


def revoke() -> str:
    """Source choices and exchange rates are append-only for the application logins."""
    template = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '@ROLE@') THEN
    REVOKE UPDATE, DELETE, TRUNCATE ON product_data_sources FROM @ROLE@;
    REVOKE UPDATE, DELETE, TRUNCATE ON product_fx_rates FROM @ROLE@;
  END IF;
END $$;
"""
    return "".join(template.replace("@ROLE@", role) for role in ("cri_app", "cri_app_b"))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _tenant() -> str | None:
    from app.platform.context import current_principal
    p = current_principal()
    return p.tenant_id if p is not None and p.tenant_id not in ("*", "") else None


# --------------------------------------------------------------------------- choices

def choice(conn: Any, tenant_id: str | None, market: str, data_type: str) -> dict[str, Any]:
    if tenant_id:
        try:
            r = conn.fetchone("SELECT choice, fallback, label, set_at, set_by FROM product_data_sources WHERE "
                              "tenant_id=%s AND market=%s AND data_type=%s ORDER BY set_at DESC LIMIT 1",
                              (tenant_id, market.upper(), data_type))
        except Exception:  # noqa: BLE001 - older schema: Lombard's defaults
            r = None
        if r:
            return {"choice": r["choice"], "fallback": bool(r["fallback"]), "label": r["label"],
                    "set_at": r["set_at"], "set_by": r["set_by"]}
    return {"choice": LOMBARD, "fallback": True, "label": DEFAULTS.get((market.upper(), data_type))}


def set_choice(conn: Any, tenant_id: str, market: str, data_type: str, choice_: str, fallback: bool,
               label: str | None, reason: str | None, actor: str) -> dict[str, Any]:
    m, dt = market.upper(), data_type
    if m not in MARKETS or dt not in DATA_TYPES or (dt == "fx") != (m == "FX"):
        raise ValueError("market must be NGX, US or CRYPTO with prices or quotes, or FX with fx")
    if not isinstance(choice_, str) or not _CHOICE.match(choice_):
        raise ValueError("source must be lombard, client or venue:<name>")
    if choice_.startswith("venue:") and dt == "fx":
        raise ValueError("exchange rates come from Lombard's sources or the institution's own")
    if label is not None and len(label) > 120:
        raise ValueError("label: at most 120 characters")
    at = _now()
    conn.execute("INSERT INTO product_data_sources (tenant_id, market, data_type, choice, fallback, label, reason, "
                 "set_by, set_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (tenant_id, m, dt, choice_, int(bool(fallback)), label, (reason or "")[:500], actor, at))
    return {"market": m, "data_type": dt, "choice": choice_, "fallback": bool(fallback), "label": label, "set_at": at}


def overview(conn: Any, tenant_id: str) -> list[dict[str, Any]]:
    out = []
    for m in ("NGX", "US", "CRYPTO"):
        for dt in ("prices", "quotes"):
            out.append({"market": m, "data_type": dt, **choice(conn, tenant_id, m, dt),
                        "lombard_default": DEFAULTS.get((m, dt))})
    out.append({"market": "FX", "data_type": "fx", **choice(conn, tenant_id, "FX", "fx"),
                "lombard_default": DEFAULTS[("FX", "fx")]})
    return out


# --------------------------------------------------------------------------- reads (source-aware)

def latest_bar(conn: Any, market: str, symbol: str, on: date, exact: bool) -> dict[str, Any] | None:
    from app.product import marketfeed
    t = _tenant()
    c = choice(conn, t, market, "prices")
    r = None
    if c["choice"] == "client" and t:
        r = marketfeed.latest(conn, market, symbol, on, exact=exact, tenant_id=t)
    elif c["choice"].startswith("venue:"):
        r = marketfeed.latest(conn, market, symbol, on, exact=exact, source=c["choice"][6:])
    if r is None and (c["choice"] == LOMBARD or c["fallback"]):
        r = marketfeed.latest(conn, market, symbol, on, exact=exact)
        if r is not None and c["choice"] != LOMBARD:
            r = {**r, "fallback_from": c["choice"]}
    return r


def latest_quote(conn: Any, market: str, symbol: str) -> dict[str, Any] | None:
    from app.product import marketfeed
    t = _tenant()
    c = choice(conn, t, market, "quotes")
    q = None
    if c["choice"] == "client" and t:
        q = marketfeed.latest_quote(conn, market, symbol, tenant_id=t)
        if q is not None:
            q = {**q, "source": f"client:{q['source']}"}
    elif c["choice"].startswith("venue:"):
        q = marketfeed.latest_quote(conn, market, symbol, source=c["choice"][6:])
    if q is None and (c["choice"] == LOMBARD or c["fallback"]):
        q = marketfeed.latest_quote(conn, market, symbol)
        if q is not None and c["choice"] != LOMBARD:
            q = {**q, "fallback_from": c["choice"]}
    return q


def supplement_rows(conn: Any, market: str, symbol: str, as_of: str) -> list[dict[str, Any]]:
    """Ingested sessions up to ``as_of`` (latest revision each) from the chosen price source,
    with Lombard's sessions filling dates the chosen source lacks when fallback is on."""
    t = _tenant()
    c = choice(conn, t, market, "prices")
    cols = "bar_date, revision, open, high, low, close, volume, volume_status, trading_status"

    def rows(sql: str, args: tuple[Any, ...]) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for r in conn.fetchall(sql, args):
            latest[r["bar_date"]] = dict(r)
        return latest
    chosen: dict[str, dict[str, Any]] = {}
    if c["choice"] == "client" and t:
        chosen = rows(f"SELECT {cols} FROM product_client_bars WHERE tenant_id=%s AND market=%s AND symbol=%s AND "  # nosec B608
                      "bar_date <= %s ORDER BY bar_date, revision", (t, market, symbol, as_of))
    elif c["choice"].startswith("venue:"):
        chosen = rows(f"SELECT {cols} FROM product_market_bars WHERE source=%s AND market=%s AND symbol=%s AND "  # nosec B608
                      "bar_date <= %s ORDER BY bar_date, revision", (c["choice"][6:], market, symbol, as_of))
    if c["choice"] == LOMBARD or c["fallback"]:
        base = rows(f"SELECT {cols} FROM product_market_bars WHERE market=%s AND symbol=%s AND bar_date <= %s "  # nosec B608
                    "ORDER BY bar_date, revision", (market, symbol, as_of))
        base.update(chosen)
        chosen = base
    return [chosen[d] for d in sorted(chosen)][-400:]


# --------------------------------------------------------------------------- exchange rates

def validate_rate(r: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(r, dict):
        raise ValueError("each rate must be an object")  # noqa: TRY004 (input validation)
    bad = sorted(set(r) - {"base", "quote", "rate_date", "rate", "kind", "observed_at"})
    if bad:
        raise ValueError(f"unknown rate fields: {bad}")
    b, q = str(r.get("base", "")).upper(), str(r.get("quote", "")).upper()
    if not (_CCY.match(b) and _CCY.match(q)) or b == q:
        raise ValueError("base and quote must be two different ISO currency codes")
    try:
        d = date.fromisoformat(str(r.get("rate_date")))
    except ValueError as exc:
        raise ValueError("rate_date must be YYYY-MM-DD") from exc
    x = r.get("rate")
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 < float(x) < 1e7:
        raise ValueError("rate must be a positive number")
    kind = str(r.get("kind") or "reference")
    if kind not in FX_KINDS:
        raise ValueError(f"kind must be one of {FX_KINDS}")
    obs = str(r.get("observed_at") or f"{d.isoformat()}T00:00:00+00:00")
    datetime.fromisoformat(obs)
    return {"base": b, "quote": q, "rate_date": d.isoformat(), "rate": float(x), "kind": kind, "observed_at": obs}


def ingest_fx(conn: Any, rates: list[dict[str, Any]], source: str, actor: str, tenant_id: str = LOMBARD
              ) -> dict[str, Any]:
    if not isinstance(rates, list) or not 1 <= len(rates) <= 5000:
        raise ValueError("between 1 and 5000 rates per request")
    if not isinstance(source, str) or not 1 <= len(source) <= 64:
        raise ValueError("source must be a short identifier")
    added, dup, rejected = 0, 0, []
    for k, raw in enumerate(rates):
        try:
            r = validate_rate(raw)
        except ValueError as exc:
            rejected.append({"index": k, "reason": str(exc)})
            continue
        if tenant_id != LOMBARD:
            r["kind"] = "client"
        if conn.fetchone("SELECT 1 AS x FROM product_fx_rates WHERE tenant_id=%s AND base=%s AND quote=%s AND "
                         "rate_date=%s AND source=%s", (tenant_id, r["base"], r["quote"], r["rate_date"], source)):
            dup += 1
            continue
        conn.execute("INSERT INTO product_fx_rates (tenant_id, base, quote, rate_date, kind, source, rate, observed_at, "
                     "ingested_at, ingested_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (tenant_id, r["base"], r["quote"], r["rate_date"], r["kind"], source, r["rate"], r["observed_at"],
                      _now(), actor))
        added += 1
    return {"added": added, "duplicates": dup, "rejected": rejected}


SOURCE_PREFERENCE = ("cbn_nfem", "cbn_central", "ecb", "alpha_vantage_fx")   # Lombard's order when several publish a pair


def _direct(conn: Any, tenant: str, b: str, q: str, on: date, max_age_days: int) -> dict[str, Any] | None:
    """The latest published b->q (or inverted q->b) rate within ``max_age_days`` of ``on``;
    the most recent date wins, then the source preference."""
    best = None
    for (x, y, inv) in ((b, q, False), (q, b, True)):
        rows = conn.fetchall("SELECT rate_date, kind, source, rate FROM product_fx_rates WHERE tenant_id=%s AND "
                             "base=%s AND quote=%s AND rate_date <= %s ORDER BY rate_date DESC LIMIT 20",
                             (tenant, x, y, on.isoformat()))
        for r in rows:
            age = (on - date.fromisoformat(r["rate_date"])).days
            if age > max_age_days:
                continue
            pref = SOURCE_PREFERENCE.index(r["source"]) if r["source"] in SOURCE_PREFERENCE else 99
            key = (-date.fromisoformat(r["rate_date"]).toordinal(), pref, inv)
            if best is None or key < best[0]:
                rate = 1.0 / float(r["rate"]) if inv else float(r["rate"])
                best = (key, {"rate": rate, "rate_date": r["rate_date"], "kind": r["kind"],
                              "source": (f"client:{r['source']}" if tenant != LOMBARD else r["source"]),
                              "inverted": inv, "age_days": age})
    return best[1] if best else None


def _rate(conn: Any, tenant: str, b: str, q: str, on: date, max_age_days: int) -> dict[str, Any] | None:
    """Direct, else crossed through one pivot currency (EUR, NGN or USD), saying so."""
    d = _direct(conn, tenant, b, q, on, max_age_days)
    if d is not None:
        return d
    for pivot in ("EUR", "NGN", "USD"):
        if pivot in (b, q):
            continue
        r1 = _direct(conn, tenant, b, pivot, on, max_age_days)
        r2 = _direct(conn, tenant, pivot, q, on, max_age_days) if r1 else None
        if r1 and r2:
            return {"rate": r1["rate"] * r2["rate"], "rate_date": min(r1["rate_date"], r2["rate_date"]),
                    "kind": "cross", "source": f"{r1['source']} x {r2['source']} (via {pivot})",
                    "age_days": max(r1["age_days"], r2["age_days"])}
    return None


def fx_series(conn: Any, base: str, quote: str) -> dict[str, float]:
    """The full daily history of base->quote by ISO date for valuing cross-currency collateral:
    the institution's own rates when it chose them (Lombard's filling gaps when fallback is on),
    else Lombard's; on each date the preferred source wins (official before reference)."""
    t = _tenant()
    c = choice(conn, t, "FX", "fx")

    def load(tenant: str) -> dict[str, float]:
        best: dict[str, tuple[int, float]] = {}
        for r in conn.fetchall("SELECT rate_date, source, rate FROM product_fx_rates WHERE tenant_id=%s AND base=%s "
                               "AND quote=%s", (tenant, base.upper(), quote.upper())):
            pref = SOURCE_PREFERENCE.index(r["source"]) if r["source"] in SOURCE_PREFERENCE else 99
            if r["rate_date"] not in best or pref < best[r["rate_date"]][0]:
                best[r["rate_date"]] = (pref, float(r["rate"]))
        return {d: v for d, (_p, v) in best.items()}
    own = load(t) if (c["choice"] == "client" and t) else {}
    if c["choice"] == "client" and not c["fallback"]:
        return dict(sorted(own.items()))
    out = load(LOMBARD)
    out.update(own)
    return dict(sorted(out.items()))


def fx_rate(conn: Any, base: str, quote: str, on: date, max_age_days: int = 7) -> dict[str, Any] | None:
    """The rate for base->quote on or before ``on`` from the institution's chosen source (its
    own rates, else Lombard's by source preference), inverting or crossing through one pivot
    currency when needed. None when nothing within ``max_age_days`` exists (the caller says so)."""
    t = _tenant()
    c = choice(conn, t, "FX", "fx")
    b, q = base.upper(), quote.upper()
    if b == q:
        return {"rate": 1.0, "source": "identity", "rate_date": on.isoformat()}
    out = _rate(conn, t, b, q, on, max_age_days) if (c["choice"] == "client" and t) else None
    if out is None and (c["choice"] != "client" or c["fallback"]):
        out = _rate(conn, LOMBARD, b, q, on, max_age_days)
        if out is not None and c["choice"] == "client":
            out = {**out, "fallback_from": "client"}
    return out
