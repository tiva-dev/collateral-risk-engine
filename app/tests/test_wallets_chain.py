"""The wallet service against its real contracts, put on a private chain by the real deploy script (26 Dec 2026).
Everywhere else the service is tested on a made-up chain; here every read, signature and event is the contracts' own."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from app.onchain import evm, rpc
from app.tests.test_wallets import World
from app.tests.test_wallets import w as sqlite_world
from app.wallets import chain as C
from app.wallets import routes
from app.wallets.gateway import Gateway
from app.wallets.service import Wallets

WALLETS = Path(__file__).resolve().parents[2] / "wallets"
RPC, CHAIN_ID = "https://rehearsal.invalid", 31337
ROLES = ("owner", "operator", "spare_operator", "price_signer", "spare_price_signer", "guardian", "user", "payer")
sqlite = sqlite_world                                                            # its fixture, under another name

pytestmark = pytest.mark.skipif(not (shutil.which("anvil") and shutil.which("forge") and (WALLETS / "lib/forge-std/src").is_dir()),
                                reason="needs Foundry and the contracts' dependencies")


class Net:
    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.key = {r: secrets.randbits(250) + 1 for r in ROLES}
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.proc = subprocess.Popen(["anvil", "--port", str(port), "--chain-id", str(CHAIN_ID), "--silent"])
        real = urllib.request.urlopen

        def urlopen(req: Any, timeout: float = 20, **kw: Any) -> Any:
            url = req if isinstance(req, str) else req.full_url
            if not url.startswith(RPC):
                raise urllib.error.URLError(f"the rehearsal reaches nothing outside: {url}")
            return real(urllib.request.Request(self.url, data=req.data, headers=dict(req.headers)), timeout=timeout)

        patch.setattr(urllib.request, "urlopen", urlopen)
        patch.setenv("CRI_WALLETS_OPERATOR_KEY", hex(self.key["operator"]))
        for _ in range(100):
            try:
                rpc.request(RPC, "eth_chainId", [])
                break
            except OSError:
                time.sleep(0.1)
        for k in self.key.values():
            rpc.request(RPC, "anvil_setBalance", [evm.address_of(k), hex(10**21)])
        first = self.deploy()
        assert self.deploy() == first, "a second run changed something"
        self.record: dict[str, Any] = {"rpc": RPC, "chain_id": CHAIN_ID, "hub": first["hub"], "usdc": first["usdc"], "usdc_decimals": 6, "wrapped_native": C.NATIVE,
                       "master": first["master"], "start_block": 0, "depth": 2, "tokens": [{"symbol": "USDC", "token": first["usdc"], "decimals": 6}]}
        patch.setattr(C, "networks", lambda: {"rehearsal": self.record})

    def at(self, who: str) -> str:
        return evm.address_of(self.key[who])

    def deploy(self) -> dict[str, str]:
        env = {**os.environ, "CHAIN_ID": str(CHAIN_ID), "PRIVATE_KEY": hex(self.key["owner"]), "MASTER_REF": "0x" + C.onchain_ref("tiva", "master").hex(),
               **{r.upper(): self.at(r) for r in ROLES[1:6]}}
        solc = os.environ.get("REHEARSAL_SOLC")
        out = subprocess.run(["forge", "script", "script/DeployWallets.s.sol", "--tc", "DeployWallets", "--rpc-url", self.url, "--broadcast",
                              *(["--offline", "--use", solc] if solc else [])],
                             cwd=WALLETS, env=env, capture_output=True, text=True, timeout=1500, check=False)
        got = dict(re.findall(r"WALLETSDEPLOY (\w+) (0x[0-9a-fA-F]{40})", out.stdout))
        assert set(got) == {"usdc", "hub", "implementation", "connected", "master"}, (out.stdout + out.stderr)[-3000:]
        return got

    def send(self, who: str, to: str, sig: str, *args: Any) -> str:
        data = subprocess.run(["cast", "calldata", sig, *(str(a) for a in args)], capture_output=True, text=True, check=True).stdout.strip()
        tx = rpc.send(RPC, CHAIN_ID, self.key[who], to, bytes.fromhex(data[2:]))
        for _ in range(200):
            if r := rpc.request(RPC, "eth_getTransactionReceipt", [tx]):
                assert int(r["status"], 16) == 1, f"{sig} failed"
                break
            time.sleep(0.02)
        return tx

    def pay(self, to: str, dollars: float) -> None:
        self.send("owner", self.record["usdc"], "mint(address,uint256)", to, int(dollars * 1e6))

    def usdc(self, who: str) -> float:
        return rpc.balance_of(RPC, self.record["usdc"], who) / 1e6

    def blocks(self, n: int = 3) -> None:
        rpc.request(RPC, "anvil_mine", [hex(n)])

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(10)
        shutil.rmtree(WALLETS / "broadcast/DeployWallets.s.sol" / str(CHAIN_ID), ignore_errors=True)


@pytest.fixture(scope="module")
def net() -> Iterator[Net]:
    with pytest.MonkeyPatch.context() as patch:
        n = Net(patch)
        try:
            yield n
        finally:
            n.stop()


@pytest.fixture
def world(sqlite: World, net: Net) -> World:
    routes.use(Wallets(Gateway()))
    sqlite.tick()                                                                # sets where scanning starts
    return sqlite


def passes(w: World, net: Net, n: int = 4) -> None:
    for _ in range(n):
        net.blocks()
        w.tick()


def test_deposit_payment_transfer_and_sweep(world: World, net: Net) -> None:
    w = world
    master = w.call("tiva", "POST", "/admin/wallets/master", {"ref": "master", "owner": net.at("owner")}, 201)
    assert master["address"] == net.record["master"], "the API and the contract disagree about the Master wallet"
    one = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "u1", "owner": net.at("user")}, 201)
    net.pay(one["address"], 100)                                                 # before there is any contract there
    passes(w, net)
    assert Gateway().deployed("rehearsal", one["address"]), "the first deposit didn't set the wallet up"

    began = time.perf_counter()
    paid = w.debit(one, "60.25", "tap-1")
    took = time.perf_counter() - began
    print(f"REHEARSAL a payment was accepted in {took * 1000:.0f} ms", flush=True)
    assert paid["status"] in ("submitted", "confirmed"), paid
    again = w.debit(one, "60.25", "tap-1")
    assert again["tx_id"] == paid["tx_id"]
    passes(w, net)
    assert net.usdc(net.record["master"]) == pytest.approx(60.25) and net.usdc(one["address"]) == pytest.approx(39.75)
    assert w.debit(one, "60.25", "tap-1")["status"] == "confirmed"
    assert w.debit(one, "39.76", "tap-2").get("status") == "declined"            # a cent more than there is

    t = w.call("a", "POST", f"/wallets/v1/wallets/{one['wallet_id']}/transfers", {"network": "rehearsal", "token": "USDC", "amount": "9.75", "to": net.at("payer")})
    m = t["typed_data"]["message"]
    digest = C.transfer_digest(CHAIN_ID, one["address"], m["token"], int(m["amount"]), m["to"], int(m["nonce"]), int(m["deadline"]))
    done = w.call("a", "POST", f"/wallets/v1/transfers/{t['tx_id']}/signature", {"signature": "0x" + C.sign(net.key["user"], digest).hex()})
    assert done["status"] == "submitted", done
    passes(w, net)
    assert net.usdc(net.at("payer")) == pytest.approx(9.75) and net.usdc(one["address"]) == pytest.approx(30)

    treasury = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "treasury", "ref": "t", "owner": net.at("user")}, 201)
    child = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "c1", "parent_id": treasury["wallet_id"]}, 201)
    net.pay(child["address"], 25)
    passes(w, net, 8)
    assert net.usdc(treasury["address"]) == pytest.approx(25) and net.usdc(child["address"]) == 0

    rows = w.call("a", "GET", "/wallets/v1/transactions?limit=50")
    text = json.dumps(rows)
    assert all(f'"{k}"' in text for k in ("deposit", "transfer", "sweep"))


def test_a_strangers_signature_moves_nothing(world: World, net: Net) -> None:
    w = world
    one = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "victim", "owner": net.at("user")}, 201)
    net.pay(one["address"], 50)
    passes(w, net)
    t = w.call("a", "POST", f"/wallets/v1/wallets/{one['wallet_id']}/transfers", {"network": "rehearsal", "token": "USDC", "amount": "50", "to": net.at("payer")})
    m = t["typed_data"]["message"]
    digest = C.transfer_digest(CHAIN_ID, one["address"], m["token"], int(m["amount"]), m["to"], int(m["nonce"]), int(m["deadline"]))
    w.call("a", "POST", f"/wallets/v1/transfers/{t['tx_id']}/signature", {"signature": "0x" + C.sign(net.key["payer"], digest).hex()})
    passes(w, net)
    assert net.usdc(one["address"]) == 50


def test_the_guardian_stops_a_stolen_operator_at_once(world: World, net: Net) -> None:
    w = world
    one = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "stolen-op", "owner": net.at("user")}, 201)
    net.pay(one["address"], 40)
    passes(w, net)
    with pytest.raises(rpc.Reverted):                                            # even Tiva's key pays only a listed destination
        net.send("operator", one["address"], "debit(bytes32,address,uint256,(address,uint256,uint256,address,bytes,(uint256,uint64,bytes))[])",
                 "0x" + "ab" * 32, net.at("payer"), 10**6, "[]")
    net.send("guardian", net.record["hub"], "removeOperator(address)", net.at("operator"))
    out = w.call("tiva", "POST", f"/admin/wallets/{one['wallet_id']}/debits", {"amount": "5", "reference": "after"})
    assert out.get("status") not in ("submitted", "confirmed"), out
    assert net.usdc(one["address"]) == 40
    net.send("owner", net.record["hub"], "setOperator(address,bool)", net.at("operator"), "true")          # there when it opened: back at once
    assert w.debit(one, "5", "back")["status"] in ("submitted", "confirmed")
    passes(w, net)
    assert net.usdc(one["address"]) == 35
