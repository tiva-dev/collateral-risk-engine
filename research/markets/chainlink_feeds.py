"""Which of Chainlink's free price feeds exist on each main network, checked against the network itself (reads only).

The directory is Chainlink's own (docs.chain.link). For every feed Lombard could use, the contract is asked its description,
decimals and latest answer: a feed counts only if the chain agrees with the directory and the answer is within its heartbeat.
Prints one CLFEED line per feed and one CLNET line per network. Standard library only: python3 -I."""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.request

DIRECTORY = "https://reference-data-directory.vercel.app/feeds-{}.json"
NETS = {"ethereum": ("mainnet", 1, "https://ethereum-rpc.publicnode.com"),
        "arbitrum": ("ethereum-mainnet-arbitrum-1", 42161, "https://arbitrum-one-rpc.publicnode.com"),
        "base": ("ethereum-mainnet-base-1", 8453, "https://base-rpc.publicnode.com"),
        "optimism": ("ethereum-mainnet-optimism-1", 10, "https://optimism-rpc.publicnode.com"),
        "polygon": ("matic-mainnet", 137, "https://polygon-bor-rpc.publicnode.com"),
        "avalanche": ("avalanche-mainnet", 43114, "https://avalanche-c-chain-rpc.publicnode.com"),
        "bnb": ("bsc-mainnet", 56, "https://bsc-rpc.publicnode.com"),
        "unichain": ("ethereum-mainnet-unichain-1", 130, "https://mainnet.unichain.org"),
        "ink": ("ethereum-mainnet-ink-1", 57073, "https://rpc-gel.inkonchain.com"),
        "monad": ("monad-mainnet", 143, "https://rpc.monad.xyz"),
        "plasma": ("plasma-mainnet", 9745, "https://rpc.plasma.to"),
        "xlayer": ("ethereum-mainnet-xlayer-1", 196, "https://rpc.xlayer.tech"),
        "robinhood": ("robinhood-mainnet", None, "https://rpc.mainnet.chain.robinhood.com"),
        "tempo": ("tempo-mainnet", None, "https://rpc.tempo.xyz"),
        "arc": ("arc-mainnet", None, None)}
COINS = {"BTC", "WBTC", "CBBTC", "ETH", "WSTETH", "WEETH", "CBETH", "AVAX", "BNB", "POL", "MATIC", "MON", "XPL", "OKB", "SOL", "LINK", "USDC", "USDT", "USDT0", "USDG"}
HEAD = {"content-type": "application/json", "user-agent": "lombard-research/1.0"}


def get(url: str) -> object:
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEAD), timeout=30) as r:
        return json.loads(r.read())


def rpc(url: str, method: str, params: list) -> str:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=HEAD), timeout=20) as r:
                out = json.loads(r.read())
            if "result" in out:
                return out["result"]
        except OSError:
            pass
        time.sleep(1 + attempt)
    raise RuntimeError("no answer")


def ask(url: str, to: str, selector: str) -> bytes:
    return bytes.fromhex(rpc(url, "eth_call", [{"to": to, "data": selector}, "latest"])[2:])


def feed(url: str, address: str) -> dict:
    raw = ask(url, address, "0x7284e416")                                   # description()
    words = raw[64:64 + int.from_bytes(raw[32:64], "big")].decode(errors="replace")
    r = ask(url, address, "0xfeaf968c")                                     # latestRoundData()
    w = [int.from_bytes(r[i:i + 32], "big") for i in range(0, 160, 32)]
    return {"says": words, "decimals": int.from_bytes(ask(url, address, "0x313ce567"), "big"), "answer": w[1], "started": w[2], "updated": w[3]}


def main() -> None:
    for net, (name, chain_id, url) in NETS.items():
        try:
            rows = get(DIRECTORY.format(name))
        except Exception as exc:  # noqa: BLE001 - said, and the next network
            print("CLNET", json.dumps({"network": net, "error": f"no directory: {str(exc)[:120]}"}), flush=True)
            continue
        said = int(rpc(url, "eth_chainId", []), 16) if url else None
        if chain_id and said != chain_id:
            print("CLNET", json.dumps({"network": net, "error": f"the RPC is chain {said}"}), flush=True)
            continue
        kept = stock = 0
        for r in rows:
            docs, address = r.get("docs") or {}, r.get("proxyAddress")
            pair = re.sub(r"\s", "", r.get("name") or "").upper()
            base, _, quote = pair.partition("/")
            uptime = "SEQUENCER" in pair
            is_stock = "equit" in json.dumps(docs).lower() or "stock" in json.dumps(docs).lower()
            stock += is_stock
            if not address or docs.get("hidden") or docs.get("shutdownDate") or r.get("feedCategory") == "deprecating":
                continue
            if not uptime and not (quote == "USD" and (base in COINS or is_stock)):
                continue
            row = {"network": net, "chain_id": said, "pair": r["name"], "address": address, "heartbeat": r.get("heartbeat"), "deviation": r.get("threshold"),
                   "tier": r.get("feedCategory"), "path": r.get("path"), "variant": r.get("secondaryProxyAddress") and "svr", "hours": docs.get("marketHours"), "class": docs.get("assetClass") or docs.get("productSubType"), "sequencer": uptime}
            if url:
                try:
                    c = feed(url, address)
                    row.update(c, age=int(time.time()) - c["updated"])
                    same = re.sub(r"\s", "", c["says"]).upper()
                    row["agrees"] = uptime or (same == pair and c["decimals"] == r.get("decimals") and row["age"] <= (r.get("heartbeat") or 0) + 3_600)
                except Exception as exc:  # noqa: BLE001
                    row.update(agrees=False, error=str(exc)[:120])
            kept += 1
            print("CLFEED", json.dumps(row), flush=True)
        print("CLNET", json.dumps({"network": net, "chain_id": said, "listed": len(rows), "kept": kept, "stocks": stock}), flush=True)


if __name__ == "__main__":
    sys.exit(main())
