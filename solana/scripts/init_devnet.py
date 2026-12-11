"""One-time setup of the Lombard programs on Solana devnet: the vault program trusts only the loan
program's authority to pledge and release; the loan program trusts Lombard's Ed25519 risk signer.
Idempotent: an initialised config is read back and checked, never rewritten. Keys are read from
files the workflow fetched from Secret Manager; nothing secret is printed."""
from __future__ import annotations

import base64
import json
import sys
import urllib.request

from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

RPC = "https://api.devnet.solana.com"
SYSTEM = Pubkey.from_string("11111111111111111111111111111111")


def rpc(method: str, params: list) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"content-type": "application/json", "user-agent": "rpc-client/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https URL
        out = json.loads(r.read())
    if "error" in out:
        raise RuntimeError(f"{method}: {out['error']}")
    return out["result"]


def account(p: Pubkey) -> bytes | None:
    v = rpc("getAccountInfo", [str(p), {"encoding": "base64", "commitment": "confirmed"}])["value"]
    return base64.b64decode(v["data"][0]) if v else None


def send(payer: Keypair, ix: Instruction) -> str:
    bh = Hash.from_string(rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"])
    tx = Transaction([payer], Message.new_with_blockhash([ix], payer.pubkey(), bh), bh)
    sig = rpc("sendTransaction", [base64.b64encode(bytes(tx)).decode(), {"encoding": "base64", "preflightCommitment": "confirmed"}])
    for _ in range(40):
        st = rpc("getSignatureStatuses", [[sig]])["value"][0]
        if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
            if st.get("err"):
                raise RuntimeError(f"{sig} failed: {st['err']}")
            return sig
        __import__("time").sleep(1.5)
    raise RuntimeError(f"{sig} not confirmed")


def main() -> None:
    keys = sys.argv[1]
    load = lambda n: Keypair.from_json(open(f"{keys}/{n}.json").read())  # noqa: E731
    payer, vault_prog, market_prog, risk = (load("deployer"), load("vault-program").pubkey(),
                                           load("market-program").pubkey(), load("risk-signer").pubkey())
    authority, _ = Pubkey.find_program_address([b"authority"], market_prog)
    vcfg, _ = Pubkey.find_program_address([b"config"], vault_prog)
    mcfg, _ = Pubkey.find_program_address([b"market"], market_prog)
    print("SOLINIT risk signer", risk)
    print("SOLINIT market authority (the vault program's market)", authority)

    data = account(vcfg)
    if data is None:
        ix = Instruction(vault_prog, bytes([0]) + bytes(payer.pubkey()) + bytes(authority),
                         [AccountMeta(payer.pubkey(), True, True), AccountMeta(vcfg, False, True), AccountMeta(SYSTEM, False, False)])
        print("SOLINIT vault config set:", send(payer, ix))
        data = account(vcfg)
    ok = data is not None and data[32:64] == bytes(authority)
    print("SOLINIT vault config", vcfg, "market =", Pubkey.from_bytes(data[32:64]) if data else None, "OK" if ok else "MISMATCH")

    data = account(mcfg)
    if data is None:
        ix = Instruction(market_prog, bytes([0]) + bytes(payer.pubkey()) + bytes(risk) + bytes(payer.pubkey()) + bytes(vault_prog),
                         [AccountMeta(payer.pubkey(), True, True), AccountMeta(mcfg, False, True), AccountMeta(SYSTEM, False, False)])
        print("SOLINIT market config set:", send(payer, ix))
        data = account(mcfg)
    ok2 = data is not None and data[32:64] == bytes(risk) and data[96:128] == bytes(vault_prog)
    print("SOLINIT market config", mcfg, "risk signer =", Pubkey.from_bytes(data[32:64]) if data else None,
          "vault program =", Pubkey.from_bytes(data[96:128]) if data else None, "OK" if ok2 else "MISMATCH")
    sys.exit(0 if ok and ok2 else 1)


if __name__ == "__main__":
    main()
