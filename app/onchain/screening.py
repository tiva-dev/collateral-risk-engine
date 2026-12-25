"""Sanctions screening chosen by each lender (an institution's wallet or its liquidity vault).

A lender turns screening on or off by signing a message with its wallet (for a liquidity vault, the
vault owner's wallet). When it is on, Lombard checks the borrower against the Chainalysis sanctions
oracle on Ethereum before it signs terms for that lender's offers. If the check cannot be made
(the oracle cannot be reached, or the borrower is a Solana address, for which no on-chain list is
available), Lombard does not sign: screening that is on never silently passes.

Chainalysis does not guarantee how quickly the oracle reflects new designations; institutions with
their own screening obligations should treat this as one control, not their whole programme.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from app.onchain import evm, rpc

ORACLE = "0x40C57923924B5c5c5455c48D93317139ADDaC8fb"          # Chainalysis sanctions oracle (Ethereum)
ETHEREUM_RPC = "https://ethereum-rpc.publicnode.com"
MAX_SKEW = 600                                                   # seconds a signed settings message stays valid

M25_SQL = """
CREATE TABLE IF NOT EXISTS markets_lender_settings (
  tenant_id TEXT NOT NULL,
  network TEXT NOT NULL,
  lender TEXT NOT NULL,
  sanctions_screening BOOLEAN NOT NULL,
  signed_by TEXT NOT NULL,
  message TEXT NOT NULL,
  signature TEXT NOT NULL,
  updated_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, network, lender)
);
"""

M25_RLS = """
ALTER TABLE markets_lender_settings ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON markets_lender_settings;
CREATE POLICY tenant_isolation ON markets_lender_settings USING (
  current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK (
  current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true));
"""


class ScreeningError(Exception):
    pass


def settings_message(network: str, lender: str, screening: bool, issued_at: int) -> str:
    return ("Lombard Markets lender settings\n"
            f"Network: {network}\nLender: {lender.lower()}\n"
            f"Sanctions screening: {'on' if screening else 'off'}\nIssued at: {int(issued_at)}")


def verify(network: str, lender: str, screening: bool, issued_at: int, signature: str,
           owner_of: Any = None, now: float | None = None) -> str:
    """The signer, if it may change this lender's settings: the lender itself, or the owner of the
    lender contract (a liquidity vault). ``owner_of(address) -> address | None`` reads ``owner()``."""
    if abs((now or time.time()) - int(issued_at)) > MAX_SKEW:
        raise ScreeningError("the signed message is too old or from the future; sign again")
    msg = settings_message(network, lender, screening, issued_at)
    try:
        signer = evm.recover(evm.personal_digest(msg), bytes.fromhex(signature.removeprefix("0x")))
    except ValueError as exc:
        raise ScreeningError(f"bad signature: {exc}") from exc
    if signer.lower() == lender.lower():
        return signer
    owner = owner_of(lender) if owner_of else None
    if owner and owner.lower() == signer.lower():
        return signer
    raise ScreeningError("signed by neither the lender nor the owner of the lender's vault")


def save(conn: Any, tenant: str, network: str, lender: str, screening: bool, signer: str, message: str, signature: str) -> None:
    def issued(m: str) -> int:
        return int(m.rsplit("Issued at: ", 1)[1])
    conn.advisory_lock(f"lender-settings:{network}:{lender.lower()}")
    old = conn.fetchone("SELECT message FROM markets_lender_settings WHERE network=%s AND lender=%s", (network, lender.lower()))
    if old and issued(message) <= issued(old["message"]):
        raise ScreeningError("a later settings message was already applied; sign a new one")      # an old one sent again
    conn.execute(
        "INSERT INTO markets_lender_settings (tenant_id, network, lender, sanctions_screening, signed_by, message, signature, updated_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (tenant_id, network, lender) DO UPDATE SET "
        "sanctions_screening=excluded.sanctions_screening, signed_by=excluded.signed_by, message=excluded.message, "
        "signature=excluded.signature, updated_at=excluded.updated_at",
        (tenant, network, lender.lower(), bool(screening), signer, message, signature, datetime.now(UTC).isoformat()))


def load(conn: Any, network: str, lender: str) -> dict[str, Any]:
    row = conn.fetchone("SELECT sanctions_screening, signed_by, updated_at FROM markets_lender_settings "
                        "WHERE network=%s AND lender=%s", (network, lender.lower()))
    if not row:
        return {"sanctions_screening": False, "set": False}
    return {"sanctions_screening": bool(row["sanctions_screening"]), "signed_by": row["signed_by"],
            "updated_at": str(row["updated_at"]), "set": True}


def is_sanctioned(address: str, reader: Any = None) -> bool:
    r = reader or rpc
    out = r.call(ETHEREUM_RPC, ORACLE, r.selector("isSanctioned(address)") + evm.encode((address, "address")))
    if len(out) < 32:
        raise ScreeningError("the sanctions oracle returned nothing")
    return int.from_bytes(out[:32], "big") != 0


def check(borrower: str, required: bool, reader: Any = None) -> str | None:
    """None when the borrower may proceed; otherwise the reason Lombard will not sign."""
    if not required:
        return None
    if not (borrower.startswith("0x") and len(borrower) == 42):
        return ("this lender screens borrowers against sanctions lists, and no on-chain list covers "
                "Solana addresses yet; Lombard does not sign terms for this offer")
    try:
        hit = is_sanctioned(borrower, reader)
    except (ScreeningError, OSError, RuntimeError, ValueError) as exc:
        return f"this lender screens borrowers against sanctions lists and the check could not be made ({type(exc).__name__}); try again"
    return "this lender does not lend to this address (sanctions screening)" if hit else None
