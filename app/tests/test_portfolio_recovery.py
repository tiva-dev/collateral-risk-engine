"""v0.5.3: recoverable value of multi-instrument collateral from each instrument's own state.

Campaign 46668720586 showed that the summary-state surface cannot represent a portfolio
under stress (a mixed portfolio was overestimated by up to 30 pp). The per-instrument
representation must agree with the direct nested simulation at the exact portfolio state
within the SRC-1 accuracy criteria, and the lifecycle must use it.
"""

from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from app.rc2.assess import LenderPolicy
from app.rc2.contract import ContractTerms
from app.rc2.v3 import engine as E
from app.rc2.v3 import lifecycle as lc
from app.rc2.v3.portfolio_recovery import LEVELS, PortfolioRecovery


@pytest.fixture(scope="module")
def pmodel() -> E.Model:
    import app.lab.data as labdata
    from app.lab.data import build_position
    from app.tests.test_intelligence import write_dataset
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=2, start=date(2024, 1, 2), seed=7)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        pos = build_position("NGX", [{"symbol": "S0", "market_value": 5e7}, {"symbol": "S1", "market_value": 5e7}],
                             date(2026, 7, 7), "observed_only")
        return E.build(pos, ContractTerms(annual_rate=0.25), LenderPolicy(), paths=200, surface_paths=300)
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()


def test_portfolio_representation_is_built_for_several_instruments(pmodel: E.Model) -> None:
    pr = pmodel.portfolio_for(lc.Policy())
    assert isinstance(pr, PortfolioRecovery) and len(pr.surfaces) == 2
    assert pr.surfaces[0].table.shape[-1] == LEVELS.size
    # Quantiles are ordered in probability after the shape constraints.
    assert np.all(np.diff(pr.surfaces[0].table, axis=-1) >= -1e-12)
    # A copula correlation matrix.
    assert np.allclose(np.diag(pr.corr), 1.0) and np.all(np.linalg.eigvalsh(pr.corr) > 0)


def test_portfolio_shares_respond_to_each_instruments_own_state(pmodel: E.Model) -> None:
    pr = pmodel.portfolio_for(lc.Policy())
    d = [pr.delays[0]]
    w = np.array([[0.5, 0.5], [0.5, 0.5]])
    base = {"xs": np.zeros((2, 2)), "q": np.ones((2, 2)), "sus": np.zeros((2, 2)), "carry": np.zeros((2, 2))}
    calm = pr.shares(d, w, np.ones((2, 2)), **base)[0]
    stressed_one = pr.shares(d, w, np.array([[1.0, 1.0], [1.0, 3.0]]), **base)[0]
    assert calm[0] == pytest.approx(calm[1])
    assert stressed_one[1] < stressed_one[0]            # one instrument's volatility lowers the whole
    sus_one = pr.shares(d, w, np.ones((2, 2)), base["xs"], base["q"], np.array([[0.0, 0.0], [0.0, 1.0]]),
                        base["carry"])[0]
    assert sus_one[1] <= sus_one[0] + 1e-12             # a suspension never helps


def test_decision_estimator_meets_the_accuracy_criteria_on_portfolio_states(pmodel: E.Model) -> None:
    rv = E.recovery_validation(pmodel, k=24, m_direct=1500)
    for lab in ("call", "urgent"):
        r = rv[lab]
        assert r["criteria"]["F2.1_max_overestimate_le_5pp"], r["decision_error"]
        assert r["criteria"]["F2.1_mean_abs_le_2pp"], r["decision_error"]
        assert r["criteria"]["F2.2_misclassification_within_noise_plus_3pp"], r["near_threshold_misclassification"]
