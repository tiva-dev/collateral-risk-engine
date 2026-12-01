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
    """Constant-recoverability surfaces at every delay the policy needs. Remaining-grace delays
    L+k fall linearly from the urgent to the call-and-grace value; waits beyond the grace take
    the next-observation value. The named values in ``fr`` take precedence."""
    d = pol.delays(c)
    g = int(c.margin_call_grace_sessions)
    out: dict[int, RecoverySurface] = {}
    for k in range(1, g + 1):
        v = fr["urgent"] + (fr["call_and_grace"] - fr["urgent"]) * k / g
        out[d[f"grace_{k}"]] = _surface(v, d[f"grace_{k}"])
    for w in pol.wait_grid:
        out[d[f"wait_{w}"]] = _surface(fr["next_observation"], d[f"wait_{w}"])
    out.update({d[k]: _surface(v, d[k]) for k, v in fr.items()})
    return out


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
    # 1-year prepaid at 10%, 2% fee financed. The fee rate applies to the cash principal
    # (directive section 7: one accounting model): obligation 40 = principal 39.22 x 1.02
    # (fee 0.78, rounded to the cent); prepaid interest 10% of the obligation = 4.00;
    # disbursed = principal - prepaid. (The earlier convention charged 2% of the obligation,
    # i.e. a fee on the fee.)
    c = ContractTerms(annual_rate=0.10, tenor_days=365, interest_treatment="prepaid", upfront_fee_rate=0.02,
                      fee_financed=True, settlement_days=1)
    b = lc.Borrower(p_miss_payment=0.0, p_repay_maturity=1.0)
    r = lc.run(_sc([[1.0]], horizon=300), [_ins()], np.array([100.0]), 0.0, 40.0, c, b,
               lc.Policy(monitoring="none"), lc.Economics(), 1, 0.0, {}, np.array([1e-6]),
               {"pay": np.ones((1, 130)), "call": np.ones((1, 64)), "mat": np.zeros(1)})
    assert r.cash_disbursed == pytest.approx(39.22 - 4.0)
    assert r.loss[0] == 0.0 and r.maturity_outcome[0] == 0
    assert r.fees_received[0] == pytest.approx(0.78 + 4.0, rel=1e-9)   # fee repaid with principal + prepaid interest
    assert r.principal_received[0] == pytest.approx(39.22, rel=1e-9)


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


# --- #71 review A: execution continuity (F1.1-F1.4) -----------------------------------------

def _adverse_jump(legacy: bool, decline: bool = False) -> lc.LifecycleResult:
    # Restoration order working at 10 shares per session, then a 30% gap down makes restoration
    # infeasible and escalates to full recovery. Latency L=2 makes any scheduling gap visible.
    path = [1.0, 1.0, 1.0] + [1.0] * 4 + [0.7]
    if decline:                                              # the market keeps falling after the gap
        path += [0.7 * 0.95 ** k for k in range(1, 12)]
    c = _contract(liquidation_delay_sessions=2)
    pol = lc.Policy(monitoring="conventional", maintenance_ltv=0.75, restore_ltv=0.5, legacy_v031_scheduler=legacy)
    return _run(_sc([path], volume=10.0), [_ins(median=10.0)], [100.0], 80.0, c, pol)


def test_escalation_keeps_executable_orders_filling() -> None:
    r = _adverse_jump(legacy=False)
    tr = r.details["trace"][0]
    jump_t = next(x["t"] for x in tr if x["price"][0] < 0.8)
    sold = {x["t"]: x["sold_net_cum"] for x in tr}
    # The live order keeps filling in every session after the jump (no gap of 1+L sessions).
    for t in range(jump_t, jump_t + 4):
        assert sold[t + 1] > sold[t] - 1e-12 and sold[t + 1] > sold[t - 1]
    assert int(r.details["lost_executable_sessions"].sum()) == 0


def test_v031_scheduler_reproduces_the_gap_and_its_counterfactual_cost() -> None:
    new, old = _adverse_jump(legacy=False), _adverse_jump(legacy=True)
    assert int(old.details["lost_executable_sessions"].sum()) > 0          # the defect is reproduced
    assert int(new.details["lost_executable_sessions"].sum()) == 0         # and corrected
    tr = old.details["trace"][0]
    esc_t = next(x["t"] for x in tr if x["status"] == 5)
    sold = {x["t"]: x["sold_net_cum"] for x in tr}
    assert sold[esc_t + 1] == pytest.approx(sold[esc_t], abs=1e-12)          # the next session is lost
    # Counterfactual: when the market keeps falling, the lost sessions cost the lender.
    new_d, old_d = _adverse_jump(legacy=False, decline=True), _adverse_jump(legacy=True, decline=True)
    assert new_d.loss[0] < old_d.loss[0] - 1e-6
    assert new_d.sold_net[0] > old_d.sold_net[0] + 1e-6


def test_new_quantity_waits_for_latency_and_no_fill_uses_a_later_close() -> None:
    c = _contract(liquidation_delay_sessions=2)
    r = _run(_sc([[1.0]], volume=10.0), [_ins(median=10.0)], [100.0], 80.0, c, _conventional())
    tr = r.details["trace"][0]
    order_t = r.first["recovery_order"][0]
    first_fill = r.first["first_sale"][0]
    assert first_fill == order_t + 1 + 2                       # decided at the close of t, eligible t+1+L
    assert all(x["sold_net_cum"] == 0 for x in tr if x["t"] <= order_t + 2)


def test_sale_window_is_cumulative_and_pending_proceeds_count() -> None:
    # No volume after the first fill: the window, measured from the first order, ends and
    # the loan is closed with the unsold collateral reconciled; pending proceeds were applied.
    vol = [10.0]
    sc = _sc([[1.0]], volume=10.0)
    sc.volume[0, 5:] = 0.0
    r = _run(sc, [_ins(median=10.0)], [100.0], 80.0, _contract(), _conventional(), max_sale_sessions=8)
    del vol
    tr = r.details["trace"][0]
    start = r.first["recovery_order"][0]
    closed = next(x["t"] for x in tr if x["status"] == 9)
    assert closed <= start + 1 + 0 + 8 + 2 + 8 + 2              # restoration window, then the full-recovery window
    assert r.reconciliation_error < 1e-12 and r.unsold_at_window_end[0] > 0


# --- SRC-1 F3: one decision rule, exact remaining grace, prefix safe waiting ------------------

def test_urgent_rule_uses_the_exact_remaining_grace_delay_not_an_interpolation() -> None:
    # Recoverability is non-linear in the delay: adequate at L+1 and L+3 is not implied by
    # the end points. With 1 session of grace left, only R[L+1] matters.
    c = _contract(margin_call_grace_sessions=3)
    pol = lc.Policy()
    d = pol.delays(c)
    rd = {d["urgent"]: np.array([0.95]), d["grace_1"]: np.array([0.70]), d["grace_2"]: np.array([0.69]),
          d["grace_3"]: np.array([0.68]), d["next_observation"]: np.array([0.6]), d["escalation"]: np.array([0.5])}
    ob = np.array([0.75])
    dec = lc.cri_decision(ob, rd, d, np.array([True]), np.array([2]), 3, True, np.array([0.5]), np.array([0.4]))
    assert int(dec["remaining_grace"][0]) == 1
    assert bool(dec["urgent"][0])                                # 0.75 > R[L+1] = 0.70
    # A linear interpolation between R[L]=0.95 and R[L+3]=0.68 at 1/3 would give 0.86: no action.
    assert 0.95 + (0.68 - 0.95) * (1 / 3) > 0.75
    safe = lc.cri_decision(np.array([0.69]), rd, d, np.array([True]), np.array([2]), 3, True, np.array([0.5]),
                           np.array([0.4]))
    assert not bool(safe["urgent"][0])
    no_auth = lc.cri_decision(ob, rd, d, np.array([True]), np.array([2]), 3, False, np.array([0.5]), np.array([0.4]))
    assert not bool(no_auth["urgent"][0]) and int(no_auth["stage"][0]) == 3


def test_safe_wait_is_a_prefix_and_never_beyond_the_grid() -> None:
    c = _contract(margin_call_grace_sessions=3)
    pol = lc.Policy()
    d = pol.delays(c)
    vals = {"call_and_grace": 0.9, "wait_1": 0.88, "wait_2": 0.80, "wait_3": 0.86, "wait_5": 0.86,
            "wait_10": 0.86, "wait_21": 0.86, "wait_42": 0.86, "wait_63": 0.86}
    rd = {d[k]: np.array([v]) for k, v in vals.items()}
    # 0.85 is covered at wait 3+ but not at wait 2: the safe wait is 1 (a prefix), not 63.
    assert int(lc.safe_wait(np.array([0.85]), rd, d, pol.wait_grid)[0]) == 1
    assert int(lc.safe_wait(np.array([0.91]), rd, d, pol.wait_grid)[0]) == -1
    flat = {d[k]: np.array([0.9]) for k in vals}
    assert int(lc.safe_wait(np.array([0.5]), flat, d, pol.wait_grid)[0]) == max(pol.wait_grid)


def test_lifecycle_and_decision_function_agree_on_the_same_state() -> None:
    # The lifecycle's first observation (session 1, so the open call is one session older)
    # takes the action cri_decision gives for the same values.
    c = _contract(margin_call_grace_sessions=3)
    pol = lc.Policy()
    fr = {"urgent": 0.95, "call_and_grace": 0.9, "next_observation": 0.85, "escalation": 0.8, "warning": 0.6}
    s = _cri_surfaces(c, pol, fr)
    d = pol.delays(c)
    rd = {dd: np.array([float(s[dd].table.max()) * 100.0]) for dd in s}
    for debt, age, order in ((94.0, 0, 1), (88.0, 0, 3), (84.0, 2, -1)):
        r = lc.run(_sc([[1.0]]), [_ins()], np.array([100.0]), 0.0, debt, c, _never_cure(), pol, lc.Economics(),
                   1, 0.0, s, np.array([1e-6]), _draws(), open_call_age=age)
        dec = lc.cri_decision(np.array([debt]), rd, d, np.array([True]), np.array([age + 1]), 3, True,
                              np.array([80.0]), np.array([60.0]))
        assert bool(dec["urgent"][0]) == (order == 1)
        assert int(r.first["recovery_order"][0]) == order


# --- SRC-1 F4.3/F4.4: separated event profiles and honest censoring ---------------------------

def test_order_sale_liquidation_repayment_and_loss_are_separate_events() -> None:
    r = _adverse_jump(legacy=False, decline=True)
    inc = r.incidence()
    assert inc["full_recovery"]["report_name"] == "full_recovery_order"
    # Some recovery order precedes every sale (a restoration sale can precede the full-recovery
    # order: they are different events); liquidation never precedes a sale.
    o, s_, liq = r.first["recovery_order"], r.first["first_sale"], r.first["complete_liquidation"]
    assert (r.first["full_recovery"] >= 0).any() and (r.first["full_recovery"] != s_).any()
    assert ((s_ < 0) | (o <= s_)).all() and ((liq < 0) | (s_ <= liq)).all()
    # A closed path either settled in full or recorded a loss, never both.
    both = (r.first["settled_repayment"] >= 0) & (r.first["loss"] >= 0)
    assert not both.any()
    sm = r.summary()
    assert sm["p_in_term_sale"] + sm["p_maturity_sale"] >= sm["p_sale"] - 1e-12


def test_replay_suppresses_horizons_beyond_the_observed_history() -> None:
    c = _contract()
    pol = _conventional()
    sc = _sc([[1.0]], horizon=8)
    r = lc.run(sc, [_ins()], np.array([100.0]), 0.0, 50.0, c, _never_cure(), pol, lc.Economics(), 1, 0.0, {},
               np.array([1e-6]), _draws(), censor_at_horizon=True)
    inc = r.incidence()
    assert inc["formal_call"]["5_sessions"] is not None
    assert inc["formal_call"]["1_month"] is None and inc["formal_call"]["ever"] is None
    assert inc["formal_call"]["paths_without_event_censored"] == r.paths


def test_vectorised_surface_interpolation_equals_the_nested_reference() -> None:
    from app.rc2.v3.recovery import CARRY_GRID, DX_GRID, Q_GRID, S_GRID, stack_eval
    rng = np.random.default_rng(1)
    with_c = RecoverySurface(S_GRID, DX_GRID, Q_GRID, rng.uniform(0.3, 1, (2, CARRY_GRID.size, S_GRID.size,
                                                                          DX_GRID.size, Q_GRID.size)),
                             1, 0.99, 1, 0.0, {}, CARRY_GRID)
    no_c = RecoverySurface(S_GRID, DX_GRID, Q_GRID, rng.uniform(0.3, 1, (2, S_GRID.size, DX_GRID.size, Q_GRID.size)),
                           1, 0.99, 1, 0.0, {})
    m = 400
    s, dx = np.exp(rng.uniform(-1, 2, m)), rng.uniform(-4, 4, m)
    q, su, c = rng.uniform(0, 1.2, m), rng.choice([0.0, 0.3, 1.0], m), rng.uniform(-3, 1.5, m)
    assert np.abs(with_c(s, dx, q, su, c) - with_c._call_nested(s, dx, q, su, c)).max() < 1e-12
    assert np.abs(no_c(s, dx, q, su) - no_c._call_nested(s, dx, q, su)).max() < 1e-12
    assert np.abs(stack_eval([with_c, with_c], s, dx, q, su, c)[1] - with_c._call_nested(s, dx, q, su, c)).max() < 1e-12
    # Positive outstanding carry (a limit-up close or a suspension during a rise) is tabulated,
    # not clipped to zero, and lies inside the domain up to the grid maximum.
    assert CARRY_GRID.min() < 0 < CARRY_GRID.max()
    one = np.ones(1)
    assert with_c.in_domain(one, 0 * one, one, one, 0 * one, 0.4 * one)[0]
    assert not with_c.in_domain(one, 0 * one, one, one, 0 * one, (CARRY_GRID.max() + 0.5) * one)[0]


# --- Final acceptance: the approved origination rule ------------------------------------------

@pytest.mark.parametrize("cri, inst, want", [(0.80, 0.60, 0.60), (0.80, 0.50, 0.50), (0.50, 0.60, 0.50),
                                              (0.60, 0.60, 0.60), (0.00, 0.60, 0.00)])
def test_approved_ltv_is_the_minimum_of_cri_and_the_institutional_maximum(cri: float, inst: float,
                                                                           want: float) -> None:
    from app.rc2.v3 import engine as E
    assert E.approved_ltv(cri, inst) == pytest.approx(want)


class _ApModel:
    """Minimal model for ``engine.approve``: a market value and an institutional maximum."""

    def __init__(self, ceiling: float) -> None:
        self.ceiling, self.mv, self.value = ceiling, 100.0, 99.0


@pytest.mark.parametrize("cri, inst, want, binding", [
    (80.0, 60.0, 60.0, "institutional maximum"), (80.0, 50.0, 50.0, "institutional maximum"),
    (50.0, 60.0, 50.0, "risk appetite"), (60.0, 60.0, 60.0, "institutional maximum and risk appetite (equal)"),
    (0.0, 60.0, 0.0, "risk appetite")])
def test_approve_applies_the_ceiling_after_the_independent_cri_amount(monkeypatch: pytest.MonkeyPatch, cri: float,
                                                                      inst: float, want: float, binding: str) -> None:
    from app.rc2.v3 import engine as E
    monkeypatch.setattr(E, "evaluate", lambda *a, **k: {"expected_loss_lifetime": 0.0})
    ap = E.approve(_ApModel(inst), cri, E.Appetite(expected_loss_lifetime=0.01, p_first_call_5_sessions=None),
                   lc.Borrower(), lc.Policy(), lc.Economics(), rounding=1.0)
    assert ap["approved_amount"] == pytest.approx(want) and ap["binding_rule"] == binding
    assert ap["resolution"] is None


def test_approved_exposure_is_verified_not_assumed_feasible(monkeypatch: pytest.MonkeyPatch) -> None:
    # Non-monotone risk: 80 feasible (the CRI amount), 60 (the ceiling) infeasible, 55 feasible.
    from app.rc2.v3 import engine as E
    feasible = {80.0: 0.0, 60.0: 0.05, 55.0: 0.0}
    monkeypatch.setattr(E, "evaluate", lambda m, b, *a, **k: {"expected_loss_lifetime": feasible.get(round(b, 6),
                                                                                                        0.05 if 55 < b < 65 else 0.0)})
    ap = E.approve(_ApModel(60.0), 80.0, E.Appetite(expected_loss_lifetime=0.01, p_first_call_5_sessions=None),
                   lc.Borrower(), lc.Policy(), lc.Economics(), rounding=1.0)
    assert ap["resolution"] is not None and ap["approved_amount"] <= 55.0 + 1e-9


def test_one_accounting_model_for_the_same_verified_obligation() -> None:
    """Directive §7: the contract helper, the lifecycle simulator and product booking use one
    drawdown model; the debt never exceeds the verified obligation."""
    from decimal import Decimal

    from app.rc2.accounting import drawdown
    from app.rc2.contract import ContractTerms, disbursement
    fin = ContractTerms(upfront_fee_rate=0.02, fee_financed=True)
    d = drawdown(fin, 102_000_000)
    assert d.obligation == Decimal("102000000.00")                   # the debt is the verified obligation
    assert d.cash_principal == Decimal("100000000.00") and d.financed_fee == Decimal("2000000.00")
    assert d.cash_disbursed == Decimal("100000000.00") and d.cash_fee == 0
    assert disbursement(fin, 102_000_000) == d.as_dict()             # the contract helper is the same model
    cash = drawdown(ContractTerms(upfront_fee_rate=0.02), 100_000_000)
    assert cash.obligation == cash.cash_principal == Decimal("100000000.00") and cash.cash_fee == Decimal("2000000.00")
    pre = drawdown(ContractTerms(interest_treatment="prepaid", tenor_days=365, annual_rate=0.2), 100_000_000)
    assert pre.prepaid_interest == Decimal("20000000.00") and pre.cash_disbursed == Decimal("80000000.00")
    assert abs(pre.funded_share - 0.8) < 1e-12
    odd = drawdown(fin, 1_000_000.005)                                # cent rounding, half-even
    assert odd.obligation == Decimal("1000000.00") and odd.cash_principal + odd.financed_fee == odd.obligation


def test_lifecycle_and_booking_share_the_drawdown_model() -> None:
    import inspect

    from app.product import service
    from app.rc2.v3 import lifecycle
    assert "drawdown(c, B)" in inspect.getsource(lifecycle.run)
    src = inspect.getsource(service.book_loan)
    assert "drawdown(c, amount)" in src and '"principal": amt,' in src and "amt + (fee" not in src


def test_net_economic_cash_flow_counts_cash_actually_advanced_f16_f32() -> None:
    # F15/F16: verified obligation 100 with a 10% financed fee: cash advanced 90.91, fee 9.09.
    # Repaid in full at maturity with no interest: the lender's net cash is +9.09 (the fee),
    # not 0 (v0.4.0 subtracted the obligation instead of the cash advanced).
    c = ContractTerms(annual_rate=0.0, tenor_days=91, upfront_fee_rate=0.10, fee_financed=True, settlement_days=1)
    b = lc.Borrower(p_miss_payment=0.0, p_repay_maturity=1.0)
    r = lc.run(_sc([[1.0]], horizon=200), [_ins()], np.array([1000.0]), 0.0, 100.0, c, b,
               lc.Policy(monitoring="none"), lc.Economics(servicing_rate=0.0), 1, 0.0, {}, np.array([1e-6]),
               {"pay": np.ones((1, 130)), "call": np.ones((1, 64)), "mat": np.zeros(1)})
    s = r.summary()
    assert r.cash_disbursed == pytest.approx(90.91)
    assert s["net_economic_cash_flow"] == pytest.approx(9.09, abs=1e-6)
    assert s["return_on_assets_annualised"] == pytest.approx(9.09 / 90.91 / (r.term_sessions / 252.0), rel=1e-6)
    # F32: no return on capital without an institution-defined capital basis.
    assert s["return_on_capital_annualised"] is None
    r2 = lc.run(_sc([[1.0]], horizon=200), [_ins()], np.array([1000.0]), 0.0, 100.0, c, b,
                lc.Policy(monitoring="none"), lc.Economics(servicing_rate=0.0, capital_ratio=0.1), 1, 0.0, {},
                np.array([1e-6]), {"pay": np.ones((1, 130)), "call": np.ones((1, 64)), "mat": np.zeros(1)})
    s2 = r2.summary()
    assert s2["return_on_capital_annualised"] == pytest.approx(s2["return_on_assets_annualised"] / 0.1, rel=1e-6)


def test_valuation_uses_the_actual_close_and_returns_the_adjusted_series_f10() -> None:
    # A 2-for-1 split after the decision date: the provider's adjusted closes before it are
    # halved. At the decision date the bar level must be the ACTUAL traded close (compatible
    # with the actual share quantity) and returns must stay those of the adjusted series.
    from app.rc2.bars import engine_bars
    rows = []
    for i, (c, adj) in enumerate([(100.0, 50.0), (102.0, 51.0), (104.0, 52.0), (53.0, 53.0), (54.0, 54.0)]):
        rows.append({"date": date(2026, 7, 1 + i), "open": c, "high": c, "low": c, "close": c, "adj_close": adj,
                     "volume": 1000.0, "volume_reported": True})
    b = engine_bars("US", rows[:3], None, 1e6)                       # decision date 3 Jul (before the split)
    assert b[-1]["close"] == pytest.approx(104.0) and b[-1]["close_actual"] == 104.0
    assert b[1]["close"] / b[0]["close"] == pytest.approx(51.0 / 50.0)
    full = engine_bars("US", rows, None, 1e6, anchor=date(2026, 7, 3))
    assert full[2]["close"] == pytest.approx(104.0)
    assert full[3]["close"] / full[2]["close"] == pytest.approx(53.0 / 52.0)   # the split is not a 49% loss


def test_outbound_text_redacts_confidential_patterns_f39() -> None:
    from app.analyst import gateway as G
    t = "Call 08031234567 or +234 803 123 4567, mail ada.obi@bank.ng, account 0123456789; LTV 0.65 on 2,000,000"
    out = G._EMAIL.sub("[redacted e-mail]", t)
    out = G._LONG_DIGITS.sub("[redacted number]", out)
    out = G._PHONE.sub("[redacted phone]", out)
    assert "ada.obi@bank.ng" not in out and "0123456789" not in out and "08031234567" not in out
    assert "803 123 4567" not in out
    assert "0.65" in out and "2,000,000" in out            # financial figures are not identifiers
