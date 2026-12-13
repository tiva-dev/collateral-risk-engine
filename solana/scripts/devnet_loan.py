"""Solana devnet test loan exactly as a wallet does it (no value): Lombard's API prices the
deployer's vault, signs the terms and builds the whole transaction; the wallet (here the deployer
key) only signs and sends. Then repay through the API's repay transaction.

withdraw: borrow, then take part of the collateral back while the loan is open (Lombard re-prices
what would remain and signs; the program re-checks the LTV), repay, and put the tokens back.

lender: post a new offer through the API's lender transaction, see it among the open offers, take
the money back out of it.

drill: borrow, lower the on-chain prices on purpose (the keeper key), let the real keeper code
(app/onchain/solana_keeper.py) send the margin call and the sale to the test market maker, put
Lombard's prices back, repay the rest. The price fall is artificial; everything else is real."""
from __future__ import annotations

import base64
import json
import sys
import time
import urllib.error
import urllib.request

from devnet_common import TOKEN, TOKEN22, Instruction, AccountMeta, Keypair, Pubkey, ata, rpc, token_balance
from solders.message import Message
from solders.transaction import Transaction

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


def sign_and_send(payer: Keypair, tx: dict) -> str:
    msg = Message.from_bytes(base64.b64decode(tx["message_base64"]))
    signed = Transaction([payer], msg, msg.recent_blockhash)
    sig = rpc("sendTransaction", [base64.b64encode(bytes(signed)).decode(), {"encoding": "base64", "preflightCommitment": "confirmed"}])
    for _ in range(60):
        st = rpc("getSignatureStatuses", [[sig]])["value"][0]
        if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
            if st.get("err"):
                raise SystemExit(f"{sig} failed: {st['err']}")
            return sig
        time.sleep(1.5)
    raise SystemExit(f"{sig} not confirmed")


def borrow(payer: Keypair, amount: int) -> None:
    q = http("POST", f"/terms/{NET}", {"borrower": str(payer.pubkey()), "assets": STOCKS, "amount": str(amount)})
    for _ in range(80):
        time.sleep(4)
        r = http("GET", q["poll"].replace("/markets/v1", ""))
        if r["status"] in ("succeeded", "failed"):
            break
    res = r.get("result") or {}
    print("SOLLOAN terms", res.get("outcome"), "| value", round(res.get("collateral_value") or 0, 2), "| up to",
          round(res.get("approved_amount") or 0, 2), "| levels", res.get("levels"))
    if res.get("outcome") != "SIGNED":
        raise SystemExit(res.get("reason") or r.get("error"))
    tx = r["transaction"]
    print("SOLLOAN API-built transaction", tx["size_bytes"], "of", tx["max_bytes"], "bytes; signers", tx["signers"])
    print("SOLLOAN borrow tx", sign_and_send(payer, tx))


def loan_view(owner: str) -> dict:
    return http("GET", f"/vaults/{NET}/{owner}")


def repay_all(payer: Keypair) -> None:
    v = loan_view(str(payer.pubkey()))
    if not v.get("loan"):
        print("SOLLOAN no loan to repay")
        return
    r = http("POST", f"/solana/repay/{NET}", {"owner": str(payer.pubkey()), "amount": round(v["loan"]["debt"] + 1, 6)})
    print("SOLLOAN repay tx", sign_and_send(payer, r["transaction"]))


def main() -> None:
    keys, mode = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "loan")
    load = lambda n: Keypair.from_json(open(f"{keys}/{n}.json").read())  # noqa: E731
    payer = load("deployer")
    me = str(payer.pubkey())
    before = token_balance(ata(payer.pubkey(), USD, TOKEN))
    if mode == "loan":
        borrow(payer, 100 * 10**6)
        print("SOLLOAN after borrow:", json.dumps(loan_view(me).get("loan")))
        repay_all(payer)
        print("SOLLOAN after repay: loan", loan_view(me).get("loan"), "| tUSD change", (token_balance(ata(payer.pubkey(), USD, TOKEN)) - before) / 1e6)
        return

    if mode == "withdraw":
        if not loan_view(me).get("loan"):
            borrow(payer, 100 * 10**6)
        else:
            print("SOLWITHDRAW using the loan already open")
        v = loan_view(me)
        tsla = next(h for h in v["holdings"] if h["mint"] == STOCKS[0])
        part = int(tsla["amount_raw"]) // 4
        q = http("POST", f"/withdrawals/{NET}", {"owner": me, "asset": STOCKS[0], "amount": str(part)})
        for _ in range(80):
            time.sleep(4)
            r = http("GET", q["poll"].replace("/markets/v1", ""))
            if r["status"] in ("succeeded", "failed"):
                break
        res = r.get("result") or {}
        print("SOLWITHDRAW Lombard:", res.get("outcome"), "| value after", round(res.get("value_after") or 0, 2),
              "| LTV after", round(res.get("ltv_after") or 0, 4), "| limit", res.get("max_ltv_bps"), "|", res.get("reason") or "")
        if res.get("outcome") != "SIGNED":
            raise SystemExit("not approved")
        print("SOLWITHDRAW tx (loan open)", sign_and_send(payer, r["transaction"]), "|", part / 10 ** tsla["decimals"], "TSLA to the owner")
        v = loan_view(me)
        print("SOLWITHDRAW vault now", [(h["symbol"], h["amount"]) for h in v["holdings"]], "| loan debt", v["loan"]["debt"])
        repay_all(payer)
        vault = Pubkey.from_string(v["vault"])
        mint = Pubkey.from_string(STOCKS[0])
        src, dst = ata(payer.pubkey(), mint, TOKEN22), ata(vault, mint, TOKEN22)
        back = Instruction(TOKEN22, bytes([12]) + part.to_bytes(8, "little") + bytes([tsla["decimals"]]),
                           [AccountMeta(src, False, True), AccountMeta(mint, False, False), AccountMeta(dst, False, True),
                            AccountMeta(payer.pubkey(), True, False)])
        from devnet_common import send as send_ixs
        print("SOLWITHDRAW tokens put back in the vault", send_ixs(payer, [back]))
        print("SOLWITHDRAW end: loan", loan_view(me).get("loan"), "| vault", [(h["symbol"], h["amount"]) for h in loan_view(me)["holdings"]])
        return
    if mode == "lender":
        r = http("POST", f"/tx/{NET}", {"action": "post_offer", "params": {"lender": me, "amount": 1000, "rate_bps": 900,
                                                                           "term_days": 30, "cure_hours": 24}})
        print("SOLLENDER post_offer tx", sign_and_send(payer, r["transaction"]))
        time.sleep(35)                                           # the offers list is cached 30 seconds
        mine = [o for o in http("GET", f"/offers/{NET}")["offers"] if o["lender"] == me]
        print("SOLLENDER my open offers", [(o["offer"], o.get("available"), o.get("rate_bps"), o.get("term_days")) for o in mine])
        new = max(mine, key=lambda o: o.get("rate_bps") == 900 and o.get("available") or 0)
        r = http("POST", f"/tx/{NET}", {"action": "withdraw_offer", "params": {"lender": me, "offer": new["offer"], "amount": 1000}})
        print("SOLLENDER withdraw_offer tx", sign_and_send(payer, r["transaction"]))
        time.sleep(35)
        left = [o for o in http("GET", f"/offers/{NET}")["offers"] if o["offer"] == new["offer"]]
        print("SOLLENDER offer after taking the money back", [(o["offer"], o.get("available")) for o in left] or "not listed (empty)")
        return

    # ---- drill
    sys.path.insert(0, "../..")
    from app.onchain import solana as SOL
    from app.onchain import solana_keeper as K
    d = K.DEPLOYMENTS[NET]
    keeper_seed = bytes(json.load(open(f"{keys}/keeper.json"))[:32])
    kp = SOL.address_of(keeper_seed)
    prog = d["loan_program"]
    cfg = SOL.find_program_address([b"market"], prog)[0]
    borrow(payer, 500 * 10**6)
    original = {}
    for mint in STOCKS:
        acct = SOL.price_account(prog, mint)
        original[mint] = SOL.parse_price(SOL.account_data(d["rpc"], acct))[0]
    def push(mint: str, price: int) -> str:
        ix = {"program": prog, "data": base64.b64encode(bytes([6]) + price.to_bytes(16, "little")).decode(),
              "accounts": [{"pubkey": kp, "signer": True, "writable": False}, {"pubkey": cfg, "signer": False, "writable": False},
                           {"pubkey": SOL.price_account(prog, mint), "signer": False, "writable": True}]}
        return SOL.send(d["rpc"], {kp: keeper_seed}, kp, [ix])
    for mint in STOCKS:
        push(mint, original[mint] * 55 // 100)
    print("SOLDRILL prices lowered to 55% on purpose (keeper key)")
    time.sleep(3)
    for row in K.check_loans(d, keeper_seed, time.time()):
        print("SOLDRILL keeper:", json.dumps(row))
    time.sleep(3)
    print("SOLDRILL loan after the keeper:", json.dumps(loan_view(me).get("loan")))
    for mint in STOCKS:
        push(mint, original[mint])
    print("SOLDRILL prices restored to Lombard's valuation")
    time.sleep(3)
    repay_all(payer)
    v = loan_view(me)
    print("SOLDRILL end: loan", v.get("loan"), "| vault", [(h["symbol"], h["amount"]) for h in v["holdings"]])


if __name__ == "__main__":
    main()
