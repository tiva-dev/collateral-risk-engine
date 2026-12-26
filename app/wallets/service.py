"""The wallet service: records, debits, transfers out, deposits and sweeps.

Two rules hold everywhere. Money that is promised is never promised twice: every decision about a wallet is
made under that wallet's lock, against its balance less what pending debits and
transfers already claim. And a transaction is saved before it is sent (``after_commit``): a crash in between is
repaired by ``reconcile``, never by paying again, because the contract takes each payment's id once.
Locks are always taken in one order, the wallet's, a coin's market and then the network operator's, and one transaction of the
database never covers more than one wallet, so the worker and the payments can't block each other for long.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as Expired
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, InvalidOperation
from threading import BoundedSemaphore, Lock
from typing import Any
from urllib.error import HTTPError

from app.onchain import evm
from app.platform import webhooks
from app.platform.audit import append_audit
from app.platform.db import current_connection
from app.wallets import chain, hubwatch, prices, spendable
from app.wallets.coins import CoinsMixin
from app.wallets.connected import ConnectedMixin
from app.wallets.gateway import Gateway, GatewayError, NotSetUp, Signed

logger = logging.getLogger("cri.wallets")

REF = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")
TRANSFER_TTL = 600                   # seconds an unsigned transfer stays open
SCAN_BLOCKS = 500                    # in one question; fewer after one the provider refused
SCAN_ROUNDS = 8                      # questions in one pass on one network
STUCK_AFTER = 300                    # seconds: then the first transaction in line is sent at a higher price
GONE_AFTER = 600                     # seconds before a transaction nobody can find counts as failed
EMPTY_AFTER = 600                    # seconds before a child with nothing in it is off the sweep list
REST = 3_600                         # seconds before a sweep that wasn't worth it, or was refused, is looked at again
READ_WAIT = 5.0                      # seconds for all networks side by side: one that hangs counts as not read
SLOW_FOR = 15.0                      # seconds during which one that hung is given SLOW_WAIT only: a request that waits
SLOW_WAIT = 1.0                      # holds a place that every partner needs
REFRESH_TIME = 15.0                  # seconds a pass spends on reading balances again
TRIES = 5                            # plans tried for one payment, when sales are refused
DEEP = 5                             # times the usual depth before a payment turned back is made on another network
REPLANS, REPLAN_FOR = 3, 600         # times, and seconds from the tap, that a payment turned back in the block is made again
ALONE = 0.01                         # a payment that sells more than this part of a coin's depth is planned with no other beside it
JUST = 60                            # seconds a settled sale still counts: the coin's price may be from before it
PASS_TIME = 80.0                     # seconds of a pass of the worker, which has 120
AGAIN = 20                           # times the usual depth: blocks are read a second time then, in case a node that
                                     # was behind had answered "nothing", or the network took some back
COUNT_EVERY = 60                     # seconds between looks at the operator's number on the network
MISSED_EVERY = 600                   # seconds between new tries at blocks the provider refused
GONE_FOR = 1_800                     # seconds a deposit must be missing, every time it is looked for, to count as taken back
LANE = 12                            # questions to one network at once from one instance, and as many sends
SEND_WAIT = 1.0                      # seconds a request waits for its transaction to be sent; it goes on being sent after
MOST_FAILED = 5                      # transfers of one wallet that failed within an hour or are on their way: each costs Tiva gas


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
    if raw < 1 or raw != raw.to_integral_value():
        raise WalletError(422, "bad_amount", f"at most {decimals} decimal places")
    return int(raw)


def _text(raw: int, decimals: int) -> str:
    return f"{Decimal(raw).scaleb(-decimals, EXACT):f}"


class CannotPay(RuntimeError):
    """A payment that was turned back in the block can't be made from what the owner has now."""


def _hashes(r: dict[str, Any]) -> list[str]:
    """Every hash this transaction was sent under, the last first."""
    x = json.loads(r["details"]) if isinstance(r["details"], str) else r["details"]
    return list(reversed((x.get("sent") or {}).get("hashes") or [r["tx_hash"]]))


def _restored() -> bool:
    """The database was put back to an earlier moment: what it knows may be less than what was paid."""
    return os.environ.get("CRI_WALLETS_AFTER_RESTORE") == "true"


def _too_much(exc: Exception) -> bool:
    """The provider answered, and the range was too large for it: not that it was down, busy, or a mistake of ours."""
    if isinstance(exc, HTTPError):
        return exc.code in (400, 413, 422)
    return isinstance(exc, RuntimeError) and not isinstance(exc, NotSetUp) and not re.search(
        r"429|too many requests|rate.?limit|capacity|unavailable|timeout|header not found|unknown block", str(exc), re.IGNORECASE)


class Lane:
    """A network's own threads: one that hangs uses up only these."""

    def __init__(self, network: str) -> None:
        self.readers = ThreadPoolExecutor(max_workers=LANE, thread_name_prefix=f"read-{network}")
        self.senders = ThreadPoolExecutor(max_workers=LANE, thread_name_prefix=f"send-{network}")
        self.free = BoundedSemaphore(LANE)

    def ask(self, f: Any, most: float) -> Any:
        start = time.monotonic()
        if not self.free.acquire(timeout=most):              # all of them wait for an answer already
            raise Expired
        x = self.readers.submit(f)
        x.add_done_callback(lambda _: self.free.release())
        return x.result(timeout=max(0.0, start + most - time.monotonic()))


class Wallets(ConnectedMixin, CoinsMixin):
    def __init__(self, gateway: Gateway | None = None) -> None:
        self.gw = gateway or Gateway()
        self._counted: dict[tuple[str, str], float] = {}    # when the operator's number was last compared with the network's
        self._resting: dict[tuple[str, str, str], tuple[str, float]] = {}     # sweeps not worth it: (last deposit, until)
        self._hung: dict[str, float] = {}                   # when a network last didn't answer in time
        self._lanes: dict[str, Lane] = {}
        self._lanes_lock = Lock()
        self._failures: dict[str, int] = {}                 # reads of a network's deposits that failed, one after another
        self._missed: dict[str, float] = {}                 # when a refused block was last tried again
        self._gone: dict[str, float] = {}                   # deposits not found any more, and since when
        self._range: dict[str, int] = {}                    # blocks this network's provider answers for at once,
        self._refused: dict[str, tuple[int, float]] = {}    # and the size it last refused, and when
        self._there: set[tuple[str, str]] = set()           # wallets seen on a network: a contract stays
        self.prices = prices.Prices(self.gw)
        self._looked = False                                # at the balances of the last hour, since this service started
        self._hub_reads: dict[str, dict[str, Any]] = {}     # how the hub's changes are read on each network
        self._touched: set[tuple[str, str]] = set()         # (wallet, network) whose balance changed: read again by the worker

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
        elif kind == "connected":                            # the user's own: nothing is set up, and nothing works until they sign
            if parent_id or not owner:
                raise WalletError(422, "bad_connected", "a connected wallet takes owner, its address, and no parent")
            address, auto_sweep = _address(owner, "owner"), False
            owner = address
        else:
            raise WalletError(422, "bad_kind", "kind: user, treasury, child or connected")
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

    def _floor(self, w: dict[str, Any], network: str) -> int:
        """The last block we know changed this wallet. What was settled isn't promised any more, so a balance from before
        it would count that money again: balances are read no earlier."""
        c, rows = current_connection(), []
        for kind in ("<>", "="):                             # apart: anyone can send deposits, and push the others off the list
            rows += c.fetchall(f"SELECT details FROM wallet_transactions WHERE wallet_id=%s AND network=%s AND status='confirmed' "  # nosec B608
                               f"AND type{kind}'deposit' ORDER BY updated_at DESC LIMIT 20", (w["wallet_id"], network))
        return max((int(json.loads(r["details"]).get("block") or 0) for r in rows), default=0)

    def _free(self, w: dict[str, Any], network: str, token: str) -> tuple[int, int, int]:
        """(balance, what of it isn't promised, the block it was read at) of one token."""
        promised = self._promised(w, network).get(token.lower(), 0)
        floor = self._floor(w, network)
        at = self._ask(network, lambda: self.gw.at(network, floor))
        have = self._ask(network, lambda: self.gw.balance(network, token, w["address"], at))
        return have, have - promised, at

    def _lane(self, network: str) -> Lane:
        with self._lanes_lock:
            if network not in self._lanes:
                self._lanes[network] = Lane(network)
            return self._lanes[network]

    def _ask(self, network: str, f: Any) -> Any:
        """One question to a network within a request or a step of the worker, with a limit on the wait."""
        start = time.monotonic()
        most = SLOW_WAIT if start - self._hung.get(network, float("-inf")) < SLOW_FOR else READ_WAIT
        try:
            return self._lane(network).ask(f, most)
        except Expired as exc:
            self._hung[network] = start
            raise WalletError(503, "networks_unavailable", f"{network} doesn't answer; try again") from exc

    def _assets(self, w: dict[str, Any], network: str, promised: dict[str, int], at: int, selling: dict[tuple[str, str], float]
                ) -> list[tuple[dict[str, Any], int, int, spendable.Asset | None]]:
        """(token, balance, free, asset): the asset is None when it can't be spent now. Reads only the chain, all of it
        at block ``at``."""
        d = self._network(network)

        def balance(t: dict[str, Any]) -> int:
            if w["kind"] != "connected":
                return int(self.gw.balance(network, t["token"], w["address"], at))
            if t["token"] == chain.NATIVE:
                return 0
            have = self.gw.allowance(network, t["token"], w["address"], d["connected"], at)      # what the user approved, if they have it
            return min(have, self.gw.balance(network, t["token"], w["address"], at)) if have else 0
        out = []
        with ThreadPoolExecutor(max_workers=min(8, len(d["tokens"]))) as pool:                    # side by side: a payment waits for this
            held = list(pool.map(balance, d["tokens"]))
        for t, have in zip(d["tokens"], held, strict=True):
            free = max(0, have - promised.get(t["token"].lower(), 0))
            if not have:
                continue
            units = float(Decimal(free).scaleb(-int(t["decimals"]), EXACT))
            if t["token"].lower() == d["usdc"].lower():
                a: spendable.Asset | None = spendable.Asset(network, t["symbol"], t["token"], units, 1.0, is_usdc=True)
            else:
                a = self.gw.market(network, t, units)
                if a is not None:
                    into = prices.sold_as(d, t["token"]).lower()
                    a = replace(a, pool=into, sold=selling.get((network, into), 0.0))
            out.append((t, have, free, a))
        return out

    def _everywhere(self, f: Any) -> dict[str, Any]:
        """``f(network)`` on every network side by side: its answer, or the exception if it couldn't be read in time."""
        names, start = list(self.gw.networks()), time.monotonic()
        pool = ThreadPoolExecutor(max_workers=max(1, min(16, len(names))))
        try:
            asked, out = {n: pool.submit(f, n) for n in names}, {}
            for n, x in asked.items():
                try:
                    most = SLOW_WAIT if start - self._hung.get(n, float("-inf")) < SLOW_FOR else READ_WAIT
                    out[n] = x.result(timeout=max(0.0, start + most - time.monotonic()))
                except Expired as exc:
                    self._hung[n], out[n] = start, exc
                except Exception as exc:  # noqa: BLE001 - this network's trouble, not the others'
                    out[n] = exc
            return out
        finally:
            pool.shutdown(wait=False, cancel_futures=True)   # one that hangs ends by its own time limit

    def balances(self, wallet_id: str, tenant_id: str | None) -> dict[str, Any]:
        w = self._row(wallet_id, tenant_id)
        rows, total, value, unread = [], 0.0, 0.0, []
        self._load_prices()
        promised = {n: self._promised(w, n) for n in self.gw.networks()}
        floor = {n: self._floor(w, n) for n in self.gw.networks()}
        mine = self._signed_here(w) if self._is_connected(w) else {}
        links = []
        selling = self._selling(set())

        def one(n: str) -> tuple[list[Any], dict[str, Any] | None, int]:
            at = self.gw.at(n, floor[n])
            link = self._room(w, n, at, mine)[1] if self._is_connected(w) else None
            return self._assets(w, n, promised[n], at, selling) if link is None or link["connected"] else [], link, at
        for n, got in self._everywhere(one).items():
            if isinstance(got, Exception):
                unread.append(n)                            # said, not hidden: the total is without this network
                continue
            assets, link, _at = got
            if link is not None:
                dec = int(self._network(n)["usdc_decimals"])
                links.append({"network": n, "connected": link["connected"], **({"daily_limit": _text(link["daily_limit"], dec),
                              "spent_today": _text(link["spent_today"], dec), "disconnect": {"to": self._network(n)["connected"],
                              "data": "0x" + chain.disconnect_calldata(link["nonce"]).hex()}} if link["connected"] else {})})
            total += sum(spendable.most([a for *_, a in assets if a], json.loads(w["spend_order"])).values())
            pays = iter(spendable.together([a for *_, a in assets if a]))
            for t, have, free, a in assets:
                s = next(pays) if a else 0.0
                value += float(Decimal(have).scaleb(-int(t["decimals"]), EXACT)) * a.price if a else 0.0
                rows.append({"network": n, "symbol": t["symbol"], "token": t["token"], "amount": _text(have, int(t["decimals"])),
                             "available": _text(free, int(t["decimals"])), "price_usd": a.price if a else None,
                             "spendable_usd": round(s, 2)})
        return {**self.view(w), "balances": rows, "value_usd": round(value, 2), "spendable_usd": round(total, 2),
                "networks_not_read": unread, **({"connections": links} if self._is_connected(w) else {})}

    # ------------------------------------------------------------ balances known without asking

    def _know(self, w: dict[str, Any], network: str, usdc: int, block: int) -> None:
        """Remember a balance read at ``block``, for a wallet whose contract is there. An older reading changes nothing. Only
        from a block the network won't take back: a deposit that is gone again would stay in what we remember."""
        if self._is_connected(w) or (network, w["address"]) not in self._there:
            return
        current_connection().execute(
            "INSERT INTO wallet_known (wallet_id, tenant_id, network, usdc, block) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (wallet_id, network) "
            "DO UPDATE SET usdc=excluded.usdc, block=excluded.block WHERE excluded.block>wallet_known.block",
            (w["wallet_id"], w["tenant_id"], network, str(usdc), block))

    def _quick(self, w: dict[str, Any], cents: int) -> tuple[dict[str, Any], spendable.Plan] | None:
        """A plan from the balances known, when USDC alone pays on one network. Only Tiva's own transactions take money out
        of a Tiva wallet, so a balance from the last settled block on, less what is promised, can only be too low."""
        if self._is_connected(w) or _restored():
            return None
        best: tuple[int, str, dict[str, Any], int] | None = None
        for r in current_connection().fetchall("SELECT network, usdc, block FROM wallet_known WHERE wallet_id=%s", (w["wallet_id"],)):
            n, d = r["network"], self.gw.networks().get(r["network"])
            if d is None:
                continue
            promised = self._promised(w, n).get(d["usdc"].lower(), 0)        # before the floor: what settles in between counts in one of the two
            if int(r["block"]) < self._floor(w, n):
                continue
            free = int(r["usdc"]) - promised
            if free >= cents * 10 ** int(d["usdc_decimals"]) // 10**6 and (best is None or free > best[0]):
                best = (free, n, d, int(r["usdc"]))
        if best is None:
            return None
        free, n, d, have = best
        t = next((t for t in d["tokens"] if t["token"].lower() == d["usdc"].lower()), {"symbol": "USDC", "token": d["usdc"], "decimals": d["usdc_decimals"]})
        a = spendable.Asset(n, t["symbol"], t["token"], float(Decimal(free).scaleb(-int(d["usdc_decimals"]), EXACT)), 1.0, is_usdc=True)
        p = spendable.plan(float(Decimal(cents).scaleb(-6)), [a], [])
        return ({n: ([(t, have, free, a)], False, None)}, p) if p.approved else None

    def _refresh(self, db: Any) -> None:
        """The worker, after a payment settled or a deposit came in: read those balances again, deep enough that the network
        won't take them back."""
        until, bad = time.monotonic() + REFRESH_TIME, set()
        with db.transaction("*") as c:                       # all of the last hour after a start, then those with nothing remembered
            self._touched |= {(r["wallet_id"], r["network"]) for r in c.fetchall(
                "SELECT DISTINCT t.wallet_id, t.network FROM wallet_transactions t WHERE t.status='confirmed' AND t.updated_at>%s AND (%s=1 OR t.type<>'deposit' AND NOT EXISTS "
                "(SELECT 1 FROM wallet_known k WHERE k.wallet_id=t.wallet_id AND k.network=t.network)) LIMIT 500",
                ((datetime.now(UTC) - timedelta(hours=1)).isoformat(), int(not self._looked)))}
        self._looked = True
        for wallet_id, n in list(self._touched):
            if n in bad:
                continue
            if time.monotonic() > until:
                break
            try:
                with db.transaction("*"):
                    w = self._row(wallet_id, None)
                    floor = self._floor(w, n)
                if self._is_connected(w) or n not in self.gw.networks():
                    self._touched.discard((wallet_id, n))
                    continue
                if (n, w["address"]) not in self._there:
                    if not self.gw.deployed(n, w["address"]):
                        self._touched.discard((wallet_id, n))
                        continue                             # when it is set up, it is on the list again
                    self._there.add((n, w["address"]))
                at = max(floor, self.gw.head(n) - self.gw.depth(n))
                usdc = self.gw.balance(n, self._network(n)["usdc"], w["address"], at)
                with db.transaction("*"):
                    self._know(w, n, usdc, at)
                self._touched.discard((wallet_id, n))
            except Exception as exc:  # noqa: BLE001 - then the next payment asks the network
                bad.add(n)
                logger.info("balance of %s on %s not read again: %s", wallet_id, n, str(exc)[:200])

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

    def _unknown(self, network: str, ours: list[int]) -> bool:
        """After a restore: transactions of ours that wait on the network and that we have no record of."""
        waiting, there = self.gw.count(network), self.gw.count(network, "latest")
        return waiting - there > sum(1 for x in ours if x >= there)

    def _sign(self, network: str, to: str, data: bytes, block: int | None = None, most: int | None = None) -> tuple[str, Signed, dict[str, Any]]:
        """Sign a transaction with the operator's next number on this network, which is kept in a table of its own: the
        rows of other partners' transactions are not visible here. Nothing is recorded or sent yet. The network is asked
        what it can be asked before the lock, since all payments on a network wait for it."""
        c = current_connection()
        gas, price = self._ask(network, lambda: self.gw.estimate(network, to, data, block))
        if most and gas > most * (5 if "arbitrum" in network else 1):       # there the cost of data is counted in gas too
            raise GatewayError(f"it would take {gas} gas: the account's own check of the signature costs too much")
        sender = self.gw.operator()
        if _restored():
            ours = [int(r["nonce"]) for r in c.fetchall("SELECT nonce FROM wallet_transactions WHERE status='submitted' AND network=%s AND sender=%s",
                                                        (network, sender))]
            if self._ask(network, lambda: self._unknown(network, ours)):
                raise WalletError(503, "networks_unavailable", f"payments on {network} from before the restore are still on their way")
        row = c.fetchone("SELECT next FROM wallet_numbers WHERE network=%s AND sender=%s", (network, sender))
        known = int(row["next"]) if row else 0
        seen = self._ask(network, lambda: self._seen(network, sender, known))
        c.advisory_lock(f"wallet-operator:{network}")
        row = c.fetchone("SELECT next FROM wallet_numbers WHERE network=%s AND sender=%s", (network, sender))
        s = self.gw.sign(network, to, data, max(int(row["next"]) if row else 0, seen), gas, price)
        c.execute("INSERT INTO wallet_numbers (network, sender, next) VALUES (%s,%s,%s) "
                  "ON CONFLICT (network, sender) DO UPDATE SET next=excluded.next", (network, sender, s.nonce + 1))
        return sender, s, {"to": to, "data": data.hex(), "gas": s.gas, "price": s.price, "hashes": [s.tx_hash]}

    def _seen(self, network: str, sender: str, ours: int) -> int:
        """The network's own count of the operator's transactions, which is higher than ours only after our database went
        back in time. Asked now and then; a higher one must be said three times, because one wrong answer would leave a
        gap in the numbers, and everything after a gap waits."""
        k = (network, sender)
        if ours and not _restored() and time.monotonic() - self._counted.get(k, float("-inf")) < COUNT_EVERY:
            return 0
        n = self.gw.count(network)
        if n > ours:
            n = min(n, self.gw.count(network), self.gw.count(network))
        self._counted[k] = time.monotonic()
        return n

    def _send(self, network: str, sent: tuple[str, Signed, dict[str, Any]]) -> None:
        def go() -> None:                                    # a slow network takes a second of the request, not all of it
            wait([self._lane(network).senders.submit(self._broadcast, network, sent[1].raw)], timeout=SEND_WAIT)
        current_connection().after_commit(go)

    def _broadcast(self, network: str, raw: str) -> None:
        try:
            self.gw.broadcast(network, raw)
        except Exception as exc:  # noqa: BLE001 - it may have arrived: reconcile sends it again or settles it
            logger.warning("a wallet transaction on %s was not confirmed as sent: %s", network, str(exc)[:200])

    def _ensure_deployed(self, w: dict[str, Any], network: str) -> None:
        """Returns only if the wallet is there. If not, it is ordered and this raises ``wallet_deploying``: a call to an
        address with no contract succeeds and does nothing, so a payment must never be sent before the wallet exists.
        Wallets are set up as soon as a deposit is seen, so this is rare at the moment of a payment."""
        if (network, w["address"]) in self._there:
            return
        if self._ask(network, lambda: self.gw.deployed(network, w["address"])):
            self._there.add((network, w["address"]))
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
            # the one place where two wallets are locked, always the child first: two of its children may ask at once
            parent = self._row(w["parent_id"], w["tenant_id"], lock=True)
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
        if quick := self._quick(w, cents):                   # decided from what we know; the network only checks it
            try:
                return self._pay(w, *quick, did, cents, amount, reference, to)
            except GatewayError as exc:                      # not what we thought: look, and decide again
                logger.warning("wallet %s: a payment from its known balance was refused: %s", wallet_id, str(exc)[:200])
                c.execute("DELETE FROM wallet_known WHERE wallet_id=%s", (wallet_id,))
            except (OSError, RuntimeError) as exc:           # that network doesn't answer: another may. Nothing is recorded yet
                logger.warning("wallet %s: %s didn't answer: %s", wallet_id, quick[1].network, str(exc)[:200])
            except WalletError as exc:
                if exc.code != "networks_unavailable":
                    raise

        return self._decide(w, did, cents, amount, reference, to)

    def _decide(self, w: dict[str, Any], did: bytes, cents: int, amount: str, reference: str, to: str | None,
                old: tuple[dict[str, Any], int] | None = None) -> dict[str, Any]:
        """Look at the balances everywhere, plan, and pay. ``old``: this payment's own transaction that was turned back, and
        the block we know that from. It is then planned anew under the same reference, or ``CannotPay`` is raised."""
        c, wallet_id = current_connection(), w["wallet_id"]
        self._load_prices()
        mine = self._signed_here(w) if self._is_connected(w) else {}
        why: dict[str, str] = {}
        room_for: dict[str, int] = {}                        # what a connected wallet's daily limit still allows, in USDC units
        restored = _restored()
        sender = self.gw.operator() if restored else ""
        ours: dict[str, list[int]] = {}
        for r in c.fetchall("SELECT network, nonce FROM wallet_transactions WHERE status='submitted' AND sender=%s", (sender,)) if restored else []:
            ours.setdefault(r["network"], []).append(int(r["nonce"]))
        ended = {old[0]["tx_id"]: (old[0]["network"], old[1])} if old else {}

        def no(reason: str, detail: str = "") -> dict[str, Any]:
            if old:
                raise CannotPay(reason)
            return self._decline(w, reference, cents, reason, detail)

        def look(landed: dict[str, tuple[str, int]]) -> tuple[dict[str, Any], spendable.Plan]:
            promised = {n: self._promised(w, n, set(landed)) for n in self.gw.networks()}
            floor = {n: max(self._floor(w, n), *(b for x, b in landed.values() if x == n), 0) for n in self.gw.networks()}
            taken = {n: self._on_the_way(w, n, set(landed)) if self._is_connected(w) else 0 for n in self.gw.networks()}
            selling = self._selling(set(ended))

            def one(n: str) -> tuple[list[Any], bool, int]:
                if restored and self._unknown(n, ours.get(n, [])):
                    raise RuntimeError(f"payments on {n} are not in a block yet, and not in our records")
                at = self.gw.at(n, floor[n])
                if self._is_connected(w):
                    room = self._room(w, n, at, mine)[0]
                    if room < 0:
                        why[n] = "not_connected"
                        return [], False, at
                    paid = self.gw.says(n, self._contract(w, n), self._debited(w, did))
                    room_for[n] = room - taken[n]
                    if room_for[n] < cents * 10 ** int(self._network(n)["usdc_decimals"]) // 10**6:
                        why[n] = "over_daily_limit"
                        return [], paid, at
                    return self._assets(w, n, promised[n], at, selling), paid, at
                return self._assets(w, n, promised[n], at, selling), self.gw.says(n, w["address"], self._debited(w, did)), at
            read = self._everywhere(one)
            ok = {n: x for n, x in read.items() if not isinstance(x, Exception)}
            if not ok or (len(ok) < len(read) and restored):
                # after a database restore a payment made before may be missing here: then every network must answer first
                raise WalletError(503, "networks_unavailable", "not every network could be read" if ok else "no network could be read")
            assets = [a for rows, *_ in ok.values() for *_, a in rows if a]
            p = spendable.plan(float(Decimal(cents).scaleb(-6)), assets, json.loads(w["spend_order"]))
            if not p.approved and len(ok) < len(read):       # the money may be where we couldn't look: that is no answer
                raise WalletError(503, "networks_unavailable", "not every network could be read, and those that could don't have enough")
            return ok, p
        read, p = look(ended)
        for n, (_, paid, _) in read.items():
            if paid:                                         # made before and its record lost: it is paid, not made again
                if old:
                    raise WalletError(503, "networks_unavailable", "the network says two things about this payment; ask again in a minute")
                return self._found(w, reference, n, cents, to)
        if old and not self._deep(*old):
            read = {n: x for n, x in read.items() if n == old[0]["network"]}    # on another network only when it can't come back here any more
            p = spendable.plan(float(Decimal(cents).scaleb(-6)), [a for rows, *_ in read.values() for *_, a in rows if a], json.loads(w["spend_order"]))
        if not p.approved:                                   # money that has left already must not count as promised too
            landed, unread = self._landed(wallet_id)
            if landed and not old:
                read, p = look({**landed, **ended})
            if unread and not p.approved:
                raise WalletError(503, "networks_unavailable", "it can't be read whether an earlier payment has left already; try again")
        if not p.approved:
            idle = [replace(a, sold=0.0) for rows, *_ in read.values() for *_, a in rows if a]
            return no("over_daily_limit" if "over_daily_limit" in why.values() else
                      "not_connected" if self._is_connected(w) and len(why) == len(read) else
                      "market_busy" if spendable.plan(float(Decimal(cents).scaleb(-6)), idle, json.loads(w["spend_order"])).approved else p.reason)
        assets = [a for rows, *_ in read.values() for *_, a in rows if a]
        last, tries = (p.reason or "insufficient_funds", ""), 0
        dollars, order = float(Decimal(cents).scaleb(-6)), json.loads(w["spend_order"])
        # a sale can be refused after all, and it isn't said which one: then without each of them in turn, then without that network
        queue: list[frozenset[tuple[str, str]]] = [frozenset()]
        seen: set[frozenset[tuple[str, str]]] = set()
        alone = False
        while queue and tries < TRIES:
            without = queue.pop(0)
            if without in seen:
                continue
            seen.add(without)

            p = spendable.plan(dollars, [a for a in assets if (a.network, a.token) not in without], order)
            if not alone and any(u.sell and u.covers > ALONE * u.asset.depth for u in p.uses):
                # one at a time where payments could take each other's market: every market this wallet could need, in one order
                alone = True
                for k in sorted({(a.network, a.pool) for a in assets if a.pool and min(dollars, a.amount * a.price) > ALONE * a.depth}):
                    c.advisory_lock("wallet-sale:" + ":".join(k))
                selling = self._selling(set(ended))
                assets = [replace(a, sold=selling.get((a.network, a.pool), 0.0)) for a in assets]
                p = spendable.plan(dollars, [a for a in assets if (a.network, a.token) not in without], order)
            if not p.approved:
                continue
            tries += 1
            unit = 10 ** int(self._network(p.network)["usdc_decimals"])
            lost = sum(u.worth - u.covers for u in p.uses if u.sell)
            if self._is_connected(w) and cents * unit // 10**6 + math.ceil(lost * unit) > room_for[p.network]:
                last = ("over_daily_limit", "")              # what a sale may lose counts against it too
            else:
                try:
                    return self._pay(w, read, p, did, cents, amount, reference, to, old[0] if old else None)
                except GatewayError as exc:
                    if self._made(w, p.network, did):
                        return self._found(w, reference, p.network, cents, to)
                    last = ("refused_by_network", str(exc))
                    logger.warning("wallet %s: a payment on %s was refused: %s", wallet_id, p.network, str(exc)[:200])
            queue += [without | {(p.network, u.asset.token)} for u in p.uses if u.sell]
            queue.append(without | {(a.network, a.token) for a in assets if a.network == p.network})
        if last[0] == "insufficient_funds" and any(a.sold for a in assets) and spendable.plan(dollars, [replace(a, sold=0.0) for a in assets], order).approved:
            last = ("market_busy", "")                       # the owner has it: others are selling the same coin right now
        return no(*last)

    def _selling(self, but: set[str]) -> dict[tuple[str, str], float]:
        """Dollars that payments are selling right now, or just sold, into each network's market for a coin: the prices we
        have don't know of them yet."""
        out: dict[tuple[str, str], float] = {}
        since = (datetime.now(UTC) - timedelta(seconds=JUST)).isoformat()
        known = getattr(self.gw, "known", {})
        c = current_connection()
        who = c.fetchone("SELECT current_setting('cri.tenant_id', true) AS t") if c.dialect == "postgres" else None
        c.set_tenant("*")                                    # sums of every partner's sales: a partner sees only that a market takes less
        try:
            rows = c.fetchall("SELECT tx_id, network, details, status, updated_at FROM wallet_transactions WHERE type='debit' AND (status='submitted' OR "
                              "(status='confirmed' AND updated_at>%s))", (since,))
        finally:
            if who:
                c.set_tenant(who["t"])
        for r in rows:
            x = json.loads(r["details"])
            for u in x.get("uses") or [] if r["tx_id"] not in but and not x.get("waiting") else []:
                if u.get("pool"):
                    k = (r["network"], u["pool"])
                    if r["status"] == "confirmed" and k in known and datetime.fromisoformat(str(r["updated_at"])).timestamp() < float(known[k]["at"]):
                        continue
                    out[k] = out.get(k, 0.0) + float(u["worth_usd"])
        return out

    def _made(self, w: dict[str, Any], network: str, did: bytes) -> bool:
        """Whether the wallet itself says it made this payment. One still on its way is no answer yet."""
        at, asked = self._contract(w, network), self._debited(w, did)
        if self._ask(network, lambda: self.gw.says(network, at, asked)):
            return True
        if self._ask(network, lambda: self.gw.says(network, at, asked, "pending")):
            raise WalletError(503, "networks_unavailable", "this payment is being made already; ask again in a minute")
        return False

    def _on_the_way(self, w: dict[str, Any], network: str, landed: set[str]) -> int:
        """USDC units of a connected wallet's payments that its daily limit on the network doesn't show yet."""
        rows = current_connection().fetchall("SELECT tx_id, amount, details FROM wallet_transactions WHERE wallet_id=%s AND network=%s AND type='debit' AND "
                                             "status='submitted'", (w["wallet_id"], network))
        rows = [r for r in rows if r["tx_id"] not in landed]
        lost = sum(float(u.get("worth_usd") or 0) - float(u["covers_usd"]) for r in rows for u in json.loads(r["details"]).get("uses") or [] if u.get("pool"))
        unit = 10 ** int(self._network(network)["usdc_decimals"])
        return sum(int(r["amount"]) for r in rows) * unit // 10**6 + math.ceil(max(0.0, lost) * unit)      # what sales may lose counts too

    def _pay(self, w: dict[str, Any], read: dict[str, Any], p: spendable.Plan, did: bytes, cents: int, amount: str, reference: str,
             to: str | None, old: dict[str, Any] | None = None) -> dict[str, Any]:
        """Sign, record and send what was planned. GatewayError: the contract refused it, and nothing was recorded.
        ``old``: this payment's transaction that was turned back, whose place this one takes."""
        c, d = current_connection(), self._network(p.network)
        dest = _address(to, "to") if to else d["master"]
        out = cents * 10 ** int(d["usdc_decimals"]) // 10**6
        if not self._is_connected(w):
            self._ensure_deployed(w, p.network)
        free = {t["token"].lower(): f for t, _, f, _ in read[p.network][0]}
        from_usdc = min(out, free.get(d["usdc"].lower(), 0)) if self._is_connected(w) else out
        sales, claims = [], {d["usdc"]: str(from_usdc)}
        for u in p.uses:
            if u.sell:
                dec = self.gw.decimals(p.network, u.asset.token)
                # the plan is in floating point: never more than there is
                units = min(math.ceil(Decimal(repr(u.sell)).scaleb(dec, EXACT)), free[u.asset.token.lower()])
                token = d["wrapped_native"] if u.asset.token == chain.NATIVE else u.asset.token
                least = int(Decimal(repr(u.covers)).scaleb(int(d["usdc_decimals"]), EXACT))       # nobody can squeeze a sale under what it must cover
                sales.append({"token": token, "amount_in": units, "min_out": least, **self.gw.route(p.network, token, units)})
                claims[u.asset.token] = str(units)
        data = (chain.connected_debit_calldata(did, w["address"], dest, out, from_usdc, sales) if self._is_connected(w)
                else chain.debit_calldata(did, dest, out, sales))
        sent = self._sign(p.network, self._contract(w, p.network), data, read[p.network][2])
        details: dict[str, Any] = {"uses": [{"symbol": u.asset.symbol, "covers_usd": round(u.covers, 6), "sold": u.sell,
                                             **({"pool": u.asset.pool, "worth_usd": round(u.worth, 6)} if u.sell else {})} for u in p.uses],
                                   "claims": claims, "sure": not sales and not self._is_connected(w) and self._settled_money(w, p.network, read[p.network][2], out)}
        if old:
            was = json.loads(old["details"])
            details |= {"sent": sent[2], "tries": int(was.get("tries") or 1) + 1, "earlier": [*(was.get("earlier") or []), *_hashes(old)]}
            if not c.execute("UPDATE wallet_transactions SET network=%s, token=%s, details=%s, sender=%s, nonce=%s, raw_tx=%s, tx_hash=%s, updated_at=%s "
                             "WHERE tx_id=%s AND status='submitted' AND tx_hash=%s",
                             (p.network, d["usdc"], json.dumps(details, sort_keys=True), sent[0], sent[1].nonce, sent[1].raw, sent[1].tx_hash, _now(),
                              old["tx_id"], old["tx_hash"])).rowcount:
                raise RuntimeError("another pass has this payment")          # and nothing of this one stays
            self._send(p.network, sent)
            return self.tx_view(c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (old["tx_id"],)))      # type: ignore[arg-type]
        tx = self._record(w, "debit", "submitted", reference, p.network, d["usdc"], cents, dest, details, sent=sent)
        self._send(p.network, sent)
        row = c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx,))
        assert row is not None
        self._event(row, "wallet.debit.submitted")
        append_audit("wallet_debit", {"wallet_id": w["wallet_id"], "tx_id": tx, "amount": amount, "reference": reference, "to": dest},
                     tenant_id=w["tenant_id"])
        return self.tx_view(row)

    def _settled_money(self, w: dict[str, Any], network: str, at: int | None, out: int) -> bool:
        """The dollars for this payment are there in blocks that the network won't take back. ``at``: the block they were read
        at; None: from what is remembered, which is settled already."""
        if at is None:
            return True
        usdc = self._network(network)["usdc"]
        try:
            promised = self._promised(w, network).get(usdc.lower(), 0)        # before the floor, as in ``_quick``
            block = max(self._floor(w, network), at - self.gw.depth(network))
            have = self._ask(network, lambda: self.gw.balance(network, usdc, w["address"], block))
        except Exception:  # noqa: BLE001 - then it isn't sure
            return False
        return bool(have - promised >= out)

    def _found(self, w: dict[str, Any], reference: str, network: str, cents: int, to: str | None) -> dict[str, Any]:
        d = self._network(network)
        did, user = chain.debit_id(w["wallet_id"], reference), [w["address"]] if self._is_connected(w) else []
        paid = self._ask(network, lambda: self.gw.paid(network, self._contract(w, network), did, *user))
        paid = paid * 10**6 // 10 ** int(d["usdc_decimals"])
        if paid != cents:                                    # said, not recorded: the caller has the wrong amount
            raise WalletError(409, "reference_reused", f"this reference has already paid {_text(paid, 6)} dollars")
        tx = self._record(w, "debit", "confirmed", reference, network, d["usdc"], cents, to or d["master"],
                          {"block": self.gw.at(network, 0)}, reason="found_on_chain")
        row = current_connection().fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx,))
        assert row is not None
        self._event(row, "wallet.debit.confirmed")
        return self.tx_view(row)

    def _landed(self, wallet_id: str) -> tuple[dict[str, tuple[str, int]], bool]:
        """This wallet's submitted transactions that are in a block already: its network and number. And whether one
        couldn't be read."""
        out: dict[str, tuple[str, int]] = {}
        unread = False
        for r in current_connection().fetchall("SELECT tx_id, network, tx_hash, details FROM wallet_transactions WHERE wallet_id=%s AND "
                                               "status='submitted' AND type<>'create'", (wallet_id,)):
            try:
                if block := self._ask(r["network"], lambda r=r: max(self.gw.mined(r["network"], h) for h in _hashes(r))):    # type: ignore[misc]
                    out[r["tx_id"]] = (r["network"], block)
            except Exception:  # noqa: BLE001 - then it counts as promised
                unread = True
        return out, unread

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
        if self._is_connected(w):
            raise WalletError(422, "not_ours", "this wallet is the user's own: they send from it themselves")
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
        bad = current_connection().fetchone("SELECT COUNT(*) AS n FROM wallet_transactions WHERE wallet_id=%s AND type='transfer' AND raw_tx<>'' "
                                            "AND (status='submitted' OR (status='failed' AND updated_at>%s))",
                                            (w["wallet_id"], (datetime.now(UTC) - timedelta(hours=1)).isoformat()))
        if bad and bad["n"] >= MOST_FAILED:
            raise WalletError(429, "too_many_transfers", "several transfers of this wallet are on their way or have just failed; try again later")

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
        _, free, at = self._free(w, r["network"], r["token"])
        if amount > free:
            raise WalletError(409, "insufficient_funds", "not enough of this token is free")
        data = chain.transfer_calldata(r["token"], amount, r["counterparty"], int(x["nonce"]), int(x["deadline"]),
                                       bytes.fromhex(signature[2:]))
        try:
            sent = self._sign(r["network"], w["address"], data, at)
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
                **({"guaranteed": r["status"] == "confirmed" or (r["status"] == "submitted" and bool(x.get("sure")))} if r["type"] == "debit" else {}),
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
        if _restored():                                      # what we remember of balances may be from another time
            with db.transaction("*") as c:
                c.execute("DELETE FROM wallet_known", ())
        hub = hubwatch.watch(self.gw, db, self._hub_reads)   # first: nothing else may keep these from being told
        settled, seen = self.reconcile(db), self.scan(db)
        self._refresh(db)
        return settled, {**seen, **{k: v for k, v in hub.items() if v}}

    def _load_prices(self) -> None:
        if any(d.get("sell") for d in self.gw.networks().values()):
            self.gw.known = prices.latest()

    def _done_view(self, r: dict[str, Any]) -> tuple[str, bytes, bytes | None] | None:
        """What the wallet itself can say about this transaction: that it was made, and that its owner voided it."""
        if r["type"] == "debit":
            return self._contract(r, r["network"]), self._debited(r, chain.debit_id(r["wallet_id"], r["reference"])), None
        if r["type"] == "transfer":
            nonce = int(json.loads(r["details"])["nonce"])
            return r["address"], chain.used_nonce_calldata(nonce), chain.voided_calldata(nonce)
        return None

    def _side_by_side(self, groups: dict[str, Any], f: Any) -> list[Any]:
        """``f(name, item, until)`` for each network at once, so that one that hangs takes nothing from the others."""
        until = time.monotonic() + PASS_TIME
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(groups)))) as pool:
            return list(pool.map(lambda x: f(x[0], x[1], until), groups.items()))

    def reconcile(self, db: Any) -> dict[str, int]:
        """Settles every submitted transaction from what the chain says, and looks once more, for a day, at those that
        failed. One transaction's or one network's trouble is counted and stops nothing else."""
        out = {"confirmed": 0, "failed": 0, "open": 0, "unread": 0}
        with db.transaction("*") as c:
            rows = c.fetchall("SELECT t.*, w.address, w.kind FROM wallet_transactions t JOIN wallet_accounts w ON w.wallet_id=t.wallet_id "
                              "WHERE t.status='submitted' OR (t.status='failed' AND t.raw_tx<>'' AND (t.updated_at>%s OR "
                              "(t.reason='key_replaced' AND t.updated_at>%s))) "
                              "ORDER BY t.network, t.status DESC, t.nonce", ((datetime.now(UTC) - timedelta(days=1)).isoformat(),
                                                                          (datetime.now(UTC) - timedelta(days=30)).isoformat()))
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            groups.setdefault(r["network"], []).append(r)
        for state in (s for states in self._side_by_side(groups, lambda n, rs, until: self._settle_all(db, n, rs, until)) for s in states):
            out[state] += 1
        return out

    def _settle_all(self, db: Any, network: str, rows: list[dict[str, Any]], until: float) -> list[str]:
        """One network's, in the order of their numbers. After two failures in a row the rest waits for the next pass."""
        out: list[str] = []
        upto: dict[str, tuple[int, int]] = {}
        in_line: set[str] = set()                            # senders whose first open transaction was seen
        failures = 0
        for r in rows:
            if failures >= 2 or time.monotonic() > until:
                out.append("unread")
                continue
            try:
                if r["sender"] not in upto:
                    upto[r["sender"]] = self.gw.settled(network, r["sender"])
                state, failures = self._settle(db, r, upto[r["sender"]], in_line), 0
            except Exception:
                in_line.add(r["sender"])                     # unread, not absent: nothing after it is first
                logger.warning("wallet transaction %s on %s not settled", r["tx_id"], network, exc_info=True)
                state, failures = "unread", failures + 1
            if state:
                out.append(state)
        return out

    def _settle(self, db: Any, r: dict[str, Any], upto: tuple[int, int], in_line: set[str]) -> str | None:
        state, reason = self.gw.outcome(r["network"], _hashes(r), int(r["nonce"]), upto, self._done_view(r)), ""
        if r["status"] == "failed":
            if state != "confirmed":
                return None
        elif state == "gone":                                # a node may still be behind: not said until it surely isn't
            state = "failed" if _age(r["updated_at"]) > GONE_AFTER else "open"
        elif state == "open" and r["sender"] != self.gw.operator() and self.gw.never(r["network"], r["sender"], upto[0], self._done_view(r)):
            state, reason = "failed", "key_replaced"         # and taken off the hub's list; its number is filled if it is ever used again
        elif state == "open":
            first = r["sender"] not in in_line
            in_line.add(r["sender"])
            self._again(db, r, first)
        elif state == "failed" and self._replan(db, r, upto[0]):
            return "open"
        if state == "failed" and r["type"] == "debit" and r["status"] == "submitted" and (there := self._made_elsewhere(db, r)):
            return there
        if state not in ("confirmed", "failed"):
            return state
        with db.transaction("*") as c:
            now = _now()
            details = json.dumps({**json.loads(r["details"]), "block": upto[0]}, sort_keys=True)       # ``_floor``
            n = c.execute("UPDATE wallet_transactions SET status=%s, reason=%s, updated_at=%s, details=%s WHERE tx_id=%s AND status=%s AND tx_hash=%s",
                          (state, reason, now, details, r["tx_id"], r["status"], r["tx_hash"])).rowcount    # what was judged, not what another pass sent since
            if n:                                            # its set-up too: a balance from before that block counts as old
                self._touched.add((r["wallet_id"], r["network"]))
            if n and r["reference"].startswith("connect:") and r["type"] == "create":
                self._event({**r, "status": state, "reason": reason, "updated_at": now}, f"wallet.connection.{state}")
            if n and r["type"] != "create":
                self._event({**r, "status": state, "reason": reason, "updated_at": now}, f"wallet.{r['type']}.{state}")
        return state

    def _deep(self, r: dict[str, Any], block: int) -> bool:
        """The transaction that was turned back is in a block so old that the network won't take it back. Under whichever of
        its hashes; a node that doesn't know it says nothing."""
        n = r["network"]
        mined = self._ask(n, lambda: max(self.gw.mined(n, h) for h in _hashes(r)))
        return bool(mined and block - mined >= DEEP * self.gw.depth(n))

    def _made_elsewhere(self, db: Any, r: dict[str, Any]) -> str | None:
        """Before a payment is called failed: a restored database may not know that it was made again on another network. One
        that can't be read keeps this payment open, and holds up no other."""
        with db.transaction("*"):
            w = self._row(r["wallet_id"], None)
        did = chain.debit_id(r["wallet_id"], r["reference"])
        for n, d in self.gw.networks().items():
            at = self._contract(w, n)
            if n == r["network"] or not at:
                continue
            try:
                if not self.gw.says(n, at, self._debited(w, did)):
                    continue
                block = self.gw.head(n) - self.gw.depth(n)
                if not self.gw.says(n, at, self._debited(w, did), hex(block)):
                    return "open"                            # in a block that is too new to be told
            except Exception as exc:  # noqa: BLE001 - not known yet, so not failed yet
                logger.warning("payment %s: it can't be read whether it was made on %s: %s", r["tx_id"], n, str(exc)[:200])
                return "open"
            with db.transaction("*") as c:                   # the transaction itself is unknown: its hash and number were the other network's
                now, x = _now(), json.loads(r["details"])
                x = {**x, "block": block, "earlier": [*(x.get("earlier") or []), *_hashes(r)]}
                x.pop("sent", None)
                if c.execute("UPDATE wallet_transactions SET status='confirmed', reason='found_on_chain', network=%s, token=%s, details=%s, sender='', nonce=NULL, "
                             "raw_tx='', tx_hash='', updated_at=%s WHERE tx_id=%s AND status='submitted' AND tx_hash=%s",
                             (n, d["usdc"], json.dumps(x, sort_keys=True), now, r["tx_id"], r["tx_hash"])).rowcount:
                    self._event({**r, "status": "confirmed", "reason": "found_on_chain", "network": n, "token": d["usdc"], "tx_hash": "", "updated_at": now},
                                "wallet.debit.confirmed")
            return "confirmed"
        return None

    def _replan(self, db: Any, r: dict[str, Any], block: int) -> bool:
        """A payment that sells a coin can be turned back in the block: the market moved in the seconds in between, or its
        price got too old while it waited. It is in a block, so it can never be made any more; the same payment is planned
        again from what the owner has now. True: it is on its way again, or it couldn't be read."""
        x = json.loads(r["details"])
        if r["type"] != "debit" or _restored() or not any(u.get("pool") for u in x.get("uses") or []) or int(x.get("tries") or 1) >= REPLANS \
                or _age(r["created_at"]) > REPLAN_FOR:
            return False
        try:
            with db.transaction("*"):
                w = self._row(r["wallet_id"], None, lock=True)
                row = current_connection().fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (r["tx_id"],))
                if row is None or row["status"] != "submitted" or row["tx_hash"] != r["tx_hash"]:
                    return True                              # another pass has it
                cents = int(r["amount"])
                try:
                    self._decide(w, chain.debit_id(w["wallet_id"], r["reference"]), cents, _text(cents, 6), r["reference"], r["counterparty"], (row, block))
                except WalletError as exc:                   # a network didn't answer, or the wallet is being set up there, which must stay ordered
                    logger.warning("payment %s was turned back and not planned again yet: %s", r["tx_id"], exc)
                    return True
            logger.warning("payment %s was turned back on %s and is on its way again", r["tx_id"], r["network"])
        except CannotPay as exc:                             # not now: a coin that just moved has no price for a while
            logger.warning("payment %s was turned back on %s, and can't be made again yet: %s", r["tx_id"], r["network"], exc)
            with db.transaction("*") as c:                   # it sells nothing meanwhile: others can use that market
                c.execute("UPDATE wallet_transactions SET details=%s WHERE tx_id=%s AND status='submitted' AND tx_hash=%s",
                          (json.dumps({**x, "waiting": True}, sort_keys=True), r["tx_id"], r["tx_hash"]))
        return True

    def _holes(self, db: Any, network: str, sender: str, first: int, end: int) -> list[int]:
        """Numbers in this range that no transaction of ours has, or will have: looked up while nobody can take one."""
        if _restored():                                      # what is missing here may be a payment we lost sight of
            return []
        with db.transaction("*") as c:
            c.advisory_lock(f"wallet-operator:{network}")
            used = {int(r["nonce"]) for r in c.fetchall("SELECT nonce FROM wallet_transactions WHERE network=%s AND sender=%s AND nonce>=%s AND nonce<%s "
                                                              "AND reason<>'key_replaced'",
                                                        (network, sender, first, end))}
        return [n for n in range(first, end) if n not in used][:5]

    def _again(self, db: Any, r: dict[str, Any], first: bool) -> None:
        """Sent once more. The first in line, if it has waited too long, at a higher price: everything waits behind it."""
        x = json.loads(r["details"])
        sent = x.get("sent")
        if not first or not sent or r["sender"] != self.gw.operator() or _age(r["updated_at"]) < STUCK_AFTER or self.gw.mined(r["network"], r["tx_hash"]):
            self._broadcast(r["network"], r["raw_tx"])
            return
        logger.error("a wallet transaction on %s has waited %d s and %d prices; everything on that network waits behind it",
                     r["network"], _age(r["updated_at"]), len(sent["hashes"]))
        there = self.gw.count(r["network"], "latest")
        if there < int(r["nonce"]):
            for nonce in self._holes(db, r["network"], r["sender"], there, int(r["nonce"])):
                self.gw.fill(r["network"], nonce)
            return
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
        for part in self._side_by_side({n: None for n in self.gw.networks()}, lambda n, _, until: self._scan_network(db, n, until)):
            for k, v in part.items():
                out[k] += v
        return out

    def _scan_network(self, db: Any, n: str, until: float) -> dict[str, int]:
        out: dict[str, int] = {"deposits": 0, "sweeps": 0, "unread": 0}
        got: list[str] = []
        try:
            for again in (False, True):
                for _ in range(SCAN_ROUNDS):
                    if time.monotonic() > until or not self._scan_one(db, n, out, got, again):
                        break
            self._failures[n] = 0
            self._try_missed(db, n, out, got)
            self._coins(db, n, until, out, got)
        except Exception as exc:  # noqa: BLE001 - this network's trouble, not the others'
            self._failures[n] = self._failures.get(n, 0) + 1
            size = self._range.get(n, SCAN_BLOCKS)
            if _too_much(exc):                               # less next time, and that size not again for a while
                self._refused[n] = (size, time.time())
            if _too_much(exc) or self._failures[n] >= 3:     # providers word it in many ways, "timeout" among them
                self._range[n] = max(1, size // 2)
            logger.warning("deposits on %s not read, %d blocks at a time from now: %s", n, self._range.get(n, SCAN_BLOCKS), str(exc)[:200])
            out["unread"] += 1
        for wallet_id in dict.fromkeys(got):                 # ready before the first payment
            try:
                with db.transaction("*"):
                    try:
                        self._ensure_deployed(self._row(wallet_id, None, lock=True), n)
                    except WalletError:
                        pass                                # under way
            except Exception as exc:  # noqa: BLE001 - tried again when it is needed
                logger.warning("wallet %s not set up on %s yet: %s", wallet_id, n, str(exc)[:200])
        out["sweeps"] = self._sweep(db, n, until)
        return out

    def _scan_one(self, db: Any, n: str, out: dict[str, int], got: list[str], again: bool = False) -> bool:
        """The next range of blocks. True if there is more to read. ``again``: the second look, much later, which has a
        place of its own in the table."""
        size, d, key = self._range.get(n, SCAN_BLOCKS), self._network(n), f"{n}:again" if again else n
        if "start_block" not in d:
            raise NotSetUp(f"the record of {n} has no start_block: deposits made before now would be missed")
        head = self.gw.head(n) - self.gw.depth(n) * (AGAIN if again else 1)
        with db.transaction("*") as c:                       # the wallets after the head: one made since can't have been paid before it
            at = c.fetchone("SELECT block FROM wallet_scan WHERE network=%s", (key,))
            ours = {r["address"].lower(): r for r in c.fetchall("SELECT * FROM wallet_accounts WHERE kind<>'connected'")}
        if not ours:
            return False
        before = int(at["block"]) if at else None
        first = before + 1 if before is not None else int(d["start_block"])
        last = min(head, first + size - 1)
        if last < first:
            return False
        found = self._read(db, n, [r["address"] for r in ours.values()], first, last)
        with db.transaction("*") as c:
            c.advisory_lock(f"wallet-scan:{key}")
            at = c.fetchone("SELECT block FROM wallet_scan WHERE network=%s", (key,))
            if (int(at["block"]) if at else None) != before:
                return False                                 # another pass did this range
            self._store(n, found, ours, out, got)
            c.execute("INSERT INTO wallet_scan (network, block) VALUES (%s,%s) ON CONFLICT (network) DO UPDATE SET block=excluded.block", (key, last))
            known = c.fetchall("SELECT * FROM wallet_transactions WHERE network=%s AND type='deposit' AND status='confirmed' AND tx_hash<>'' AND created_at>%s",
                               (n, (datetime.now(UTC) - timedelta(days=1)).isoformat())) if again else []
        here = {x["tx_hash"] for x in found}
        for r in known:
            block = int(json.loads(r["details"]).get("block") or 0)
            if r["tx_id"] in self._gone or (first <= block <= last and r["tx_hash"] not in here):
                self._still_there(db, n, r)
        refused, when = self._refused.get(n, (SCAN_BLOCKS + 1, 0.0))
        if size * 2 < refused or time.time() - when > 600:                    # ten minutes later it may have been a bad moment only
            self._range[n] = min(SCAN_BLOCKS, size * 2)
        return last < head

    def _store(self, n: str, found: list[dict[str, Any]], ours: dict[str, dict[str, Any]], out: dict[str, int], got: list[str]) -> None:
        logs: dict[str, set[int]] = {}
        for x in found:
            logs.setdefault(x["tx_hash"], set()).add(int(x["log"]))
        for x in found:
            w = ours[x["to"].lower()]
            sender = ours.get(x["from"].lower())
            if self._deposit(w, n, x, logs[x["tx_hash"]], bool(sender and sender["parent_id"] == w["wallet_id"])):
                out["deposits"] += 1
                least = self._least(n, x["token"])
                if least is not None and x["amount"] >= least:
                    got.append(w["wallet_id"])

    def _read(self, db: Any, n: str, wallets: list[str], first: int, last: int) -> list[dict[str, Any]]:
        """The deposits in these blocks. A single block that the provider refuses is asked for in small questions, and if it
        refuses those too set aside, to be tried again: everything after it would wait for it."""
        try:
            return self.gw.deposits(n, wallets, first, last)
        except Exception as exc:
            if first != last or not (_too_much(exc) or self._failures.get(n, 0) >= 3):
                raise
            try:
                return self.gw.deposits(n, wallets, first, last, small=True)
            except Exception as still:  # noqa: BLE001 - told below
                if not _too_much(still):                     # whatever it calls it: if it gives the next block, it is this one
                    self.gw.deposits(n, wallets, first + 1, first + 1, small=True)
                logger.error("block %d of %s was NOT read for deposits: its provider refuses it: %s", first, n, str(still)[:200])
                with db.transaction("*") as c:
                    c.execute("INSERT INTO wallet_scan (network, block) VALUES (%s,%s) ON CONFLICT (network) DO NOTHING", (f"{n}:missed:{first}", first))
                return []

    def _try_missed(self, db: Any, n: str, out: dict[str, int], got: list[str]) -> None:
        """One of the blocks set aside, now and then, until its provider gives it."""
        if time.time() - self._missed.get(n, 0.0) < MISSED_EVERY:
            return
        with db.transaction("*") as c:
            rows = c.fetchall("SELECT network, block FROM wallet_scan WHERE network LIKE %s", (f"{n}:missed:%",))
            ours = {r["address"].lower(): r for r in c.fetchall("SELECT * FROM wallet_accounts WHERE kind<>'connected'")}
        if not rows:
            return
        self._missed[n] = time.time()
        r = secrets.choice(rows)
        try:
            found = self.gw.deposits(n, [x["address"] for x in ours.values()], int(r["block"]), int(r["block"]), small=True)
        except Exception as exc:  # noqa: BLE001 - it stays on the list
            logger.error("%d blocks of %s still not read for deposits: %s", len(rows), n, str(exc)[:200])
            return
        with db.transaction("*") as c:
            self._store(n, found, ours, out, got)
            c.execute("DELETE FROM wallet_scan WHERE network=%s", (r["network"],))

    def _still_there(self, db: Any, n: str, r: dict[str, Any]) -> None:
        """A deposit that the second look didn't find. A node far behind finds nothing either, so it is looked for by
        itself, pass after pass for half an hour, before anything is said."""
        if self.gw.mined(n, r["tx_hash"]):
            self._gone.pop(r["tx_id"], None)
            return
        if time.time() - self._gone.setdefault(r["tx_id"], time.time()) > GONE_FOR:
            self._taken_back(db, r)
            self._gone.pop(r["tx_id"], None)

    def _taken_back(self, db: Any, r: dict[str, Any]) -> None:
        """The network took back the block that a deposit was in, and didn't put it in another."""
        logger.error("deposit %s on %s is not on the network any more", r["tx_id"], r["network"])
        with db.transaction("*") as c:
            now = _now()
            if c.execute("UPDATE wallet_transactions SET status='failed', reason='taken_back_by_network', updated_at=%s WHERE tx_id=%s AND "
                         "status='confirmed'", (now, r["tx_id"])).rowcount:
                c.execute("DELETE FROM wallet_known WHERE wallet_id=%s", (r["wallet_id"],))
                self._event({**r, "status": "failed", "reason": "taken_back_by_network", "updated_at": now}, "wallet.deposit.failed")

    def _least(self, network: str, token: str) -> int | None:
        """Less than this doesn't pay for a new contract or a sweep: a dollar of USDC, or what the network's record says.
        None: nobody has said what this token is worth, so no gas is spent on it."""
        d = self._network(network)
        t: dict[str, Any] = next((t for t in d["tokens"] if t["token"].lower() == token.lower()), {})
        if t.get("least"):
            return int(t["least"])
        return 10 ** int(d["usdc_decimals"]) if token.lower() == d["usdc"].lower() else None

    def _deposit(self, w: dict[str, Any], network: str, x: dict[str, Any], logs: set[int], from_child: bool) -> int:
        ref = f"{network}:{x['tx_hash']}:{x['log']}"
        c = current_connection()
        if x["amount"] == 0 or c.fetchone("SELECT 1 FROM wallet_transactions WHERE wallet_id=%s AND type='deposit' AND reference=%s",
                                          (w["wallet_id"], ref)):
            return 0
        listed = {t["token"].lower(): int(t["decimals"]) for t in self._network(network)["tokens"]}
        dec = listed.get(x["token"].lower())
        if dec is None:
            return 0                                        # anyone can send junk tokens: only listed ones are recorded
        if self._in_first_look(w, network, x["token"], int(x["block"])):
            return 0
        if c.fetchone("SELECT 1 FROM wallet_transactions WHERE wallet_id=%s AND network=%s AND type='debit' AND details LIKE %s",
                      (w["wallet_id"], network, f"%{x['tx_hash']}%")):
            return 0                                        # what a sale for a payment brought, on its way through: nobody paid it in
        for old in c.fetchall("SELECT tx_id, reference FROM wallet_transactions WHERE wallet_id=%s AND type='deposit' AND tx_hash=%s AND token=%s "
                              "AND amount=%s", (w["wallet_id"], x["tx_hash"], x["token"], str(x["amount"]))):
            if int(old["reference"].rsplit(":", 1)[1]) not in logs:            # the same one, in another place of another block
                c.execute("UPDATE wallet_transactions SET reference=%s WHERE tx_id=%s", (ref, old["tx_id"]))
                return 0
        tx = self._record(w, "deposit", "confirmed", ref, network, x["token"], x["amount"], x["from"], {"decimals": dec, "block": x["block"]},
                          tx_hash=x["tx_hash"], reason="from_child" if from_child else "")
        self._touched.add((w["wallet_id"], network))
        row = c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx,))
        assert row is not None
        if not from_child:                                   # the partner heard of that money when it reached the child
            self._event(row, "wallet.deposit.confirmed")
        return 1

    _DUE = ("SELECT d.wallet_id, d.network, d.token, MAX(d.created_at) AS at FROM wallet_transactions d "
            "JOIN wallet_accounts w ON w.wallet_id=d.wallet_id WHERE w.auto_sweep=1 AND d.type='deposit' AND d.status='confirmed' AND NOT EXISTS "
            "(SELECT 1 FROM wallet_transactions s WHERE s.wallet_id=d.wallet_id AND s.type='sweep' AND s.network=d.network "
            "AND s.token=d.token AND s.status IN ('submitted','confirmed') AND s.created_at>=d.created_at) {} "
            "GROUP BY d.wallet_id, d.network, d.token")

    def _sweep(self, db: Any, network: str, until: float) -> int:
        """Every deposit into a sweeping child that hasn't been followed by a sweep of that token."""
        n = 0
        with db.transaction("*") as c:
            due = c.fetchall(self._DUE.format("AND d.network=%s"), (network,))
        for r in due:
            k = (r["wallet_id"], network, r["token"])
            at, rests = self._resting.get(k, ("", 0.0))
            if time.monotonic() > until or (at == str(r["at"]) and time.time() < rests):
                continue
            try:
                with db.transaction("*") as c:
                    try:
                        w = self._row(r["wallet_id"], None, lock=True)
                        if c.fetchone(self._DUE.format("AND d.wallet_id=%s AND d.network=%s AND d.token=%s"), (r["wallet_id"], network, r["token"])):
                            sent = self._sweep_one(c, w, r)
                            n += sent
                            if not sent:                     # not worth it, or refused: not every minute
                                self._resting[k] = (str(r["at"]), time.time() + REST)
                    except WalletError:
                        pass                                 # being deployed: the next pass
            except Exception as exc:  # noqa: BLE001 - the next pass
                logger.warning("wallet %s not swept on %s: %s", r["wallet_id"], network, str(exc)[:200])
        return n

    def _sweep_one(self, c: Any, w: dict[str, Any], r: dict[str, Any]) -> int:
        least = self._least(r["network"], r["token"])
        if least is None:
            return 0
        balance, have, at = self._free(w, r["network"], r["token"])
        parent = self._row(w["parent_id"], w["tenant_id"])
        dec = next((int(t["decimals"]) for t in self._network(r["network"])["tokens"] if t["token"].lower() == r["token"].lower()), 18)
        if balance == 0:
            last = c.fetchone("SELECT MAX(created_at) AS at FROM wallet_transactions WHERE wallet_id=%s AND network=%s AND token=%s AND type='deposit'",
                              (w["wallet_id"], r["network"], r["token"]))
            if last and last["at"] and _age(last["at"]) > EMPTY_AFTER:        # spent: nothing to look for until the next deposit
                self._record(w, "sweep", "confirmed", f"s:{uuid.uuid4().hex}", r["network"], r["token"], 0, parent["address"],
                             {"decimals": dec}, reason="nothing_left")
        if have < max(1, least):
            return 0
        self._ensure_deployed(w, r["network"])
        try:
            sent = self._sign(r["network"], w["address"], chain.to_parent_calldata(r["token"], have), at)
        except GatewayError as exc:
            logger.error("wallet %s: its sweep on %s is refused: %s", w["wallet_id"], r["network"], str(exc)[:200])
            return 0
        self._record(w, "sweep", "submitted", f"s:{uuid.uuid4().hex}", r["network"], r["token"], have, parent["address"],
                     {"decimals": dec}, sent=sent)
        self._send(r["network"], sent)
        return 1


__all__ = ["WalletError", "Wallets"]
