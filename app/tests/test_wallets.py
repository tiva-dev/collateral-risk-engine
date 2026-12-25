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
from app.wallets.gateway import Gateway, GatewayError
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

    def prepare(self, n: str, to: str, data: bytes, floor: int) -> tuple[int, str, str]:
        if self.refuse:
            raise GatewayError("execution reverted")
        nonce = max(floor, sum(1 for x in self.sent if x["n"] == n))
        raw = json.dumps([n, nonce, to, data.hex()])
        return nonce, raw, "0x" + evm.keccak256(raw.encode()).hex()

    def says(self, n: str, to: str, data: bytes) -> bool:
        self._up()
        return (n, to.lower(), data) in self.paid

    def broadcast(self, n: str, raw: str) -> None:
        if has_transaction():
            raise AssertionError("sent before its record was saved")
        if self.drop:
            raise OSError("connection reset")
        if not any(x["raw"] == raw for x in self.sent):
            _, nonce, to, data = json.loads(raw)
            self.sent.append({"n": n, "raw": raw, "nonce": nonce, "to": to, "data": bytes.fromhex(data)})

    def outcome(self, n: str, h: str, sender: str, nonce: int, done: Any = None) -> str:
        self._up()
        return self.state.get(h, "open")

    def head(self, n: str) -> int:
        return self.block

    def deposits(self, n: str, wallets: list[str], first: int, last: int) -> tuple[list[dict[str, Any]], int]:
        mine = {w.lower() for w in wallets}
        return [x for x in self.logs if x["n"] == n and first <= x["block"] <= last and x["to"].lower() in mine], last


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
    assert w.debit(a, "1", "early")["reason"] == "wallet_deploying"
    w.chain.code.add(("base", a["address"].lower()))
    assert w.debit(a, "1", "later")["status"] == "submitted"


def test_no_payment_is_ever_sent_to_a_wallet_that_is_not_there(w: World):
    a = w.wallet(deploy=False)
    w.fund(a, USDC, 10)
    assert w.debit(a, "1", "first")["reason"] == "wallet_deploying"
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
    said = {"receipt": {"blockNumber": hex(99), "status": "0x1"}, "count": 9}

    def answer(m: str, p: list[Any]) -> Any:
        if m == "eth_getTransactionCount":
            assert p[1] == hex(97)                                           # as it stood three blocks ago
            return hex(said["count"])
        return hex(100) if m == "eth_blockNumber" else said["receipt"]
    g = _gateway(monkeypatch, answer)
    assert g.outcome("base", "0xh", USER, 5) == "open"
    said["receipt"] = {"blockNumber": hex(97), "status": "0x1"}
    assert g.outcome("base", "0xh", USER, 5) == "confirmed"
    said["receipt"] = None
    assert g.outcome("base", "0xh", USER, 9) == "open"
    assert g.outcome("base", "0xh", USER, 5) == "failed"                     # its number went to another one
    monkeypatch.setattr("app.wallets.gateway.rpc.call", lambda url, to, data: (1).to_bytes(32, "big"))
    assert g.outcome("base", "0xh", USER, 5, (USER, b"")) == "confirmed"     # the wallet says it paid


def test_a_flood_of_transfers_only_shortens_the_range(monkeypatch: pytest.MonkeyPatch):
    asked = []

    def answer(m: str, p: list[Any]) -> Any:
        first, last = int(p[0]["fromBlock"], 16), int(p[0]["toBlock"], 16)
        asked.append((first, last))
        assert p[0]["address"] == [USDC, WIKI]                               # made-up tokens don't count
        if last - first > 100:
            raise RuntimeError("query returned more than 10000 results")
        return []
    assert _gateway(monkeypatch, answer).deposits("base", [USER], 1, 500) == ([], 63)
    assert asked == [(1, 500), (1, 250), (1, 125), (1, 63)]


def test_a_hash_the_network_does_not_share_is_an_error(monkeypatch: pytest.MonkeyPatch):
    g = _gateway(monkeypatch, lambda m, p: "0x" + "00" * 32)
    with pytest.raises(RuntimeError, match="not by our hash"):
        g.broadcast("base", "0x01")
