"""Lombard Markets on Solana (11 Dec 2026): what the back end needs to price a Solana vault and sign
terms for the lombard-market program (solana/lombard-market).

- Addresses: base58, program-derived addresses (the vault, the loan, the nonce, the authority).
- The vault's holdings, read from the chain (SPL Token and Token-2022 accounts the vault owns).
- Terms: borsh-serialised exactly as the program reads them (they name the loan program), signed with Lombard's Ed25519 risk signer (CRI_MARKETS_SOLANA_RISK_SIGNER_KEY,
  Secret Manager; test networks only).
- The two instructions a wallet sends together: the Ed25519 check, then Borrow.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import urllib.request
from typing import Any

TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN22 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SYSTEM = "11111111111111111111111111111111"
INSTRUCTIONS_SYSVAR = "Sysvar1nstructions1111111111111111111111111"
ED25519_PROGRAM = "Ed25519SigVerify111111111111111111111111111"
HEADERS = {"content-type": "application/json", "accept": "application/json", "user-agent": "rpc-client/1.0"}

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


def b58decode(s: str) -> bytes:
    n = 0
    for c in s:
        n = n * 58 + _B58.index(c)
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + body


def key(s: str) -> bytes:
    b = b58decode(s)
    if len(b) != 32:
        raise ValueError(f"not a Solana address: {s}")
    return b


# ---------------------------------------------------------------------------- program addresses

_P = 2**255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def on_curve(b: bytes) -> bool:
    """Whether 32 bytes decode to a point on ed25519 (a program address must not)."""
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    u, v = (y * y - 1) % _P, (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0:
        return not (b[31] >> 7)
    return pow(x2, (_P - 1) // 2, _P) == 1


def find_program_address(seeds: list[bytes], program: str) -> tuple[str, int]:
    pid = key(program)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + pid + b"ProgramDerivedAddress").digest()
        if not on_curve(h):
            return b58encode(h), bump
    raise ValueError("no program address")


def vault_address(vault_program: str, owner: str) -> str:
    return find_program_address([b"vault", key(owner)], vault_program)[0]


def associated_token_address(owner: str, mint: str, token_program: str) -> str:
    return find_program_address([key(owner), key(token_program), key(mint)],
                                "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")[0]


# ---------------------------------------------------------------------------- chain reads

def _rpc(url: str, method: str, params: list[Any]) -> Any:
    if not url.startswith("https://"):
        raise ValueError("RPC endpoints must be https")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=HEADERS), timeout=20) as r:  # nosec B310 - https only (checked above)
        out = json.loads(r.read())
    if "error" in out:
        raise RuntimeError(f"{method} failed: {str(out['error'])[:200]}")
    return out["result"]


def holdings(url: str, owner: str) -> dict[str, dict[str, Any]]:
    """mint -> {amount (raw), decimals, account, token_program} for every token account ``owner`` holds."""
    out: dict[str, dict[str, Any]] = {}
    for tp in (TOKEN, TOKEN22):
        res = _rpc(url, "getTokenAccountsByOwner", [owner, {"programId": tp}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        for a in res.get("value") or []:
            info = a["account"]["data"]["parsed"]["info"]
            amt = int(info["tokenAmount"]["amount"])
            prev = out.get(info["mint"])
            if prev is None or amt > prev["amount"]:
                out[info["mint"]] = {"amount": amt, "decimals": int(info["tokenAmount"]["decimals"]), "account": a["pubkey"],
                                     "token_program": tp}
    return out


# ---------------------------------------------------------------------------- terms

def terms_bytes(t: dict[str, Any]) -> bytes:
    """borsh(Terms), field for field as solana/lombard-market reads it."""
    lv = t["levels"]
    out = key(t["program"]) + key(t["borrower"]) + key(t["vault"]) + key(t["offer"])
    out += struct.pack("<QH", int(t["amount"]), int(t["max_ltv_bps"]))
    out += struct.pack("<HHH", int(lv["call_bps"]), int(lv["liquidation_bps"]), int(lv["target_bps"]))
    out += struct.pack("<I", len(t["collateral"]))
    for c in t["collateral"]:
        out += key(c["mint"]) + struct.pack("<Q", int(c["amount"]))
    return out + struct.pack("<Qq", int(t["nonce"]), int(t["deadline"]))


def terms_message(loan_program: str, t: dict[str, Any]) -> bytes:
    if t.get("program") != loan_program:
        raise ValueError("terms must name the loan program")
    return terms_bytes(t)


def signer_seed() -> bytes | None:
    """The risk signer's 32-byte Ed25519 seed from the Solana keypair JSON (64 numbers) in the env."""
    raw = os.environ.get("CRI_MARKETS_SOLANA_RISK_SIGNER_KEY")
    if not raw or raw == "UNSET":
        return None
    arr = json.loads(raw)
    return bytes(arr[:32])


def sign(seed: bytes, message: bytes) -> tuple[bytes, bytes]:
    """(signature, public key)."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    k = Ed25519PrivateKey.from_private_bytes(seed)
    return k.sign(message), k.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def ed25519_ix_data(signature: bytes, pubkey: bytes, message_len: int, borrow_ix_index: int = 1) -> bytes:
    """The Ed25519 program's instruction: signature and key inline, the message read from the Borrow
    instruction's data (after its variant byte), so the terms are not carried twice."""
    head = bytes([1, 0]) + struct.pack("<7H", 16, 0xFFFF, 80, 0xFFFF, 1, message_len, borrow_ix_index)
    return head + signature + pubkey


def borrow_instructions(d: dict[str, Any], t: dict[str, Any], signature: bytes, pubkey: bytes, receiver_token_account: str,
                        collateral_accounts: list[str]) -> list[dict[str, Any]]:
    """[Ed25519 check, Borrow] as {program, accounts [{pubkey, signer, writable}], data (base64)}."""
    prog, vprog = d["loan_program"], d["vault_program"]
    usd = next(iter(d["loan_tokens"]))
    usd_tp = d["loan_tokens"][usd].get("token_program", TOKEN)
    auth = find_program_address([b"authority"], prog)[0]
    acct = lambda p, s=False, w=False: {"pubkey": p, "signer": s, "writable": w}
    msg = terms_message(prog, t)
    accounts = [acct(t["borrower"], True, True), acct(find_program_address([b"market"], prog)[0]), acct(t["offer"], w=True),
                acct(t["vault"], w=True), acct(find_program_address([b"loan", key(t["vault"])], prog)[0], w=True),
                acct(find_program_address([b"nonce", struct.pack("<Q", int(t["nonce"]))], prog)[0], w=True),
                acct(associated_token_address(auth, usd, usd_tp), w=True), acct(usd), acct(receiver_token_account, w=True),
                acct(usd_tp), acct(vprog), acct(find_program_address([b"config"], vprog)[0]), acct(auth),
                acct(INSTRUCTIONS_SYSVAR), acct(SYSTEM)] + [acct(a) for a in collateral_accounts]
    dec = int(d["loan_tokens"][usd].get("decimals", 6))
    return [{"program": ED25519_PROGRAM, "accounts": [], "data": base64.b64encode(ed25519_ix_data(signature, pubkey, len(msg))).decode()},
            {"program": prog, "accounts": accounts, "data": base64.b64encode(bytes([3]) + terms_bytes(t) + bytes([dec])).decode()}]
