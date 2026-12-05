"""Time-to-cash LTV (5-6 Dec): a transparent alternative to the simulated lifecycle search.

The question it answers: if the borrower stops responding at a margin call, how far could the
collateral fall before the lender has the cash, and what does selling cost? Every input comes
from the same estimators the engine uses (central volatility, volume model, execution costs):

1. Sessions to sell: the position at the allowed share of the typical session's volume. Only
   what can be sold within the sale window (120 sessions) backs the loan.
2. Time at risk: the cure period plus the average wait of a share in the sale.
3. Bad-case fall at the stated confidence (99%): the stock's own historical shocks, scaled to
   the volatility expected over the time at risk (starting at today's level and reverting to the
   long-run level), never beyond the fall the daily price limit allows.
4. Selling cost: spread and market impact at the participation rate.
5. Interest accrued until the cash arrives.

   call level   = sellable share x (1 - fall) x (1 - cost) / (1 + interest)
   starting LTV = call level x (1 - the first month's 1-in-10 fall) / (1 + a month's interest)

so at most about one borrower in ten is called in the first month. The loan term enters through
interest and through the borrower metrics (chance of a call during the term).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np

SALE_WINDOW = 120
REVERSION = 1.0 / 63.0


@dataclass(frozen=True)
class TTCInputs:
    shares: float
    price: float
    sigma_start: float           # daily
    sigma_anchor: float          # daily, long run
    residuals: np.ndarray        # standardised historical shocks (centred)
    median_volume: float         # shares per session
    zero_share: float            # share of sessions without trades
    participation: float
    extra_cost: float            # spread and fees, as a fraction of price
    impact_k: float
    limit: float | None          # daily price limit (NGX 10%)
    settle: int
    annual_rate: float
    cure: int = 5
    tenor_sessions: int = 21


@dataclass(frozen=True)
class TTCPolicy:
    confidence: float = 0.99      # bad-case fall at the call
    first_month_call_share: float = 0.10
    month: int = 21


def _vol_path(i: TTCInputs, n: int) -> np.ndarray:
    t = np.arange(1, n + 1)
    var = i.sigma_anchor ** 2 + (i.sigma_start ** 2 - i.sigma_anchor ** 2) * (1 - REVERSION) ** t
    return np.sqrt(np.maximum(var, 1e-16))


def _paths(i: TTCInputs, n: int, m: int, rng: np.random.Generator) -> np.ndarray:
    """Cumulative log returns (m, n): bootstrapped shocks on the volatility path, each session
    capped at the price limit (a quarter of the excess carried to the next session, as
    calibrated on NGX history)."""
    z = i.residuals[rng.integers(0, i.residuals.size, size=(m, n))]
    r = z * _vol_path(i, n)[None, :]
    if i.limit:
        lo, hi = math.log(1 - i.limit), math.log(1 + i.limit)
        carry = np.zeros(m)
        out = np.empty_like(r)
        for k in range(n):
            x = r[:, k] + carry
            c = np.clip(x, lo, hi)
            carry = 0.25 * (x - c)
            out[:, k] = c
        r = out
    return np.cumsum(r, axis=1)


DEFAULT_POLICY = TTCPolicy()


def ttc(i: TTCInputs, pol: TTCPolicy = DEFAULT_POLICY, seed: int = 7, m: int = 20000) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    per_session = i.participation * i.median_volume * max(0.0, 1.0 - i.zero_share)
    n_sell = math.inf if per_session <= 0 else i.shares / per_session
    sellable = 1.0 if n_sell <= SALE_WINDOW else (SALE_WINDOW / n_sell if math.isfinite(n_sell) else 0.0)
    n_eff = min(n_sell, SALE_WINDOW)
    h = max(1, math.ceil(i.cure + (n_eff + 1) / 2))
    cum = _paths(i, h, m, rng)
    fall = 1.0 - math.exp(float(np.quantile(cum[:, -1], 1 - pol.confidence)))
    sig_h = float(np.sqrt((_vol_path(i, h) ** 2).mean()))
    frac = min(1.0, i.participation)
    cost = i.extra_cost + i.impact_k * sig_h * math.sqrt(frac)
    days_to_cash = i.cure + math.ceil(n_eff) + i.settle
    interest = i.annual_rate * days_to_cash / 252
    call = sellable * (1 - fall) * max(0.0, 1 - cost) / (1 + interest)
    mo = min(pol.month, max(1, i.tenor_sessions))
    cm = _paths(i, mo, m, rng)
    g = 1.0 - math.exp(float(np.quantile(cm.min(axis=1), pol.first_month_call_share)))
    ltv0 = max(0.0, call * (1 - g) / (1 + i.annual_rate * mo / 252))
    # Borrower view over the whole term: chance of at least one call (debt growing with interest).
    tn = max(1, min(i.tenor_sessions, 252))
    ct = _paths(i, tn, 4000, rng)
    debt = ltv0 * (1 + i.annual_rate * np.arange(1, tn + 1) / 252)
    p_call = float((debt[None, :] > call * np.exp(ct)).any(axis=1).mean()) if call > 0 else 1.0
    return {"starting_ltv": ltv0, "call_ltv": call, "sessions_to_sell": n_sell, "sellable_share": sellable,
            "time_at_risk_sessions": h, "bad_case_fall": fall, "selling_cost": cost, "interest_to_cash": interest,
            "first_month_cushion_fall": g, "p_call_during_term": p_call,
            "daily_vol_start": i.sigma_start, "daily_vol_long_run": i.sigma_anchor,
            "inputs": {k: v for k, v in asdict(i).items() if k != "residuals"}}


def inputs_from_model(m: Any, annual_rate: float, cure: int, tenor_sessions: int) -> TTCInputs:
    """The engine's own estimates for a single-instrument model built with the central method."""
    ins = m.ins[0]
    est = ins.est
    vol = ins.vol
    res = np.asarray(est.residuals, dtype=float)
    res = (res - res.mean()) / max(float(res.std()), 1e-9)
    return TTCInputs(shares=float(m.qty[0]), price=float(ins.price),
                     sigma_start=float(est.sigma_start or est.sigma_used),
                     sigma_anchor=float(est.sigma_anchor or est.sigma_used), residuals=res,
                     median_volume=float(vol.median_volume), zero_share=float(vol.zero_share),
                     participation=float(ins.participation), extra_cost=float(ins.extra_cost),
                     impact_k=float(m.impact_k), limit=ins.limit, settle=int(m.settle), annual_rate=annual_rate,
                     cure=cure, tenor_sessions=tenor_sessions)
