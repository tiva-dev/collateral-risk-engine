"""Who a lender is, as Lombard has verified it. On-chain anyone can post an offer, so a name or
logo is shown only when Lombard has checked that the address belongs to that institution;
everyone else is shown by address. Changes go through review like any other code change."""
from __future__ import annotations

from typing import Any

# address (lowercase) -> {"name", "kind", "logo" (a protocol/chain icon key or None), "verified"}
VERIFIED: dict[str, dict[str, Any]] = {
    # Lombard's own test-network liquidity (12 Dec 2026): clearly labelled as Lombard's.
    "0x85f2b87f17f8a9c911200e6364a1dd3df229861f": {"name": "Lombard test desk", "kind": "Lombard", "logo": None,
                                                   "verified": "2026-12-12"},
    "0xb5949a04adfef5dc7bfa2288fafd6f107d9247eb": {"name": "Lombard test liquidity vault", "kind": "Lombard", "logo": None,
                                                   "verified": "2026-12-12"},
}


def profile(address: str) -> dict[str, Any]:
    p = VERIFIED.get((address or "").lower())
    if p:
        return {**p, "address": address}
    return {"name": None, "kind": None, "logo": None, "verified": None, "address": address}
