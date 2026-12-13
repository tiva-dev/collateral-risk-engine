"""Multi-market collateral, step 1 (9 Dec 2026): US equities and crypto in one USD loan. Crypto is
aggregated onto the exchange's sessions; the engine, eligibility and time-to-cash use that grid."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.tests.test_intelligence import BAR_FIELDS, _gz_csv, _sha256, write_dataset


def _crypto_dataset(out: Path, syms: tuple[str, ...] = ("CBTC", "CETH"), start: date = date(2022, 1, 1),
                    end: date = date(2026, 11, 25), seed: int = 5) -> Path:
    rng = np.random.default_rng(seed)
    rows = []
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    for k, s in enumerate(syms):
        p = 1000.0 * (k + 1)
        for d in days:
            o = p
            p *= float(np.exp(rng.standard_t(4) * 0.03 / np.sqrt(2)))
            rows.append([s, d.isoformat(), o, max(o, p) * 1.01, min(o, p) * 0.99, p, p, 5e4 * (k + 1), "", "USD",
                         "traded", 1, 1, 1.0])
    out.mkdir(parents=True, exist_ok=True)
    _gz_csv(out / "bars.csv.gz", BAR_FIELDS, rows)
    _gz_csv(out / "fx.csv.gz", ["from", "to", "date", "rate"], [])
    files = [{"name": n, "sha256": _sha256(out / n), "bytes": (out / n).stat().st_size}
             for n in ("bars.csv.gz", "fx.csv.gz")]
    meta = {"dataset_id": "crypto-" + hashlib.sha256(files[0]["sha256"].encode()).hexdigest()[:8], "market": "CRYPTO",
            "tier": "examined", "boundary": "2026-11-25", "first_date": start.isoformat(), "last_date": end.isoformat(),
            "rows": len(rows), "files": files}
    (out / "DATASET.json").write_text(json.dumps(meta))
    return out


@pytest.fixture(scope="module")
def datasets() -> Any:
    import app.lab.data as labdata
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "US", market="US", n_sym=2, start=date(2022, 1, 3), seed=3)
    write_dataset(d / "NGX", market="NGX", n_sym=2, start=date(2022, 1, 3), seed=7)
    _crypto_dataset(d / "CRYPTO")
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    yield d
    if old is None:
        os.environ.pop("CRI_LAB_DATASET_DIR", None)
    else:
        os.environ["CRI_LAB_DATASET_DIR"] = old
    labdata._CACHE.clear()


def test_aggregation_onto_exchange_sessions() -> None:
    from app.lab.data import aggregate_to_grid
    fri, sat, sun, mon = date(2026, 11, 20), date(2026, 11, 21), date(2026, 11, 22), date(2026, 11, 23)
    rows = [{"date": d, "open": o, "high": h, "low": lo, "close": c, "adj_close": c, "volume": v,
             "volume_reported": True} for d, o, h, lo, c, v in
            [(fri, 10, 11, 9, 10, 1), (sat, 10, 12, 8, 9, 2), (sun, 9, 10, 7, 8, 3), (mon, 8, 13, 8, 12, 4)]]
    g = aggregate_to_grid(rows, [fri, mon])
    assert [r["date"] for r in g] == [fri, mon]
    m = g[1]
    assert (m["open"], m["high"], m["low"], m["close"], m["volume"], m["aggregated_days"]) == (10, 13, 7, 12, 9.0, 3)


def test_us_and_crypto_in_one_loan(datasets: Path) -> None:
    import app.lab.service as lab
    from app.lab.data import build_position
    pos = build_position("US+CRYPTO", [{"symbol": "S0", "market_value": 1e6},
                                       {"symbol": "CBTC", "market_value": 1e6}], date(2026, 11, 23))
    assert pos.grid_market == "US" and pos.currency == "USD"
    assert {h.exchange for h in pos.holdings} == {"NYSE", "CRYPTO"}
    c_bars = next(v for k, v in pos.bars.items() if "CBTC" in k)
    assert all(b["bar_date"].weekday() < 5 for b in c_bars)          # on exchange sessions only
    mon = next(b for b in c_bars if b["bar_date"] == date(2026, 11, 23))
    assert mon["volume"] == pytest.approx(3 * 5e4)                     # Saturday, Sunday and Monday
    req = {"market": "US+CRYPTO", "positions": [{"symbol": "S0", "market_value": 1e6},
                                                 {"symbol": "CBTC", "market_value": 1e6}],
           "as_of": "2026-11-23", "contract": {"tenor_days": 30}, "n_paths": 200}
    dec = lab.ttc_decision(req)
    assert dec.get("approved_amount", 0) > 0, dec
    assert dec["qualification"] == "qualified"
    alone = [lab.ttc_decision({**req, "market": m, "positions": [x]}) for m, x in
             (("US", {"symbol": "S0", "market_value": 1e6}), ("CRYPTO", {"symbol": "CBTC", "market_value": 1e6}))]
    ltv = dec["approved_amount"] / 2e6
    lo, hi = sorted(a["approved_amount"] / 1e6 for a in alone)
    assert lo - 0.05 <= ltv <= hi + 0.05, (ltv, lo, hi)
    mon_ = lab.v3_monitor({**req, "debt": 0.5 * dec["approved_amount"], "remaining_days": 30, "open_call": False,
                           "call_age_sessions": 0, "conditional": False})
    assert int(mon_.get("stage", -1)) == 0
    # A weekend: crypto is valued at its live quote on the latest session's history.
    qty = [{"symbol": h.asset_id, "quantity": h.quantity} for h in pos.holdings]
    base = {**req, "positions": qty, "as_of": "2026-11-22", "debt": 0.9 * dec["approved_amount"], "remaining_days": 30,
            "open_call": False, "call_age_sessions": 0, "conditional": False}
    calm = lab.v3_monitor(base)
    wk = lab.v3_monitor({**base, "quotes": {"CBTC": {"bid": 1.0, "ask": 1.02, "quoted_at": "2026-11-22T12:00:00+00:00",
                                                     "source": "test"}}})
    assert wk["current_ltv"] > 1.9 * calm["current_ltv"] and int(wk["stage"]) >= int(calm["stage"])
    with pytest.raises(Exception, match="not part of|NGX"):
        build_position("US+CRYPTO", [{"symbol": "S0", "market": "NGX", "quantity": 1}], date(2026, 11, 23))


def test_research_harness_runs_on_synthetic_data(datasets: Path) -> None:
    import app.lab.service as lab_service
    from research.methodology_lab import multimarket as MM
    orig = lab_service._ttc_policy
    try:
        _harness(MM, MM.setup_lab(str(datasets / "US"), str(datasets / "CRYPTO")))
    finally:
        lab_service._ttc_policy = orig


def _harness(MM: Any, lab: Any) -> None:
    d = date(2026, 9, 1)
    cal = MM.mixcal([d], ["S0", "S1"], ["CBTC", "CETH"], 0)
    assert cal and all("exceeded" in r for r in cal), cal
    rep = MM.replay_basket(lab, MM.baskets(0, ["S0", "S1"], ["CBTC", "CETH"])[0], d)
    assert "loss" in rep and rep["parts_ltv0"] and all(p is not None for p in rep["parts_ltv0"]), rep
    v = MM.verdict(cal, [rep])
    assert set(v) == {"calibration", "replay", "consistency", "qualified"}


def test_naira_loan_on_dollar_collateral(datasets: Path) -> None:
    """Cross-currency, step 2a: prices converted at each date's official rate, a 1% conversion
    cost and one settlement day; naira collateral against dollar loans is refused."""
    import app.lab.service as lab
    from app.lab.data import build_position
    fx = {date(2022, 1, 1) + timedelta(days=i): 450.0 * (1.0 + (i > 600) * 0.4 + (i > 760) * 0.9)
          for i in range(1800)}
    leg = [{"symbol": "S0", "market_value": 1e6}, {"symbol": "CBTC", "market_value": 1e6}]
    usd = build_position("US+CRYPTO", leg, date(2026, 11, 23))
    ngn = build_position("US+CRYPTO@NGN", [{"symbol": h.asset_id, "quantity": h.quantity} for h in usd.holdings],
                         date(2026, 11, 23), fx_history=fx)
    k = fx[max(d for d in fx if d <= date(2026, 11, 23))]
    assert ngn.currency == "NGN" and all(h.currency == "NGN" for h in ngn.holdings)
    assert all(abs(ngn.prices[s] / usd.prices[s] - k) < 1e-6 for s in usd.prices)
    assert ngn.fx_settlement_days == 0 and not ngn.fx_costs          # default: no conversion cost or delay
    assert ngn.data_notes["fx"]["pair"] == "USD/NGN"
    held = [{"symbol": h.asset_id, "quantity": h.quantity} for h in usd.holdings]
    slow = build_position("US+CRYPTO@NGN", held, date(2026, 11, 23), fx_history=fx,
                          currency_conversion={"cost": 0.01, "settlement_days": 2})
    assert slow.fx_settlement_days == 2 and set(slow.fx_costs.values()) == {0.01}
    with pytest.raises(Exception, match="between 0 and 0.05"):
        build_position("US+CRYPTO@NGN", held, date(2026, 11, 23), fx_history=fx, currency_conversion={"cost": 0.2})
    base = {"positions": [{"symbol": h.asset_id, "quantity": h.quantity} for h in usd.holdings],
            "as_of": "2026-11-23", "contract": {"tenor_days": 30, "annual_rate": 0.25}, "n_paths": 200}
    d_ngn = lab.ttc_decision({**base, "market": "US+CRYPTO@NGN", "fx_history": {d.isoformat(): r for d, r in fx.items()}})
    assert d_ngn.get("approved_amount", 0) > 0 and d_ngn["qualification"] == "qualified", d_ngn
    d_slow = lab.ttc_decision({**base, "market": "US+CRYPTO@NGN", "fx_history": {d.isoformat(): r for d, r in fx.items()},
                               "currency_conversion": {"cost": 0.02, "settlement_days": 3}})
    assert d_slow["approved_amount"] <= d_ngn["approved_amount"]          # cost and delay lend less
    with pytest.raises(Exception, match="no USD/NGN|exchange-rate history"):
        lab.ttc_decision({**base, "market": "US+CRYPTO@NGN"})
    with pytest.raises(Exception, match="not a supported market|must be one of"):
        lab.ttc_decision({**base, "market": "NGX@USD"})


def test_cross_currency_harness_runs(datasets: Path) -> None:
    import app.lab.service as lab_service
    from research.methodology_lab import crosscurrency as CC
    from research.methodology_lab import multimarket as MM
    fx = {(date(2022, 1, 1) + timedelta(days=i)).isoformat(): 450.0 + 0.5 * i for i in range(1800)}
    orig = lab_service._ttc_policy
    try:
        lab = MM.setup_lab(str(datasets / "US"), str(datasets / "CRYPTO"))
        cal = CC.fxcal([date(2026, 9, 1)], ["S0", "S1"], ["CBTC", "CETH"], 0, fx)
        assert {r["market"] for r in cal if "exceeded" in r} == set(CC.MARKETS), cal
        rep = CC.replay(lab, "US+CRYPTO@NGN", CC.legs("US+CRYPTO@NGN", 0, ["S0", "S1"], ["CBTC", "CETH"]),
                        date(2026, 9, 1), fx)
        assert "loss" in rep and rep["usd_loan_ltv0"] is not None, rep
        assert set(CC.verdict(cal, [rep])) >= {"calibration", "replay", "currency_effect", "qualified"}
    finally:
        lab_service._ttc_policy = orig


def test_a_provisional_instrument_marks_the_decision_provisional() -> None:
    from app.lab.service import qualification
    assert qualification("US+CRYPTO", ["US:AAPL:USD", "CRYPTO:BTC:USD"]) == "qualified"
    q = qualification("US+CRYPTO", ["US:AAPL:USD", "CRYPTO:USDT:USD"])
    assert q.startswith("provisional") and "USDT" in q
    c = qualification("CRYPTO", ["USDT"])
    assert c.count("provisional") == 2 and "1 of 2,278" in c


def test_instruments_added_after_testing_say_the_method_was_applied(monkeypatch) -> None:
    from app.lab import data as D
    from app.lab.service import qualification
    def ds(m: str) -> dict:
        return {"bars": {}, "meta": {"extends": {"added": {"S1": {}}}} if m == "NGX" else {}}
    monkeypatch.setattr(D, "dataset", ds)
    from app.lab.service import method_applied
    assert qualification("NGX", ["NGX:S0"]) == "qualified"
    assert qualification("NGX", ["NGX:S0", "NGX:S1"]) == "qualified"          # no label in the product
    assert method_applied("NGX", ["NGX:S0", "NGX:S1"]) == ["S1"]               # recorded for audit


def test_a_symbol_added_in_another_market_does_not_take_the_original(monkeypatch) -> None:
    """US 'BTC' (Grayscale's bitcoin trust), added with every listed stock, must not take BTC in
    US + crypto collateral."""
    from app.lab import data as D

    def ds(m: str) -> dict:
        if m == "US":
            return {"bars": {"AAPL": [], "BTC": []}, "meta": {"extends": {"added": {"BTC": {}}}}}
        return {"bars": {"BTC": [], "ETH": []}, "meta": {}}
    monkeypatch.setattr(D, "dataset", ds)
    assert D.market_of_symbol("US+CRYPTO", "BTC") == "CRYPTO"
    assert D.market_of_symbol("US+CRYPTO", "AAPL") == "US"
    from app.product import compute as C
    assert C.holding_market("US+CRYPTO", {"symbol": "BTC", "market": "US"}) == "US"


def test_crypto_btc_is_not_labelled_as_the_added_us_trust(monkeypatch) -> None:
    from app.lab import data as D
    from app.lab.service import method_applied

    def ds(m: str) -> dict:
        return {"bars": {}, "meta": {"extends": {"added": {"BTC": {}, "PLTR": {}}}} if m == "US" else {}}
    monkeypatch.setattr(D, "dataset", ds)
    assert method_applied("US+CRYPTO", ["NYSE:AAPL", "CRYPTO:BTC"]) == []
    assert method_applied("US+CRYPTO", ["NYSE:PLTR", "CRYPTO:BTC"]) == ["PLTR"]


def test_all_markets_in_one_portfolio(datasets: Path, monkeypatch) -> None:
    """All markets (11 Dec 2026): US shares, NGX shares and crypto in one portfolio. A naira
    loan converts only the dollar holdings; a dollar loan declines NGX shares."""
    import app.lab.data as labdata
    import app.lab.service as lab
    from app.lab.data import build_position
    monkeypatch.setenv("CRI_LAB_DATASET_DIR", str(datasets))
    labdata._CACHE.clear()
    fx = {date(2022, 1, 1) + timedelta(days=i): 450.0 * (1.0 + (i > 600) * 0.4 + (i > 760) * 0.9) for i in range(1800)}
    legs = [{"symbol": "S0", "market": "US", "market_value": 1e6}, {"symbol": "S1", "market": "NGX", "quantity": 50_000},
            {"symbol": "CBTC", "market": "CRYPTO", "market_value": 1e6}]
    ngn = build_position("ALL@NGN", legs, date(2026, 11, 23), fx_history=fx)
    assert ngn.currency == "NGN" and {h.exchange for h in ngn.holdings} == {"NYSE", "NGX", "CRYPTO"}
    assert ngn.data_notes["fx"]["converted"] == ["CBTC", "S0"]            # NGX stays in naira
    with pytest.raises(Exception, match="NGX collateral for a USD loan is not supported"):
        build_position("ALL", legs, date(2026, 11, 23))
    usd = build_position("ALL", [legs[0], legs[2]], date(2026, 11, 23))
    assert usd.currency == "USD"
    d = lab.ttc_decision({"market": "ALL@NGN", "positions": legs, "as_of": "2026-11-23", "n_paths": 200,
                          "contract": {"tenor_days": 30, "annual_rate": 0.25},
                          "fx_history": {k.isoformat(): r for k, r in fx.items()}})
    assert d.get("approved_amount", 0) > 0, d
