"""USDT0 (Tether's USDT across networks) on every network Lombard targets, read from the chains alone.

Tether's lockbox on Ethereum names its counterpart on each LayerZero endpoint (``peers``). For each network:
the endpoint's own id, the counterpart Ethereum names for it, the token that contract moves, and whether it
names Ethereum's lockbox back. Only a network where both sides agree is accepted. No website is trusted.
Usage: python3 -I research/data_sources/usdt0_networks.py   (JSON lines; reads only)
"""
from __future__ import annotations

import json
import urllib.request

LOCKBOX = "0x6C96dE32CEa08842dcc4058c14d3aaAD7Fa41dee"
ENDPOINTS = ("0x1a44076050125825900e736c501f859c50fE728c", "0x6F475642a6e85809B1c36Fa62763669b1b48DD5B",
             "0x3A73033C0b1407574C76BdBAc67f126f6b4a9AA9", "0x20Bb7C2E2f4e5ca2B4c57060d1aE2615245dCc9C",
             "0xca29f3A6f966Cb2fc0dE625F8f325c0C46dbE958")
RPC = {"ethereum": "https://ethereum-rpc.publicnode.com", "arbitrum": "https://arbitrum-one-rpc.publicnode.com",
       "optimism": "https://optimism-rpc.publicnode.com", "polygon": "https://polygon-bor-rpc.publicnode.com",
       "base": "https://base-rpc.publicnode.com", "avalanche": "https://avalanche-c-chain-rpc.publicnode.com",
       "bsc": "https://bsc-rpc.publicnode.com", "unichain": "https://mainnet.unichain.org",
       "ink": "https://rpc-gel.inkonchain.com", "monad": "https://rpc.monad.xyz", "plasma": "https://rpc.plasma.to",
       "xlayer": "https://rpc.xlayer.tech", "stable": "https://rpc.stable.xyz", "tempo": "https://rpc.tempo.xyz",
       "robinhood": "https://rpc.mainnet.chain.robinhood.com"}
# the first four bytes of keccak256 of each signature
SEL = {"eid": "416ecebf", "peers": "bb0b6a53", "token": "fc0c546a", "symbol": "95d89b41", "decimals": "313ce567",
       "endpoint": "5e280f11", "nativeToken": "e1758bd8"}


def rpc(url: str, method: str, params: list) -> str:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, body, {"content-type": "application/json", "user-agent": "lombard-research"})
    with urllib.request.urlopen(req, timeout=20) as r:
        out = json.loads(r.read())
    if "error" in out:
        raise RuntimeError(str(out["error"])[:120])
    return str(out["result"])


def call(url: str, to: str, name: str, arg: int | None = None) -> bytes:
    data = "0x" + SEL[name] + (f"{arg:064x}" if arg is not None else "")
    return bytes.fromhex(rpc(url, "eth_call", [{"to": to, "data": data}, "latest"])[2:])


def address(word: bytes) -> str:
    return "0x" + word[12:32].hex()


def text(raw: bytes) -> str:
    if len(raw) < 64:
        return ""
    n = int.from_bytes(raw[32:64], "big")
    return raw[64:64 + n].decode("utf-8", "replace")


def main() -> None:
    eth = RPC["ethereum"]
    for name, url in RPC.items():
        row: dict = {"network": name, "rpc": url}
        try:
            row["chain_id"] = int(rpc(url, "eth_chainId", []), 16)
            peer = b""
            for e in ENDPOINTS:                     # a network can hold more than one endpoint; the lockbox knows which
                try:
                    raw = call(url, e, "eid")
                except RuntimeError:
                    continue
                if len(raw) != 32 or not any(raw):
                    continue
                row.update(endpoint=e, eid=int.from_bytes(raw, "big"))
                peer = call(eth, LOCKBOX, "peers", row["eid"])
                if name == "ethereum" or any(peer):
                    break
            if name == "ethereum":
                row.update(oft=LOCKBOX, token=address(call(url, LOCKBOX, "token")), agreed=True)
            elif "eid" in row:
                if len(peer) == 32 and any(peer):
                    oft = address(peer)
                    token = address(call(url, oft, "token"))
                    back = call(url, oft, "peers", 30101)
                    row.update(oft=oft, token=token, symbol=text(call(url, token, "symbol")),
                               decimals=int.from_bytes(call(url, token, "decimals"), "big"),
                               agreed=address(back).lower() == LOCKBOX.lower())
                    try:                                    # a chain with no native coin charges its fee in a token
                        fee = call(url, address(call(url, oft, "endpoint")), "nativeToken")
                        row["fee_token"] = address(fee) if any(fee) else None
                    except RuntimeError:
                        row["fee_token"] = "?"
                else:
                    row["usdt0"] = "Ethereum's lockbox names no counterpart"
        except Exception as exc:  # noqa: BLE001 - one network's RPC must not hide the others
            row["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
