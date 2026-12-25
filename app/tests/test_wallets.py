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
from app.wallets.gateway import Gateway, GatewayError, Signed
from app.wallets.service import Wallets

PEPPER = "test-pepper-0123456789"
HUB = "0x000000000000000000000000000000000000cafE"
USDC, WIKI = "0x" + "11" * 20, "0x" + "22" * 20
USER, MASTER, SHOP = "0x" + "b0" * 20, "0x" + "ee" * 20, "0x" + "55" * 20
NETS = {n: {"rpc": "https://x", "chain_id": i, "hub": HUB, "usdc": USDC, "usdc_decimals": 6, "wrapped_native": "0x" + "33" * 20,
            "master": MASTER, "tokens": [{"symbol": "USDC", "token": USDC, "decimals": 6}, {"symbol": "WIKICAT", "token": WIKI, "decimals": 18}]}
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
        self.paid: set[tuple[str, str, bytes]] = set()
        self.mined_: set[str] = set()
        self.floors: list[int] = []
        self.busy = False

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

    def balance(self, n: str, token: str, holder: str) -> int:
        self._up()
        return self.bal.get((n, token.lower(), holder.lower()), 0)

    def decimals(self, n: str, token: str) -> int:
        return 6 if token == USDC else 18

    def market(self, n: str, t: dict[str, Any], amount: float) -> S.Asset:
        return S.Asset(n, t["symbol"], t["token"], amount, 0.002, 1, 40_000, 0.15)

    def route(self, n: str, token: str, amount_in: int) -> dict[str, Any]:
        return {"adapter": "0x" + "77" * 20, "data": b"route", "price": 2, "at": 3, "sig": b"\1" * 65}

    def prepare(self, n: str, to: str, data: bytes, floor: int) -> Signed:
        self.floors.append(floor)
        if self.busy:
            raise RuntimeError("429 too many requests")
        if self.refuse:
            raise GatewayError("execution reverted")
        return self._signed(n, max(floor, sum(1 for x in self.sent if x["n"] == n)), to, data, 10)

    def _signed(self, n: str, nonce: int, to: str, data: bytes, price: int) -> Signed:
        raw = json.dumps([n, nonce, to, data.hex(), price])
        return Signed(nonce, raw, "0x" + evm.keccak256(raw.encode()).hex(), 21_000, price)

    def dearer(self, n: str, to: str, data: bytes, nonce: int, gas: int, price: int) -> Signed:
        return self._signed(n, nonce, to, data, price * 2)

    def mined(self, n: str, h: str) -> bool:
        return h in self.mined_

    def depth(self, n: str) -> int:
        return 3

    def says(self, n: str, to: str, data: bytes, block: str = "latest") -> bool:
        self._up()
        return (n, to.lower(), data) in self.paid

    def broadcast(self, n: str, raw: str) -> None:
        if has_transaction():
            raise AssertionError("sent before its record was saved")
        if self.drop:
            raise OSError("connection reset")
        if not any(x["raw"] == raw for x in self.sent):
            _, nonce, to, data, _price = json.loads(raw)
            self.sent.append({"n": n, "raw": raw, "nonce": nonce, "to": to, "data": bytes.fromhex(data)})

    def outcome(self, n: str, hashes: list[str], sender: str, nonce: int, done: Any = None) -> str:
        self._up()
        return next((self.state[h] for h in hashes if h in self.state), "open")

    def head(self, n: str) -> int:
        return self.block

    def deposits(self, n: str, wallets: list[str], first: int, last: int) -> list[dict[str, Any]]:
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
    w.chain.state[d["tx_hash"]] = "confirmed"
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
    w.chain.paid.add(("base", a["address"].lower(), chain.debited_calldata(chain.debit_id(a["wallet_id"], "tap"))))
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
    said: dict[str, Any] = {"receipt": {"blockNumber": hex(99), "status": "0x1"}, "count": 9, "paid": 0, "behind": False}

    def answer(m: str, p: list[Any]) -> Any:
        if m in ("eth_getTransactionCount", "eth_call"):
            assert p[1] == hex(90)                                           # as it stood ten blocks ago, at one named block
            if said["behind"]:
                raise RuntimeError("header not found")
            return hex(said["count"]) if m == "eth_getTransactionCount" else "0x" + f"{said['paid']:064x}"
        return hex(100) if m == "eth_blockNumber" else said["receipt"]
    g = _gateway(monkeypatch, answer)

    def look(nonce: int = 5) -> str:
        return g.outcome("base", ["0xh"], USER, nonce, (USER, b"x"))
    assert look() == "open"
    said["receipt"] = {"blockNumber": hex(90), "status": "0x1"}
    assert look() == "confirmed"
    said["receipt"] = {"blockNumber": hex(90), "status": "0x0"}
    assert look() == "failed"
    said["receipt"] = None
    assert look(9) == "open" and look() == "gone"                            # its number went to another one
    said["paid"] = 1
    assert look() == "confirmed"                                             # the wallet says it paid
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
    w.chain.paid.add(("base", a["address"].lower(), did))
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
    w.chain.mined_.add(t["tx_hash"])
    assert w.debit(a, "40", "tap2")["status"] == "submitted"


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
                raise OSError("HTTP Error 413: Payload Too Large")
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
        if not late:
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
        assert c.fetchall(Wallets._DUE) == []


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
    try:
        for t in ("a", "b", "a"):
            token = set_principal(Principal(tenant_id=f"{tag}{t}", role="client", key_id="k", tenant_kind="client"))
            try:
                with db.transaction(f"{tag}{t}") as c:
                    s._record({"tenant_id": f"{tag}{t}", "wallet_id": f"wal_{tag}{t}"}, "transfer", "submitted", f"r{len(fake.floors)}", "base",
                              sent=s._sign("base", SHOP, b""))
            finally:
                reset_principal(token)
        assert fake.floors == [0, 1, 2]
        import psycopg
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction("*") as c:
            c.execute("UPDATE wallet_transactions SET nonce=NULL WHERE tenant_id=%s", (f"{tag}a",))
    finally:
        db.close()


def test_a_hash_the_network_does_not_share_is_an_error(monkeypatch: pytest.MonkeyPatch):
    g = _gateway(monkeypatch, lambda m, p: "0x" + "00" * 32)
    with pytest.raises(RuntimeError, match="not by our hash"):
        g.broadcast("base", "0x01")
