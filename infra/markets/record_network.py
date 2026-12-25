"""Write app/onchain/networks/<network>.json from a markets-deploy run's log (the MARKETSDEPLOY lines of
the one-run network deploy). Usage: python3 infra/markets/record_network.py <run id> [<run id that finished it>]"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REG = json.loads((ROOT / "infra/markets/testnets.json").read_text())
KEYS = {"robinhood-testnet": "robinhood-testnet-v3"}   # v2 there predates today's vault code
KEYS_RECORDED = ("tusd", "factory", "market", "vault", "quote_adapter", "liquidity_factory", "vault_impl", "cctp_adapter", "price_updater")


def main() -> None:
    logs = [subprocess.run(["gh", "run", "view", r, "--log"], capture_output=True, text=True, check=True).stdout for r in sys.argv[1:]]
    if len(logs) > 1:                       # only the networks the last run finished, which it says by naming the vault
        done = set(re.findall(r"\[([a-z0-9-]+)\]\s+MARKETSDEPLOY vault 0x", logs[-1]))
        logs = ["\n".join(x for x in part.splitlines() if (i == len(logs) - 1 or "rror" not in x) and any(f"[{n}]" in x for n in done))
                for i, part in enumerate(logs)]
    log = "\n".join(logs)
    nets: dict = defaultdict(lambda: {"assets": {}})
    failed = {m.group(1) for line in log.splitlines()
              if (m := re.search(r"\[([a-z0-9-]+)\] (?:Error|error)", line))}
    for line in log.splitlines():
        m = re.search(r"\[([a-z0-9-]+)\]\s+MARKETSDEPLOY (.+?)\s+(0x[0-9a-fA-F]{40})\s*$", line)
        if not m:
            continue
        n, what, addr = m.groups()
        rec = nets[n]
        parts = what.split()
        if parts[0] == "asset":
            rec["assets"].setdefault(parts[1], {})
            rec["assets"][parts[1]].update({"symbol": parts[1], "decimals": int(parts[2]), "token": addr})
        elif parts[0] == "oracle":
            rec["assets"].setdefault(parts[1], {})["oracle"] = addr
        elif parts[0] in KEYS_RECORDED:
            rec[parts[0]] = addr
    for n, rec in nets.items():
        if n in failed:     # the addresses come from forge's simulation; a send failed, so not all exist
            print(f"{n}: a send failed in this run, not recorded")
            continue
        if not all(k in rec for k in ("tusd", "factory", "market", "quote_adapter")):
            print(f"{n}: incomplete, not recorded ({sorted(rec)})")
            continue
        r = REG[n]
        out = {"key": KEYS.get(n, n), "label": r["label"], "chain_id": r["chain_id"], "rpc": r["rpc"], "gas": r["gas"],
               "price_times": True,          # prices carry their quote's time (contracts of 25 Dec 2026)
               "explorer": r.get("explorer"), "mark": r.get("mark"), "order": r.get("order", 50),
               "deployed_run": sys.argv[1], **{k: rec[k] for k in KEYS_RECORDED if k in rec},
               **({"wrapped_native": next(a["token"] for a in rec["assets"].values() if a["symbol"] == "W" + r["gas"])}
                  if any(a["symbol"] == "W" + r["gas"] for a in rec["assets"].values()) else {}),
               **{k: r[k] for k in ("cctp_usdc", "cctp_domain") if k in r and "cctp_adapter" in rec},
               **{k: r[k] for k in ("push_move", "push_age") if k in r},
               "assets": sorted(rec["assets"].values(), key=lambda a: a["symbol"])}
        p = ROOT / "app/onchain/networks" / f"{out['key']}.json"
        p.write_text(json.dumps(out, indent=2) + "\n")
        print(f"recorded {p.relative_to(ROOT)}: factory {rec['factory']}, {len(out['assets'])} assets")


if __name__ == "__main__":
    main()
