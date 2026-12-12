"""Pick the Morpho Blue market on Base with the most USDC available to borrow, for the
liquidity-vault fork test. Prints shell exports (MB_*). Read-only. Starts from the query the data
study already runs, and tries the known spellings of the oracle and rate-model fields."""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

import os

CHAIN = int(os.environ.get("MB_CHAIN", "8453"))
USDC_BASE = {8453: "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", 1: "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"}[CHAIN]
BASE = """query($skip:Int){ markets(first: 1000, skip: $skip, where: {listed: true}) {
  items { marketId lltv %s morphoBlue { chain { id } } loanAsset { address } collateralAsset { address symbol }
          state { liquidityAssetsUsd } } } }"""
VARIANTS = (("oracleAddress irmAddress", lambda m: (m["oracleAddress"], m["irmAddress"])),
            ("oracle { address } irmAddress", lambda m: (m["oracle"]["address"], m["irmAddress"])),
            ("oracle { address } irm { address }", lambda m: (m["oracle"]["address"], m["irm"]["address"])))


def post(query: str, skip: int) -> dict:
    body = json.dumps({"query": query, "variables": {"skip": skip}}).encode()
    req = urllib.request.Request("https://blue-api.morpho.org/graphql", data=body,
                                 headers={"content-type": "application/json", "user-agent": "rpc-client/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https URL
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return {"errors": exc.read().decode("utf-8", "replace")[:400]}


for fields, pick in VARIANTS:
    items, err = [], None
    for skip in range(0, 5000, 1000):
        js = post(BASE % fields, skip)
        page = ((js.get("data") or {}).get("markets") or {}).get("items")
        if page is None:
            err = js.get("errors")
            break
        items += page
        if len(page) < 1000:
            break
    if err:
        print(f"# {fields}: {str(err)[:300]}", file=sys.stderr)
        continue
    ok = [m for m in items if m.get("collateralAsset") and ((m.get("morphoBlue") or {}).get("chain") or {}).get("id") == CHAIN
          and (m.get("loanAsset") or {}).get("address", "").lower() == USDC_BASE]
    if not ok:
        print(f"# no USDC market on chain {CHAIN} in the API's list", file=sys.stderr)
        sys.exit(1)
    m = max(ok, key=lambda x: float((x.get("state") or {}).get("liquidityAssetsUsd") or 0))
    oracle, irm = pick(m)
    print(f"export MB_ID={m['marketId']} MB_LOAN={m['loanAsset']['address']} MB_COLL={m['collateralAsset']['address']} "
          f"MB_ORACLE={oracle} MB_IRM={irm} MB_LLTV={m['lltv']} MB_SYMBOL={m['collateralAsset']['symbol']}")
    sys.exit(0)
sys.exit(1)
