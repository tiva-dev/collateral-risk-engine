"""Aave V3's public GraphQL API (api.v3.aave.com): the fields of the reserve types Lombard reads, by
introspection (for the money available to borrow in each pool). Read-only; prints AAVEV3 lines."""
from __future__ import annotations

import json
import urllib.request

URL = "https://api.v3.aave.com/graphql"
TYPES = ["Reserve", "ReserveBorrowInfo", "ReserveSupplyInfo", "TokenAmount", "DecimalValue", "PercentValue", "Market"]


def gql(query: str) -> dict:
    req = urllib.request.Request(URL, data=json.dumps({"query": query}).encode(),
                                 headers={"content-type": "application/json", "user-agent": "rpc-client/1.0"})
    with urllib.request.urlopen(req, timeout=40) as r:  # nosec B310 - fixed https URL
        return json.loads(r.read())


def ftype(t: dict) -> str:
    while t and not t.get("name"):
        t = t.get("ofType") or {}
    return (t or {}).get("name") or "?"


def main() -> None:
    for name in TYPES:
        q = '{ __type(name: "' + name + '") { kind fields { name type { kind name ofType { kind name ofType { kind name } } } } } }'
        t = (gql(q).get("data") or {}).get("__type")
        if not t:
            print("AAVEV3 type", name, "missing")
            continue
        print("AAVEV3 type", name, "|", ", ".join(f"{f['name']}:{ftype(f['type'])}" for f in t.get("fields") or []), flush=True)


if __name__ == "__main__":
    main()
