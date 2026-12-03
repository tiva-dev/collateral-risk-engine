"""F30: loan-book risk is not the sum of loan-level risks. Many loans pledging the same
instrument compete for its executable volume; the book measure shows it."""

from __future__ import annotations

import itertools
import os
import tempfile
from datetime import date
from pathlib import Path

import pytest

from app.rc2.assess import LenderPolicy
from app.rc2.book import BookLoan, book_risk
from app.rc2.contract import ContractTerms
from app.rc2.v3 import engine as E


@pytest.fixture(scope="module")
def model() -> E.Model:
    import app.lab.data as labdata
    from app.lab.data import build_position
    from app.tests.test_intelligence import write_dataset
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=2, start=date(2024, 1, 2), seed=3)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        pos = build_position("NGX", [{"symbol": "S0", "market_value": 5e8}, {"symbol": "S1", "market_value": 5e8}],
                             date(2026, 7, 7), "observed_only")
        return E.build(pos, ContractTerms(annual_rate=0.25), LenderPolicy(), paths=300, build_surfaces=False)
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()


def test_shared_liquidity_and_incremental_risk(model: E.Model) -> None:
    keys = [i.key for i in model.ins]
    p0 = model.ins[0].price
    q = 2e8 / p0
    # Ten loans on the same instrument, each individually modest, plus a connected pair.
    loans = [BookLoan(f"L{i}", "B1" if i < 2 else f"B{i}", {keys[0]: q}, debt=0.80 * q * p0) for i in range(10)]
    r = book_risk(loans, model, keys)
    assert r["expected_loss"] >= r["expected_loss_standalone"] - 1e-6        # sharing volume never helps
    assert r["concentration"]["by_instrument"][keys[0]]["loans"] == 10
    assert r["concentration"]["by_economic_borrower"]["B1"]["loans"] == 2
    new = BookLoan("P", "B9", {keys[0]: q}, debt=0.80 * q * p0)
    r2 = book_risk(loans, model, keys, proposed=new)
    inc = r2["incremental"]
    assert inc["incremental_es"] >= -1e-6
    assert inc["proposed_in_book_expected_loss"] >= inc["proposed_standalone_expected_loss"] - 1e-6


def test_dynamic_book_lifecycle_staggers_pressure_and_shares_volume(model: E.Model) -> None:
    """F30: obligations accrue, collateral is revalued each session, loans enter recovery at
    their own first breach and those in recovery together share the session's volume."""
    from app.rc2.book import book_lifecycle
    keys = [i.key for i in model.ins]
    p0 = model.ins[0].price
    q = 2e8 / p0
    # Different leverage: the tighter loans come under pressure earlier on the same paths.
    loans = [BookLoan(f"L{i}", f"B{i}", {keys[0]: q}, debt=(0.60 + 0.03 * i) * q * p0, annual_rate=0.25)
             for i in range(8)]
    r = book_lifecycle(loans, model, keys, horizon=120)
    assert r["expected_loss"] >= r["expected_loss_standalone"] - 1e-6        # sharing volume never helps
    pr = [r["by_loan"][f"L{i}"]["p_recovery"] for i in range(8)]
    assert all(b >= a - 1e-12 for a, b in itertools.pairwise(pr))   # more leverage, more recoveries
    assert r["peak_simultaneous_p99"] <= 8 and r["p_any_recovery"] >= pr[-1] - 1e-12
    # A loan that has not breached never sells; interest raises the obligation over time.
    calm = book_lifecycle([BookLoan("C", "C", {keys[0]: q}, debt=0.01 * q * p0)], model, keys, horizon=60)
    assert calm["p_any_recovery"] == 0.0 and calm["expected_loss"] == 0.0
    new = BookLoan("P", "B9", {keys[0]: q}, debt=0.80 * q * p0, annual_rate=0.25)
    inc = book_lifecycle(loans, model, keys, horizon=120, proposed=new)["incremental"]
    assert inc["incremental_es"] >= -1e-6
    assert inc["proposed_in_book_expected_loss"] >= inc["proposed_standalone_expected_loss"] - 1e-6
