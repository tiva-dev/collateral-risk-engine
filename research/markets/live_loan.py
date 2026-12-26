"""A loan that goes wrong on a public test network, handled by the running service alone (docs/operations/MARKETS_REHEARSAL.md).

The test key plays lender and borrower, through Lombard's public API and its signed terms, and then does nothing more:
the keeper in the cloud has to call and sell by itself, at live prices. No price is touched. Two ways to go wrong:

  unpaid    a loan of a quarter of an hour that nobody repays: sold until the debt is cleared
  interest  the most the contract takes, 655% a year, on the largest loan Lombard approves: the debt grows into the margin
            call within days, nobody answers for the hour the lender gives, and enough is sold to come back to the target

``open`` makes such a loan (test money only; PRIVATE_KEY from Secret Manager, never printed). ``follow`` only reads."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, ".")
from app.onchain import evm, rpc
from app.onchain.deployments import DEPLOYMENTS

API = os.environ.get("MARKETS_API", "https://uselombard.io") + "/markets/v1"      # staging has the networks and their keeper
SAY = "LIVELOAN"


def http(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"content-type": "application/json", "accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:  # nosec B310 - fixed https URL
            return dict(json.loads(r.read()))
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"API {exc.code} {path}: {exc.read().decode()[:600]}") from exc


def word(d: dict[str, Any], to: str, sig: str, *args: tuple[Any, str]) -> int:
    for i in range(4):
        try:
            return int.from_bytes(rpc.call(d["rpc"], to, rpc.selector(sig) + evm.encode(*args))[:32], "big")
        except (RuntimeError, OSError):
            if i == 3:
                raise
            time.sleep(3)
    raise AssertionError("unreachable")


def send(d: dict[str, Any], key: int, to: str, data: bytes, what: str) -> dict[str, Any]:
    h = rpc.send(d["rpc"], d["chain_id"], key, to, data)
    for _ in range(90):
        rc = rpc.request(d["rpc"], "eth_getTransactionReceipt", [h])
        if rc:
            if int(rc["status"], 16) != 1:
                raise SystemExit(f"{what} failed: {h}")
            print(SAY, f"{what}: {h}", flush=True)
            time.sleep(3)                                    # the nodes behind one address don't all have it at once
            return dict(rc)
        time.sleep(2)
    raise SystemExit(f"{what} is not in a block: {h}")


def terms(net: str, me: str, offer: int, token: str, amount: int) -> dict[str, Any]:
    q = http("POST", f"/terms/{net}", {"borrower": me, "offer_id": offer, "assets": [token], "amount": str(amount)})
    r: dict[str, Any] = {}
    for _ in range(90):
        time.sleep(5)
        r = http("GET", q["poll"].replace("/markets/v1", ""))
        if r["status"] in ("succeeded", "failed"):
            break
    if not r.get("result"):
        raise SystemExit(f"no terms: {r}")
    return r


def open_loan(req: dict[str, Any]) -> None:
    net = req["network"]
    d, key = DEPLOYMENTS[net], evm.parse_private_key(os.environ["PRIVATE_KEY"])
    if not d.get("test_network") or int(rpc.request(d["rpc"], "eth_chainId", []), 16) != d["chain_id"]:
        raise SystemExit("test networks only")
    me, usd = evm.address_of(key), next(iter(d["loan_tokens"]))
    token = next(a for a, x in d["assets"].items() if x["symbol"] == req["symbol"] and a != d.get("wrapped_native"))
    dec = d["assets"][token]["decimals"]
    vault = evm.checksum("0x" + f"{word(d, d['factory'], 'vaultOf(address)', (me, 'address')):064x}"[-40:])
    if rpc.request(d["rpc"], "eth_getCode", [vault, "latest"]) in ("0x", ""):
        send(d, key, d["factory"], rpc.selector("create(address)") + evm.encode((me, "address")), "vault made")
    n = rpc_loans(d)
    if any(rpc.loan_state(d["rpc"], d["market"], i)["open"] and rpc.loan_state(d["rpc"], d["market"], i)["owner_or_vault"].lower() == vault.lower() for i in range(n)):
        raise SystemExit("this vault has an open loan")
    keeper = evm.checksum("0x" + f"{word(d, d['market'], 'keeper()'):064x}"[-40:])
    print(SAY, net, "| vault", vault, "| keeper", keeper, "| its gas", rpc.native_balance(d["rpc"], keeper) / 1e18)

    def mint(what: str, to: str, units: int, say: str) -> None:
        send(d, key, what, rpc.selector("mint(address,uint256)") + evm.encode((to, "address"), (units, "uint256")), say)
    if word(d, token, "balanceOf(address)", (vault, "address")) < float(req["collateral"]) * 10**dec:
        mint(token, vault, int(float(req["collateral"]) * 10**dec), f"{req['collateral']} test {req['symbol']} into the vault")
    held = word(d, token, "balanceOf(address)", (vault, "address")) / 10**dec
    print(SAY, "in the vault:", held, req["symbol"])
    lend = int(float(req["lend"]) * 1e6)
    mint(usd, me, lend, "test dollars for the lender")
    mint(usd, keeper, 2 * lend, "test dollars for the test buyer")       # it stands in for a market maker, and pays with its own
    send(d, key, usd, rpc.selector("approve(address,uint256)") + evm.encode((d["market"], "address"), (lend, "uint256")), "lender's approval")
    offer = word(d, d["market"], "offerCount()")
    # postOffer(loanToken, allAssets, assets[], maxLtvBps, rateBps, term, cureWindow, automatic, amount)
    data = (rpc.selector("postOffer(address,bool,address[],uint16,uint16,uint32,uint32,bool,uint256)")
            + evm.encode((usd, "address"), (1, "uint256"), (9 * 32, "uint256"), (9_000, "uint256"), (int(req["rate_bps"]), "uint256"),
                         (int(req["term_seconds"]), "uint256"), (3_600, "uint256"), (1, "uint256"), (lend, "uint256"), (0, "uint256")))
    send(d, key, d["market"], data, f"offer {offer}: {req['lend']} dollars at {int(req['rate_bps']) / 100}% a year for {req['term_seconds']} s, an hour to answer a call")
    most = terms(net, me, offer, token, lend)["result"]
    print(SAY, "asked for all of it:", most.get("outcome"), "|", most.get("reason"), "| limit", most.get("approved_amount"))
    if most.get("outcome") not in ("DECLINED", "SIGNED"):
        raise SystemExit(json.dumps(most)[:800])
    r = terms(net, me, offer, token, int(min(float(most["approved_amount"]) * 1e6, lend) * float(req["share"])))
    res = r["result"]
    print(SAY, "Lombard's terms:", res.get("outcome"), "| amount", int(res["terms"]["amount"]) / 1e6 if res.get("terms") else res.get("reason"),
          "| collateral", res.get("collateral_value"), "| levels", res.get("levels"))
    if res.get("outcome") != "SIGNED":
        raise SystemExit("no signed terms")
    send(d, key, r["borrow_tx"]["to"], bytes.fromhex(r["borrow_tx"]["data"][2:]), "loan taken")
    state(d, n)


def rpc_loans(d: dict[str, Any]) -> int:
    return word(d, d["market"], "loanCount()")


def state(d: dict[str, Any], loan: int) -> dict[str, Any]:
    s = rpc.loan_state(d["rpc"], d["market"], loan)
    now = int(rpc.request(d["rpc"], "eth_getBlockByNumber", ["latest", False])["timestamp"], 16)
    ltv = None
    if s["open"]:
        try:
            ltv = word(d, d["market"], "ltvBps(uint256)", (loan, "uint256")) / 100
        except RuntimeError as exc:
            ltv = str(exc)[:80]
    held = rpc.collateral(d["rpc"], d["market"], loan)[1] if s["open"] else []
    print(SAY, json.dumps({"loan": loan, "open": s["open"], "debt": s["debt"] / 1e6, "ltv_pct": ltv, "levels": s["levels"], "held": [str(x) for x in held],
                           "ends_in_s": s["maturity"] - now, "call_deadline_in_s": s["call_deadline"] - now if s["call_deadline"] else None}), flush=True)
    return s


def follow(req: dict[str, Any]) -> None:
    d, loan = DEPLOYMENTS[req["network"]], int(req["loan"])
    end = time.time() + 60 * float(req.get("minutes") or 0)
    while True:
        s = state(d, loan)
        if not s["open"] or time.time() > end:
            break
        time.sleep(60)


if __name__ == "__main__":
    r = json.loads(Path(sys.argv[1]).read_text())
    {"open": open_loan, "follow": follow}[r["action"]](r)
