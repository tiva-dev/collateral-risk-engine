from __future__ import annotations

import dataclasses

import numpy as np

from research.methodology_lab.ttc import TTCInputs, ttc


def _base(**kw: object) -> TTCInputs:
    rng = np.random.default_rng(1)
    i = TTCInputs(shares=1e4, price=100.0, sigma_start=0.02, sigma_anchor=0.02, residuals=rng.standard_t(5, 2000) / 1.29,
                  median_volume=1e6, zero_share=0.0, participation=0.1, extra_cost=0.002, impact_k=0.5,
                  limit=0.10, settle=2, annual_rate=0.25, cure=5, tenor_sessions=21)
    return dataclasses.replace(i, **kw)  # type: ignore[arg-type]


def test_liquid_low_volatility_collateral_gets_a_high_ltv() -> None:
    r = ttc(_base())
    assert 0.6 < r["starting_ltv"] < r["call_ltv"] < 0.95
    assert r["sessions_to_sell"] < 1


def test_size_beyond_the_market_lowers_the_ltv() -> None:
    small, big = ttc(_base()), ttc(_base(shares=1e6 * 0.1 * 30))      # 30 sessions to sell
    huge = ttc(_base(shares=1e6 * 0.1 * 600))                         # beyond the 120-session window
    assert big["starting_ltv"] < small["starting_ltv"]
    assert huge["sellable_share"] < 0.25 and huge["starting_ltv"] < 0.25


def test_volatility_lowers_and_the_price_limit_bounds_the_fall() -> None:
    calm, wild = ttc(_base()), ttc(_base(sigma_start=0.06, sigma_anchor=0.06))
    assert wild["starting_ltv"] < calm["starting_ltv"]
    h = wild["time_at_risk_sessions"]
    assert wild["bad_case_fall"] <= 1 - 0.9 ** h + 1e-9


def test_term_raises_the_chance_of_a_call_not_the_bad_case_fall() -> None:
    short, long = ttc(_base(tenor_sessions=21)), ttc(_base(tenor_sessions=252))
    assert abs(short["call_ltv"] - long["call_ltv"]) < 1e-9
    assert long["p_call_during_term"] > short["p_call_during_term"]
