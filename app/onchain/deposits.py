"""Deposits from networks a vault can't live on (16 Dec 2026): Bitcoin, Solana, Tron and others into a
borrower's EVM vault, through NEAR Intents' 1Click API (https://docs.near-intents.org).

1Click gives a deposit address on the origin network (a Bitcoin address for BTC, a Tron address for
USDT on Tron...) for one quoted swap: whatever arrives there is converted by competing market makers
and delivered to the recipient on the destination network, here the user's own vault (the same address
on every EVM network). If it can't be done before the quote's deadline, 1Click refunds the deposit to
the user's refund address on the origin network. No memo is needed, so an exchange withdrawal works.
Lombard never holds the funds; 1Click does while it converts them.

Main networks only (1Click has no test networks), and only once Lombard Markets opens on main networks
(CRI_MARKETS_MAINNET_ROUTES). The API key (ONECLICK_API_KEY) is Tiva's, kept in Secret Manager; it is
never logged or returned.
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from typing import Any

BASE = "https://1click.chaindefuser.com/v0"
# The network codes 1Click's token list uses (as its docs show: eth, base, arb, sol, btc, tron); a code it
# doesn't use finds no token, so the quote fails safely rather than going to the wrong network.
EVM_CODES = {"ethereum": "eth", "base": "base", "arbitrum": "arb", "optimism": "op", "polygon": "pol", "bsc": "bsc",
             "avalanche": "avax", "gnosis": "gnosis", "berachain": "bera", "monad": "monad", "plasma": "plasma",
             "xlayer": "xlayer"}
ORIGINS = {"bitcoin": "btc", "solana": "sol", "tron": "tron", "ton": "ton", "near": "near", "zcash": "zec",
           "dogecoin": "doge", "xrp": "xrp", "stellar": "stellar", "sui": "sui", "aptos": "aptos", "cardano": "cardano"}


class DepositError(ValueError):
    pass


def _key() -> str:
    k = os.environ.get("ONECLICK_API_KEY", "")
    if not k:
        raise DepositError("deposits from other networks are not configured (no 1Click API key)")
    return k


def _http(method: str, path: str, body: dict[str, Any] | None = None, auth: bool = True) -> Any:
    headers = {"accept": "application/json", "content-type": "application/json", "user-agent": "lombard/1.0"}
    if auth:
        headers["X-API-Key"] = _key()
    req = urllib.request.Request(f"{BASE}{path}", method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310 - fixed https host
        return json.loads(r.read())


def tokens(http: Any = _http) -> list[dict[str, Any]]:
    """What 1Click converts: each with assetId, blockchain, symbol, decimals, contractAddress, price."""
    return list(http("GET", "/tokens", auth=False))


def asset_id(tokens_: list[dict[str, Any]], chain_code: str, contract: str | None = None, symbol: str | None = None) -> str:
    """The 1Click asset id of a token on a network: by contract address (EVM tokens), else by symbol
    (a network's own coin: BTC on Bitcoin, SOL on Solana)."""
    for t in tokens_:
        if t.get("blockchain") != chain_code:
            continue
        if contract and (t.get("contractAddress") or "").lower() == contract.lower():
            return str(t["assetId"])
        if not contract and symbol and str(t.get("symbol", "")).upper() == symbol.upper():
            return str(t["assetId"])
    raise DepositError(f"1Click does not convert {symbol or contract} on {chain_code}")


def quote(origin: str, origin_symbol: str, amount_raw: int, dest_network: str, dest_token: str, vault: str,
          refund_to: str, slippage_bps: int = 100, hours: int = 24, http: Any = _http, now: float | None = None,
          origin_contract: str | None = None) -> dict[str, Any]:
    """A deposit address on ``origin`` for ``amount_raw`` of ``origin_symbol``, delivered as ``dest_token``
    to ``vault`` on ``dest_network`` (main networks). Refunds go to ``refund_to`` on the origin network
    (for an exchange user: their deposit address there)."""
    if origin not in ORIGINS:
        raise DepositError(f"deposits from {origin} are not supported; from: {sorted(ORIGINS)}")
    if dest_network not in EVM_CODES:
        raise DepositError(f"vaults on {dest_network} can't receive 1Click deposits yet")
    if amount_raw <= 0 or not vault.startswith("0x") or len(vault) != 42 or not refund_to:
        raise DepositError("a positive amount, the vault and a refund address on the origin network")
    toks = tokens(http)
    src = asset_id(toks, ORIGINS[origin], origin_contract, origin_symbol)
    dst = asset_id(toks, EVM_CODES[dest_network], dest_token)
    deadline = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime((now or time.time()) + hours * 3600))
    body = {"dry": False, "swapType": "EXACT_INPUT", "slippageTolerance": int(slippage_bps), "originAsset": src,
            "depositType": "ORIGIN_CHAIN", "destinationAsset": dst, "amount": str(int(amount_raw)),
            "refundTo": refund_to, "refundType": "ORIGIN_CHAIN", "recipient": vault,
            "recipientType": "DESTINATION_CHAIN", "deadline": deadline}
    out = http("POST", "/quote", body)
    q = out.get("quote") or {}
    if not q.get("depositAddress"):
        raise DepositError("1Click gave no deposit address for this route")
    if q.get("depositMemo"):
        raise DepositError("this route needs a memo, which exchange withdrawals often can't carry; choose another")
    return {"deposit_address": q["depositAddress"], "origin": origin, "origin_asset": src, "amount_in_raw": q.get("amountIn"),
            "destination": dest_network, "destination_asset": dst, "recipient": vault,
            "amount_out_raw": q.get("amountOut"), "min_amount_out_raw": q.get("minAmountOut"),
            "amount_out_usd": q.get("amountOutUsd"), "deadline": q.get("deadline"), "eta_seconds": q.get("timeEstimate"),
            "refund_to": refund_to, "correlation_id": out.get("correlationId"), "signature": out.get("signature")}


def status(deposit_address: str, http: Any = _http) -> dict[str, Any]:
    out = http("GET", f"/status?depositAddress={urllib.parse.quote(deposit_address)}")
    return {"status": out.get("status"), "details": out.get("swapDetails") or {}}
