"""Lombard Markets keeper (11 Dec 2026): keeps loans held in the market contracts under live watch.

Run by the live watcher every minute:
  - pushes Lombard's live prices to each listed asset's PushOracle when the price has moved by
    more than PUSH_MOVE or the last push is older than PUSH_AGE (the contracts refuse stale prices);
  - reads every open loan and sends a margin call when its LTV is past the call level and no call
    is open (the contract itself checks, and estimateGas stops a call it would refuse).
Liquidation sales wait for the selling routes (adapters); a loan past its liquidation level is
reported. The keeper key comes from Secret Manager (CRI_MARKETS_KEEPER_KEY); test networks only.
"""
from __future__ import annotations

import os
import time
from typing import Any

from app.onchain import evm, rpc
from app.onchain.deployments import DEPLOYMENTS

PUSH_MOVE = 0.005           # 0.5%
PUSH_AGE = 6 * 3600         # seconds
SCALE_18_6 = 10**24         # dollars -> tUSD (6 dp) per base unit of an 18-dp token, x 1e36


def keeper_key() -> int | None:
    raw = os.environ.get("CRI_MARKETS_KEEPER_KEY")
    return evm.parse_private_key(raw) if raw and raw != "UNSET" else None


def oracle_price(rpc_url: str, oracle: str) -> tuple[int, int]:
    raw = rpc.call(rpc_url, oracle, rpc.selector("latest()"))
    return int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:64], "big")


def wanted_price(dollars: float, decimals: int = 18, loan_decimals: int = 6) -> int:
    return round(dollars * 10**loan_decimals * 10**36 / 10**decimals)


def push_prices(network: str, prices: dict[str, float], key: int, now: float | None = None) -> list[dict[str, Any]]:
    """``prices``: symbol -> dollars, from the watcher's live quotes."""
    d = DEPLOYMENTS[network]
    now = now or time.time()
    out = []
    for token, oracle in (d.get("oracles") or {}).items():
        info = d["assets"].get(token) or {}
        px = prices.get(info.get("symbol", ""))
        if not px:
            continue
        want = wanted_price(px, info.get("decimals", 18))
        have, at = oracle_price(d["rpc"], oracle)
        moved = abs(want - have) / have if have else 1.0
        if moved < PUSH_MOVE and now - at < PUSH_AGE:
            continue
        tx = rpc.send(d["rpc"], d["chain_id"], key, oracle, rpc.selector("set(uint256)") + evm.encode((want, "uint256")))
        out.append({"network": network, "symbol": info["symbol"], "price": px, "moved": round(moved, 5), "tx": tx})
    return out


def check_loans(network: str, key: int, max_loans: int = 500) -> list[dict[str, Any]]:
    d = DEPLOYMENTS[network]
    out = []
    for loan_id in range(max_loans):
        try:
            st = rpc.loan_state(d["rpc"], d["market"], loan_id)
        except (RuntimeError, OSError, IndexError):
            break                                        # past the last loan
        if not st["open"]:
            continue
        ltv = int.from_bytes(rpc.call(d["rpc"], d["market"], rpc.selector("ltvBps(uint256)")
                                      + evm.encode((loan_id, "uint256")))[:32], "big")
        lv = rpc.call(d["rpc"], d["market"], rpc.selector("levelsNow(uint256)") + evm.encode((loan_id, "uint256")))
        call_bps, liq_bps = int.from_bytes(lv[:32], "big"), int.from_bytes(lv[32:64], "big")
        row: dict[str, Any] = {"network": network, "loan_id": loan_id, "ltv_bps": ltv, "call_bps": call_bps,
                               "liquidation_bps": liq_bps, "call_open": bool(st.get("call_deadline"))}
        if ltv > call_bps and not st.get("call_deadline"):
            try:
                row["margin_call_tx"] = rpc.send(d["rpc"], d["chain_id"], key, d["market"],
                                                 rpc.selector("marginCall(uint256)") + evm.encode((loan_id, "uint256")))
            except RuntimeError as exc:
                row["margin_call_refused"] = str(exc)[:200]
        if ltv > liq_bps:
            row["past_liquidation_level"] = True         # sales wait for the selling routes
        out.append(row)
    return out


def tick(prices: dict[str, float]) -> dict[str, Any]:
    key = keeper_key()
    if key is None:
        return {"keeper": "no key"}
    pushed, loans, errors = [], [], []
    done_oracles: set[str] = set()
    for network, d in DEPLOYMENTS.items():
        if not d.get("test_network"):
            continue
        try:
            if not set((d.get("oracles") or {}).values()) <= done_oracles:
                pushed += push_prices(network, prices, key)
                done_oracles |= set((d.get("oracles") or {}).values())
            loans += check_loans(network, key)
        except Exception as exc:  # noqa: BLE001 - one network's failure must not stop the rest
            errors.append(f"{network}: {type(exc).__name__}: {str(exc)[:200]}")
    return {"pushed": pushed, "loans": loans, "errors": errors}


def symbols() -> set[str]:
    """US symbols of every listed on-chain asset (the watcher subscribes to them)."""
    return {a["symbol"] for d in DEPLOYMENTS.values() for a in d["assets"].values() if a.get("market") == "US"}
