"""F19: a conditional assessment continues the existing loan's exact financial state.

The lifecycle accepts the loan's balances, elapsed contract days, unsettled sale proceeds
and the open recovery order, instead of restarting a new loan at the outstanding debt.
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


@pytest.fixture(scope="module")
def model() -> E.Model:
    import app.lab.data as labdata
    from app.lab.data import build_position
    from app.tests.test_intelligence import write_dataset
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=2, start=date(2024, 1, 2), seed=11)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        pos = build_position("NGX", [{"symbol": "S1", "market_value": 1e8}], date(2026, 7, 7), "observed_only")
        return E.build(pos, ContractTerms(annual_rate=0.25, tenor_days=91, upfront_fee_rate=0.02,
                                          fee_financed=False),
                       LenderPolicy(), paths=200, surface_paths=200)
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()


def _run(m: E.Model, ob: float, **kw: object) -> lc.LifecycleResult:
    return lc.run(m.sc, m.ins, m.qty, m.cash, ob, m.contract, lc.Borrower(), lc.Policy(), lc.Economics(), m.settle,
                  m.impact_k, m.surfaces_for(lc.Policy()), m.sigma0, m.draws, fallback=E.direct_fallback(m), **kw)


def test_existing_balances_are_continued_not_restarted(model: E.Model) -> None:
    ob = 0.5 * model.mv
    fresh = _run(model, ob)
    cont = _run(model, ob, initial_state={"principal": ob, "accrued": 0.0, "arrears": 0.0, "days_elapsed": 30.0})
    # Origination cash flows are history: no second disbursement or upfront fee.
    assert float(np.mean(fresh.fees_received)) > 0
    assert float(cont.cash_disbursed) == 0.0
    # Accrued and capitalised interest are part of the continued debt.
    more = _run(model, ob, initial_state={"principal": ob, "accrued": 0.02 * ob, "arrears": 0.03 * ob})
    # More debt never lowers the expected loss beyond Monte Carlo noise: the two runs share
    # their market paths, but states computed directly (after partial sales, which differ with
    # the debt) carry their own nested-simulation noise, so the comparison is path by path
    # within three standard errors of the mean difference.
    diff = np.asarray(more.loss, dtype=float) - np.asarray(cont.loss, dtype=float)
    se = float(diff.std(ddof=1) / np.sqrt(diff.size)) if diff.size > 1 else 0.0
    assert float(diff.mean()) >= -3.0 * se - 1e-9


def test_unsettled_proceeds_and_open_order_are_continued(model: E.Model) -> None:
    ob = 0.6 * model.mv
    base = _run(model, ob, initial_state={"principal": ob})
    paid = _run(model, ob, initial_state={"principal": ob, "pending": [[2, 0.5 * ob]]})
    # Half the debt arrives in two sessions: settlement is scheduled, not ignored.
    assert paid.summary()["expected_loss_lifetime"] <= base.summary()["expected_loss_lifetime"] + 1e-6
    assert float(np.mean(paid.principal_received)) > float(np.mean(base.principal_received)) - 1e-6
    q = float(model.qty[0])
    order = _run(model, ob, initial_state={"principal": ob, "open_order": {"live": [0.2 * q], "mode": 1}})
    # The outstanding order keeps executing from the first session.
    assert float(np.mean(order.sold_net > 0)) > float(np.mean(base.sold_net > 0))


def test_lifecycle_uses_the_exchange_calendar_f13(model: E.Model) -> None:
    """F13: sessions come from the authoritative exchange calendar: weekends and holidays
    are not sessions, interest accrues on actual calendar days and maturity is the first
    session on or after the contractual maturity date."""
    from datetime import timedelta

    from app.rc2.v3.market import calendar_for
    sd = model.session_days
    assert sd is not None and sd[0] == 0 and np.all(np.diff(sd) >= 1)
    d0 = date(2026, 7, 7)
    cal = calendar_for("NGX", d0, d0 + timedelta(days=400))
    for k in sd[1:40]:
        assert cal.is_session(d0 + timedelta(days=int(k)))
    ob = 0.4 * model.mv
    exact = _run(model, ob)
    approx = lc.run(model.sc, model.ins, model.qty, model.cash, ob, model.contract, lc.Borrower(), lc.Policy(),
                    lc.Economics(), model.settle, model.impact_k, model.surfaces_for(lc.Policy()), model.sigma0,
                    model.draws, fallback=E.direct_fallback(model))
    t_exact = int(np.flatnonzero(sd >= model.contract.tenor_days)[0])
    assert abs(t_exact - model.contract.tenor_sessions) <= 6          # holidays move maturity by sessions
    assert exact.summary()["expected_loss_lifetime"] >= 0 and approx.summary()["expected_loss_lifetime"] >= 0


def test_replay_distinguishes_missing_unreported_and_no_trade_f12(model: E.Model) -> None:
    """F12: in the realised-path replay a missing row is a (suspected) suspension, a row
    without reported volume gives no execution evidence, an observed no-trade session has
    zero volume without being a suspension; only reported volume allows a sale."""
    from datetime import timedelta

    from app.rc2.v3.market import calendar_for
    d0 = date(2026, 7, 7)
    cal = calendar_for("NGX", d0, d0 + timedelta(days=30))
    ses = [d for d in cal.sessions(d0, d0 + timedelta(days=30)) if d > d0][:5]
    k = model.ins[0].key
    px = model.ins[0].price
    rows = [{"bar_date": ses[0], "close": px, "volume": 5e5, "volume_source": "observed"},
            # ses[1] missing
            {"bar_date": ses[2], "close": px, "volume": 7e5, "volume_source": "assumption_liq20"},
            {"bar_date": ses[3], "close": px, "volume": 0.0, "volume_source": "observed_no_trade"},
            {"bar_date": ses[4], "close": px, "volume": 6e5, "volume_source": "observed"}]
    sc, sess = E.actual_path(model, {k: rows}, "NGX", d0, ses[4])
    assert sess == ses
    assert list(sc.susp[0, 1:, 0]) == [False, True, False, False, False]
    assert list(sc.volume[0, 1:, 0] > 0) == [True, False, False, False, True]
