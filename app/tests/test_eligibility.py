"""Gate #69: no manufactured market data in admissible assessments (permanent tests)."""
from __future__ import annotations

from datetime import date

import pytest

from app.rc2.bars import engine_bars
from app.rc2.eligibility import UNSUPPORTED, UnsupportedData, check_instrument
from app.rc2.v3.market import calendar_for

D = date(2026, 7, 7)


def _rows(market: str = "US", start: date = date(2025, 1, 2), end: date = D, volume: float | None = 1e6,
          skip: set[date] | None = None, zero_on: set[date] | None = None) -> list[dict]:
    out = []
    for i, d in enumerate(calendar_for(market, start, end).sessions(start, end)):
        if skip and d in skip:
            continue
        v = 0.0 if (zero_on and d in zero_on) else volume
        out.append({"date": d, "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0 + 0.01 * (i % 7),
                    "adj_close": None, "volume": v, "volume_reported": v is not None})
    return out


def _bars(market: str = "US", position_value: float = 1e6, assume: int | None = None, **kw: object) -> list[dict]:
    return engine_bars(market, _rows(market, **kw), assume, position_value)  # type: ignore[arg-type]


def _sessions(market: str, a: date, b: date) -> list[date]:
    return list(calendar_for(market, a, b).sessions(a, b))


def test_adequate_observed_data_is_eligible() -> None:
    r = check_instrument("X", "US", _bars(), D, "USD", "USD")
    assert r.eligible, r.reasons


def test_missing_volume_is_unsupported_but_reported_zero_is_evidence() -> None:
    missing = check_instrument("X", "US", _bars(volume=None), D)
    assert not missing.eligible and {"insufficient_volume_evidence", "stale_volume"} <= {x["code"] for x in missing.reasons}
    last = _sessions("US", date(2026, 6, 1), D)
    zero = check_instrument("X", "US", _bars(zero_on=set(last[-10:])), D)
    assert zero.eligible and "observed_zero_volume" in zero.classes


def test_insufficient_history_and_stale_price() -> None:
    short = check_instrument("X", "US", _bars(start=date(2026, 3, 2)), D)
    assert "insufficient_price_history" in {x["code"] for x in short.reasons}
    stale = check_instrument("X", "US", _bars(end=date(2026, 6, 26)), D)
    assert "stale_price" in {x["code"] for x in stale.reasons}
    prev = check_instrument("X", "US", _bars(end=date(2026, 7, 6)), D)    # the previous session's close
    assert "stale_price" not in {x["code"] for x in prev.reasons} and prev.counts["price_sessions_behind"] == 1


def test_holidays_are_not_gaps_and_long_provider_gaps_are_unsupported() -> None:
    # The venue calendar has no session on 4 July: no row there is not missing data.
    assert date(2025, 7, 4) not in _sessions("US", date(2025, 7, 1), date(2025, 7, 8))
    gap = set(_sessions("US", date(2025, 9, 1), date(2025, 12, 31)))
    r = check_instrument("X", "US", _bars(skip=gap), D)
    assert "provider_data_gap" in {x["code"] for x in r.reasons}


def test_assumed_volume_is_inadmissible_and_eligibility_is_size_independent() -> None:
    small = check_instrument("X", "NGX", _bars("NGX", position_value=1e5, start=date(2024, 1, 2)), D)
    large = check_instrument("X", "NGX", _bars("NGX", position_value=1e10, start=date(2024, 1, 2)), D)
    assert small.eligible == large.eligible and small.counts == large.counts
    assumed = check_instrument("X", "NGX", _bars("NGX", assume=20, volume=None, start=date(2024, 1, 2)), D)
    assert not assumed.eligible and "assumed_volume_inadmissible" in {x["code"] for x in assumed.reasons}


def test_ngx_volume_before_august_2025_is_missing_not_evidence() -> None:
    r = check_instrument("X", "NGX", _bars("NGX", start=date(2024, 1, 2)), date(2025, 9, 1))
    assert not r.eligible and "insufficient_volume_evidence" in {x["code"] for x in r.reasons}


def test_cross_currency_is_unsupported() -> None:
    r = check_instrument("X", "US", _bars(), D, "USD", "NGN")
    assert "cross_currency_unsupported" in {x["code"] for x in r.reasons}


def test_unsupported_payload_reports_no_numerical_capacity() -> None:
    r = check_instrument("X", "US", _bars(volume=None), D)
    p = UnsupportedData([r]).payload()
    assert p["status"] == UNSUPPORTED and "final_ltv" not in p and p["instruments"][0]["reasons"]


@pytest.fixture(scope="module")
def ngx_pos(tmp_path_factory):  # type: ignore[no-untyped-def]
    import os

    import app.lab.data as labdata
    from app.lab.data import build_position
    from app.tests.test_intelligence import write_dataset
    d = tmp_path_factory.mktemp("elig")
    write_dataset(d / "NGX", market="NGX", n_sym=3, start=date(2024, 1, 2), stale=0.3, seed=7)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    yield build_position
    labdata._CACHE.clear()
    if old is None:
        os.environ.pop("CRI_LAB_DATASET_DIR", None)
    else:
        os.environ["CRI_LAB_DATASET_DIR"] = old


def test_engine_refuses_liquidity_overrides_and_unsupported_dates(ngx_pos) -> None:  # type: ignore[no-untyped-def]
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as E
    pos = ngx_pos("NGX", [{"symbol": "S1", "market_value": 5e6}], date(2026, 7, 7), "observed_only")
    with pytest.raises(ValueError, match="hypothetical"):
        E.build(pos, ContractTerms(), LenderPolicy(), paths=50, liquidity={"S1": 1e6}, surface_paths=50)
    early = ngx_pos("NGX", [{"symbol": "S1", "market_value": 5e6}], date(2025, 9, 1), "observed_only")
    with pytest.raises(UnsupportedData):
        E.build(early, ContractTerms(), LenderPolicy(), paths=50, surface_paths=50)
    assumed = ngx_pos("NGX", [{"symbol": "S1", "market_value": 5e6}], date(2025, 9, 1), "assume_20d")
    with pytest.raises(UnsupportedData):
        E.build(assumed, ContractTerms(), LenderPolicy(), paths=50, surface_paths=50)
