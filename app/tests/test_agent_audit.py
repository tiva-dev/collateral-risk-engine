"""The agents' audit of 25 December 2026: findings on the platform, the terms signer and the job queue."""
from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from app.onchain import evm, levels, rpc, screening, terms
from app.onchain.deployments import DEPLOYMENTS, MARKETS_TENANT
from app.platform.db import Database
from app.platform.keys import create_tenant, issue_key
from app.platform.schema import migrate
from app.platform.settings import PlatformSettings
from app.product import service as S
from app.tests.test_product_api import create_app_for

PEPPER = "test-pepper-0123456789"
TSLA, WEAK, USD = "0x" + "51" * 20, "0x" + "52" * 20, "0x" + "0d" * 20
VAULT, OWNER, MORPHO = "0x" + "c0" * 20, "0x85f2b87F17F8a9c911200E6364a1dd3dF229861F", "0x" + "70" * 20


@pytest.fixture()
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, Database, dict[str, str]]]:
    monkeypatch.setattr(S, "clock", lambda market: date(2026, 12, 24))
    tmp = tempfile.TemporaryDirectory()
    db = Database(f"sqlite:///{Path(tmp.name) / 'cri.sqlite3'}")
    migrate(db)
    with db.transaction("*") as conn:
        create_tenant(conn, "tiva", "Tiva", "internal")
        create_tenant(conn, "a", "Partner A", "client")
        create_tenant(conn, MARKETS_TENANT, "Lombard Markets", "internal")
        key = issue_key(conn, "tiva", "admin", "op", PEPPER, "test")[1]
    s = PlatformSettings(environment="test", role="api", database_url=db.url, api_key_pepper=PEPPER,
                         lending_permitted=False, execution_permitted=False, webhook_allow_http=False)
    yield TestClient(create_app_for(s, db)), db, {"Authorization": f"Bearer {key}"}
    db.close()
    tmp.cleanup()


# ---------------------------------------------------------------------------- the platform

def test_a_new_key_is_shown_once_and_never_stored(api: Any) -> None:
    c, db, h = api
    h = {**h, "Idempotency-Key": "k1"}
    first = c.post("/admin/tenants/a/keys", json={"role": "client", "label": "x"}, headers=h)
    if first.status_code == 404:                                             # the route takes the tenant in its body
        first = c.post("/admin/keys", json={"tenant_id": "a", "role": "client", "label": "x"}, headers=h)
    assert first.status_code < 300, first.text
    raw = first.json()["api_key"]
    with db.transaction("*") as conn:
        rows = conn.fetchall("SELECT response_body FROM idempotency_keys")
    assert rows and all(raw not in str(r["response_body"]) for r in rows)
    again = c.request("POST", str(first.request.url.path), content=first.request.content, headers=h)
    assert again.headers["Idempotent-Replayed"] == "true" and again.json()["api_key"].startswith("(shown once")


def test_access_is_decided_on_the_path_served_not_on_the_host_header(api: Any) -> None:
    c, _, _ = api
    r = c.post("/internal/webhooks/dispatch", headers={"Host": "api.test/markets/v1/x?"})
    assert r.status_code in (401, 403, 404)


def test_a_crowd_of_one_kind_does_not_hide_an_urgent_job(api: Any) -> None:
    _, db, _ = api
    with db.transaction("*") as conn:
        def add(tenant: str, i: int, kind: str) -> None:
            conn.execute("INSERT INTO product_jobs (tenant_id, job_id, kind, status, request, request_sha256, engine, created_by, created_at) "
                         "VALUES (%s,%s,%s,'queued','{}','x','e','t',%s)", (tenant, f"{tenant}-{kind}-{i}", kind, f"2026-12-25T00:{i // 60:02d}:{i % 60:02d}"))
        for i in range(400):
            add(MARKETS_TENANT, i, "markets_withdrawal")
        add("a", 3000, "recovery_plan")
    jobs = S.pending_jobs(db)
    assert jobs[0]["kind"] == "recovery_plan" and len(jobs) == 20


def test_anyone_may_ask_but_not_fill_the_queue(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.onchain import routes
    c, _db, _ = api
    monkeypatch.setattr(routes, "_asked", {})
    monkeypatch.setattr(terms, "build_withdrawal", lambda n, b: {"market": "CRYPTO", "holdings": [{"symbol": "BTC", "market": "CRYPTO", "quantity": 1}],
                                                                "onchain": {"network": n, "loan_id": b["loan_id"]}})
    net = "robinhood-testnet-v2"

    def ask(i: int) -> Any:
        return c.post(f"/markets/v1/withdrawals/{net}", json={"loan_id": i, "asset": TSLA, "amount": "1"})
    assert ask(0).json()["job_id"] == ask(0).json()["job_id"]                # the same question, the same job
    codes = [ask(i).status_code for i in range(60)]
    assert codes.count(202) == routes.MAX_WAITING and codes[-1] == 429


def test_an_older_settings_message_cannot_undo_a_newer_one(api: Any) -> None:
    _, db, _ = api
    with db.transaction("*") as conn:
        def save(on: bool, at: int) -> None:
            screening.save(conn, MARKETS_TENANT, "n", "0xL", on, "0xL", screening.settings_message("n", "0xL", on, at), "0x")
        save(False, 1_000)
        save(True, 1_100)
        with pytest.raises(screening.ScreeningError, match="later settings"):
            save(False, 1_000)
        assert screening.load(conn, "n", "0xL")["sanctions_screening"]


# ---------------------------------------------------------------------------- the terms signer

class Chain:
    """A market of 25 December 2026: offers with a ceiling, assets with theirs."""
    selector = staticmethod(rpc.selector)

    def __init__(self) -> None:
        self.lender_max, self.own_max, self.slip = 4_000, 0, 500
        self.levels = (8_500, 9_000, 8_000)
        self.held = {TSLA: 10 * 10**18, WEAK: 10 * 10**18}

    def vault_of(self, url: str, factory: str, owner: str) -> str:
        return VAULT

    def balance_of(self, url: str, token: str, holder: str) -> int:
        return self.held[token]

    def loan_state(self, url: str, market: str, i: int) -> dict[str, Any]:
        return {"open": True, "offer_id": 2, "debt": 1_000 * 10**6, "opened": (8_500, 9_000, 8_000), "levels": self.levels}

    def collateral(self, url: str, market: str, i: int) -> tuple[list[str], list[int]]:
        return list(self.held), list(self.held.values())

    def call(self, url: str, to: str, data: bytes) -> bytes:
        def words(*x: Any) -> bytes:
            return b"".join((int(v, 16) if isinstance(v, str) else v).to_bytes(32, "big") for v in x)
        sel, s = data[:4], rpc.selector
        if sel == s("offer(uint64)"):
            return words(OWNER, USD, 1, 1, 1, self.lender_max, 1200, 1, 1, 10**12)
        if sel == s("assetConfig(address,address)"):
            return words(1, 3600, self.slip, 1, self.own_max, 0)
        if sel == s("levelsNow(uint256)"):
            return words(*self.levels)
        raise AssertionError(sel.hex())


@pytest.fixture()
def chain(monkeypatch: pytest.MonkeyPatch) -> Chain:
    monkeypatch.setitem(DEPLOYMENTS, "t", {
        "rpc": "https://x", "chain_id": 9, "version": 2, "market": "0x" + "77" * 20, "factory": "0x" + "fa" * 20, "price_times": True,
        "test_network": True, "morpho": MORPHO, "loan_tokens": {USD: {"symbol": "tUSD", "decimals": 6, "currency": "USD"}},
        "assets": {TSLA: {"symbol": "TSLA", "market": "US", "decimals": 18}, WEAK: {"symbol": "WEAK", "market": "US", "decimals": 18}}})
    monkeypatch.setenv("CRI_MARKETS_RISK_SIGNER_KEY", hex(0xA11CE))
    return Chain()


def engine(value: float, start: float, call: float, sale: float, target: float) -> Any:
    return lambda _r: {"status": "LEVELS", "collateral_value": value, "target_ltv": target, "call_ltv": call, "liquidation_ltv": sale, "approved_ltv": start}


def test_nothing_is_signed_past_the_lenders_or_the_assets_ceiling(chain: Chain) -> None:
    body = {"borrower": OWNER, "assets": [TSLA], "amount": str(1_500 * 10**6), "offer_id": 2}
    req = terms.build_request("t", body, reader=chain)
    out = terms.compute(req, engine(3_500, 0.8, 0.96, 0.97, 0.7))
    assert out["outcome"] == "DECLINED" and out["max_ltv_bps"] == 4_000 and out["levels"]["liquidation_bps"] == 9_499
    chain.lender_max = 0
    assert terms.compute(terms.build_request("t", body, reader=chain), engine(3_500, 0.8, 0.85, 0.9, 0.7))["max_ltv_bps"] == 7_500
    chain.own_max = 8_500
    assert terms.compute(terms.build_request("t", body, reader=chain), engine(3_500, 0.8, 0.85, 0.9, 0.7))["max_ltv_bps"] == 8_000


def test_collateral_is_counted_only_in_the_listed_morpho(chain: Chain) -> None:
    params = {"loan_token": USD, "collateral_token": TSLA, "oracle": TSLA, "irm": TSLA, "lltv": "1"}
    with pytest.raises(terms.TermsError, match="listed Morpho"):
        terms.build_request("t", {"borrower": OWNER, "assets": [TSLA], "amount": "1", "refinance_from": {"morpho": "0x" + "bad0" * 10, "params": params}},
                            reader=chain)


def test_a_withdrawal_keeps_the_lenders_ceiling_and_stays_under_the_loans_call_level(chain: Chain) -> None:
    req = terms.build_withdrawal("t", {"loan_id": 0, "asset": TSLA, "amount": str(10**18)}, reader=chain)
    assert terms.compute_withdrawal(req, engine(2_600, 0.8, 0.85, 0.9, 0.7))["max_ltv_bps"] == 4_000
    chain.lender_max, chain.own_max, chain.levels = 0, 9_000, (6_000, 7_000, 5_000)
    req = terms.build_withdrawal("t", {"loan_id": 0, "asset": TSLA, "amount": str(10**18)}, reader=chain)
    assert terms.compute_withdrawal(req, engine(2_600, 0.8, 0.85, 0.89, 0.7))["withdrawal"]["maxLtvBps"] == 5_999


def test_what_stays_behind_must_first_have_levels_that_fit_it(chain: Chain) -> None:
    chain.lender_max = 0
    req = terms.build_withdrawal("t", {"loan_id": 0, "asset": TSLA, "amount": str(10**18)}, reader=chain)
    out = terms.compute_withdrawal(req, engine(3_400, 0.35, 0.40, 0.50, 0.30))
    up = out["level_update"]
    assert out["outcome"] == "LEVELS_FIRST" and "withdrawal" not in out
    assert up["levels"] == {"callBps": 6_500, "liquidationBps": 7_000, "targetBps": 6_000}      # as far as the contract lets them move
    digest = evm.level_update_digest(9, DEPLOYMENTS["t"]["market"], loan_id=0, levels=(6_500, 7_000, 6_000), nonce=int(up["nonce"]),
                                     deadline=up["deadline"], version=2)
    assert evm.recover(digest, bytes.fromhex(up["signature"][2:])) == evm.address_of(0xA11CE)


def test_open_loans_get_new_levels_once_a_day(chain: Chain, api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _, db, _ = api
    monkeypatch.setattr(levels, "_looked", {})
    monkeypatch.setattr(levels, "_jobs", {})
    build = terms.build_levels
    monkeypatch.setattr(levels.terms, "build_levels", lambda n, i: build(n, i, chain))
    sent: list[bytes] = []
    monkeypatch.setattr(levels.rpc, "send", lambda url, cid, key, to, data: sent.append(data) or "0xtx")
    assert levels.step(db, {"t": [0]}, 1, now=1_000.0) == []
    with db.transaction("*") as conn:
        job = conn.fetchone("SELECT job_id, kind, request FROM product_jobs")
        assert job is not None and job["kind"] == "markets_levels"
        out = terms.compute_levels(json.loads(job["request"]), engine(3_400, 0.6, 0.65, 0.7, 0.6))
        conn.execute("UPDATE product_jobs SET status='succeeded', result=%s WHERE job_id=%s", (json.dumps(out), job["job_id"]))
    assert levels.step(db, {"t": [0]}, 1, now=2_000.0)[0]["tx"] == "0xtx" and len(sent) == 1
    assert levels.step(db, {"t": [0]}, 1, now=3_000.0) == [] and len(sent) == 1                  # asked again tomorrow
    same = terms.compute_levels(build("t", 0, chain) or {}, engine(3_400, 0.8, 0.851, 0.9, 0.8))
    assert same["outcome"] == "UNCHANGED"


def test_the_level_update_calldata_is_the_contracts() -> None:
    u = {"loanId": 7, "levels": {"callBps": 6500, "liquidationBps": 7000, "targetBps": 6000}, "nonce": "5", "deadline": 9, "signature": "0x" + "ab" * 65}
    data = levels.calldata(u).hex()
    assert data in (Path(__file__).parents[2] / "contracts/test/PythonSigner.t.sol").read_text()


def test_a_vault_that_changed_hands_over_there_is_not_sent_to(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.onchain import routes
    c, _, _ = api
    src = next(n for n, d in DEPLOYMENTS.items() if d.get("cctp_adapter") and n.startswith("base"))
    dst = next(n for n, d in DEPLOYMENTS.items() if d.get("cctp_adapter") and n != src)
    monkeypatch.setattr(routes.wallet, "vault", lambda d, o: {"vault": VAULT})
    far = DEPLOYMENTS[dst]["rpc"]
    code = {"there": "0x6000"}
    monkeypatch.setattr(routes.wallet.rpc, "request", lambda url, m, p: code["there"] if url == far else "0x6000")
    owner = {"a": "0x" + "ee" * 20}
    monkeypatch.setattr(routes.wallet.rpc, "call", lambda url, to, data: evm.encode((owner["a"] if url == far else OWNER, "address")))

    def send(**k: Any) -> Any:
        return c.post(f"/markets/v1/vaults/{src}/{OWNER}/send", json={"to_network": dst, "amount_raw": "1000000", **k})
    assert send().status_code == 409 and "someone else" in send().json()["detail"]
    assert send(recipient="0x" + "aa" * 20).status_code == 200
    owner["a"] = OWNER
    assert send().status_code == 200
    code["there"], owner["a"] = "0x", "0x" + "ee" * 20                       # not deployed yet: only the owner can
    assert send().status_code == 200


def test_offers_beyond_the_first_two_hundred_are_listed_and_an_outage_is_not_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.onchain import rpc, wallet
    d = {"rpc": "https://x", "market": VAULT, "loan_tokens": {}, "assets": {}}
    down: list[int] = []

    def call(url: str, to: str, data: bytes) -> bytes:
        if data[:4] == rpc.selector("offerCount()"):
            return (205).to_bytes(32, "big")
        i = int.from_bytes(data[4:36], "big")
        if i in down:
            raise OSError("timed out")
        return b"".join(x.to_bytes(32, "big") for x in (1, 2, 1, 1, 1, 7000, 900, 86_400, 3600, i))
    monkeypatch.setattr(rpc, "call", call)
    got = [o["offer_id"] for o in wallet.offers(d)]
    assert got == list(range(5, 205))
    down.append(100)
    with pytest.raises(OSError):
        wallet.offers(d)
