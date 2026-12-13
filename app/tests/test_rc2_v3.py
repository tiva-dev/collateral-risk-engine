"""RC2 v0.3: lifecycle reconciliation, contract terms, search verification, evidence classes."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import numpy as np
import pytest

import app.lab.data as labdata
from app.lab.data import build_position
from app.rc2.assess import LenderPolicy
from app.rc2.contract import ContractTerms
from app.rc2.v3 import engine as E
from app.rc2.v3 import lifecycle as lc
from app.rc2.v3.market import classify, estimate_volume
from app.tests.test_intelligence import write_dataset

PATHS = 300


@pytest.fixture(scope="module")
def ngx(tmp_path_factory):
    d = tmp_path_factory.mktemp("v3")
    write_dataset(d / "NGX", market="NGX", n_sym=3, start=date(2024, 1, 2), stale=0.3, seed=7)
    import os
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    pos = build_position("NGX", [{"symbol": "S1", "market_value": 5e6}], date(2026, 7, 7), "observed_only")
    yield pos
    labdata._CACHE.clear()
    if old is None:
        os.environ.pop("CRI_LAB_DATASET_DIR", None)
    else:
        os.environ["CRI_LAB_DATASET_DIR"] = old


def _model(pos, **c):
    return E.build(pos, ContractTerms(annual_rate=0.25, **c), LenderPolicy(), paths=PATHS, seed=11, surface_paths=300)


@pytest.mark.parametrize("terms", [{"interest_treatment": "capitalised"}, {"interest_treatment": "serviced"},
                                   {"interest_treatment": "serviced", "amortisation": "linear"},
                                   {"interest_treatment": "prepaid"}, {"interest_treatment": "accrued_simple"},
                                   {"upfront_fee_rate": 0.02, "fee_financed": True, "periodic_fee_rate": 0.01},
                                   {"tenor_days": 90}])
def test_lifecycle_cash_flows_reconcile(ngx, terms) -> None:
    m = _model(ngx, **terms)
    s = E.evaluate(m, 0.4 * m.value, lc.Borrower(), lc.Policy(), lc.Economics(funding_rate=0.2))
    assert s["reconciliation_max_error"] < 1e-9
    assert s["unresolved_paths"] == 0
    assert 0.0 <= s["expected_loss_lifetime"] <= 1.5
    assert abs(sum(s["maturity"].values()) - 1.0) < 1e-9


def test_borrower_and_contract_change_the_lifecycle_on_identical_paths(ngx) -> None:
    m = _model(ngx)
    b = 0.4 * m.value
    base = E.evaluate(m, b, lc.Borrower(), lc.Policy(), lc.Economics())
    weak = E.evaluate(m, b, lc.Borrower(p_miss_payment=0.3, p_cure_full=0.0, p_cure_partial=0.0,
                                        p_repay_maturity=0.1), lc.Policy(), lc.Economics())
    # Without cures the lender restores by selling collateral, which shrinks the exposure; a
    # cure keeps the full exposure outstanding. Expected loss is therefore not monotone in cure
    # behaviour, but sales and maturity defaults are.
    assert weak["p_sale"] >= base["p_sale"]
    assert weak["maturity"]["default"] >= base["maturity"]["default"]
    assert weak["missed_payments_mean"] >= base["missed_payments_mean"]
    sv = _model(ngx, interest_treatment="serviced")
    assert np.array_equal(sv.sc.level, m.sc.level)              # common random paths across contracts
    assert E.evaluate(sv, b, lc.Borrower(), lc.Policy(), lc.Economics())["interest_income"] != base["interest_income"]


def test_maturity_default_without_a_prior_margin_call_is_modelled(ngx) -> None:
    m = _model(ngx)
    s = E.evaluate(m, 0.05 * m.value, lc.Borrower(p_repay_maturity=0.0, p_refinance_maturity=0.0,
                                                  p_paydown_refinance=0.0), lc.Policy(), lc.Economics())
    assert s["maturity"]["default"] > 0.8 and s["p_recovery"] > 0.8


def test_final_amount_is_verified_and_feasible(ngx) -> None:
    m = _model(ngx)
    ap = E.Appetite(expected_loss_lifetime=0.002)
    r = E.search(m, ap, lc.Borrower(), lc.Policy(), lc.Economics(), rounding=1000.0)
    # The independent CRI amount is searched on (0, market value], not capped by the ceiling,
    # and only rounded down to the currency granularity (no utilisation factor).
    assert r.final <= m.mv and r.final % 1000 == 0
    assert r.verified["evaluated_at_final"] and r.verified["all_satisfied"]
    assert r.sup - r.final < 1000 + 1e-6 or r.final < r.sup
    assert r.grid[-1][0] == pytest.approx(m.mv, rel=1e-6)
    dense = E.dense_check(m, ap, lc.Borrower(), lc.Policy(), lc.Economics(), r.sup, points=60)
    assert dense["missed_share_of_value"] <= r.grid_step / m.mv + 1e-9


def test_frontier_and_comparison_on_common_paths(ngx) -> None:
    m = _model(ngx)
    rows = E.frontier(m, lc.Borrower(), lc.Policy(), lc.Economics(funding_rate=0.2), appetites=(0.001, 0.01))
    assert all(r["verified"] for r in rows)
    cmp = E.compare(m, lc.Borrower(), lc.Economics(), rows[-1]["amount"])
    assert set(cmp["matched_exposure"]) == {"fixed_50", "fixed_64.6", "fixed_78.8", "fixed_80"}
    for v in cmp["matched_exposure"].values():
        assert set(v["policies"]) == {"fixed+conventional+sell_all", "fixed+conventional+planner",
                                      "fixed+selected_policy"}


def test_cash_collateral(ngx) -> None:
    m = E.build(ngx, ContractTerms(annual_rate=0.25), LenderPolicy(), paths=PATHS, seed=11, cash=1e6,
                surface_paths=300)
    assert m.ceiling > 0.95 * 1e6
    s = E.evaluate(m, 0.9e6, lc.Borrower(), lc.Policy(), lc.Economics())
    assert s["reconciliation_max_error"] < 1e-9


def test_session_classes_keep_zero_volume_apart_from_missing() -> None:
    d0 = date(2025, 9, 1)
    bars, d = [], d0
    while len(bars) < 200:
        if d.weekday() < 5:
            k = len(bars)
            src = "observed_no_trade" if k % 9 == 0 else ("missing" if k % 13 == 0 else "observed")
            vol = 0.0 if src != "observed" else 1e5 * (1 + 0.5 * np.sin(k))
            bars.append({"bar_date": d, "open": 10, "high": 10.2, "low": 9.8, "close": 10 + 0.01 * k,
                         "volume": vol, "volume_reported": src != "missing", "volume_source": src})
        d += timedelta(days=1)
    kept, audit, cls = classify("NGX", bars, 0.10)
    assert audit.zero_volume > 0 and audit.volume_missing > 0
    vm = estimate_volume("NGX", kept, cls, {})
    assert vm.basis == "observed" and 0 < vm.zero_share < 0.2
    assert all(cls[b["bar_date"]] != "zero_volume" for b in kept if b["volume_source"] == "missing")


def test_positive_low_volume_is_partial_execution_not_zero(ngx) -> None:
    from app.rc2.v3.recovery import execute
    m = _model(ngx)
    sc = replace(m.sc, volume=np.where(m.sc.volume > 0, 1.0, 0.0))     # one share a session
    ex = execute(sc, m.ins, m.qty, np.full(PATHS, 1), m.impact_k, None, 20)
    assert (ex.sold.sum(axis=1) > 0).mean() > 0.9 and not ex.complete.any()


def test_feasible_region_below_the_first_grid_point_is_found(ngx) -> None:
    m = _model(ngx)
    s1 = E.evaluate(m, m.ceiling / 24, lc.Borrower(), lc.Policy(), lc.Economics())
    tight = E.Appetite(expected_loss_lifetime=max(1e-9, 0.5 * s1["expected_loss_lifetime"]))
    r = E.search(m, tight, lc.Borrower(), lc.Policy(), lc.Economics(), rounding=1.0)
    small = E.evaluate(m, m.ceiling / 400, lc.Borrower(), lc.Policy(), lc.Economics())
    if small["expected_loss_lifetime"] <= tight.expected_loss_lifetime:
        assert r.sup > 0


def test_cash_is_applied_before_any_write_off(ngx) -> None:
    m = E.build(ngx, ContractTerms(annual_rate=0.25), LenderPolicy(), paths=PATHS, seed=11, cash=2e6,
                surface_paths=300)
    nopay = lc.Borrower(p_repay_maturity=0.0, p_refinance_maturity=0.0, p_paydown_refinance=0.0, p_cure_full=0.0,
                        p_cure_partial=0.0)
    s = E.evaluate(m, 1.5e6, nopay, lc.Policy(), lc.Economics())
    assert s["expected_loss_lifetime"] == 0.0          # the loan is smaller than the pledged cash
    assert s["reconciliation_max_error"] < 1e-9


def test_unsupported_tenor_is_rejected_not_truncated(ngx) -> None:
    with pytest.raises(ValueError, match="beyond the supported horizon"):
        _model(ngx, tenor_days=1095)


def test_execution_delay_changes_recovery(ngx) -> None:
    a = _model(ngx)
    b = _model(ngx, liquidation_delay_sessions=5)
    assert b.surf_mc.grace == a.surf_mc.grace + 5
    # The grids follow each model's own scenario support, so compare values at common states.
    ss, dd, qq = np.meshgrid([0.7, 1.0, 1.5, 2.5], [-1.5, 0.0, 1.0], [0.5, 1.0])
    va = a.surf_mc(ss.ravel(), dd.ravel(), qq.ravel(), np.zeros(ss.size), np.zeros(ss.size))
    vb = b.surf_mc(ss.ravel(), dd.ravel(), qq.ravel(), np.zeros(ss.size), np.zeros(ss.size))
    assert vb.mean() <= va.mean() + 1e-9


def test_long_data_gap_is_not_a_suspension() -> None:
    bars, d, k = [], date(2024, 1, 2), 0
    while len(bars) < 400:
        if d.weekday() < 5:
            k += 1
            if not (100 <= k < 300):                     # a 200-session coverage gap
                bars.append({"bar_date": d, "open": 10, "high": 10.1, "low": 9.9, "close": 10 + 0.001 * k,
                             "volume": 1e5, "volume_reported": True, "volume_source": "observed"})
        d += timedelta(days=1)
    _, audit, _ = classify("US", bars, None)
    assert audit.data_gap_spells == 1 and audit.suspected_suspension_spells == 0


def test_return_model_basis_and_decomposition_are_reported(ngx) -> None:
    m = _model(ngx)
    rm = next(iter(m.evidence.values()))["return_model"]
    assert "basis" in rm and "all_sessions_estimator" in rm
    for k in ("sigma_raw", "variance_ratio", "sigma_used", "effective_observations"):
        assert k in rm and k in rm["all_sessions_estimator"]
    assert rm["sigma_used"] == pytest.approx(rm["sigma_daily_used"])


def test_selective_maturity_default_sells_only_what_the_obligation_needs(ngx) -> None:
    m = _model(ngx)
    never = lc.Borrower(p_repay_maturity=0.0, p_refinance_maturity=0.0, p_paydown_refinance=0.0)
    b = 0.2 * m.value
    sel = E.evaluate(m, b, never, lc.Policy(monitoring="none", recovery="selective"), lc.Economics())
    full = E.evaluate(m, b, never, lc.Policy(monitoring="none", recovery="sell_all"), lc.Economics())
    assert sel["unresolved_paths"] == 0 and sel["reconciliation_max_error"] < 1e-9
    assert sel["borrower_execution_cost"] < 0.5 * full["borrower_execution_cost"]
    assert sel["expected_loss_lifetime"] <= full["expected_loss_lifetime"] + 2 * (full["expected_loss_se"] or 0) + 1e-9


def test_profiles_and_incidence(ngx) -> None:
    m = _model(ngx)
    pols = {"selected": lc.Policy(), **E.comparator_policies()}
    pr = E.profiles(m, {"recommended": 0.2 * m.value, "requested": 0.4 * m.value, "institutional_ceiling": m.ceiling},
                    lc.Borrower(), pols, lc.Economics(), approved=0.2 * m.value)
    assert pr["requested"]["hypothetical"] and not pr["recommended"]["hypothetical"]
    assert pr["requested"]["amount"] == pytest.approx(0.4 * m.value)          # never capped
    for k in E.PROFILE_KEYS:                                                     # no silently null field
        if k not in ("p_avoidable_intervention", "share_of_calls_avoidable", "loss_share_by_cause",
                     "p_sale_window_capped"):
            assert k in pr["requested"]["policies"]["selected"], k
    for label in ("recommended", "requested", "institutional_ceiling"):
        sel = pr[label]["policies"]["selected"]
        inc = sel["incidence"]
        for ev in ("warning", "escalation", "formal_call", "recovery_order", "first_sale", "full_recovery", "loss"):
            row = inc[ev]
            assert row["5_sessions"] <= row["1_month"] <= row["3_months"] <= row["ever"] + 1e-12
            assert (row["paths_with_event"] + row["paths_without_event_censored"]
                + row["paths_without_event_closed"]) == PATHS
        assert inc["first_sale"]["ever"] <= inc["recovery_order"]["ever"] + 1e-12
        assert set(pr[label]["policies"]) == set(pols)
    assert pr["requested"]["policies"]["selected"]["p_margin_call"] >= pr["recommended"]["policies"]["selected"][
        "p_margin_call"] - 1e-12


def test_upper_limit_does_not_restrict_sales(ngx) -> None:
    from app.rc2.v3.scenarios import simulate
    m = _model(ngx)
    sc = simulate(m.ins, 400, 60, np.random.default_rng(3), limit_volume="zero")
    un = simulate(m.ins, 400, 60, np.random.default_rng(3), limit_volume="unrestricted")
    up = sc.lock & ~sc.lock_dn
    assert np.array_equal(sc.volume[up], un.volume[up])            # an upper-limit close never restricts a sale
    assert (sc.volume[sc.lock_dn] == 0).all()                      # the v0.3 rule, kept only as a comparator
    assert sc.lock_dn.any() and (un.volume[un.lock_dn & ~un.susp] > 0).any()
    em = simulate(m.ins, 400, 60, np.random.default_rng(3), limit_volume="empirical")
    assert "limit_down_volume_basis" in em.meta


def test_limit_events_have_denominators(ngx) -> None:
    m = _model(ngx)
    a = next(iter(m.audits.values()))
    assert a["limit_events_traded"] <= a["traded_return_pairs"]
    assert a["limit_events_traded"] <= a["limit_events"]
    assert a["limit_down_traded"] + a["limit_up_traded"] == a["limit_events_traded"]


def test_independent_verification(ngx) -> None:
    m = _model(ngx)
    v = E.verify_independent(m, 0.1 * m.value, E.Appetite(), lc.Borrower(), lc.Policy(), lc.Economics(), seeds=(1, 2))
    assert len(v["runs"]) == 2 and len({r["seed"] for r in v["runs"]}) == 2
    assert "expected_loss_lifetime" in v["pooled"] and "p_first_call_5_sessions" in v["pooled"]
    assert all(r["seed"] != m.seed for r in v["runs"])
