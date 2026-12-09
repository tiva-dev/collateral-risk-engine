"""Data sources (9 Dec 2026): Lombard's defaults, an institution's own prices, quotes and
exchange rates (its account only), venue choices, fallback and fail-closed behaviour, and the
public-data parsers (Coinbase, Kraken, CBN, ECB)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from app.platform.context import Principal, reset_principal, set_principal
from app.product import datasources as DS
from app.product import service as S
from app.tests.test_product import as_, env  # noqa: F401


def _admin(env: dict) -> Any:  # noqa: F811
    return set_principal(Principal("tiva", "admin", "admin", "internal"))


def _quote(sym: str, bid: float, ask: float, at: datetime | None = None) -> dict[str, Any]:
    return {"market": "NGX", "symbol": sym, "bid": bid, "ask": ask,
            "quoted_at": (at or datetime.now(UTC)).isoformat()}


def test_institution_sources_are_isolated_and_fall_back(env: dict) -> None:  # noqa: F811
    db = env["db"]
    with db.transaction("*"):
        tok = _admin(env)
        try:
            S.grant_role("sbx", env["keys"]["ap1"].key_id, "approver", "admin:test")
            # Lombard's default quote for S0, and a Coinbase-like venue quote.
            S.ingest_market_quotes([_quote("S0", 99.0, 101.0)], "lombard_feed")
            S.ingest_market_quotes([_quote("S0", 89.0, 91.0)], "venue_x")
        finally:
            reset_principal(tok)
    with as_(env, "op"):
        assert DS.latest_quote(S.current_connection(), "NGX", "S0") is not None
        out = S.data_sources()
        assert {(r["market"], r["data_type"]) for r in out["sources"]} >= {("NGX", "prices"), ("FX", "fx")}
        assert all(r["choice"] == "lombard" for r in out["sources"])
        # Only an approver changes a source.
        with pytest.raises(S.Forbidden):
            S.set_data_source("NGX", "quotes", "client", True, None, None)
        # The institution's own quote, stored for its account only.
        S.ingest_client_quotes([_quote("S0", 199.0, 201.0)], "own_feed")
    with as_(env, "ap1"):
        with pytest.raises(S.ProductError):
            S.set_data_source("NGX", "quotes", "bloomberg!", True, None, None)
        S.set_data_source("NGX", "quotes", "client", True, "own feed", "test")
    with as_(env, "op"):
        q = DS.latest_quote(S.current_connection(), "NGX", "S0")
        assert q["mid"] == pytest.approx(200.0) and q["source"] == "client:own_feed"
    # Another institution never sees it: Lombard's latest applies there.
    with as_(env, "cop"):
        q = DS.latest_quote(S.current_connection(), "NGX", "S0")
        assert q["source"] in ("lombard_feed", "venue_x") and q["mid"] < 150
    # A venue choice reads that venue only.
    with as_(env, "ap1"):
        S.set_data_source("NGX", "quotes", "venue:venue_x", False, None, None)
    with as_(env, "op"):
        assert DS.latest_quote(S.current_connection(), "NGX", "S0")["mid"] == pytest.approx(90.0)
        # Without fallback a missing value stays missing (fail closed).
        assert DS.latest_quote(S.current_connection(), "NGX", "S1") is None
    with as_(env, "ap1"):
        S.set_data_source("NGX", "quotes", "client", True, None, None)
    with as_(env, "op"):
        # With fallback, Lombard's data fills an instrument the institution does not cover.
        with db.transaction("*"):
            tok = _admin(env)
            try:
                S.ingest_market_quotes([_quote("S1", 49.0, 51.0)], "lombard_feed")
            finally:
                reset_principal(tok)
        q = DS.latest_quote(S.current_connection(), "NGX", "S1")
        assert q["mid"] == pytest.approx(50.0) and q["fallback_from"] == "client"


def test_institution_bars_and_exchange_rates(env: dict) -> None:  # noqa: F811
    db = env["db"]
    d = date(2024, 6, 3)
    bar = {"market": "NGX", "symbol": "S2", "bar_date": d.isoformat(), "open": 10.0, "high": 11.0, "low": 9.5,
           "close": 10.5, "volume": 1000.0, "volume_status": "reported", "trading_status": "normal",
           "observed_at": f"{d.isoformat()}T15:00:00+01:00", "published_at": f"{d.isoformat()}T16:00:00+01:00"}
    with as_(env, "op"):
        assert S.ingest_client_bars([bar], "own_eod")["inserted"] == 1
    with as_(env, "ap1"):
        S.set_data_source("NGX", "prices", "client", False, None, None)
    with as_(env, "op"):
        r = DS.latest_bar(S.current_connection(), "NGX", "S2", d, exact=True)
        assert r["close"] == 10.5 and r["source"] == "own_eod"
        rows = DS.supplement_rows(S.current_connection(), "NGX", "S2", d.isoformat())
        assert [x["bar_date"] for x in rows] == [d.isoformat()]
    with as_(env, "cop"):
        assert DS.latest_bar(S.current_connection(), "NGX", "S2", d, exact=True) is None
    # Exchange rates: Lombard's (operations) for everyone; inverted and crossed when needed.
    today = datetime.now(UTC).date()
    with db.transaction("*"):
        tok = _admin(env)
        try:
            S.ingest_fx_rates([{"base": "USD", "quote": "NGN", "rate_date": today.isoformat(), "rate": 1390.0,
                                "kind": "official"}], "cbn_nfem")
            S.ingest_fx_rates([{"base": "USD", "quote": "NGN", "rate_date": today.isoformat(), "rate": 1385.0}],
                              "alpha_vantage_fx")
            S.ingest_fx_rates([{"base": "EUR", "quote": "USD", "rate_date": today.isoformat(), "rate": 1.10},
                               {"base": "EUR", "quote": "ZAR", "rate_date": today.isoformat(), "rate": 19.8}], "ecb")
            bad = S.ingest_fx_rates([{"base": "USD", "quote": "USD", "rate_date": today.isoformat(), "rate": 1}],
                                    "ecb")
            assert len(bad["rejected"]) == 1
        finally:
            reset_principal(tok)
    with as_(env, "cop"):
        r = S.fx_rate("USD", "NGN")
        assert r["rate"] == 1390.0 and r["source"] == "cbn_nfem"       # the official rate is preferred
        assert S.fx_rate("NGN", "USD")["rate"] == pytest.approx(1 / 1390.0)
        z = S.fx_rate("USD", "ZAR")
        assert z["rate"] == pytest.approx(19.8 / 1.10) and "via EUR" in z["source"]
        with pytest.raises(S.ProductError):
            S.fx_rate("USD", "JPY")
    # An institution's own FX rate, for its account only.
    with as_(env, "op"):
        S.ingest_fx_rates([{"base": "USD", "quote": "NGN", "rate_date": today.isoformat(), "rate": 1400.0}],
                          "treasury")
    with as_(env, "ap1"):
        S.set_data_source("FX", "fx", "client", True, "treasury rate", None)
    with as_(env, "op"):
        r = S.fx_rate("USD", "NGN")
        assert r["rate"] == 1400.0 and r["source"] == "client:treasury"
    with as_(env, "cop"):
        assert S.fx_rate("USD", "NGN")["rate"] == 1390.0
        with pytest.raises(S.ProductError):        # nothing within 7 days of a date a month before
            S.fx_rate("USD", "NGN", (today - timedelta(days=30)).isoformat())


def test_public_data_parsers() -> None:
    from app.historical_data import crypto_venues as CV
    from app.historical_data import fx_sources as FX
    nfem = FX.parse_cbn_nfem([{"closingrate": "1390.0000", "ratedate": "December-08-2026", "highestrate": "1392.5",
                               "lowestrate": "1387.5", "weightedAvgRate": "1389.9583", "noOfDeals": "286",
                               "nfeM_Total_Turnover": "867851637.23"}, {"ratedate": "bad", "weightedAvgRate": "1"}])
    assert nfem == [{"base": "USD", "quote": "NGN", "rate_date": "2026-12-08", "rate": 1389.9583, "kind": "official",
                     "detail": {"closing": 1390.0, "high": 1392.5, "low": 1387.5, "turnover_usd": 867851637.23,
                                "deals": 286.0}}]
    central = FX.parse_cbn_central([{"currency": "YUAN/RENMINBI", "ratedate": "2026-12-08", "centralrate": "208.1835"},
                                    {"currency": "UNKNOWN", "ratedate": "2026-12-08", "centralrate": "1"}])
    assert central == [{"base": "CNY", "quote": "NGN", "rate_date": "2026-12-08", "rate": 208.1835,
                        "kind": "official"}]
    ecb = FX.parse_ecb_csv("KEY,FREQ,CURRENCY,CURRENCY_DENOM,TIME_PERIOD,OBS_VALUE\n"
                           "EXR.D.GBP.EUR.SP00.A,D,GBP,EUR,2026-10-26,0.8382\n")
    assert ecb == [{"base": "EUR", "quote": "GBP", "rate_date": "2026-10-26", "rate": 0.8382, "kind": "reference"}]
    m = CV.book_metrics([(100.0, 5.0), (99.5, 10.0), (99.0, 50.0)], [(100.2, 5.0)], (500.0, 100000.0))
    assert m["ok"] and m["bid_depth_usd_within_bps"]["10"] == 500.0 and m["sell_cost_bps"]["100000"] is None
    assert m["sell_cost_bps"]["500"] == pytest.approx(1e4 * (1 - 100.0 / 100.1))
    assert CV.kraken_pair("BTC") == "XBTUSD" and CV.kraken_pair("ETH") == "ETHUSD"


def test_us_quotes_parse_and_the_feed_is_one_setting(monkeypatch: Any) -> None:
    from app.platform import ingestion
    qs = ingestion.parse_us_quotes({"quotes": {
        "AAPL": {"bp": 229.9, "ap": 230.1, "t": "2026-12-09T15:00:00Z", "bs": 1, "as": 2},
        "MSFT": {"bp": 0, "ap": 410.0, "t": "2026-12-09T15:00:00Z"},          # one-sided: dropped
        "NVDA": {"bp": 140.2, "ap": 140.1, "t": "2026-12-09T15:00:00Z"}}})     # crossed: dropped
    assert qs == [{"market": "US", "symbol": "AAPL", "bid": 229.9, "ask": 230.1, "quoted_at": "2026-12-09T15:00:00Z"}]
    monkeypatch.delenv("CRI_ALPACA_STOCK_FEED", raising=False)
    assert ingestion.us_stock_feed() == "iex"
    monkeypatch.setenv("CRI_ALPACA_STOCK_FEED", "SIP")
    assert ingestion.us_stock_feed() == "sip"
    monkeypatch.setenv("CRI_ALPACA_STOCK_FEED", "other")
    assert ingestion.us_stock_feed() == "iex"
