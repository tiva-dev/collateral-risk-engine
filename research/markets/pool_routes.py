"""Which real tokenized stocks have on-chain pool depth to sell into (12 Dec 2026), for Lombard's
pool sale routes: for each issuer's token on each chain, the deepest pools against a dollar
stablecoin, from GeckoTerminal's public data (no key). Prints POOLROUTE lines; read-only."""
from __future__ import annotations

import json
import sys
import time
import urllib.request

sys.path.insert(0, ".")
from research.data_sources.fork_tokens import TARGETS, token_address  # noqa: E402

GT = "https://api.geckoterminal.com/api/v2"
GT_NET = {"base": "base", "ethereum": "eth", "bnb": "bsc", "robinhood": "robinhood", "solana": "solana"}
PLATFORM = {"base": "base", "ethereum": "ethereum", "bnb": "binance-smart-chain", "robinhood": "robinhood", "solana": "solana"}
EXTRA = [("solana", "tslax", "xStocks"), ("solana", "nvdax", "xStocks"), ("solana", "spyx", "xStocks"),
         ("base", "tslac", "Coinbase Tokenized Stocks"), ("robinhood", "tsla", "Robinhood Stock Tokens")]
DOLLARS = ("USDC", "USDT", "USD₮0", "USDBC", "USDS", "DAI", "PYUSD", "USD1", "FDUSD", "USDE")


def get(url: str) -> dict:
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https URLs
                return json.loads(r.read())
        except Exception:  # noqa: BLE001 - rate limits: back off
            time.sleep(10 * (attempt + 1))
    return {}


def solana_address(symbol: str) -> tuple[str, str] | None:
    hits = [c for c in get(f"https://api.coingecko.com/api/v3/search?query={symbol}").get("coins", []) if c["symbol"].lower() == symbol]
    for c in hits:
        time.sleep(4)
        d = get(f"https://api.coingecko.com/api/v3/coins/{c['id']}?localization=false&tickers=false&market_data=false"
                "&community_data=false&developer_data=false")
        addr = (d.get("platforms") or {}).get("solana")
        if addr:
            return addr, c["name"]
    return None


def main() -> None:
    for chain, symbol, issuer in TARGETS + EXTRA:
        time.sleep(3)
        found = solana_address(symbol) if chain == "solana" else token_address(PLATFORM[chain], symbol, issuer)
        if not found:
            print("POOLROUTE", json.dumps({"chain": chain, "symbol": symbol, "issuer": issuer, "token": None}))
            continue
        addr, name = found
        time.sleep(3)
        pools = get(f"{GT}/networks/{GT_NET[chain]}/tokens/{addr}/pools?page=1").get("data") or []
        rows = []
        for p in pools:
            a = p.get("attributes") or {}
            pair = str(a.get("name") or "")
            other = pair.split("/")[-1].split(" ")[0].strip().upper() if "/" in pair else ""
            first = pair.split("/")[0].strip().upper() if "/" in pair else ""
            quote = other if first.startswith(symbol.upper()[:4]) else first
            rows.append({"pool": a.get("address"), "pair": pair, "dex": ((p.get("relationships") or {}).get("dex") or {}).get("data", {}).get("id"),
                         "reserve_usd": round(float(a.get("reserve_in_usd") or 0)), "volume_24h_usd": round(float((a.get("volume_usd") or {}).get("h24") or 0)),
                         "against_dollars": any(quote.startswith(x) for x in DOLLARS)})
        rows.sort(key=lambda r: -r["reserve_usd"])
        print("POOLROUTE", json.dumps({"chain": chain, "symbol": symbol, "issuer": issuer, "name": name, "token": addr,
                                       "pools": len(rows), "dollar_pools": sum(r["against_dollars"] for r in rows), "top": rows[:3]}))


if __name__ == "__main__":
    main()
