"""Time card payments on a test network: from sending the signed transaction to seeing it confirmed.

    card_latency.py <network> <rpc> <chain_id> <wallet> <eth> <pool> <n>

Two kinds, n of each: USDC already in the wallet, and ETH sold for USDC in the same transaction. The key
comes from PRIVATE_KEY (never printed). The clock starts when the transaction leaves this machine, so it
includes this machine's distance to the RPC; the authorisation service would sit next to its own node.
"""
from __future__ import annotations

import json
import os
import pathlib
import statistics
import subprocess  # nosec B404 - cast, fixed arguments
import sys
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from app.onchain import cards  # noqa: E402


SALE = 340 * 10**12                 # test ETH, at the script's $3,000
BROUGHT = 1_020_000                 # the test dollars that sale brings: each payment uses all of it


def post(rpc: str, method: str, params: list, timeout: float = 15) -> dict:
    req = urllib.request.Request(rpc, headers={"content-type": "application/json", "user-agent": "lombard/1.0"},
                                 data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode())
    with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310 - https RPC from the registry
        return json.loads(r.read())


def main() -> int:
    net, rpc, chain, wallet, eth, pool, n = *sys.argv[1:7], int(sys.argv[7])
    pk = os.environ["PRIVATE_KEY"]
    me = subprocess.run(["cast", "wallet", "address", "--private-key", pk], capture_output=True, text=True, check=True).stdout.strip()  # nosec
    nonce = int(post(rpc, "eth_getTransactionCount", [me, "latest"])["result"], 16)
    gas_price = int(post(rpc, "eth_gasPrice", [])["result"], 16) * 3
    rtt = []
    for _ in range(5):
        t = time.perf_counter()
        post(rpc, "eth_chainId", [])
        rtt.append((time.perf_counter() - t) * 1000)
    for kind in ("usdc", "eth_sold"):
        took, gas, failed = [], [], 0
        if kind == "eth_sold":                                   # empty the wallet's USDC first, so a sale is needed
            left = 1000 * 10**6 - n * 10**6                        # DeployCardsTestnet gives it 1,000; n were spent
            nonce, ok = _send(rpc, pk, chain, nonce, gas_price, wallet, cards.spend_calldata(os.urandom(32), left, []))[:2]
        for _ in range(n):
            sales = [] if kind == "usdc" else [{"token": eth, "amount_in": SALE, "min_out": 10**6, "adapter": pool, "data": b""}]
            data = cards.spend_calldata(os.urandom(32), 10**6 if kind == "usdc" else BROUGHT, sales)
            nonce, ok, ms, used = _send(rpc, pk, chain, nonce, gas_price, wallet, data)
            if ok:
                took.append(ms)
                gas.append(used)
            else:
                failed += 1
        if took:
            took.sort()
            print(f"CARDLATENCY {net} {kind} n={len(took)} failed={failed} median_ms={statistics.median(took):.0f} "
                  f"p90_ms={took[int(0.9 * (len(took) - 1))]:.0f} max_ms={took[-1]:.0f} rpc_round_trip_ms={statistics.median(rtt):.0f} "
                  f"gas={int(statistics.median(gas))}")
        else:
            print(f"CARDLATENCY {net} {kind} n=0 failed={failed}")
    return 0


def _send(rpc: str, pk: str, chain: str, nonce: int, gas_price: int, to: str, data: bytes) -> tuple[int, bool, float, int]:
    raw = subprocess.run(["cast", "mktx", to, "0x" + data.hex(), "--private-key", pk, "--nonce", str(nonce), "--chain", chain,  # nosec
                          "--gas-limit", "600000", "--gas-price", str(gas_price), "--legacy", "--rpc-url", rpc],
                         capture_output=True, text=True, check=True).stdout.strip()
    t = time.perf_counter()
    r = post(rpc, "eth_sendRawTransaction", [raw])
    if "result" not in r:
        print("CARDLATENCY refused", str(r.get("error"))[:200])
        return nonce, False, 0.0, 0
    while time.perf_counter() - t < 30:
        got = post(rpc, "eth_getTransactionReceipt", [r["result"]]).get("result")
        if got:
            return nonce + 1, got["status"] == "0x1", (time.perf_counter() - t) * 1000, int(got["gasUsed"], 16)
        time.sleep(0.02)
    return nonce + 1, False, 0.0, 0


if __name__ == "__main__":
    raise SystemExit(main())
