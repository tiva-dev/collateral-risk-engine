"""Solana devnet test setup (no value): a test dollar (tUSD, SPL Token), test tokenized stocks on
Token-2022 (as xStocks), the deployer's vault holding 2 of each stock (sent before the vault exists,
as from an exchange), and a 500k tUSD offer from the deployer as test lender. Mint keypairs are
derived, so the mints are the same on every run; anything already done is skipped."""
from __future__ import annotations

import hashlib
import struct
import sys

from devnet_common import (SYSTEM, TOKEN, TOKEN22, AccountMeta, Instruction, Keypair, Pubkey, ata, create_ata_ix,
                           create_mint_ixs, exists, load_keys, mint_to_ix, rpc, send, token_balance)

STOCKS = ("TSLA", "NVDA")
SIX = 10**6


def main() -> None:
    k = load_keys(sys.argv[1])
    payer = k["deployer"]
    me = payer.pubkey()
    vault_prog, market_prog = k["vault-program"].pubkey(), k["market-program"].pubkey()
    seed = bytes(payer)[:32]
    mint_kp = {s: Keypair.from_seed(hashlib.sha256(seed + f"lombard-devnet-mint-{s}".encode()).digest()) for s in ("tUSD", *STOCKS)}
    rent = rpc("getMinimumBalanceForRentExemption", [82])
    for sym, kp in mint_kp.items():
        tp = TOKEN if sym == "tUSD" else TOKEN22
        if not exists(kp.pubkey()):
            send(payer, create_mint_ixs(me, kp.pubkey(), tp, 6, rent), [kp])
        print(f"SOLSETUP mint {sym} {kp.pubkey()} ({'SPL Token' if tp == TOKEN else 'Token-2022'})")
    usd = mint_kp["tUSD"].pubkey()

    # the deployer's tUSD (test lender and test borrower's repayment money)
    mine = ata(me, usd, TOKEN)
    send(payer, [create_ata_ix(me, me, usd, TOKEN)])
    if token_balance(mine) < 1_000 * SIX:
        send(payer, [mint_to_ix(usd, mine, me, 1_000_000 * SIX, TOKEN)])
    print("SOLSETUP deployer tUSD", token_balance(mine) / SIX)

    # the deployer's vault: stock first (plain transfers), then the vault itself
    vault = Pubkey.find_program_address([b"vault", bytes(me)], vault_prog)[0]
    for sym in STOCKS:
        m = mint_kp[sym].pubkey()
        va = ata(vault, m, TOKEN22)
        send(payer, [create_ata_ix(me, vault, m, TOKEN22)])
        if token_balance(va) == 0:
            send(payer, [mint_to_ix(m, va, me, 2 * SIX, TOKEN22)])
        print(f"SOLSETUP vault holds {token_balance(va) / SIX} {sym}")
    if not exists(vault):
        send(payer, [Instruction(vault_prog, bytes([1]), [AccountMeta(me, True, True), AccountMeta(me, False, False),
                                                          AccountMeta(vault, False, True), AccountMeta(SYSTEM, False, False)])])
    print("SOLSETUP deployer vault", vault)

    # the offer: escrow is the loan program authority's tUSD account
    auth = Pubkey.find_program_address([b"authority"], market_prog)[0]
    escrow = ata(auth, usd, TOKEN)
    send(payer, [create_ata_ix(me, auth, usd, TOKEN)])
    offer = Pubkey.find_program_address([b"offer", bytes(me), struct.pack("<Q", 0)], market_prog)[0]
    if not exists(offer):
        data = bytes([1]) + struct.pack("<QQHIHB", 0, 500_000 * SIX, 1200, 90 * 86_400, 0, 6)
        send(payer, [Instruction(market_prog, data, [
            AccountMeta(me, True, True), AccountMeta(offer, False, True), AccountMeta(mine, False, True),
            AccountMeta(escrow, False, True), AccountMeta(usd, False, False), AccountMeta(TOKEN, False, False),
            AccountMeta(SYSTEM, False, False)])])
    print("SOLSETUP offer", offer, "escrow tUSD", token_balance(escrow) / SIX)
    print("SOLSETUP deployer SOL", rpc("getBalance", [str(me)])["value"] / 1e9)


if __name__ == "__main__":
    main()
