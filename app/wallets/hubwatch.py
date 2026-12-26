"""The hub's own changes, told to people. Whoever holds the owner's key can queue a change and wait; the delays help only if
someone hears of it in time (docs/product/TIVA_WALLETS.md). Every one is told, ours too: an unexpected one is the point."""
from __future__ import annotations

import json
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from app.onchain import evm

logger = logging.getLogger("cri.wallets")

LISTS = {"OperatorSet": "operator", "PriceSignerSet": "price signer", "DestinationSet": "destination", "AdapterSet": "sale route", "SellerSet": "seller"}
URGENT = "GuardianProposed"
EVENTS = {"GuardianProposed": "address,uint256", "GuardianSet": "address", "OwnershipTransferStarted": "address,address",
          "OwnershipTransferred": "address,address", "NewOwnerDropped": "", "ImplementationProposed": "address,uint64",
          "ImplementationActivated": "address", "ImplementationDropped": "address", "DailyLossLimitSet": "uint256,uint256",
          "AssetSet": "address,address,uint32,uint16,uint256", "AssetStopped": "address", "AssetResumed": "address", "AssetDropped": "address",
          "Opened": "address", **{n: "address,uint256,uint256" for n in LISTS}}
TOPICS = {"0x" + evm.keccak256(f"{n}({a})".encode()).hex(): n for n, a in EVENTS.items()}
BLOCKS, ROUNDS = 500, 8
LIMITED = 600                          # seconds before more blocks than a provider answers for are asked again
UNREAD, AGAIN = 900, 6 * 3_600        # seconds: when a hub nobody could read is told, and told again


def _words(name: str, log: dict[str, Any]) -> str:
    data = log["data"][2:]
    v = [*(t[2:] for t in log["topics"][1:]), *(data[i:i + 64] for i in range(0, len(data), 64))]
    who = evm.checksum("0x" + v[0][-40:]) if v else ""

    def at(i: int) -> str:
        t = int(v[i], 16)
        return datetime.fromtimestamp(t, UTC).strftime("%d %b %H:%M UTC") if 0 < t < 2**40 else "now"

    if name in LISTS:
        since, until = int(v[1], 16), int(v[2], 16)
        if since == until == 0:
            return f"{LISTS[name]} {who} taken off by the guardian, at once"
        return f"{LISTS[name]} {who} " + (f"added, works from {at(1)}" if until == 0 else f"taken off, from {at(2)}")
    if name == URGENT:
        return f"URGENT: a new guardian {who} was proposed, in place from {at(1)}. If nobody here did this, the owner's key is stolen"
    if name == "OwnershipTransferStarted":
        return f"URGENT: a new owner {evm.checksum('0x' + v[1][-40:])} was proposed. If nobody here did this, the owner's key is stolen"
    if name == "OwnershipTransferred":
        return f"the owner is now {evm.checksum('0x' + v[1][-40:])}"
    if name == "ImplementationProposed":
        return f"new wallet code {who} was proposed, for wallets made from {at(1)}"
    if name == "DailyLossLimitSet":
        return f"the daily loss limit was changed, from {at(1)}"
    if name == "AssetSet":
        return f"how {who} is priced was changed, from {at(4)}"
    return {"GuardianSet": f"the guardian is now {who}", "NewOwnerDropped": "the guardian dropped the proposed owner",
            "ImplementationActivated": f"new wallets now use the code {who}", "ImplementationDropped": f"the proposed wallet code {who} was dropped",
            "AssetStopped": f"sales of {who} were stopped", "AssetResumed": f"sales of {who} go on", "AssetDropped": f"a change to {who} was dropped",
            "Opened": f"the hub was opened with the guardian {who}"}[name]


def watch(gw: Any, db: Any, state: dict[str, dict[str, Any]] | None = None) -> dict[str, int]:
    """Told first, remembered after: a crash in between tells it twice, never not at all. ``state``: per network, how many
    blocks its provider answers for, and since when it hasn't been read."""
    nets, state = gw.networks(), {} if state is None else state
    if not nets:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(nets))) as pool:                               # one that hangs holds up nobody else
        told = list(pool.map(lambda x: _one(gw, db, x[0], x[1], state.setdefault(x[0], {"blocks": BLOCKS, "since": time.time(), "said": 0.0})), nets.items()))
    return {"hub_events": sum(t for t in told if t > 0), "hub_unread": sum(1 for t in told if t < 0)}


def _tell(say: list[str]) -> None:
    """A few to a line, the urgent ones first: a line that is cut can't be read by the alarm."""
    say = sorted(say, key=lambda x: "URGENT" not in x)
    for i in range(0, len(say), 10):
        sys.stdout.write(json.dumps({"watcher": "wallets_alarm", "say": say[i:i + 10]}) + "\n")       # in one piece: networks are read side by side
        sys.stdout.flush()


def _one(gw: Any, db: Any, n: str, d: dict[str, Any], st: dict[str, Any]) -> int:
    told, key = 0, f"{n}:hub"
    try:
        for _ in range(ROUNDS):
            with db.transaction("*") as c:
                row = c.fetchone("SELECT block FROM wallet_scan WHERE network=%s", (key,))
            first = int(row["block"]) + 1 if row else int(d["start_block"])
            head = gw.head(n) - gw.depth(n)
            last = min(head, first + st["blocks"] - 1)
            if last < first:
                st["since"] = time.time()                    # up to date
                break
            try:
                found = gw.hub_logs(n, list(TOPICS), first, last)
            except Exception:
                if last - first < st.get("good", BLOCKS):
                    raise
                st["top"], st["until"], st["blocks"] = st["good"], time.time() + LIMITED, st["good"]
                continue                                     # it answered for fewer just now: that is its limit, for a while
            logs = [(TOPICS[x["topics"][0]], x) for x in found]
            opened = max((i for i, (name, _) in enumerate(logs) if name == "Opened"), default=0)     # before it, we were setting it up
            say = [f"{n}: {_words(name, x)} ({x['transactionHash']})" for name, x in logs[opened:]]
            _tell(say)
            told += len(say)
            with db.transaction("*") as c:
                c.execute("INSERT INTO wallet_scan (network, block) VALUES (%s,%s) ON CONFLICT (network) DO UPDATE SET block=excluded.block", (key, last))
            if last == head:
                st["since"] = time.time()                    # up to date, though a fast network has new blocks again
            if last - first + 1 < st["blocks"]:
                continue                                     # fewer were asked: that says nothing about the limit
            st["good"] = st["blocks"]
            st["blocks"] = min(BLOCKS if time.time() > st.get("until", 0.0) else st["top"], st["blocks"] * 2)
    except Exception as exc:  # noqa: BLE001 - this network's trouble, not the others'
        st["blocks"] = max(1, st["blocks"] // 2)             # a limit not found yet, or nobody answers
        logger.warning("the hub's changes on %s not read, %d blocks at a time from now: %s", n, st["blocks"], str(exc)[:200])
        told = told or -1
    now = time.time()
    if now - st["since"] > UNREAD and now - st["said"] > AGAIN:
        st["said"] = now
        _tell([f"{n}: the hub's changes of the last {(now - st['since']) / 60:.0f} minutes haven't been read. A change made by a thief would go unseen"])
    return told
