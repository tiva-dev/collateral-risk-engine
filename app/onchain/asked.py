"""A borrower's request, signed by the vault owner's wallet.

Anyone can ask Lombard to price a vault or a withdrawal: everything is read from the chain, and the answer only works
for the owner. But an answer that anyone can put to use against the owner (tighter levels before a withdrawal) goes only
to a request the owner signed, and signed requests don't wait behind strangers' ones.
"""
from __future__ import annotations

import time
from typing import Any

from app.onchain import evm, rpc

MAX_SKEW = 600                     # seconds a signed request stays good
MAX_WAIT = 3_600                   # and how much longer once it waits in Lombard's own queue


def message(kind: str, network: str, body: dict[str, Any], issued_at: int) -> str:
    what = (f"Withdraw: {body['amount']} of {str(body['asset']).lower()} from loan {int(body['loan_id'])}" if kind == "withdrawal" else
            f"Borrow: {body['amount']} from offer {int(body.get('offer_id') or 0)} against {', '.join(str(a).lower() for a in body['assets'])}")
    return f"Lombard Markets request\nNetwork: {network}\n{what}\nIssued at: {int(issued_at)}"


def by_owner(d: dict[str, Any], network: str, kind: str, body: dict[str, Any], owner: str, reader: Any = None,
             queued: bool = False, now: float | None = None) -> bool:
    """Did ``owner`` (a wallet, or a smart account through EIP-1271) sign this request?"""
    sig, at = str(body.get("signature") or ""), body.get("issued_at")
    if not sig or at is None:
        return False
    age = (now or time.time()) - int(at)
    if age < -MAX_SKEW or age > MAX_SKEW + (MAX_WAIT if queued else 0):
        return False
    digest = evm.personal_digest(message(kind, network, body, int(at)))
    try:
        raw = bytes.fromhex(sig.removeprefix("0x"))
    except ValueError:
        return False
    try:
        if len(raw) == 65 and evm.recover(digest, raw).lower() == owner.lower():
            return True
    except ValueError:
        pass
    r = reader or rpc
    try:
        out = r.call(d["rpc"], owner, r.selector("isValidSignature(bytes32,bytes)")
                     + evm.encode((digest, "bytes32"), (64, "uint256"), (len(raw), "uint256")) + raw + b"\0" * (-len(raw) % 32))
    except (RuntimeError, OSError):
        return False
    return bool(out[:4] == bytes.fromhex("1626ba7e"))
