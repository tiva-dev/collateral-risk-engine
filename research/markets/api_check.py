"""Read-only checks of the deployed Lombard Markets API (12 Dec 2026): Lombard's view beside Aave
and Morpho markets, the wrapped BTC in the demo vault, lender settings, and that main-network
dollar routes stay closed before launch. Prints APICHECK lines; exits 1 if a check fails."""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

API = "https://uselombard.io/markets/v1"
DEMO_OWNER = "0x85f2b87F17F8a9c911200E6364a1dd3dF229861F"
fails = 0


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"content-type": "application/json", "accept": "application/json", "user-agent": "rpc-client/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:  # nosec B310 - fixed https URL
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def check(name: str, ok: bool, detail: object) -> None:
    global fails
    fails += 0 if ok else 1
    print("APICHECK", "pass" if ok else "FAIL", name, "|", json.dumps(detail, default=str)[:400])


def main() -> None:
    s, jv = call("GET", "/defi/views")
    for j in jv.get("jobs") or []:
        print("APICHECK info view job |", j.get("job_id"), j.get("status"), j.get("created_at"), "| dates", j.get("as_of_by_market"),
              "| assessed", j.get("assessed"), "| error", j.get("error"))
        for k, det in (j.get("detail") or {}).items():
            print("APICHECK info   ", k, det)
    s, d = call("GET", "/defi/markets?limit=8&collateral=BTC,ETH")
    notes = [m.get("lombard_note") for m in d.get("markets") or []]
    check("Aave/Morpho markets listed", s == 200 and bool(d.get("markets")), {"status": s, "count": len(d.get("markets") or [])})
    check("Lombard's view beside them", any(n for n in notes), notes[:3])
    check("Morpho rows carry the market key", any((m.get("params") or {}).get("oracle") for m in call("GET", "/defi/markets?limit=200&collateral=BTC,ETH")[1].get("markets") or []
                                                   if m.get("protocol") == "Morpho"), "params.oracle")
    s, v = call("GET", f"/vaults/robinhood-testnet-v2/{DEMO_OWNER}")
    btc = [h for h in v.get("holdings") or [] if h.get("symbol") == "BTC"]
    check("wrapped BTC in the demo vault", s == 200 and bool(btc), btc or v)
    s, st = call("GET", f"/lenders/robinhood-testnet-v2/{DEMO_OWNER}/settings")
    check("lender settings readable (screening off by default)", s == 200 and st.get("sanctions_screening") is False, st)
    s, b = call("POST", "/bridges/cctp", {"src": "ethereum", "dst": "base", "amount": "1000000", "sender": DEMO_OWNER,
                                          "recipient": DEMO_OWNER})
    check("main-network dollar routes closed before launch", s == 403, {"status": s, "detail": b.get("detail")})
    s, w = call("POST", f"/lenders/robinhood-testnet-v2/{DEMO_OWNER}/settings",
                {"sanctions_screening": True, "issued_at": 1, "signature": "0x" + "00" * 65})
    check("settings refuse an unsigned change", s == 403, {"status": s, "detail": w.get("detail")})
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
