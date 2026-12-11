"""Pick the Morpho Blue market on Base with the most USDC to borrow, for the liquidity-vault fork
test. Prints shell exports (MB_*). Read-only."""
from __future__ import annotations

import json
import sys
import urllib.request

USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
Q = """query { markets(first: 50, orderBy: SupplyAssetsUsd, orderDirection: Desc,
  where: {chainId_in: [8453], loanAssetAddress_in: ["%s"], listed: true}) {
  items { marketId lltv %s loanAsset { address } collateralAsset { address symbol } state { liquidityAssetsUsd } } } }"""


def query(fields: str) -> dict:
    body = json.dumps({"query": Q % (USDC_BASE, fields)}).encode()
    req = urllib.request.Request("https://blue-api.morpho.org/graphql", data=body,
                                 headers={"content-type": "application/json", "user-agent": "rpc-client/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https URL
        return json.loads(r.read())


for fields, pick in (("oracleAddress irmAddress", lambda m: (m["oracleAddress"], m["irmAddress"])),
                     ("oracle { address } irmAddress", lambda m: (m["oracle"]["address"], m["irmAddress"]))):
    js = query(fields)
    items = ((js.get("data") or {}).get("markets") or {}).get("items") or []
    items = [m for m in items if m.get("collateralAsset")]
    if items:
        m = items[0]
        oracle, irm = pick(m)
        print(f"export MB_ID={m['marketId']} MB_LOAN={m['loanAsset']['address']} MB_COLL={m['collateralAsset']['address']} "
              f"MB_ORACLE={oracle} MB_IRM={irm} MB_LLTV={m['lltv']} MB_SYMBOL={m['collateralAsset']['symbol']}")
        sys.exit(0)
    print("# query failed:", str(js.get("errors"))[:300], file=sys.stderr)
sys.exit(1)
