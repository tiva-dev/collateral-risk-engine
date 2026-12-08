"""Recovery-optimized sequencing (research challenger; protocol in
docs/research/RECOVERY_SEQUENCING_PROTOCOL.md)."""

from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.rc2.v3 import ttc as T

DELAYS = {"call_and_grace": 6, "next_observation": 7}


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
    write_dataset(d / "NGX", market="NGX", n_sym=3, start=date(2024, 1, 2), seed=7)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    out = {}
    try:
        for name, rows in {"pair": [{"symbol": "S0", "market_value": 3e6}, {"symbol": "S1", "market_value": 2e6}],
                           "large": [{"symbol": "S0", "market_value": 3e8}, {"symbol": "S1", "market_value": 2e8},
                                     {"symbol": "S2", "market_value": 1e8}]}.items():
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


def test_restoration_is_as_safe_as_the_incumbent_and_gives_up_no_more(models: dict[str, Any]) -> None:
    from app.rc2.v3 import recovery_opt as RO
    m = models["pair"]
    t = T.assess(m, action_delay=6)
    out = RO.plan(m, 1.02 * t["call_amount"], DELAYS, "restore")
    inc = out["incumbent"]
    assert out["order_mode"] == "restore" and out["method"] == RO.METHOD
    assert out["p_success_planned"] >= inc["p_success"] - 1e-12
    assert (out["market_value_sold"] + out["expected_selling_cost"]
            <= inc["market_value_sold"] + inc["expected_selling_cost"] + 1e-6)
    assert set(out["pace"].values()) <= {1.0, RO.SLOW_PACE}


def test_full_recovery_raises_the_chance_of_repayment(models: dict[str, Any]) -> None:
    from app.rc2.v3 import recovery_opt as RO
    m = models["large"]
    t = T.assess(m, action_delay=6)
    out = RO.plan(m, t["call_amount"], DELAYS, "full")
    assert out["order_needed"]
    assert out["p_full_planned"] >= out["incumbent"]["p_full"] - RO.FULL_TOLERANCE
    assert out["expected_shortfall"] <= out["incumbent"]["expected_shortfall"] + RO.FULL_TOLERANCE * t["call_amount"]


def test_the_plan_is_reproducible_and_needs_no_sale_when_safe(models: dict[str, Any]) -> None:
    from app.rc2.v3 import recovery_opt as RO
    m = models["pair"]
    t = T.assess(m, action_delay=6)
    a = RO.plan(m, 1.05 * t["call_amount"], DELAYS, "restore")
    b = RO.plan(m, 1.05 * t["call_amount"], DELAYS, "restore")
    assert np.allclose(list(a["order_quantity"].values()), list(b["order_quantity"].values()))
    calm = RO.plan(m, 0.5 * t["starting_amount"], DELAYS, "restore")
    assert not calm["order_needed"]


def test_version_2_matches_the_incumbent_safety_on_independent_paths(models: dict[str, Any]) -> None:
    from app.rc2.v3 import recovery_lp as RL
    for name, kind, mult in (("pair", "restore", 1.02), ("large", "full", 1.0), ("large", "restore", 1.02)):
        m = models[name]
        t = T.assess(m, action_delay=6)
        out = RL.plan(m, mult * t["call_amount"], DELAYS, kind)
        inc = out["incumbent"]
        assert out["method"] == RL.METHOD and set(out["pace"].values()) == {1.0}
        if out["order_mode"] == "restore":
            assert out["p_success_verified"] >= inc["p_success"] - 1e-12
        else:
            assert out["p_full_verified"] >= inc["p_full"] - 1e-12
            assert out["expected_shortfall"] <= inc["expected_shortfall"] + 1e-6
