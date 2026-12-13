"""The single contractual accounting model of a drawdown (directive §7).

One definition, used by the lifecycle simulator, the contract helper and product
booking, so the same verified obligation produces the same cash flows everywhere:

* ``obligation``      the debt at drawdown: the exposure CRI verified and the institution
                      approved. Booking can never create a larger debt.
* ``financed fee``    an up-front fee added to the obligation: ``obligation = cash
                      principal x (1 + fee rate)``. It is part of the debt and is
                      received as the debt is repaid.
* ``cash fee``        an up-front fee paid separately by the borrower (not in the debt):
                      ``fee rate x cash principal``.
* ``prepaid interest`` interest for the term deducted from the cash advanced; the
                      obligation stays at principal and no contract interest accrues
                      until maturity (periodic fees still do).
* ``cash disbursed``  what the lender actually funds: cash principal less prepaid
                      interest. Funding cost accrues on the funded balance, never on
                      financed fees or prepaid interest.

Monetary amounts are ``Decimal`` rounded half-even to the cent; simulations take floats of
these exact values.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

CENT = Decimal("0.01")


def money(x: Any) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class Drawdown:
    obligation: Decimal
    cash_principal: Decimal
    financed_fee: Decimal
    cash_fee: Decimal
    prepaid_interest: Decimal
    cash_disbursed: Decimal

    @property
    def funded_share(self) -> float:
        """Share of each unit of obligation the lender actually funded."""
        return float(self.cash_disbursed / self.obligation) if self.obligation > 0 else 0.0

    @property
    def fee_share(self) -> float:
        """Share of each unit of obligation that is financed fee (fee income when repaid)."""
        return float(self.financed_fee / self.obligation) if self.obligation > 0 else 0.0

    def as_dict(self) -> dict[str, float]:
        return {"obligation_at_drawdown": float(self.obligation), "principal": float(self.cash_principal),
                "financed_fee": float(self.financed_fee), "cash_fee_payable_by_borrower": float(self.cash_fee),
                "prepaid_interest": float(self.prepaid_interest), "cash_disbursed": float(self.cash_disbursed),
                "funded_share": self.funded_share}


def drawdown(c: Any, obligation: Any) -> Drawdown:
    """``c``: ``ContractTerms`` or its dict. ``obligation``: the verified debt at drawdown."""
    get = (lambda k, d=None: c.get(k, d)) if isinstance(c, dict) else (lambda k, d=None: getattr(c, k, d))
    o = money(obligation)
    if o < 0:
        raise ValueError("obligation must be non-negative")
    r = Decimal(str(get("upfront_fee_rate", 0.0) or 0.0))
    if bool(get("fee_financed", False)):
        principal = money(o / (Decimal(1) + r))
        financed, cash_fee = o - principal, Decimal(0)
    else:
        principal, financed = o, Decimal(0)
        cash_fee = money(principal * r)
    prepaid = Decimal(0)
    if get("interest_treatment") == "prepaid":
        prepaid = money(Decimal(str(get("annual_rate"))) * Decimal(int(get("tenor_days"))) / Decimal(365) * o)
    cash = max(Decimal(0), principal - prepaid)
    return Drawdown(o, principal, financed, cash_fee, prepaid, cash)
