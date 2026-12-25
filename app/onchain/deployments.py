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
        # Lombard's pushed prices (PushOracle; the keeper updates them), shared by v1 and v2.
        "oracles": {
            "0xC9f9c86933092BbbfFF3CCb4b105A4A94bf3Bd4E": "0xDF3E197B05c559D6c3E2274AE909084517CE8765",
            "0x5884aD2f920c162CFBbACc88C9C51AA75eC09E02": "0xC015611a50C6C68C54dD1F2b422B5A7b9F464d52",
            "0x1FBE1a0e43594b3455993B5dE5Fd0A7A266298d0": "0x4d28D05B2286725DcFDfdCf9d488e37458777cd2",
            "0x3b8262A63d25f0477c4DDE23F83cfe22Cb768C93": "0x9A8df2c729cfB0Fd6FEDb720B2e5115168ef3afC",
            "0x71178BAc73cBeb415514eB542a8995b82669778d": "0xf67F51CCa62BDB78598c1AdAd4a334Eae20C7831",
        },
        # Selling routes (keeper): Robinhood Chain testnet has no pools for the test stocks, so only
        # market-maker quotes, with the keeper standing in as the test market maker.
        "max_slippage_bps": 500,
        "sale": {"quote": {"adapter": "0x2f052B19b67fd1ED985a29cAd4c7d0ee22FC1ff5", "test_maker": True}},
        # Test networks: who may ask for signed terms (KYC replaces this before real money).
        "borrowers": ["0x85f2b87F17F8a9c911200E6364a1dd3dF229861F"],
    },
}

DEPLOYMENTS["robinhood-testnet-v2"] = {
    **DEPLOYMENTS["robinhood-testnet"],
    "version": 2,                                   # vaults: LombardMarketV2 + VaultFactory (11 Dec 2026)
    "market": "0x4CB529b2392B4175d0C17Ff1Bc1080c6f87570c4",
    "factory": "0x0B07160ad5c353D804671255cF528ACe3b702c45",
    # Institutions' liquidity vaults that Lombard allocates for (keeper = allocator): keep each
    # Lombard offer funded between ``low`` and ``high`` from the vault's idle money.
    # Institutions create their own liquidity vault from the page (one each, address known in advance).
    "liquidity_factory": "0x737bb695FF8c3b0774b3Fc9EC57fA7C675f4bb5b",
    "liquidity_vaults": [{"vault": "0xfEF24176051B5007a4b082d21BCb96a387386fb1", "offer_id": 1,
                          "low": 100_000 * 10**6, "high": 600_000 * 10**6}],
}
# Wrapped bitcoin (12 Dec 2026): a test token with wBTC's 8 decimals, listed on the vault market only,
# priced at BTC by the keeper (live crypto quotes, or Coinbase's ticker); 1% sale slippage.
DEPLOYMENTS["robinhood-testnet-v2"]["assets"] = {
    **DEPLOYMENTS["robinhood-testnet"]["assets"],
    "0x66B9b0918282C1C8cb0464fb7858Ef96b2B59210": {"symbol": "BTC", "market": "CRYPTO", "decimals": 8, "name": "tWBTC"}}
DEPLOYMENTS["robinhood-testnet-v2"]["oracles"] = {
    **DEPLOYMENTS["robinhood-testnet"]["oracles"],
    "0x66B9b0918282C1C8cb0464fb7858Ef96b2B59210": "0x337CA196D36Df87D0bc9617d7D852B9F5fBa9940"}

# Solana devnet (11 Dec 2026): lombard-vault + lombard-market (solana/), test tokens with no value.
DEPLOYMENTS["solana-devnet"] = {
    "chain": "solana",
    "test_network": True,
    "rpc": "https://api.devnet.solana.com",
    "vault_program": "HVGMqbMo71t9EnTTEs2pwH7TapKDZD6n4yEtxmUVjTVD",
    "loan_program": "2MLx4myNoH4MbhJP3ErWVAW5bkK3B4GqaoMphYKuxE1X",
    # Offer 1 (12 Dec: one-day cure window). Offer 0 predates the cure window and can't be read by the
    # upgraded program; its test dollars stay in escrow (no value).
    "offers": ["FQBLUCU5SHntvBez18VGECQsfG3gqpy7JewiJsacSfVG"],
    "loan_tokens": {"DGNpaXZiCFKPida5DNVcFXqyXej3drx1T41GonpRaBBg": {
        "symbol": "tUSD", "decimals": 6, "currency": "USD", "token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"}},
    "assets": {   # Token-2022, as xStocks
        "5Tyt4BbqCuVJEKmw7ENmKriofmDyiZnXs588ECpPG8Rw": {"symbol": "TSLA", "market": "US", "decimals": 6},
        "B1w9H2kkNK5gFNYV9zCEjqTyCYERjJqg35jrhAsVRUUn": {"symbol": "NVDA", "market": "US", "decimals": 6},
    },
    "borrowers": ["HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf"],
}

# Further EVM test networks (15 Dec 2026, founder: every network): one JSON record per network in
# app/onchain/networks/, written from the one-run deploy (DeployNetworkTestnet.s.sol). Every one has
# the vault factory at the same CREATE2 address, so a borrower's vault has one address on all of them
# (v2, 16 Dec 2026: CREATE3, so the address also survives vault upgrades and networks added later).
NETWORK_LABELS: dict[str, dict[str, Any]] = {
    # Superseded on 15 Dec by robinhood-testnet-v3 (today's vault code, the shared vault address);
    # kept for its open test positions and liquidity vault, not offered to new borrowers.
    "robinhood-testnet-v2": {"label": "Robinhood Chain testnet (Dec 11 contracts)", "mark": "robinhood", "gas": "ETH",
                             "explorer": "https://explorer.testnet.chain.robinhood.com", "order": 0, "superseded": True},
    "solana-devnet": {"label": "Solana devnet", "mark": "solana", "gas": "SOL", "order": 99},
}


def _load_network_records() -> None:
    import json
    from pathlib import Path
    for f in sorted((Path(__file__).parent / "networks").glob("*.json")):
        add_network(json.loads(f.read_text()))


def add_network(rec: dict[str, Any]) -> str:
    """One recorded test-network deployment (networks/*.json, or the rehearsal's own chain). Returns its key."""
    key = rec["key"]
    gas = rec.get("gas", "ETH")
    wn = (rec.get("wrapped_native") or "").lower()
    tokens: dict[str, dict[str, Any]] = {}
    for a in rec["assets"]:
        if a["token"].lower() == wn:
            # the chain's native coin, held as itself or wrapped (vault v2): priced as the coin
            tokens[a["token"]] = {"symbol": gas, "market": "CRYPTO", "decimals": int(a["decimals"]),
                                  "name": a["symbol"], "native": True}
        else:
            tokens[a["token"]] = {"symbol": a["symbol"], "market": "CRYPTO" if a["symbol"] in ("BTC", "ETH") else "US",
                                  "decimals": int(a["decimals"])}
        for k in ("independent", "multiplier"):       # a Chainlink feed; how the token follows its share
            if a.get(k) is not None:
                tokens[a["token"]][k] = a[k]
    DEPLOYMENTS[key] = {
        "chain_id": int(rec["chain_id"]), "test_network": True, "rpc": rec["rpc"], "version": 2,
        "market": rec["market"], "factory": rec["factory"],
        "loan_tokens": {rec["tusd"]: {"symbol": "tUSD", "decimals": 6, "currency": "USD"}},
        "assets": tokens, "oracles": {a["token"]: a["oracle"] for a in rec["assets"]},
        "max_slippage_bps": 500,
        "sale": {"quote": {"adapter": rec["quote_adapter"], "test_maker": True}},
        "borrowers": list(DEPLOYMENTS["robinhood-testnet"]["borrowers"]),
        "liquidity_factory": rec.get("liquidity_factory"), "liquidity_vaults": [],
    }
    # vault v2 (16 Dec 2026): native coin, cross-network sends (CCTP)
    for k in ("wrapped_native", "vault_impl", "cctp_adapter", "cctp_usdc", "cctp_domain", "price_updater",
              "morpho", "morpho_irm", "stock_markets", "stock_markets_opened", "push_move", "push_age", "price_times"):
        if rec.get(k) is not None:
            DEPLOYMENTS[key][k] = rec[k]
    NETWORK_LABELS[key] = {"label": rec["label"], "mark": rec.get("mark", key.split("-")[0]), "gas": rec.get("gas", "ETH"),
                           "explorer": rec.get("explorer"), "order": int(rec.get("order", 50))}
    return key


_load_network_records()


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
        if k.lower() == a or k == address:
            return {**v, "address": k}
    return None
