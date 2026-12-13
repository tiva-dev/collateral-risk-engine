"""Crypto collateral (6 Dec 2026): USD pairs, every-day trading, no price limit, T+0 settlement."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.core.enums import AssetType


def _write_crypto_dataset(out: Path, n_sym: int = 2, start: date = date(2023, 1, 1),
                          end: date = date(2026, 11, 25), seed: int = 11) -> Path:
    from app.learning.datasets import BAR_FIELDS, _gz_csv, _sha256
    rng = np.random.default_rng(seed)
    rows = []
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]     # every calendar day
    for k, sym in enumerate(("BTC", "ETH", "SOL")[:n_sym]):
        p = 30000.0 / (k + 1)
        for d in days:
            o = p
            p *= float(np.exp(rng.standard_t(4) * 0.03 / np.sqrt(2)))
            rows.append([sym, d.isoformat(), o, max(o, p) * 1.01, min(o, p) * 0.99, p, "", 500.0 * (k + 1), "",
                         "USD", "traded", 1, 1, 1.0])
    out.mkdir(parents=True, exist_ok=True)
    _gz_csv(out / "bars.csv.gz", BAR_FIELDS, rows)
    _gz_csv(out / "fx.csv.gz", ["from", "to", "date", "rate"], [])
    files = [{"name": n, "sha256": _sha256(out / n), "bytes": (out / n).stat().st_size}
             for n in ("bars.csv.gz", "fx.csv.gz")]
    meta = {"dataset_id": "crypto-" + hashlib.sha256(files[0]["sha256"].encode()).hexdigest()[:8],
            "market": "CRYPTO", "tier": "examined", "boundary": "2026-11-25", "first_date": start.isoformat(),
            "last_date": end.isoformat(), "rows": len(rows), "files": files}
    (out / "DATASET.json").write_text(json.dumps(meta))
    return out


def test_crypto_market_rules_are_an_rc2_extension_and_rc1_is_unchanged() -> None:
    from app.markets import profiles as rc1
    from app.markets.rc2_profiles import CRYPTO, profile_for_exchange, sessions_per_year
    from app.rc2.settlement import settlement_days
    from app.rc2.v3.market import calendar_for
    assert "CRYPTO" not in rc1.PROFILES and rc1.profile_for_exchange("CRYPTO") is None
    p = profile_for_exchange("crypto")
    assert p is CRYPTO and p.currency == "USD" and p.daily_price_limit is None and p.settlement_days == 0
    assert profile_for_exchange("NYSE").code == "US" and profile_for_exchange("NGX").code == "NGX"
    assert sessions_per_year("CRYPTO") == 365 and sessions_per_year("US") == 252
    assert settlement_days("CRYPTO", date(2026, 12, 6)) == 0
    sat = date(2026, 12, 5)
    assert sat in calendar_for("CRYPTO", sat, sat + timedelta(days=6)).sessions(sat, sat + timedelta(days=6))
    assert len(calendar_for("CRYPTO", sat, sat).sessions(date(2026, 1, 1), date(2026, 12, 31))) == 365
    assert sat not in calendar_for("US", sat, sat).sessions(sat, sat)


def test_alpaca_crypto_bars_parse_and_the_dataset_is_cut_at_the_boundary(tmp_path: Path, monkeypatch: Any) -> None:
    from app.historical_data import alpaca_crypto as AC
    from app.learning import datasets as DS
    raw = [{"t": f"2026-11-{d:02d}T00:00:00Z", "o": 100 + d, "h": 102 + d, "l": 99 + d, "c": 101 + d, "v": 3.5,
            "n": 10, "vw": 100.5} for d in range(20, 30)]
    bars = AC.parse("btc", raw)
    assert len(bars) == 10 and bars[0].instrument_identity.asset_type == AssetType.CRYPTO
    assert bars[0].instrument_identity.stable_key == "CRYPTO:BTC:USD:CRYPTO" and bars[0].currency == "USD"
    from app.historical_data.models import HistoricalSeries

    def fake_fetch(symbols: Any, start: date, end: date, provider: Any = None) -> dict[str, Any]:
        return {s: HistoricalSeries(s, AC.parse(s, raw) if s == "BTC" else [], "alpaca_crypto", None, start, end)
                for s in symbols}
    monkeypatch.setattr(AC, "fetch_daily", fake_fetch)
    meta = DS.build_crypto_dataset(tmp_path / "ds", symbols=("BTC", "NOPE"), source="alpaca", coinbase_extra=())
    assert meta["market"] == "CRYPTO" and meta["last_date"] == "2026-11-25"
    assert meta["rows_removed_after_boundary"] == 4 and meta["excluded_other_market_symbols"] == ["NOPE"]
    ds = DS.load_research_dataset(tmp_path / "ds")
    assert list(ds.bars) == ["BTC"] and len(ds.bars["BTC"]) == 6


def test_crypto_scope_is_usd_only() -> None:
    from app.product import scope
    assert scope.check("CRYPTO", [{"symbol": "BTC"}], {"BTC": 1e6}, {"currency": "USD"}) == []
    bad = scope.check("CRYPTO", [{"symbol": "BTC"}], {"BTC": 1e6}, {"currency": "NGN"})
    assert any("cross-currency" in r for r in bad)
    assert scope.describe()["markets"]["CRYPTO"] == {"currency": "USD", "asset_types": ["crypto"]}


@pytest.fixture(scope="module")
def crypto_model(tmp_path_factory: Any) -> Any:
    import app.lab.data as labdata
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as E
    from app.rc2.v3.config import CENTRAL_METHOD, with_method
    d = tmp_path_factory.mktemp("cry")
    _write_crypto_dataset(d / "CRYPTO")
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        pos = labdata.build_position("CRYPTO", [{"symbol": "BTC", "market_value": 2e5},
                                                {"symbol": "ETH", "market_value": 1e5}], date(2026, 11, 25))
        return pos, E.build(pos, ContractTerms(annual_rate=0.10, tenor_days=30, margin_call_grace_sessions=5),
                            LenderPolicy(), paths=50, cfg=with_method(E.rc_config(n_paths=50), **CENTRAL_METHOD),
                            process={"carry_fraction": 0.25}, build_surfaces=False)
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()


def test_time_to_cash_runs_on_crypto_with_calendar_day_sessions(crypto_model: Any) -> None:
    from app.rc2.v3 import ttc as T
    pos, m = crypto_model
    assert all(h.asset_type == AssetType.CRYPTO and h.currency == "USD" for h in pos.holdings)
    p = T.prepare(m)
    assert p.spy == 365 and p.tenor_sessions == 30 and p.settle <= 1     # contract default T+1; market T+0
    assert all(h.limit is None for h in p.holdings)
    t = T.assess(m)
    assert 0 < t["starting_ltv"] < t["call_ltv"] < 1 and t["independent_rerun"]["confirmed"]
    h = t["holdings"][0]
    assert h["annual_volatility_now"] == pytest.approx(h["daily_volatility_now"] * 365 ** 0.5)


def test_the_institutional_crypto_ceiling_is_the_lenders_setting() -> None:
    from app.lab.service import parse_policy
    from app.rc2.assess import LenderPolicy
    assert LenderPolicy().to_policy().base_ltv[AssetType.CRYPTO] == 0.20
    lp = parse_policy({"crypto_ltv": 0.5})
    assert lp.crypto_ltv == 0.5 and lp.to_policy().base_ltv[AssetType.CRYPTO] == 0.5


def test_alpha_vantage_crypto_bars_carry_the_markets_volume(tmp_path: Path, monkeypatch: Any) -> None:
    from app.historical_data import av_crypto as AV
    from app.learning import datasets as DS
    ts = {f"2026-11-{d:02d}": {"1. open": str(100 + d), "2. high": str(103 + d), "3. low": str(98 + d),
                               "4. close": str(101 + d), "5. volume": "97687.8"} for d in range(20, 30)}
    payload = {"Meta Data": {"5. Market Name": "United States Dollar"}, AV.SERIES_KEY: ts}
    bars = AV.parse("eth", payload, date(2026, 11, 21), date(2026, 12, 6))
    assert len(bars) == 9 and bars[0].volume == pytest.approx(97687.8) and bars[0].currency == "USD"
    assert bars[0].instrument_identity.stable_key == "CRYPTO:ETH:USD:CRYPTO"
    monkeypatch.setattr(AV, "_get", lambda s: payload if s == "ETH" else {"Information": "rate limited"})
    monkeypatch.setattr(AV, "SPACING_SECONDS", 0.0)
    meta = DS.build_crypto_dataset(tmp_path / "av", symbols=("ETH", "BTC"), coinbase_extra=())
    assert meta["excluded_other_market_symbols"] == ["BTC"] and "Alpha Vantage" in meta["source"]["provider"]
    assert meta["rows"] == 6 and meta["source"]["warnings"]["BTC"]


def test_crypto_ingestion_uses_daily_market_bars_and_the_live_price(monkeypatch: Any) -> None:
    """Daily bars come from Coinbase Exchange's public candles (9 Dec 2026; identical to the
    Alpha Vantage series they replace) at most once a day; the live price is Alpaca's trade."""
    from datetime import UTC, datetime

    from app.historical_data import alpaca_crypto as AC
    from app.historical_data import crypto_venues as CV
    from app.platform import ingestion
    candles = [[int(datetime(2026, 9, 1, tzinfo=UTC).timestamp()) + 86400 * k, 99, 102, 100, 100 + k % 3, 5000]
               for k in range(90)]
    calls: list[str] = []

    def fake_get(venue: str, url: str) -> Any:
        calls.append(url)
        return list(reversed(candles)) if "candles" in url else []
    monkeypatch.setattr(CV, "_get", fake_get)
    monkeypatch.setattr(AC, "latest_trades", lambda syms: {"ETH": (123.0, datetime(2026, 12, 6, 12, tzinfo=UTC))})
    ident = AC.identity("ETH")
    bars: dict[str, Any] = {}
    q, err = ingestion.fetch_quotes([ident], today=date(2026, 12, 6), bars_out=bars)
    assert not err and q[ident.stable_key].local_price == 123.0 and q[ident.stable_key].average_daily_volume == 5000
    assert len(bars[ident.stable_key]) == 90 and q[ident.stable_key].provider_name == "coinbase_exchange"
    calls.clear()
    bars2: dict[str, Any] = {}
    q2, _ = ingestion.fetch_quotes([ident], today=date(2026, 12, 6), bars_out=bars2, crypto_daily=False,
                                   stored={ident.stable_key: bars[ident.stable_key]})
    assert not calls and ident.stable_key in q2 and not bars2      # no daily request between daily fetches


def test_live_quotes_are_stored_checked_for_freshness_and_rejected_when_inconsistent(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from app.platform.db import Database
    from app.platform.schema import migrate
    from app.product import marketfeed as MF
    db = Database(f"sqlite:///{tmp_path / 'q.sqlite3'}")
    migrate(db)
    good = {"market": "CRYPTO", "symbol": "btc", "quoted_at": "2026-12-07T10:00:00+00:00", "bid": 99.9, "ask": 100.1}
    with db.transaction("*") as conn:
        out = MF.ingest_quotes(conn, [good, good | {"bid": 101.0},
                                      good | {"quoted_at": "2026-12-07T10:00:00"}], "alpaca", "ops")
        assert out["added"] == 1 and len(out["rejected"]) == 2
        assert MF.ingest_quotes(conn, [good], "alpaca", "ops")["duplicates"] == 1
        q = MF.latest_quote(conn, "CRYPTO", "BTC", now=datetime(2026, 12, 7, 10, 2, tzinfo=UTC))
        assert q is not None and q["mid"] == pytest.approx(100.0) and q["spread"] == pytest.approx(0.002)
        assert MF.latest_quote(conn, "CRYPTO", "BTC", now=datetime(2026, 12, 7, 10, 10, tzinfo=UTC)) is None  # stale
    db.close()


def test_the_engine_sells_at_the_live_bid_with_the_quoted_spread(tmp_path: Path) -> None:
    import app.lab.data as labdata
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as E
    from app.rc2.v3.config import CENTRAL_METHOD, with_method
    _write_crypto_dataset(tmp_path / "CRYPTO")
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(tmp_path)
    labdata._CACHE.clear()
    try:
        legs = [{"symbol": "BTC", "quantity": 2.0}]
        last = labdata.build_position("CRYPTO", legs, None).prices["BTC"]
        q = {"BTC": {"bid": last * 1.049, "ask": last * 1.051, "quoted_at": "2026-11-26T09:00:00+00:00",
                     "source": "alpaca"}}
        pos = labdata.build_position("CRYPTO", legs, None, quotes=q)
        assert pos.prices["BTC"] == pytest.approx(last * 1.05) and pos.data_notes["live_quotes"]["BTC"]["bid"]
        cfg = with_method(E.rc_config(n_paths=50), **CENTRAL_METHOD)
        m = E.build(pos, ContractTerms(tenor_days=30), LenderPolicy(), paths=50, cfg=cfg, build_surfaces=False)
        assert m.ins[0].price == pytest.approx(last * 1.049) and m.ins[0].spread == pytest.approx(0.002 / 1.05, rel=1e-3)
        ev = m.evidence["BTC"]["return_model"]
        assert ev["spread_source"].startswith("live quote alpaca")
        stale = labdata.build_position("CRYPTO", legs, None, quotes={"BTC": {**q["BTC"], "quoted_at": "2026-01-01T00:00Z"}})
        assert stale.prices["BTC"] == pytest.approx(last) and not stale.quotes
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()


def test_crypto_uses_its_calibrated_bad_case(crypto_model: Any) -> None:
    from app.rc2.v3 import ttc as T
    _, m = crypto_model
    p = T.prepare(m)
    assert p.sampling == "feedback" and p.tail_level == 0.003
    assert T._level(p, 0.01) == 0.003 and T._level(p, 0.10) == 0.10
    assert T.assess(m)["bad_case_basis"]["simulated_level_for_1_in_100"] == 0.003
    q = T.prepare(m, sampling="iid")
    assert q.tail_level is None and T.decide(q)["starting_ltv"] > T.decide(p)["starting_ltv"]


def test_stablecoins_come_from_the_venue_that_quotes_them(monkeypatch) -> None:
    """10 Dec 2026: Coinbase quotes only USDT against USD; USDC and USDG come from Bitstamp, OUSD
    from Kraken."""
    from datetime import date

    from app.historical_data import crypto_venues as CV
    seen: list[str] = []

    def fake_get(venue: str, url: str) -> object:
        seen.append(venue)
        if venue == "bitstamp":
            return {"data": {"ohlc": [{"timestamp": "1764547200", "open": "1", "high": "1.001", "low": "0.999",
                                       "close": "1", "volume": "5000"}]}}
        if venue == "kraken":
            return {"OUSDUSD": [[1764547200, "1", "1.001", "0.999", "1", "1", "7000", 3]], "last": 0}
        return [[1764547200, 0.999, 1.001, 1, 1, 9000]]
    monkeypatch.setattr(CV, "_get", fake_get)
    out = CV.fetch_daily(("USDT", "USDC", "USDG", "OUSD"), date(2025, 11, 1), date(2025, 12, 31))
    assert {k: v.provider_name for k, v in out.items()} == {"USDT": "coinbase_exchange", "USDC": "bitstamp",
                                                            "USDG": "bitstamp", "OUSD": "kraken"}
    assert all(len(v.bars) == 1 and v.bars[0].close == 1.0 for v in out.values())
    assert set(CV.STABLECOINS) == {"USDT", "USDC", "USDG", "OUSD"}


def test_us_and_ngx_use_their_calibrated_bad_case() -> None:
    """13 Dec 2026 (founder approved): US and NGX take the most cautious calendar year's level, with
    volatility feedback, like crypto."""
    from app.rc2.v3 import ttc as T
    assert T.TAIL_CALIBRATION["US"] == {**T.TAIL_CALIBRATION["US"], "sampling": "feedback", "level": 0.0055}
    assert T.TAIL_CALIBRATION["NGX"] == {**T.TAIL_CALIBRATION["NGX"], "sampling": "feedback", "level": 0.0052}
    p = T.Prepared.__new__(T.Prepared)
    object.__setattr__(p, "tail_level", T.TAIL_CALIBRATION["US"]["level"])
    assert T._level(p, 0.01) == 0.0055 and T._level(p, 0.05) == 0.05
