"""Payments with real coins through real pools: on a copy of each main network, a wallet that holds only the network's own
coin pays 25 dollars through the real contracts, and every listed coin is priced by the network's pools. Reads only; nothing
reaches a main network. Only where WALLETS_FORK names networks ("all", or "base,polygon"): the wallets workflow."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from app.onchain import rpc
from app.tests import test_wallets_chain as chain_tests
from app.tests.test_wallets import World
from app.tests.test_wallets import w as sqlite_world
from app.wallets import chain as C
from app.wallets import prices, routes
from app.wallets import spendable as S
from app.wallets.gateway import Gateway
from app.wallets.service import Wallets

NETS: dict[str, Any] = json.loads((Path(__file__).resolve().parents[2] / "infra/wallets/main_routes.json").read_text())["networks"]
WANTED = os.environ.get("WALLETS_FORK", "")
sqlite = sqlite_world

pytestmark = [chain_tests.pytestmark, pytest.mark.skipif(not WANTED, reason="only in the wallets workflow (WALLETS_FORK)")]


class Real(Gateway):
    """Asks the main network itself what its pools pay: a copy would fetch every slot one by one."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self.url, self.asking = url, False

    def networks(self) -> dict[str, dict[str, Any]]:
        d = C.networks()
        return {n: {**x, "rpc": self.url} for n, x in d.items()} if self.asking else d

    def pool_quotes(self, network: str, asks: list[tuple[bytes, int]]) -> list[int | None]:
        outer, self.asking = self.asking, True               # it calls itself with fewer
        try:
            return super().pool_quotes(network, asks)
        finally:
            self.asking = outer


@pytest.mark.parametrize("name", [n for n in NETS if WANTED == "all" or n in WANTED.split(",")])
def test_a_coin_pays_through_the_networks_own_pools(name: str, sqlite: World, monkeypatch: pytest.MonkeyPatch) -> None:
    f, w = NETS[name], sqlite
    for t, want in [(f["usdc"], f["usdc_decimals"]), *((t["token"], t["decimals"]) for t in f["tokens"])]:
        assert int.from_bytes(rpc.call(f["rpc"], t, rpc.selector("decimals()"))[:32], "big") == want, f"{name}: {t} has other decimals"
    net = chain_tests.Net(monkeypatch, fork=f)
    try:
        monkeypatch.setenv("CRI_WALLETS_PRICE_KEY", hex(net.key["price_signer"]))
        dec = f["usdc_decimals"]
        net.record.update(usdc_decimals=dec, start_block=int(rpc.request(chain_tests.RPC, "eth_blockNumber", []), 16),
                          sell={"adapter": net.adapter, "router": f["router"], "quoter": f["quoter"], "via": f["via"], **{k: f[k] for k in ("legacy", "fees") if k in f}},
                          tokens=[{"symbol": "USDC", "token": f["usdc"], "decimals": dec}, {"symbol": f["coin"], "token": C.NATIVE, "decimals": 18, "least": 10**15, "price": f["coin"]}])
        service = Wallets(Real(f["rpc"]))
        monkeypatch.setattr(prices, "LOOK_TIME", 240.0)                          # public nodes are slow, and every route is new
        routes.use(service)

        def look() -> dict[str, dict[str, Any]]:
            service.prices._last.clear()
            service.prices.look(w.db)
            with w.db.transaction("*") as c:
                return {r["token"]: r for r in c.fetchall("SELECT * FROM wallet_prices", ())}
        w.tick()
        rows, coin = look(), f["wrapped_native"].lower()                         # the coin first: public nodes forget the copy's block within minutes
        one = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "fork", "owner": net.at("user")}, 201)
        if f.get("thin"):                                    # its pools pay far under the price: the coin counts as nothing, and nothing is sold
            assert coin not in rows, f"{name} has pools now: take thin off in main_routes.json"
            net.give(one["address"], 100)
            chain_tests.passes(w, net)
            assert w.debit(one, "25", "coffee")["status"] == "declined" and rpc.native_balance(chain_tests.RPC, one["address"]) == 100 * 10**18
        else:
            net.give(one["address"], 200 / rows[coin]["price"])
            chain_tests.passes(w, net)
            seen = w.call("a", "GET", f"/wallets/v1/wallets/{one['wallet_id']}")
            paid = w.debit(one, "25", "coffee")
            print(f"WALLETFORK {name:10} ${seen['value_usd']} of {f['coin']} can pay ${seen['spendable_usd']}; a payment of $25: {paid['status']} {paid.get('reason') or ''}", flush=True)
            assert paid["status"] == "submitted", paid
            chain_tests.passes(w, net)
            assert w.debit(one, "25", "coffee")["status"] == "confirmed"
            assert rpc.balance_of(chain_tests.RPC, f["usdc"], net.record["master"]) == 25 * 10**dec
        net.record["tokens"] += [{**t, "least": 1} for t in f["tokens"]]
        rows = look()                                                            # the main network itself is asked, not the copy
        for t in [{"symbol": f["coin"], "token": f["wrapped_native"]}, *f["tokens"]]:
            r = rows.get(t["token"].lower())
            if r is None:
                print(f"WALLETROUTE {name:10} {t['symbol']:6} can't pay: no price, or the pools and the exchange disagree", flush=True)
                continue
            a = S.Asset(name, t["symbol"], t["token"], 1_000 / r["price"], r["price"], 1.0, r["depth"], max(r["daily_vol"], 0.05), r["fee"])
            print(f"WALLETROUTE {name:10} {t['symbol']:6} ${r['price']:<12.6g} within 2%: ${r['depth']:>9,.0f}  fee {r['fee']:.2%}  $1,000 of it pays ${S.spendable(a):,.0f}"
                  f"  hops {(len(r['path']) // 2 - 20) // 23}", flush=True)
    finally:
        net.stop()
