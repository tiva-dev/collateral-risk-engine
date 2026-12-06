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


DELAYS = {"call_and_grace": 6, "next_observation": 7}


def test_restoration_sells_the_least_collateral_that_clears_the_notice(models: dict[str, Any]) -> None:
    from app.rc2.v3 import ttc_recovery as TR
    m = models["pair"]
    t = T.assess(m, action_delay=6)
    debt = 1.05 * t["call_amount"]
    out = TR.plan(m, debt, DELAYS, "restore")
    assert out["order_needed"] and out["order_mode"] == "restore"
    assert out["expected_obligation_after"] <= out["restoration_level_after"] + 1e-6
    feasible = [s for s in out["strategies_compared"] if s.get("feasible")]
    assert {s["strategy"] for s in out["strategies_compared"]} >= {"pro rata", "fastest to sell first",
                                                                   "riskiest first"}
    assert out["market_value_sold"] <= min(s["market_value_sold"] for s in feasible) * 1.05 + 1.0
    assert out["market_value_sold"] < t["value"]


def test_no_sale_within_the_restoration_level_and_full_recovery_repays(models: dict[str, Any]) -> None:
    from app.rc2.v3 import ttc_recovery as TR
    m = models["small"]
    t = T.assess(m, action_delay=6)
    calm = TR.plan(m, 0.5 * t["starting_amount"], DELAYS, "restore")
    assert not calm["order_needed"]
    full = TR.plan(m, t["call_amount"], DELAYS, "full")
    assert full["order_needed"] and full["order_mode"] == "repay in full"
    assert full["expected_obligation_after"] <= 1e-6


def test_call_outlook_rises_with_the_ltv_and_says_when(models: dict[str, Any]) -> None:
    m = models["small"]
    t = T.assess(m, action_delay=6)
    p = T.prepare(m, 6)
    o = T.call_outlook(p, t["starting_amount"], t["call_ltv"], sessions=63, ltv_grid=[0.2, 0.4, 0.6, 0.8])
    probs = [x["p_call_during_term"] for x in o["by_starting_ltv"]]
    assert all(a <= b + 1e-9 for a, b in itertools.pairwise(probs))
    assert 0 < o["p_call_during_term"] < 1
    assert o["p_call_within"]["5"] <= o["p_call_within"]["21"] <= o["p_call_within"]["63"] <= o["p_call_during_term"]
    assert o["when_called"]["earliest_likely_sessions"] <= o["when_called"]["median_sessions"]


def test_block_sampling_keeps_the_clustering_of_real_crashes() -> None:
    import numpy as np

    from app.rc2.v3 import ttc as T
    # Calm shocks with one five-session crash run: drawn independently the run is broken up;
    # drawn in blocks a bad week can repeat it.
    res = np.full(500, 0.0)
    res[::2], res[1::2] = 1.0, -1.0
    res[200:205] = -4.0
    h = T.Holding("X", 1e6, 1e4, 0.02, 0.02, res, [], 1e9, 0.0, 1.0, 0.0, None)
    base = T.Prepared([h], 0.0, 0.1, 1, 21, 2, "single holding", None)
    blk = T.Prepared([h], 0.0, 0.1, 1, 21, 2, "single holding", None, sampling="block")
    q_iid = np.quantile(T._paths(base, 20000, 5, np.random.default_rng(1))[:, 4, 0], 0.01)
    q_blk = np.quantile(T._paths(blk, 20000, 5, np.random.default_rng(1))[:, 4, 0], 0.01)
    assert q_blk < q_iid - 0.05          # the block bad week is much worse
    assert T.Prepared([h], 0.0, 0.1, 1, 21, 2, "x", None).sampling == "iid"   # default unchanged
