"""Time-to-cash, CRI's LTV and margin-call method (adopted 6 Dec 2026)."""

from __future__ import annotations

import itertools
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from app.rc2.v3 import ttc as T


@pytest.fixture(scope="module")
def models() -> dict[str, Any]:
    import app.lab.data as labdata
    from app.lab.data import build_position
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as E
    from app.rc2.v3.config import CENTRAL_METHOD, with_method
    from app.tests.test_intelligence import write_dataset
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=2, start=date(2024, 1, 2), seed=7)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    out = {}
    try:
        for name, rows in {"small": [{"symbol": "S0", "market_value": 5e6}],
                           "large": [{"symbol": "S0", "market_value": 5e8}],
                           "pair": [{"symbol": "S0", "market_value": 3e6}, {"symbol": "S1", "market_value": 2e6}]}.items():
            pos = build_position("NGX", rows, date(2026, 11, 25), "observed_only")
            out[name] = E.build(pos, ContractTerms(annual_rate=0.25, tenor_days=30, margin_call_grace_sessions=5),
                                LenderPolicy(), paths=50, cfg=with_method(E.rc_config(n_paths=50), **CENTRAL_METHOD),
                                process={"carry_fraction": 0.25}, build_surfaces=False)
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()
    return out


def test_decision_has_its_five_components_and_is_confirmed(models: dict[str, Any]) -> None:
    t = T.assess(models["small"])
    assert 0 < t["starting_ltv"] < t["call_ltv"] < 1
    assert t["independent_rerun"]["confirmed"]
    h = t["holdings"][0]
    for k in ("sessions_to_sell", "time_at_risk_sessions", "selling_cost", "annual_volatility_now"):
        assert h[k] is not None
    assert 0 < t["bad_case_fall"] < 1 and t["interest_to_cash"] > 0 and t["first_month_cushion_fall"] > 0
    assert len(T.explain(t, "NGN")) == 4


def test_a_position_that_takes_longer_to_sell_gets_a_lower_ltv(models: dict[str, Any]) -> None:
    small, large = T.assess(models["small"]), T.assess(models["large"])
    assert large["holdings"][0]["sessions_to_sell"] > small["holdings"][0]["sessions_to_sell"]
    assert large["starting_ltv"] < small["starting_ltv"]


def test_portfolio_holdings_move_together_on_common_dates(models: dict[str, Any]) -> None:
    t = T.assess(models["pair"])
    assert t["joint_movement"].startswith("common dates")
    assert len(t["holdings"]) == 2 and 0 < t["starting_ltv"] < t["call_ltv"] < 1


def test_waiting_longer_never_recovers_more(models: dict[str, Any]) -> None:
    p = T.prepare(models["small"])
    rec = T.recoverable(p, [1, 6, 12, 25])
    vals = [rec[d]["recoverable"] for d in (1, 6, 12, 25)]
    assert all(a >= b - 1e-9 for a, b in itertools.pairwise(vals))
