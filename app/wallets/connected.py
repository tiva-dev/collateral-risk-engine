"""Wallets the user already has. Their money stays where it is until the tap: they approve ConnectedWallets for the tokens
they want to spend, and sign once with the most per day.

An address may be registered by more than one partner. The chain keeps one connection per address, and it counts here only
for the wallet record that asked for that very signature (its number is the one the chain has). So a partner can't spend
through what the user signed for another, and the last signature is the one that counts."""
from __future__ import annotations

import json
import re
import secrets
import time
from typing import Any

from app.platform.audit import append_audit
from app.platform.db import current_connection
from app.wallets import chain
from app.wallets.gateway import GatewayError

CONNECT_TTL = 600                    # seconds an unsigned connection stays open
MOST_CONNECTS = 10                   # sent for one address in a day, by all partners together: each costs Tiva gas
CONNECT_GAS = 400_000                # most that a connection may take: a smart account checks its own signature, at Tiva's cost
MOST_LIMIT = 10**12                  # dollars a day


class ConnectedMixin:
    """Part of ``Wallets``."""

    def _is_connected(self, w: dict[str, Any]) -> bool:
        return bool(w["kind"] == "connected")

    def _contract(self, w: dict[str, Any], network: str) -> str:
        """What Tiva calls to take a payment."""
        return str(self._network(network).get("connected") or "") if self._is_connected(w) else str(w["address"])     # type: ignore[attr-defined]

    def _debited(self, w: dict[str, Any], did: bytes) -> bytes:
        return chain.connected_debited_calldata(w["address"], did) if self._is_connected(w) else chain.debited_calldata(did)

    def _signed_here(self, w: dict[str, Any]) -> dict[str, set[int]]:
        """Per network: the numbers of the connections this very record asked for and hasn't switched off."""
        out: dict[str, set[int]] = {}
        off: set[tuple[str, int]] = set()
        for r in current_connection().fetchall("SELECT reference FROM wallet_transactions WHERE wallet_id=%s AND type='create' AND "
                                               "(reference LIKE %s OR reference LIKE %s)", (w["wallet_id"], "connect:%", "disconnect:%")):
            what, network, nonce = r["reference"].split(":")
            if what == "connect":
                out.setdefault(network, set()).add(int(nonce))
            else:
                off.add((network, int(nonce)))
        return {n: {x for x in xs if (n, x) not in off} for n, xs in out.items()}

    def _room(self, w: dict[str, Any], network: str, at: int, signed: dict[str, set[int]]) -> tuple[int, dict[str, Any]]:
        """(what the daily limit still allows, in USDC units, the connection). -1: not connected for this record. Reads
        only the chain."""
        if not self._network(network).get("connected"):                                       # type: ignore[attr-defined]
            return -1, {"connected": False}
        limit, spent, day, nonce = self.gw.connection(network, w["address"], at)              # type: ignore[attr-defined]
        if day != int(time.time()) // 86_400:
            spent = 0
        mine = limit > 0 and nonce in signed.get(network, set())
        return max(0, limit - spent) if mine else -1, {"connected": mine, "daily_limit": limit if mine else 0, "spent_today": spent if mine else 0,
                                                       "nonce": nonce}

    # ------------------------------------------------------------ connecting

    def connect(self, wallet_id: str, tenant_id: str, network: str, daily_limit: str) -> dict[str, Any]:
        """Step one: what the user signs, and the approvals they send from their own wallet."""
        from app.wallets.service import WalletError, _units
        d, w = self._network(network), self._row(wallet_id, tenant_id)                        # type: ignore[attr-defined]
        if not self._is_connected(w):
            raise WalletError(422, "not_connected_kind", "only a wallet of kind connected is connected")
        if not d.get("connected"):
            raise WalletError(422, "bad_network", "connected wallets are not available on this network yet")
        limit = _units(daily_limit, int(d["usdc_decimals"]))
        if limit > MOST_LIMIT * 10 ** int(d["usdc_decimals"]):
            raise WalletError(422, "bad_amount", "the daily limit is too high")
        nonce, deadline = (int(time.time() * 1000) << 10) + secrets.randbits(10), int(time.time()) + CONNECT_TTL
        tx = self._record(w, "create", "awaiting_signature", f"connect:{network}:{nonce}", network, d["usdc"], 0, d["connected"],     # type: ignore[attr-defined]
                          {"limit": str(limit), "nonce": str(nonce), "deadline": deadline})
        return {"tx_id": tx, "status": "awaiting_signature", "expires_at": deadline, "signer": w["address"],
                "typed_data": chain.connect_typed_data(int(d["chain_id"]), d["connected"], w["address"], limit, nonce, deadline),
                "approvals": [{"symbol": t["symbol"], "to": t["token"], "data": "0x" + chain.approve_calldata(d["connected"], chain.EVERYTHING).hex()}
                              for t in d["tokens"] if t["token"] != chain.NATIVE]}

    def sign_connection(self, tx_id: str, tenant_id: str, signature: str) -> dict[str, Any]:
        """Step two: Tiva sends the signature to the network, and pays for it."""
        from app.wallets.service import WalletError, _now
        c = current_connection()
        q = "SELECT * FROM wallet_transactions WHERE tx_id=%s AND tenant_id=%s AND type='create' AND reference LIKE %s"
        r = c.fetchone(q, (tx_id, tenant_id, "connect:%"))
        if r is None:
            raise WalletError(404, "not_found", "no such connection")
        w = self._row(r["wallet_id"], tenant_id, lock=True)                                   # type: ignore[attr-defined]
        r = c.fetchone(q, (tx_id, tenant_id, "connect:%"))
        assert r is not None
        if r["status"] != "awaiting_signature":
            return self.tx_view(r)                                                            # type: ignore[attr-defined, no-any-return]
        x = json.loads(r["details"])
        if int(x["deadline"]) < time.time() + 30:
            raise WalletError(409, "expired", "the connection expired; make a new one")
        if int(x["nonce"]) not in self._signed_here(w).get(r["network"], set()):
            raise WalletError(409, "switched_off", "this wallet was disconnected after that; make a new connection")
        day = f"connects:{w['address'].lower()}:{int(time.time()) // 86_400}"                 # in a table that is no partner's: they can't see each other's
        sent = c.fetchone("SELECT block FROM wallet_scan WHERE network=%s", (day,))
        if sent and int(sent["block"]) >= MOST_CONNECTS:
            raise WalletError(429, "too_many_connections", "this wallet was connected too often today; try again tomorrow")
        if not re.fullmatch(r"0x([0-9a-fA-F]{2}){65,2048}", signature):
            raise WalletError(422, "bad_signature", "signature must be 0x-prefixed hex")
        data = chain.connect_calldata(w["address"], int(x["limit"]), int(x["nonce"]), int(x["deadline"]), bytes.fromhex(signature[2:]))
        try:
            s = self._sign(r["network"], r["counterparty"], data, most=CONNECT_GAS)                             # type: ignore[attr-defined]
        except GatewayError as exc:                          # the contract checks it, smart accounts' signatures included
            raise WalletError(422, "refused", f"the network refused it: {exc}") from exc
        # counted only when the account's own signature was good: nobody can use up another's connections
        c.execute("INSERT INTO wallet_scan (network, block) VALUES (%s,1) ON CONFLICT (network) DO UPDATE SET block=wallet_scan.block+1", (day,))
        c.execute("UPDATE wallet_transactions SET status='submitted', sender=%s, nonce=%s, raw_tx=%s, tx_hash=%s, details=%s, updated_at=%s "
                  "WHERE tx_id=%s", (s[0], s[1].nonce, s[1].raw, s[1].tx_hash, json.dumps({**x, "sent": s[2]}, sort_keys=True), _now(), tx_id))
        self._send(r["network"], s)                                                           # type: ignore[attr-defined]
        append_audit("wallet_connected", {"wallet_id": w["wallet_id"], "tx_id": tx_id, "network": r["network"], "daily_limit": x["limit"]}, tenant_id=tenant_id)
        return self.tx_view(c.fetchone(q, (tx_id, tenant_id, "connect:%")))                   # type: ignore[attr-defined, no-any-return]

    def disconnect(self, wallet_id: str, tenant_id: str) -> dict[str, Any]:
        """Tiva stops at once, on every network, without the user's gas. What the chain has is the user's own to end: the
        wallet's view gives them the transaction for it."""
        from app.wallets.service import WalletError
        w = self._row(wallet_id, tenant_id, lock=True)                                        # type: ignore[attr-defined]
        if not self._is_connected(w):
            raise WalletError(422, "not_connected_kind", "only a wallet of kind connected is disconnected")
        n = 0
        for network, nonces in self._signed_here(w).items():
            for nonce in nonces:
                self._record(w, "create", "confirmed", f"disconnect:{network}:{nonce}", network)                     # type: ignore[attr-defined]
                n += 1
        append_audit("wallet_disconnected", {"wallet_id": wallet_id, "connections": n}, tenant_id=tenant_id)
        return {**self.view(w), "disconnected": n}                                            # type: ignore[attr-defined]
