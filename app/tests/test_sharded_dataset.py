"""Sharded datasets: one file per instrument, read only when used (10 Dec 2026)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from app.learning import datasets as DS


def _rows(sym: str, n: int, start: date = date(2024, 1, 2)) -> list[list]:
    out = []
    for i in range(n):
        d = start + timedelta(days=i)
        px = 10.0 + i * 0.1
        out.append([sym, d.isoformat(), px, px * 1.01, px * 0.99, px, px, 1000.0 + i, "", "USD", "traded", 1, 1, 1.0])
    return out


def _build(out: Path) -> dict:
    w = DS.ShardedWriter("US", out)
    w.add("AAA", _rows("AAA", 30), asset_type="listed_equity")
    w.add("BRK/B", _rows("BRK/B", 20), asset_type="listed_equity")
    w.add("ETFX", _rows("ETFX", 25, date(2024, 1, 10)), asset_type="etf")
    return w.finish([], {"source": {"provider": "test"}}, date(2026, 11, 25))


def test_sharded_dataset_reads_an_instrument_only_when_used(tmp_path: Path) -> None:
    meta = _build(tmp_path / "ds")
    again = _build(tmp_path / "ds2")
    assert meta["dataset_id"] == again["dataset_id"]               # content-addressed, reproducible
    ds = DS.load_research_dataset(tmp_path / "ds")
    bars = ds.bars
    assert isinstance(bars, DS.ShardedBars) and len(bars) == 3 and "BRK/B" in bars
    assert bars._cache == {}                                         # nothing read yet
    rows = bars["AAA"]
    assert len(rows) == 30 and rows[0]["date"] == date(2024, 1, 2) and rows[-1]["close"] == pytest.approx(12.9)
    assert list(bars._cache) == ["AAA"]
    assert DS.sharded_sessions(tmp_path / "ds")[0] == date(2024, 1, 2)
    with pytest.raises(KeyError):
        bars["NOPE"]


def test_a_tampered_or_missing_shard_is_refused_or_fetched(tmp_path: Path) -> None:
    _build(tmp_path / "ds")
    src = (tmp_path / "ds" / DS.shard_name("AAA")).read_bytes()
    (tmp_path / "ds" / DS.shard_name("AAA")).write_bytes(b"tampered")
    ds = DS.load_research_dataset(tmp_path / "ds")
    with pytest.raises(DS.DatasetError):
        ds.bars["AAA"]
    fetched = []

    def fetch(name: str, dest: Path) -> None:
        fetched.append(name)
        dest.write_bytes(src)
    ds.bars.fetch = fetch
    assert len(ds.bars["AAA"]) == 30 and fetched == [DS.shard_name("AAA")]


def test_lab_reads_a_sharded_market(tmp_path: Path, monkeypatch) -> None:
    from app.lab import data as D
    _build(tmp_path / "US")
    monkeypatch.setenv("CRI_LAB_DATASET_DIR", str(tmp_path))
    monkeypatch.setattr(D, "_CACHE", {})
    assert D.window_of("US") == (date(2024, 1, 2), date(2024, 2, 3))
    assert D.sessions_of("US")[-1] == date(2024, 2, 3)
    ins = {i["symbol"]: i for i in D.instruments("US")}
    assert ins["ETFX"]["asset_type"] == "etf" and ins["AAA"]["sessions"] == 30
    assert D.dataset("US")["bars"]._cache == {}                      # the index alone, no rows read


def test_every_us_stock_build_keeps_existing_instruments_and_adds_listed_ones(tmp_path: Path, monkeypatch) -> None:
    from app.tests.test_intelligence import write_dataset
    old = tmp_path / "old"
    write_dataset(old, market="US", n_sym=2, start=date(2024, 1, 2), seed=5)
    monkeypatch.setattr(DS, "us_listed_assets", lambda: [{"symbol": "S0", "exchange": "NYSE"},
                                                         {"symbol": "NEWX", "exchange": "NASDAQ", "name": "New X Inc"},
                                                         {"symbol": "FUNDY", "exchange": "ARCA", "name": "Fundy ETF"},
                                                         {"symbol": "GONE", "exchange": "NYSE"}])

    def bars(symbols, start, end, adjustment, pace=0.0):  # type: ignore[no-untyped-def]
        k = 0.5 if adjustment == "all" else 1.0
        return {s: [{"t": f"{(date(2025, 1, 2) + timedelta(days=i)).isoformat()}T05:00:00Z", "o": 10, "h": 11, "l": 9,
                     "c": 10 + i * k, "v": 100 + i} for i in range(40)] for s in symbols if s != "GONE"}
    monkeypatch.setattr(DS, "alpaca_daily_bars", bars)
    meta = DS.build_us_all(old, tmp_path / "new", boundary=date(2026, 11, 25))
    ds = DS.load_research_dataset(tmp_path / "new")
    base = DS.load_research_dataset(old)
    assert set(ds.bars) == {"S0", "S1", "NEWX", "FUNDY"}
    assert ds.bars["S1"] == base.bars["S1"]                         # existing instruments unchanged
    assert set(meta["extends"]["added"]) == {"NEWX", "FUNDY"} and meta["extends"]["not_added"] == ["GONE"]
    assert ds.bars["NEWX"][-1]["close"] == 49.0 and ds.bars["NEWX"][-1]["adj_close"] == 29.5
    assert ds.bars.index["FUNDY"]["asset_type"] == "etf" and ds.bars.index["NEWX"]["asset_type"] == "listed_equity"
