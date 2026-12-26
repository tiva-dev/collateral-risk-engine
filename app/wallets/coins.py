"""Deposits that leave no log: a network's own coin, and whatever reached an address before its wallet was made here.

Both are seen in the balance only. A look at a balance is remembered with its block (``wallet_seen``); at the next look
the difference is a deposit, unless our own transactions explain it. Where they explain it only in part (a sale takes
wrapped coin first, and how much is not in our record) nothing is claimed: the balance is right, the entry is missing."""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from app.platform.db import current_connection
from app.wallets import chain

logger = logging.getLogger("cri.wallets")

LOOKS = 300                          # balances of the coin read in one pass on one network, the longest unseen first
FIRST = 200                          # wallets seen for the first time in one pass on one network, for each token


class CoinsMixin:
    """Part of ``Wallets``."""

    def _coins(self, db: Any, n: str, until: float, out: dict[str, int], got: list[str]) -> None:
        d = self._network(n)                                                                  # type: ignore[attr-defined]
        with db.transaction("*") as c:
            at = c.fetchone("SELECT block FROM wallet_scan WHERE network=%s", (n,))
            new: list[dict[str, Any]] = []
            for t in d["tokens"] if at else []:
                new += [{**r, "token": t["token"]} for r in c.fetchall(
                    "SELECT w.wallet_id FROM wallet_accounts w WHERE w.kind<>'connected' AND NOT EXISTS (SELECT 1 FROM wallet_seen s WHERE "
                    "s.wallet_id=w.wallet_id AND s.network=%s AND s.token=%s) ORDER BY w.created_at LIMIT %s", (n, t["token"], FIRST))]
            coin = c.fetchall("SELECT s.* FROM wallet_seen s WHERE s.network=%s AND s.token=%s ORDER BY s.block LIMIT %s", (n, chain.NATIVE, LOOKS))
        if at:                                               # up to where deposits were scanned, and no further: the scan does the rest
            jobs: list[tuple[dict[str, Any], int, int | None]] = [(r, int(at["block"]), None) for r in new]
            head = self.gw.head(n) - self.gw.depth(n) if coin else 0                          # type: ignore[attr-defined]
            jobs += [(r, head, int(r["block"])) for r in coin if head > int(r["block"])]
            for i in range(0, len(jobs), 16):
                if time.monotonic() > until:
                    return
                self._look(db, n, jobs[i:i + 16], out, got)

    def _look(self, db: Any, n: str, jobs: list[tuple[dict[str, Any], int, int | None]], out: dict[str, int], got: list[str]) -> None:
        with db.transaction("*"):
            wallets = [self._row(r["wallet_id"], None) for r, _, _ in jobs]                   # type: ignore[attr-defined]
        asked = {str(i): None for i in range(len(jobs))}

        def read(i: str, _: Any, until: float) -> int | None:
            r, block, _before = jobs[int(i)]
            try:
                return int(self.gw.balance(n, r["token"], wallets[int(i)]["address"], block))                          # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - this wallet at the next pass
                logger.info("balance of %s on %s not read: %s", r["wallet_id"], n, str(exc)[:200])
                return None
        for (r, block, before), w, have in zip(jobs, wallets, self._side_by_side(asked, read), strict=True):           # type: ignore[attr-defined]
            if have is None:
                continue
            with db.transaction("*") as c:
                came: int | None
                if before is None:
                    came = self._came_before(w, n, r["token"], block, have)
                    new = c.execute("INSERT INTO wallet_seen (wallet_id, tenant_id, network, token, units, block, first_block) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                                    "ON CONFLICT (wallet_id, network, token) DO NOTHING",
                                    (w["wallet_id"], w["tenant_id"], n, r["token"], str(have), block, block)).rowcount
                else:
                    came = self._came(w, n, before, int(r["units"]), block, have)
                    if came is None:
                        continue                             # one of ours is on its way: at the next pass
                    new = c.execute("UPDATE wallet_seen SET units=%s, block=%s WHERE wallet_id=%s AND network=%s AND token=%s AND block=%s",
                                    (str(have), block, w["wallet_id"], n, r["token"], before)).rowcount
                if new and came > 0:                         # not new: another pass did it
                    what = "coin" if before is not None else "before"
                    self._seen_deposit(w, n, r["token"], came, block, f"{n}:{what}:{r['token']}:{block}")
                    out["deposits"] += 1
                    least = self._least(n, r["token"])                                        # type: ignore[attr-defined]
                    if least is not None and came >= least:
                        got.append(w["wallet_id"])

    def _seen_deposit(self, w: dict[str, Any], n: str, token: str, amount: int, block: int, ref: str) -> None:
        dec = next(int(t["decimals"]) for t in self._network(n)["tokens"] if t["token"] == token)                      # type: ignore[attr-defined]
        tx = self._record(w, "deposit", "confirmed", ref, n, token, amount, "", {"decimals": dec, "block": block})     # type: ignore[attr-defined]
        self._touched.add((w["wallet_id"], n))                                                # type: ignore[attr-defined]
        self._event(current_connection().fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (tx,)), "wallet.deposit.confirmed")  # type: ignore[attr-defined]

    def _ours(self, w: dict[str, Any], n: str, token: str) -> list[dict[str, Any]]:
        """Our transactions that move this token in or out of the wallet, sent ones included."""
        return [r for r in current_connection().fetchall(
            "SELECT type, wallet_id, status, amount, token, tx_hash, details FROM wallet_transactions WHERE network=%s AND "
            "((wallet_id=%s AND type IN ('debit','transfer','sweep')) OR (type='sweep' AND counterparty=%s)) AND "
            "(status='submitted' OR (status='confirmed' AND tx_hash<>''))", (n, w["wallet_id"], w["address"]))
            if (token.lower() in {k.lower() for k in json.loads(r["details"]).get("claims") or {}} if r["type"] == "debit" else r["token"].lower() == token.lower())]

    def _came_before(self, w: dict[str, Any], n: str, token: str, block: int, have: int) -> int:
        """At the first look: what is there and in none of our records up to that block."""
        if self._ours(w, n, token):
            logger.info("wallet %s on %s was used before its first look: what came earlier has no entry", w["wallet_id"], n)
            return 0
        rows = current_connection().fetchall("SELECT amount, details FROM wallet_transactions WHERE wallet_id=%s AND network=%s AND lower(token)=%s AND type='deposit' "
                                             "AND status='confirmed'", (w["wallet_id"], n, token.lower()))
        return have - sum(int(r["amount"]) for r in rows if int(json.loads(r["details"]).get("block") or 0) <= block)

    def _came(self, w: dict[str, Any], n: str, before: int, had: int, block: int, have: int) -> int | None:
        """What came in between two looks at the coin. None: can't be said yet."""
        came = have - had
        for r in self._ours(w, n, chain.NATIVE):
            if r["status"] == "submitted":
                return None
            settled = int(json.loads(r["details"]).get("block") or 0)
            if settled <= before:
                continue
            if settled > block:
                return None
            sent = (json.loads(r["details"]).get("sent") or {}).get("hashes") or [r["tx_hash"]]
            mined = max(self.gw.mined(n, h) for h in sent)                                    # type: ignore[attr-defined]
            if 0 < mined <= before:
                continue
            if not mined or r["type"] == "debit":
                logger.info("wallet %s on %s: a sale of its coin and maybe a deposit between two looks", w["wallet_id"], n)
                return 0
            came += int(r["amount"]) if r["wallet_id"] == w["wallet_id"] else -int(r["amount"])
        return came

    def _in_first_look(self, w: dict[str, Any], n: str, token: str, block: int) -> bool:
        """The first look at this balance already had it (a block read again, or late)."""
        r = current_connection().fetchone("SELECT first_block FROM wallet_seen WHERE wallet_id=%s AND network=%s AND lower(token)=%s",
                                          (w["wallet_id"], n, token.lower()))
        return bool(r and block <= int(r["first_block"]))
