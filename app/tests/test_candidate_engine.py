"""Candidate engine: adaptive thresholds, safeguards and lifecycle validation."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta

import numpy as np
import pytest

from app.candidate import CandidateConfig, CandidateEngine
from app.candidate.engine import data_key
from app.candidate.lifecycle import DEFAULT_VARIANTS, aggregate, run_cohort
from app.core.enums import AssetType, MarginState
from app.core.models import Holding, Loan, MarketData, Policy
from app.credit.interest import InterestPolicy
from app.liquidation.policy import LiquidationExecutionPolicy
from app.markets.hierarchical import Prior

CFG = CandidateConfig(n_paths=600)


def make_bars(seed: int, n: int = 400, vol: float = 0.02, volume: float = 2e6, start: date = date(2024, 1, 1),
              crash: set[int] | None = None) -> list[dict]:
    rng = np.random.default_rng(seed)
    d, out, p = start, [], 50.0
    while len(out) < n:
        if d.weekday() < 5:
            r = rng.standard_t(4) * vol * np.sqrt(0.5)
            if crash and len(out) in crash:
                r = -0.15
            p *= float(np.exp(r))
            out.append({"bar_date": d, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p,
                        "volume": volume, "range_reported": True, "volume_reported": True})
        d += timedelta(days=1)
    return out


def setup(vol_b: float = 0.03, n_b: int = 400, cash: float = 50_000.0, ccy_b: str = "USD"):
    ba, bb = make_bars(1), make_bars(2, n=n_b, vol=vol_b, volume=3e5)
    last = ba[-1]["bar_date"]
    asof = datetime.combine(last, time(21), UTC)
    hs = [Holding("AAA", AssetType.LISTED_EQUITY, 20_000, "USD", "NYSE"),
          Holding("BBB", AssetType.LISTED_EQUITY, 10_000, ccy_b, "NASDAQ")]
    if cash:
        hs.append(Holding("USD", AssetType.CASH, cash, "USD", "CASH"))
    md = {hs[0].stable_key: MarketData("AAA", ba[-1]["close"], bid=ba[-1]["close"] * 0.999,
                                       ask=ba[-1]["close"] * 1.001, timestamp=asof),
          hs[1].stable_key: MarketData("BBB", bb[-1]["close"], bid=bb[-1]["close"] * 0.998,
                                       ask=bb[-1]["close"] * 1.002, timestamp=asof)}
    bars = {data_key(hs[0]): ba, data_key(hs[1]): bb}
    return hs, md, bars, asof


def ev(hs, md, bars, asof, balance=0.0, cfg=CFG, ex=None, rate=0.2, priors=None, policy=None, **kw):
    return CandidateEngine(cfg, priors).evaluate(
        "t", hs, Loan(balance), policy or Policy.default(), md, bars=bars,
        execution_policy=ex or LiquidationExecutionPolicy(), interest_policy=InterestPolicy(rate),
        as_of=asof, seed=11, **kw)


def test_thresholds_are_ordered_and_ceiling_caps_only_capacity() -> None:
    hs, md, bars, asof = setup()
    r = ev(hs, md, bars, asof)
    t = r.thresholds
    assert t["initial_capacity"] <= t["initial_capacity_uncapped"] <= t["early_warning"] <= t["margin_call"]
    assert t["margin_call"] <= t["forced_recovery"]
    tight = Policy(base_ltv={AssetType.LISTED_EQUITY: 0.2, AssetType.CASH: 0.5})
    r2 = ev(hs, md, bars, asof, policy=tight)
    assert r2.approved_credit_limit < r.approved_credit_limit
    assert r2.thresholds["margin_call"] == pytest.approx(t["margin_call"])  # risk levels not set by the client


def test_pledged_cash_counts_at_par() -> None:
    hs, md, bars, asof = setup(cash=0.0)
    without = ev(hs, md, bars, asof).thresholds["margin_call"]
    hs2, *_ = setup(cash=100_000.0)
    with_cash = ev(hs2, md, bars, asof).thresholds["margin_call"]
    assert with_cash - without == pytest.approx(100_000.0, rel=0.02)


def test_more_volatility_less_capacity() -> None:
    lo = ev(*setup(vol_b=0.015)).threshold_ltv["margin_call"]
    hi = ev(*setup(vol_b=0.06)).threshold_ltv["margin_call"]
    assert hi < lo


def test_short_history_is_penalised_and_pooled() -> None:
    hs, md, bars, asof = setup()
    key = data_key(hs[1])
    full = ev(hs, md, bars, asof)
    short_bars = dict(bars, **{key: bars[key][-45:]})
    short = ev(hs, md, short_bars, asof)
    inst = {i["key"]: i for i in short.instruments}[key]
    assert inst["effective_observations"] < 45
    assert inst["empirical_tail_weight"] < 1
    assert inst["daily_vol_used"] > inst["daily_vol_posterior"]       # credible bound
    f_inst = {i["key"]: i for i in full.instruments}[key]
    # The uncertainty margin is wider for the short history.
    assert inst["daily_vol_used"] / inst["daily_vol_own"] > f_inst["daily_vol_used"] / f_inst["daily_vol_own"]
    prior = Prior(mu_log_vol=float(np.log(0.03)), tau2=0.05, n_instruments=20, source="test")
    pooled = ev(hs, md, short_bars, asof, priors={"US": prior})
    p_inst = {i["key"]: i for i in pooled.instruments}[key]
    assert 0 < p_inst["pooling_weight_own"] < 1
    too_short = dict(bars, **{key: bars[key][-10:]})
    r = ev(hs, md, too_short, asof)
    assert not next(a for a in r.asset_results if a.asset_id == "BBB").lending_value_eligible


def test_missing_price_is_data_review_without_sale() -> None:
    hs, md, bars, asof = setup()
    md = {k: v for k, v in md.items() if "BBB" not in k}
    r = ev(hs, md, bars, asof, balance=5_000_000.0)
    assert r.data_review_required
    assert r.margin_state == MarginState.RESTRICT_NEW_BORROWING
    assert r.recovery_plan is None


def test_cross_currency_is_restricted() -> None:
    hs, md, bars, asof = setup(ccy_b="EUR")
    r = ev(hs, md, bars, asof)
    assert r.restriction == "cross_currency_collateral"
    assert r.approved_credit_limit == 0
    assert r.margin_state != MarginState.SAFE


def test_stable_identity_separates_venues() -> None:
    hs, md, bars, asof = setup()
    twin = Holding("AAA", AssetType.LISTED_EQUITY, 1_000, "USD", "NASDAQ")
    md2 = dict(md)
    md2[twin.stable_key] = MarketData("AAA", 50.0, bid=49.9, ask=50.1, timestamp=asof)
    r = ev([*hs, twin], md2, bars, asof)   # no NASDAQ:AAA bars stored
    a = next(x for x in r.asset_results if x.instrument_key == twin.stable_key)
    assert a.data_key == "NASDAQ:AAA:USD:LISTED_EQUITY"
    assert not a.lending_value_eligible


def test_horizon_interest_and_settlement_lower_thresholds() -> None:
    hs, md, bars, asof = setup()
    base = ev(hs, md, bars, asof).thresholds["margin_call"]
    longer = ev(hs, md, bars, asof, ex=LiquidationExecutionPolicy(margin_call_grace_observations=5)).thresholds
    assert longer["margin_call"] < base
    dearer = ev(hs, md, bars, asof, rate=0.9).thresholds["margin_call"]
    assert dearer < base
    slower = ev(hs, md, bars, asof, ex=LiquidationExecutionPolicy(settlement_delay_observations=5)).thresholds
    assert slower["margin_call"] < base


def test_reproducible() -> None:
    hs, md, bars, asof = setup()
    assert ev(hs, md, bars, asof).thresholds == ev(hs, md, bars, asof).thresholds


def test_margin_call_plan_is_partial_and_restores() -> None:
    hs, md, bars, asof = setup()
    t = ev(hs, md, bars, asof).thresholds
    bal = (t["margin_call"] + t["forced_recovery"]) / 2
    r = ev(hs, md, bars, asof, balance=bal)
    assert r.margin_state in {MarginState.MARGIN_CALL, MarginState.LIQUIDATION}
    plan = r.recovery_plan
    assert plan is not None and plan["action"] == "restore_coverage"
    assert plan["restores_safety_standard"]
    sold = sum(o["expected_gross_proceeds"] for o in plan["orders"])
    assert 0 < sold < r.securities_value * 0.9   # partial, not a full liquidation
    assert r.cure_amount == pytest.approx(bal - t["restoration_target"])


def test_no_lookahead_in_thresholds() -> None:
    hs, md, bars, asof = setup()
    extended = {k: [*v, *[dict(v[-1], bar_date=v[-1]["bar_date"] + timedelta(days=i), close=1.0)
                         for i in range(1, 30)]] for k, v in bars.items()}
    assert ev(hs, md, extended, asof).thresholds == ev(hs, md, bars, asof).thresholds


def _cohort_inputs():
    ba = make_bars(1, n=560, crash={430, 431, 433})
    bb = make_bars(2, n=560, vol=0.03, volume=3e5, crash={430, 432})
    hs = [Holding("AAA", AssetType.LISTED_EQUITY, 20_000, "USD", "NYSE"),
          Holding("BBB", AssetType.LISTED_EQUITY, 10_000, "USD", "NASDAQ"),
          Holding("USD", AssetType.CASH, 50_000, "USD", "CASH")]
    return hs, {data_key(hs[0]): ba, data_key(hs[1]): bb}, [b["bar_date"] for b in ba]


def test_lifecycle_matched_exposure_and_common_random_numbers() -> None:
    hs, bars, dates = _cohort_inputs()
    c = run_cohort(holdings=hs, bars=bars, origination=dates[400], term_sessions=63, seed=3,
                   config=CandidateConfig(n_paths=400), workout_sessions=40)
    principals = {v["principal"] for v in c["variants"].values()}
    assert len(principals) == 1                        # matched initial exposure
    assert set(c["variants"]) == {v.name for v in DEFAULT_VARIANTS}
    again = run_cohort(holdings=hs, bars=bars, origination=dates[400], term_sessions=63, seed=3,
                       config=CandidateConfig(n_paths=400), workout_sessions=40)
    assert again == c                                  # reproducible
    # The crash forces interventions in this cohort.
    assert any(v["liquidation_episodes"] or v["margin_calls"] for v in c["variants"].values())
    for v in c["variants"].values():
        assert v["interest_accrued"] > 0
        assert v["lender_loss"] >= 0


def test_lifecycle_aggregate_metrics() -> None:
    hs, bars, dates = _cohort_inputs()
    cohorts = [run_cohort(holdings=hs, bars=bars, origination=dates[i], term_sessions=40, seed=i,
                          config=CandidateConfig(n_paths=300), workout_sessions=30) for i in (380, 400)]
    agg = aggregate(cohorts)
    assert agg["cohorts"] == 2
    for m in agg["variants"].values():
        for k in ("expected_loss", "loss_probability", "liquidation_frequency", "borrower_execution_cost_share",
                  "time_restricted", "mean_capacity_share_of_principal", "unnecessary_liquidation_share"):
            assert m[k] >= 0


def test_candidate_config_marked_unapproved() -> None:
    assert "not approved" in CFG.to_dict()["status"]
    assert replace(CFG, restoration="early_warning").restoration == "early_warning"


def test_daily_bar_quotes_without_bid_are_usable_and_flagged() -> None:
    hs, md, bars, asof = setup()
    nobid = {k: replace(v, bid=None, ask=None) for k, v in md.items()}
    r = ev(hs, nobid, bars, asof)
    assert r.approved_credit_limit > 0
    assert all(any("bid not observed" in x for x in i["reasons"]) for i in r.instruments)


# ------------------------------------------------- review corrections (27 Nov)

def _sim(level: np.ndarray, growth: np.ndarray | None = None):
    from app.candidate.engine import _Sim

    _m, d1, n = level.shape
    return _Sim(["k"] * n, np.ones(n), np.ones(n), np.zeros(n), np.zeros(n), level, np.full_like(level, 0.01),
                np.ones_like(level), growth if growth is not None else np.ones(d1 + 5), d1 - 1, 1, True)


def test_first_passage_catches_intra_horizon_breach() -> None:
    # Half the paths dip 30% on session 2 and fully recover by session 5.
    m = 100
    path = np.ones((m, 6, 1))
    path[: m // 2, 2, 0] = 0.7
    sim = _sim(path)
    eng = CandidateEngine(CFG)
    fp = eng._first_passage_level(sim, np.array([1.0]), 0.0, 1.0, 5, 0.95)
    terminal = float(np.quantile(path[:, 5, 0], 0.05))
    assert terminal == pytest.approx(1.0)
    assert fp == pytest.approx(0.7)


def test_capacity_falls_with_headroom_horizon() -> None:
    hs, md, bars, asof = setup()
    caps = [ev(hs, md, bars, asof, cfg=replace(CFG, headroom_sessions=h)).thresholds["initial_capacity_uncapped"]
            for h in (1, 5, 20)]
    assert caps[0] >= caps[1] >= caps[2]


def test_obligation_growth_follows_contract() -> None:
    from app.candidate.engine import obligation_growth

    t0 = datetime(2026, 1, 1, 21, tzinfo=UTC)
    simple = obligation_growth(Loan(100.0), InterestPolicy(0.365), t0, 10)
    assert simple[5] == pytest.approx(1 + 0.365 * 7 / 365)
    comp = obligation_growth(Loan(100.0), InterestPolicy(0.365, accrual_frequency="daily", compounding="compound",
                                                         schedule_anchor=t0), t0, 10)
    assert comp[10] > simple[10]
    a360 = obligation_growth(Loan(100.0), InterestPolicy(0.365, day_count_convention="actual_360"), t0, 10)
    assert a360[5] > simple[5]
    # Accrued interest does not earn simple interest: growth relative to the balance is lower.
    with_accrued = obligation_growth(Loan(100.0, accrued_interest=20.0), InterestPolicy(0.365), t0, 10)
    assert with_accrued[5] < simple[5]
    client = obligation_growth(Loan(100.0), InterestPolicy(0.365, interest_accrual_mode="client_supplied"), t0, 10)
    assert client[5] == pytest.approx(simple[5])


def test_stressed_liquidity_lowers_thresholds_and_price_limits_apply() -> None:
    hs, md, bars, asof = setup()
    # Institutional size: the exit takes many sessions, so liquidity matters.
    hs = [replace(h, quantity=h.quantity * 60) if h.asset_type != AssetType.CASH else h for h in hs]
    calm = ev(hs, md, bars, asof, cfg=replace(CFG, volume_drawdown_elasticity=0.0, liquidity_noise_sd=0.01))
    stressed = ev(hs, md, bars, asof, cfg=replace(CFG, volume_drawdown_elasticity=4.0, liquidity_noise_sd=0.8))
    assert stressed.thresholds["margin_call"] < calm.thresholds["margin_call"]
    assert stressed.thresholds["execution_sessions_p95_mc"] >= calm.thresholds["execution_sessions_p95_mc"]
    ngx = [Holding("ZEN", AssetType.LISTED_EQUITY, 200_000, "NGN", "NGX")]
    b = make_bars(5, vol=0.06, volume=5e5)
    mdn = {ngx[0].stable_key: MarketData("ZEN", b[-1]["close"], timestamp=asof)}
    r = CandidateEngine(CFG).evaluate("n", ngx, Loan(0.0, currency="NGN"), Policy.default(), mdn,
                                      bars={data_key(ngx[0]): b}, interest_policy=InterestPolicy(0.25),
                                      as_of=asof, seed=3)
    assert r.parameters["scenario_liquidity"]["limit_down_sessions"] > 0
    assert r.parameters["settlement_sessions"] == 2


def test_restoration_never_gives_lending_value_to_excluded_assets() -> None:
    hs, md, bars, asof = setup()
    key = data_key(hs[1])
    short = dict(bars, **{key: bars[key][-15:]})          # BBB: sellable, no lending value
    r = ev(hs, md, short, asof)
    bbb = next(a for a in r.asset_results if a.asset_id == "BBB")
    assert bbb.eligible and not bbb.lending_value_eligible
    t = r.thresholds
    bal = (t["margin_call"] + t["forced_recovery"]) / 2
    r2 = ev(hs, md, short, asof, balance=bal)
    plan = r2.recovery_plan
    assert plan is not None
    # Whatever is sold, the restored state is judged on lendable collateral only:
    # residual obligation must be within AAA + cash capacity alone.
    a_only = ev([hs[0], hs[2]], md, short, asof).thresholds["initial_capacity_uncapped"]
    assert plan["projected_residual_obligation"] <= a_only * 1.05


def test_stale_material_data_blocks_borrowing_and_is_not_a_sale_trigger() -> None:
    hs, md, bars, asof = setup()
    key = next(k for k in md if "AAA" in k)
    stale = dict(md)
    stale[key] = replace(md[key], timestamp=asof - timedelta(days=3))   # 3 calendar / >1 business day
    fresh = ev(hs, md, bars, asof)
    bal = fresh.thresholds["initial_capacity"] * 0.5
    r = ev(hs, stale, bars, asof, balance=bal)
    assert r.data_status == "degraded"
    assert r.approved_credit_limit <= bal + 1e-6 and r.current_available_credit == 0
    assert r.margin_state == MarginState.RESTRICT_NEW_BORROWING
    # A balance that breaches only because AAA lost lending value is data deterioration.
    bal2 = (fresh.thresholds["initial_capacity"] + fresh.thresholds["early_warning"]) / 2
    r2 = ev(hs, stale, bars, asof, balance=bal2)
    if r2.thresholds["margin_call"] < bal2:
        assert r2.deterioration == "data" and r2.recovery_plan is None


def test_planner_uses_candidate_execution_model() -> None:
    hs, md, bars, asof = setup()
    t = ev(hs, md, bars, asof).thresholds
    r = ev(hs, md, bars, asof, balance=(t["margin_call"] + t["forced_recovery"]) / 2)
    est = {i["key"]: i for i in r.instruments}
    for o in r.recovery_plan["orders"]:
        a = next(x for x in r.asset_results if x.instrument_key == o["instrument_key"])
        e = est[a.data_key]
        ref_bid = md[o["instrument_key"]].bid
        impact = CFG.impact_coefficient * np.sqrt(a.participation_rate) * e["daily_vol_used"]
        extra = e["spread"] / 2 * (CFG.spread_stress_multiplier - 1)
        expected_unit = ref_bid * (1 - extra - impact) * (1 - LiquidationExecutionPolicy().execution_cost_rate)
        assert o["expected_net_proceeds"] / o["quantity"] == pytest.approx(expected_unit, rel=2e-3)
        assert o["participation_rate"] == pytest.approx(a.participation_rate)


@pytest.mark.parametrize("seed", range(6))
def test_thresholds_coherent_across_structures(seed: int) -> None:
    rng = np.random.default_rng(seed)
    exch = ["NYSE", "NGX"][seed % 2]
    ccy = "USD" if exch == "NYSE" else "NGN"
    n = int(rng.integers(1, 4))
    hs, bars, md = [], {}, {}
    for j in range(n):
        b = make_bars(100 + seed * 10 + j, vol=float(rng.uniform(0.01, 0.05)), volume=float(rng.uniform(1e4, 1e6)))
        h = Holding(f"S{j}", AssetType.LISTED_EQUITY, float(rng.uniform(1e3, 2e5)), ccy, exch)
        hs.append(h)
        bars[data_key(h)] = b
        md[h.stable_key] = MarketData(h.asset_id, b[-1]["close"], timestamp=datetime.combine(b[-1]["bar_date"],
                                                                                            time(21), UTC))
    if rng.random() < 0.5:
        hs.append(Holding(ccy, AssetType.CASH, float(rng.uniform(0, 1e6)), ccy, "CASH"))
    asof = datetime.combine(max(b[-1]["bar_date"] for b in bars.values()), time(21), UTC)
    ex = LiquidationExecutionPolicy(margin_call_grace_observations=int(rng.integers(0, 4)),
                                    max_participation_rate=float(rng.uniform(0.02, 0.1)))
    r = CandidateEngine(CFG).evaluate("p", hs, Loan(0.0, currency=ccy), Policy.default(), md, bars=bars,
                                      execution_policy=ex, interest_policy=InterestPolicy(float(rng.uniform(0, .4))),
                                      as_of=asof, seed=seed)
    t = r.thresholds
    assert 0 <= t["initial_capacity"] <= t["initial_capacity_uncapped"] + 1e-6
    assert t["initial_capacity_uncapped"] <= t["early_warning"] + 1e-6
    assert t["early_warning"] <= t["margin_call"] + 1e-6 <= t["forced_recovery"] + 2e-6
    assert t["margin_call"] <= r.portfolio_market_value + 1e-6
    big = [replace(h, quantity=h.quantity * 50) if h.asset_type != AssetType.CASH else h for h in hs]
    rb = CandidateEngine(CFG).evaluate("p", big, Loan(0.0, currency=ccy), Policy.default(), md, bars=bars,
                                       execution_policy=ex, interest_policy=InterestPolicy(0.1), as_of=asof, seed=seed)
    sec = r.securities_value or 1
    assert (rb.thresholds["margin_call"] - rb.cash_value) / (rb.securities_value or 1) <= \
        (t["margin_call"] - r.cash_value) / sec + 1e-6


def test_lifecycle_sells_through_the_planner() -> None:
    hs, bars, dates = _cohort_inputs()
    c = run_cohort(holdings=hs, bars=bars, origination=dates[400], term_sessions=63, seed=3,
                   config=CandidateConfig(n_paths=300), workout_sessions=40)
    liq = [e for v in c["variants"].values() for e in v["events"] if e["event"] == "liquidation_decided"]
    assert liq
    for e in liq:
        assert e["orders"]
        assert all(q <= 20_000 + 1e-6 for q in e["orders"].values())


def test_suspension_is_economic_not_data_deterioration() -> None:
    hs, md, bars, asof = setup()
    key = data_key(hs[0])
    k_md = next(k for k in md if "AAA" in k)
    fresh = ev(hs, md, bars, asof)
    # AAA (the largest holding) stops trading: last bar 6 business days ago.
    susp = dict(bars, **{key: bars[key][:-6]})
    md2 = dict(md)
    md2[k_md] = replace(md[k_md], timestamp=asof - timedelta(days=8))
    bal = (fresh.thresholds["initial_capacity"] + fresh.thresholds["margin_call"]) / 2
    r = ev(hs, md2, susp, asof, balance=bal)
    a = next(x for x in r.asset_results if x.asset_id == "AAA")
    assert a.data_status == "not_trading" and not a.lending_value_eligible
    assert r.data_status == "ok" and not r.data_review_required
    assert r.deterioration in {None, "economic"}
    if r.margin_state in {MarginState.MARGIN_CALL, MarginState.LIQUIDATION}:
        assert r.deterioration == "economic" and r.recovery_plan is not None


# ------------------------------------------- lifecycle regression tests (27 Nov)

def _crash_cohort(**kw):
    hs, bars, dates = _cohort_inputs()
    return run_cohort(holdings=hs, bars=bars, origination=dates[400], term_sessions=63, seed=3,
                      config=CandidateConfig(n_paths=300), **{"workout_sessions": 40, **kw})


def test_no_same_session_execution() -> None:
    c = _crash_cohort()
    seen = 0
    for v in c["variants"].values():
        decided = {e["session"] for e in v["events"] if e["event"] == "liquidation_decided"}
        for e in v["events"]:
            if e["event"] == "first_fill":
                seen += 1
                assert e["session"] > e["episode"] and e["episode"] in decided
    assert seen


def test_market_state_is_isolated_per_pass() -> None:
    from app.candidate.lifecycle import _Feed

    hs, bars, dates = _cohort_inputs()
    keys = {h.stable_key: data_key(h) for h in hs if h.asset_type != AssetType.CASH}
    series = {dk: {b["bar_date"]: b for b in bars[dk]} for dk in keys.values()}
    a, b = _Feed(hs, keys, series), _Feed(hs, keys, series)
    a.market(dates[-1])
    md = b.market(dates[100])
    assert all(m.timestamp.date() == dates[100] for m in md.values())


def test_limit_down_close_does_not_fill() -> None:
    from app.candidate.lifecycle import limit_locked

    assert limit_locked(100.0, 90.0, 0.10)
    assert not limit_locked(100.0, 91.0, 0.10)
    assert not limit_locked(100.0, 50.0, None)


def test_default_at_maturity_and_censoring() -> None:
    hs, bars, dates = _cohort_inputs()
    thin = {k: [dict(b, volume=1.0) if b["bar_date"] > dates[400] else b for b in v] for k, v in bars.items()}
    c = run_cohort(holdings=hs, bars=thin, origination=dates[400], term_sessions=30, seed=1, maturity="default",
                   config=CandidateConfig(n_paths=200), workout_sessions=3)
    for v in c["variants"].values():
        assert v["defaulted_at_maturity"]
        assert v["censored"] and v["lender_loss"] is None and v["outstanding_debt"] > 0
        assert v["residual_collateral_estimate"] > 0


def test_recovery_counts_only_settled_proceeds() -> None:
    c = _crash_cohort(maturity="default")
    for v in c["variants"].values():
        assert v["realized_recovery"] <= v["executed_gross"] - v["execution_costs"] + 1e-6


def test_partial_repayment_scenario() -> None:
    c = _crash_cohort(maturity="partial:0.5")
    for v in c["variants"].values():
        if v["borrower_repayment"] > 0:
            assert not v["repaid_at_maturity"] and v["defaulted_at_maturity"]


def test_research_switches_behave() -> None:
    hs, md, bars, asof = setup()
    base = ev(hs, md, bars, asof).thresholds
    adaptive_h = ev(hs, md, bars, asof, cfg=replace(CFG, headroom_mode="adaptive")).thresholds
    assert adaptive_h["headroom_sessions"] >= base["headroom_sessions"]
    assert adaptive_h["initial_capacity_uncapped"] <= base["initial_capacity_uncapped"] + 1e-6
    conc = ev(hs[:1] + hs[2:], md, bars, asof, cfg=replace(CFG, concentration_control=True)).thresholds
    plain = ev(hs[:1] + hs[2:], md, bars, asof).thresholds
    assert conc["concentration_addon"] > 0 and conc["initial_capacity_uncapped"] < plain["initial_capacity_uncapped"]
    lr = ev(hs, md, bars, asof, cfg=replace(CFG, restoration_volatility="long_run")).thresholds
    assert lr["restoration_uncapped"] <= lr["early_warning"] + 1e-6


def test_suspended_instrument_delayed_value_not_lendable_not_sellable() -> None:
    hs, md, bars, asof = setup()
    key = data_key(hs[0])
    k_md = next(k for k in md if "AAA" in k)
    susp = dict(bars, **{key: bars[key][:-6]})
    md2 = dict(md)
    md2[k_md] = replace(md[k_md], timestamp=asof - timedelta(days=8))
    zero = ev(hs, md2, susp, asof).thresholds
    delayed = ev(hs, md2, susp, asof, cfg=replace(CFG, suspension_value="delayed")).thresholds
    assert delayed["delayed_recovery_value"] > 0
    assert delayed["margin_call"] > zero["margin_call"]                     # economic value recognised
    # Not lendable: capacity differs only by scenario-set sampling (joint dates and horizon change
    # when the suspended leg joins the simulation), never by the suspended value itself.
    assert delayed["initial_capacity"] <= zero["initial_capacity"] * 1.05
    assert delayed["initial_capacity"] < zero["initial_capacity"] + 0.5 * delayed["delayed_recovery_value"]
    r = ev(hs, md2, susp, asof, cfg=replace(CFG, suspension_value="delayed"))
    assert not next(a for a in r.asset_results if a.asset_id == "AAA").eligible        # not sellable now
    old = dict(bars, **{key: bars[key][:-80]})
    md3 = dict(md)
    md3[k_md] = replace(md[k_md], timestamp=asof - timedelta(days=5))
    imp = ev(hs, md3, old, asof, cfg=replace(CFG, suspension_value="delayed"))
    assert "impaired" in next(a for a in imp.asset_results if a.asset_id == "AAA").notes
    assert imp.thresholds["delayed_recovery_value"] == 0


def test_origination_capacity_ignores_normalised_balance_and_data_holds() -> None:
    hs, bars, dates = _cohort_inputs()
    c = run_cohort(holdings=hs, bars=bars, origination=dates[400], term_sessions=40, seed=2,
                   config=CandidateConfig(n_paths=200), workout_sessions=20)
    assert c["principal"] > 1000          # not the normalised test balance
    for v in c["variants"].values():
        assert v["mean_capacity"] is None or v["mean_capacity"] < 5 * c["principal"]
    stale = {k: [b for b in v if b["bar_date"] != dates[400] and b["bar_date"] != dates[399]
                 and b["bar_date"] != dates[398]] for k, v in bars.items()}
    s2 = run_cohort(holdings=hs, bars=stale, origination=dates[400], term_sessions=40, seed=2,
                    config=CandidateConfig(n_paths=200), workout_sessions=20)
    assert "skipped" in s2 and "data" in s2["skipped"]


def test_entirely_suspended_portfolio() -> None:
    hs, md, bars, asof = setup(cash=0.0)
    # Both holdings stop trading while the market trades (a third instrument trades).
    other = Holding("CCC", AssetType.LISTED_EQUITY, 1.0, "USD", "NYSE")
    bc = make_bars(9)
    bars2 = {k: v[:-6] for k, v in bars.items()} | {data_key(other): bc}
    md2 = {k: replace(v, timestamp=asof - timedelta(days=8)) for k, v in md.items()}
    md2[other.stable_key] = MarketData("CCC", bc[-1]["close"], timestamp=asof)
    r = ev([*hs, other], md2, bars2, asof, cfg=replace(CFG, suspension_value="delayed"), balance=50_000.0)
    t = r.thresholds
    assert t["delayed_recovery_value"] > 0                       # positive future recovery value
    assert t["initial_capacity"] < 1_000                         # no lending value (only the tiny CCC)
    assert all(not a.eligible for a in r.asset_results if a.asset_id in ("AAA", "BBB"))


def test_stress_protection_skips_grace_when_recovery_infeasible() -> None:
    hs, md, bars, asof = setup()
    base = ev(hs, md, bars, asof)
    t = base.thresholds
    bal = t["margin_call"] + 0.9 * (t["forced_recovery"] - t["margin_call"])
    plain = ev(hs, md, bars, asof, balance=bal)
    assert plain.margin_state == MarginState.MARGIN_CALL
    p = plain.p_infeasible_after_grace(bal)
    assert 0 < p < 1
    strict = ev(hs, md, bars, asof, balance=bal, cfg=replace(CFG, stress_protection=True, stress_infeasible_prob=p / 2))
    assert strict.margin_state == MarginState.LIQUIDATION
    assert {"liquidity_ratio", "move_5d_sigmas", "correlation_recent", "p_infeasible_after_grace"} <= set(
        strict.stress_indicators)


def test_recalibrated_controls_are_bounded() -> None:
    hs, md, bars, asof = setup()
    a = ev(hs, md, bars, asof, cfg=replace(CFG, headroom_mode="adaptive")).thresholds
    assert CFG.headroom_sessions <= a["headroom_sessions"] <= CFG.headroom_cap_sessions
    diversified = ev(hs, md, bars, asof, cfg=replace(CFG, concentration_control=True)).thresholds
    assert diversified["concentration_addon"] >= 0


# ------------------------------------------- 27 Nov final-phase regression tests

def test_pending_settlement_is_not_realized_at_cutoff() -> None:
    hs, bars, dates = _cohort_inputs()
    c = run_cohort(holdings=hs, bars=bars, origination=dates[400], term_sessions=30, seed=1, maturity="default",
                   config=CandidateConfig(n_paths=200), workout_sessions=1)
    for v in c["variants"].values():
        if v["executed_gross"] > 0 and v["pending_at_cutoff"] > 0:
            assert v["censored"] and v["lender_loss"] is None
            assert v["status"] in ("censored_settlement", "censored_collateral")
        assert v["realized_recovery"] <= v["executed_gross"] - v["execution_costs"] - v["pending_at_cutoff"] + 1e-6


def test_no_completed_outcomes_gives_no_loss_statistics() -> None:
    from app.candidate.lifecycle import metrics

    rows = [{"principal": 100.0, "censored": True, "lender_loss": None, "outstanding_debt": 50.0}]
    m = metrics(rows)
    assert m["completed"] == 0 and "loss_probability" not in m


def test_zero_event_bound_is_cluster_level() -> None:
    from app.candidate.lifecycle import zero_event_bound

    rows = [{"origination": (date(2020, 1, 1) + timedelta(days=91 * i + j)).isoformat(), "censored": False,
             "lender_loss": 0.0, "principal": 1.0} for i in range(20) for j in range(5)]
    b = zero_event_bound(rows)
    assert b["clusters"] == 20 and b["clusters_with_loss"] == 0
    assert b["cluster_loss_probability_upper95"] == pytest.approx(1 - 0.05 ** (1 / 20), rel=1e-6)


def test_policy_originated_principal_differs_by_variant() -> None:
    from app.candidate.lifecycle import Variant

    hs, bars, dates = _cohort_inputs()
    vs = (Variant("adaptive", "adaptive"), Variant("adaptive_headroom_cal", "adaptive",
                                                   engine=(("headroom_mode", "adaptive"),)))
    c = run_cohort(holdings=hs, bars=bars, origination=dates[400], term_sessions=20, seed=1, variants=vs,
                   config=CandidateConfig(n_paths=200), workout_sessions=5, origination_mode="policy")
    p = {n: v["principal"] for n, v in c["variants"].items()}
    assert p["adaptive_headroom_cal"] <= p["adaptive"] + 1e-6


def test_interest_and_maturity_boundaries_are_consistent() -> None:
    from app.candidate.lifecycle import Variant
    from app.credit.interest import accrue_scheduled_periods as acc

    hs, bars, dates = _cohort_inputs()
    calm = {k: [dict(b, close=50.0, open=50.0, high=50.5, low=49.5) for b in v] for k, v in bars.items()}
    terms = InterestPolicy(0.2, accrual_frequency="monthly", compounding="compound")
    c = run_cohort(holdings=hs, bars=calm, origination=dates[300], term_sessions=40, seed=1, interest=terms,
                   variants=(Variant("fixed_psi_1.30", "fixed", psi=1.3),), config=CandidateConfig(n_paths=200),
                   workout_sessions=5)
    v = c["variants"]["fixed_psi_1.30"]
    assert v["repaid_at_maturity"] and v["status"] == "repaid"
    t0 = datetime.combine(dates[300], time(21), UTC)
    t1 = datetime.combine(dates[340], time(21), UTC)           # maturity: term sessions after origination
    expect, _ = acc(Loan(c["principal"]), replace(terms, schedule_anchor=t0), t0, t1)
    assert v["interest_accrued"] == pytest.approx(expect.balance - c["principal"], rel=1e-9)


def test_staleness_is_measured_in_exchange_sessions() -> None:
    from app.candidate.engine import session_lag

    # 26 Nov 2026 is Thanksgiving (NYSE closed): the 25 Nov close is the latest session.
    assert session_lag(date(2026, 11, 25), date(2026, 11, 27), "NASDAQ") == 1
    assert session_lag(date(2026, 11, 25), date(2026, 11, 27), "NYSE") == 1
    # Without a known calendar, weekdays are counted (conservative).
    assert session_lag(date(2026, 11, 25), date(2026, 11, 27), "XYZ") == 2
    # NGX: Christmas and Boxing Day are not sessions.
    assert session_lag(date(2026, 12, 24), date(2026, 12, 29), "NGX") == 1
    assert session_lag(date(2026, 12, 24), date(2026, 12, 29), "NGSE") == 1
    assert session_lag(date(2026, 11, 25), date(2026, 11, 27), "ARCA") == 1
    assert session_lag(date(2026, 11, 27), date(2026, 11, 27), "NYSE") == 0


def test_capacity_utilisation_scales_credit_not_states() -> None:
    hs, bars, dates = _cohort_inputs()
    from app.candidate.lifecycle import run_cohort as rc

    a = rc(holdings=hs, bars=bars, origination=dates[300], term_sessions=5, seed=1,
           config=CandidateConfig(n_paths=200), workout_sessions=1)
    b = rc(holdings=hs, bars=bars, origination=dates[300], term_sessions=5, seed=1,
           config=CandidateConfig(n_paths=200, capacity_utilisation=0.925), workout_sessions=1)
    assert b["principal"] == pytest.approx(0.925 * a["principal"], rel=1e-9)
    with pytest.raises(ValueError):
        rc(holdings=hs, bars=bars, origination=dates[300], term_sessions=5, seed=1,
           config=CandidateConfig(n_paths=200, capacity_utilisation=1.2), workout_sessions=1)


def test_rc1_frozen_configuration_matches_published_spec() -> None:
    import json
    from pathlib import Path

    from app.candidate.rc import RC_ID, rc_config, rc_fingerprint

    spec = json.loads((Path(__file__).resolve().parents[2] / "docs/methodology/CRI_v1.0_RC1_config.json").read_text())
    assert spec["rc"] == RC_ID and spec["fingerprint_sha256"] == rc_fingerprint()
    cfg = rc_config()
    assert cfg.suspension_value == "delayed" and cfg.regime_conditioning and cfg.capacity_utilisation == 0.925
    assert not cfg.stress_protection and cfg.headroom_mode == "fixed" and not cfg.concentration_control


def test_rc1_financial_definition_is_frozen() -> None:
    """Any change to a file that defines RC1's financial behaviour must be released
    as RC2 (new manifest), never silently applied to RC1."""
    import hashlib
    import json
    from pathlib import Path

    from app.candidate.rc import rc_fingerprint

    root = Path(__file__).resolve().parents[2]
    man = json.loads((root / "release/CRI-1.0.0-rc1/manifest.json").read_text())
    assert man["configuration"]["fingerprint_sha256"] == rc_fingerprint()
    engine_files = ["app/candidate/config.py", "app/candidate/engine.py", "app/candidate/estimation.py",
                    "app/candidate/rc.py", "app/markets/profiles.py", "app/markets/hierarchical.py",
                    "app/liquidation/planning.py", "app/liquidation/policy.py", "app/credit/interest.py",
                    "app/historical_data/calendars.py"]
    for f in engine_files:
        assert hashlib.sha256((root / f).read_bytes()).hexdigest() == man["source"]["file_sha256"][f], f


def test_measurements_do_not_change_outcomes_and_costs_add_up() -> None:
    from app.candidate.lifecycle import metrics, paired_difference

    hs, bars, dates = _cohort_inputs()
    cohorts = [run_cohort(holdings=hs, bars=bars, origination=dates[i], term_sessions=30, seed=i, maturity=m,
                          config=CandidateConfig(n_paths=200), workout_sessions=20)
               for i, m in ((400, "default"), (410, "refinance"))]
    for c in cohorts:
        for v in c["variants"].values():
            assert v["execution_costs_intervention"] + v["execution_costs_workout"] == pytest.approx(
                v["execution_costs"], abs=1e-6)
            for cal in v["calibration"]:
                assert cal["censored"] == (cal["realized_level"] is None)
    m = metrics([c["variants"]["adaptive"] | {"origination": c["origination"]} for c in cohorts])
    assert "cost_intervention_share" in m and "cost_maturity_workout_share" in m
    d = paired_difference(cohorts, "adaptive", "fixed_psi_1.15", "margin_calls")
    assert d["pairs"] == 2 and len(d["ci95"]) == 2


def test_rc1_matched_origination_uses_rc1_capacity() -> None:
    from app.candidate.lifecycle import Variant
    from app.candidate.rc import RC_OVERRIDES

    hs, bars, dates = _cohort_inputs()
    eng = tuple((k, v) for k, v in RC_OVERRIDES if k != "capacity_utilisation")
    base = run_cohort(holdings=hs, bars=bars, origination=dates[300], term_sessions=5, seed=1, workout_sessions=1,
                      config=CandidateConfig(n_paths=200), variants=(Variant("rc1", "adaptive", engine=eng),),
                      origination_engine=eng, principal_scale=0.925)
    pol = run_cohort(holdings=hs, bars=bars, origination=dates[300], term_sessions=5, seed=1, workout_sessions=1,
                     config=CandidateConfig(n_paths=200, capacity_utilisation=0.925),
                     variants=(Variant("rc1", "adaptive", engine=eng),), origination_mode="policy")
    # Matched (scale 0.925 on RC1's engine) and policy-originated (RC1 utilisation) lend the same.
    assert base["principal"] == pytest.approx(pol["variants"]["rc1"]["principal"], rel=1e-9)


def test_rc2_measurements_and_options_leave_defaults_unchanged() -> None:
    """Report 17 review: realised interest, funded balance, ceiling and point-in-time
    settlement are opt-in or measurement-only."""
    from app.rc2.settlement import settlement_days
    hs, bars, dates = _cohort_inputs()
    kw: dict = {"holdings": hs, "bars": bars, "origination": dates[400], "term_sessions": 63, "seed": 3,
                "config": CandidateConfig(n_paths=300), "workout_sessions": 40}
    base = run_cohort(**kw)
    explicit = run_cohort(**kw, ceiling_cap=False, settlement="fixed")
    assert explicit == base
    for v in base["variants"].values():
        assert 0.0 <= v["interest_received"] <= v["interest_accrued"] + 1e-6
    # Compounding capitalises interest into principal; repaying it still counts as interest.
    repaid = run_cohort(**{**kw, "maturity": "repay", "term_sessions": 126,
                           "interest": InterestPolicy(0.25, accrual_frequency="monthly", compounding="compound")})
    for v in repaid["variants"].values():
        if v["status"] == "repaid":
            assert v["interest_received"] == pytest.approx(v["interest_accrued"], rel=1e-9, abs=1e-6)
            assert v["funded_principal_sessions"] < v["principal"] * v["calendar_sessions"] + 1e-6
        assert v["calendar_sessions"] >= v["sessions"]
        assert v["funded_principal_sessions"] <= v["principal"] * v["calendar_sessions"] + 1e-6
    # Contractual ceiling: a scaled principal never exceeds the client ceiling.
    big = run_cohort(**{**kw, "principal_scale": 5.0}, ceiling_cap=True)
    assert big["principal_binding"] == "contractual_ceiling"
    assert big["variants"][next(iter(big["variants"]))]["principal"] == pytest.approx(big["client_ceiling"])
    lim = run_cohort(**kw, max_principal=1000.0)
    assert lim["principal_binding"] == "institutional_limit"
    assert {v["principal"] for v in lim["variants"].values()} == {1000.0}
    # Point-in-time settlement.
    assert settlement_days("NGX", date(2025, 11, 27)) == 3
    assert settlement_days("NGX", date(2025, 11, 28)) == 2
    assert settlement_days("NGX", date(2026, 6, 1)) == 1
    assert settlement_days("NYSE", date(2024, 5, 24)) == 2 and settlement_days("NYSE", date(2024, 5, 28)) == 1
    pit = run_cohort(**kw, settlement="point_in_time")
    assert pit["settlement"] == "point_in_time"
    with pytest.raises(ValueError):
        run_cohort(**kw, settlement="tomorrow")


def test_workout_policies_on_common_paths() -> None:
    """RC2 maturity-workout research: identical path and seed for every policy. Selective
    sales never sell more than the RC1 sell-all workout and, when both recover, leave the
    borrower at least as well off net of execution cost; paydown-refinancing avoids a full
    workout and leaves the refinanced debt recorded."""
    hs, bars, dates = _cohort_inputs()
    kw: dict = {"holdings": hs, "bars": bars, "origination": dates[400], "term_sessions": 63, "seed": 3,
                "config": CandidateConfig(n_paths=200), "workout_sessions": 40, "principal_scale": 1.4}
    allv = run_cohort(**kw, maturity="default")
    assert allv == run_cohort(**kw, maturity="default", workout_policy="sell_all", refinance_policy="refuse")
    sel = run_cohort(**kw, maturity="default", workout_policy="selective")
    pln = run_cohort(**kw, maturity="default", workout_policy="planner")
    for n, a in allv["variants"].items():
        s, p = sel["variants"][n], pln["variants"][n]
        assert s["workout_policy"] == "selective" and p["workout_policy"] == "planner"
        assert s["executed_gross_workout"] <= a["executed_gross_workout"] + 1e-6
        assert s["execution_costs_workout"] <= a["execution_costs_workout"] + 1e-6
        if a["status"] == s["status"] == "recovered":
            assert s["lender_loss"] == 0.0
            assert s["workout_end"] >= s["workout_start"] >= 0
    ref = run_cohort(**{**kw, "origination": dates[300]}, maturity="refinance")
    pay = run_cohort(**{**kw, "origination": dates[300]}, maturity="refinance", workout_policy="selective",
                     refinance_policy="paydown")
    a, b = ref["variants"]["adaptive"], pay["variants"]["adaptive"]
    assert a["maturity_outcome"] == "refinance_refused" and b["maturity_outcome"] == "paydown_refinance"
    assert b["status"] == "recovered" and b["lender_loss"] == 0.0
    assert b["refinanced_amount"] > 0 and b["executed_gross_workout"] < a["executed_gross_workout"]
    # Refinanced only within the capacity of the collateral left after the paydown sales.
    assert b["refinanced_amount"] <= b["refinance_capacity"] + 1e-6
    assert not b["defaulted_at_maturity"]
    with pytest.raises(ValueError):
        run_cohort(**kw, workout_policy="fire_sale")


def test_paydown_is_sized_jointly_and_never_chases_capacity() -> None:
    """Paydown sells once, sized so the remaining collateral supports the refinanced balance;
    if it does not, the loan goes to a full workout instead of selling repeatedly."""
    hs, bars, dates = _cohort_inputs()
    for o in (300, 350):
        for sc in (1.4, 2.0):
            c = run_cohort(holdings=hs, bars=bars, origination=dates[o], term_sessions=63, seed=3,
                           maturity="refinance", config=CandidateConfig(n_paths=200), workout_sessions=40,
                           principal_scale=sc, workout_policy="selective", refinance_policy="paydown")
            for pol in ("sell_all", "planner"):
                alt = run_cohort(holdings=hs, bars=bars, origination=dates[o], term_sessions=63, seed=3,
                                 maturity="refinance", config=CandidateConfig(n_paths=200), workout_sessions=40,
                                 principal_scale=sc, workout_policy=pol, refinance_policy="paydown")
                for v in alt["variants"].values():
                    if v["maturity_outcome"] == "paydown_failed_full_workout":
                        assert v["censored"] or v["status"] in ("recovered", "loss")
                        assert v["residual_collateral_estimate"] == 0 or v["censored"]   # remaining holdings sold
            for v in c["variants"].values():
                assert v["maturity_outcome"] in ("refinanced", "paydown_refinance", "paydown_infeasible_full_workout",
                                                 "paydown_failed_full_workout", "in_recovery", "")
                if v["maturity_outcome"] == "paydown_refinance":
                    assert v["refinanced_amount"] <= v["refinance_capacity"] + 1e-6
                    assert not v["censored"]


def test_external_rule_benchmarks_lend_their_own_ltv_and_call_at_absolute_maintenance() -> None:
    from research.methodology_lab.candidate_validation import BENCH_VARIANTS
    hs, bars, dates = _cohort_inputs()
    kw: dict = {"holdings": hs, "bars": bars, "origination": dates[400], "term_sessions": 63, "seed": 3,
                "config": CandidateConfig(n_paths=200), "workout_sessions": 40, "principal_scale": 0.925}
    pol = run_cohort(**kw, origination_mode="policy", variants=BENCH_VARIANTS)
    for v in BENCH_VARIANTS:
        assert abs(pol["variants"][v.name]["initial_ltv"] - v.fixed_ltv) < 1e-9          # own rule, unscaled
    mat = run_cohort(**kw, origination_mode="matched", variants=BENCH_VARIANTS)
    ltvs = {round(x["initial_ltv"], 9) for x in mat["variants"].values()}
    assert len(ltvs) == 1                                                              # matched exposure
