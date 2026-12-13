"""Legal, contractual and institutional scope of the product (directive section 4.1).

There is no instrument whitelist, no list of permitted portfolio combinations and no size
ceiling in CRI's own scope: every instrument and portfolio in a supported market is
assessed by the same framework, and the assessment itself states why an exposure is or is
not supported (``app.rc2.v3.engine.ASSESSMENT_OUTCOMES``):

* no supportable capacity       the appetite admits no positive exposure;
* insufficient evidence         the data contract is not met (eligibility gate);
* numerical uncertainty         the computation could not resolve the exposure (remediated by
                                more computation, never by an eligibility restriction);
* legal or institutional        this module: markets and asset classes CRI has data and legal
  restriction                   arrangements for, contract structures the successor implements,
                                cross-currency lending (unvalidated), and restrictions the
                                institution configures in its own approved policy.

Requests outside this scope are rejected with OUT_OF_SCOPE before any number is computed.
The scope is versioned; every evaluation records the version it was checked against.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SCOPE_VERSION = "rc2-v0.6.1-scope-2"


@dataclass(frozen=True)
class MarketScope:
    currency: str
    asset_types: tuple[str, ...]


# Markets with licensed data and an implemented calendar, settlement and price-limit model.
SCOPE: dict[str, MarketScope] = {
    "NGX": MarketScope(currency="NGN", asset_types=("listed_equity",)),
    "US": MarketScope(currency="USD", asset_types=("listed_equity", "etf")),
    # Crypto assets priced in US dollars (Alpaca data; 24/7 trading, no price limit, T+0).
    # USD loans only: cross-currency lending stays unsupported until independently validated.
    "CRYPTO": MarketScope(currency="USD", asset_types=("crypto",)),
    # Multi-market collateral, step 1 (9 Dec 2026): US equities and crypto in one USD loan, on the
    # NYSE session grid (docs/research/MULTI_MARKET_PROTOCOL.md). Qualified: approved by the
    # founder on 9 Dec 2026 on the result in docs/research/MULTI_MARKET_RESULT_20261209.md.
    "US+CRYPTO": MarketScope(currency="USD", asset_types=("listed_equity", "etf", "crypto")),
    # Cross-currency, step 2a (9 Dec 2026): naira loans on dollar collateral, valued at the official
    # USD/NGN rate (docs/research/CROSS_CURRENCY_PROTOCOL.md). Validated 9 Dec 2026 and approved (docs/governance/MARKET_QUALIFICATIONS.md).
    "US@NGN": MarketScope(currency="NGN", asset_types=("listed_equity", "etf")),
    "CRYPTO@NGN": MarketScope(currency="NGN", asset_types=("crypto",)),
    "US+CRYPTO@NGN": MarketScope(currency="NGN", asset_types=("listed_equity", "etf", "crypto")),
    # All markets (founder, 11 Dec 2026: Lombard is market agnostic): any of Lombard's
    # instruments in one portfolio. A naira loan takes everything; a dollar loan declines NGX
    # shares (naira collateral for a dollar loan is not validated).
    "ALL": MarketScope(currency="USD", asset_types=("listed_equity", "etf", "crypto")),
    "ALL@NGN": MarketScope(currency="NGN", asset_types=("listed_equity", "etf", "crypto")),
}

# Contract structures the successor's single accounting and lifecycle model implements
# (app.rc2.accounting, app.rc2.v3.lifecycle). Tenor is bounded by the simulation horizon,
# which the engine enforces with its own reason.
SUPPORTED_INTEREST = ("capitalised", "serviced", "prepaid")
SUPPORTED_AMORTISATION = ("bullet",)
MAX_SETTLEMENT_DAYS = 3


def institutional_restrictions(policy: dict[str, Any] | None) -> dict[str, Any]:
    """The institution's own restrictions from its approved policy (``institutional_
    restrictions``): ``excluded_instruments`` {symbol: reason} and an optional
    ``max_collateral_value``. They are institutional choices, reported as such, never CRI
    eligibility findings."""
    r = dict((policy or {}).get("institutional_restrictions") or {})
    ex = {str(k).upper(): str(v) for k, v in dict(r.get("excluded_instruments") or {}).items()}
    mx = r.get("max_collateral_value")
    return {"excluded_instruments": ex, "max_collateral_value": (None if mx is None else float(mx))}


def validate_restrictions(r: Any) -> dict[str, Any]:
    if r is None:
        return {}
    if not isinstance(r, dict):
        raise ValueError("institutional_restrictions must be an object")  # noqa: TRY004 (input validation)
    bad = sorted(set(r) - {"excluded_instruments", "max_collateral_value"})
    if bad:
        raise ValueError(f"unknown institutional_restrictions fields: {bad}")
    ex = r.get("excluded_instruments") or {}
    if not isinstance(ex, dict) or not all(isinstance(v, str) and v.strip() for v in ex.values()):
        raise ValueError("institutional_restrictions.excluded_instruments must map symbols to a stated reason")
    mx = r.get("max_collateral_value")
    if mx is not None and (isinstance(mx, bool) or not isinstance(mx, (int, float)) or mx <= 0):
        raise ValueError("institutional_restrictions.max_collateral_value must be a positive number")
    return {"excluded_instruments": {str(k).upper(): v for k, v in ex.items()}, "max_collateral_value": mx}


def check(market: str, holdings: list[dict[str, Any]], values: dict[str, float] | None,
          contract: dict[str, Any] | None, table: dict[str, MarketScope] | None = None,
          restrictions: dict[str, Any] | None = None) -> list[str]:
    """Reasons the request is outside the legal, contractual or institutional scope (empty:
    in scope). Each reason names its kind."""
    out: list[str] = []
    ms = (table or SCOPE).get(market)
    if ms is None:
        return [f"legal/data restriction: market {market} is not supported (supported: {sorted(table or SCOPE)})"]
    r = restrictions or {"excluded_instruments": {}, "max_collateral_value": None}
    for h in holdings:
        s = str(h.get("symbol", "")).upper()
        if s in r["excluded_instruments"]:
            out.append(f"institutional restriction: {s}: {r['excluded_instruments'][s]}")
    total = sum((values or {}).values())
    if values is not None and r.get("max_collateral_value") is not None and total > r["max_collateral_value"]:
        out.append(f"institutional restriction: collateral value {total:,.0f} {ms.currency} exceeds the "
                   f"institution's maximum {r['max_collateral_value']:,.0f}")
    c = dict(contract or {})
    if c:
        if str(c.get("interest_treatment", "capitalised")) not in SUPPORTED_INTEREST:
            out.append(f"contract structure: interest treatment {c.get('interest_treatment')} is not implemented "
                       f"(implemented: {list(SUPPORTED_INTEREST)})")
        if str(c.get("amortisation", "bullet")) not in SUPPORTED_AMORTISATION:
            out.append("contract structure: only bullet repayment is implemented")
        if int(c.get("settlement_days", 1)) > MAX_SETTLEMENT_DAYS:
            out.append(f"contract structure: settlement beyond T+{MAX_SETTLEMENT_DAYS} is not modelled")
        if c.get("currency") not in (None, ms.currency):
            out.append("legal/validation restriction: cross-currency lending is not supported (unvalidated)")
    return out


def describe() -> dict[str, Any]:
    from app.rc2.v3.engine import ASSESSMENT_OUTCOMES
    return {"version": SCOPE_VERSION,
            "markets": {k: {"currency": v.currency, "asset_types": list(v.asset_types)} for k, v in SCOPE.items()},
            "instrument_whitelist": None, "portfolio_combinations": None, "size_ceiling": None,
            "assessment_outcomes": ASSESSMENT_OUTCOMES,
            "interest_treatment": list(SUPPORTED_INTEREST), "amortisation": list(SUPPORTED_AMORTISATION),
            "max_settlement_days": MAX_SETTLEMENT_DAYS, "cross_currency": False,
            "institutional_restrictions": "configured by the institution in its approved policy",
            "monitoring_policy": "cri (approved five-stage policy) only",
            "environment": "sandbox tenants; simulated loans, ledger and execution; advisory only"}
