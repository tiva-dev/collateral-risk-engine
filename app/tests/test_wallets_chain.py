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
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from app.onchain import evm, quotes, rpc
from app.tests.test_wallets import World
from app.tests.test_wallets import w as sqlite_world
from app.wallets import chain as C
from app.wallets import routes
from app.wallets.gateway import Gateway
from app.wallets.service import Wallets

WALLETS = Path(__file__).resolve().parents[2] / "wallets"
RPC, CHAIN_ID = "https://rehearsal.invalid", 31337
ROLES = ("owner", "operator", "spare_operator", "price_signer", "spare_price_signer", "guardian", "user", "payer", "holder", "holder2", "holder3")
sqlite = sqlite_world                                                            # its fixture, under another name

pytestmark = pytest.mark.skipif(not (shutil.which("anvil") and shutil.which("forge") and (WALLETS / "lib/forge-std/src").is_dir()),
                                reason="needs Foundry and the contracts' dependencies")


class Net:
    """A private chain with the contracts on it. ``fork``: a copy of a main network instead of an empty one, with its real
    dollar, coin and pools (app/tests/test_wallets_fork.py)."""

    def __init__(self, patch: pytest.MonkeyPatch, fork: dict[str, Any] | None = None) -> None:
        self.key = {r: secrets.randbits(250) + 1 for r in ROLES}
        self.lag = 0.0                                                           # seconds each question to the network takes
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.proc = subprocess.Popen(["anvil", "--port", str(port), "--chain-id", str(CHAIN_ID), "--silent", *(["--fork-url", fork["rpc"]] if fork else [])])
        real = urllib.request.urlopen

        def urlopen(req: Any, timeout: float = 20, **kw: Any) -> Any:
            url = req if isinstance(req, str) else req.full_url
            if fork and url.startswith((fork["rpc"], "https://api.exchange.coinbase.com/", "https://api.kraken.com/")):
                return real(req, timeout=timeout, **kw)
            if not url.startswith(RPC):
                raise urllib.error.URLError(f"the rehearsal reaches nothing outside: {url}")
            time.sleep(self.lag)
            return real(urllib.request.Request(self.url, data=req.data, headers=dict(req.headers)), timeout=timeout)

        patch.setattr(urllib.request, "urlopen", urlopen)
        patch.setenv("CRI_WALLETS_OPERATOR_KEY", hex(self.key["operator"]))
        for _ in range(600 if fork else 100):
            try:
                rpc.request(RPC, "eth_chainId", [])
                break
            except OSError:
                time.sleep(0.1)
        for k in self.key.values():
            rpc.request(RPC, "anvil_setBalance", [evm.address_of(k), hex(10**21)])
        self.given = {"USDC": fork["usdc"]} if fork else {}
        if fork:
            self.weth, self.pools = fork["wrapped_native"], fork["router"]
        else:
            subprocess.run(["forge", "build", "test/Mocks.sol", *self.compiler()], cwd=WALLETS, capture_output=True, text=True, timeout=1500, check=True)
            self.weth, self.pools, self.many = self.make("Wrapped"), self.make("Pools"), self.make("Many")
            self.wiki = self.make("Token", "constructor(string,uint8)", "WIKI", "18")
        first = self.deploy()
        assert self.deploy() == first, "a second run changed something"
        self.record: dict[str, Any] = {"rpc": RPC, "chain_id": CHAIN_ID, "hub": first["hub"], "usdc": first["usdc"], "usdc_decimals": 6, "wrapped_native": self.weth,
                       "master": first["master"], "connected": first["connected"], "start_block": 0, "depth": 2, "test_network": True, "tokens": [{"symbol": "USDC", "token": first["usdc"], "decimals": 6},
                                                 {"symbol": "ETH", "token": C.NATIVE, "decimals": 18, "least": 10**15}]}
        self.adapter = first["adapter"]
        patch.setattr(C, "networks", lambda: {"rehearsal": self.record})

    def at(self, who: str) -> str:
        return evm.address_of(self.key[who])

    def compiler(self) -> list[str]:
        solc = os.environ.get("REHEARSAL_SOLC")
        return ["--offline", "--use", solc] if solc else []

    def make(self, name: str, *args: str) -> str:
        """One of the contracts' own test mocks."""
        code = json.loads((WALLETS / f"out/Mocks.sol/{name}.json").read_text())["bytecode"]["object"]
        out = subprocess.run(["cast", "send", "--json", "--rpc-url", self.url, "--private-key", f"0x{self.key['payer']:064x}", "--create", code, *args],
                             capture_output=True, text=True, check=True)
        return evm.checksum(json.loads(out.stdout)["contractAddress"])

    def deploy(self) -> dict[str, str]:
        env = {**os.environ, "CHAIN_ID": str(CHAIN_ID), "PRIVATE_KEY": hex(self.key["owner"]), "MASTER_REF": "0x" + C.onchain_ref("tiva", "master").hex(),
               **{r.upper(): self.at(r) for r in ROLES[1:6]}, "ROUTER": self.pools, "WRAPPED_NATIVE": self.weth, **self.given}
        out = subprocess.run(["forge", "script", "script/DeployWallets.s.sol", "--tc", "DeployWallets", "--rpc-url", self.url, "--broadcast",
                              *self.compiler()],
                             cwd=WALLETS, env=env, capture_output=True, text=True, timeout=1500, check=False)
        got = dict(re.findall(r"WALLETSDEPLOY (\w+) (0x[0-9a-fA-F]{40})", out.stdout))
        assert set(got) == {"usdc", "hub", "implementation", "connected", "master", "adapter"}, (out.stdout + out.stderr)[-3000:]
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

    def give(self, to: str, coin: float) -> None:
        rpc.request(RPC, "anvil_setBalance", [to, hex(rpc.native_balance(RPC, to) + int(coin * 1e18))])

    def pool(self, token: str, fee: int, tokens: int, dollars: int) -> None:
        path = token.lower() + fee.to_bytes(3, "big").hex() + self.record["usdc"][2:].lower()
        self.send("payer", self.pools, "set(bytes,uint256,uint256)", path, tokens * 10**18, dollars * 10**6)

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
    routes.use(Wallets(Gateway()))                                               # with the looks at balances on
    sqlite.tick()                                                                # sets where scanning starts
    return sqlite


def passes(w: World, net: Net, n: int = 4) -> None:
    for _ in range(n):
        net.blocks()
        w.tick()
        routes.service().prices.look(w.db)                                       # a job of its own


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


# ---------------------------------------------------------------------------- the user's own wallet, connected

def _connect(w: World, net: Net, who: str, partner: str, ref: str, limit: str = "100", approve: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    one = w.call(partner, "POST", "/wallets/v1/wallets", {"kind": "connected", "ref": ref, "owner": net.at(who)}, 201)
    ask = w.call(partner, "POST", f"/wallets/v1/wallets/{one['wallet_id']}/connections", {"network": "rehearsal", "daily_limit": limit}, 201)
    m = ask["typed_data"]["message"]
    digest = C.connect_digest(CHAIN_ID, net.record["connected"], m["user"], int(m["dailyLimit"]), int(m["nonce"]), int(m["deadline"]))
    if approve:
        rpc.send(RPC, CHAIN_ID, net.key[who], ask["approvals"][0]["to"], bytes.fromhex(ask["approvals"][0]["data"][2:]))
    out = w.call(partner, "POST", f"/wallets/v1/connections/{ask['tx_id']}/signature", {"signature": "0x" + C.sign(net.key[who], digest).hex()})
    assert out.get("status") == "submitted", out
    passes(w, net, 2)
    return one, ask


def test_a_connected_wallet_pays_within_its_limit(world: World, net: Net) -> None:
    w = world
    me = net.at("holder")
    net.pay(me, 500)
    before = net.usdc(net.record["master"])
    bare = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "connected", "ref": "bare", "owner": me}, 201)
    assert bare["address"] == me
    assert w.debit(bare, "5", "x")["reason"] == "not_connected"                  # an address alone is nothing
    one, _ = _connect(w, net, "holder", "a", "mine")
    seen = w.call("a", "GET", f"/wallets/v1/wallets/{one['wallet_id']}")
    assert seen["connections"][0] | {"disconnect": 0} == {"network": "rehearsal", "connected": True, "daily_limit": "100.000000", "spent_today": "0.000000", "disconnect": 0}
    assert seen["spendable_usd"] == 500
    paid = w.debit(one, "60", "tap-1")
    assert paid["status"] == "submitted", paid
    assert w.debit(one, "60", "tap-2")["reason"] == "over_daily_limit"           # before the first is even in a block
    passes(w, net)
    assert w.debit(one, "60", "tap-1")["status"] == "confirmed"
    assert net.usdc(me) == 440 and net.usdc(net.record["master"]) == pytest.approx(before + 60)
    assert w.debit(one, "40.01", "tap-3")["reason"] == "over_daily_limit"
    assert w.debit(bare, "5", "y")["reason"] == "not_connected"                  # the same address, a record nobody signed for

    # the user takes their money away: the next payment is declined, not promised
    net.send("holder", net.record["usdc"], "transfer(address,uint256)", net.at("payer"), int(435e6))
    assert w.debit(one, "20", "tap-4")["status"] == "declined"
    assert w.debit(one, "5", "tap-5")["status"] == "submitted"
    passes(w, net)
    gone = w.call("a", "POST", f"/wallets/v1/wallets/{one['wallet_id']}/transfers", {"network": "rehearsal", "token": "USDC", "amount": "1", "to": me})
    assert gone["detail"]["code"] == "not_ours"
    net.pay(me, 50)
    assert w.call("a", "POST", f"/wallets/v1/wallets/{one['wallet_id']}/disconnect")["disconnected"] == 1
    assert w.debit(one, "1", "tap-6")["reason"] == "not_connected"               # though the chain still has the connection
    assert w.call("a", "GET", "/wallets/v1/transactions?type=deposit")["transactions"] == []      # their own receipts are not ours to list


def test_one_partner_cannot_spend_what_was_signed_for_another(world: World, net: Net) -> None:
    w = world
    net.pay(net.at("holder2"), 300)
    theirs, _ = _connect(w, net, "holder2", "a", "card")
    assert w.debit(theirs, "10", "a1")["status"] == "submitted"
    passes(w, net)
    copy = w.call("b", "POST", "/wallets/v1/wallets", {"kind": "connected", "ref": "steal", "owner": net.at("holder2")}, 201)
    ask = w.call("b", "POST", f"/wallets/v1/wallets/{copy['wallet_id']}/connections", {"network": "rehearsal", "daily_limit": "9999"}, 201)
    m = ask["typed_data"]["message"]
    forged = C.sign(net.key["payer"], C.connect_digest(CHAIN_ID, net.record["connected"], m["user"], int(m["dailyLimit"]), int(m["nonce"]), int(m["deadline"])))
    assert w.call("b", "POST", f"/wallets/v1/connections/{ask['tx_id']}/signature", {"signature": "0x" + forged.hex()})["detail"]["code"] == "refused"
    assert w.debit(copy, "10", "b1")["reason"] == "not_connected"
    assert net.usdc(net.at("holder2")) == 290
    moved, _ = _connect(w, net, "holder2", "b", "moved", "50")                    # signed for the other partner: from now on it is theirs
    assert w.debit(moved, "10", "b2")["status"] == "submitted" and w.debit(theirs, "10", "a2")["reason"] == "not_connected"
    passes(w, net)
    net.send("holder2", net.record["connected"], "disconnect(uint64)", 0)         # by the user, on the network: at once, for everyone
    assert w.debit(moved, "10", "b3")["reason"] == "not_connected"


# ---------------------------------------------------------------------------- speed, and the hub's own changes

def test_a_payment_is_decided_well_under_a_second_on_a_slow_network(world: World, net: Net) -> None:
    w = world
    one = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "fast", "owner": net.at("user")}, 201)
    net.pay(one["address"], 100)
    passes(w, net)
    net.lag, took = 0.15, []                                                     # a far-away node: 150 ms for every answer
    try:
        for i in range(3):
            began = time.perf_counter()
            assert w.debit(one, "10", f"fast-{i}")["status"] == "submitted"
            took.append(time.perf_counter() - began)
    finally:
        net.lag = 0.0
    print(f"REHEARSAL at 150 ms an answer, payments took {', '.join(f'{t * 1000:.0f}' for t in took)} ms", flush=True)
    assert sorted(took)[1] < 0.75 and took[0] < 0.9                                                      # the first one too
    passes(w, net)
    assert net.usdc(one["address"]) == 70


def test_a_change_to_the_hub_is_told_once(world: World, net: Net, capsys: pytest.CaptureFixture[str]) -> None:
    passes(world, net, 2)
    capsys.readouterr()
    net.send("owner", net.record["hub"], "proposeGuardian(address)", net.at("payer"))
    passes(world, net, 3)
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines() if "wallets_alarm" in x]
    assert len(out) == 1 and len(out[0]["say"]) == 1
    assert "URGENT: a new guardian" in out[0]["say"][0] and net.at("payer") in out[0]["say"][0]


def test_the_networks_own_coin_and_money_that_came_before_the_wallet(world: World, net: Net) -> None:
    w = world
    ref = C.onchain_ref("a", "early")
    early = C.wallet_address(net.record["hub"], net.at("user"), ref)
    net.pay(early, 12)                                                           # before anyone asked for this wallet
    passes(w, net, 2)
    one = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "early", "owner": net.at("user")}, 201)
    assert one["address"] == early

    def came() -> list[tuple[str, str]]:
        rows = w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={one['wallet_id']}&type=deposit")["transactions"]
        return [(r["token"], r["amount"]) for r in reversed(rows)]
    passes(w, net)
    assert came() == [(net.record["usdc"], "12.000000")] and Gateway().deployed("rehearsal", early)
    net.pay(early, 3)
    net.give(early, 2)
    passes(w, net)
    assert sorted(came()) == sorted([(net.record["usdc"], "12.000000"), (net.record["usdc"], "3.000000"), (C.NATIVE, "2." + "0" * 18)])

    t = w.call("a", "POST", f"/wallets/v1/wallets/{one['wallet_id']}/transfers", {"network": "rehearsal", "token": "ETH", "amount": "0.5", "to": net.at("holder")})
    m = t["typed_data"]["message"]
    digest = C.transfer_digest(CHAIN_ID, early, m["token"], int(m["amount"]), m["to"], int(m["nonce"]), int(m["deadline"]))
    assert w.call("a", "POST", f"/wallets/v1/transfers/{t['tx_id']}/signature", {"signature": "0x" + C.sign(net.key["user"], digest).hex()})["status"] == "submitted"
    passes(w, net, 6)
    assert len(came()) == 3                                                      # half an ether out is not a deposit, nor hides one

    treasury = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "treasury", "ref": "coin-t", "owner": net.at("user")}, 201)
    child = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "coin-c", "parent_id": treasury["wallet_id"]}, 201)
    passes(w, net, 2)
    net.give(child["address"], 1)
    passes(w, net, 9)
    assert int(rpc.request(RPC, "eth_getBalance", [treasury["address"], "latest"]), 16) == 10**18
    rows = w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={treasury['wallet_id']}&type=deposit")["transactions"]
    assert rows == []                                                            # the partner heard of it at the child


# ---------------------------------------------------------------------------- paying with something else than USDC

@pytest.fixture
def market(world: World, net: Net, monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Two pools: ether, which an exchange also prices, and a memecoin that only its pool prices, watched for a day."""
    said = {"ETH": 4_000.0}
    monkeypatch.setattr(quotes, "live_coin", lambda s, now: quotes.Quote(said[s], now) if s in said else None)
    monkeypatch.setattr(quotes, "second_source", lambda *a, **k: None)
    monkeypatch.setenv("CRI_WALLETS_PRICE_KEY", hex(net.key["price_signer"]))
    monkeypatch.setitem(net.record, "sell", {"adapter": net.adapter, "router": net.pools, "quoter": net.pools, "multicall": net.many})
    monkeypatch.setitem(net.record, "tokens", [net.record["tokens"][0], {**net.record["tokens"][1], "price": "ETH"},
                                               {"symbol": "WIKI", "token": net.wiki, "decimals": 18, "least": 10**18}])
    net.pay(net.pools, 10_000_000)
    net.pool(net.weth, 500, 2_000, 8_000_000)
    net.pool(net.wiki, 3_000, 2_000_000_000, 4_000_000)                    # $0.002 each
    now = int(time.time())
    with world.db.transaction("*") as c:
        for i in range(1_440):
            c.execute("INSERT INTO wallet_price_history (network, token, at, price) VALUES (%s,%s,%s,%s)",
                      ("rehearsal", net.wiki.lower(), now - 60 * (1_440 - i), 0.002 * (1 + 0.002 * (i % 2))))
    return said


def _with(w: World, net: Net, ref: str, dollars: float = 0, eth: float = 0, wiki: int = 0) -> dict[str, Any]:
    one = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": ref, "owner": net.at("user")}, 201)
    if dollars:
        net.pay(one["address"], dollars)
    if eth:
        net.give(one["address"], eth)
    if wiki:
        net.send("payer", net.wiki, "mint(address,uint256)", one["address"], wiki * 10**18)
    passes(w, net)
    return w.call("a", "GET", f"/wallets/v1/wallets/{one['wallet_id']}")


def test_ether_pays_like_dollars(world: World, net: Net, market: dict[str, float]) -> None:
    w, master = world, net.usdc(net.record["master"])
    one = _with(w, net, "eth", eth=1)
    assert one["value_usd"] == 4_000
    assert 0.97 * 4_000 < one["spendable_usd"] < 4_000, one                       # nearly all of it
    paid = w.debit(one, "1000", "tv")
    assert paid["status"] == "submitted", paid
    passes(w, net)
    assert w.debit(one, "1000", "tv")["status"] == "confirmed"
    assert net.usdc(net.record["master"]) == pytest.approx(master + 1_000)
    left = w.call("a", "GET", f"/wallets/v1/wallets/{one['wallet_id']}")
    assert 2_950 < left["value_usd"] < 3_001 and 0 <= net.usdc(one["address"]) < 25     # the change is the owner's
    assert w.debit(one, "3500", "too-much")["status"] == "declined"


def test_a_memecoin_pays_and_only_what_its_market_can_take(world: World, net: Net, market: dict[str, float]) -> None:
    w = world
    one = _with(w, net, "wiki", dollars=20, wiki=1_000_000)
    assert one["value_usd"] == pytest.approx(2_020, rel=0.01) and one["spendable_usd"] > 1_900, one
    assert w.debit(one, "120", "shoes")["status"] == "submitted"
    passes(w, net)
    left = w.call("a", "GET", f"/wallets/v1/wallets/{one['wallet_id']}")
    assert left["value_usd"] == pytest.approx(1_900, rel=0.01)
    whale = _with(w, net, "whale", wiki=1_000_000_000)                            # two million dollars by its price
    assert whale["value_usd"] > 1_900_000 and whale["spendable_usd"] < 60_000, whale


def test_a_sale_that_is_refused_is_made_from_the_rest(world: World, net: Net, market: dict[str, float]) -> None:
    w = world
    one = _with(w, net, "both", eth=0.1, wiki=1_000_000)
    w.call("a", "GET", f"/wallets/v1/wallets/{one['wallet_id']}")
    net.pool(net.weth, 500, 2_000, 4_000_000)                                    # ether's pool is hit in the seconds after we looked
    got = w.debit(one, "50", "tap")
    assert got["status"] == "submitted", got
    passes(w, net)
    assert w.debit(one, "50", "tap")["status"] == "confirmed"
    assert rpc.native_balance(RPC, one["address"]) == 10**17                     # not sold for half
    seen = w.call("a", "GET", f"/wallets/v1/wallets/{one['wallet_id']}")
    with w.db.transaction("*") as c:
        old = c.fetchone("SELECT at FROM wallet_prices WHERE token=%s", (net.weth.lower(),))["at"]
        c.execute("UPDATE wallet_prices SET at=%s WHERE token=%s", (old - 61, net.weth.lower()))
    row = next(b for b in w.call("a", "GET", f"/wallets/v1/wallets/{one['wallet_id']}")["balances"] if b["symbol"] == "ETH")
    assert row["spendable_usd"] == 0, seen                                       # the exchange and the pool disagree, so no new price: it counts for nothing


def test_a_price_nobody_at_tiva_signed_sells_nothing(world: World, net: Net, market: dict[str, float], monkeypatch: pytest.MonkeyPatch) -> None:
    w = world
    one = _with(w, net, "forged", eth=0.1)
    monkeypatch.setenv("CRI_WALLETS_PRICE_KEY", hex(net.key["payer"]))
    with w.db.transaction("*") as c:
        c.execute("DELETE FROM wallet_prices", ())
    passes(w, net, 1)
    got = w.debit(one, "50", "tap")
    assert got["status"] == "declined" and got["reason"] == "refused_by_network", got
    assert rpc.native_balance(RPC, one["address"]) == 10**17


def test_a_payment_that_sells_is_decided_within_a_second_too(world: World, net: Net, market: dict[str, float]) -> None:
    w = world
    one = _with(w, net, "fast-eth", eth=1)
    net.lag, took = 0.15, []
    try:
        for i in range(3):
            began = time.perf_counter()
            assert w.debit(one, "10", f"sell-{i}")["status"] == "submitted"
            took.append(time.perf_counter() - began)
    finally:
        net.lag = 0.0
    print(f"REHEARSAL at 150 ms an answer, payments with a sale took {', '.join(f'{t * 1000:.0f}' for t in took)} ms", flush=True)
    assert sorted(took)[1] < 1.0                                                 # one can be unlucky on a busy test machine
    passes(w, net)


# ---------------------------------------------------------------------------- what the agents' review of 26 December 2026 found

@contextmanager
def _one_block(net: Net) -> Iterator[None]:
    """Everything sent in here lands in the same block, in the order of its fees."""
    rpc.request(RPC, "evm_setAutomine", [False])
    try:
        yield
        net.blocks(1)
    finally:
        rpc.request(RPC, "evm_setAutomine", [True])


def _wrapped_too(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(net.record, "tokens", [*net.record["tokens"], {"symbol": "WETH", "token": net.weth, "decimals": 18, "price": "ETH", "least": 10**15}])


def test_what_a_sale_brings_is_not_a_deposit_and_only_dollars_are_guaranteed(world: World, net: Net, market: dict[str, float]) -> None:
    w = world
    one = _with(w, net, "sale-dep", dollars=50, eth=1)

    def came() -> list[str]:
        return [x["amount"] for x in w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={one['wallet_id']}&type=deposit")["transactions"]]
    before = came()
    assert w.debit(one, "20", "dollars")["guaranteed"] is True                   # only Tiva can move them
    sold = w.debit(one, "1000", "tv")
    assert sold["status"] == "submitted" and sold["guaranteed"] is False          # the market can still move before the block
    passes(w, net)
    assert came() == before and w.debit(one, "1000", "tv")["guaranteed"] is True


def test_one_shallow_market_is_not_promised_to_every_payment(world: World, net: Net, market: dict[str, float]) -> None:
    w = world
    net.pool(net.wiki, 3_000, 2_000_000, 4_000)                                  # 4,000 dollars a side
    routes.service().prices._paths.clear()
    whale = _with(w, net, "shallow", wiki=1_000_000_000)
    amount = str(int(whale["spendable_usd"] * 0.45))
    assert 10 <= int(amount) < 60
    with _one_block(net):
        got = [w.debit(whale, amount, f"m{i}")["status"] for i in range(6)]
    assert got[0] == "submitted" and got[-1] == "declined"
    passes(w, net, 6)
    end = [w.debit(whale, amount, f"m{i}")["status"] for i in range(6)]
    assert end == [{"submitted": "confirmed"}.get(x, x) for x in got], (got, end)    # nobody was promised what failed later


def test_ether_and_wrapped_ether_share_one_market(world: World, net: Net, market: dict[str, float], monkeypatch: pytest.MonkeyPatch) -> None:
    w = world
    _wrapped_too(net, monkeypatch)
    now = int(time.time())
    with w.db.transaction("*") as c:
        for i in range(1_440):
            c.execute("INSERT INTO wallet_price_history (network, token, at, price) VALUES (%s,%s,%s,%s)", ("rehearsal", net.weth.lower(), now - 60 * (1_440 - i), 4_000.0))
    net.pool(net.weth, 500, 500, 2_000_000)
    net.send("payer", net.weth, "mint(address,uint256)", C.wallet_address(net.record["hub"], net.at("user"), C.onchain_ref("a", "two")), 20 * 10**18)
    one = _with(w, net, "two", eth=20)
    assert one["value_usd"] > 150_000 and one["spendable_usd"] < 45_000, one
    got = w.debit(one, str(int(one["spendable_usd"] * 0.98)), "car")
    assert got["status"] == "submitted", (got["reason"], got["uses"], one["spendable_usd"], [(b["symbol"], b["spendable_usd"]) for b in one["balances"]])
    passes(w, net)
    assert w.debit(one, got["amount"], "car")["status"] == "confirmed"


def test_a_payment_turned_back_by_the_market_is_made_again(world: World, net: Net, market: dict[str, float]) -> None:
    w = world
    one = _with(w, net, "accepted", eth=1, wiki=1_000_000)
    before = net.usdc(net.record["master"])
    with _one_block(net):
        paid = w.debit(one, "500", "television")
        assert paid["status"] == "submitted" and paid["uses"][0]["symbol"] == "WIKI"
        path = net.wiki.lower() + "000bb8" + net.record["usdc"][2:].lower()       # someone empties the pool in front of it
        data = subprocess.run(["cast", "calldata", "set(bytes,uint256,uint256)", path, str(2_000_000_000 * 10**18), str(1_000 * 10**6)], capture_output=True, text=True, check=True)
        subprocess.run(["cast", "send", "--async", "--rpc-url", net.url, "--private-key", f"0x{net.key['holder']:064x}", "--gas-price", "500gwei", "--priority-gas-price", "400gwei",
                        "--gas-limit", "300000", net.pools, data.stdout.strip()], capture_output=True, text=True, check=True)
    passes(w, net, 6)
    end = w.debit(one, "500", "television")
    assert end["status"] == "confirmed" and end["uses"][0]["symbol"] == "ETH", end    # the same payment, from the other coin
    assert net.usdc(net.record["master"]) == pytest.approx(before + 500)               # once
    with w.db.transaction("*") as c:
        x = json.loads(c.fetchone("SELECT details FROM wallet_transactions WHERE tx_id=%s", (paid["tx_id"],))["details"])
    assert x["tries"] == 2 and x["earlier"] == [paid["tx_hash"]]


def test_a_connected_wallets_limit_counts_what_sales_may_lose(world: World, net: Net, market: dict[str, float], monkeypatch: pytest.MonkeyPatch) -> None:
    w, me = world, net.at("holder3")
    monkeypatch.setitem(net.record, "tokens", [net.record["tokens"][0], {"symbol": "WETH", "token": net.weth, "decimals": 18, "price": "ETH", "least": 10**15}])
    net.send("payer", net.weth, "mint(address,uint256)", me, 10**18)
    net.send("holder3", net.weth, "approve(address,uint256)", net.record["connected"], 2**255)
    one, _ = _connect(w, net, "holder3", "a", "limit", "100")
    if have := int(net.usdc(me) * 1e6):
        net.send("holder3", net.record["usdc"], "transfer(address,uint256)", net.at("payer"), have)
    passes(w, net, 2)
    assert w.debit(one, "100", "whole")["reason"] == "over_daily_limit"          # said before it is tried
    with _one_block(net):
        got = [w.debit(one, "49", f"d{i}") for i in range(3)]
    assert [g["status"] for g in got] == ["submitted", "submitted", "declined"], [(g["status"], g["reason"], g["uses"]) for g in got]
    assert got[0]["guaranteed"] is False
    passes(w, net)
    assert [w.debit(one, "49", f"d{i}")["status"] for i in range(2)] == ["confirmed"] * 2


def test_a_smart_account_cannot_make_tiva_pay_for_millions_of_gas(world: World, net: Net) -> None:
    w, who = world, "0x" + f"{0xBEEF00:040x}"
    # isValidSignature that counts down 450,000 times and then says yes
    rpc.request(RPC, "anvil_setCode", [who, "0x62" + f"{450_000:06x}" + "5b600190038060045763" + "1626ba7e" + "60e01b60005260206000f3"])
    one = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "connected", "ref": "burn", "owner": who}, 201)
    ask = w.call("a", "POST", f"/wallets/v1/wallets/{one['wallet_id']}/connections", {"network": "rehearsal", "daily_limit": "1"}, 201)
    assert w.call("a", "POST", f"/wallets/v1/connections/{ask['tx_id']}/signature", {"signature": "0x" + "00" * 65})["detail"]["code"] == "refused"


def test_the_script_does_not_put_back_what_the_guardian_took_off(net: Net) -> None:
    def since() -> int:
        return int.from_bytes(rpc.call(RPC, net.record["hub"], rpc.selector("adapters(address)") + evm.encode((net.adapter, "address")))[:32], "big")
    assert since() > 0
    net.send("guardian", net.record["hub"], "removeAdapter(address)", net.adapter)
    net.deploy()
    was, now = since(), int(rpc.request(RPC, "eth_getBlockByNumber", ["latest", False])["timestamp"], 16)
    assert was == 0 or int.from_bytes(rpc.call(RPC, net.record["hub"], rpc.selector("adapter(address)") + evm.encode((net.adapter, "address"))), "big") == 0, (was, now)
