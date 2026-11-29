"""Supported scope of the SRC-1 sandbox release (docs/product/SUPPORTED_SCOPE.md).

Requests outside the supported scope are rejected with OUT_OF_SCOPE before any number is
computed: an unqualified segment is excluded, never approximated. The scope is versioned;
every evaluation records the version it was checked against.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCOPE_VERSION = "src1-scope-1"


@dataclass(frozen=True)
class MarketScope:
    currency: str
    asset_types: tuple[str, ...]
    # Collateral market value (in the market's currency) above which a segment is not
    # qualified: evaluations above it are out of scope.
    max_collateral_value: float
    # Single-instrument segments not qualified at any size (reasons in SUPPORTED_SCOPE.md).
    excluded_instruments: dict[str, str] = field(default_factory=dict)
    # Instrument-specific size ceilings (instrument -> (max value, reason)).
    instrument_size_limits: dict[str, tuple[float, str]] = field(default_factory=dict)


SCOPE: dict[str, MarketScope] = {
    "NGX": MarketScope(
        currency="NGN", asset_types=("listed_equity",), max_collateral_value=1.0e9,
        instrument_size_limits={"DANGCEM": (1.0e8, ("DANGCEM above NGN 100m: independent builds unstable "
                                                    "(4.4%-41.4% at NGN 2bn); not qualified"))}),
    "US": MarketScope(currency="USD", asset_types=("listed_equity", "etf"), max_collateral_value=25.0e6),
}

SUPPORTED_TENOR_DAYS = (91, 182, 365)
SUPPORTED_INTEREST = ("capitalised", "serviced")
SUPPORTED_AMORTISATION = ("bullet",)
MAX_SETTLEMENT_DAYS = 3


def check(market: str, holdings: list[dict[str, Any]], values: dict[str, float] | None,
          contract: dict[str, Any] | None) -> list[str]:
    """Reasons the request is outside the supported scope (empty: in scope)."""
    out: list[str] = []
    ms = SCOPE.get(market)
    if ms is None:
        return [f"market {market} is not supported (supported: {sorted(SCOPE)})"]
    total = sum((values or {}).values())
    if values is not None and total > ms.max_collateral_value:
        out.append(f"collateral value {total:,.0f} {ms.currency} exceeds the qualified maximum "
                   f"{ms.max_collateral_value:,.0f}")
    for h in holdings:
        s = str(h.get("symbol", "")).upper()
        if s in ms.excluded_instruments:
            out.append(f"{s}: {ms.excluded_instruments[s]}")
        lim = ms.instrument_size_limits.get(s)
        if lim and values is not None and values.get(s, 0.0) > lim[0]:
            out.append(f"{s}: {lim[1]}")
    c = dict(contract or {})
    if c:
        if int(c.get("tenor_days", 365)) not in SUPPORTED_TENOR_DAYS:
            out.append(f"tenor {c.get('tenor_days')} days is not qualified (supported: {list(SUPPORTED_TENOR_DAYS)})")
        if str(c.get("interest_treatment", "capitalised")) not in SUPPORTED_INTEREST:
            out.append(f"interest treatment {c.get('interest_treatment')} is not supported in the sandbox "
                       f"(supported: {list(SUPPORTED_INTEREST)})")
        if str(c.get("amortisation", "bullet")) not in SUPPORTED_AMORTISATION:
            out.append("only bullet repayment is supported in the sandbox")
        if int(c.get("settlement_days", 1)) > MAX_SETTLEMENT_DAYS:
            out.append(f"settlement beyond T+{MAX_SETTLEMENT_DAYS} is not supported")
        if c.get("currency") not in (None, ms.currency):
            out.append("cross-currency lending is not supported (unvalidated)")
    return out


def describe() -> dict[str, Any]:
    return {"version": SCOPE_VERSION,
            "markets": {k: {"currency": v.currency, "asset_types": list(v.asset_types),
                            "max_collateral_value": v.max_collateral_value,
                            "excluded_instruments": v.excluded_instruments,
                            "instrument_size_limits": {s: {"max_value": a, "reason": b}
                                                       for s, (a, b) in v.instrument_size_limits.items()}}
                        for k, v in SCOPE.items()},
            "tenor_days": list(SUPPORTED_TENOR_DAYS), "interest_treatment": list(SUPPORTED_INTEREST),
            "amortisation": list(SUPPORTED_AMORTISATION), "max_settlement_days": MAX_SETTLEMENT_DAYS,
            "cross_currency": False, "monitoring_policy": "cri (approved five-stage policy) only",
            "environment": "sandbox tenants; simulated loans, ledger and execution; advisory only"}
