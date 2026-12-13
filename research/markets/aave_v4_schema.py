"""Aave V4's public GraphQL API (api.v4.aave.com): the fields of the types Lombard reads, by
introspection, and the Base Equities Hub's reserves. Read-only; prints AAVEV4 lines."""
from __future__ import annotations

import json
import urllib.request

URL = "https://api.v4.aave.com/graphql"
TYPES = ["Reserve", "ReserveSummary", "ReserveSettings", "ReserveStatus", "HubAsset", "Spoke", "Chain", "Erc20Token", "TokenInfo",
         "ReservesRequest", "ReservesRequestQuery", "PercentNumber", "DecimalNumber", "Erc20Amount", "ExchangeAmount", "TokenAmount",
         "Hub", "SpokeRequest", "Currency"]


def gql(query: str, variables: dict | None = None) -> dict:
    req = urllib.request.Request(URL, data=json.dumps({"query": query, "variables": variables or {}}).encode(),
                                 headers={"content-type": "application/json", "user-agent": "rpc-client/1.0"})
    with urllib.request.urlopen(req, timeout=40) as r:  # nosec B310 - fixed https URL
        return json.loads(r.read())


def ftype(t: dict) -> str:
    s = ""
    while t:
        s = (t.get("name") or t["kind"]) if t.get("name") else s + t["kind"] + ":"
        if t.get("name"):
            break
        t = t.get("ofType")
    return s


def main() -> None:
    for name in TYPES:
        q = '{ __type(name: "' + name + '") { kind fields { name type { kind name ofType { kind name ofType { kind name ofType { kind name } } } } } '\
            'inputFields { name type { kind name ofType { kind name ofType { kind name } } } } possibleTypes { name } } }'
        t = (gql(q).get("data") or {}).get("__type")
        if not t:
            print("AAVEV4 type", name, "missing")
            continue
        fs = t.get("fields") or t.get("inputFields") or []
        print("AAVEV4 type", name, t["kind"], "|", ", ".join(f"{f['name']}:{ftype(f['type'])}" for f in fs),
              "|", [p["name"] for p in t.get("possibleTypes") or []])
    root = gql('{ __schema { queryType { fields { name args { name } } } } }')
    print("AAVEV4 queries", [f["name"] for f in root["data"]["__schema"]["queryType"]["fields"]])


if __name__ == "__main__":
    main()
