"""The wallet service: records, debits, transfers out, deposits and sweeps.

Two rules hold everywhere. Money that is promised is never promised twice: every decision about a wallet is
made under that wallet's lock, against its balance less what pending debits and
transfers already claim. And a transaction is saved before it is sent (``after_commit``): a crash in between is
repaired by ``reconcile``, never by paying again, because the contract takes each payment's id once.
Locks are always taken in one order, the wallet's and then the network operator's, and one transaction of the
database never covers more than one wallet, so the worker and the payments can't block each other for long.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, InvalidOperation
from typing import Any

from app.onchain import evm
from app.platform import webhooks
from app.platform.audit import append_audit
from app.platform.db import current_connection
from app.wallets import chain, spendable
from app.wallets.gateway import Gateway, GatewayError, Signed

logger = logging.getLogger("cri.wallets")

REF = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")
TRANSFER_TTL = 600                   # seconds an unsigned transfer stays open
SCAN_BLOCKS = 500                    # in one question; fewer after one the provider refused
SCAN_ROUNDS = 8                      # questions in one pass on one network
STUCK_AFTER = 300                    # seconds: then the first transaction in line is sent at a higher price
GONE_AFTER = 600                     # seconds before a transaction nobody can find counts as failed
EMPTY_AFTER = 600                    # seconds before a child with nothing in it is off the sweep list


class WalletError(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status, self.code, self.message = status, code, message or code


def _age(at: Any) -> float:
    t = datetime.fromisoformat(at) if isinstance(at, str) else at
    return (datetime.now(UTC) - (t if t.tzinfo else t.replace(tzinfo=UTC))).total_seconds()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _address(a: str, what: str) -> str:
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", a or "") or int(a, 16) == 0:
        raise WalletError(422, "bad_address", f"{what} must be an EVM address")
    return evm.checksum(a)


EXACT = Context(prec=100)            # Decimal rounds to 28 digits by itself: less than an 18-decimal balance can have


def _units(amount: str, decimals: int) -> int:
    try:
        d = Decimal(amount)
    except InvalidOperation:
        raise WalletError(422, "bad_amount", "amount must be a decimal number") from None
    if not d.is_finite() or d <= 0 or d > Decimal(10) ** 30:
        raise WalletError(422, "bad_amount", "amount must be positive")
    raw = d.scaleb(decimals, EXACT)
    if raw != raw.to_integral_value():
        raise WalletError(422, "bad_amount", f"at most {decimals} decimal places")
    return int(raw)


def _text(raw: int, decimals: int) -> str:
    return f"{Decimal(raw).scaleb(-decimals, EXACT):f}"


def _hashes(r: dict[str, Any]) -> list[str]:
    """Every hash this transaction was sent under, the last first."""
    x = json.loads(r["details"]) if isinstance(r["details"], str) else r["details"]
    return list(reversed((x.get("sent") or {}).get("hashes") or [r["tx_hash"]]))


class Wallets:
    def __init__(self, gateway: Gateway | None = None) -> None:
        self.gw = gateway or Gateway()
        self._range: dict[str, int] = {}                    # blocks this network's provider answers for at once,
        self._refused: dict[str, tuple[int, float]] = {}    # and the size it last refused, and when

    # ------------------------------------------------------------ records

    def _hub(self) -> str:
        hubs = {d["hub"] for d in self.gw.networks().values()}
        if len(hubs) != 1:
            raise WalletError(503, "not_deployed", "the wallet contracts are not deployed yet")
        return str(hubs.pop())

    def _network(self, network: str) -> dict[str, Any]:
        d = self.gw.networks().get(network)
        if d is None:
            raise WalletError(422, "bad_network", f"networks: {', '.join(self.gw.networks())}")
        return d

    def _row(self, wallet_id: str, tenant_id: str | None, lock: bool = False) -> dict[str, Any]:
        """``tenant_id`` None: Tiva's own view, across partners."""
        c = current_connection()
        if lock:
            c.advisory_lock(f"wallet:{wallet_id}")
        q, p = "SELECT * FROM wallet_accounts WHERE wallet_id=%s", [wallet_id]
        if tenant_id is not None:
            q, p = q + " AND tenant_id=%s", [wallet_id, tenant_id]
        row = c.fetchone(q, p)
        if row is None:
            raise WalletError(404, "not_found", "no such wallet")
        return row

    def create(self, tenant_id: str, kind: str, ref: str, owner: str | None = None, parent_id: str | None = None,
               auto_sweep: bool = True, spend_order: list[str] | None = None) -> dict[str, Any]:
        """The address exists at once, on every network, and can receive money. The contract is deployed on a
        network the first time money has to move there."""
        if not REF.match(ref):
            raise WalletError(422, "bad_ref", "ref: 1 to 100 letters, digits, and . _ : -")
        c, parent = current_connection(), None
        if kind == "child":
            if not parent_id or owner:
                raise WalletError(422, "bad_child", "a child takes parent_id and has its parent's owner")
            parent = self._row(parent_id, tenant_id)
            if parent["kind"] not in ("user", "treasury", "master"):
                raise WalletError(422, "bad_parent", "the parent must be a user, treasury or master wallet")
            owner = parent["owner"]
            address = chain.child_address(self._hub(), parent["address"], chain.onchain_ref(tenant_id, ref), auto_sweep)
        elif kind in ("user", "treasury", "master"):
            if parent_id:
                raise WalletError(422, "bad_parent", "only a child has a parent")
            owner, auto_sweep = _address(owner or "", "owner"), False
            address = chain.wallet_address(self._hub(), owner, chain.onchain_ref(tenant_id, ref))
        else:
            raise WalletError(422, "bad_kind", "kind: user, treasury or child")
        c.advisory_lock(f"wallet-ref:{tenant_id}:{ref}")
        if c.fetchone("SELECT 1 FROM wallet_accounts WHERE tenant_id=%s AND ref=%s", (tenant_id, ref)):
            raise WalletError(409, "ref_taken", "this ref already has a wallet")
        wallet_id = "wal_" + uuid.uuid4().hex[:20]
        c.execute("INSERT INTO wallet_accounts (wallet_id, tenant_id, kind, ref, owner, parent_id, auto_sweep, address, "
                  "spend_order, transfers_allowed, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)",
                  (wallet_id, tenant_id, kind, ref, owner, parent_id, int(auto_sweep), address,
                   json.dumps([s.upper() for s in spend_order or []]), _now()))
        append_audit("wallet_created", {"wallet_id": wallet_id, "kind": kind, "address": address, "owner": owner},
                     tenant_id=tenant_id)
        return self.view(self._row(wallet_id, tenant_id))

    def view(self, w: dict[str, Any]) -> dict[str, Any]:
        return {"wallet_id": w["wallet_id"], "kind": w["kind"], "ref": w["ref"], "address": w["address"], "owner": w["owner"],
                "parent_id": w["parent_id"], "auto_sweep": bool(w["auto_sweep"]), "networks": list(self.gw.networks()),
                "spend_order": json.loads(w["spend_order"]), "transfers_allowed": bool(w["transfers_allowed"]),
                "created_at": str(w["created_at"])}

    def listing(self, tenant_id: str, kind: str | None = None, parent_id: str | None = None, limit: int = 50,
             after: str | None = None) -> dict[str, Any]:
        q, p = "SELECT * FROM wallet_accounts WHERE tenant_id=%s", [tenant_id]
        for col, v in (("kind", kind), ("parent_id", parent_id)):
            if v:
                q, p = q + f" AND {col}=%s", [*p, v]
        if after:
            q, p = q + " AND wallet_id>%s", [*p, after]
        rows = current_connection().fetchall(q + " ORDER BY wallet_id LIMIT %s", [*p, limit + 1])
        return {"wallets": [self.view(r) for r in rows[:limit]], "next": rows[limit - 1]["wallet_id"] if len(rows) > limit else None}

    # ------------------------------------------------------------ balances

    def _promised(self, w: dict[str, Any], network: str, landed: set[str] | None = None) -> dict[str, int]:
        """Per token: what is claimed already. ``landed``: transactions whose money has left the balance already."""
        out: dict[str, int] = {}

        def claim(token: str, amount: int) -> None:
            out[token.lower()] = min(chain.EVERYTHING, out.get(token.lower(), 0) + amount)

        for r in current_connection().fetchall(
                "SELECT tx_id, type, token, amount, details FROM wallet_transactions WHERE wallet_id=%s AND network=%s AND "
                "status='submitted' AND type<>'create'", (w["wallet_id"], network)):
            if landed and r["tx_id"] in landed:
                continue
            for token, amount in (json.loads(r["details"]).get("claims") or {r["token"]: r["amount"]}).items():
                claim(token, int(amount))
        return out

    def _assets(self, w: dict[str, Any], network: str, promised: dict[str, int]) -> list[tuple[dict[str, Any], int, int, spendable.Asset | None]]:
        """(token, balance, free, asset): the asset is None when it can't be spent now. Reads only the chain."""
        d = self._network(network)
        out = []
        for t in d["tokens"]:
            have = self.gw.balance(network, t["token"], w["address"])
            free = max(0, have - promised.get(t["token"].lower(), 0))
            if not have:
                continue
            units = float(Decimal(free).scaleb(-int(t["decimals"]), EXACT))
            if t["token"].lower() == d["usdc"].lower():
                a: spendable.Asset | None = spendable.Asset(network, t["symbol"], t["token"], units, 1.0, is_usdc=True)
            else:
                a = self.gw.market(network, t, units)
            out.append((t, have, free, a))
        return out

    def _everywhere(self, f: Any) -> dict[str, Any]:
        """``f(network)`` on every network side by side: its answer, or the exception if it couldn't be read."""
        def one(n: str) -> Any:
            try:
                return f(n)
            except Exception as exc:  # noqa: BLE001 - this network's trouble, not the others'
                return exc
        names = list(self.gw.networks())
        with ThreadPoolExecutor(max_workers=max(1, min(16, len(names)))) as pool:
            return dict(zip(names, pool.map(one, names), strict=True))

    def balances(self, wallet_id: str, tenant_id: str | None) -> dict[str, Any]:
        w = self._row(wallet_id, tenant_id)
        rows, total, value, unread = [], 0.0, 0.0, []
        promised = {n: self._promised(w, n) for n in self.gw.networks()}
        for n, assets in self._everywhere(lambda n: self._assets(w, n, promised[n])).items():
            if isinstance(assets, Exception):
                unread.append(n)                            # said, not hidden: the total is without this network
                continue
            for t, have, free, a in assets:
                s = spendable.spendable(a) if a else 0.0
                total += s
                value += float(Decimal(have).scaleb(-int(t["decimals"]), EXACT)) * a.price if a else 0.0
                rows.append({"network": n, "symbol": t["symbol"], "token": t["token"], "amount": _text(have, int(t["decimals"])),
                             "available": _text(free, int(t["decimals"])), "price_usd": a.price if a else None,
                             "spendable_usd": round(s, 2)})
        return {**self.view(w), "balances": rows, "value_usd": round(value, 2), "spendable_usd": round(total, 2),
                "networks_not_read": unread}

    # ------------------------------------------------------------ sending

    def _record(self, w: dict[str, Any], typ: str, status: str, reference: str, network: str = "", token: str = "",
                amount: int = 0, counterparty: str = "", details: dict[str, Any] | None = None, reason: str = "",
                tx_hash: str = "", sent: tuple[str, Signed, dict[str, Any]] | None = None) -> str:
        """``sent``: what ``_sign`` gave. A submitted row always has its number and its signed transaction."""
        tx_id = "wtx_" + uuid.uuid4().hex[:20]
        now = _now()
        sender, nonce, raw = "", None, ""
        if sent:
            sender, nonce, raw, tx_hash = sent[0], sent[1].nonce, sent[1].raw, sent[1].tx_hash
            details = {**(details or {}), "sent": sent[2]}
        current_connection().execute(
            "INSERT INTO wallet_transactions (tx_id, tenant_id, wallet_id, type, status, reference, network, token, amount, "
            "counterparty, details, reason, sender, nonce, raw_tx, tx_hash, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (tx_id, w["tenant_id"], w["wallet_id"], typ, status, reference, network, token, str(amount), counterparty,
             json.dumps(details or {}, sort_keys=True), reason, sender, nonce, raw, tx_hash, now, now))
        return tx_id

    def _sign(self, network: str, to: str, data: bytes) -> tuple[str, Signed, dict[str, Any]]:
        """Sign a transaction with the operator's next number on this network, which is kept in a table of its own: the
        rows of other partners' transactions are not visible here. Nothing is recorded or sent yet."""
        c = current_connection()
        c.advisory_lock(f"wallet-operator:{network}")
        sender = self.gw.operator()
        row = c.fetchone("SELECT next FROM wallet_numbers WHERE network=%s AND sender=%s", (network, sender))
        s = self.gw.prepare(network, to, data, int(row["next"]) if row else 0)
        c.execute("INSERT INTO wallet_numbers (network, sender, next) VALUES (%s,%s,%s) "
                  "ON CONFLICT (network, sender) DO UPDATE SET next=excluded.next", (network, sender, s.nonce + 1))
        return sender, s, {"to": to, "data": data.hex(), "gas": s.gas, "price": s.price, "hashes": [s.tx_hash]}

    def _send(self, network: str, sent: tuple[str, Signed, dict[str, Any]]) -> None:
        current_connection().after_commit(lambda: self._broadcast(network, sent[1].raw))

    def _broadcast(self, network: str, raw: str) -> None:
        try:
            self.gw.broadcast(network, raw)
        except Exception as exc:  # noqa: BLE001 - it may have arrived: reconcile sends it again or settles it
            logger.warning("a wallet transaction on %s was not confirmed as sent: %s", network, str(exc)[:200])

    def _ensure_deployed(self, w: dict[str, Any], network: str) -> None:
        """Returns only if the wallet is there. If not, it is ordered and this raises ``wallet_deploying``: a call to an
        address with no contract succeeds and does nothing, so a payment must never be sent before the wallet exists.
        Wallets are set up as soon as a deposit is seen, so this is rare at the moment of a payment."""
        if self.gw.deployed(network, w["address"]):
            return
        c = current_connection()
        ref = f"create:{network}"
        old = c.fetchone("SELECT tx_id, status FROM wallet_transactions WHERE wallet_id=%s AND type='create' AND reference=%s",
                         (w["wallet_id"], ref))
        wait = WalletError(409, "wallet_deploying", "the wallet is being set up on this network; try again in a few seconds")
        if old and old["status"] == "submitted":
            raise wait
        if old:
            c.execute("DELETE FROM wallet_transactions WHERE tx_id=%s", (old["tx_id"],))
        onref = chain.onchain_ref(w["tenant_id"], w["ref"])
        if w["parent_id"]:
            parent = self._row(w["parent_id"], w["tenant_id"])
            self._ensure_deployed(parent, network)
            data = chain.create_child_calldata(parent["address"], onref, bool(w["auto_sweep"]))
        else:
            data = chain.create_calldata(w["owner"], onref)
        sent = self._sign(network, self._network(network)["hub"], data)      # if this fails, nothing is left behind
        self._record(w, "create", "submitted", ref, network, sent=sent)
        self._send(network, sent)
        raise wait

    # ------------------------------------------------------------ debits (Tiva)

    def debit(self, wallet_id: str, amount: str, reference: str, to: str | None = None) -> dict[str, Any]:
        """Tiva takes ``amount`` dollars from any partner's wallet, now. ``to``: the Master wallet, or a wallet
        Tiva has listed on the hub. The same reference is the same payment, however often it is sent."""
        if not REF.match(reference):
            raise WalletError(422, "bad_reference", "reference: 1 to 100 letters, digits, and . _ : -")
        cents = _units(amount, 6)
        w = self._row(wallet_id, None, lock=True)
        c = current_connection()
        old = c.fetchone("SELECT * FROM wallet_transactions WHERE wallet_id=%s AND type='debit' AND reference=%s",
                         (wallet_id, reference))
        if old:
            if int(old["amount"]) != cents or (to and old["counterparty"] and old["counterparty"].lower() != to.lower()):
                raise WalletError(409, "reference_reused", "this reference was used for a different amount or destination")
            return self.tx_view(old)
        if to:
            _address(to, "to")
        did = chain.debit_id(wallet_id, reference)

        def look(landed: set[str]) -> tuple[dict[str, Any], spendable.Plan]:
            promised = {n: self._promised(w, n, landed) for n in self.gw.networks()}
            read = self._everywhere(lambda n: (self._assets(w, n, promised[n]), self.gw.says(n, w["address"], chain.debited_calldata(did))))
            ok = {n: x for n, x in read.items() if not isinstance(x, Exception)}
            if not ok or (len(ok) < len(read) and os.environ.get("CRI_WALLETS_AFTER_RESTORE") == "true"):
                # after a database restore a payment made before may be missing here: then every network must answer first
                raise WalletError(503, "networks_unavailable", "not every network could be read" if ok else "no network could be read")
            assets = [a for rows, _ in ok.values() for *_, a in rows if a]
            return ok, spendable.plan(float(Decimal(cents).scaleb(-6)), assets, json.loads(w["spend_order"]))
        read, p = look(set())
        for n, (_, paid) in read.items():
            if paid:                                         # made before and its record lost: it is paid, not made again
                return self._found(w, reference, n, cents, to)
        if not p.approved:                                   # money that has left already must not count as promised too
            landed = self._landed(wallet_id)
            if landed:
                read, p = look(landed)
        if not p.approved:
            return self._decline(w, reference, cents, p.reason)
        d = self._network(p.network)
        dest = _address(to, "to") if to else d["master"]
        out = cents * 10 ** int(d["usdc_decimals"]) // 10**6
        self._ensure_deployed(w, p.network)
        free = {t["token"].lower(): f for t, _, f, _ in read[p.network][0]}
        try:
            sales, claims = [], {d["usdc"]: str(out)}
            for u in p.uses:
                if u.sell:
                    dec = self.gw.decimals(p.network, u.asset.token)
                    # the plan is in floating point: never more than there is
                    units = min(int(Decimal(repr(u.sell)).scaleb(dec, EXACT)), free[u.asset.token.lower()])
                    token = d["wrapped_native"] if u.asset.token == chain.NATIVE else u.asset.token
                    sales.append({"token": token, "amount_in": units, **self.gw.route(p.network, token, units)})
                    claims[u.asset.token] = str(units)
            sent = self._sign(p.network, w["address"], chain.debit_calldata(did, dest, out, sales))
        except GatewayError as exc:
            if self.gw.says(p.network, w["address"], chain.debited_calldata(did)):
                return self._found(w, reference, p.network, cents, to)
            return self._decline(w, reference, cents, "refused_by_network", str(exc))
        details = {"uses": [{"symbol": u.asset.symbol, "covers_usd": round(u.covers, 6), "sold": u.sell} for u in p.uses],
                   "claims": claims}
        tx = self._record(w, "debit", "submitted", reference, p.network, d["usdc"], cents, dest, details, sent=sent)
        self._send(p.network, sent)
        row = c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx,))
        assert row is not None
        self._event(row, "wallet.debit.submitted")
        append_audit("wallet_debit", {"wallet_id": wallet_id, "tx_id": tx, "amount": amount, "reference": reference, "to": dest},
                     tenant_id=w["tenant_id"])
        return self.tx_view(row)

    def _found(self, w: dict[str, Any], reference: str, network: str, cents: int, to: str | None) -> dict[str, Any]:
        d = self._network(network)
        tx = self._record(w, "debit", "confirmed", reference, network, d["usdc"], cents, to or d["master"], reason="found_on_chain")
        row = current_connection().fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx,))
        assert row is not None
        self._event(row, "wallet.debit.confirmed")
        return self.tx_view(row)

    def _landed(self, wallet_id: str) -> set[str]:
        """This wallet's submitted transactions that are in a block already."""
        out = set()
        for r in current_connection().fetchall("SELECT tx_id, network, tx_hash, details FROM wallet_transactions WHERE wallet_id=%s AND "
                                               "status='submitted' AND type<>'create'", (wallet_id,)):
            try:
                if any(self.gw.mined(r["network"], h) for h in _hashes(r)):
                    out.add(r["tx_id"])
            except Exception:  # noqa: BLE001, S112 - then it counts as promised
                continue
        return out

    def _decline(self, w: dict[str, Any], reference: str, cents: int, reason: str, detail: str = "") -> dict[str, Any]:
        tx = self._record(w, "debit", "declined", reference, amount=cents, reason=reason, details={"detail": detail} if detail else None)
        row = current_connection().fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx,))
        assert row is not None
        self._event(row, "wallet.debit.declined")
        return self.tx_view(row)

    # ------------------------------------------------------------ transfers out (the owner)

    def _payment_pending(self, wallet_id: str) -> bool:
        return current_connection().fetchone("SELECT 1 FROM wallet_transactions WHERE wallet_id=%s AND type='debit' AND "
                                             "status='submitted'", (wallet_id,)) is not None

    def transfer(self, wallet_id: str, tenant_id: str, network: str, token: str, amount: str, to: str) -> dict[str, Any]:
        """Step one: what the owner's wallet must sign."""
        d, w = self._network(network), self._row(wallet_id, tenant_id)
        t = next((x for x in d["tokens"] if token.lower() in (x["symbol"].lower(), x["token"].lower())), None)
        if t is None:
            raise WalletError(422, "bad_token", "token: a symbol or address listed on this network")
        to, raw = _address(to, "to"), _units(amount, int(t["decimals"]))
        if to.lower() == w["address"].lower():
            raise WalletError(422, "bad_address", "to is the wallet itself")
        self._may_leave(w)
        nonce, deadline = secrets.randbits(128), int(time.time()) + TRANSFER_TTL
        tx = self._record(w, "transfer", "awaiting_signature", f"t:{nonce:x}", network, t["token"], raw, to,
                          {"nonce": str(nonce), "deadline": deadline, "decimals": int(t["decimals"])})
        return {"tx_id": tx, "status": "awaiting_signature", "expires_at": deadline, "signer": w["owner"],
                "typed_data": chain.transfer_typed_data(int(d["chain_id"]), w["address"], t["token"], raw, to, nonce, deadline)}

    def _may_leave(self, w: dict[str, Any]) -> None:
        if not w["transfers_allowed"]:
            raise WalletError(403, "transfers_off", "transfers out of this wallet are not allowed at the moment")
        if self._payment_pending(w["wallet_id"]):
            raise WalletError(409, "payment_pending", "a payment is still completing; try again in a few seconds")

    def sign_transfer(self, tx_id: str, tenant_id: str, signature: str) -> dict[str, Any]:
        """Step two: the owner's signature, and Tiva submits if no payment is pending."""
        c = current_connection()
        r = c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s AND tenant_id=%s AND type='transfer'", (tx_id, tenant_id))
        if r is None:
            raise WalletError(404, "not_found", "no such transfer")
        w = self._row(r["wallet_id"], tenant_id, lock=True)
        r = c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx_id,))
        assert r is not None
        if r["status"] != "awaiting_signature":
            return self.tx_view(r)
        x = json.loads(r["details"])
        if int(x["deadline"]) < time.time() + 30:
            raise WalletError(409, "expired", "the transfer expired; make a new one")
        self._may_leave(w)
        if not re.fullmatch(r"0x([0-9a-fA-F]{2}){65,2048}", signature):
            raise WalletError(422, "bad_signature", "signature must be 0x-prefixed hex")
        self._ensure_deployed(w, r["network"])
        amount = int(r["amount"])
        free = self.gw.balance(r["network"], r["token"], w["address"]) - self._promised(w, r["network"]).get(r["token"].lower(), 0)
        if amount > free:
            raise WalletError(409, "insufficient_funds", "not enough of this token is free")
        data = chain.transfer_calldata(r["token"], amount, r["counterparty"], int(x["nonce"]), int(x["deadline"]),
                                       bytes.fromhex(signature[2:]))
        try:
            sent = self._sign(r["network"], w["address"], data)
        except GatewayError as exc:                         # the contract checks the signature, smart accounts' included
            raise WalletError(422, "refused", f"the wallet refused it: {exc}") from exc
        c.execute("UPDATE wallet_transactions SET status='submitted', sender=%s, nonce=%s, raw_tx=%s, tx_hash=%s, details=%s, "
                  "updated_at=%s WHERE tx_id=%s", (sent[0], sent[1].nonce, sent[1].raw, sent[1].tx_hash,
                                                  json.dumps({**x, "sent": sent[2]}, sort_keys=True), _now(), tx_id))
        self._send(r["network"], sent)
        row = c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx_id,))
        assert row is not None
        append_audit("wallet_transfer", {"wallet_id": w["wallet_id"], "tx_id": tx_id, "to": r["counterparty"], "amount": r["amount"],
                                         "token": r["token"], "network": r["network"]}, tenant_id=tenant_id)
        return self.tx_view(row)

    def allow_transfers(self, wallet_id: str, allowed: bool) -> dict[str, Any]:
        """Tiva's switch for one wallet."""
        w = self._row(wallet_id, None, lock=True)
        current_connection().execute("UPDATE wallet_accounts SET transfers_allowed=%s WHERE wallet_id=%s", (int(allowed), wallet_id))
        append_audit("wallet_transfers_allowed", {"wallet_id": wallet_id, "allowed": allowed}, tenant_id=w["tenant_id"])
        return self.view(self._row(wallet_id, None))

    # ------------------------------------------------------------ records of transactions

    def tx_view(self, r: dict[str, Any]) -> dict[str, Any]:
        x = json.loads(r["details"])
        dec = 6
        if r["type"] in ("transfer", "deposit", "sweep"):
            dec = int(x.get("decimals", 18))
        return {"tx_id": r["tx_id"], "wallet_id": r["wallet_id"], "type": r["type"], "status": r["status"],
                "reference": r["reference"], "network": r["network"] or None, "token": r["token"] or None,
                "amount": _text(int(r["amount"]), dec), "counterparty": r["counterparty"] or None, "uses": x.get("uses"),
                "reason": r["reason"] or None, "tx_hash": r["tx_hash"] or None, "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"])}

    def transactions(self, tenant_id: str, wallet_id: str | None = None, typ: str | None = None, status: str | None = None,
                     limit: int = 50, before: str | None = None) -> dict[str, Any]:
        """Newest first."""
        q, p = "SELECT * FROM wallet_transactions WHERE tenant_id=%s", [tenant_id]
        for col, v in (("wallet_id", wallet_id), ("type", typ), ("status", status)):
            if v:
                q, p = q + f" AND {col}=%s", [*p, v]
        if before:
            at = current_connection().fetchone("SELECT created_at FROM wallet_transactions WHERE tx_id=%s AND tenant_id=%s",
                                               (before, tenant_id))
            if at is None:
                raise WalletError(422, "bad_cursor", "before: a tx_id")
            q, p = q + " AND (created_at<%s OR (created_at=%s AND tx_id<%s))", [*p, at["created_at"], at["created_at"], before]
        rows = current_connection().fetchall(q + " ORDER BY created_at DESC, tx_id DESC LIMIT %s", [*p, limit + 1])
        return {"transactions": [self.tx_view(r) for r in rows[:limit]], "next": rows[limit - 1]["tx_id"] if len(rows) > limit else None}

    def transaction(self, tx_id: str, tenant_id: str) -> dict[str, Any]:
        r = current_connection().fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s AND tenant_id=%s", (tx_id, tenant_id))
        if r is None:
            raise WalletError(404, "not_found", "no such transaction")
        return self.tx_view(r)

    def _event(self, r: dict[str, Any], typ: str) -> None:
        webhooks.enqueue(r["tenant_id"], f"{r['tx_id']}:{typ}", typ, self.tx_view(r))

    # ------------------------------------------------------------ the worker's passes

    def tick(self, db: Any) -> tuple[dict[str, int], dict[str, int]]:
        """The worker's pass: settle what was sent, then record deposits, set wallets up and sweep. Each step on a
        wallet is its own short transaction, and networks are read outside any."""
        return self.reconcile(db), self.scan(db)

    def _done_view(self, r: dict[str, Any]) -> tuple[str, bytes] | None:
        """What the wallet itself can say about this transaction."""
        if r["type"] == "debit":
            return r["address"], chain.debited_calldata(chain.debit_id(r["wallet_id"], r["reference"]))
        if r["type"] == "transfer":
            return r["address"], chain.used_nonce_calldata(int(json.loads(r["details"])["nonce"]))
        return None

    def reconcile(self, db: Any) -> dict[str, int]:
        """Settles every submitted transaction from what the chain says, and looks once more, for a day, at those that
        failed. One transaction's or one network's trouble is counted and stops nothing else."""
        out = {"confirmed": 0, "failed": 0, "open": 0, "unread": 0}
        with db.transaction("*") as c:
            rows = c.fetchall("SELECT t.*, w.address FROM wallet_transactions t JOIN wallet_accounts w ON w.wallet_id=t.wallet_id "
                              "WHERE t.status='submitted' OR (t.status='failed' AND t.raw_tx<>'' AND t.updated_at>%s) "
                              "ORDER BY t.network, t.nonce", ((datetime.now(UTC) - timedelta(days=1)).isoformat(),))
        in_line: set[tuple[str, str]] = set()               # (network, sender) whose first open transaction was seen
        for r in rows:
            try:
                state = self._settle(db, r, in_line)
            except Exception:
                logger.warning("wallet transaction %s on %s not settled", r["tx_id"], r["network"], exc_info=True)
                state = "unread"
            if state:
                out[state] += 1
        return out

    def _settle(self, db: Any, r: dict[str, Any], in_line: set[tuple[str, str]]) -> str | None:
        state = self.gw.outcome(r["network"], _hashes(r), r["sender"], int(r["nonce"]), self._done_view(r))
        if r["status"] == "failed":
            if state != "confirmed":
                return None
        elif state == "gone":                                # a node may still be behind: not said until it surely isn't
            state = "failed" if _age(r["updated_at"]) > GONE_AFTER else "open"
        elif state == "open":
            first = (r["network"], r["sender"]) not in in_line
            in_line.add((r["network"], r["sender"]))
            self._again(db, r, first)
        if state not in ("confirmed", "failed"):
            return state
        with db.transaction("*") as c:
            now = _now()
            n = c.execute("UPDATE wallet_transactions SET status=%s, updated_at=%s WHERE tx_id=%s AND status=%s",
                          (state, now, r["tx_id"], r["status"])).rowcount
            if n and r["type"] != "create":
                self._event({**r, "status": state, "updated_at": now}, f"wallet.{r['type']}.{state}")
        return state

    def _again(self, db: Any, r: dict[str, Any], first: bool) -> None:
        """Sent once more. The first in line, if it has waited too long, at a higher price: everything waits behind it."""
        x = json.loads(r["details"])
        sent = x.get("sent")
        if not first or not sent or _age(r["updated_at"]) < STUCK_AFTER or self.gw.mined(r["network"], r["tx_hash"]):
            self._broadcast(r["network"], r["raw_tx"])
            return
        logger.error("a wallet transaction on %s has waited %d s and %d prices; everything on that network waits behind it",
                     r["network"], _age(r["updated_at"]), len(sent["hashes"]))
        s = self.gw.dearer(r["network"], sent["to"], bytes.fromhex(sent["data"]), int(r["nonce"]), int(sent["gas"]), int(sent["price"]))
        if s is None:
            self._broadcast(r["network"], r["raw_tx"])
            return
        x["sent"] = {**sent, "price": s.price, "hashes": [*sent["hashes"], s.tx_hash]}
        with db.transaction("*") as c:                       # both hashes are on record before the second one is sent
            n = c.execute("UPDATE wallet_transactions SET raw_tx=%s, tx_hash=%s, details=%s, updated_at=%s WHERE tx_id=%s AND status='submitted' "
                          "AND tx_hash=%s", (s.raw, s.tx_hash, json.dumps(x, sort_keys=True), _now(), r["tx_id"], r["tx_hash"])).rowcount
            if n:
                c.after_commit(lambda: self._broadcast(r["network"], s.raw))

    def scan(self, db: Any) -> dict[str, int]:
        """Records deposits, deploys the wallets that got them, and sends sweeping children's money on."""
        out = {"deposits": 0, "sweeps": 0, "unread": 0}
        got: list[tuple[str, str]] = []
        for n in self.gw.networks():
            try:
                for _ in range(SCAN_ROUNDS):
                    if not self._scan_one(db, n, out, got):
                        break
            except Exception as exc:  # noqa: BLE001 - this network's trouble, not the others'
                size = self._range.get(n, SCAN_BLOCKS)       # too much for one answer: less next time
                self._refused[n], self._range[n] = (size, time.time()), max(1, size // 2)
                logger.warning("deposits on %s not read, %d blocks at a time from now: %s", n, self._range[n], str(exc)[:200])
                out["unread"] += 1
        for wallet_id, n in dict.fromkeys(got):             # ready before the first payment
            try:
                with db.transaction("*"):
                    try:
                        self._ensure_deployed(self._row(wallet_id, None, lock=True), n)
                    except WalletError:
                        pass                                # under way
            except Exception as exc:  # noqa: BLE001 - tried again when it is needed
                logger.warning("wallet %s not set up on %s yet: %s", wallet_id, n, str(exc)[:200])
        out["sweeps"] = self._sweep(db)
        return out

    def _scan_one(self, db: Any, n: str, out: dict[str, int], got: list[tuple[str, str]]) -> bool:
        """The next range of blocks. True if there is more to read."""
        size, d = self._range.get(n, SCAN_BLOCKS), self._network(n)
        head = self.gw.head(n) - self.gw.depth(n)
        with db.transaction("*") as c:                       # the wallets after the head: one made since can't have been paid before it
            at = c.fetchone("SELECT block FROM wallet_scan WHERE network=%s", (n,))
            ours = {r["address"].lower(): r for r in c.fetchall("SELECT * FROM wallet_accounts WHERE kind<>'connected'")}
        if not ours:
            return False
        before = int(at["block"]) if at else None
        first = before + 1 if before is not None else int(d.get("start_block", head))
        last = min(head, first + size - 1)
        if last < first:
            return False
        found = self.gw.deposits(n, [r["address"] for r in ours.values()], first, last)
        with db.transaction("*") as c:
            c.advisory_lock(f"wallet-scan:{n}")
            at = c.fetchone("SELECT block FROM wallet_scan WHERE network=%s", (n,))
            if (int(at["block"]) if at else None) != before:
                return False                                 # another pass did this range
            for x in found:
                w = ours[x["to"].lower()]
                if self._deposit(w, n, x):
                    out["deposits"] += 1
                    if x["amount"] >= self._least(n, x["token"]):
                        got.append((w["wallet_id"], n))
            c.execute("INSERT INTO wallet_scan (network, block) VALUES (%s,%s) ON CONFLICT (network) DO UPDATE SET block=excluded.block", (n, last))
        refused, when = self._refused.get(n, (SCAN_BLOCKS + 1, 0.0))
        if size * 2 < refused or time.time() - when > 3_600:                  # an hour later it may have been a bad moment only
            self._range[n] = min(SCAN_BLOCKS, size * 2)
        return last < head

    def _least(self, network: str, token: str) -> int:
        """Less than this doesn't pay for a new contract or a sweep: a dollar of USDC, or what the network's record says."""
        d = self._network(network)
        t: dict[str, Any] = next((t for t in d["tokens"] if t["token"].lower() == token.lower()), {})
        return int(t.get("least") or (10 ** int(d["usdc_decimals"]) if token.lower() == d["usdc"].lower() else 1))

    def _deposit(self, w: dict[str, Any], network: str, x: dict[str, Any]) -> int:
        ref = f"{network}:{x['tx_hash']}:{x['log']}"
        c = current_connection()
        if x["amount"] == 0 or c.fetchone("SELECT 1 FROM wallet_transactions WHERE wallet_id=%s AND type='deposit' AND reference=%s",
                                          (w["wallet_id"], ref)):
            return 0
        listed = {t["token"].lower(): int(t["decimals"]) for t in self._network(network)["tokens"]}
        dec = listed.get(x["token"].lower())
        if dec is None:
            return 0                                        # anyone can send junk tokens: only listed ones are recorded
        tx = self._record(w, "deposit", "confirmed", ref, network, x["token"], x["amount"], x["from"], {"decimals": dec},
                          tx_hash=x["tx_hash"])
        row = c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx,))
        assert row is not None
        self._event(row, "wallet.deposit.confirmed")
        return 1

    _DUE = ("SELECT DISTINCT d.wallet_id, d.network, d.token FROM wallet_transactions d "
            "JOIN wallet_accounts w ON w.wallet_id=d.wallet_id WHERE w.auto_sweep=1 AND d.type='deposit' AND NOT EXISTS "
            "(SELECT 1 FROM wallet_transactions s WHERE s.wallet_id=d.wallet_id AND s.type='sweep' AND s.network=d.network "
            "AND s.token=d.token AND s.status IN ('submitted','confirmed') AND s.created_at>=d.created_at)")

    def _sweep(self, db: Any) -> int:
        """Every deposit into a sweeping child that hasn't been followed by a sweep of that token."""
        n = 0
        with db.transaction("*") as c:
            due = c.fetchall(self._DUE)
        for r in due:
            try:
                with db.transaction("*") as c:
                    try:
                        w = self._row(r["wallet_id"], None, lock=True)
                        if c.fetchone(self._DUE + " AND d.wallet_id=%s AND d.network=%s AND d.token=%s", (r["wallet_id"], r["network"], r["token"])):
                            n += self._sweep_one(c, w, r)
                    except WalletError:
                        pass                                 # being deployed: the next pass
            except Exception as exc:  # noqa: BLE001 - the next pass
                logger.warning("wallet %s not swept on %s: %s", r["wallet_id"], r["network"], str(exc)[:200])
        return n

    def _sweep_one(self, c: Any, w: dict[str, Any], r: dict[str, Any]) -> int:
        balance = self.gw.balance(r["network"], r["token"], w["address"])
        have = balance - self._promised(w, r["network"]).get(r["token"].lower(), 0)
        parent = self._row(w["parent_id"], w["tenant_id"])
        dec = next((int(t["decimals"]) for t in self._network(r["network"])["tokens"] if t["token"].lower() == r["token"].lower()), 18)
        if balance == 0:
            last = c.fetchone("SELECT MAX(created_at) AS at FROM wallet_transactions WHERE wallet_id=%s AND network=%s AND token=%s AND type='deposit'",
                              (w["wallet_id"], r["network"], r["token"]))
            if last and last["at"] and _age(last["at"]) > EMPTY_AFTER:        # spent: nothing to look for until the next deposit
                self._record(w, "sweep", "confirmed", f"s:{uuid.uuid4().hex}", r["network"], r["token"], 0, parent["address"],
                             {"decimals": dec}, reason="nothing_left")
        if have < max(1, self._least(r["network"], r["token"])):
            return 0
        self._ensure_deployed(w, r["network"])
        try:
            sent = self._sign(r["network"], w["address"], chain.to_parent_calldata(r["token"], have))
        except GatewayError:
            return 0
        self._record(w, "sweep", "submitted", f"s:{uuid.uuid4().hex}", r["network"], r["token"], have, parent["address"],
                     {"decimals": dec}, sent=sent)
        self._send(r["network"], sent)
        return 1


__all__ = ["WalletError", "Wallets"]
