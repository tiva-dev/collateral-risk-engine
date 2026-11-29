"""RC2 origination: RC1 reproduced exactly; persistent liquidity state; trace."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import numpy as np

import app.candidate.engine as eng
from app.candidate.engine import CandidateEngine, data_key
from app.candidate.rc import rc_config
from app.core.enums import AssetType
from app.core.models import Holding, Loan, MarketData, Policy
from app.credit.interest import InterestPolicy
from app.liquidation.policy import LiquidationExecutionPolicy
from app.rc2.origination import RC2Engine, RC2Options, contractual_growth


def stale_bars(seed: int, n: int = 420, stale: float = 0.48, vol: float = 0.02) -> list[dict]:
    """A thin, tick-constrained name: about half the sessions close unchanged, all trade."""
    rng = np.random.default_rng(seed)
    d, out, p = date(2024, 1, 1), [], 40.0
    while len(out) < n:
        if d.weekday() < 5:
            if rng.random() >= stale:
                p *= float(np.exp(rng.standard_t(4) * vol * np.sqrt(0.5) / np.sqrt(1 - stale)))
            out.append({"bar_date": d, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p,
                        "volume": 4e6, "range_reported": True, "volume_reported": True})
        d += timedelta(days=1)
    return out


def _inputs(bars: list[dict], value: float = 5e6):
    h = Holding("GTX", AssetType.LISTED_EQUITY, value / bars[-1]["close"], "USD", "NYSE")
    asof = datetime.combine(bars[-1]["bar_date"], time(21), UTC)
    md = {h.stable_key: MarketData("GTX", bars[-1]["close"], timestamp=asof)}
    return [h], md, {data_key(h): bars}, asof


def _run(engine: CandidateEngine, hs, md, bars, asof):
    return engine.evaluate("t", hs, Loan(1.0), Policy.default(), md, bars=bars,
                           execution_policy=LiquidationExecutionPolicy(), interest_policy=InterestPolicy(0.25),
                           as_of=asof, seed=7, plan=False)


def test_instantaneous_mode_reproduces_rc1_exactly() -> None:
    hs, md, bars, asof = _inputs(stale_bars(3))
    cfg = rc_config(n_paths=500)
    a = _run(CandidateEngine(cfg), hs, md, bars, asof).thresholds
    b = _run(RC2Engine(cfg, options=RC2Options("instantaneous")), hs, md, bars, asof).thresholds
    for k in ("initial_capacity_uncapped", "margin_call", "forced_recovery", "early_warning"):
        assert a[k] == b[k], k


def test_one_session_without_a_fill_is_a_delay_not_an_impairment() -> None:
    hs, md, bars, asof = _inputs(stale_bars(5))
    cfg = rc_config(n_paths=800)
    rc1 = RC2Engine(cfg, options=RC2Options("instantaneous", trace=True))
    th1 = _run(rc1, hs, md, bars, asof).thresholds
    rc2 = RC2Engine(cfg, options=RC2Options("persistent", trace=True))
    th2 = _run(rc2, hs, md, bars, asof).thresholds
    v = _run(CandidateEngine(cfg), hs, md, bars, asof).portfolio_market_value
    tr = rc1.trace
    assert tr is not None and rc2.trace is not None
    # The same margin-call level (recovery simulation unchanged) ...
    assert th1["margin_call"] == th2["margin_call"]
    # ... but RC1 reads a no-fill session as a liquidity collapse at its first passage.
    assert tr.shares["paths_with_a_no_fill_session"] > 0.5
    assert th1["initial_capacity_uncapped"] / v < 0.3
    assert th2["initial_capacity_uncapped"] > 2 * th1["initial_capacity_uncapped"]
    assert tr.capacity["instantaneous"] <= tr.capacity["persistent"] <= tr.capacity["none"] + 1e-12
    # Trace of the quantile path that sets RC1's capacity: a no-fill session hits the floor.
    qp = tr.quantile_path
    assert max(qp["liquidity_factor"]) > 4.0 and not all(all(r) for r in qp["filled"])


def test_contractual_growth_is_used_and_restored() -> None:
    hs, md, bars, asof = _inputs(stale_bars(9, stale=0.0))
    cfg = rc_config(n_paths=400)
    orig = eng.obligation_growth
    base = _run(RC2Engine(cfg), hs, md, bars, asof).thresholds["initial_capacity_uncapped"]
    steep = np.cumprod(np.full(400, 1.01))
    with contractual_growth(np.concatenate([[1.0], steep])):
        lower = _run(RC2Engine(cfg), hs, md, bars, asof).thresholds["initial_capacity_uncapped"]
    assert eng.obligation_growth is orig
    assert lower < base


def test_contract_paths() -> None:
    from app.rc2.contract import (
        ContractTerms,
        disbursement,
        drift_to_level,
        obligation_path,
    )
    cap = obligation_path(ContractTerms(annual_rate=0.25, tenor_days=365, interest_treatment="capitalised"))
    simple = obligation_path(ContractTerms(annual_rate=0.25, tenor_days=365, interest_treatment="accrued_simple"))
    serviced = obligation_path(ContractTerms(annual_rate=0.25, tenor_days=365, interest_treatment="serviced"))
    prepaid = obligation_path(ContractTerms(annual_rate=0.25, tenor_days=365, interest_treatment="prepaid"))
    assert 1.27 < cap[-1] < 1.30 and 1.24 < simple[-1] < 1.26 and cap[-1] > simple[-1]
    assert serviced.max() < 1.025 and prepaid.max() < 1.003      # prepaid: covered to maturity
    # serviced interest resets at each period: no drift to a margin call at unchanged prices
    assert drift_to_level(serviced, 0.75, 0.7957) is None
    assert drift_to_level(cap, 0.75, 0.7957) is not None
    d = disbursement(ContractTerms(interest_treatment="prepaid", tenor_days=365, annual_rate=0.2), 100.0)
    assert abs(d["cash_disbursed"] - 80.0) < 1e-9
    f = disbursement(ContractTerms(upfront_fee_rate=0.02, fee_financed=True), 102.0)
    assert abs(f["principal"] - 100.0) < 1e-9
    amort = obligation_path(ContractTerms(interest_treatment="serviced", amortisation="linear", tenor_days=360))
    assert amort[-1] < 0.05


def test_intervention_profile_is_monotone_in_balance() -> None:
    hs, md, bars, asof = _inputs(stale_bars(11))
    e = RC2Engine(rc_config(n_paths=600))
    r = _run(e, hs, md, bars, asof)
    v = r.portfolio_market_value
    lo, hi = e.intervention_profile(0.3 * v), e.intervention_profile(0.7 * v)
    for h in ("5", "21", "63"):
        assert lo["p_margin_call_within"][h] <= hi["p_margin_call_within"][h]
    assert lo["p_margin_call_within"]["5"] <= lo["p_margin_call_within"]["63"]


def test_contract_paths_are_request_local_under_concurrency() -> None:
    from concurrent.futures import ThreadPoolExecutor

    hs, md, bars, asof = _inputs(stale_bars(13, stale=0.1))
    cfg = rc_config(n_paths=400)
    steep = np.cumprod(np.full(500, 1.02))

    def rc1() -> float:
        return _run(CandidateEngine(cfg), hs, md, bars, asof).thresholds["margin_call"]

    def rc2_steep() -> float:
        return _run(RC2Engine(cfg).set_growth(steep), hs, md, bars, asof).thresholds["margin_call"]
    base, steep_alone = rc1(), rc2_steep()
    assert steep_alone < base
    with ThreadPoolExecutor(8) as pool:
        futs = [pool.submit(rc1 if i % 2 else rc2_steep) for i in range(24)]
        got = [f.result() for f in futs]
    assert all(g == (base if i % 2 else steep_alone) for i, g in enumerate(got))


def test_no_trade_is_evidence_and_missing_is_not() -> None:
    from app.rc2.bars import engine_bars, volume_evidence
    from app.rc2.origination import no_fill_evidence
    rows = [{"date": date(2025, 9, 1) + timedelta(days=i), "open": 10, "high": 10.1, "low": 9.9, "close": 10,
             "adj_close": 10, "volume": (0.0 if i % 10 == 0 else 1e5), "volume_reported": True} for i in range(200)]
    rows += [{"date": date(2026, 4, 1) + timedelta(days=i), "open": 10, "high": 10.1, "low": 9.9, "close": 10,
              "adj_close": 10, "volume": None, "volume_reported": False} for i in range(50)]
    b = engine_bars("NGX", rows, None, 1e6)
    kinds = {x["volume_source"] for x in b}
    assert kinds == {"observed", "observed_no_trade", "missing"}
    nf = no_fill_evidence(b, RC2Options(no_fill_model="evidence"))
    assert nf["observed_sessions"] == 200 and nf["no_trade_sessions"] == 20
    assert 0.1 < nf["posterior_quantile"] < 0.2 and nf["p_no_fill"] == min(0.95, nf["posterior_quantile"] * 1.5)
    assert volume_evidence(b, 60)["evidence_basis"] == "insufficient volume evidence"
    pre = engine_bars("NGX", [dict(r, date=date(2025, 1, 2)) for r in rows[:5]], 20, 1e6)
    assert {x["volume_source"] for x in pre} == {"assumption_liq20d"}


def test_distress_path_ignores_scheduled_payments() -> None:
    from app.rc2.contract import ContractTerms, obligation_path
    c = ContractTerms(interest_treatment="serviced", amortisation="linear", tenor_days=360)
    perf, dist = obligation_path(c, 300, "performing"), obligation_path(c, 300, "distress")
    assert perf[-1] < 0.1 and dist.min() >= 1.0 and np.all(np.isfinite(dist))
    assert np.all(obligation_path(ContractTerms(interest_treatment="prepaid"), 240, "distress")[:240] < 1.01)


def test_rc1_parity_when_the_ceiling_binds() -> None:
    from app.rc2.assess import LenderPolicy, Position, assess
    from app.rc2.contract import ContractTerms
    hs, md, bars, asof = _inputs(stale_bars(17, stale=0.0))
    lp = LenderPolicy(listed_equity_ltv=0.10)
    cfg = rc_config(n_paths=400)
    ev = CandidateEngine(cfg).evaluate("t", hs, Loan(1.0), lp.to_policy(), md, bars=bars,
                                       execution_policy=LiquidationExecutionPolicy(),
                                       interest_policy=InterestPolicy(0.25, accrual_frequency="monthly",
                                                                      compounding="compound"),
                                       as_of=asof, seed=7, plan=False)
    th, v = ev.thresholds, ev.portfolio_market_value
    want = min(th["initial_capacity_uncapped"], th["client_ceiling"]) * cfg.capacity_utilisation / v
    pos = Position(hs, bars, {"GTX": bars[next(iter(bars))][-1]["close"]}, asof.date(), {}, "USD")
    got = assess(pos, "rc1", ContractTerms(annual_rate=0.25), lp, n_paths=400, seed=7)
    assert got["approved_ltv"] == want and got["binding"] == "institutional ceiling"


def test_lifetime_is_finite_on_extreme_paths() -> None:
    from app.rc2.assess import LenderPolicy, Position, assess
    from app.rc2.contract import ContractTerms
    hs, _md, bars, asof = _inputs(stale_bars(21, stale=0.0, vol=0.08))
    pos = Position(hs, bars, {"GTX": bars[next(iter(bars))][-1]["close"]}, asof.date(), {}, "USD")
    for m in ("rc2", "fixed_regT_50"):
        r = assess(pos, m, ContractTerms(annual_rate=0.25, tenor_days=540), LenderPolicy(), n_paths=600, seed=3)
        a = r["lifetime"]["at_approved"]
        assert a is not None and np.isfinite(a["expected_loss_share"]), (m, a)
