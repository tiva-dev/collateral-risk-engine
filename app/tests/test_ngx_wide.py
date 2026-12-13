"""Every NGX-listed company in Lombard's NGX dataset (10 Dec 2026)."""

from __future__ import annotations

import gzip
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from app.historical_data.models import HistoricalBar, HistoricalSeries
from app.learning import datasets as DS
from app.tests.test_intelligence import write_dataset


class FakeNGN:
    def __init__(self) -> None:
        self.quota_metadata: dict = {}

    def fetch_company_list(self, force_refresh: bool = False) -> list[dict]:
        return [{"symbol": "S0"}, {"symbol": "NEWCO"}, {"symbol": "EMPTY"}]

    def fetch_equity_history(self, sym: str, start: date, end: date, force_refresh: bool = False) -> HistoricalSeries:
        bars = [] if sym == "EMPTY" else [
            HistoricalBar(sym, date(2025, 1, 1) + timedelta(days=i), 10.0, 10.5, 9.5, 10.0 + i * 0.01,
                          10.0 + i * 0.01, 5000.0, currency="NGN", trade_status="traded")
            for i in range(800)]
        return HistoricalSeries(sym, bars, "ngnmarket", datetime.now(UTC), start, end)


def test_extension_keeps_existing_rows_and_adds_listed_companies(tmp_path: Path, monkeypatch) -> None:
    old = tmp_path / "old"
    write_dataset(old, market="NGX", n_sym=2, start=date(2024, 1, 2), seed=3)
    import app.historical_data.ngnmarket as NM
    monkeypatch.setattr(NM, "NGNMarketHistoricalProvider", FakeNGN)
    meta = DS.extend_ngx_dataset(old, tmp_path / "new", boundary=date(2026, 11, 25), pace=0.0)
    with gzip.open(old / "bars.csv.gz", "rt") as f:
        old_lines = f.read().splitlines()
    with gzip.open(tmp_path / "new" / "bars.csv.gz", "rt") as f:
        new_lines = f.read().splitlines()
    assert new_lines[:len(old_lines)] == old_lines                      # existing rows unchanged
    assert (tmp_path / "new" / "fx.csv.gz").read_bytes() == (old / "fx.csv.gz").read_bytes()
    assert list(meta["extends"]["added"]) == ["NEWCO"] and "EMPTY" in meta["extends"]["not_added"]
    assert meta["extends"]["added"]["NEWCO"]["last"] <= "2026-11-25"     # cut at the boundary
    ds = DS.load_research_dataset(tmp_path / "new")
    assert set(ds.bars) == {"S0", "S1", "NEWCO"}


def test_tokenized_stocks_extend_the_crypto_dataset(tmp_path: Path, monkeypatch) -> None:
    import io
    import json as _json
    import urllib.request

    from app.tests.test_crypto_market import _write_crypto_dataset
    old = tmp_path / "old"
    _write_crypto_dataset(old)

    class R(io.BytesIO):
        def __enter__(self):  # type: ignore[no-untyped-def]
            return self

        def __exit__(self, *a):  # type: ignore[no-untyped-def]
            return False

    def fake(url, timeout=60):  # type: ignore[no-untyped-def]
        if "AssetPairs" in url:
            res = {"TSLAxUSD": {"wsname": "TSLAx/USD"}, "TSLASPVUSD": {"wsname": "TSLASPV/USD"}, "OLDxUSD": {"wsname": "OLDx/USD"}}
        elif "TSLAxUSD" in url:
            t0 = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
            res = {"TSLAxUSD": [[t0 + i * 86400, "300", "310", "295", str(300 + i), "301", "1000", 10] for i in range(400)],
                   "last": 0}
        else:
            res = {"OLDxUSD": [], "last": 0}
        return R(_json.dumps({"error": [], "result": res}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    meta = DS.extend_crypto_tokenized(old, tmp_path / "new", boundary=date(2026, 11, 25), pace=0.0)
    with gzip.open(old / "bars.csv.gz", "rt") as f:
        before = f.read().splitlines()
    with gzip.open(tmp_path / "new" / "bars.csv.gz", "rt") as f:
        after = f.read().splitlines()
    assert after[:len(before)] == before                                  # coins unchanged
    assert list(meta["extends"]["added"]) == ["TSLAX"] and "OLDX" in meta["extends"]["not_added"]
    assert meta["extends"]["added"]["TSLAX"]["last"] == "2026-11-25"       # cut at the boundary
    ds = DS.load_research_dataset(tmp_path / "new")
    assert ds.bars["TSLAX"][-1]["value_traded"] == 301_000.0               # the token's own volume
