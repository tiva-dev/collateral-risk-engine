"""NGX pricing-methodology rule (Dealing Members' Rules, Pricing Methodology): the published
price of an equity changes only when at least a minimum quantity trades. Until 14 Aug 2026 the
minimum was a uniform 100,000 units; from Monday 17 Aug 2026 it is tiered by price (Group A,
N1,000 and above: 10,000 units; Group B, N500 to N999.99: 50,000; Group C, below N500: 100,000).

A session whose close is unchanged and whose volume is below the minimum therefore says nothing
about the price: trades too small to move it may have happened at any level."""

from __future__ import annotations

from datetime import date

TIERED_FROM = date(2026, 8, 17)


def min_units_to_move_price(d: date, price: float) -> float:
    if d >= TIERED_FROM:
        if price >= 1000:
            return 10_000.0
        if price >= 500:
            return 50_000.0
    return 100_000.0
