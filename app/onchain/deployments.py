"""Where Lombard Markets is deployed (infra/markets/testnet.json is the operations record).

Test networks only until the security audit and legal view. Each listed token maps to the
instrument Lombard prices it as (Robinhood test Stock Tokens track the US share)."""
from __future__ import annotations

from typing import Any

MARKETS_TENANT = "lombard-markets"

DEPLOYMENTS: dict[str, dict[str, Any]] = {
    "robinhood-testnet": {
        "chain_id": 46630,
        "test_network": True,
        "rpc": "https://rpc.testnet.chain.robinhood.com",
        "version": 1,
        "market": "0x1F2047A0ae7909900a372F97AEaa6129d4b09EB1",
        "loan_tokens": {"0x76E37Ed1bB59561f1ED9C73c8Aff6D55cA90b52C": {"symbol": "tUSD", "decimals": 6,
                                                                         "currency": "USD"}},
        "assets": {
            "0xC9f9c86933092BbbfFF3CCb4b105A4A94bf3Bd4E": {"symbol": "TSLA", "market": "US", "decimals": 18},
            "0x5884aD2f920c162CFBbACc88C9C51AA75eC09E02": {"symbol": "AMZN", "market": "US", "decimals": 18},
            "0x1FBE1a0e43594b3455993B5dE5Fd0A7A266298d0": {"symbol": "PLTR", "market": "US", "decimals": 18},
            "0x3b8262A63d25f0477c4DDE23F83cfe22Cb768C93": {"symbol": "NFLX", "market": "US", "decimals": 18},
            "0x71178BAc73cBeb415514eB542a8995b82669778d": {"symbol": "AMD", "market": "US", "decimals": 18},
        },
        # Test networks: who may ask for signed terms (KYC replaces this before real money).
        "borrowers": ["0x85f2b87F17F8a9c911200E6364a1dd3dF229861F"],
    },
}

DEPLOYMENTS["robinhood-testnet-v2"] = {
    **DEPLOYMENTS["robinhood-testnet"],
    "version": 2,                                   # vaults: LombardMarketV2 + VaultFactory (11 Dec 2026)
    "market": "0x4CB529b2392B4175d0C17Ff1Bc1080c6f87570c4",
    "factory": "0x0B07160ad5c353D804671255cF528ACe3b702c45",
}

# Lombard's own terms for a Markets loan (the lender's offer may only be stricter).
MARKETS_POLICY: dict[str, Any] = {
    "label": "Lombard Markets (on-chain loans)",
    "contract": {"tenor_days": 90, "annual_rate": 0.12, "margin_call_grace_sessions": 1, "settlement_days": 0},
    "lender_policy": {"listed_equity_ltv": 0.9, "etf_ltv": 0.9, "crypto_ltv": 0.9},
    "simulation": {"paths": 400, "seed": 20261211},
    "decision_method": "time_to_cash",
}


def deployment(network: str) -> dict[str, Any]:
    d = DEPLOYMENTS.get(network)
    if d is None:
        raise KeyError(f"Lombard Markets is not deployed on {network!r}; deployed: {sorted(DEPLOYMENTS)}")
    return d


def lookup(table: dict[str, Any], address: str) -> dict[str, Any] | None:
    a = address.lower()
    for k, v in table.items():
        if k.lower() == a:
            return {**v, "address": k}
    return None
