"""Lombard Markets institution flow on Robinhood Chain testnet, through the same API transactions
the institution screen uses (no value). The deployer plays both the institution and the borrower;
its key comes from the environment (Secret Manager in the workflow) and is never printed.

1. Repay any open loan on the deployer's vault (frees the vault).
2. Liquidity vault: create it (factory), send in 10,000 tUSD, set rules, lend 5,000 from it.
3. Approval offer: 1,000 tUSD committed, paid only on approval.
4. The borrower asks Lombard for terms on that offer and sends the borrow: a request.
5. The institution sees the request and approves and pays: the loan opens.
6. Repay; take the vault's idle money back out."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, ".")
from app.onchain import evm, rpc  # noqa: E402

API = "https://uselombard.io/markets/v1"
NET = "robinhood-testnet-v2"
RPC = "https://rpc.testnet.chain.robinhood.com"
CHAIN = 46630
PLTR, NFLX = "0x1FBE1a0e43594b3455993B5dE5Fd0A7A266298d0", "0x3b8262A63d25f0477c4DDE23F83cfe22Cb768C93"


def http(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"content-type": "application/json", "accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:  # nosec B310 - fixed https URL
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"API {exc.code} {path}: {exc.read().decode()[:600]}") from exc


def send_all(key: int, txs: list[dict]) -> list[str]:
    hashes = []
    for tx in txs:
        h = rpc.send(RPC, CHAIN, key, tx["to"], bytes.fromhex(tx["data"][2:]))
        for _ in range(60):
            rc = rpc.request(RPC, "eth_getTransactionReceipt", [h])
            if rc:
                if rc["status"] != "0x1":
                    raise SystemExit(f"{tx['label']} failed: {h}")
                break
            time.sleep(2)
        print(f"LENDERDEMO   {tx['label']}: {h}")
        hashes.append(h)
    return hashes


def act(key: int, action: str, params: dict) -> None:
    send_all(key, http("POST", f"/tx/{NET}", {"action": action, "params": params})["transactions"])


def main() -> None:
    key = evm.parse_private_key(os.environ["PRIVATE_KEY"])
    me = evm.address_of(key)
    print("LENDERDEMO institution and borrower", me)

    # 1. free the vault
    v = http("GET", f"/vaults/{NET}/{me}")
    if v.get("loan"):
        print("LENDERDEMO 1. repay open loan", v["loan"]["loan_id"])
        send_all(key, http("POST", f"/repay/{NET}", {"loan_id": v["loan"]["loan_id"], "amount": round(v["loan"]["debt"] + 0.01, 2)})["transactions"])

    # 2. liquidity vault
    view = http("GET", f"/lenders/{NET}/{me}")
    lv = view["liquidity_vault"]
    print("LENDERDEMO 2. liquidity vault", lv["vault"], "exists" if lv["exists"] else "(creating)")
    if not lv["exists"]:
        send_all(key, [lv["create_tx"]])
    act(key, "vault_deposit", {"vault": lv["vault"], "amount": 10_000})
    act(key, "vault_rules", {"vault": lv["vault"], "defi_cap": 2_000, "max_lltv": 0.86, "max_term_days": 120})
    act(key, "vault_post_offer", {"vault": lv["vault"], "amount": 5_000, "rate_bps": 1000, "term_days": 60, "cure_hours": 24})
    view = http("GET", f"/lenders/{NET}/{me}")
    lvv = view["liquidity_vault"]
    print("LENDERDEMO    vault idle", lvv["idle"], "| DeFi cap", lvv["defi_cap"], "| max LLTV", lvv["max_lltv"],
          "| lends through Lombard", lvv["lombard_market_allowed"])

    # 3. approval offer
    before = {o["offer_id"] for o in view["offers"]}
    act(key, "post_offer", {"automatic": False, "amount": 1_000, "rate_bps": 1150, "term_days": 30, "cure_hours": 12, "assets": [PLTR, NFLX]})
    view = http("GET", f"/lenders/{NET}/{me}")
    offer = next(o for o in view["offers"] if o["offer_id"] not in before and not o["automatic"])
    print("LENDERDEMO 3. approval offer", offer["offer_id"], "| committed", offer["available"], offer["currency"])

    # 4. borrower asks for terms on that offer: a request
    q = http("POST", f"/terms/{NET}", {"borrower": me, "offer_id": offer["offer_id"], "assets": [PLTR, NFLX], "amount": str(150 * 10**6)})
    for _ in range(60):
        time.sleep(4)
        r = http("GET", q["poll"].replace("/markets/v1", ""))
        if r["status"] in ("succeeded", "failed"):
            break
    res = r.get("result") or {}
    print("LENDERDEMO 4. Lombard's terms", res.get("outcome"), "| value", res.get("collateral_value"), "| levels", res.get("levels"))
    if res.get("outcome") != "SIGNED":
        raise SystemExit(res.get("reason") or r.get("error"))
    send_all(key, [r["borrow_tx"]])

    # 5. the institution approves and pays
    view = http("GET", f"/lenders/{NET}/{me}")
    req = next(x for x in view["requests"] if x["live"] and x["offer_id"] == offer["offer_id"])
    print("LENDERDEMO 5. request", req["request_id"], "| amount", req["amount"], "| vault worth", req["vault_value_now"],
          "| LTV now", req["ltv_now_bps"])
    act(key, "approve_request", {"request_id": req["request_id"], "amount": req["amount"]})
    view = http("GET", f"/lenders/{NET}/{me}")
    loan = next(x for x in view["loans"] if x["open"] and x["offer_id"] == offer["offer_id"])
    print("LENDERDEMO    loan opened", loan["loan_id"], "| owed", loan["debt"], "| LTV", loan["ltv_bps"])

    # 6. repay; take the vault's idle money back
    send_all(key, http("POST", f"/repay/{NET}", {"loan_id": loan["loan_id"], "amount": round(loan["debt"] + 0.01, 2)})["transactions"])
    lvv = http("GET", f"/lenders/{NET}/{me}")["liquidity_vault"]
    act(key, "vault_withdraw", {"vault": lvv["vault"], "amount": lvv["idle"], "to": me})
    print("LENDERDEMO 6. repaid; vault idle now", http("GET", f"/lenders/{NET}/{me}")["liquidity_vault"]["idle"])


if __name__ == "__main__":
    main()
