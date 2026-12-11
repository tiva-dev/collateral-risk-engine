"""Shared helpers for the Solana devnet scripts (raw instructions; no SPL client library)."""
from __future__ import annotations

import base64
import json
import struct
import time
import urllib.error
import urllib.request

from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

RPC = "https://api.devnet.solana.com"
SYSTEM = Pubkey.from_string("11111111111111111111111111111111")
TOKEN = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
TOKEN22 = Pubkey.from_string("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
ATA = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
RENT = Pubkey.from_string("SysvarRent111111111111111111111111111111111")
MINT_LEN = 82


def rpc(method: str, params: list) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"content-type": "application/json", "user-agent": "rpc-client/1.0"})
    for attempt in range(8):                 # the public devnet RPC rate-limits (429): back off and retry
        try:
            with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https URL
                out = json.loads(r.read())
            break
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 7:
                raise
            time.sleep(2 * (attempt + 1))
    if "error" in out:
        raise RuntimeError(f"{method}: {out['error']}")
    return out["result"]


def exists(p: Pubkey) -> bool:
    return rpc("getAccountInfo", [str(p), {"encoding": "base64", "commitment": "confirmed"}])["value"] is not None


def send(payer: Keypair, ixs: list[Instruction], extra: list[Keypair] | None = None) -> str:
    bh = Hash.from_string(rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"])
    tx = Transaction([payer, *(extra or [])], Message.new_with_blockhash(ixs, payer.pubkey(), bh), bh)
    sig = rpc("sendTransaction", [base64.b64encode(bytes(tx)).decode(), {"encoding": "base64", "preflightCommitment": "confirmed"}])
    for _ in range(60):
        st = rpc("getSignatureStatuses", [[sig]])["value"][0]
        if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
            if st.get("err"):
                raise RuntimeError(f"{sig} failed: {st['err']}")
            return sig
        time.sleep(1.5)
    raise RuntimeError(f"{sig} not confirmed")


def ata(owner: Pubkey, mint: Pubkey, tp: Pubkey) -> Pubkey:
    return Pubkey.find_program_address([bytes(owner), bytes(tp), bytes(mint)], ATA)[0]


def create_ata_ix(payer: Pubkey, owner: Pubkey, mint: Pubkey, tp: Pubkey) -> Instruction:
    return Instruction(ATA, bytes([1]), [AccountMeta(payer, True, True), AccountMeta(ata(owner, mint, tp), False, True),
                                         AccountMeta(owner, False, False), AccountMeta(mint, False, False),
                                         AccountMeta(SYSTEM, False, False), AccountMeta(tp, False, False)])   # idempotent


def create_mint_ixs(payer: Pubkey, mint: Pubkey, tp: Pubkey, decimals: int, lamports: int) -> list[Instruction]:
    create = Instruction(SYSTEM, struct.pack("<IQQ", 0, lamports, MINT_LEN) + bytes(tp),
                         [AccountMeta(payer, True, True), AccountMeta(mint, True, True)])
    init = Instruction(tp, bytes([20, decimals]) + bytes(payer) + bytes([0]), [AccountMeta(mint, False, True)])   # InitializeMint2
    return [create, init]


def mint_to_ix(mint: Pubkey, to: Pubkey, authority: Pubkey, amount: int, tp: Pubkey) -> Instruction:
    return Instruction(tp, bytes([7]) + struct.pack("<Q", amount),
                       [AccountMeta(mint, False, True), AccountMeta(to, False, True), AccountMeta(authority, True, False)])


def token_balance(acct: Pubkey) -> int:
    v = rpc("getTokenAccountBalance", [str(acct), {"commitment": "confirmed"}])["value"]
    return int(v["amount"])


def load_keys(keys: str) -> dict[str, Keypair]:
    return {n: Keypair.from_json(open(f"{keys}/{n}.json").read()) for n in ("deployer", "vault-program", "market-program", "risk-signer")}
