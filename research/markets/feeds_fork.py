"""Run contracts/test/ForkFeeds.t.sol on a copy of every main network with a Chainlink feed (reads only), then compare:
the same coin must cost the same everywhere, or one of the feeds is not what we think. python3 -I, needs forge."""
from __future__ import annotations

import collections
import json
import os
import re
import statistics
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RPC = {"ethereum": "https://ethereum-rpc.publicnode.com", "arbitrum": "https://arbitrum-one-rpc.publicnode.com", "base": "https://base-rpc.publicnode.com",
       "optimism": "https://optimism-rpc.publicnode.com", "polygon": "https://polygon-bor-rpc.publicnode.com", "avalanche": "https://avalanche-c-chain-rpc.publicnode.com",
       "bnb": "https://bsc-rpc.publicnode.com", "unichain": "https://mainnet.unichain.org", "ink": "https://rpc-gel.inkonchain.com", "monad": "https://rpc.monad.xyz",
       "plasma": "https://rpc.plasma.to", "xlayer": "https://rpc.xlayer.tech", "robinhood": "https://rpc.mainnet.chain.robinhood.com", "tempo": "https://rpc.tempo.xyz"}
APART = 0.02                    # two feeds may each be half a percent behind the market, and the copies are not of the same second


def main() -> int:
    nets = json.loads((ROOT / "infra/markets/chainlink_main.json").read_text())["networks"]
    prices: dict[str, dict[str, float]] = collections.defaultdict(dict)
    bad = []
    for net, rpc in RPC.items():
        d = nets[net]
        coins = {s: f for s, f in d["feeds"].items() if f["kind"] == "coin" and not f.get("note") and re.fullmatch(r"[A-Z0-9]+", s)}
        env = {**os.environ, "FORK_FEEDS": "true", "NET": net, "FEEDS": ",".join(coins), "AGGREGATORS": ",".join(f["address"] for f in coins.values()),
               "HEARTBEATS": ",".join(str(f["heartbeat"]) for f in coins.values())}
        if "USDC" in coins:
            env["USDC_FEED"] = coins["USDC"]["address"]
        if d["sequencer"]:
            env["SEQUENCER"] = d["sequencer"]
        r = None
        for _ in range(3):                                                 # public RPCs refuse now and then
            r = subprocess.run(["forge", "test", "--match-contract", "ForkFeedsTest", "--fork-url", rpc, "-vv"], cwd=ROOT / "contracts", env=env,
                               capture_output=True, text=True, timeout=900, check=False)
            if "1 passed" in r.stdout:
                break
        assert r is not None
        for name, usd6 in re.findall(rf"CLORACLE {net} (\w+) (\d+)", r.stdout):
            prices[name][net] = int(usd6) / 1e6
        ok = "1 passed" in r.stdout
        print("FEEDFORK", net, "ok" if ok else "FAILED", len(coins), "coins", "with uptime feed" if d["sequencer"] else "", flush=True)
        if not ok:
            bad.append(net)
            print("\n".join(x for x in (r.stdout + r.stderr).splitlines() if re.search(r"FAIL|rror|revert", x))[:1500], flush=True)
    for name, by in sorted(prices.items()):
        mid = statistics.median(by.values())
        off = {n: p for n, p in by.items() if abs(p / mid - 1) > APART}
        print("FEEDPRICE", name, f"{mid:,.4f}", len(by), "networks", f"within {max(abs(p / mid - 1) for p in by.values()):.2%}", f"APART {off}" if off else "", flush=True)
        bad += [f"{name} on {n}" for n in off]
    print("FEEDRESULT", "all agree" if not bad else f"look at: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
