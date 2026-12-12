"""Solana devnet setup for prices, margin calls and sales (no value): the keeper key takes the
keeper role, TSLA and NVDA are listed (5% most a sale may fall under Lombard's price), offer 1 (with
a one-day cure window) is posted, the keeper gets SOL for fees and test dollars as the test market
maker, and each stock's first price is Lombard's own valuation from the live API."""
from __future__ import annotations

import json
import struct
import sys
import time
import urllib.request

from devnet_common import (SYSTEM, TOKEN, AccountMeta, Instruction, Keypair, Pubkey, ata, create_ata_ix, exists, mint_to_ix, rpc,
                           send, token_balance)

API = "https://uselombard.io/markets/v1"
USD = Pubkey.from_string("DGNpaXZiCFKPida5DNVcFXqyXej3drx1T41GonpRaBBg")
STOCKS = {"TSLA": "5Tyt4BbqCuVJEKmw7ENmKriofmDyiZnXs588ECpPG8Rw", "NVDA": "B1w9H2kkNK5gFNYV9zCEjqTyCYERjJqg35jrhAsVRUUn"}
SIX = 10**6


def http(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"content-type": "application/json", "accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https URL
        return json.loads(r.read())


def lombard_price(borrower: str, mint: str) -> float:
    """Lombard's value of the vault's holding of one stock, per share (a terms request on that stock alone)."""
    q = http("POST", "/terms/solana-devnet", {"borrower": borrower, "assets": [mint], "amount": "1000000"})
    for _ in range(60):
        time.sleep(4)
        r = http("GET", q["poll"].replace("/markets/v1", ""))
        if r["status"] in ("succeeded", "failed"):
            break
    res = r.get("result") or {}
    qty = res.get("holdings", [{}])[0].get("quantity") if res.get("holdings") else None
    qty = qty or 2.0
    return float(res["collateral_value"]) / qty


def main() -> None:
    keys = sys.argv[1]
    load = lambda n: Keypair.from_json(open(f"{keys}/{n}.json").read())  # noqa: E731
    admin, keeper = load("deployer"), load("keeper")
    prog = load("market-program").pubkey()
    cfg = Pubkey.find_program_address([b"market"], prog)[0]
    risk = load("risk-signer").pubkey()
    me, kp = admin.pubkey(), keeper.pubkey()

    # roles: the keeper key runs prices, calls and sales; the risk signer is unchanged
    send(admin, [Instruction(prog, bytes([7]) + bytes(kp) + bytes(risk), [AccountMeta(me, True, False), AccountMeta(cfg, False, True)])])
    print("SOLMKT keeper role", kp)

    # the keeper: SOL for fees, test dollars as the test market maker
    if rpc("getBalance", [str(kp)])["value"] < 200_000_000:
        send(admin, [Instruction(SYSTEM, struct.pack("<IQ", 2, 300_000_000), [AccountMeta(me, True, True), AccountMeta(kp, False, True)])])
    kusd = ata(kp, USD, TOKEN)
    send(admin, [create_ata_ix(me, kp, USD, TOKEN)])
    if token_balance(kusd) < 50_000 * SIX:
        send(admin, [mint_to_ix(USD, kusd, me, 100_000 * SIX, TOKEN)])
    print("SOLMKT keeper SOL", rpc("getBalance", [str(kp)])["value"] / 1e9, "| tUSD", token_balance(kusd) / SIX)

    # list both stocks, then the first prices (Lombard's own valuation), pushed by the keeper
    for sym, mint_s in STOCKS.items():
        mint = Pubkey.from_string(mint_s)
        px = Pubkey.find_program_address([b"price", bytes(mint)], prog)[0]
        send(admin, [Instruction(prog, bytes([5]) + struct.pack("<H", 500), [
            AccountMeta(me, True, True), AccountMeta(cfg, False, False), AccountMeta(px, False, True), AccountMeta(mint, False, False),
            AccountMeta(SYSTEM, False, False)])])
        dollars = lombard_price(str(me), mint_s)
        price_e18 = round(dollars * 10**18)                    # both 6 decimals: tUSD base units per share base unit
        send(keeper, [Instruction(prog, bytes([6]) + price_e18.to_bytes(16, "little"),
                                  [AccountMeta(kp, True, False), AccountMeta(cfg, False, False), AccountMeta(px, False, True)])])
        print(f"SOLMKT listed {sym} (5% slippage) at ${dollars:,.2f} (Lombard's valuation), price account {px}")

    # offer 1: 400k tUSD, 12% a year, 90 days, one-day cure window
    auth = Pubkey.find_program_address([b"authority"], prog)[0]
    offer = Pubkey.find_program_address([b"offer", bytes(me), struct.pack("<Q", 1)], prog)[0]
    if not exists(offer):
        data = bytes([1]) + struct.pack("<QQHIIHB", 1, 400_000 * SIX, 1200, 90 * 86_400, 86_400, 0, 6)
        send(admin, [Instruction(prog, data, [
            AccountMeta(me, True, True), AccountMeta(offer, False, True), AccountMeta(ata(me, USD, TOKEN), False, True),
            AccountMeta(ata(auth, USD, TOKEN), False, True), AccountMeta(USD, False, False), AccountMeta(TOKEN, False, False),
            AccountMeta(SYSTEM, False, False)])])
    print("SOLMKT offer 1", offer)


if __name__ == "__main__":
    main()
