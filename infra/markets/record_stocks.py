"""Add a stocks-testnet run's Morpho markets to app/onchain/networks/<network>.json: the Morpho Blue
instance, Lombard's StockMarkets, and every market it opened (the stock, its token, the price feed and
Morpho's market parameters), which /markets/v1/stocks/{symbol}/markets and borrow-stock read.
Usage: python3 infra/markets/record_stocks.py <run id>"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LLTV = str(625 * 10**15)          # DeployStocksTestnet opens every market at 62.5%


def parse(log: str) -> dict[str, dict]:
    nets: dict[str, dict] = {}
    failed = {m.group(1) for line in log.splitlines() if (m := re.search(r"\[([a-z0-9-]+)\] (?:Error|error)", line))}
    for line in log.splitlines():
        m = re.search(r"\[([a-z0-9-]+)\]\s+MARKETSDEPLOY (.+)$", line)
        if not m or m.group(1) in failed:
            continue
        n, rest = m.groups()
        rec = nets.setdefault(n, {"opened": [], "xstocks": {}})
        parts = rest.split()
        if parts[0] in ("morpho", "morpho_irm", "stock_markets") and len(parts) == 2:
            rec[parts[0]] = parts[1]
        elif parts[0] == "xstock" and len(parts) == 4:
            rec["xstocks"][parts[1]] = {"token_symbol": parts[1], "symbol": parts[2], "token": parts[3]}
        elif parts[0] == "stock_market" and len(parts) == 4:
            rec["opened"].append({"symbol": parts[1], "collateral_token": parts[2], "feed": parts[3]})
    return {n: r for n, r in nets.items() if n not in failed and r.get("stock_markets")}


def main() -> None:
    log = subprocess.run(["gh", "run", "view", sys.argv[1], "--log"], capture_output=True, text=True, check=True).stdout
    for n, r in parse(log).items():
        path = ROOT / "app/onchain/networks" / f"{n}.json"
        if not path.exists():
            continue
        net = json.loads(path.read_text())
        by_token = {x["token"].lower(): x for x in r["xstocks"].values()}
        net.update({"morpho": r["morpho"], "morpho_irm": r["morpho_irm"], "stock_markets": r["stock_markets"]})
        net["stock_markets_opened"] = [{
            "symbol": o["symbol"], "token_symbol": by_token.get(o["collateral_token"].lower(), {}).get("token_symbol", o["symbol"]),
            "collateral_token": o["collateral_token"], "feed": o["feed"], "morpho": r["morpho"], "loan": "tUSD",
            "loan_address": net["tusd"], "max_ltv": 0.625, "liquidation_ltv": 0.625,
            "params": {"loan_token": net["tusd"], "collateral_token": o["collateral_token"], "oracle": o["feed"],
                       "irm": r["morpho_irm"], "lltv": LLTV}} for o in r["opened"]]
        path.write_text(json.dumps(net, indent=2) + "\n")
        print(f"recorded {len(r['opened'])} stock markets on {n} (Morpho {r['morpho']})")


if __name__ == "__main__":
    main()
