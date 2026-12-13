"""Real tokenized stocks for the fork custody tests (contracts/test/ForkCustody.t.sol).

For each target (chain, CoinGecko symbol) it finds the token's contract on that chain from
CoinGecko and a current holder from recent Transfer logs on a public RPC, and writes one JSON
object per line to stdout. Read-only: no keys, no transactions.

Usage: python -I research/data_sources/fork_tokens.py > targets.jsonl
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from typing import Any

CG = "https://api.coingecko.com/api/v3"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

# chain -> (CoinGecko platform id, public RPCs in order of preference, blocks per log query)
CHAINS = {
    "base": ("base", ["https://base-rpc.publicnode.com", "https://mainnet.base.org"], 2_000),
    "robinhood": ("robinhood", ["https://rpc.mainnet.chain.robinhood.com", "https://robinhood.drpc.org"], 20_000),
    "bnb": ("binance-smart-chain", ["https://bsc-rpc.publicnode.com"], 5_000),
    "ethereum": ("ethereum", ["https://ethereum-rpc.publicnode.com"], 2_000),
}

# (chain, symbol, issuer)
TARGETS = [
    ("base", "nvdac", "Coinbase Tokenized Stocks"),
    ("base", "aaplc", "Coinbase Tokenized Stocks"),
    ("robinhood", "nvda", "Robinhood Stock Tokens"),
    ("robinhood", "spy", "Robinhood Stock Tokens"),
    ("bnb", "nvdab", "bStocks"),
    ("bnb", "tslab", "bStocks"),
    ("bnb", "googlon", "Ondo Global Markets"),
    ("ethereum", "googlon", "Ondo Global Markets"),
    ("ethereum", "nvdaon", "Ondo Global Markets"),
    ("ethereum", "nvdax", "xStocks"),
    ("bnb", "nvdax", "xStocks"),
]


def _get(url: str) -> Any:
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"accept": "application/json"}),
                                        timeout=60) as r:
                return json.loads(r.read())
        except Exception:  # noqa: BLE001
            time.sleep(15 * (attempt + 1))
    raise RuntimeError(f"GET failed: {url}")


def _rpc(url: str, method: str, params: list[Any]) -> Any:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last: Exception = RuntimeError("no attempt")
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers={"content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.loads(r.read())
            if "error" in out:
                raise RuntimeError(str(out["error"])[:200])
            return out["result"]
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"{method}: {last}")


def token_address(platform: str, symbol: str, issuer: str) -> tuple[str, str] | None:
    hits = [c for c in _get(f"{CG}/search?query={symbol}").get("coins", []) if c["symbol"].lower() == symbol]
    for c in hits:
        time.sleep(4)
        d = _get(f"{CG}/coins/{c['id']}?localization=false&tickers=false&market_data=false"
                 "&community_data=false&developer_data=false")
        addr = (d.get("platforms") or {}).get(platform)
        if addr and addr.startswith("0x"):
            return addr, c["name"]
    return None


def holder(rpc: str, step: int, token: str) -> tuple[str, int] | None:
    head = int(_rpc(rpc, "eth_blockNumber", []), 16)
    seen: list[str] = []
    hi = head
    for _ in range(40):
        lo = max(hi - step + 1, 0)
        try:
            logs = _rpc(rpc, "eth_getLogs", [{"address": token, "topics": [TRANSFER],
                                              "fromBlock": hex(lo), "toBlock": hex(hi)}])
        except RuntimeError:
            step //= 2
            if step < 100:
                break
            continue
        for lg in logs:
            if len(lg["topics"]) == 3:
                to = "0x" + lg["topics"][2][-40:]
                if int(to, 16) and to not in seen:
                    seen.append(to)
        if len(seen) >= 25 or lo == 0:
            break
        hi = lo - 1
    best: tuple[str, int] | None = None
    for a in seen[:40]:
        bal = int(_rpc(rpc, "eth_call", [{"to": token, "data": "0x70a08231" + a[2:].rjust(64, "0")}, "latest"]), 16)
        if bal and (best is None or bal > best[1]):
            best = (a, bal)
    return best


def first_rpc(urls: list[str]) -> tuple[str | None, list[str]]:
    errors = []
    for u in urls:
        try:
            _rpc(u, "eth_blockNumber", [])
            return u, errors
        except RuntimeError as exc:
            errors.append(f"{u}: {exc}"[:120])
    return None, errors


def main() -> None:
    rpcs: dict[str, tuple[str | None, list[str]]] = {}
    for chain, symbol, issuer in TARGETS:
        platform, urls, step = CHAINS[chain]
        if chain not in rpcs:
            rpcs[chain] = first_rpc(urls)
        rpc, errs = rpcs[chain]
        row: dict[str, Any] = {"chain": chain, "symbol": symbol, "issuer": issuer, "rpc": rpc}
        if rpc is None:
            row["error"] = "no public RPC answered: " + "; ".join(errs)
            print(json.dumps(row), flush=True)
            continue
        try:
            found = token_address(platform, symbol, issuer)
            if not found:
                row["error"] = f"no {platform} contract on CoinGecko"
            else:
                row["token"], row["name"] = found
                h = holder(rpc, step, row["token"])
                if h:
                    row["holder"], row["holder_balance"] = h[0], str(h[1])
                else:
                    row["error"] = "no recent holder found"
        except Exception as exc:  # noqa: BLE001
            row["error"] = str(exc)[:200]
        print(json.dumps(row), flush=True)
        time.sleep(4)


if __name__ == "__main__":
    sys.exit(main())
