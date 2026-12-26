"""The wallet service on a made-up chain: what is promised once is never promised twice, only Tiva debits,
partners see only their own wallets, and a payment is never made twice (24 Dec 2026)."""
from __future__ import annotations

import json
import math
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from app.onchain import evm
from app.platform.db import Database, has_transaction
from app.platform.keys import create_tenant, issue_key
from app.platform.schema import migrate
from app.platform.settings import PlatformSettings
from app.tests.test_product_api import create_app_for
from app.wallets import chain, routes
from app.wallets import spendable as S
from app.wallets.gateway import Gateway, GatewayError, NotSetUp, Signed
from app.wallets.service import Wallets

PEPPER = "test-pepper-0123456789"
HUB = "0x000000000000000000000000000000000000cafE"
USDC, WIKI = "0x" + "11" * 20, "0x" + "22" * 20
USER, MASTER, SHOP = "0x" + "b0" * 20, "0x" + "ee" * 20, "0x" + "55" * 20
NETS = {n: {"rpc": "https://x", "chain_id": i, "hub": HUB, "usdc": USDC, "usdc_decimals": 6, "wrapped_native": "0x" + "33" * 20,
            "master": MASTER, "start_block": 0, "tokens": [{"symbol": "USDC", "token": USDC, "decimals": 6}, {"symbol": "WIKICAT", "token": WIKI, "decimals": 18}]}
        for i, n in ((8453, "base"), (42161, "arbitrum"))}


class FakeChain:
    def __init__(self) -> None:
        self.bal: dict[tuple[str, str, str], int] = {}
        self.code: set[tuple[str, str]] = set()
        self.sent: list[dict[str, Any]] = []
        self.state: dict[str, str] = {}
        self.refuse = self.drop = self.down = False
        self.logs: list[dict[str, Any]] = []
        self.block = 100
        self.done: set[tuple[str, str, bytes]] = set()
        self.mined_: dict[str, int] = {}
        self.read_at: list[int] = []
        self.filled: list[int] = []
        self.paid_amount: int | None = None
        self.listed = True
        self.pending, self.latest = 0, 0                    # the network's counts of the operator's transactions
        self.busy = self.unset = False

    def networks(self) -> dict[str, dict[str, Any]]:
        return NETS

    def operator(self) -> str:
        return "0x" + "09" * 20

    def _up(self) -> None:
        if self.down:
            raise OSError("no answer")

    def deployed(self, n: str, a: str) -> bool:
        self._up()
        return (n, a.lower()) in self.code

    def at(self, n: str, floor: int) -> int:
        self._up()
        return max(floor, self.head(n) - 1)

    def balance(self, n: str, token: str, holder: str, block: int) -> int:
        self._up()
        self.read_at.append(block)
        return self.bal.get((n, token.lower(), holder.lower()), 0)

    def decimals(self, n: str, token: str) -> int:
        return 6 if token == USDC else 18

    def market(self, n: str, t: dict[str, Any], amount: float) -> S.Asset:
        return S.Asset(n, t["symbol"], t["token"], amount, 0.002, 1, 40_000, 0.15)

    def route(self, n: str, token: str, amount_in: int) -> dict[str, Any]:
        return {"adapter": "0x" + "77" * 20, "data": b"route", "price": 2, "at": 3, "sig": b"\1" * 65}


    def estimate(self, n: str, to: str, data: bytes, block: int | None = None) -> tuple[int, int]:
        self._up()
        if self.unset:
            raise NotSetUp("no key")
        if self.busy:
            raise RuntimeError("429 too many requests")
        if self.refuse:
            raise GatewayError("execution reverted")
        return 21_000, 10

    def count(self, n: str, block: str = "pending") -> int:
        self._up()
        return self.pending if block == "pending" else self.latest

    def sign(self, n: str, to: str, data: bytes, nonce: int, gas: int, price: int) -> Signed:
        raw = json.dumps([n, nonce, to, data.hex(), price])
        return Signed(nonce, raw, "0x" + evm.keccak256(raw.encode()).hex(), 21_000, price)

    def dearer(self, n: str, to: str, data: bytes, nonce: int, gas: int, price: int) -> Signed:
        return self.sign(n, to, data, nonce, gas, price * 2)

    def paid(self, n: str, wallet: str, did: bytes) -> int:
        if self.paid_amount is None:
            raise RuntimeError("no log of it")
        return self.paid_amount

    def never(self, n: str, sender: str, block: int, done: Any) -> bool:
        return not self.listed

    def fill(self, n: str, nonce: int) -> None:
        self.filled.append(nonce)

    def mined(self, n: str, h: str) -> int:
        return self.mined_.get(h, 0)

    def settled(self, n: str, sender: str) -> tuple[int, int]:
        self._up()
        return self.head(n) - 3, self.latest

    def depth(self, n: str) -> int:
        return 3

    def says(self, n: str, to: str, data: bytes, block: str = "latest") -> bool:
        self._up()
        return (n, to.lower(), data) in self.done or (block == "pending" and (n, "pending", data) in self.done)

    def broadcast(self, n: str, raw: str) -> None:
        if has_transaction():
            raise AssertionError("sent before its record was saved")
        if self.drop:
            raise OSError("connection reset")
        if not any(x["raw"] == raw for x in self.sent):
            _, nonce, to, data, _price = json.loads(raw)
            self.sent.append({"n": n, "raw": raw, "nonce": nonce, "to": to, "data": bytes.fromhex(data)})

    def outcome(self, n: str, hashes: list[str], nonce: int, upto: tuple[int, int], done: Any = None) -> str:
        self._up()
        return next((self.state[h] for h in hashes if h in self.state), "open")

    def hub_logs(self, n: str, topics: list[str], first: int, last: int) -> list[dict[str, Any]]:
        return []

    def head(self, n: str) -> int:
        return self.block

    def deposits(self, n: str, wallets: list[str], first: int, last: int, small: bool = False) -> list[dict[str, Any]]:
        mine = {w.lower() for w in wallets}
        return [x for x in self.logs if x["n"] == n and first <= x["block"] <= last and x["to"].lower() in mine]


class World:
    def __init__(self, client: TestClient, db: Database, keys: dict[str, str], fake: FakeChain) -> None:
        self.c, self.db, self.keys, self.chain, self.n = client, db, keys, fake, 0

    def call(self, who: str, method: str, path: str, body: Any = None, status: int | None = None) -> Any:
        self.n += 1
        r = self.c.request(method, path, json=body, headers={"Authorization": f"Bearer {self.keys[who]}", "Idempotency-Key": f"k{self.n}"})
        assert status is None or r.status_code == status, r.text
        return r.json()

    def wallet(self, who: str = "a", ref: str = "u1", deploy: bool = True, **k: Any) -> dict[str, Any]:
        w = self.call(who, "POST", "/wallets/v1/wallets", {"kind": "user", "ref": ref, "owner": USER, **k}, 201)
        if deploy:
            self.chain.code |= {(n, w["address"].lower()) for n in NETS}
        return w

    def fund(self, w: dict[str, Any], token: str, units: float, net: str = "base") -> None:
        self.chain.bal[(net, token.lower(), w["address"].lower())] = int(units * (10**6 if token == USDC else 10**18))

    def debit(self, w: dict[str, Any], amount: str, ref: str, status: int = 200) -> Any:
        return self.call("tiva", "POST", f"/admin/wallets/{w['wallet_id']}/debits", {"amount": amount, "reference": ref}, status)

    def tick(self) -> tuple[dict[str, int], dict[str, int]]:
        return routes.service().tick(self.db)


@pytest.fixture()
def w():
    tmp = tempfile.TemporaryDirectory()
    db = Database(f"sqlite:///{Path(tmp.name) / 'cri.sqlite3'}")
    migrate(db)
    with db.transaction("*") as conn:
        create_tenant(conn, "tiva", "Tiva", "internal")
        create_tenant(conn, "a", "Partner A", "client")
        create_tenant(conn, "b", "Partner B", "client")
        keys = {"tiva": issue_key(conn, "tiva", "admin", "op", PEPPER, "test")[1],
                "a": issue_key(conn, "a", "client", "k", PEPPER, "test")[1],
                "b": issue_key(conn, "b", "client", "k", PEPPER, "test")[1],
                "ro": issue_key(conn, "a", "readonly", "k", PEPPER, "test")[1]}
    s = PlatformSettings(environment="test", role="api", database_url=db.url, api_key_pepper=PEPPER,
                         lending_permitted=False, execution_permitted=False, webhook_allow_http=False)
    fake = FakeChain()
    routes.use(Wallets(fake))                                               # type: ignore[arg-type]
    # ``fund`` sets a balance without a deposit; the tests of deposits seen in the balance switch the looks on
    routes.service()._coins = lambda *x: None                               # type: ignore[method-assign]
    yield World(TestClient(create_app_for(s, db)), db, keys, fake)
    routes.use(None)
    db.close()
    tmp.cleanup()


# ---------------------------------------------------------------------------- the contracts and the back end agree

def test_the_vectors_the_contract_tests_check():
    src = (Path(__file__).parents[2] / "wallets/test/Vectors.t.sol").read_text()
    o, r = evm.checksum("0x" + "0" * 38 + "b0"), evm.keccak256(b"ref")
    p = chain.wallet_address(HUB, o, r)
    sales = [{"token": o, "amount_in": 5, "min_out": 6, "adapter": HUB, "data": b"hello", "price": 7, "at": 8, "sig": b"\1" * 65},
             {"token": HUB, "amount_in": 1, "adapter": o}]
    for want in (p, chain.child_address(HUB, p, r, True), chain.child_address(HUB, p, r, False),
                 evm.keccak256(chain.debit_calldata(r, o, 9, sales)).hex(),
                 evm.keccak256(chain.transfer_calldata(o, 5, HUB, 7, 9, b"\2" * 65)).hex(),
                 evm.keccak256(chain.create_calldata(o, r)).hex(), evm.keccak256(chain.create_child_calldata(o, r, True)).hex(),
                 evm.keccak256(chain.to_parent_calldata(o, 5)).hex(), chain.transfer_digest(31337, HUB, o, 5, o, 7, 9).hex()):
        assert want in src


# ---------------------------------------------------------------------------- spendable value

ETH = S.Asset("base", "ETH", "0x", 1, 4000, 1, 5e6, 0.035, 0.0005)
CAT = S.Asset("base", "WIKICAT", "0x", 1e6, 0.002, 1, 40_000, 0.15)


def test_spendable_is_high_when_it_can_be_sold_and_nothing_when_unknown():
    assert 0.985 < S.ltv(ETH) < 0.995 and 0.95 < S.ltv(CAT) < 0.98
    for bad in ({"price_age": 61}, {"depth": 0}, {"daily_vol": 0}, {"price": 0}, {"depth": math.nan}, {"daily_vol": 5}):
        assert S.spendable(replace(CAT, **bad)) == 0
    assert S.spendable(S.Asset("base", "USDC", "0x", 7, 1, is_usdc=True)) == 7


def test_a_balance_bigger_than_its_market_is_not_worth_its_price():
    whale = replace(CAT, amount=1e9, depth=3_000)                           # "worth" $2m, sellable for about $1,400
    assert S.spendable(whale) < 1_500
    last = 0.0
    for n in (1e5, 1e6, 1e7, 1e8, 1e9):                                      # more of it is never worth less
        assert S.spendable(replace(whale, amount=n)) >= last
        last = S.spendable(replace(whale, amount=n))


def test_what_is_sold_covers_the_payment_after_the_worst_cut_and_the_contract_accepts_it():
    for a in (ETH, CAT, replace(CAT, daily_vol=0.25)):
        for part in (0.01, 0.5, 0.999):
            pay = S.spendable(a) * part
            use = S.plan(pay, [a]).uses[0]
            c = S.cut(a, pay)
            assert c is not None and use.sell * a.price * (1 - c) >= pay and c < 0.05
            assert use.sell <= a.amount and use.sell * a.price - pay < pay * 0.1 + 1


def test_usdc_first_then_the_owners_order_and_one_network():
    usdc = S.Asset("base", "USDC", "u", 5, 1, is_usdc=True)
    assert [u.asset.symbol for u in S.plan(25, [CAT, ETH, usdc]).uses] == ["USDC", "ETH"]
    assert [u.asset.symbol for u in S.plan(25, [CAT, ETH, usdc], ["WIKICAT"]).uses] == ["USDC", "WIKICAT"]
    away = S.Asset("arbitrum", "USDC", "u", 30, 1, is_usdc=True)
    p = S.plan(25, [CAT, usdc, away])
    assert p.network == "arbitrum" and not p.uses[0].sell                    # nothing sold when USDC elsewhere covers it
    assert S.plan(34, [usdc, away]).reason == "spread_across_networks"
    assert S.plan(36, [usdc, away]).reason == "insufficient_funds"


# ---------------------------------------------------------------------------- who sees and does what

def test_partners_see_only_their_own_and_only_tiva_debits(w: World):
    a = w.wallet("a")
    w.fund(a, USDC, 100)
    path = f"/wallets/v1/wallets/{a['wallet_id']}"
    w.call("b", "GET", path, status=404)
    w.call("b", "POST", path + "/transfers", {"network": "base", "token": "USDC", "amount": "1", "to": SHOP}, 404)
    w.call("b", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "x", "parent_id": a["wallet_id"]}, 404)
    assert w.call("b", "GET", "/wallets/v1/wallets")["wallets"] == []
    w.call("a", "POST", f"/admin/wallets/{a['wallet_id']}/debits", {"amount": "1", "reference": "r"}, 403)
    w.call("ro", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "z", "owner": USER}, 403)
    assert w.call("ro", "GET", path, status=200)["spendable_usd"] == 100
    b = w.wallet("b")                                                        # the same owner and ref at another partner
    assert b["address"] != a["address"]
    w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "u1", "owner": USER}, 409)
    w.call("a", "POST", "/wallets/v1/wallets", {"kind": "master", "ref": "m", "owner": USER}, 422)


def test_listing_pages_through_everything_once(w: World):
    made = {w.wallet("a", f"u{i}", deploy=False)["wallet_id"] for i in range(5)}
    seen, after = [], None
    while True:
        r = w.call("a", "GET", "/wallets/v1/wallets?limit=2" + (f"&after={after}" if after else ""))
        seen += [x["wallet_id"] for x in r["wallets"]]
        after = r["next"]
        if not after:
            break
    assert len(seen) == 5 and set(seen) == made


# ---------------------------------------------------------------------------- debits

def test_a_debit_is_made_once_and_its_money_is_not_promised_again(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    one = w.debit(a, "60", "tap1")
    assert one["status"] == "submitted" and one["network"] == "base" and one["counterparty"] == MASTER
    assert w.debit(a, "60", "tap1")["tx_id"] == one["tx_id"] and len(w.chain.sent) == 1
    w.debit(a, "61", "tap1", 409)
    no = w.debit(a, "60", "tap2")                                            # the chain still shows 100
    assert (no["status"], no["reason"], len(w.chain.sent)) == ("declined", "insufficient_funds", 1)
    assert w.debit(a, "40", "tap3")["status"] == "submitted"                 # exactly what is left, on its own number
    assert [x["nonce"] for x in w.chain.sent] == [0, 1]


def test_a_memecoin_pays_and_both_tokens_are_reserved(w: World):
    a = w.wallet()
    w.fund(a, USDC, 5)
    w.fund(a, WIKI, 1_000_000)
    t = w.debit(a, "25", "tap")
    assert [u["symbol"] for u in t["uses"]] == ["USDC", "WIKICAT"] and 10_000 < t["uses"][1]["sold"] < 10_700
    b = {x["symbol"]: x for x in w.call("a", "GET", f"/wallets/v1/wallets/{a['wallet_id']}")["balances"]}
    assert float(b["USDC"]["available"]) == 0 and float(b["WIKICAT"]["available"]) == pytest.approx(1e6 - t["uses"][1]["sold"])


def test_a_lost_send_is_repaired_and_never_paid_twice(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.chain.drop = True
    t = w.debit(a, "60", "tap")
    assert t["status"] == "submitted" and w.chain.sent == []                 # we can't know: it stays reserved
    assert w.debit(a, "60", "tap2")["status"] == "declined"
    w.chain.drop = False
    assert w.tick()[0]["open"] == 1 and len(w.chain.sent) == 1               # the same signed transaction, sent again
    w.tick()
    assert len(w.chain.sent) == 1
    w.chain.state[t["tx_hash"]] = "confirmed"
    w.fund(a, USDC, 40)
    assert w.tick()[0]["confirmed"] == 1
    assert w.call("a", "GET", f"/wallets/v1/transactions/{t['tx_id']}")["status"] == "confirmed"
    assert w.debit(a, "40", "tap3")["status"] == "submitted"


def test_a_failed_debit_frees_the_money_and_an_unreadable_network_settles_nothing(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    t = w.debit(a, "60", "tap")
    w.chain.down = True
    assert w.tick()[0]["unread"] == 1
    assert w.debit(a, "1", "x", 503)["detail"]["code"] == "networks_unavailable"
    w.chain.down = False
    w.chain.state[t["tx_hash"]] = "failed"
    assert w.tick()[0]["failed"] == 1
    assert w.debit(a, "100", "tap2")["status"] == "submitted"


def test_a_call_the_contract_would_refuse_is_declined_and_not_sent(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.chain.refuse = True
    t = w.debit(a, "10", "tap")
    assert (t["status"], t["reason"], w.chain.sent) == ("declined", "refused_by_network", [])
    w.chain.refuse = False
    assert w.debit(a, "100", "tap2")["status"] == "submitted"                # nothing stayed reserved


# ---------------------------------------------------------------------------- transfers out

def _start(w: World, a: dict[str, Any], amount: str = "30", status: int = 201) -> Any:
    return w.call("a", "POST", f"/wallets/v1/wallets/{a['wallet_id']}/transfers",
                  {"network": "base", "token": "USDC", "amount": amount, "to": SHOP}, status)


def _sign(w: World, tx: str, status: int = 200) -> Any:
    return w.call("a", "POST", f"/wallets/v1/transfers/{tx}/signature", {"signature": "0x" + "01" * 65}, status)


def test_no_transfer_while_a_payment_is_pending_even_one_already_prepared(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    t = _start(w, a)
    assert t["signer"].lower() == USER and t["typed_data"]["message"]["amount"] == "30000000"
    d = w.debit(a, "80", "tap")                                              # an unsigned transfer reserves nothing
    assert d["status"] == "submitted"
    assert _start(w, a, status=409)["detail"]["code"] == "payment_pending"
    assert _sign(w, t["tx_id"], 409)["detail"]["code"] == "payment_pending"
    w.chain.state[d["tx_hash"]], w.chain.block = "confirmed", 110               # in a block after the one its balance was read at
    w.fund(a, USDC, 20)
    w.tick()
    assert _sign(w, t["tx_id"], 409)["detail"]["code"] == "insufficient_funds"
    t = _start(w, a, "20")
    s = _sign(w, t["tx_id"])
    assert s["status"] == "submitted" and _sign(w, t["tx_id"])["tx_hash"] == s["tx_hash"] and len(w.chain.sent) == 2
    assert w.debit(a, "1", "tap2")["status"] == "declined"                   # and a transfer on its way isn't spendable


def test_tiva_can_hold_transfers_and_a_refused_signature_leaves_it_open(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    t = _start(w, a)
    w.chain.refuse = True
    _sign(w, t["tx_id"], 422)
    assert w.call("a", "GET", f"/wallets/v1/transactions/{t['tx_id']}")["status"] == "awaiting_signature"
    w.chain.refuse = False
    w.call("tiva", "POST", f"/admin/wallets/{a['wallet_id']}/transfers-allowed", {"allowed": False}, 200)
    assert _sign(w, t["tx_id"], 403)["detail"]["code"] == "transfers_off"
    w.call("tiva", "POST", f"/admin/wallets/{a['wallet_id']}/transfers-allowed", {"allowed": True}, 200)
    _sign(w, t["tx_id"])


def test_bad_amounts_addresses_and_an_expired_transfer(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100)
    for bad in ("0", "-1", "NaN", "Infinity", "1.0000001", "x"):
        _start(w, a, bad, 422)
        w.debit(a, bad, "r", 422)
    w.call("a", "POST", f"/wallets/v1/wallets/{a['wallet_id']}/transfers", {"network": "base", "token": "USDC", "amount": "1", "to": a["address"]}, 422)
    t = _start(w, a)
    real = time.time
    monkeypatch.setattr("app.wallets.service.time.time", lambda: real() + 600)
    assert _sign(w, t["tx_id"], 409)["detail"]["code"] == "expired"


# ---------------------------------------------------------------------------- treasuries

def _log(w: World, a: dict[str, Any], units: float, tx: str, token: str = USDC) -> None:
    w.chain.logs.append({"n": "base", "block": w.chain.block - 3, "token": token, "from": SHOP, "to": a["address"],
                         "amount": int(units * 10**6), "tx_hash": tx, "log": 0})


def test_a_childs_deposit_is_recorded_once_and_swept_into_the_treasury(w: World):
    tr = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "treasury", "ref": "t", "owner": USER}, 201)
    ch = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "c1", "parent_id": tr["wallet_id"]}, 201)
    w.call("a", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "c2", "parent_id": ch["wallet_id"]}, 422)
    w.tick()                                                                 # sets where scanning starts
    w.chain.block += 10
    w.fund(ch, USDC, 50)
    _log(w, ch, 50, "0xd1")
    _log(w, ch, 9, "0xjunk", "0x" + "99" * 20)                               # an unlisted token
    s = w.tick()[1]
    assert s["deposits"] == 1 and s["sweeps"] == 0                           # first the treasury is set up,
    assert [x["to"].lower() for x in w.chain.sent] == [HUB.lower()]
    for step in (tr, ch):                                                    # then the child, then the money moves
        w.chain.code.add(("base", step["address"].lower()))
        w.tick()
    assert w.chain.sent[-1]["to"] == ch["address"]
    assert w.chain.sent[-1]["data"] == chain.to_parent_calldata(USDC, 50 * 10**6)
    n = len(w.chain.sent)
    w.tick()
    assert len(w.chain.sent) == n
    kinds = [t["type"] for t in w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={ch['wallet_id']}")["transactions"]]
    assert kinds.count("deposit") == 1 and kinds.count("sweep") == 1


def test_a_deposit_sets_the_wallet_up_before_the_first_payment(w: World):
    a = w.wallet(deploy=False)
    w.tick()
    w.chain.block += 5
    w.fund(a, USDC, 10)
    _log(w, a, 10, "0xd")
    w.tick()
    assert len(w.chain.sent) == 1 and w.chain.sent[0]["to"] == HUB
    assert w.debit(a, "1", "early", 409)["detail"]["code"] == "wallet_deploying"
    w.chain.code.add(("base", a["address"].lower()))
    assert w.debit(a, "1", "later")["status"] == "submitted"


def test_no_payment_is_ever_sent_to_a_wallet_that_is_not_there(w: World):
    a = w.wallet(deploy=False)
    w.fund(a, USDC, 10)
    assert w.debit(a, "1", "first", 409)["detail"]["code"] == "wallet_deploying"
    t = _start(w, a, "1")
    key = {"Authorization": f"Bearer {w.keys['a']}", "Idempotency-Key": "same"}
    path, sig = f"/wallets/v1/transfers/{t['tx_id']}/signature", {"signature": "0x" + "01" * 65}
    assert w.c.post(path, json=sig, headers=key).json()["detail"]["code"] == "wallet_deploying"
    assert [x["to"] for x in w.chain.sent] == [HUB]                          # its creation, once, and nothing else
    w.chain.code.add(("base", a["address"].lower()))
    assert w.c.post(path, json=sig, headers=key).json()["status"] == "submitted"      # the same request, tried again
    w.chain.state[w.chain.sent[-1]["raw"] and "0x" + evm.keccak256(w.chain.sent[-1]["raw"].encode()).hex()] = "confirmed"
    w.tick()
    assert w.debit(a, "1", "first")["status"] == "submitted"                          # and so is the declined payment


def test_every_step_reaches_the_partners_webhook(w: World):
    with w.db.transaction("*") as c:
        c.execute("INSERT INTO webhook_endpoints (endpoint_id, tenant_id, url, signing_secret, event_types, active, created_at) "
                  "VALUES ('e','a','https://x.test','s','[]',1,'2026-12-24')")
    a = w.wallet()
    w.fund(a, USDC, 10)
    t = w.debit(a, "4", "tap")
    w.debit(a, "40", "tap2")
    w.chain.state[t["tx_hash"]] = "confirmed"
    w.tick()
    w.tick()
    with w.db.transaction("*") as c:
        got = [json.loads(r["payload"]) for r in c.fetchall("SELECT payload FROM webhook_deliveries ORDER BY created_at")]
    assert sorted(x["type"] for x in got) == ["wallet.debit.confirmed", "wallet.debit.declined", "wallet.debit.submitted"]
    assert next(x for x in got if x["type"].endswith("confirmed"))["data"]["status"] == "confirmed"


# ---------------------------------------------------------------------------- the agents' audit, 25 December 2026

def test_a_payment_whose_record_was_lost_is_found_on_the_chain_not_declined(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.chain.refuse = True                                                    # the contract: this id is done
    w.chain.done.add(("base", a["address"].lower(), chain.debited_calldata(chain.debit_id(a["wallet_id"], "tap"))))
    w.debit(a, "10", "tap", 503)                                             # how much it paid isn't known yet
    w.chain.paid_amount = 10 * 10**6
    t = w.debit(a, "10", "tap")
    assert (t["status"], t["reason"], w.chain.sent) == ("confirmed", "found_on_chain", [])


def test_a_debit_wrongly_taken_for_failed_is_put_right(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    t = w.debit(a, "60", "tap")
    w.chain.state[t["tx_hash"]] = "failed"
    assert w.tick()[0]["failed"] == 1
    assert w.tick()[0] == {"confirmed": 0, "failed": 0, "open": 0, "unread": 0}
    w.chain.state[t["tx_hash"]] = "confirmed"
    assert w.tick()[0]["confirmed"] == 1
    assert w.call("a", "GET", f"/wallets/v1/transactions/{t['tx_id']}")["status"] == "confirmed"


def _gateway(monkeypatch: pytest.MonkeyPatch, answer: Any) -> Gateway:
    g = Gateway()
    monkeypatch.setattr(Gateway, "networks", lambda self: NETS)
    monkeypatch.setattr("app.wallets.gateway.rpc.request", lambda url, m, p: answer(m, p))
    return g


def test_nothing_is_settled_before_it_is_deep_enough_or_against_the_contracts_word(monkeypatch: pytest.MonkeyPatch):
    said: dict[str, Any] = {"receipt": {"blockNumber": hex(99), "status": "0x1"}, "count": 9, "paid": 0, "voided": 0, "behind": False}

    def answer(m: str, p: list[Any]) -> Any:
        if m in ("eth_getTransactionCount", "eth_call"):
            if m == "eth_call" and p[0]["data"] == "0xaa":
                return "0x" + f"{said['voided']:064x}"
            assert p[1] == hex(90)                                           # as it stood ten blocks ago, at one named block
            if said["behind"]:
                raise RuntimeError("header not found")
            return hex(said["count"]) if m == "eth_getTransactionCount" else "0x" + f"{said['paid']:064x}"
        return hex(100) if m == "eth_blockNumber" else said["receipt"]
    g = _gateway(monkeypatch, answer)

    def look(nonce: int = 5) -> str:
        return g.outcome("base", ["0xh"], nonce, g.settled("base", USER), (USER, b"x", b"\xaa"))
    assert look() == "open"
    said["receipt"] = {"blockNumber": hex(90), "status": "0x1"}
    assert look() == "failed"                                                # it went to an address with no wallet: nothing was paid
    said["paid"] = 1
    assert look() == "confirmed"
    said["receipt"] = {"blockNumber": hex(90), "status": "0x0"}
    assert look() == "confirmed"                                             # refused, because an earlier one had paid
    said["voided"] = 1
    assert look() == "failed"                                                # the owner took the transfer back
    said.update(paid=0, voided=0)
    assert look() == "failed"
    said["receipt"] = None
    assert look(9) == "open" and look() == "gone"                            # its number went to another one
    said["paid"] = 1
    assert look() == "confirmed"                                             # the wallet says it paid
    said["voided"] = 1
    assert look() == "failed"
    said["behind"] = True
    with pytest.raises(RuntimeError):                                        # a node that is behind doesn't answer: nothing is settled
        look()


def test_what_a_node_cannot_find_is_not_failed_for_a_while(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    t = w.debit(a, "60", "tap")
    w.chain.state[t["tx_hash"]] = "gone"
    assert w.tick()[0]["open"] == 1
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET updated_at='2026-01-01T00:00:00+00:00'")
    assert w.tick()[0]["failed"] == 1


def test_one_failed_answer_while_ordering_a_wallet_leaves_nothing_behind(w: World):
    a, b = w.wallet(deploy=False), w.wallet(ref="u2")
    w.fund(a, USDC, 10)
    w.fund(b, USDC, 10)
    w.chain.busy = True
    w.debit(a, "1", "first", 503)
    w.tick()
    w.chain.busy = False
    t = w.debit(b, "1", "x")
    w.chain.state[t["tx_hash"]] = "confirmed"
    assert w.tick()[0] == {"confirmed": 1, "failed": 0, "open": 0, "unread": 0}      # the worker goes on
    assert w.debit(a, "1", "first", 409)["detail"]["code"] == "wallet_deploying"     # and the wallet is ordered now
    with w.db.transaction("*") as c:
        assert not c.fetchall("SELECT 1 AS x FROM wallet_transactions WHERE status='submitted' AND (nonce IS NULL OR raw_tx='')")


def test_a_payment_made_on_another_network_is_not_made_again(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100, "arbitrum")                                         # base was emptied by the payment whose record is gone
    did = chain.debited_calldata(chain.debit_id(a["wallet_id"], "tap"))
    w.chain.done.add(("base", a["address"].lower(), did))
    w.chain.paid_amount = 10 * 10**6
    t = w.debit(a, "10", "tap")
    assert (t["status"], t["reason"], t["network"], w.chain.sent) == ("confirmed", "found_on_chain", "base", [])
    monkeypatch.setenv("CRI_WALLETS_AFTER_RESTORE", "true")                  # then every network has to answer
    real = w.chain.says
    monkeypatch.setattr(w.chain, "says", lambda n, to, data, block="latest": real(n, to, data) if n != "base" else (_ for _ in ()).throw(OSError("down")))
    assert w.debit(a, "10", "tap2", 503)["detail"]["code"] == "networks_unavailable"
    monkeypatch.delenv("CRI_WALLETS_AFTER_RESTORE")
    assert w.debit(a, "10", "tap2")["status"] == "submitted"


def test_a_busy_node_is_not_a_refusal(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.chain.busy = True
    assert w.debit(a, "10", "tap", 503)["detail"]["code"] == "network_unavailable"
    w.chain.busy = False
    assert w.debit(a, "10", "tap")["status"] == "submitted"


def test_money_that_already_left_is_not_also_counted_as_promised(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    t = w.debit(a, "60", "tap")
    w.fund(a, USDC, 40)                                                      # mined, but not settled here yet
    _forget(w)
    w.chain.mined_[t["tx_hash"]] = 140                                       # newer than what this node calls the head
    assert w.debit(a, "40", "tap2")["status"] == "submitted"
    assert 140 in w.chain.read_at[-4:]                                       # and the balance is from that block, or there is no answer
    w.chain.state[t["tx_hash"]] = "confirmed"
    w.chain.block = 150
    w.tick()
    _forget(w)
    w.chain.block = 120                                                      # now a node that is far behind answers
    assert w.debit(a, "40", "tap3")["status"] == "declined"
    assert sorted(w.chain.read_at[-4:]) == [119, 119, 147, 147]              # (the other network has no such payment)


def test_the_same_reference_to_another_place_is_said_not_ignored(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    path = f"/admin/wallets/{a['wallet_id']}/debits"
    w.call("tiva", "POST", path, {"amount": "1", "reference": "r", "to": SHOP}, 200)
    w.call("tiva", "POST", path, {"amount": "1", "reference": "r", "to": SHOP}, 200)
    assert w.call("tiva", "POST", path, {"amount": "1", "reference": "r", "to": MASTER}, 409)["detail"]["code"] == "reference_reused"


def test_a_stuck_transaction_goes_out_again_at_a_higher_price(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    one, two = w.debit(a, "10", "t1"), w.debit(a, "10", "t2")
    w.tick()
    assert len(w.chain.sent) == 2
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET updated_at='2026-01-01T00:00:00+00:00'")
    w.tick()
    assert [(x["nonce"], json.loads(x["raw"])[4]) for x in w.chain.sent] == [(0, 10), (1, 10), (0, 20)]     # the first in line only
    w.chain.state[one["tx_hash"]] = "confirmed"                              # and the first version was mined after all
    assert w.tick()[0]["confirmed"] == 1
    assert w.call("a", "GET", f"/wallets/v1/transactions/{one['tx_id']}")["status"] == "confirmed"
    assert two["status"] == "submitted"


def test_one_networks_strange_answer_stops_no_other(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100, "arbitrum")
    b = w.wallet(ref="u2")
    w.fund(b, USDC, 100)
    x, y = w.debit(a, "1", "t"), w.debit(b, "1", "t")
    w.chain.state |= {x["tx_hash"]: "confirmed", y["tx_hash"]: "confirmed"}
    real, head = w.chain.outcome, w.chain.head

    def outcome(n: str, *r: Any) -> str:
        if n == "arbitrum":
            raise json.JSONDecodeError("a web page", "<html>", 0)
        return real(n, *r)

    def heads(n: str) -> int:
        if n == "arbitrum":
            raise KeyError("result")
        return head(n)
    monkeypatch.setattr(w.chain, "outcome", outcome)
    monkeypatch.setattr(w.chain, "head", heads)
    settled, seen = w.tick()
    assert settled["confirmed"] == 1 and settled["unread"] == 1 and seen["unread"] == 1


def test_a_range_the_provider_refuses_gets_smaller_and_grows_again(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.tick()
    w.chain.block += 400
    _log(w, a, 5, "0xd")
    asked: list[int] = []
    real, limit = w.chain.deposits, [100]

    def deposits(n: str, wallets: list[str], first: int, last: int) -> Any:
        if n == "base":
            asked.append(last - first + 1)
            if last - first >= limit[0]:
                raise RuntimeError("eth_getLogs failed: query returned more than 10000 results")
        return real(n, wallets, first, last)
    monkeypatch.setattr(w.chain, "deposits", deposits)
    for _ in range(6):
        w.tick()
    assert asked[0] == 400 and max(asked[6:]) <= 100
    kinds = [t["type"] for t in w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={a['wallet_id']}")["transactions"]]
    assert kinds == ["deposit"]


def test_a_wallet_made_during_a_pass_misses_nothing(w: World, monkeypatch: pytest.MonkeyPatch):
    w.wallet()
    w.tick()
    w.chain.block += 10
    late: list[dict[str, Any]] = []
    real = w.chain.head

    def head(n: str) -> int:                                                 # made while the pass is asking for the head
        if n == "base" and not late:
            late.append(w.wallet(ref="late"))
            _log(w, late[0], 7, "0xe")
        return real(n)
    monkeypatch.setattr(w.chain, "head", head)
    assert w.tick()[1]["deposits"] == 1


def test_dust_deploys_and_sweeps_nothing_and_an_empty_child_is_left_alone(w: World):
    tr = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "treasury", "ref": "t", "owner": USER}, 201)
    ch = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "c", "parent_id": tr["wallet_id"]}, 201)
    w.tick()
    w.chain.block += 5
    w.fund(ch, USDC, 0.5)
    _log(w, ch, 0.5, "0xd")
    assert w.tick()[1] == {"deposits": 1, "sweeps": 0, "unread": 0} and w.chain.sent == []
    w.fund(ch, USDC, 0)
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET created_at='2026-01-01T00:00:00+00:00'")
    w.tick()
    with w.db.transaction("*") as c:
        assert c.fetchone("SELECT reason FROM wallet_transactions WHERE type='sweep'") == {"reason": "nothing_left"}
        assert c.fetchall(Wallets._DUE.format("")) == []


def test_large_18_decimal_amounts_are_exact():
    from app.wallets.service import _text, _units
    big = "123456789012345678.123456789012345678"
    assert _units(big, 18) == 123456789012345678123456789012345678 and _text(_units(big, 18), 18) == big


def test_a_whole_balance_is_never_oversold(w: World):
    for i in range(12):
        a = w.wallet(ref=f"m{i}")
        w.chain.bal[("base", WIKI.lower(), a["address"].lower())] = have = 10_000 * 10**18 + 7 + i * 333_333_333_333
        s = w.call("a", "GET", f"/wallets/v1/wallets/{a['wallet_id']}")["spendable_usd"]
        t = w.debit(a, f"{s:.2f}", f"all{i}")
        if t["status"] == "submitted":
            with w.db.transaction("*") as c:
                r = c.fetchone("SELECT details FROM wallet_transactions WHERE tx_id=%s", (t["tx_id"],))
            assert r and int(json.loads(r["details"])["claims"][WIKI]) <= have


def test_two_partners_never_get_the_same_number():
    """On PostgreSQL, where one partner's request can't see another's rows (Platform CI)."""
    import os

    from app.platform.context import Principal, reset_principal, set_principal
    owner, app = os.environ.get("CRI_TEST_DATABASE_URL"), os.environ.get("CRI_TEST_APP_DATABASE_URL")
    if not (owner and app):
        pytest.skip("needs PostgreSQL")
    o = Database(owner)
    migrate(o)
    tag = f"n{int(time.time() * 1000)}"
    with o.transaction("*") as c:
        for t in ("a", "b"):
            create_tenant(c, f"{tag}{t}", t, "client")
            c.execute("INSERT INTO wallet_accounts (wallet_id, tenant_id, kind, ref, owner, address, created_at) VALUES (%s,%s,'user','r',%s,%s,'2026-12-25')",
                      (f"wal_{tag}{t}", f"{tag}{t}", USER, SHOP))
    o.close()
    db, fake = Database(app), FakeChain()
    fake.operator = lambda: "0x" + tag                                       # type: ignore[method-assign]
    s = Wallets(fake)                                                        # type: ignore[arg-type]
    got: list[int] = []
    try:
        for t in ("a", "b", "a"):
            token = set_principal(Principal(tenant_id=f"{tag}{t}", role="client", key_id="k", tenant_kind="client"))
            try:
                with db.transaction(f"{tag}{t}") as c:
                    s._record({"tenant_id": f"{tag}{t}", "wallet_id": f"wal_{tag}{t}"}, "transfer", "submitted", f"r{len(got)}", "base",
                              sent=(x := s._sign("base", SHOP, b"")))
                    got.append(x[1].nonce)
            finally:
                reset_principal(token)
        assert got == [0, 1, 2]
        import psycopg
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction("*") as c:
            c.execute("UPDATE wallet_transactions SET nonce=NULL WHERE tenant_id=%s", (f"{tag}a",))
    finally:
        db.close()


def test_a_hash_the_network_does_not_share_is_an_error(monkeypatch: pytest.MonkeyPatch):
    g = _gateway(monkeypatch, lambda m, p: "0x" + "00" * 32)
    with pytest.raises(RuntimeError, match="not by our hash"):
        g.broadcast("base", "0x01")


# ---------------------------------------------------------------------------- the third review, 25 December 2026

def test_no_answer_is_not_a_refusal(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100, "arbitrum")
    real = w.chain.at

    def at(n: str, floor: int) -> int:
        if n == "arbitrum":
            raise OSError("no answer")
        return real(n, floor)
    w.chain.at = at                                                          # type: ignore[method-assign]
    assert w.debit(a, "10", "tap", 503)["detail"]["code"] == "networks_unavailable"      # the money may be there
    w.chain.at = real                                                        # type: ignore[method-assign]
    w.chain.unset = True                                                     # our own mistake isn't the payer's either
    assert w.debit(a, "10", "tap", 503)["detail"]["code"] == "network_unavailable"
    w.chain.unset = False
    assert w.debit(a, "10", "tap")["status"] == "submitted"


def test_a_network_that_hangs_costs_a_few_seconds_at_most(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100)
    monkeypatch.setattr("app.wallets.service.READ_WAIT", 0.3)
    real = w.chain.at
    w.chain.at = lambda n, floor: time.sleep(2) or real(n, floor) if n == "arbitrum" else real(n, floor)     # type: ignore[method-assign]
    t0 = time.monotonic()
    b = w.call("a", "GET", f"/wallets/v1/wallets/{a['wallet_id']}")
    assert b["networks_not_read"] == ["arbitrum"] and b["spendable_usd"] == 100 and time.monotonic() - t0 < 1.5
    t0 = time.monotonic()
    monkeypatch.setattr("app.wallets.service.READ_WAIT", 1.8)                # it hung a moment ago: now it gets less time than the others
    monkeypatch.setattr("app.wallets.service.SLOW_WAIT", 0.2)
    assert w.debit(a, "10", "tap")["status"] == "submitted" and time.monotonic() - t0 < 1.5


def test_one_wrong_count_leaves_no_gap_and_a_gap_is_filled(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    said = iter([9, 0, 0])
    real = w.chain.count
    w.chain.count = lambda n, block="pending": next(said, 0)                 # type: ignore[method-assign]
    w.debit(a, "10", "t1")
    assert w.chain.sent[0]["nonce"] == 0
    w.chain.count = real                                                     # type: ignore[method-assign]
    routes.service()._counted.clear()
    w.chain.pending = 5                                                      # said every time: our database is the one that is behind
    t = w.debit(a, "10", "t2")
    assert w.chain.sent[1]["nonce"] == 5
    w.chain.state[w.debit(a, "10", "t3")["tx_hash"]] = w.chain.state["0x"] = "open"
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET updated_at='2026-01-01T00:00:00+00:00'")
        c.execute("UPDATE wallet_transactions SET status='confirmed' WHERE reference='t1'")
    w.chain.latest = 3                                                       # and 3 and 4 will never come
    w.tick()
    assert w.chain.filled == [3, 4] and t["status"] == "submitted"


def test_after_a_restore_payments_still_on_their_way_are_waited_for(w: World, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CRI_WALLETS_AFTER_RESTORE", "true")
    a = w.wallet()
    w.fund(a, USDC, 100, "arbitrum")
    w.chain.pending, w.chain.latest = 2, 1                                   # one we have no record of
    assert w.debit(a, "10", "tap", 503)["detail"]["code"] == "networks_unavailable"
    w.chain.latest = 2
    assert w.debit(a, "10", "tap")["status"] == "submitted"
    assert w.debit(a, "10", "tap2")["status"] == "submitted"                 # our own don't hold up the next
    did = chain.debited_calldata(chain.debit_id(a["wallet_id"], "tap3"))
    w.chain.done.add(("arbitrum", "pending", did))
    w.chain.refuse = True                                                    # refused, since the same payment waits already
    assert w.debit(a, "10", "tap3", 503)["detail"]["code"] == "networks_unavailable"


def test_a_deposit_missed_the_first_time_is_found_the_second(w: World):
    a = w.wallet()
    w.tick()
    w.chain.block += 10
    _log(w, a, 7, "0xe")
    logs, w.chain.logs = w.chain.logs, []                                    # a node that is behind: no error, and no logs
    assert w.tick()[1]["deposits"] == 0
    w.chain.logs = logs
    w.chain.block += 100
    assert w.tick()[1]["deposits"] == 1
    w.chain.block += 100
    assert w.tick()[1]["deposits"] == 0


def test_a_block_taken_back(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.tick()
    w.chain.block += 10
    _log(w, a, 7, "0xe")
    _log(w, a, 8, "0xf")
    w.chain.logs[1]["log"] = 4
    assert w.tick()[1]["deposits"] == 2
    w.chain.logs = [{**w.chain.logs[0], "log": 9}]                           # one in another place of another block, the other gone
    w.chain.block += 100
    assert w.tick()[1]["deposits"] == 0
    assert "failed" not in str(w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={a['wallet_id']}"))      # a node far behind finds nothing either
    monkeypatch.setattr("app.wallets.service.GONE_FOR", -1)
    w.chain.block += 1
    w.tick()
    got = {t["amount"]: t["status"] for t in w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={a['wallet_id']}")["transactions"]}
    assert got == {"7.000000": "confirmed", "8.000000": "failed"}


def test_an_outage_does_not_shrink_the_scan_and_one_refused_block_does_not_end_it(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.tick()
    s, real = routes.service(), w.chain.deposits
    monkeypatch.setattr(w.chain, "deposits", lambda *a, **k: (_ for _ in ()).throw(OSError("timed out")))
    w.chain.block += 300
    _log(w, a, 7, "0xe")
    for _ in range(2):
        assert w.tick()[1]["unread"] == 2
    assert s._range.get("base", 500) == 500
    w.tick()                                                                 # three in a row: perhaps it is the size, whatever they call it
    assert s._range["base"] == 250 and "base" not in s._refused
    bad = w.chain.block - 10

    def deposits(n: str, wallets: list[str], first: int, last: int, small: bool = False) -> Any:
        if n == "base" and first <= bad <= last:
            raise RuntimeError("eth_getLogs failed: response too large")
        return real(n, wallets, first, last)
    monkeypatch.setattr(w.chain, "deposits", deposits)
    for _ in range(14):                                                      # halved down to that one block, which is set aside at once
        w.tick()
    with w.db.transaction("*") as c:
        assert c.fetchone("SELECT block FROM wallet_scan WHERE network LIKE 'base:missed:%'") == {"block": bad}
        assert c.fetchone("SELECT block FROM wallet_scan WHERE network='base'") == {"block": w.chain.block - 3}
    _log(w, a, 3, "0xinit")
    w.chain.logs[-1]["block"] = bad
    monkeypatch.setattr(w.chain, "deposits", real)                           # the provider gives it later
    s._missed.clear()
    w.tick()
    with w.db.transaction("*") as c:
        assert c.fetchone("SELECT 1 AS x FROM wallet_scan WHERE network LIKE 'base:missed:%'") is None
    kinds = [t["type"] for t in w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={a['wallet_id']}")["transactions"]]
    assert kinds == ["deposit", "deposit"]


def test_money_swept_up_is_announced_once(w: World):
    with w.db.transaction("*") as c:
        c.execute("INSERT INTO webhook_endpoints (endpoint_id, tenant_id, url, signing_secret, event_types, active, created_at) "
                  "VALUES ('e','a','https://x.test','s','[]',1,'2026-12-24')")
    tr = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "treasury", "ref": "t", "owner": USER}, 201)
    ch = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "c", "parent_id": tr["wallet_id"]}, 201)
    w.tick()
    w.chain.block += 10
    _log(w, ch, 50, "0xd1")
    w.chain.logs.append({**w.chain.logs[0], "from": ch["address"], "to": tr["address"], "tx_hash": "0xd2"})
    assert w.tick()[1]["deposits"] == 2
    with w.db.transaction("*") as c:
        got = [json.loads(r["payload"])["data"]["tx_hash"] for r in c.fetchall("SELECT payload FROM webhook_deliveries")]
    assert got == ["0xd1"]
    last = w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={tr['wallet_id']}&type=deposit")["transactions"][0]
    assert last["reason"] == "from_child"


def test_gas_is_not_spent_on_what_nobody_has_priced_nor_every_minute_on_dust(w: World):
    tr = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "treasury", "ref": "t", "owner": USER}, 201)
    ch = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "c", "parent_id": tr["wallet_id"]}, 201)
    w.tick()
    w.chain.block += 5
    _log(w, ch, 1e-6, "0xd", WIKI)
    w.fund(ch, WIKI, 5)
    w.fund(ch, USDC, 0.5)
    _log(w, ch, 0.5, "0xe")
    w.tick()
    n = len(w.chain.read_at)
    for _ in range(5):
        w.tick()
    assert w.chain.sent == [] and len(w.chain.read_at) == n
    w.fund(ch, USDC, 5.5)
    w.chain.block += 5
    _log(w, ch, 5, "0xf")                                                    # a new deposit, and it is worth it
    w.chain.code |= {("base", x["address"].lower()) for x in (tr, ch)}
    assert w.tick()[1]["sweeps"] == 1


def test_a_record_without_its_first_block_is_said(w: World, monkeypatch: pytest.MonkeyPatch):
    w.wallet()
    monkeypatch.setattr(w.chain, "networks", lambda: {n: {k: v for k, v in d.items() if k != "start_block"} for n, d in NETS.items()})
    assert w.tick()[1]["unread"] == 2


def test_a_network_that_stands_still_does_not_drive_the_price_up(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CRI_WALLETS_OPERATOR_KEY", hex(0xA11CE))
    g = _gateway(monkeypatch, lambda m, p: hex(10**9))
    price, n = 12 * 10**8, 0
    while s := g.dearer("base", SHOP, b"", 0, 21_000, price):
        price, n = s.price, n + 1
    assert price <= 3 * (12 * 10**8 + 1) and n == 9


def test_a_node_without_the_block_is_asked_again_and_never_gives_an_older_balance(monkeypatch: pytest.MonkeyPatch):
    said: list[Any] = [RuntimeError("header not found"), hex(7)]
    seen: list[Any] = []

    def answer(m: str, p: list[Any]) -> Any:
        if m == "eth_blockNumber":
            return hex(50)
        seen.append(p[1])
        x = said.pop(0)
        if isinstance(x, Exception):
            raise x
        return x
    g = _gateway(monkeypatch, answer)
    assert g.at("base", 0) == 50 and g.at("base", 60) == 60
    assert g.balance("base", chain.NATIVE, SHOP, 60) == 7 and seen == [hex(60)] * 2


# ---------------------------------------------------------------------------- the fourth review, 25 December 2026

def test_tiny_deposits_do_not_hide_what_was_settled(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.tick()
    t = w.debit(a, "100", "tap")
    w.chain.block = 200
    w.chain.state[t["tx_hash"]] = "confirmed"
    w.tick()                                                                 # settled up to block 197
    for i in range(25):
        w.chain.logs.append({"n": "base", "block": 150, "token": USDC, "from": SHOP, "to": a["address"], "amount": 1, "tx_hash": f"0x{i}", "log": 0})
    with w.db.transaction("*") as c:
        c.execute("DELETE FROM wallet_scan")
    w.tick()
    with w.db.transaction("*") as c:                                         # what we know is no older either; then without it
        assert c.fetchone("SELECT block FROM wallet_known WHERE wallet_id=%s AND network='base'", (a["wallet_id"],))["block"] >= 197
        c.execute("DELETE FROM wallet_known")
    w.chain.block = 120                                                      # a node far behind, which still has the money
    w.debit(a, "100", "tap2")
    assert max(w.chain.read_at[-4:]) == 197


def _forget(w: World) -> None:
    """The balances we know: then the network is asked."""
    with w.db.transaction("*") as c:
        c.execute("DELETE FROM wallet_known")


def _old(w: World, **where: str) -> None:
    k, v = next(iter(where.items()))
    with w.db.transaction("*") as c:
        c.execute(f"UPDATE wallet_transactions SET updated_at='2026-01-01T00:00:00+00:00' WHERE {k}=%s", (v,))


def test_only_numbers_that_nobody_has_are_filled(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100)
    one, two = w.debit(a, "10", "t1"), w.debit(a, "10", "t2")
    _old(w, status="submitted")
    real = w.chain.outcome

    def outcome(n: str, hashes: list[str], *r: Any) -> str:
        if one["tx_hash"] in hashes:
            raise OSError("no answer")                                       # the first can't be read this once
        return real(n, hashes, *r)
    monkeypatch.setattr(w.chain, "outcome", outcome)
    w.tick()
    assert w.chain.filled == [] and len(w.chain.sent) == 2                   # so the second isn't first in line
    with w.db.transaction("*") as c:                                         # and even if it were, the number is a payment's
        assert routes.service()._holes(w.db, "base", w.chain.operator(), 0, 3) == [2]
        c.execute("UPDATE wallet_transactions SET status='failed' WHERE tx_id=%s", (one["tx_id"],))
    assert routes.service()._holes(w.db, "base", w.chain.operator(), 0, 1) == [] and two["status"] == "submitted"
    monkeypatch.setenv("CRI_WALLETS_AFTER_RESTORE", "true")
    assert routes.service()._holes(w.db, "base", w.chain.operator(), 0, 3) == []


def test_an_old_operators_transactions_are_only_sent_again(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.debit(a, "10", "t1")
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET nonce=30")
    _old(w, status="submitted")
    monkeypatch.setattr(w.chain, "operator", lambda: "0x" + "0a" * 20)       # the key was replaced
    w.tick()
    assert w.chain.filled == [] and len(w.chain.sent) == 1
    assert w.debit(a, "95", "t2")["status"] == "declined"                    # its money is still promised
    w.chain.listed = False                                                   # off the hub's list: it can't happen any more
    assert w.tick()[0]["failed"] == 1
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET nonce=1 WHERE reason='key_replaced'")
    assert routes.service()._holes(w.db, "base", FakeChain().operator(), 0, 3) == [0, 1, 2]      # if the key is ever used again, its number is filled
    _old(w, reason="key_replaced")
    assert w.debit(a, "95", "t3")["status"] == "submitted"


def test_what_waits_is_settled_before_what_failed(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    for i in range(5):
        w.debit(a, "1", f"t{i}")
        if i < 4:
            _old(w, reference=f"t{i}")
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET status='failed', updated_at=%s WHERE nonce<4", ("2099-01-01T00:00:00+00:00",))
    seen: list[int] = []
    real = w.chain.outcome
    w.chain.outcome = lambda n, h, nonce, *r: seen.append(nonce) or real(n, h, nonce, *r)     # type: ignore[method-assign]
    w.tick()
    assert seen[0] == 4 and sorted(seen) == [0, 1, 2, 3, 4]


def test_a_wallet_whose_transfers_keep_failing_waits(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    for _ in range(5):
        w.chain.state[_sign(w, _start(w, a, "1")["tx_id"])["tx_hash"]] = "failed"
        w.tick()
    assert _start(w, a, "1", 429)["detail"]["code"] == "too_many_transfers"
    b = w.wallet(ref="u2")
    w.fund(b, USDC, 100)
    many = [_start(w, b, "1")["tx_id"] for _ in range(7)]                    # started first, signed after
    got = [w.call("a", "POST", f"/wallets/v1/transfers/{x}/signature", {"signature": "0x" + "01" * 65}).get("status") for x in many]
    assert got == ["submitted"] * 5 + [None] * 2


def test_a_hung_network_takes_nothing_from_the_others(w: World, monkeypatch: pytest.MonkeyPatch):
    import threading

    from app.wallets.service import WalletError
    monkeypatch.setattr("app.wallets.service.READ_WAIT", 0.3)
    monkeypatch.setattr("app.wallets.service.SLOW_WAIT", 0.05)
    s, go = routes.service(), threading.Event()
    for _ in range(40):                                                      # more than all threads of one network
        with pytest.raises(WalletError):
            s._ask("arbitrum", lambda: go.wait(5))
    t0 = time.monotonic()
    assert s._ask("base", lambda: 7) == 7 and time.monotonic() - t0 < 0.2
    go.set()
    time.sleep(0.2)
    s._hung.clear()
    assert s._ask("arbitrum", lambda: 8) == 8                                # and it is itself again once it answers


def test_a_block_refused_in_any_words_is_set_aside_but_not_an_outage(w: World, monkeypatch: pytest.MonkeyPatch):
    w.wallet()
    w.tick()
    w.chain.block += 20
    real, down = w.chain.deposits, [True]
    bad = w.chain.block - 8

    def deposits(n: str, wallets: list[str], first: int, last: int, small: bool = False) -> Any:
        if n == "base" and (down[0] or first <= bad <= last):
            raise RuntimeError("query timeout exceeded")
        return real(n, wallets, first, last)
    monkeypatch.setattr(w.chain, "deposits", deposits)

    def aside() -> list[int]:
        with w.db.transaction("*") as c:
            return [r["block"] for r in c.fetchall("SELECT block FROM wallet_scan WHERE network LIKE 'base:missed:%'")]
    for _ in range(15):
        w.tick()
    assert aside() == []                                                     # nothing answers: that isn't about a block
    down[0] = False
    for _ in range(25):
        w.tick()
    assert aside() == [bad]


def test_a_slow_network_costs_a_signature_seconds_not_a_place(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100)
    monkeypatch.setattr("app.wallets.service.READ_WAIT", 0.3)
    monkeypatch.setattr("app.wallets.service.SEND_WAIT", 0.2)
    t = _start(w, a, "1")
    real, send = w.chain.deployed, w.chain.broadcast
    w.chain.deployed = lambda n, x: time.sleep(1.5) or real(n, x)            # type: ignore[method-assign]
    t0 = time.monotonic()
    assert _sign(w, t["tx_id"], 503)["detail"]["code"] == "networks_unavailable" and time.monotonic() - t0 < 1
    w.chain.deployed = real                                                  # type: ignore[method-assign]
    routes.service()._hung.clear()
    w.chain.broadcast = lambda n, raw: time.sleep(1) or send(n, raw)         # type: ignore[method-assign]
    t0 = time.monotonic()
    assert _sign(w, t["tx_id"])["status"] == "submitted" and time.monotonic() - t0 < 0.9
    time.sleep(1.2)
    assert len(w.chain.sent) == 1                                            # it went out all the same


def test_an_earlier_payment_that_cannot_be_read_declines_nobody(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.debit(a, "60", "tap")
    w.fund(a, USDC, 40)
    _forget(w)
    monkeypatch.setattr(w.chain, "mined", lambda n, h: (_ for _ in ()).throw(OSError("no answer")))
    assert w.debit(a, "40", "tap2", 503)["detail"]["code"] == "networks_unavailable"


def test_a_payment_found_with_another_amount_is_not_confirmed_as_asked(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.chain.done.add(("base", a["address"].lower(), chain.debited_calldata(chain.debit_id(a["wallet_id"], "tap"))))
    w.chain.paid_amount = 10 * 10**6
    assert w.debit(a, "90", "tap", 409)["detail"]["code"] == "reference_reused"
    assert w.debit(a, "10", "tap")["status"] == "confirmed"


def test_the_estimate_is_for_the_block_the_balance_was_read_at(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CRI_WALLETS_OPERATOR_KEY", hex(0xA11CE))
    asked: list[list[Any]] = []

    def answer(m: str, p: list[Any]) -> Any:
        if m == "eth_estimateGas":
            asked.append(p)
            if len(p) == 2 and len(asked) == 1:
                raise RuntimeError("invalid params: too many arguments")
        return hex(gas[0])
    gas = [100_000]
    g = _gateway(monkeypatch, answer)
    assert g.estimate("base", SHOP, b"x", 77)[0] == 130_000
    assert asked[0][1] == hex(77) and len(asked[1]) == 1
    gas[0] = 36_865                                                          # what a call to an address with no contract costs
    with pytest.raises(RuntimeError, match="doesn't have the wallet"):
        g.estimate("base", SHOP, b"x")
    assert g.estimate("base", SHOP, b"")[0] > 0                              # a filler has no data


def test_a_voided_transfer_is_asked_about_and_a_childs_parent_is_locked(w: World, monkeypatch: pytest.MonkeyPatch):
    from app.platform.db import Connection
    r = {"type": "transfer", "address": SHOP, "details": '{"nonce": "7"}', "wallet_id": "x", "reference": "y"}
    assert routes.service()._done_view(r) == (SHOP, chain.used_nonce_calldata(7), chain.voided_calldata(7))
    tr = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "treasury", "ref": "t", "owner": USER}, 201)
    ch = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "child", "ref": "c", "parent_id": tr["wallet_id"]}, 201)
    w.fund(ch, USDC, 10)
    keys: list[str] = []
    monkeypatch.setattr(Connection, "advisory_lock", lambda self, key: keys.append(key))
    w.debit(ch, "1", "tap", 409)
    locks = [k for k in keys if k.startswith("wallet")]
    assert locks == [f"wallet:{ch['wallet_id']}", f"wallet:{tr['wallet_id']}", "wallet-operator:base"]


# ---------------------------------------------------------------------------- balances known without asking (26 Dec 2026)

def _known(w: World, a: dict[str, Any], n: str = "base") -> None:
    """The worker has read this balance."""
    s = routes.service()
    s._touched.add((a["wallet_id"], n))
    s._refresh(w.db)
    with w.db.transaction("*") as c:
        assert c.fetchone("SELECT 1 FROM wallet_known WHERE wallet_id=%s", (a["wallet_id"],))


def test_a_known_balance_pays_without_reading_the_network(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    _known(w, a)
    assert w.debit(a, "40", "t1")["status"] == "submitted"
    w.chain.read_at.clear()
    assert w.debit(a, "35", "t2")["status"] == "submitted"
    assert not w.chain.read_at                                                # decided from what the worker had read, less t1
    assert w.debit(a, "35", "t3")["status"] == "declined"                     # 100 - 40 - 35: the network is asked before a no
    assert w.chain.read_at


def test_a_known_balance_is_not_used_after_something_settled_later(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    _known(w, a)
    t = w.debit(a, "60", "t1")
    w.fund(a, USDC, 40)                                                       # it left, in a later block
    w.chain.state[t["tx_hash"]], w.chain.block, w.chain.down = "confirmed", 200, False
    routes.service()._touched.clear()
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET status='confirmed', details=%s WHERE tx_id=%s", (json.dumps({"block": 197}), t["tx_id"]))
    assert w.debit(a, "60", "t2")["status"] == "declined"                     # the 100 we know of is older than that


def test_a_known_balance_the_network_does_not_have_is_looked_up_again(w: World):
    a = w.wallet()
    w.fund(a, USDC, 100)
    _known(w, a)
    w.debit(a, "10", "t1")
    w.chain.refuse, real = True, routes.service().gw.estimate                 # a deposit was taken back, say: the first try is refused
    calls: list[int] = []

    def once(*x: Any, **k: Any) -> tuple[int, int]:
        calls.append(1)
        w.chain.refuse = len(calls) == 1
        return real(*x, **k)
    routes.service().gw.estimate = once                                       # type: ignore[method-assign]
    assert w.debit(a, "20", "t2")["status"] == "submitted" and len(calls) == 2


def test_after_a_restore_nothing_is_decided_from_a_known_balance(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100)
    _known(w, a)
    w.debit(a, "10", "t1")
    monkeypatch.setenv("CRI_WALLETS_AFTER_RESTORE", "true")
    with w.db.transaction("*"):
        assert routes.service()._quick(routes.service()._row(a["wallet_id"], None), 10_000_000) is None


def test_a_known_balance_on_a_network_that_is_down_leaves_the_others(w: World, monkeypatch: pytest.MonkeyPatch):
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.debit(a, "10", "t1")
    w.fund(a, USDC, 50, "arbitrum")
    monkeypatch.setattr(w.chain, "balance", lambda n, t, h, b, real=w.chain.balance: real(n, t, h, b) if n == "arbitrum" else (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(w.chain, "estimate", lambda n, *x, real=w.chain.estimate: real(n, *x) if n == "arbitrum" else (_ for _ in ()).throw(OSError()))
    assert w.debit(a, "20", "t2")["network"] == "arbitrum"


# ---------------------------------------------------------------------------- deposits that leave no log (26 Dec 2026)

ETHER = 10**18


@pytest.fixture()
def coin(w: World, monkeypatch: pytest.MonkeyPatch) -> World:
    nets = {"base": {**NETS["base"], "tokens": [*NETS["base"]["tokens"], {"symbol": "ETH", "token": chain.NATIVE, "decimals": 18, "least": ETHER // 1000}]}}
    monkeypatch.setattr(w.chain, "networks", lambda: nets)
    del routes.service()._coins
    return w


def _came_in(w: World, a: dict[str, Any]) -> list[tuple[str, str]]:
    rows = w.call("a", "GET", f"/wallets/v1/transactions?wallet_id={a['wallet_id']}&type=deposit")
    return [(r["token"], r["amount"]) for r in reversed(rows["transactions"])]


def _pass(w: World, blocks: int = 20) -> None:
    w.chain.block += blocks
    w.tick()


def test_a_networks_own_coin_is_recorded_once_for_each_time_it_comes(coin: World):
    w, a = coin, coin.wallet()
    _pass(w)
    assert _came_in(w, a) == []
    w.fund(a, chain.NATIVE, 1)
    _pass(w)
    _pass(w)
    assert _came_in(w, a) == [(chain.NATIVE, "1." + "0" * 18)]
    w.fund(a, chain.NATIVE, 3)
    _pass(w)
    assert [x[1][:2] for x in _came_in(w, a)] == ["1.", "2."]


def test_what_was_there_before_the_wallet_is_recorded_once(coin: World):
    w = coin
    a = w.wallet(deploy=False)
    w.fund(a, USDC, 70)
    w.chain.logs.append({"n": "base", "block": 130, "token": USDC, "from": SHOP, "to": a["address"], "amount": 20_000_000, "tx_hash": "0xl", "log": 0})
    w.chain.block = 120                                                      # 50 before, with nobody watching; 20 come in block 130
    w.fund(a, USDC, 50)
    w.tick()
    w.fund(a, USDC, 70)
    for _ in range(4):
        _pass(w)
    assert sorted(x[1] for x in _came_in(w, a)) == ["20.000000", "50.000000"]
    with w.db.transaction("*") as c:                                         # every block read again, as the second look does
        c.execute("DELETE FROM wallet_scan")
    w.chain.logs.append({"n": "base", "block": 5, "token": USDC, "from": SHOP, "to": a["address"], "amount": 50_000_000, "tx_hash": "0xe", "log": 0})
    _pass(w)
    assert len(_came_in(w, a)) == 2                                          # the 50 are in block 5, and counted already


def _row_of(w: World, a: dict[str, Any], typ: str, block: int, amount: int, **k: Any) -> None:
    s = routes.service()
    with w.db.transaction("*"):
        s._record(s._row(a["wallet_id"], None), typ, "confirmed", f"x{block}{typ}", "base", k.get("token", chain.NATIVE), amount, k.get("to", SHOP),
                  {"decimals": 18, "block": block, **k.get("details", {})}, tx_hash=f"0x{block}{typ}")


def test_our_own_transactions_are_not_deposits_and_hide_none(coin: World):
    w, a = coin, coin.wallet()
    w.fund(a, chain.NATIVE, 5)
    _pass(w)
    at = w.chain.block
    w.fund(a, chain.NATIVE, 4)                                       # two left, one came
    _row_of(w, a, "transfer", at + 3, 2 * ETHER)
    w.chain.mined_[f"0x{at + 3}transfer"] = at + 2
    _pass(w)
    assert [x[1][:2] for x in _came_in(w, a)] == ["5.", "1."]
    at = w.chain.block
    w.fund(a, chain.NATIVE, 6)                                       # a child swept two into it: its partner heard of them there
    child = w.call("a", "POST", "/wallets/v1/wallets", {"kind": "user", "ref": "c", "owner": USER}, 201)
    _row_of(w, child, "sweep", at + 3, 2 * ETHER, to=a["address"])
    w.chain.mined_[f"0x{at + 3}sweep"] = at + 2
    _pass(w)
    assert len(_came_in(w, a)) == 2
    at = w.chain.block
    w.fund(a, chain.NATIVE, 7)                                       # a sale of the coin, of which some was wrapped already
    _row_of(w, a, "debit", at + 3, 100, token=USDC, details={"claims": {chain.NATIVE: str(ETHER)}})
    w.chain.mined_[f"0x{at + 3}debit"] = at + 2
    _pass(w)
    assert len(_came_in(w, a)) == 2                                          # nothing is claimed that can't be known
    w.fund(a, chain.NATIVE, 8)
    _pass(w)
    assert len(_came_in(w, a)) == 3                                          # and it goes on from there


# ---------------------------------------------------------------------------- the agents' review of 26 December 2026

def test_the_service_as_deployed_has_prices() -> None:
    from app.wallets.service import Wallets
    s = Wallets()
    assert s.prices.gw is s.gw


def test_what_was_remembered_before_a_restore_is_forgotten(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a = w.wallet()
    w.fund(a, USDC, 100)
    _known(w, a)
    w.fund(a, USDC, 40)                                                       # 60 left, and the restored database lost the record
    w.chain.block = 5_000
    monkeypatch.setenv("CRI_WALLETS_AFTER_RESTORE", "true")
    w.tick()
    monkeypatch.delenv("CRI_WALLETS_AFTER_RESTORE")
    assert [w.debit(a, "30", f"x{i}")["status"] for i in range(2)] == ["submitted", "declined"]


def test_a_balance_with_a_deposit_that_was_taken_back_is_forgotten(w: World) -> None:
    a = w.wallet()
    w.fund(a, USDC, 100)
    w.chain.logs.append({"n": "base", "block": 90, "token": USDC, "from": SHOP, "to": a["address"], "amount": 60_000_000, "tx_hash": "0xd", "log": 0})
    w.tick()
    _known(w, a)
    w.chain.logs.clear()
    w.fund(a, USDC, 40)
    with w.db.transaction("*") as c:
        r = c.fetchone("SELECT * FROM wallet_transactions WHERE type='deposit'")
    routes.service()._taken_back(w.db, r)
    assert [w.debit(a, "30", f"x{i}")["status"] for i in range(2)] == ["submitted", "declined"]


def test_a_token_written_in_lower_case_is_the_same_token(coin: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w, tok = coin, "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd"
    nets = {"base": {**NETS["base"], "usdc": tok, "tokens": [{"symbol": "USDC", "token": tok, "decimals": 6}]}}
    monkeypatch.setattr(w.chain, "networks", lambda: nets)
    a = w.wallet()
    w.chain.logs.append({"n": "base", "block": 90, "token": evm.checksum(tok), "from": SHOP, "to": a["address"], "amount": 50_000_000, "tx_hash": "0xd", "log": 0})
    w.chain.bal[("base", tok, a["address"].lower())] = 50_000_000
    w.tick()
    _pass(w)
    assert [x[1] for x in _came_in(w, a)] == ["50.000000"]


def test_the_hubs_changes_are_told_first_whole_and_urgent_ones_on_top(w: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from app.wallets import hubwatch
    t = {v: k for k, v in hubwatch.TOPICS.items()}
    logs = [{"topics": [t["ImplementationDropped"]], "data": "0x" + f"{0:064x}", "transactionHash": f"0x{i:064x}"} for i in range(60)]
    logs.append({"topics": [t["GuardianProposed"]], "data": "0x" + f"{0xBAD:064x}{int(time.time()) + 604_800:064x}", "transactionHash": "0x" + "ab" * 32})
    order: list[str] = []
    todo = iter([logs])
    monkeypatch.setattr(w.chain, "hub_logs", lambda *x: order.append("hub") or next(todo, []))
    for i in range(5):                                                        # dust, to wallets that will never be set up
        d = w.wallet("a", f"d{i}", deploy=False)
        w.chain.logs.append({"n": "base", "block": 90, "token": USDC, "from": SHOP, "to": d["address"], "amount": 1, "tx_hash": f"0x{i}", "log": 0})
    real = w.chain.deployed
    monkeypatch.setattr(w.chain, "deployed", lambda *x: order.append("wallet") or real(*x))
    w.tick()
    said = [json.loads(x)["say"] for x in capsys.readouterr().out.splitlines() if "wallets_alarm" in x]
    assert "URGENT" in said[0][0] and sum(len(x) for x in said) == 61 and max(len(json.dumps(x)) for x in said) < 8_000
    assert order[0] == "hub"
    w.tick()
    order.clear()
    w.tick()
    assert "wallet" not in order                                              # the dust is not looked at for ever


def test_a_provider_that_answers_for_few_blocks_still_gives_the_hubs_changes(w: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from app.wallets import hubwatch
    w.chain.block = 5_000
    most = [100]

    def logs(n: str, topics: list[str], first: int, last: int) -> list[Any]:
        if last - first + 1 > most[0]:
            raise RuntimeError("eth_getLogs is limited to a 100 range")
        return []
    monkeypatch.setattr(w.chain, "hub_logs", logs)
    for _ in range(4):
        w.tick()
    with w.db.transaction("*") as c:
        assert c.fetchone("SELECT 1 FROM wallet_scan WHERE network='base:hub'")
    most[0] = 0                                                               # and one that answers for none is told
    monkeypatch.setattr(hubwatch, "UNREAD", -1)
    capsys.readouterr()
    w.tick()
    w.tick()
    out = capsys.readouterr().out
    assert out.count("base: the hub's changes of the last") == 1


def test_usdc_elsewhere_pays_when_one_network_refuses(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a, real = w.wallet(), w.chain.estimate
    w.fund(a, USDC, 100, "arbitrum")
    w.fund(a, USDC, 50, "base")

    def estimate(n: str, *x: Any, **k: Any) -> tuple[int, int]:
        if n == "arbitrum":
            raise GatewayError("NotOperator")
        return real(n, *x, **k)
    monkeypatch.setattr(w.chain, "estimate", estimate)
    routes.service()._there.update({("arbitrum", a["address"]), ("base", a["address"])})
    got = w.debit(a, "20", "t")
    assert got["status"] == "submitted" and got["network"] == "base"


def test_a_refused_sale_does_not_strike_out_the_good_coin_with_the_bad(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.wallets import spendable as S
    s, one, d = routes.service(), w.wallet(), NETS["base"]
    good, bad, good2 = ("0x" + c * 40 for c in ("a", "d", "f"))
    vol = {"GOOD": .02, "BAD": .03, "GOOD2": .04}
    monkeypatch.setitem(d, "tokens", [d["tokens"][0], *({"symbol": x, "token": t, "decimals": 18} for x, t in zip(vol, (good, bad, good2), strict=True))])
    for t in (good, bad, good2):
        w.chain.bal[("base", t, one["address"].lower())] = 60 * 10**18
    monkeypatch.setattr(w.chain, "market", lambda n, t, amount: S.Asset(n, t["symbol"], t["token"], amount, 1.0, 1, 1e6, vol[t["symbol"]], 0.0))
    real = w.chain.estimate

    def estimate(n: str, to: str, data: bytes, block: int | None = None) -> tuple[int, int]:
        if bad[2:] in data.hex():
            raise GatewayError("this token can't be sold")
        return real(n, to, data, block)
    monkeypatch.setattr(w.chain, "estimate", estimate)
    assert s.gw is w.chain
    got = w.debit(one, "100", "tap")
    assert got["status"] == "submitted" and {u["symbol"] for u in got["uses"]} == {"GOOD", "GOOD2"}, got


def test_an_amount_of_nothing_is_refused(w: World) -> None:
    a = w.wallet()
    w.fund(a, USDC, 5)
    w.call("a", "POST", f"/wallets/v1/wallets/{a['wallet_id']}/transfers", {"network": "base", "token": "USDC", "amount": "1e-9999999", "to": SHOP}, 422)
    w.debit(a, "1e-9999999", "z", 422)


def test_a_deposit_next_to_a_transfer_mined_under_its_first_hash_is_seen(coin: World) -> None:
    w, a = coin, coin.wallet()
    w.fund(a, chain.NATIVE, 5)
    _pass(w)
    at, s = w.chain.block, routes.service()
    w.fund(a, chain.NATIVE, 7)                                                # one out by our transfer, three in
    with w.db.transaction("*"):
        s._record(s._row(a["wallet_id"], None), "transfer", "confirmed", "x", "base", chain.NATIVE, ETHER, SHOP,
                  {"decimals": 18, "block": at + 3, "sent": {"hashes": ["0xfirst", "0xdearer"]}}, tx_hash="0xdearer")
    w.chain.mined_["0xfirst"] = at + 2
    _pass(w)
    _pass(w)
    assert [x[1][:2] for x in _came_in(w, a)] == ["5.", "3."]


def test_connections_are_counted_per_address_and_end_with_a_disconnect(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(w.chain, "networks", lambda: {"base": {**NETS["base"], "connected": "0x" + "cc" * 20}})

    def connect(who: str, ref: str, then: str = "", code: int = 200) -> dict[str, Any]:
        a = w.call(who, "POST", "/wallets/v1/wallets", {"kind": "connected", "ref": ref, "owner": USER}, 201)
        ask = w.call(who, "POST", f"/wallets/v1/wallets/{a['wallet_id']}/connections", {"network": "base", "daily_limit": "100"}, 201)
        if then:
            w.call(who, "POST", f"/wallets/v1/wallets/{a['wallet_id']}/{then}", None, 200)
        return w.call(who, "POST", f"/wallets/v1/connections/{ask['tx_id']}/signature", {"signature": "0x" + "11" * 65}, code)
    assert connect("a", "off", "disconnect", 409)["detail"]["code"] == "switched_off"
    for i in range(5):
        connect("a", f"c{i}")
        connect("b", f"c{i}")
    assert connect("b", "one-more", code=429)["detail"]["code"] == "too_many_connections"


def _tx(w: World, t: dict[str, Any]) -> dict[str, Any]:
    with w.db.transaction("*") as c:
        r = c.fetchone("SELECT * FROM wallet_transactions WHERE tx_id=%s", (t["tx_id"],))
    assert r is not None
    return dict(r)


def test_only_money_in_settled_blocks_is_guaranteed(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a = w.wallet()
    monkeypatch.setattr(w.chain, "balance", lambda n, t, h, b: 100_000_000 if (n, t) == ("base", USDC) and b >= 99 else 0)
    assert w.debit(a, "40", "new")["guaranteed"] is False                     # the network could still take that block back
    w.chain.block = 200
    assert w.debit(a, "40", "old")["guaranteed"] is True
    assert w.debit(a, "20", "last")["guaranteed"] is True and w.debit(a, "1", "more")["status"] == "declined"


def test_a_pass_that_is_late_cannot_fail_what_another_sent_again(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a, s = w.wallet(), routes.service()
    w.fund(a, WIKI, 1_000_000)
    t = w.debit(a, "25", "tap")
    w.chain.state[t["tx_hash"]] = "failed"
    said: list[str] = []
    event, real, first = s._event, s._replan, [True]
    monkeypatch.setattr(s, "_event", lambda r, typ: said.append(typ) or event(r, typ))

    def replan(db: Any, r: dict[str, Any], block: int) -> bool:
        if not first.pop():
            return real(db, r, block)
        first.append(False)
        first.append(False)
        s.reconcile(db)                                                       # the other pass, all of it
        return False                                                          # and this one believed that it can't be paid
    monkeypatch.setattr(s, "_replan", replan)
    s.reconcile(w.db)
    assert len(w.chain.sent) == 2 and _tx(w, t)["status"] == "submitted" and "wallet.debit.failed" not in said


def test_after_a_restore_every_network_is_asked_before_a_payment_is_called_failed(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a = w.wallet()
    w.fund(a, WIKI, 1_000_000)
    t = w.debit(a, "25", "tap")                                               # the backup is from here
    other = "arbitrum" if t["network"] == "base" else "base"
    w.chain.state[t["tx_hash"]] = "failed"                                    # then it was turned back, and made on the other network
    w.chain.done.add((other, a["address"].lower(), chain.debited_calldata(chain.debit_id(a["wallet_id"], "tap"))))
    monkeypatch.setenv("CRI_WALLETS_AFTER_RESTORE", "true")
    w.tick()
    r = _tx(w, t)
    assert (r["status"], r["network"], r["reason"]) == ("confirmed", other, "found_on_chain")


def test_the_hub_watch_catches_up_after_an_outage_and_says_so_meanwhile(w: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    down = [False]

    def logs(*x: Any) -> list[Any]:
        if down[0]:
            raise OSError("no answer")
        return []
    monkeypatch.setattr(w.chain, "hub_logs", logs)
    w.tick()
    down[0] = True
    for _ in range(12):
        w.chain.block += 30
        w.tick()
    down[0] = False
    for _ in range(3):
        w.chain.block += 30
        w.tick()
    with w.db.transaction("*") as c:
        row = c.fetchone("SELECT block FROM wallet_scan WHERE network='base:hub'")
    assert row and w.chain.block - row["block"] <= 3
    st = routes.service()._hub_reads["base"]                                  # answers, but far behind: not up to date
    w.chain.block += 100_000
    st["since"], st["blocks"] = time.time() - 901, 1
    capsys.readouterr()
    w.tick()
    assert "base: the hub's changes of the last 15 minutes" in capsys.readouterr().out


def test_nobody_can_use_up_another_partners_connections(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(w.chain, "networks", lambda: {"base": {**NETS["base"], "connected": "0x" + "cc" * 20}})

    def ask(who: str, ref: str) -> str:
        a = w.call(who, "POST", "/wallets/v1/wallets", {"kind": "connected", "ref": ref, "owner": USER}, 201)
        return str(w.call(who, "POST", f"/wallets/v1/wallets/{a['wallet_id']}/connections", {"network": "base", "daily_limit": "1"}, 201)["tx_id"])
    x = ask("b", "not-mine")
    w.chain.refuse = True                                                     # made-up signatures
    for _ in range(12):
        w.call("b", "POST", f"/wallets/v1/connections/{x}/signature", {"signature": "0x" + "11" * 65}, 422)
    w.chain.refuse = False
    w.call("a", "POST", f"/wallets/v1/connections/{ask('a', 'mine')}/signature", {"signature": "0x" + "22" * 65}, 200)


def test_every_market_a_plan_may_need_is_locked_before_it_is_made(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.platform.db import Connection
    from app.wallets import spendable as S
    a, x, y, locks = w.wallet(), "0x" + "aa" * 20, "0x" + "bb" * 20, []
    monkeypatch.setitem(NETS["base"], "tokens", [NETS["base"]["tokens"][0], *({"symbol": n, "token": t, "decimals": 18} for n, t in (("X", x), ("Y", y)))])
    for t in (x, y):
        w.chain.bal[("base", t, a["address"].lower())] = 10**24
    monkeypatch.setattr(w.chain, "market", lambda n, t, amount: S.Asset(n, t["symbol"], t["token"], amount, 1.0, 1, 1_000.0, .02 if t["symbol"] == "X" else .03, 0.0))
    monkeypatch.setattr(Connection, "advisory_lock", lambda self, k: locks.append(k))
    monkeypatch.setattr(routes.service(), "_selling", lambda but: {("base", x): 480.0} if locks[-1].startswith("wallet-sale") else {})
    got = w.debit(a, "400", "tap")                                            # while it waited, another payment took X's market
    assert [u["symbol"] for u in got["uses"]] == ["Y"]
    assert [k for k in locks if "sale" in k] == [f"wallet-sale:base:{x}", f"wallet-sale:base:{y}"]
    monkeypatch.setattr(routes.service(), "_selling", lambda but: {("base", x): 480.0, ("base", y): 480.0})
    assert w.debit(a, "400", "tap2")["reason"] == "market_busy"               # the owner has it; that is another answer than "no money"


def test_a_payment_made_again_sets_its_wallet_up_where_the_money_is(w: World) -> None:
    a = w.wallet()
    w.fund(a, WIKI, 1_000_000)
    t = w.debit(a, "25", "tap")
    other = "arbitrum" if t["network"] == "base" else "base"
    w.fund(a, WIKI, 0, t["network"])
    w.fund(a, USDC, 100, other)
    w.chain.code.discard((other, a["address"].lower()))
    routes.service()._there.clear()
    w.chain.state[t["tx_hash"]], w.chain.mined_[t["tx_hash"]] = "failed", w.chain.block
    w.tick()
    assert len(w.chain.sent) == 1                                             # that block could still come back differently: nowhere else yet
    w.chain.block += 20
    w.tick()
    assert len(w.chain.sent) == 2                                             # the set-up
    w.chain.code.add((other, a["address"].lower()))
    w.chain.state["0x" + evm.keccak256(w.chain.sent[1]["raw"].encode()).hex()] = "confirmed"
    w.tick()
    r = _tx(w, t)
    assert (r["status"], r["network"]) == ("submitted", other) and len(w.chain.sent) == 3


def test_a_turned_back_receipt_counts_only_when_its_number_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    g = _gateway(monkeypatch, lambda m, p: {"blockNumber": hex(90), "status": "0x0"} if m == "eth_getTransactionReceipt" else "0x" + "0" * 64)
    assert g.outcome("base", ["0xh"], 7, (100, 7), (SHOP, b"", None)) == "open"
    assert g.outcome("base", ["0xh"], 7, (100, 8), (SHOP, b"", None)) == "failed"


# ---------------------------------------------------------------------------- the third round, on the fixes of the second

def _aged(w: World, seconds: float) -> None:
    from datetime import UTC, datetime, timedelta
    with w.db.transaction("*") as c:
        c.execute("UPDATE wallet_transactions SET updated_at=%s", ((datetime.now(UTC) - timedelta(seconds=seconds)).isoformat(),))


def test_a_payment_settling_while_another_is_decided_is_not_forgotten(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a, s = w.wallet(), routes.service()
    w.fund(a, USDC, 100)
    _known(w, a)
    one = w.debit(a, "60", "one")
    floor, hit = s._floor, [False]

    def settles(row: dict[str, Any], n: str) -> int:
        out = floor(row, n)
        if not hit[0]:                                                        # the worker, right after this was read
            hit[0] = True
            w.fund(a, USDC, 40)
            with w.db.transaction("*") as c:
                c.execute("UPDATE wallet_transactions SET status='confirmed', details=%s WHERE tx_id=%s", (json.dumps({"block": 500}), one["tx_id"]))
        return out
    monkeypatch.setattr(s, "_floor", settles)
    with w.db.transaction("*"):
        got = s._quick(s._row(a["wallet_id"], None), 50 * 10**6)
    assert got is None


@pytest.mark.parametrize("resent", [False, True])
def test_a_payment_moves_to_another_network_only_from_a_deep_block(w: World, resent: bool) -> None:
    a = w.wallet()
    w.fund(a, WIKI, 1_000_000)
    t = w.debit(a, "25", "tap")
    first = t["tx_hash"]
    if resent:                                                                # the same number at a higher price, and then the first one is mined
        w.chain.latest = 0
        _aged(w, 301)
        w.tick()
        assert _tx(w, t)["tx_hash"] != first
    other = "arbitrum" if t["network"] == "base" else "base"
    w.fund(a, WIKI, 0, t["network"])
    w.fund(a, USDC, 100, other)
    w.chain.state[first] = "failed"
    w.tick()                                                                  # this node has no receipt: that says nothing
    assert _tx(w, t)["network"] == t["network"]
    w.chain.mined_[first] = w.chain.block - 3
    w.tick()
    assert _tx(w, t)["network"] == t["network"]
    w.chain.block += 15
    w.tick()
    assert _tx(w, t)["network"] == other


def test_a_network_that_is_down_holds_up_no_settling_elsewhere(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    ts = []
    for i in range(4):
        a = w.wallet(ref=f"u{i}")
        w.fund(a, USDC, 100)
        ts.append(w.debit(a, "10", "tap"))
    for i, t in enumerate(ts):
        w.chain.state[t["tx_hash"]] = "failed" if i < 2 else "confirmed"
    real, down = w.chain.says, [True]

    def says(n: str, *a: Any, **k: Any) -> bool:
        if n == "arbitrum" and down[0]:
            raise OSError("down")
        return real(n, *a, **k)
    monkeypatch.setattr(w.chain, "says", says)
    w.tick()
    assert [_tx(w, t)["status"] for t in ts] == ["submitted", "submitted", "confirmed", "confirmed"]
    down[0] = False
    w.tick()
    assert [_tx(w, t)["status"] for t in ts[:2]] == ["failed", "failed"]


def test_a_payment_found_elsewhere_counts_only_from_a_settled_block(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a = w.wallet()
    w.fund(a, USDC, 100)
    t = w.debit(a, "10", "tap")
    real, newest = w.chain.says, [True]
    monkeypatch.setattr(w.chain, "says", lambda n, to, data, block="latest": (not newest[0] or block == "latest") if n != t["network"] else real(n, to, data, block))
    w.chain.state[t["tx_hash"]] = "failed"
    w.tick()
    assert _tx(w, t)["status"] == "submitted"
    newest[0] = False
    w.tick()
    r = _tx(w, t)
    assert (r["status"], r["reason"], r["tx_hash"], r["nonce"]) == ("confirmed", "found_on_chain", "", None)      # the other network's were not this payment's


def test_a_payment_that_waits_takes_no_market_from_others(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(w.chain, "market", lambda n, t, amount: S.Asset(n, t["symbol"], t["token"], amount, 0.002, 1, 3_000.0, 0.10))
    bad, good = w.wallet(ref="bad"), w.wallet(ref="good")
    for x in (bad, good):
        w.fund(x, WIKI, 1_000_000)
    t = w.debit(bad, "1350", "tap")
    assert w.debit(good, "300", "now")["reason"] == "market_busy"
    w.fund(bad, WIKI, 0)                                                      # moved away, so it is turned back
    w.chain.state[t["tx_hash"]] = "failed"
    w.tick()
    assert _tx(w, t)["status"] == "submitted" and w.debit(good, "300", "tap")["status"] == "submitted"


def test_the_hub_watch_keeps_up_at_a_providers_limit_and_on_a_fast_network(w: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from app.wallets import hubwatch
    now = [1_000_000.0]
    monkeypatch.setattr(hubwatch.time, "time", lambda: now[0])

    class Fast:                                                               # four blocks a second, and a hundred at most in one question
        def networks(self) -> dict[str, Any]:
            return {"fast": {"start_block": 4_000_000 - 40}}

        def head(self, n: str) -> int:
            now[0] += 0.15
            return int(now[0] * 4)

        def depth(self, n: str) -> int:
            return 40

        def hub_logs(self, n: str, topics: list[str], first: int, last: int) -> list[Any]:
            now[0] += 0.15
            if last - first + 1 > 100:
                raise RuntimeError("block range too large")
            return []
    st: dict[str, Any] = {}
    for minute in range(60):
        now[0] = 1_000_000.0 + 60 * minute
        hubwatch.watch(Fast(), w.db, st)
    with w.db.transaction("*") as c:
        row = c.fetchone("SELECT block FROM wallet_scan WHERE network='fast:hub'")
    assert row and now[0] * 4 - row["block"] < 400 and "haven't been read" not in capsys.readouterr().out


def test_a_coin_without_a_signed_price_shows_its_worth_and_pays_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    g = Gateway()
    monkeypatch.setattr(g, "networks", lambda: {"n": {"sell": {"adapter": SHOP}, "wrapped_native": SHOP}})
    row = {"price": 2.0, "at": time.time(), "depth": 1e5, "daily_vol": 0.03, "fee": 0.001, "sig": "ab"}
    for sig, pays in (("ab", True), ("", False)):
        g.known = {("n", WIKI.lower()): {**row, "sig": sig}}
        a = g.market("n", {"symbol": "WIKI", "token": WIKI}, 100)
        assert a is not None and a.price == 2 and (S.spendable(a) > 0) == pays


def test_the_total_is_what_payments_can_really_take(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    six = [S.Asset("n", f"C{i}", f"0x{i}", 100, 1.0, 1, 1e6, 0.02 + i / 1_000, 0.0) for i in range(6)]
    most = S.most(six)["n"]
    assert 390 < most < 400                                                   # one payment sells at most four coins
    assert S.plan(most * 0.9999, six).approved and not S.plan(most * 1.001, six).approved
