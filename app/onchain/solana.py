"""Lombard Markets on Solana (11 Dec 2026): what the back end needs to price a Solana vault and sign
terms for the lombard-market program (solana/lombard-market).

- Addresses: base58, program-derived addresses (the vault, the loan, the nonce, the authority).
- The vault's holdings, read from the chain (SPL Token and Token-2022 accounts the vault owns).
- Terms: borsh-serialised exactly as the program reads them (they name the loan program), signed with Lombard's Ed25519 risk signer (CRI_MARKETS_SOLANA_RISK_SIGNER_KEY,
  Secret Manager; test networks only).
- The two instructions a wallet sends together: the Ed25519 check, then Borrow. Lombard signs the
  SHA-256 of the terms, carried inline, so a wallet may add its own instructions anywhere.
- Whole transactions (legacy messages) built here with a fresh blockhash: a wallet only signs.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import time
import urllib.error
import urllib.request
from typing import Any

TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN22 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SYSTEM = "11111111111111111111111111111111"
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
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
    for attempt in range(4):                  # public RPCs rate-limit (429): back off briefly
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=HEADERS), timeout=20) as r:  # nosec B310 - https only (checked above)
                out = json.loads(r.read())
            break
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))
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


# ---------------------------------------------------------------------------- scaled UI amounts

SCALED_UI_AMOUNT = 25          # Token-2022 extension type (xStocks and Ondo mints use it: dividends, splits)
_mints: dict[str, tuple[bytes, float]] = {}


def multiplier_from_mint(data: bytes, now: float) -> float:
    """Shares per token unit: Token-2022's scaled UI amount (1 when the mint has none). The raw
    amount times this is what the holder owns in shares; the issuer may schedule a new value."""
    if len(data) <= 166 or data[165] != 1:                       # a plain SPL mint, or no extensions
        return 1.0
    i = 166
    while i + 4 <= len(data):
        typ, n = struct.unpack_from("<HH", data, i)
        if typ == SCALED_UI_AMOUNT and n >= 56:
            m, at, new = struct.unpack_from("<dqd", data, i + 4 + 32)
            return float(new if at and now >= at else m)
        if typ == 0 and n == 0:
            break
        i += 4 + n
    return 1.0


def multiplier(url: str, mint: str, now: float | None = None) -> float:
    """The mint is read every ten minutes; the multiplier is worked out at each use, because the mint already carries
    the next value and the moment it starts."""
    now = now or time.time()
    hit = _mints.get(mint)
    if hit is None or now - hit[1] >= 600:
        hit = _mints[mint] = (account_data(url, mint) or b"", now)
    return multiplier_from_mint(hit[0], now) if hit[0] else 1.0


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


def terms_digest(loan_program: str, t: dict[str, Any]) -> bytes:
    """What Lombard's risk signer signs: the SHA-256 of the terms."""
    return hashlib.sha256(terms_message(loan_program, t)).digest()


def ed25519_ix_data(signature: bytes, pubkey: bytes, message: bytes) -> bytes:
    """The Ed25519 program's instruction: one signature, everything inline."""
    head = bytes([1, 0]) + struct.pack("<7H", 16, 0xFFFF, 80, 0xFFFF, 112, len(message), 0xFFFF)
    return head + signature + pubkey + message


def borrow_instructions(d: dict[str, Any], t: dict[str, Any], signature: bytes, pubkey: bytes, receiver_token_account: str,
                        collateral_accounts: list[str]) -> list[dict[str, Any]]:
    """[Ed25519 check, Borrow] as {program, accounts [{pubkey, signer, writable}], data (base64)}."""
    prog, vprog = d["loan_program"], d["vault_program"]
    usd = next(iter(d["loan_tokens"]))
    usd_tp = d["loan_tokens"][usd].get("token_program", TOKEN)
    auth = find_program_address([b"authority"], prog)[0]
    acct = lambda p, s=False, w=False: {"pubkey": p, "signer": s, "writable": w}
    digest = terms_digest(prog, t)
    accounts = [acct(t["borrower"], True, True), acct(find_program_address([b"market"], prog)[0]), acct(t["offer"], w=True),
                acct(t["vault"], w=True), acct(find_program_address([b"loan", key(t["vault"])], prog)[0], w=True),
                acct(find_program_address([b"nonce", struct.pack("<Q", int(t["nonce"]))], prog)[0], w=True),
                acct(associated_token_address(auth, usd, usd_tp), w=True), acct(usd), acct(receiver_token_account, w=True),
                acct(usd_tp), acct(vprog), acct(find_program_address([b"config"], vprog)[0]), acct(auth),
                acct(INSTRUCTIONS_SYSVAR), acct(SYSTEM)] + [acct(a) for a in collateral_accounts]
    dec = int(d["loan_tokens"][usd].get("decimals", 6))
    return [{"program": ED25519_PROGRAM, "accounts": [], "data": base64.b64encode(ed25519_ix_data(signature, pubkey, digest)).decode()},
            {"program": prog, "accounts": accounts, "data": base64.b64encode(bytes([3]) + terms_bytes(t) + bytes([dec])).decode()}]


def only_ours(d: dict[str, Any], instructions: list[dict[str, Any]]) -> None:
    """A stored result becomes something a borrower signs: nothing but Lombard's own program, its signature's check and
    the opening of a token account may be in it, so that a changed result can't move anything else of theirs."""
    for ix in instructions:
        if ix.get("program") not in (d["loan_program"], ED25519_PROGRAM, ATA_PROGRAM):
            raise RuntimeError(f"not an instruction of Lombard's: {ix.get('program')}")


# ---------------------------------------------------------------------------- transactions

def _cu16(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def compile_message(payer: str, instructions: list[dict[str, Any]], blockhash: str) -> tuple[bytes, list[str]]:
    """A legacy Solana message: (bytes, signer addresses in order). Instructions as
    {program, accounts [{pubkey, signer, writable}], data (base64)}."""
    flags: dict[str, list[bool]] = {payer: [True, True]}
    for ix in instructions:
        for a in ix["accounts"]:
            f = flags.setdefault(a["pubkey"], [False, False])
            f[0] |= bool(a["signer"])
            f[1] |= bool(a["writable"])
        flags.setdefault(ix["program"], [False, False])
    order = [payer] + [k for k in flags if k != payer]
    groups = [[k for k in order if flags[k] == [s, w]] for s, w in ((True, True), (True, False), (False, True), (False, False))]
    groups[0] = [payer] + [k for k in groups[0] if k != payer]
    keys = [k for g in groups for k in g]
    index = {k: i for i, k in enumerate(keys)}
    out = bytes([len(groups[0]) + len(groups[1]), len(groups[1]), len(groups[3])])
    out += _cu16(len(keys)) + b"".join(key(k) for k in keys) + key(blockhash) + _cu16(len(instructions))
    for ix in instructions:
        data = base64.b64decode(ix["data"])
        out += bytes([index[ix["program"]]]) + _cu16(len(ix["accounts"])) + bytes(index[a["pubkey"]] for a in ix["accounts"])
        out += _cu16(len(data)) + data
    return out, groups[0] + groups[1]


def latest_blockhash(url: str) -> str:
    return str(_rpc(url, "getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"])


def unsigned_transaction(url: str, payer: str, instructions: list[dict[str, Any]]) -> dict[str, Any]:
    """What a wallet signs and sends: the message (base58 for wallets that take it, base64) with a
    fresh blockhash (valid about a minute)."""
    msg, signers = compile_message(payer, instructions, latest_blockhash(url))
    return {"message_base58": b58encode(msg), "message_base64": base64.b64encode(msg).decode(), "signers": signers,
            "size_bytes": len(msg) + 1 + 64 * len(signers), "max_bytes": 1232}


def send(url: str, seeds: dict[str, bytes], payer: str, instructions: list[dict[str, Any]]) -> str:
    """Sign with ``seeds`` (address -> Ed25519 seed) and send; returns the signature."""
    msg, signers = compile_message(payer, instructions, latest_blockhash(url))
    sigs = b"".join(sign(seeds[a], msg)[0] for a in signers)
    tx = _cu16(len(signers)) + sigs + msg
    return str(_rpc(url, "sendTransaction", [base64.b64encode(tx).decode(), {"encoding": "base64", "preflightCommitment": "confirmed"}]))


def address_of(seed: bytes) -> str:
    return b58encode(sign(seed, b"")[1])


def account_data(url: str, address: str) -> bytes | None:
    v = _rpc(url, "getAccountInfo", [address, {"encoding": "base64", "commitment": "confirmed"}])["value"]
    return base64.b64decode(v["data"][0]) if v else None


# ---------------------------------------------------------------------------- loans

LOAN_LEN = 32 * 3 + 8 + 8 + 8 + 2 + 6 + 8 + 4 + 32 * 4 + 1 + 1


def parse_loan(b: bytes) -> dict[str, Any]:
    vault, borrower, offer = (b58encode(b[i:i + 32]) for i in (0, 32, 64))
    debt, accrued, maturity, rate = struct.unpack_from("<QqqH", b, 96)
    call, liq, target = struct.unpack_from("<HHH", b, 122)
    (deadline,) = struct.unpack_from("<q", b, 128)
    (n,) = struct.unpack_from("<I", b, 136)
    mints = [b58encode(b[140 + 32 * i:172 + 32 * i]) for i in range(n)]
    o = 140 + 32 * n
    return {"vault": vault, "borrower": borrower, "offer": offer, "debt": debt, "accrued_at": accrued, "maturity": maturity,
            "rate_bps": rate, "levels": {"call_bps": call, "liquidation_bps": liq, "target_bps": target},
            "call_deadline": deadline, "collateral": mints, "open": bool(b[o])}


def debt_now(loan: dict[str, Any], now: float) -> int:
    dt = max(0, int(now) - loan["accrued_at"])
    return int(loan["debt"] + loan["debt"] * loan["rate_bps"] * dt // (10_000 * 365 * 24 * 3600))


def price_account(loan_program: str, mint: str) -> str:
    return find_program_address([b"price", key(mint)], loan_program)[0]


def parse_price(b: bytes) -> tuple[int, int, int]:
    """(price_e18, updated_at, max_slippage_bps)."""
    lo, hi = struct.unpack_from("<QQ", b, 32)
    (updated,) = struct.unpack_from("<q", b, 48)
    (slip,) = struct.unpack_from("<H", b, 56)
    return lo | (hi << 64), updated, slip


def repay_instruction(d: dict[str, Any], loan: dict[str, Any], payer: str, amount: int) -> dict[str, Any]:
    prog, vprog = d["loan_program"], d["vault_program"]
    usd = next(iter(d["loan_tokens"]))
    tp = d["loan_tokens"][usd].get("token_program", TOKEN)
    lender = b58encode((account_data(d["rpc"], loan["offer"]) or b"\0" * 32)[:32])
    acct = lambda p, s=False, w=False: {"pubkey": p, "signer": s, "writable": w}
    return {"program": prog, "data": base64.b64encode(bytes([4]) + struct.pack("<QB", amount, int(d["loan_tokens"][usd]["decimals"]))).decode(),
            "accounts": [acct(payer, True, True), acct(find_program_address([b"loan", key(loan["vault"])], prog)[0], w=True),
                         acct(loan["offer"]), acct(associated_token_address(lender, usd, tp), w=True),
                         acct(associated_token_address(payer, usd, tp), w=True), acct(usd), acct(tp), acct(loan["vault"], w=True),
                         acct(vprog), acct(find_program_address([b"config"], vprog)[0]),
                         acct(find_program_address([b"authority"], prog)[0]), acct(loan["borrower"], w=True)]}


# ---------------------------------------------------------------------------- withdrawals while open

def withdrawal_bytes(w: dict[str, Any]) -> bytes:
    return (key(w["program"]) + key(w["loan"]) + key(w["mint"])
            + struct.pack("<QHQq", int(w["amount"]), int(w["max_ltv_bps"]), int(w["nonce"]), int(w["deadline"])))


def withdrawal_digest(w: dict[str, Any]) -> bytes:
    return hashlib.sha256(withdrawal_bytes(w)).digest()


def withdraw_instructions(d: dict[str, Any], w: dict[str, Any], signature: bytes, pubkey: bytes, owner: str, vault: str,
                          source: str, dest: str, token_program: str, decimals: int,
                          valuation: list[tuple[str, str]]) -> list[dict[str, Any]]:
    prog, vprog = d["loan_program"], d["vault_program"]
    acct = lambda p, s=False, wr=False: {"pubkey": p, "signer": s, "writable": wr}
    accounts = [acct(owner, True, True), acct(find_program_address([b"market"], prog)[0]), acct(w["loan"]), acct(vault),
                acct(vprog), acct(find_program_address([b"config"], vprog)[0]), acct(find_program_address([b"authority"], prog)[0]),
                acct(find_program_address([b"nonce", struct.pack("<Q", int(w["nonce"]))], prog)[0], wr=True), acct(SYSTEM),
                acct(INSTRUCTIONS_SYSVAR), acct(source, wr=True), acct(w["mint"]), acct(dest, wr=True), acct(token_program)]
    for ta, px in valuation:
        accounts += [acct(ta), acct(px)]
    data = bytes([10]) + withdrawal_bytes(w) + bytes([decimals])
    # the owner's token account for that asset may not exist yet (everything sits in the vault):
    # create it if missing (idempotent; the owner pays the small rent and keeps the account)
    ata_ix: dict[str, Any] | None = {"program": ATA_PROGRAM, "data": base64.b64encode(bytes([1])).decode(),
              "accounts": [acct(owner, True, True), acct(dest, wr=True), acct(owner), acct(w["mint"]), acct(SYSTEM), acct(token_program)]}
    if dest != associated_token_address(owner, w["mint"], token_program):
        ata_ix = None                                            # a saved address's own account: it must exist already
    return ([ata_ix] if ata_ix else []) + [{"program": ED25519_PROGRAM, "accounts": [], "data": base64.b64encode(ed25519_ix_data(signature, pubkey, withdrawal_digest(w))).decode()},
            {"program": prog, "accounts": accounts, "data": base64.b64encode(data).decode()}]


# ---------------------------------------------------------------------------- offers and lender actions

OFFER_LEN = 32 + 32 + 8 + 2 + 4 + 4 + 2 + 1 + 1


def offers(d: dict[str, Any]) -> list[dict[str, Any]]:
    res = _rpc(d["rpc"], "getProgramAccounts", [d["loan_program"], {"encoding": "base64", "commitment": "confirmed",
                                                                     "filters": [{"dataSize": OFFER_LEN}]}])
    out = []
    for r in res:
        b = base64.b64decode(r["account"]["data"][0])
        lender, mint = b58encode(b[0:32]), b58encode(b[32:64])
        available, rate, term, cure, max_ltv = struct.unpack_from("<QHIIH", b, 64)
        info = d["loan_tokens"].get(mint) or {}
        dec = int(info.get("decimals", 6))
        out.append({"offer": r["pubkey"], "lender": lender, "loan_token": mint, "currency": info.get("symbol", "?"),
                    "available": available / 10**dec, "rate_bps": rate, "term_days": term // 86_400, "cure_hours": cure // 3600,
                    "max_ltv_bps": max_ltv, "open": bool(b[84]), "automatic": True, "all_assets": True})
    return out


def lender_instructions(d: dict[str, Any], action: str, lender: str, p: dict[str, Any]) -> list[dict[str, Any]]:
    prog = d["loan_program"]
    usd = next(iter(d["loan_tokens"]))
    tp = d["loan_tokens"][usd].get("token_program", TOKEN)
    dec = int(d["loan_tokens"][usd]["decimals"])
    auth = find_program_address([b"authority"], prog)[0]
    escrow = associated_token_address(auth, usd, tp)
    acct = lambda p_, s=False, w=False: {"pubkey": p_, "signer": s, "writable": w}
    mine = associated_token_address(lender, usd, tp)
    if action == "post_offer":
        offer_id = int(p["offer_id"])
        offer = find_program_address([b"offer", key(lender), struct.pack("<Q", offer_id)], prog)[0]
        data = bytes([1]) + struct.pack("<QQHIIHB", offer_id, round(float(p["amount"]) * 10**dec), int(p["rate_bps"]),
                                        int(p["term_days"]) * 86_400, int(p.get("cure_hours") or 24) * 3600,
                                        int(p.get("max_ltv_bps") or 0), dec)
        return [{"program": prog, "data": base64.b64encode(data).decode(),
                 "accounts": [acct(lender, True, True), acct(offer, w=True), acct(mine, w=True), acct(escrow, w=True), acct(usd),
                              acct(tp), acct(SYSTEM)]}]
    if action == "withdraw_offer":
        data = bytes([2]) + struct.pack("<QB", round(float(p["amount"]) * 10**dec), dec)
        return [{"program": prog, "data": base64.b64encode(data).decode(),
                 "accounts": [acct(lender, True), acct(str(p["offer"]), w=True), acct(escrow, w=True), acct(mine, w=True), acct(usd),
                              acct(tp), acct(auth)]}]
    raise ValueError(f"unknown Solana lender action {action}")


def next_offer_id(d: dict[str, Any], lender: str, limit: int = 64) -> int:
    for i in range(limit):
        if account_data(d["rpc"], find_program_address([b"offer", key(lender), struct.pack("<Q", i)], d["loan_program"])[0]) is None:
            return i
    raise ValueError("too many offers for this lender")


def move_instructions(owner: str, vault: str, mint: str, amount_raw: int, decimals: int, token_program: str,
                      source: str) -> list[dict[str, Any]]:
    """Move tokens from the owner's wallet into their vault: create the vault's token account if
    missing (idempotent; the owner pays the small rent), then a checked transfer."""
    acct = lambda p, s=False, w=False: {"pubkey": p, "signer": s, "writable": w}
    dest = associated_token_address(vault, mint, token_program)
    return [{"program": ATA_PROGRAM, "data": base64.b64encode(bytes([1])).decode(),
             "accounts": [acct(owner, True, True), acct(dest, w=True), acct(vault), acct(mint), acct(SYSTEM), acct(token_program)]},
            {"program": token_program, "data": base64.b64encode(bytes([12]) + struct.pack("<QB", int(amount_raw), int(decimals))).decode(),
             "accounts": [acct(source, w=True), acct(mint), acct(dest, w=True), acct(owner, True)]}]
