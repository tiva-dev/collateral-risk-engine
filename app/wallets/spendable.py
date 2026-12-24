"""What a balance can pay for right now, and which balances pay.

Every asset that isn't USDC is treated like collateral for a few seconds: the payment goes out in USDC and
enough of the asset is sold to cover it. So its spendable value is what a sale would surely bring within the
next couple of minutes, worked out again from live figures at every request:

    spendable = sellable × (1 − price impact − price move − fees)

  sellable      no more than a share of what the market can absorb. A balance bigger than its market is worth
                far less than its price says, which is the usual case for memecoins.
  price impact  what a sale that size moves the market, from the depth within 2% of the price
  price move    a four-sigma move over the time a sale takes, from the asset's own recent volatility

With seconds, not months, at stake the result is high: about 99% for ether, mid-90s for a liquid memecoin. An
asset with no fresh price, depth or volatility counts as nothing. It is never guessed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

HORIZON = 120.0                      # seconds a sale may take, pessimistically
SIGMAS = 4.0
MAX_PRICE_AGE = 60.0
MAX_DEPTH_SHARE = 0.5                # of the depth within 2%: impact stays under about 1%
MAX_CUT = 0.045                      # under the contract's own 5% loss limit, or the sale could be refused
MAX_ASSETS = 4                       # per payment
SELL_OVER = 0.003                    # on top of the cut, so a payment never falls a cent short; the change is the owner's


@dataclass(frozen=True)
class Asset:
    """One balance on one network. Prices in dollars; ``depth`` is what can be sold within 2% of the price."""
    network: str
    symbol: str
    token: str
    amount: float
    price: float
    price_age: float = 0.0
    depth: float = 0.0
    daily_vol: float = 0.0
    fee: float = 0.003
    reserved: float = 0.0            # tokens already promised: pending debits, transfers and open exit requests
    is_usdc: bool = False


@dataclass(frozen=True)
class Use:
    asset: Asset
    covers: float                    # dollars of the payment
    sell: float                      # tokens to sell (0 for USDC)


@dataclass
class Plan:
    approved: bool
    network: str = ""
    uses: list[Use] = field(default_factory=list)
    reason: str = ""


def cut(a: Asset, dollars: float) -> float | None:
    """The part of a sale of ``dollars`` that may be lost, or None if it can't be relied on."""
    if a.is_usdc:
        return 0.0
    if not (a.price > 0 and a.depth > 0 and a.daily_vol > 0) or a.price_age > MAX_PRICE_AGE:
        return None
    if not all(math.isfinite(x) for x in (a.price, a.depth, a.daily_vol, a.fee)):
        return None
    impact = 0.02 * dollars / a.depth
    move = SIGMAS * a.daily_vol * math.sqrt(HORIZON / 86_400)
    total = impact + move + a.fee
    return total if total <= MAX_CUT else None


def spendable(a: Asset) -> float:
    """Dollars of a payment this balance covers, today and at this size."""
    value = max(0.0, a.amount - a.reserved) * a.price
    if a.is_usdc or value <= 0:
        return value
    size = min(value, a.depth * MAX_DEPTH_SHARE)
    c = cut(a, size)
    if c is None:                                           # too volatile or thin at that size: how much is fine?
        base = cut(a, 0.0)
        if base is None:
            return 0.0
        size = min(size, (MAX_CUT - base) / 0.02 * a.depth)
        c = cut(a, size * (1 - 1e-9))
        if c is None:
            return 0.0
    return size * (1 - c - SELL_OVER)


def ltv(a: Asset) -> float:
    value = max(0.0, a.amount - a.reserved) * a.price
    return spendable(a) / value if value > 0 else 0.0


def plan(amount: float, assets: list[Asset], order: list[str] | None = None) -> Plan:
    """Which network and balances pay ``amount`` dollars. One payment is one transaction on one network, and the
    money lands in the Master wallet's address there. USDC first, then the owner's chosen ``order`` of symbols,
    then the cheapest to sell. Of the networks that can pay, the one that sells least."""
    if not (amount > 0 and math.isfinite(amount)):
        raise ValueError("the amount must be positive")
    rank = {s.upper(): i for i, s in enumerate(order or [])}
    best: tuple[float, float, str, list[Use]] | None = None
    for net in sorted({a.network for a in assets}):
        here = [(a, spendable(a)) for a in assets if a.network == net]
        here = sorted(((a, s) for a, s in here if s > 0),
                      key=lambda x: (not x[0].is_usdc, rank.get(x[0].symbol.upper(), len(rank)), 1 - ltv(x[0]), -x[1], x[0].symbol))
        uses: list[Use] = []
        left, sold, lost = amount, 0.0, 0.0
        for a, s in here:
            if left <= 1e-9 or len(uses) == MAX_ASSETS:
                break
            covers = min(s, left)
            if a.is_usdc:
                uses.append(Use(a, covers, 0.0))
            else:
                c = cut(a, covers) or 0.0
                dollars = covers / (1 - c - SELL_OVER)
                uses.append(Use(a, covers, min(a.amount - a.reserved, dollars / a.price)))
                sold, lost = sold + covers, lost + dollars - covers
            left -= covers
        if left <= 1e-9 and (best is None or (sold, lost) < best[:2]):
            best = (sold, lost, net, uses)
    if best is None:
        total = sum(spendable(a) for a in assets)
        return Plan(False, reason="spread_across_networks" if total >= amount else "insufficient_funds")
    return Plan(True, best[2], best[3])
