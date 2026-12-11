"""First Solana test loan (devnet, no value): ask Lombard's API for terms on the deployer's vault,
send the two instructions it returns (Ed25519 check + Borrow) from the deployer's wallet, read the
loan and the vault back, then repay in full and check the vault is released."""
from __future__ import annotations

import base64
import json
import struct
import sys
import time
import urllib.error
import urllib.request

from devnet_common import (TOKEN, AccountMeta, Instruction, Pubkey, ata, exists, load_keys, rpc, send, token_balance)

API = "https://uselombard.io/markets/v1"
NET = "solana-devnet"
USD = Pubkey.from_string("DGNpaXZiCFKPida5DNVcFXqyXej3drx1T41GonpRaBBg")
STOCKS = ["5Tyt4BbqCuVJEKmw7ENmKriofmDyiZnXs588ECpPG8Rw", "B1w9H2kkNK5gFNYV9zCEjqTyCYERjJqg35jrhAsVRUUn"]


def http(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"content-type": "application/json", "accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https URL
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"API {exc.code}: {exc.read().decode()[:600]}") from exc


def main() -> None:
    k = load_keys(sys.argv[1])
    payer = k["deployer"]
    me = payer.pubkey()
    market_prog, vault_prog = k["market-program"].pubkey(), k["vault-program"].pubkey()
    mine = ata(me, USD, TOKEN)
    before = token_balance(mine)

    q = http("POST", f"/terms/{NET}", {"borrower": str(me), "assets": STOCKS, "amount": str(100 * 10**6)})
    print("SOLLOAN terms job", q.get("job_id"))
    for _ in range(80):
        time.sleep(5)
        r = http("GET", q["poll"].replace("/markets/v1", ""))
        if r["status"] in ("succeeded", "failed"):
            break
    res = r.get("result") or {}
    print("SOLLOAN outcome", res.get("outcome"), "| value", res.get("collateral_value"), "| up to", res.get("approved_amount"),
          "| levels", res.get("levels"), "| reason", res.get("reason") or r.get("error"))
    for line in res.get("explanation") or []:
        print("SOLLOAN  ", line)
    if res.get("outcome") != "SIGNED":
        sys.exit(1)
    print("SOLLOAN signer", res["signer"], "(Lombard's Solana risk signer)")

    ixs = [Instruction(Pubkey.from_string(i["program"]), base64.b64decode(i["data"]),
                       [AccountMeta(Pubkey.from_string(a["pubkey"]), a["signer"], a["writable"]) for a in i["accounts"]])
           for i in res["instructions"]]
    sig = send(payer, ixs)
    print("SOLLOAN borrow tx", sig)
    vault = Pubkey.find_program_address([b"vault", bytes(me)], vault_prog)[0]
    loan = Pubkey.find_program_address([b"loan", bytes(vault)], market_prog)[0]
    v = base64.b64decode(rpc("getAccountInfo", [str(vault), {"encoding": "base64", "commitment": "confirmed"}])["value"]["data"][0])
    print("SOLLOAN received", (token_balance(mine) - before) / 1e6, "tUSD | vault pledged", bool(v[33]), "| loan account", loan)

    offer = Pubkey.from_string(res["terms"]["offer"])
    lender_ta = mine                                       # the deployer is also the test lender
    auth = Pubkey.find_program_address([b"authority"], market_prog)[0]
    vcfg = Pubkey.find_program_address([b"config"], vault_prog)[0]
    repay = Instruction(market_prog, bytes([4]) + struct.pack("<QB", 200 * 10**6, 6), [
        AccountMeta(me, True, True), AccountMeta(loan, False, True), AccountMeta(offer, False, False),
        AccountMeta(lender_ta, False, True), AccountMeta(mine, False, True), AccountMeta(USD, False, False),
        AccountMeta(Pubkey.from_string(str(TOKEN)), False, False), AccountMeta(vault, False, True), AccountMeta(vault_prog, False, False),
        AccountMeta(vcfg, False, False), AccountMeta(auth, False, False), AccountMeta(me, False, True)])
    print("SOLLOAN repay tx", send(payer, [repay]))
    v = base64.b64decode(rpc("getAccountInfo", [str(vault), {"encoding": "base64", "commitment": "confirmed"}])["value"]["data"][0])
    print("SOLLOAN after repayment: vault pledged", bool(v[33]), "| loan account closed", not exists(loan))


if __name__ == "__main__":
    main()
