"""Can Lombard's Solana vault hold the real tokenized stocks? (12 Dec 2026) Reads each issuer's
mint on Solana mainnet (xStocks, Ondo Global Markets) and lists the Token-2022 features that
matter to a vault: a transfer hook (the vault and market programs would have to pass the hook's
accounts; today they don't), accounts that start frozen (the issuer must thaw the vault's
account first), a permanent delegate or freeze authority (the issuer can move or freeze tokens
in any vault), a pause switch (a sale can fail while paused) and a scaled UI amount (prices must
apply the multiplier to raw amounts). Read-only; prints SOLMINT lines."""
from __future__ import annotations

import json
import sys
import time
import urllib.request

sys.path.insert(0, ".")
from research.markets.pool_routes import solana_address

RPC = "https://api.mainnet-beta.solana.com"
TOKENS = [("tslax", "xStocks"), ("nvdax", "xStocks"), ("spyx", "xStocks"), ("aaplx", "xStocks"),
          ("tslaon", "Ondo Global Markets"), ("nvdaon", "Ondo Global Markets"), ("spyon", "Ondo Global Markets")]


def account(addr: str) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                       "params": [addr, {"encoding": "jsonParsed", "commitment": "confirmed"}]}).encode()
    for attempt in range(4):
        try:
            req = urllib.request.Request(RPC, data=body, headers={"content-type": "application/json", "user-agent": "rpc-client/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310 - fixed https URL
                return (json.loads(r.read()).get("result") or {}).get("value") or {}
        except Exception:  # noqa: BLE001 - public RPC rate limits: back off
            time.sleep(5 * (attempt + 1))
    return {}


def assess(info: dict) -> dict:
    exts = {e.get("extension"): e.get("state") or {} for e in info.get("extensions") or []}
    hook = (exts.get("transferHook") or {}).get("programId")
    frozen_default = (exts.get("defaultAccountState") or {}).get("accountState") == "frozen"
    blockers, risks = [], []
    if hook:
        blockers.append(f"transfer hook {hook}: the vault and market programs must pass its accounts (not yet)")
    if frozen_default:
        blockers.append("new token accounts start frozen: the issuer must thaw each vault's account")
    if (exts.get("permanentDelegate") or {}).get("delegate"):
        risks.append(f"permanent delegate {exts['permanentDelegate']['delegate']} can move tokens out of any vault")
    if info.get("freezeAuthority"):
        risks.append("the issuer can freeze any vault's account")
    if "pausableConfig" in exts or "pausable" in exts:
        risks.append("the issuer can pause transfers (a sale could fail while paused)")
    if "scaledUiAmountConfig" in exts:
        m = exts["scaledUiAmountConfig"]
        risks.append(f"scaled UI amount (multiplier {m.get('multiplier')}): prices must apply it to raw amounts")
    if "interestBearingConfig" in exts:
        risks.append("interest-bearing display amount: prices must use raw amounts")
    return {"extensions": sorted(k for k in exts if k), "blockers": blockers, "risks": risks,
            "vault_can_hold": not blockers}


def main() -> None:
    for symbol, issuer in TOKENS:
        time.sleep(4)
        found = solana_address(symbol)
        if not found:
            print("SOLMINT", json.dumps({"symbol": symbol, "issuer": issuer, "mint": None}))
            continue
        mint, name = found
        acct = account(mint)
        data = (acct.get("data") or {}).get("parsed") or {}
        info = data.get("info") or {}
        print("SOLMINT", json.dumps({"symbol": symbol, "issuer": issuer, "name": name, "mint": mint, "program": acct.get("owner"),
                                     "decimals": info.get("decimals"), **assess(info)}))


if __name__ == "__main__":
    main()
