"""RC2: the lending contract as the engine sees it.

Origination capacity is a statement about one obligation path. RC1 projects the
obligation with compound monthly interest and nothing else. Here the path is
built from the contract actually offered, per session, normalised so that
G[0] = 1 is the obligation at drawdown:

* ``capitalised``    interest compounds into the balance at each accrual date;
* ``accrued_simple`` interest accrues on principal, payable at maturity (no compounding);
* ``serviced``       interest is paid by the borrower at each servicing date, so the
                     obligation returns to outstanding principal on those dates
                     (``servicing_reliability`` < 1 accrues the missed share instead);
* ``prepaid``        interest for the term is deducted at drawdown: the obligation stays
                     at principal and the cash disbursed is lower.

Fees: an up-front fee is either paid in cash (no effect on the obligation) or
financed (added to the obligation at drawdown, lowering the disbursable
amount); a periodic fee accrues like interest. Amortisation reduces principal
at servicing dates when the borrower pays as scheduled.

Which inputs matter, and where:

* Origination capacity depends on the obligation path in two places: over the
  5-session first-passage horizon (a 25% capitalised rate moves the obligation
  by about 0.5%, a small effect), and inside the margin-call level, which
  discounts recovery proceeds by obligation growth until the exit and settlement
  are complete. For a fast exit that is also small; for a slow exit (a large or
  thin position selling for many sessions) capitalised interest and higher rates
  lower capacity materially, and serviced interest raises it.
* The intervention profile over the term (probability of a margin call within
  1 and 3 months, and the date a margin call is reached on obligation growth
  alone at unchanged prices) depends strongly on the contract: a one-year loan
  with capitalised interest drifts towards its margin-call level, a serviced
  loan does not.
* Grace, execution and settlement arrangements change the recovery simulation
  itself (margin-call and forced levels) through the execution policy.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np

from app.liquidation.planning import (
    calendar_days,  # the engine's convention: 5 sessions = 7 days
)

INTEREST_TREATMENTS = ("capitalised", "accrued_simple", "serviced", "prepaid")


@dataclass(frozen=True)
class ContractTerms:
    annual_rate: float = 0.25
    tenor_days: int = 365
    interest_treatment: str = "capitalised"
    accrual_period_days: int = 30          # capitalisation / servicing period
    servicing_reliability: float = 1.0     # share of scheduled payments the borrower makes
    upfront_fee_rate: float = 0.0
    fee_financed: bool = False
    periodic_fee_rate: float = 0.0         # annual, accrues like interest
    amortisation: str = "bullet"           # bullet | linear (principal repaid at servicing dates)
    margin_call_grace_sessions: int = 1     # RC1's execution-policy defaults
    liquidation_delay_sessions: int = 0
    settlement_days: int = 1
    # Borrower behaviour and refinancing: scenario inputs of the lifecycle validation
    # (app/candidate/lifecycle.py). They do not change origination capacity, which is
    # set before any borrower response; the Lab states this.
    refinancing_allowed: bool = True
    cure_probability: float = 0.5

    def __post_init__(self) -> None:
        if self.interest_treatment not in INTEREST_TREATMENTS:
            raise ValueError(f"interest_treatment must be one of {INTEREST_TREATMENTS}")
        if self.amortisation not in ("bullet", "linear"):
            raise ValueError("amortisation must be bullet or linear")
        for k in ("annual_rate", "upfront_fee_rate", "periodic_fee_rate"):
            if not 0 <= getattr(self, k) <= 2:
                raise ValueError(f"{k} must be between 0 and 2")
        for k in ("servicing_reliability", "cure_probability"):
            if not 0 <= getattr(self, k) <= 1:
                raise ValueError(f"{k} must be between 0 and 1")
        if self.tenor_days < 1 or self.accrual_period_days < 1:
            raise ValueError("tenor_days and accrual_period_days must be positive")

    @property
    def tenor_sessions(self) -> int:
        return max(1, round(self.tenor_days * 5 / 7))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def obligation_path(c: ContractTerms, sessions: int | None = None) -> np.ndarray:
    """G[t], t = 0..sessions (default: the term): obligation after t sessions over the
    obligation at drawdown, under the contract's interest, fee and repayment terms."""
    n = c.tenor_sessions if sessions is None else sessions
    rate = c.annual_rate + c.periodic_fee_rate
    principal = 1.0
    capitalised = 0.0          # interest added to the balance
    accrued = 0.0              # interest accrued, not yet capitalised or paid
    g = np.ones(n + 1)
    last_day = 0.0
    period = float(c.accrual_period_days)
    n_periods = max(1, math.ceil(c.tenor_days / period))
    for t in range(1, n + 1):
        day = calendar_days(t)
        if c.interest_treatment != "prepaid":
            base = principal + (capitalised if c.interest_treatment == "capitalised" else 0.0)
            accrued += base * rate * (day - last_day) / 365.0
        if int(day // period) > int(last_day // period):          # a period boundary passed
            if c.interest_treatment == "capitalised":
                capitalised += accrued
                accrued = 0.0
            elif c.interest_treatment == "serviced":
                accrued *= 1.0 - c.servicing_reliability
            if c.amortisation == "linear" and day <= c.tenor_days + 1e-9:
                principal = max(0.0, principal - c.servicing_reliability / n_periods)
        last_day = day
        g[t] = principal + capitalised + accrued
    return g


def disbursement(c: ContractTerms, obligation: float) -> dict[str, float]:
    """Cash disbursed for a drawdown obligation: financed fees and prepaid interest are
    deducted; a cash fee is paid separately by the borrower."""
    fee = c.upfront_fee_rate * obligation
    prepaid = c.annual_rate * c.tenor_days / 365.0 * obligation if c.interest_treatment == "prepaid" else 0.0
    principal = obligation / (1.0 + c.upfront_fee_rate) if c.fee_financed else obligation
    cash = principal - prepaid
    return {"obligation_at_drawdown": obligation, "principal": principal, "financed_fee": obligation - principal,
            "cash_fee_payable_by_borrower": 0.0 if c.fee_financed else fee, "prepaid_interest": prepaid,
            "cash_disbursed": max(0.0, cash)}


def drift_to_level(g: np.ndarray, start_ratio: float, level_ratio: float) -> int | None:
    """First session at which obligation growth alone, at unchanged collateral value,
    carries a loan from ``start_ratio`` to ``level_ratio`` of collateral value."""
    if start_ratio <= 0:
        return None
    hit = np.nonzero(start_ratio * g >= level_ratio)[0]
    return int(hit[0]) if hit.size else None
