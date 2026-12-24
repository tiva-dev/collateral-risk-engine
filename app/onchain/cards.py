"""Tiva card wallets: how one authorisation is paid (24 Dec 2026).

A card wallet (contracts/src/cards/CardWallet.sol) is not a Lombard vault. It holds any asset on any EVM
network at one address, and at authorisation USDC must reach the customer's signed ``payTo`` (Tiva's
settlement wallet, or the cardholder's own USDC wallet in a Visa programme) on the card network inside
the authorisation. So a payment is always one transfer on the card network, in one of two ways:

  pay      everything needed is on the card network: USDC first, then sales in the same transaction
  advance  any of it is on another network: Tiva's float pays the whole amount at once, and the
           customer's assets repay the float (``collect``) on their own networks afterwards

``plan`` decides which assets, in what order. It is a pure function over balances the service already
holds in memory (kept fresh by the deposit watcher), so it costs microseconds, not network calls.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import evm, rpc

CARD_NETWORK = "base"
KINDS = ("usdc", "stablecoin", "crypto", "stock")
# Held back from each asset's value when deciding what it can cover: its price can move, and its sale can
# cost, between the decision and the sale. Larger where the sale happens after the float has paid.
HAIRCUT_BPS = {"usdc": 0, "stablecoin": 50, "crypto": 200, "stock": 500}
AWAY_EXTRA_BPS = {"usdc": 0, "stablecoin": 25, "crypto": 200, "stock": 500}
# Sold a little over what is missing, so the payment never falls short; the change stays in the wallet as USDC.
SELL_OVER_BPS = {"usdc": 0, "stablecoin": 20, "crypto": 100, "stock": 200}
MAX_ASSETS = 4                       # per payment: more would slow the transaction for cents


class CardError(ValueError):
    pass


@dataclass(frozen=True)
class Holding:
    """One balance. ``value`` in dollars at the latest price; ``reserved`` is what open authorisations and
    the customer's own withdrawal requests already claim. ``ready`` is false when it can't be sold now: no
    fresh price, no route, not listed, or (stocks) the market is closed."""
    network: str
    symbol: str
    kind: str
    value: float
    token: str = ""
    reserved: float = 0.0
    cost_bps: float = 0.0            # the quoted cost of selling it, fees and slippage
    ready: bool = True


@dataclass
class Plan:
    approved: bool
    method: str = ""                 # pay | advance
    uses: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""


def _rank(h: Holding, card_network: str) -> int:
    away = h.network != card_network
    if h.kind == "usdc":
        return 1 if away else 0
    if h.kind == "stablecoin":
        return 3 if away else 2
    if h.kind == "crypto":
        return 5 if away else 4
    return 6


def usable(h: Holding, card_network: str = CARD_NETWORK) -> float:
    """Dollars of a payment this balance can safely cover."""
    if not h.ready or h.kind not in KINDS:
        return 0.0
    cut = HAIRCUT_BPS[h.kind] + (AWAY_EXTRA_BPS[h.kind] if h.network != card_network else 0) + h.cost_bps
    return max(0.0, (h.value - h.reserved) * (1 - cut / 10_000))


def order(holdings: list[Holding], card_network: str = CARD_NETWORK, prefer: list[str] | None = None,
          never: list[str] | None = None) -> list[Holding]:
    """The spending order: USDC, other dollar stablecoins, crypto (each on the card network first), stocks
    last; within a group, the cheapest to sell first, then the largest. ``prefer`` (symbols, the
    customer's choice) goes right after USDC on the card network; ``never`` is left alone."""
    pref = {s.upper(): i for i, s in enumerate(prefer or [])}
    skip = {s.upper() for s in never or []}

    def key(h: Holding) -> tuple[float, float, float, str, str]:
        r = float(_rank(h, card_network))
        if r > 0 and h.symbol.upper() in pref:
            r = 0.5 + pref[h.symbol.upper()] / 1000
        return (r, h.cost_bps, -h.value, h.symbol, h.network)

    return sorted((h for h in holdings if h.symbol.upper() not in skip), key=key)


def plan(amount: float, holdings: list[Holding], float_available: float, limit_left: float,
         card_network: str = CARD_NETWORK, prefer: list[str] | None = None, never: list[str] | None = None) -> Plan:
    """How to pay ``amount`` dollars now, or why not."""
    if amount <= 0:
        raise CardError("the amount must be positive")
    if amount > limit_left:
        return Plan(False, reason="over_daily_limit")
    ranked = [(h, usable(h, card_network)) for h in order(holdings, card_network, prefer, never)]
    ranked = [(h, u) for h, u in ranked if u >= 0.01]
    here = [(h, u) for h, u in ranked if h.network == card_network]
    # The contract spends the card network's USDC first, so what is missing is measured after it.
    picks = _pick(amount, here) if _customer_order_allows(amount, ranked, card_network) else None
    if picks is not None:
        return Plan(True, "pay", _uses(picks))
    picks = _pick(amount, ranked)
    if picks is None:
        return Plan(False, reason="insufficient_funds")
    if all(h.network == card_network for h, _ in picks):
        return Plan(True, "pay", _uses(picks))
    if amount > float_available:
        picks = _pick(amount, here)                          # no float: whatever the card network can do alone
        return Plan(True, "pay", _uses(picks)) if picks is not None else Plan(False, reason="float_exhausted")
    return Plan(True, "advance", _uses(picks))


def _customer_order_allows(amount: float, ranked: list[tuple[Holding, float]], card_network: str) -> bool:
    """Whether the card network alone pays without jumping the order: nothing on another network comes
    before the last asset it would use."""
    left = amount
    for h, u in ranked:
        if h.network != card_network:
            return False
        left -= u
        if left <= 1e-9:
            return True
    return False


def _pick(amount: float, ranked: list[tuple[Holding, float]]) -> list[tuple[Holding, float]] | None:
    """USDC first; then one asset that covers the rest if the best group has one, else several in order."""
    left, out = amount, []
    rest = list(ranked)
    while rest and rest[0][0].kind == "usdc" and left > 1e-9:
        h, u = rest.pop(0)
        out.append((h, min(u, left)))
        left -= min(u, left)
    while left > 1e-9 and rest and len(out) < MAX_ASSETS:
        kind = (rest[0][0].kind, rest[0][0].network)
        whole = next((x for x in rest if (x[0].kind, x[0].network) == kind and x[1] >= left), rest[0])
        rest.remove(whole)
        out.append((whole[0], min(whole[1], left)))
        left -= min(whole[1], left)
    return out if left <= 1e-9 else None


def _uses(picks: list[tuple[Holding, float]]) -> list[dict[str, Any]]:
    return [{"network": h.network, "symbol": h.symbol, "token": h.token, "kind": h.kind, "covers": round(c, 6),
             "sell_value": round(min(h.value - h.reserved,
                                     c * (1 + (SELL_OVER_BPS[h.kind] + h.cost_bps) / 10_000)), 6) if h.kind != "usdc" else 0.0}
            for h, c in picks]


# ---------------------------------------------------------------------------- calldata

def _word(v: int) -> bytes:
    return int(v).to_bytes(32, "big")


def _dyn(b: bytes) -> bytes:
    return _word(len(b)) + b + b"\0" * (-len(b) % 32)


def _sales(sales: list[dict[str, Any]]) -> bytes:
    """abi.encode of Sale[] (token, amountIn, minOut, adapter, data)."""
    items = [_word(int(s["token"], 16)) + _word(s["amount_in"]) + _word(s["min_out"]) + _word(int(s["adapter"], 16))
             + _word(5 * 32) + _dyn(s.get("data") or b"") for s in sales]
    heads, at = b"", 32 * len(items)
    for i in items:
        heads += _word(at)
        at += len(i)
    return _word(len(items)) + heads + b"".join(items)


def spend_calldata(auth_id: bytes, usdc_out: int, sales: list[dict[str, Any]], to_float: bool = False) -> bytes:
    """CardWallet.pay on the card network, or .collect (into the float) on any other."""
    if len(auth_id) != 32:
        raise CardError("an authorisation id is 32 bytes")
    name = "collect" if to_float else "pay"
    return (rpc.selector(f"{name}(bytes32,uint256,(address,uint256,uint256,address,bytes)[])")
            + auth_id + _word(usdc_out) + _word(3 * 32) + _sales(sales))


def advance_calldata(auth_id: bytes, wallet: str, usdc_out: int) -> bytes:
    """CardFloat.advance: the float pays the wallet's signed address now."""
    if len(auth_id) != 32:
        raise CardError("an authorisation id is 32 bytes")
    return rpc.selector("advance(bytes32,address,uint256)") + auth_id + evm.encode((wallet, "address"), (int(usdc_out), "uint256"))
