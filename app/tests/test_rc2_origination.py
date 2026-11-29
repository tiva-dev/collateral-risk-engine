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
    assert serviced.max() < 1.025 and np.all(prepaid == 1.0)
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
