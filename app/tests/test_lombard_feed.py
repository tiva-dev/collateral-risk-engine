"""Lombard's price store (10 Dec 2026): provider bars and NGNMarket's stream as store records."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

from app.platform import ingestion as I


def test_feed_universe_matches_the_research_universes() -> None:
    from research.methodology_lab.real_data import NGX, US
    assert set(I.FEED_UNIVERSE["NGX"]) == set(NGX) and set(I.FEED_UNIVERSE["US"]) == set(US)


def _b(d: date, close: float, vol: float | None, hi: float | None = None, lo: float | None = None,
       ts: str = "traded") -> SimpleNamespace:
    return SimpleNamespace(timestamp=d, open=close, high=hi if hi is not None else close * 1.01,
                           low=lo if lo is not None else close * 0.99, close=close, adjusted_close=None,
                           volume=vol, trade_status=ts)


def test_feed_records() -> None:
    now = datetime(2026, 12, 10, 12, tzinfo=UTC)
    bars = [_b(date(2026, 11, 1), 10, 5), _b(date(2026, 12, 8), 10, 0), _b(date(2026, 12, 9), 11, None),
            _b(date(2026, 12, 10), 12, 7, hi=11, lo=13), _b(date(2026, 12, 11), 13, 1)]
    r = I.feed_records("NGX", "gtco", bars, date(2026, 11, 18), now)
    assert [x["bar_date"] for x in r] == ["2026-12-08", "2026-12-09", "2026-12-10"]       # window, no future
    assert r[0]["volume_status"] == "no_trade" and r[0]["volume"] == 0.0                   # NGX zero volume
    assert r[1]["volume_status"] == "not_reported" and r[1]["volume"] is None
    assert r[2]["high"] is None and r[2]["low"] is None and r[2]["symbol"] == "GTCO"      # inconsistent range dropped
    assert r[2]["observed_at"] == now.isoformat()                                          # never after now
    from app.product.marketfeed import validate
    for x in r:
        validate(x)


def test_ngx_stream_snapshot_becomes_todays_bars() -> None:
    now = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)            # 12:00 in Lagos
    msg = json.dumps({"type": "snapshot", "prices": [
        {"symbol": "GTCO", "price": 81.5, "open": 80.0, "day_high": 82.0, "day_low": 79.5, "volume": 1_200_000,
         "last_updated": "2026-12-10T10:40:00Z"},
        {"symbol": "UBA", "price": 30.0, "open": 30.0, "day_high": None, "day_low": None, "volume": 0,
         "last_updated": "2026-12-10T10:40:00Z"},                                    # not traded yet today
        {"symbol": "MTNN", "price": 250.0, "day_high": 251.0, "day_low": 249.0, "volume": 10,
         "last_updated": "2026-12-09T13:30:00Z"}]})                                   # yesterday's
    r = I.parse_ngx_stream(msg, now)
    assert len(r) == 1 and r[0]["symbol"] == "GTCO" and r[0]["bar_date"] == "2026-12-10"
    assert r[0]["close"] == 81.5 and r[0]["high"] == 82.0 and r[0]["low"] == 79.5 and r[0]["volume"] == 1_200_000.0
    from app.product.marketfeed import validate
    validate(r[0])
    try:
        I.parse_ngx_stream(json.dumps({"error": {"code": "SYMBOL_LIMIT_REACHED"}}), now)
        raise AssertionError("an error message is not a snapshot")
    except ValueError:
        pass


def test_ngx_stream_runs_only_during_the_session() -> None:
    sat = datetime(2026, 12, 12, 11, tzinfo=UTC)
    evening = datetime(2026, 12, 10, 18, tzinfo=UTC)
    assert I.feed_ngx_intraday(None, sat)["skipped"] and I.feed_ngx_intraday(None, evening)["skipped"]  # type: ignore[arg-type]


def test_ngx_company_list_becomes_todays_bars_for_every_listed_company() -> None:
    now = datetime(2026, 12, 10, 13, 5, tzinfo=UTC)
    comps = [{"symbol": "aradel", "price": 520.0, "day_high": 525.0, "day_low": 510.0, "volume": 120000,
              "last_updated": "2026-12-10T12:40:00Z", "name": "Aradel"},
             {"symbol": "NOTRADE", "price": 3.1, "day_high": None, "day_low": None, "volume": 0,
              "last_updated": "2026-12-10T12:40:00Z"},
             {"symbol": "OLD", "price": 4.0, "day_high": 4.1, "day_low": 3.9, "volume": 10,
              "last_updated": "2026-12-09T13:30:00Z"}]
    out = I.parse_ngx_list(comps, now)
    assert [r["symbol"] for r in out] == ["ARADEL"]           # traded today only
    assert out[0]["close"] == 520.0 and out[0]["bar_date"] == "2026-12-10"


def test_ngx_list_windows_keep_the_quota_small() -> None:
    day = date(2026, 12, 10)
    runs = [datetime(day.year, day.month, day.day, h, m, tzinfo=UTC) for h in range(9, 23) for m in (0, 15, 30, 45)]
    due = [r for r in runs if I.ngx_list_due(r)]
    assert len(due) == 12                                       # 10 in the session, 2 after the close
    assert not I.ngx_list_due(datetime(2026, 12, 12, 10, 0, tzinfo=UTC))   # Saturday


def test_every_us_stock_is_priced_once_after_the_close(monkeypatch) -> None:
    from app.lab import data as labdata
    from app.learning import datasets as DS
    assert not I.us_all_due(datetime(2026, 12, 10, 20, 45, tzinfo=UTC))
    assert I.us_all_due(datetime(2026, 12, 10, 21, 15, tzinfo=UTC))
    assert not I.us_all_due(datetime(2026, 12, 12, 21, 15, tzinfo=UTC))      # Saturday
    monkeypatch.setattr(labdata, "dataset", lambda m: {"bars": {"AAPL": [], "NEWX": [], "FUNDY": []}, "meta": {}})
    monkeypatch.setattr(I, "feed_symbols", lambda db, m: ["AAPL"])
    monkeypatch.setattr(I, "feed_last_dates", lambda db, m, src=None: {})
    asked = []

    def bars(symbols, start, end, adjustment, pace=0.35):  # type: ignore[no-untyped-def]
        asked.append(list(symbols))
        return {s: [{"t": "2026-12-10T05:00:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10}] for s in symbols}
    monkeypatch.setattr(DS, "alpaca_daily_bars", bars)
    pushed = {}
    monkeypatch.setattr(I, "push_feed", lambda db, recs, src: pushed.update(recs=recs, src=src) or {"inserted": len(recs)})
    out = I.feed_us_all(None, datetime(2026, 12, 10, 21, 20, tzinfo=UTC))   # type: ignore[arg-type]
    assert asked == [["FUNDY", "NEWX"]] and out["instruments"] == 2       # AAPL is priced every run already
    assert pushed["src"] == "alpaca_sip_all" and {r["symbol"] for r in pushed["recs"]} == {"FUNDY", "NEWX"}
