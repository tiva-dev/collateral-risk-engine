"""The hub's own changes, told to people. Whoever holds the owner's key can queue a change and wait; the delays help only if
someone hears of it in time (docs/product/TIVA_WALLETS.md). Every one is told, ours too: an unexpected one is the point."""
from __future__ import annotations

import json
import logging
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


def watch(gw: Any, db: Any) -> dict[str, int]:
    """Told first, remembered after: a crash in between tells it twice, never not at all."""
    out = {"hub_events": 0, "hub_unread": 0}
    for n, d in gw.networks().items():
        try:
            for _ in range(ROUNDS):
                key = f"{n}:hub"
                with db.transaction("*") as c:
                    row = c.fetchone("SELECT block FROM wallet_scan WHERE network=%s", (key,))
                first = int(row["block"]) + 1 if row else int(d["start_block"])
                last = min(gw.head(n) - 2, first + BLOCKS - 1)
                if last < first:
                    break
                logs = [(TOPICS[x["topics"][0]], x) for x in gw.hub_logs(n, list(TOPICS), first, last)]
                opened = max((i for i, (name, _) in enumerate(logs) if name == "Opened"), default=0)     # before it, we were setting it up
                say = [f"{n}: {_words(name, x)} ({x['transactionHash']})" for name, x in logs[opened:]]
                if say:
                    print(json.dumps({"watcher": "wallets_alarm", "say": say})[:8000], flush=True)
                    out["hub_events"] += len(say)
                with db.transaction("*") as c:
                    c.execute("INSERT INTO wallet_scan (network, block) VALUES (%s,%s) ON CONFLICT (network) DO UPDATE SET block=excluded.block", (key, last))
        except Exception as exc:  # noqa: BLE001 - this network's trouble, not the others'
            out["hub_unread"] += 1
            logger.warning("the hub's changes on %s not read: %s", n, str(exc)[:200])
    return out
