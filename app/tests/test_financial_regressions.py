"""Permanent financial regression tests (review #71, gate #69, founder decisions on PR #70).

Each test guards a previously approved or validated financial requirement so that it cannot
silently regress in a later methodology. The requirement each test protects is recorded in
``docs/governance/REQUIREMENTS_TRACEABILITY.md``. Do not relax a test to make a new
methodology pass: fix the methodology, or record a reviewed, approved decision first.

The lifecycle tests are deterministic: one path, prices set explicitly, executable volume
explicit, and recovery surfaces with stated constant recoverability, so every number can be
checked by hand.
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pytest

from app.rc2.contract import ContractTerms
from app.rc2.v3 import lifecycle as lc
from app.rc2.v3.market import VolumeModel
from app.rc2.v3.recovery import RecoverySurface
from app.rc2.v3.scenarios import Instrument, Scenarios

H = 60


def _ins(price: float = 1.0, extra: float = 0.0, part: float = 1.0, median: float = 1e12, key: str = "A") -> Instrument:
    vm = VolumeModel("observed", 500, median, 0.0, 0.0, 0.0, 0.8)
    return Instrument(key, None, vm, None, 0.0, 5.0, price, 0.0, extra, part)


def _sc(levels: list[list[float]], volume: float | list[float] = 1e12, horizon: int = H) -> Scenarios:
    """levels[j] = price multiplier path for instrument j (padded with its last value)."""
    n = len(levels)
    lv = np.ones((1, horizon + 1, n))
    for j, path in enumerate(levels):
        p = list(path) + [path[-1]] * (horizon + 1 - len(path))
        lv[0, :, j] = p[: horizon + 1]
    vols = volume if isinstance(volume, list) else [volume] * n
    vol = np.ones((1, horizon + 1, n)) * np.array(vols)
    z = np.zeros((1, horizon + 1, n), dtype=bool)
    return Scenarios(lv, np.full((1, horizon + 1, n), 1e-6), vol, z.copy(), z.copy(), np.zeros((1, horizon + 1, n)),
                     horizon, True, z.copy(), {}, np.zeros((1, horizon + 1, n)))


def _surface(frac: float, delay: int) -> RecoverySurface:
    gs, gd, gq = np.array([0.5, 1.0, 2.0]), np.array([-1.0, 0.0, 1.0]), np.array([0.25, 0.5, 1.0])
    return RecoverySurface(gs, gd, gq, np.full((2, 3, 3, 3), frac), delay, 0.99, 1, 0.0, {"sd_x": [1.0, 1.0],
                                                                                         "horizon": 120})


def _never_cure(**kw: float) -> lc.Borrower:
    return lc.Borrower(p_miss_payment=0.0, p_cure_full=0.0, p_cure_partial=0.0, p_repay_maturity=1.0,
                       p_refinance_maturity=0.0, p_paydown_refinance=0.0, **kw)  # type: ignore[arg-type]


def _draws() -> dict[str, np.ndarray]:
    return {"pay": np.ones((1, 130)), "call": np.ones((1, 64)), "mat": np.zeros(1)}


def _contract(**kw: object) -> ContractTerms:
    base = {"annual_rate": 0.0, "tenor_days": 70, "settlement_days": 1, "margin_call_grace_sessions": 1}
    base.update(kw)
    return ContractTerms(**base)  # type: ignore[arg-type]


def _run(sc: Scenarios, ins: list[Instrument], qty: list[float], debt: float, c: ContractTerms, policy: lc.Policy,
         borrower: lc.Borrower | None = None, cash: float = 0.0, surfaces: dict[int, RecoverySurface] | None = None,
         settle: int = 1, max_sale_sessions: int = 120) -> lc.LifecycleResult:
    return lc.run(sc, ins, np.array(qty, dtype=float), cash, debt, c, borrower or _never_cure(), policy,
                  lc.Economics(servicing_rate=0.0, recovery_cost_rate=0.0), settle, 0.0, surfaces,
                  np.full(len(ins), 1e-6), _draws(), max_sale_sessions=max_sale_sessions, trace_paths=[0])


def _conventional(restore: float = 0.5, maint: float = 0.75) -> lc.Policy:
    return lc.Policy(monitoring="conventional", maintenance_ltv=maint, restore_ltv=restore)


def _first(trace: list[dict], cond) -> dict | None:  # type: ignore[no-untyped-def]
    return next((r for r in trace if cond(r)), None)


# --- #71 §2: collateral-funded restoration solves on the residual (ADR-007/008, PR #59) -----------

def test_collateral_funded_restoration_sells_for_the_residual_not_the_external_cure() -> None:
    """V=100, debt=80, target LTV 50%: an external cure is 30, but a collateral-funded cure must
    sell about 60 (selling 30 leaves debt 50 on collateral 70, LTV 71.4%)."""
    r = _run(_sc([[1.0]]), [_ins()], [100.0], 80.0, _contract(), _conventional())
    tr = r.details["trace"][0]
    after = _first(tr, lambda x: x["status"] == 0 and x["sold_net_cum"] > 0 and x["pending_proceeds"] == 0)
    assert after is not None, "the loan must be restored and return to performing"
    sold = after["sold_net_cum"]
    assert sold >= 60.0 - 1e-6          # never the external-cure amount of 30
    # The validated selective buffer (price risk, floor 2%) sizes on 98% of the expected proceeds:
    # 80 - 0.98 S <= 0.5 (100 - S)  =>  S = 30 / 0.48 = 62.5
    assert 30 / 0.48 - 1e-9 <= sold <= 30 / 0.48 * (1 + 1e-4)    # smallest restoring sale, never less
    assert after["debt"] / after["value"] <= 0.5 + 1e-9          # restoration verified on the residual
    assert r.loss[0] == 0.0 and r.restoration_failed[0] == 0


def test_restoration_on_a_diversified_residual_and_pledged_cash() -> None:
    ins = [_ins(1.0, key="A"), _ins(2.0, key="B")]
    r = _run(_sc([[1.0], [1.0]]), ins, [50.0, 25.0], 85.0, _contract(), _conventional(), cash=10.0)
    tr = r.details["trace"][0]
    after = _first(tr, lambda x: x["status"] == 0 and x["sold_net_cum"] > 0 and x["pending_proceeds"] == 0)
    assert after is not None
    assert after["debt"] / (after["value"] + after["cash"]) <= 0.5 + 1e-9
    h = np.array(after["holdings"])
    assert h[0] / 50.0 == pytest.approx(h[1] / 25.0, rel=1e-9)   # pro-rata residual


def test_interest_and_costs_are_included_and_restoration_is_verified_after_settlement() -> None:
    ins = [_ins(extra=0.01)]
    c = _contract(annual_rate=0.25)
    r = _run(_sc([[1.0]]), ins, [100.0], 80.0, c, _conventional())
    tr = r.details["trace"][0]
    fill_day = _first(tr, lambda x: x["sold_net_cum"] > 0)
    assert fill_day is not None
    assert fill_day["pending_proceeds"] > 0                      # proceeds not yet applied on the fill day
    assert fill_day["debt"] > 79.0                               # debt unchanged until settlement
    settled = tr[tr.index(fill_day) + 1]
    assert settled["pending_proceeds"] == 0 and settled["debt"] < fill_day["debt"] - 50
    assert settled["status"] == 0 and settled["debt"] / settled["value"] <= 0.5 + 1e-9
    assert r.reconciliation_error < 1e-12


def test_partial_fills_keep_the_loan_in_recovery_until_the_last_fill_settles() -> None:
    sc = _sc([[1.0]], volume=10.0)                               # participation 1 x 10 shares per session
    r = _run(sc, [_ins(median=10.0)], [100.0], 80.0, _contract(), _conventional())
    tr = r.details["trace"][0]
    fills = [x for x in tr if x["status"] == 4]
    assert len(fills) >= 6                                       # about 63 shares at 10 per session
    done = _first(tr, lambda x: x["status"] == 0 and x["sold_net_cum"] > 0)
    assert done is not None and done["pending_proceeds"] == 0
    assert done["debt"] / done["value"] <= 0.5 + 1e-9


def test_execution_delay_postpones_the_first_sale() -> None:
    a = _run(_sc([[1.0]]), [_ins()], [100.0], 80.0, _contract(), _conventional())
    b = _run(_sc([[1.0]]), [_ins()], [100.0], 80.0, _contract(liquidation_delay_sessions=3), _conventional())
    assert b.first["first_sale"][0] == a.first["first_sale"][0] + 3
    assert b.first["formal_call"][0] == a.first["formal_call"][0]


def test_insufficient_recovery_goes_to_full_recovery_and_reconciles_unsold_collateral() -> None:
    # Price falls to 0.5 and nothing can be sold: restoration is infeasible; full recovery
    # finds no volume; at the end of the window the claim is written off and the unsold
    # collateral is reported (held by the lender, not counted as recovered).
    sc = _sc([[1.0, 1.0, 0.5]], volume=0.0)
    r = _run(sc, [_ins(median=1e-9)], [100.0], 60.0, _contract(), _conventional(), max_sale_sessions=10)
    assert r.first["full_recovery"][0] >= 0
    assert r.loss[0] == pytest.approx(60.0, rel=1e-9)
    assert r.unsold_at_window_end[0] == pytest.approx(50.0, rel=1e-9)
    assert r.retained_value[0] == 0.0
    assert r.reconciliation_error < 1e-12


def test_market_recovery_during_an_order_does_not_imply_restoration_without_verification() -> None:
    # The planned sale fills, then the price falls before settlement: verification on the
    # residual fails and the loan moves to full recovery (no chasing), instead of resuming.
    sc = _sc([[1.0, 1.0, 1.0, 1.0, 0.3]])
    r = _run(sc, [_ins()], [100.0], 80.0, _contract(), _conventional())
    tr = r.details["trace"][0]
    assert not any(x["status"] == 0 and x["t"] >= 4 and x["debt"] / max(x["value"], 1e-12) > 0.5 + 1e-9
                   for x in tr if x["value"] > 0)


# --- Founder decisions (PR #70): five-stage policy, no fixed timer as the trigger -------------

def _cri_surfaces(c: ContractTerms, pol: lc.Policy, fr: dict[str, float]) -> dict[int, RecoverySurface]:
    d = pol.delays(c)
    return {d[k]: _surface(v, d[k]) for k, v in fr.items()}


def test_debt_above_warning_but_below_maintenance_is_advisory_not_a_call() -> None:
    c = _contract()
    pol = lc.Policy()
    fr = {"urgent": 0.95, "call_and_grace": 0.9, "next_observation": 0.85, "escalation": 0.8, "warning": 0.6}
    r = _run(_sc([[1.0]]), [_ins()], [100.0], 70.0, c, pol, surfaces=_cri_surfaces(c, pol, fr))
    assert r.first["warning"][0] >= 0                          # above the warning level (60)
    assert r.first["formal_call"][0] < 0                       # below the call level (85)
    assert r.first["first_sale"][0] < 0


def test_volatility_only_change_moves_stage_without_price_change() -> None:
    # Same price, the call surface is lower in a high-volatility state: only the state changes.
    c = _contract()
    pol = lc.Policy()
    d = pol.delays(c)
    gs, gd, gq = np.array([0.5, 1.0, 2.0]), np.array([-1.0, 0.0, 1.0]), np.array([0.25, 0.5, 1.0])
    tab = np.ones((2, 3, 3, 3))
    tab[:, 0:2] = 0.95
    tab[:, 2] = 0.5                                            # recoverability falls when volatility doubles
    surfs = {v: RecoverySurface(gs, gd, gq, tab.copy(), v, 0.99, 1, 0.0, {"sd_x": [1.0], "horizon": 120})
             for v in d.values()}
    sc = _sc([[1.0]])
    sc.sigma[0, 10:] = 2e-6                                    # volatility doubles at session 10
    r = lc.run(sc, [_ins()], np.array([100.0]), 0.0, 70.0, c, _never_cure(), pol, lc.Economics(), 1, 0.0, surfs,
               np.array([1e-6]), _draws(), trace_paths=[0])
    assert r.first["formal_call"][0] == 10


def test_open_call_is_cancelled_when_the_market_restores_the_loan_and_no_sale_on_timer_alone() -> None:
    c = _contract(margin_call_grace_sessions=3)
    pol = lc.Policy()
    fr = {"urgent": 0.95, "call_and_grace": 0.9, "next_observation": 0.85, "escalation": 0.8, "warning": 0.6}
    sc = _sc([[1.0, 0.9, 1.2]])                                # call at session 1, price recovers at 2
    r = _run(sc, [_ins()], [100.0], 80.0, c, pol, surfaces=_cri_surfaces(c, pol, fr))
    assert r.first["formal_call"][0] == 1
    assert r.first["first_sale"][0] < 0                        # the call is cancelled: no forced sale


def test_urgent_recovery_requires_contractual_authority() -> None:
    fr = {"urgent": 0.95, "call_and_grace": 0.5, "next_observation": 0.45, "escalation": 0.4, "warning": 0.3}
    pol = lc.Policy()
    c_yes = _contract(margin_call_grace_sessions=5)
    c_no = _contract(margin_call_grace_sessions=5, immediate_recovery_allowed=False)
    a = _run(_sc([[1.0]]), [_ins()], [100.0], 60.0, c_yes, pol, surfaces=_cri_surfaces(c_yes, pol, fr))
    b = _run(_sc([[1.0]]), [_ins()], [100.0], 60.0, c_no, pol, surfaces=_cri_surfaces(c_no, pol, fr))
    assert a.first["recovery_order"][0] == a.first["formal_call"][0]        # urgent, same session
    assert b.first["recovery_order"][0] == b.first["formal_call"][0] + 5     # grace right respected


def test_restoration_level_is_not_a_new_origination_ltv() -> None:
    c = _contract()
    pol = lc.Policy()
    fr = {"urgent": 0.95, "call_and_grace": 0.9, "next_observation": 0.85, "escalation": 0.8, "warning": 0.6}
    r = _run(_sc([[1.0, 0.9]]), [_ins()], [100.0], 80.0, c, pol, surfaces=_cri_surfaces(c, pol, fr))
    tr = r.details["trace"][0]
    after = _first(tr, lambda x: x["status"] == 0 and x["sold_net_cum"] > 0 and x["pending_proceeds"] == 0)
    assert after is not None
    ltv = after["debt"] / after["value"]
    # Escalation-clear level 0.8 of the residual (V=90 after the fall), with the 2% buffer:
    # 80 - 0.98 S = 0.8 (90 - S) => S = 8 / 0.18; never a new origination LTV (0.8 x 0.8 = 64%).
    s_ = 8 / 0.18
    assert ltv == pytest.approx((80 - s_) / (90 - s_), rel=1e-4)
    assert ltv <= 0.8 + 1e-9


# --- Contract terms -------------------------------------------------------------------------

def test_refinancing_not_allowed_means_no_refinancing_at_maturity() -> None:
    b = lc.Borrower(p_miss_payment=0.0, p_repay_maturity=0.0, p_refinance_maturity=1.0, p_paydown_refinance=0.0)
    d = {"pay": np.ones((1, 130)), "call": np.ones((1, 64)), "mat": np.full(1, 0.5)}
    for allowed, expect in ((True, 1), (False, 3)):
        c = _contract(refinancing_allowed=allowed)
        r = lc.run(_sc([[1.0]]), [_ins()], np.array([100.0]), 0.0, 30.0, c, b, lc.Policy(monitoring="none"),
                   lc.Economics(), 1, 0.0, {}, np.array([1e-6]), d)
        assert r.maturity_outcome[0] == expect


def test_independent_cash_flow_case_prepaid_fee_financed() -> None:
    # 1-year prepaid at 10%, 2% fee financed: disbursed = B - fee - prepaid; repaid at maturity.
    c = ContractTerms(annual_rate=0.10, tenor_days=365, interest_treatment="prepaid", upfront_fee_rate=0.02,
                      fee_financed=True, settlement_days=1)
    b = lc.Borrower(p_miss_payment=0.0, p_repay_maturity=1.0)
    r = lc.run(_sc([[1.0]], horizon=300), [_ins()], np.array([100.0]), 0.0, 40.0, c, b,
               lc.Policy(monitoring="none"), lc.Economics(), 1, 0.0, {}, np.array([1e-6]),
               {"pay": np.ones((1, 130)), "call": np.ones((1, 64)), "mat": np.zeros(1)})
    assert r.cash_disbursed == pytest.approx(40.0 - 0.8 - 4.0)
    assert r.loss[0] == 0.0 and r.maturity_outcome[0] == 0
    assert r.fees_received[0] == pytest.approx(0.8 + 4.0, rel=1e-9)   # fee repaid with principal + prepaid interest
    assert r.principal_received[0] == pytest.approx(40.0 - 0.8, rel=1e-9)


def test_point_in_time_settlement_is_not_the_static_profile() -> None:
    from app.markets.profiles import NGX
    from app.rc2.settlement import settlement_days
    assert settlement_days("NGX", date(2026, 7, 7)) == 1
    assert settlement_days("NGX", date(2025, 9, 1)) == 3
    assert settlement_days("NGX", date(2026, 1, 15)) == 2
    assert NGX.settlement_days != settlement_days("NGX", date(2026, 7, 7))   # the static profile is stale


# --- Appetite: the five-session safeguard --------------------------------------------------

def test_excessive_first_week_call_probability_fails_even_with_low_expected_loss() -> None:
    from app.rc2.v3.engine import Appetite
    a = Appetite()
    s = {"expected_loss_lifetime": 0.0, "expected_loss_se": 0.0, "p_first_call_5_sessions": 0.2, "paths": 1000}
    chk = a.check(s)
    assert chk["expected_loss_lifetime"]["ok"] and not chk["p_first_call_5_sessions"]["ok"]
    assert a.p_first_call_5_sessions == 0.05       # research reference carried from v0.2, configurable


def test_decision_never_substitutes_a_comparator_policy() -> None:
    import inspect

    from app.rc2.v3 import engine as E
    src = inspect.getsource(E.decision)
    assert "candidate_policies" not in src and "best_name" not in src
    assert not hasattr(E, "candidate_policies")
    for name, pol in E.comparator_policies().items():
        assert pol.monitoring != "cri", name


def test_open_restoration_order_is_topped_up_when_the_market_moves_against_it() -> None:
    # 10 shares sell per session; the price falls 10% after the first fills. Re-planning on the
    # residual after open orders and pending proceeds must enlarge the order.
    path = [1.0, 1.0, 1.0, 1.0, 0.9]
    r = _run(_sc([path], volume=10.0), [_ins(median=10.0)], [100.0], 80.0, _contract(), _conventional())
    tr = r.details["trace"][0]
    planned = next(x for x in tr if x["status"] == 4)
    total_planned = planned["open_order"][0] + (100.0 - planned["holdings"][0])
    after_drop = next(x for x in tr if x["t"] == 4)
    total_after = after_drop["open_order"][0] + (100.0 - after_drop["holdings"][0])
    assert total_after > total_planned + 1e-6
    done = _first(tr, lambda x: x["status"] == 0 and x["sold_net_cum"] > 0 and x["pending_proceeds"] == 0)
    assert done is not None and done["debt"] / done["value"] <= 0.5 + 1e-9


def test_attribution_switch_reproduces_the_v03_defect_and_is_never_a_default() -> None:
    # The labelled attribution switch must reproduce the defect exactly (sale of the external
    # cure, 30, leaving LTV 71.4% while the loan returns to performing), and must be off by default.
    assert lc.Policy().legacy_v03_restoration is False
    pol = lc.Policy(monitoring="conventional", maintenance_ltv=0.75, restore_ltv=0.5, legacy_v03_restoration=True)
    r = _run(_sc([[1.0]]), [_ins()], [100.0], 80.0, _contract(), pol)
    tr = r.details["trace"][0]
    after = _first(tr, lambda x: x["status"] == 0 and x["sold_net_cum"] > 0 and x["pending_proceeds"] == 0)
    assert after is not None and after["sold_net_cum"] == pytest.approx(30.0, rel=1e-9)
    assert after["debt"] / after["value"] == pytest.approx(50 / 70, rel=1e-9)


def test_monitoring_an_open_call_models_its_remaining_grace() -> None:
    c = _contract(margin_call_grace_sessions=3)
    pol = lc.Policy()
    fr = {"urgent": 0.95, "call_and_grace": 0.9, "next_observation": 0.85, "escalation": 0.8, "warning": 0.6}
    s = _cri_surfaces(c, pol, fr)
    base = lc.run(_sc([[1.0]]), [_ins()], np.array([100.0]), 0.0, 88.0, c, _never_cure(), pol,
                  lc.Economics(), 1, 0.0, s, np.array([1e-6]), _draws())
    opened = lc.run(_sc([[1.0]]), [_ins()], np.array([100.0]), 0.0, 88.0, c, _never_cure(), pol,
                    lc.Economics(), 1, 0.0, s, np.array([1e-6]), _draws(), open_call_age=2)
    assert base.first["formal_call"][0] == 1 and base.first["recovery_order"][0] == 4
    assert opened.first["formal_call"][0] == 0
    assert opened.first["recovery_order"][0] == 1               # 2 of 3 grace sessions elapsed: due next session
    # Below the call level at grace end, an open call closes without a sale (no sale on the timer alone).
    safe = lc.run(_sc([[1.0]]), [_ins()], np.array([100.0]), 0.0, 84.0, c, _never_cure(), pol,
                  lc.Economics(), 1, 0.0, s, np.array([1e-6]), _draws(), open_call_age=2)
    assert safe.first["recovery_order"][0] < 0


def test_common_randomness_across_process_variants() -> None:
    from app.rc2.v3.scenarios import simulate
    ins = [_ins()]
    import numpy as _np
    est = type("E", (), {})()
    est.residuals = _np.random.default_rng(0).standard_normal(300)
    est.returns = est.residuals * 0.02
    est.dates = [date(2024, 1, 1)] * 300
    est.dates = [date.fromordinal(738000 + k) for k in range(300)]
    est.tail_weight = 0.5
    est.sigma_used = 0.02
    est.variance_ratio = 1.0
    ins = [Instrument("A", est, ins[0].vol, None, 0.01, 5.0, 1.0, 0.0, 0.0, 1.0)]
    a = simulate(ins, 50, 30, np.random.default_rng(9))
    b = simulate(ins, 50, 30, np.random.default_rng(9), z_mode="raw")       # skips the tail-swap draws
    assert np.array_equal(a.susp, b.susp)                       # suspension stream unaffected by the variant


def test_replay_shorter_than_the_term_censors_instead_of_maturing() -> None:
    c = _contract(tenor_days=365)
    r = lc.run(_sc([[1.0]], horizon=60), [_ins()], np.array([100.0]), 0.0, 30.0, c, _never_cure(),
               lc.Policy(monitoring="none"), lc.Economics(), 1, 0.0, {}, np.array([1e-6]), _draws(),
               censor_at_horizon=True)
    assert r.details["censored"].all() and r.maturity_outcome[0] == 9 and r.loss[0] == 0.0
    assert r.reconciliation_error < 1e-12
