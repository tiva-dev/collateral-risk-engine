"""Supported scope of the SRC-1 sandbox release (docs/product/SUPPORTED_SCOPE.md).

Requests outside the supported scope are rejected with OUT_OF_SCOPE before any number is
computed: an unqualified segment is excluded, never approximated. The scope is versioned;
every evaluation records the version it was checked against.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCOPE_VERSION = "rc2-v0.4.0-scope-1"
# Qualification evidence (RC2 v0.4.0, corrected origination rule, lifecycle-estimator
# validation with out-of-domain states, CRI-amount reproducibility): validation run
# 46423489881 (src1q-US, src1q-NGX); docs/governance/FINAL_ACCEPTANCE.md.


@dataclass(frozen=True)
class MarketScope:
    currency: str
    asset_types: tuple[str, ...]
    # Collateral market value (in the market's currency) above which no size class is
    # qualified: evaluations above it are out of scope.
    max_collateral_value: float
    # Instruments whose every qualification case met F2.1, F2.2, F5.1, F5.2 and the
    # eligibility gate. None: no allow-list (tests on synthetic data only).
    qualified_instruments: frozenset[str] | None = None
    # Instruments excluded at every size, with the reason.
    excluded_instruments: dict[str, str] = field(default_factory=dict)
    # Instrument-specific size ceilings (instrument -> (max value, reason)).
    instrument_size_limits: dict[str, tuple[float, str]] = field(default_factory=dict)
    # Portfolio configurations (directive §6: runtime scope = qualified scope). A portfolio of
    # several instruments is in scope only when its instruments are a subset of a qualified
    # basket; a single qualified instrument (with or without cash) is always in scope.
    # None: no rule (synthetic test data only).
    qualified_baskets: tuple[frozenset[str], ...] | None = None


QUALIFIED: dict[str, MarketScope] = {
    "NGX": MarketScope(
        currency="NGN", asset_types=("listed_equity",), max_collateral_value=1.0e8,
        qualified_instruments=frozenset({"GTCO", "ZENITHBANK", "ACCESSCORP", "UBA", "MTNN"}),
        excluded_instruments={"DANGCEM": ("v0.4.0 qualification fails at NGN 5m, 100m and 2bn: near-threshold "
                                          "classification (F2.2) and build-to-build confirmation (F5.2); root cause in "
                                          "FINAL_ACCEPTANCE.md (reference noise at the threshold, carry beyond the "
                                          "surface grid, five-session constraint binding at its limit)")},
        qualified_baskets=(frozenset({"GTCO", "ZENITHBANK", "ACCESSCORP", "UBA"}),)),
    "US": MarketScope(
        currency="USD", asset_types=("listed_equity", "etf"), max_collateral_value=25.0e6,
        qualified_instruments=frozenset({"AAPL", "TSLA", "SPY", "JPM", "XOM"}),
        excluded_instruments={
            "MSFT": ("v0.4.0 qualification: recovery overestimated by up to 5.9 pp (F2.1 limit 5 pp, "
                     "anti-conservative) at USD 250k and 25m; not qualified"),
            "QQQ": ("v0.4.0 qualification: the decision is not confirmed in every independent build on "
                    "25 Nov 2026 (F5.2); not qualified")},
        # The tested diversified basket (AAPL, MSFT, JPM, XOM, SPY) failed F2.1 at USD 250k on
        # 25 Nov; no other US basket was tested, so US portfolios are single-instrument.
        qualified_baskets=()),
}
SCOPE: dict[str, MarketScope] = dict(QUALIFIED)     # the active table (tests may substitute entries)
# Size classes tested: NGX NGN 5m, 100m and 2bn (2bn excluded: GTCO, UBA, ACCESSCORP and banks
# 2bn fail F2.2 or F5.2 under v0.4.0); US USD 250k and 25m.

SUPPORTED_TENOR_DAYS = (91, 182, 365)
SUPPORTED_INTEREST = ("capitalised", "serviced")
SUPPORTED_AMORTISATION = ("bullet",)
MAX_SETTLEMENT_DAYS = 3


def check(market: str, holdings: list[dict[str, Any]], values: dict[str, float] | None,
          contract: dict[str, Any] | None, table: dict[str, MarketScope] | None = None) -> list[str]:
    """Reasons the request is outside the supported scope (empty: in scope)."""
    out: list[str] = []
    ms = (table or SCOPE).get(market)
    if ms is None:
        return [f"market {market} is not supported (supported: {sorted(SCOPE)})"]
    total = sum((values or {}).values())
    if values is not None and total > ms.max_collateral_value:
        out.append(f"collateral value {total:,.0f} {ms.currency} exceeds the qualified maximum "
                   f"{ms.max_collateral_value:,.0f}")
    syms = {str(h.get("symbol", "")).upper() for h in holdings}
    if ms.qualified_baskets is not None and len(syms) > 1 and not any(syms <= b for b in ms.qualified_baskets):
        out.append(f"portfolio of {', '.join(sorted(syms))}: this {market} combination is not a qualified "
                   "configuration (qualified: single instruments" + "".join(
                       f"; subsets of {{{', '.join(sorted(b))}}}" for b in ms.qualified_baskets) + ")")
    for h in holdings:
        s = str(h.get("symbol", "")).upper()
        if ms.qualified_instruments is not None and s not in ms.qualified_instruments \
                and s not in ms.excluded_instruments:
            out.append(f"{s}: not among the qualified {market} instruments "
                       f"({', '.join(sorted(ms.qualified_instruments))})")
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
                            "qualified_instruments": (sorted(v.qualified_instruments)
                                                      if v.qualified_instruments is not None else None),
                            "excluded_instruments": v.excluded_instruments,
                            "qualified_baskets": (None if v.qualified_baskets is None
                                                  else [sorted(b) for b in v.qualified_baskets]),
                            "instrument_size_limits": {s: {"max_value": a, "reason": b}
                                                       for s, (a, b) in v.instrument_size_limits.items()}}
                        for k, v in SCOPE.items()},
            "tenor_days": list(SUPPORTED_TENOR_DAYS), "interest_treatment": list(SUPPORTED_INTEREST),
            "amortisation": list(SUPPORTED_AMORTISATION), "max_settlement_days": MAX_SETTLEMENT_DAYS,
            "cross_currency": False, "monitoring_policy": "cri (approved five-stage policy) only",
            "environment": "sandbox tenants; simulated loans, ledger and execution; advisory only"}
