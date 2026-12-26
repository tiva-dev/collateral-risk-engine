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
from dataclasses import dataclass, field, replace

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
    reserved: float = 0.0            # tokens already promised: pending debits and transfers
    is_usdc: bool = False
    pool: str = ""                   # assets of one network with the same one are sold into the same market
    sold: float = 0.0                # dollars already being sold into it: payments on their way, and earlier sales of this one


@dataclass(frozen=True)
class Use:
    asset: Asset
    covers: float                    # dollars of the payment
    sell: float                      # tokens to sell (0 for USDC)
    worth: float = 0.0               # dollars, by the price, of what is sold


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
    impact = 0.02 * (dollars + 2 * a.sold) / a.depth        # what was sold before has moved the price twice as far as its own average
    move = SIGMAS * a.daily_vol * math.sqrt(HORIZON / 86_400)
    total = impact + move + a.fee
    return total if total <= MAX_CUT else None


def spendable(a: Asset) -> float:
    """Dollars of a payment this balance covers, today and at this size."""
    value = max(0.0, a.amount - a.reserved) * a.price
    if a.is_usdc or value <= 0:
        return value
    size = min(value, a.depth * MAX_DEPTH_SHARE - a.sold)
    if size <= 0:
        return 0.0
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


def gross(a: Asset, covers: float) -> float:
    """Dollars' worth to sell so that ``covers`` surely comes out."""
    return covers / (1 - (cut(a, covers) or 0.0) - SELL_OVER)


def together(assets: list[Asset]) -> list[float]:
    """What each covers when all are used, in this order: two balances sold into one market share its depth."""
    used: dict[tuple[str, str], float] = {}
    out = []
    for a in assets:
        k = (a.network, a.pool)
        if a.pool:
            a = replace(a, sold=a.sold + used.get(k, 0.0))
        s = spendable(a)
        if a.pool and s > 0:
            used[k] = used.get(k, 0.0) + gross(a, s)
        out.append(s)
    return out


def ltv(a: Asset) -> float:
    value = max(0.0, a.amount - a.reserved) * a.price
    return spendable(a) / value if value > 0 else 0.0


def _in_turn(assets: list[Asset], order: list[str] | None) -> list[tuple[Asset, float]]:
    """One network's balances as a payment uses them, each with what it covers after the ones before it: USDC first, then the
    owner's chosen ``order`` of symbols, then the cheapest to sell. Two that are sold into one market share it."""
    rank = {s.upper(): i for i, s in enumerate(order or [])}
    here = sorted(((a, s) for a in assets if (s := spendable(a)) > 0),
                  key=lambda x: (not x[0].is_usdc, rank.get(x[0].symbol.upper(), len(rank)), 1 - ltv(x[0]), -x[1], x[0].symbol))
    out: list[tuple[Asset, float]] = []
    used: dict[str, float] = {}
    for a, s in here:
        if a.pool and used.get(a.pool):
            a = replace(a, sold=a.sold + used[a.pool])
            s = spendable(a)
        if s > 0 and len(out) < MAX_ASSETS:
            out.append((a, s))
            if a.pool:
                used[a.pool] = used.get(a.pool, 0.0) + gross(a, s)
    return out


def most(assets: list[Asset], order: list[str] | None = None) -> dict[str, float]:
    """Per network, the largest payment that ``plan`` would make there."""
    return {net: sum(s for _, s in _in_turn([a for a in assets if a.network == net], order)) for net in {a.network for a in assets}}


def plan(amount: float, assets: list[Asset], order: list[str] | None = None) -> Plan:
    """Which network and balances pay ``amount`` dollars. One payment is one transaction on one network, and the
    money lands in the Master wallet's address there. Of the networks that can pay, the one that sells least."""
    if not (amount > 0 and math.isfinite(amount)):
        raise ValueError("the amount must be positive")
    best: tuple[float, float, str, list[Use]] | None = None
    for net in sorted({a.network for a in assets}):
        uses: list[Use] = []
        left, sold, lost = amount, 0.0, 0.0
        for a, s in _in_turn([a for a in assets if a.network == net], order):
            if left <= 1e-9:
                break
            covers = min(s, left)                            # only the last one covers less than it could, so the others' shares hold
            if a.is_usdc:
                uses.append(Use(a, covers, 0.0))
            else:
                dollars = gross(a, covers)
                uses.append(Use(a, covers, min(a.amount - a.reserved, dollars / a.price), dollars))
                sold, lost = sold + covers, lost + dollars - covers
            left -= covers
        if left <= 1e-9 and (best is None or (sold, lost) < best[:2]):
            best = (sold, lost, net, uses)
    if best is None:
        return Plan(False, reason="spread_across_networks" if sum(most(assets, order).values()) >= amount else "insufficient_funds")
    return Plan(True, best[2], best[3])
