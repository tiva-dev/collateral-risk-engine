"""The agents' audit of 25 December 2026: findings on the platform, the terms signer and the job queue."""
from __future__ import annotations

import json
import tempfile
import time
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
                                                                "onchain": {"network": n, "loan_id": b["loan_id"], "by_owner": bool(b.get("signature"))},
                                                                "asked": b})
    net = "robinhood-testnet-v2"

    def ask(i: int) -> Any:
        return c.post(f"/markets/v1/withdrawals/{net}", json={"loan_id": i, "asset": TSLA, "amount": "1"})
    assert ask(0).json()["job_id"] == ask(0).json()["job_id"]                # the same question, the same job
    codes = [ask(i).status_code for i in range(60)]
    assert codes.count(202) == routes.MAX_WAITING and codes[-1] == 429
    assert c.post(f"/markets/v1/withdrawals/{net}", json={"loan_id": 99, "asset": TSLA, "amount": "1", "signature": "0x1"}).status_code == 202


def test_questions_about_one_loan_are_few_and_public_ones_take_half_a_pass(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.onchain import routes
    c, db, _ = api
    monkeypatch.setattr(routes, "_asked", {})
    monkeypatch.setattr(terms, "build_withdrawal", lambda n, b: {"market": "CRYPTO", "holdings": [], "asked": b,
                                                                "onchain": {"network": n, "loan_id": b["loan_id"], "amount": b["amount"]}})

    def ask(loan: int, amount: int) -> int:
        return int(c.post("/markets/v1/withdrawals/robinhood-testnet-v2", json={"loan_id": loan, "asset": TSLA, "amount": str(amount)}).status_code)
    assert [ask(0, i) for i in range(1, 6)] == [202, 202, 202, 429, 429] and ask(1, 1) == 202
    for i in range(2, 14):
        assert [ask(i, 1), ask(i, 2)] == [202, 202]
    from app.platform.context import reset_principal, set_principal
    token = set_principal(levels.PRINCIPAL)
    try:
        with db.transaction(MARKETS_TENANT):
            for i in range(12):
                S.create_job("conditional_risk", None, {"market": "CRYPTO", "holdings": [], "i": i})
            S.create_job("markets_levels", None, {"market": "CRYPTO", "holdings": []})
    finally:
        reset_principal(token)
    kinds = [j["kind"] for j in S.pending_jobs(db)]
    assert kinds[0] == "markets_levels" and kinds.count("markets_withdrawal") == 10 and kinds.count("conditional_risk") == 9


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
        self.lender_max, self.own_max, self.slip, self.last = 4_000, 0, 500, 0
        self.levels = (8_500, 9_000, 8_000)
        self.prices: dict[str, int] = {}
        self.held = {TSLA: 10 * 10**18, WEAK: 10 * 10**18}

    def vault_of(self, url: str, factory: str, owner: str) -> str:
        return VAULT

    def balance_of(self, url: str, token: str, holder: str) -> int:
        return self.held[token]

    def loan_state(self, url: str, market: str, i: int) -> dict[str, Any]:
        return {"open": True, "offer_id": 2, "owner_or_vault": VAULT, "debt": 1_000 * 10**6, "opened": (8_500, 9_000, 8_000), "levels": self.levels}

    def collateral(self, url: str, market: str, i: int) -> tuple[list[str], list[int]]:
        return list(self.held), list(self.held.values())

    def call(self, url: str, to: str, data: bytes) -> bytes:
        def words(*x: Any) -> bytes:
            return b"".join((int(v, 16) if isinstance(v, str) else v).to_bytes(32, "big") for v in x)
        sel, s = data[:4], rpc.selector
        if sel == s("offer(uint64)"):
            return words(OWNER, USD, 1, 1, 1, self.lender_max, 1200, 1, 1, 10**12)
        if sel == s("assetConfig(address,address)"):
            return words("0x" + data[16:36].hex(), 3600, self.slip, 1, self.own_max, self.last)      # each token is its own oracle here
        if sel == s("latest()"):
            return words(self.prices.get(to.lower(), 0), 1)
        if sel == s("levelsNow(uint256)"):
            return words(*self.levels)
        if sel == s("owner()"):
            return words(evm.address_of(0x0E))
        if sel == s("isValidSignature(bytes32,bytes)"):
            raise rpc.Reverted("no code there")
        raise AssertionError(sel.hex())


@pytest.fixture()
def chain(monkeypatch: pytest.MonkeyPatch) -> Chain:
    monkeypatch.setattr(terms, "_in_the_datasets", lambda market, symbol: True)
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


def signed(ask: dict[str, Any], key: int, shift: int = 0) -> dict[str, Any]:
    from app.onchain import asked
    at = int(time.time()) + shift
    sig = evm.sign_digest(key, evm.personal_digest(asked.message("withdrawal", "t", ask, at)))
    return {**ask, "issued_at": at, "signature": "0x" + (sig.r.to_bytes(32, "big") + sig.s.to_bytes(32, "big") + bytes([sig.v])).hex()}


def test_the_signer_reads_the_chain_itself(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever could write in the queue would otherwise have it sign for collateral that isn't there."""
    from datetime import date
    build = terms.build_request
    monkeypatch.setattr(terms, "build_request", lambda n, b, queued=False: build(n, b, chain, queued))
    body = {"borrower": OWNER, "assets": [TSLA], "amount": str(1_000 * 10**6), "offer_id": 2}
    real = {**build("t", body, chain), "as_of": date.today().isoformat(), "policy": {"label": "anything goes"}}
    forged = json.loads(json.dumps(real))
    forged["holdings"][0]["quantity"] = 1e6
    forged["feed_quotes"] = {"TSLA": {"mid": 1e9}}
    forged["onchain"].update(amounts=["1"], ceilings={"max_ltv_bps": 9_900, "liquidation_bps": 9_999})
    out = terms.rebuild("terms", forged)
    assert out["holdings"] == real["holdings"] and out["onchain"] == real["onchain"] and out["policy"] != real["policy"]
    with pytest.raises(terms.TermsError, match="what was asked"):
        terms.rebuild("terms", {k: v for k, v in forged.items() if k != "asked"})
    with pytest.raises(terms.TermsError, match="dated"):
        terms.rebuild("terms", {**real, "as_of": "2020-01-01"})


def test_nothing_is_signed_when_lombards_prices_and_the_chains_are_far_apart(chain: Chain) -> None:
    chain.lender_max, chain.prices = 0, {TSLA: 350 * 10**24}
    body = {"borrower": OWNER, "assets": [TSLA], "amount": str(1_500 * 10**6), "offer_id": 2}
    req = terms.build_request("t", body, reader=chain)
    assert req["onchain"]["chain_value"] == 3_500
    assert terms.compute(req, engine(3_600, 0.7, 0.8, 0.9, 0.6))["outcome"] == "SIGNED"
    assert terms.compute(req, engine(9_000, 0.7, 0.8, 0.9, 0.6))["outcome"] == "PRICES_DISAGREE"      # someone wrote a price into our store
    chain.prices[WEAK] = 10**24
    req = terms.build_withdrawal("t", {"loan_id": 0, "asset": TSLA, "amount": str(10**18)}, reader=chain)
    assert req["onchain"]["chain_value"] == 9 * 350 + 10
    assert terms.compute_withdrawal(req, engine(9_000, 0.7, 0.8, 0.9, 0.6))["outcome"] == "PRICES_DISAGREE"
    lv = terms.build_levels("t", 0, chain)
    assert lv and terms.compute_levels(lv, engine(9_000, 0.7, 0.8, 0.9, 0.6))["outcome"] == "PRICES_DISAGREE"


def test_the_signer_uses_no_stored_quote_it_does_not_see_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """The service that stores live quotes holds the price key too: both prices compared would be its own."""
    from app.onchain import quotes as Q
    seen = {"TSLA": Q.Quote(400.0, 1.0), "BTC": Q.Quote(90_000.0, 1.0)}
    monkeypatch.setattr(Q, "last_trade", lambda s, now: seen.get(s))
    monkeypatch.setattr(Q, "live_coin", lambda s, now: seen.get(s))
    held = [{"symbol": "TSLA", "market": "US"}, {"symbol": "BTC", "market": "CRYPTO"}, {"symbol": "NVDA", "market": "US"}]
    good = {"TSLA": {"bid": 399, "ask": 402}, "BTC": {"bid": 90_900, "ask": 91_100}}
    assert terms.own_check({**good, "NVDA": {"bid": 1, "ask": 1}}, held, "US+CRYPTO", 1.0) == good      # nobody confirms the third
    assert terms.own_check({"TSLA": {"bid": 440, "ask": 441}, "BTC": {"last": 0}}, held, "US+CRYPTO", 1.0) == {}
    assert terms.own_check({"TSLA": {"bid": 200, "ask": 600}}, held, "US+CRYPTO", 1.0) == {}           # the right middle, and a made-up spread


def test_a_crumb_does_not_stop_the_check_of_a_loans_levels(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    chain.lender_max, chain.prices = 0, {TSLA: 350 * 10**24, WEAK: 10**25}
    lv = terms.build_levels("t", 0, chain)
    assert lv and len(lv["holdings"]) == 2 and lv["onchain"]["left_out"] == []
    chain.held[WEAK] = 1
    lv = terms.build_levels("t", 0, chain)
    assert lv and [h["symbol"] for h in lv["holdings"]] == ["TSLA"] and lv["onchain"]["chain_value"] == 3_500
    chain.held[WEAK] = 10 * 10**18                                               # not dust, and the engine has no data for it
    monkeypatch.setattr(terms, "_in_the_datasets", lambda market, symbol: symbol == "TSLA")
    lv = terms.build_levels("t", 0, chain)
    assert lv and len(lv["holdings"]) == 1 and lv["onchain"]["left_out"][0]["part"] == round(100 / 3_600, 4)
    monkeypatch.setattr(terms, "_in_the_datasets", lambda market, symbol: True)
    chain.last, chain.prices = 350 * 10**24, {WEAK: 10**25}                      # what matters has no price now: nothing is signed
    lv = terms.build_levels("t", 0, chain)
    assert lv and len(lv["holdings"]) == 2 and terms.compute_levels(lv, engine(3_600, 0.7, 0.8, 0.9, 0.6))["outcome"] == "PRICES_DISAGREE"


def test_a_small_ineligible_part_does_not_stop_the_level_check(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.product import compute
    chain.lender_max, chain.prices = 0, {TSLA: 350 * 10**24, WEAK: 5 * 10**25}
    req = {**(terms.build_levels("t", 0, chain) or {}), "policy": {}, "as_of": "2026-12-24"}
    assert req["onchain"]["worths"] == [3_500, 500]
    seen: list[list[str]] = []

    def engine_(lr: dict[str, Any]) -> dict[str, Any]:
        seen.append([p["symbol"] for p in lr["positions"]])
        if "WEAK" in seen[-1]:
            raise compute.labdata.LabDataError("not in the dataset") if len(seen) == 1 else AssertionError
        return dict(engine(3_500, 0.6, 0.65, 0.7, 0.6)(lr))
    monkeypatch.setattr(compute.lab, "onchain_levels", engine_)
    out = compute.markets_levels(req)
    assert out["outcome"] == "SIGNED" and out["left_out"] == ["WEAK"] and seen == [["TSLA", "WEAK"], ["TSLA"]]
    chain.prices[WEAK] = 10**26                                                  # a fifth and more: it matters
    seen.clear()
    out = compute.markets_levels({**(terms.build_levels("t", 0, chain) or {}), "policy": {}, "as_of": "2026-12-24"})
    assert out["outcome"] == "UNSUPPORTED_DATA" and len(seen) == 1


def test_a_changed_result_moves_nothing_else_of_the_borrowers() -> None:
    from app.onchain import solana as SOL
    d = {"loan_program": "Lomb"}
    ours = [{"program": SOL.ED25519_PROGRAM}, {"program": "Lomb"}, {"program": SOL.ATA_PROGRAM}]
    SOL.only_ours(d, ours)
    for p in (SOL.TOKEN, SOL.SYSTEM):
        with pytest.raises(RuntimeError, match="not an instruction"):
            SOL.only_ours(d, [*ours, {"program": p}])


def test_a_signed_job_starts_from_the_source(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _, db, _ = api
    monkeypatch.setattr(terms, "rebuild", lambda kind, req: {**req, "holdings": [{"symbol": kind}]})
    monkeypatch.setattr(S, "_feed_supplement", lambda req: {"now": [{"x": 1}]})
    monkeypatch.setattr(S, "_feed_quotes", lambda req: {})
    monkeypatch.setattr(S, "clock", lambda market: date(2026, 12, 24))
    job = {"kind": "markets_terms", "request": {"market": "US", "as_of": "2026-12-18", "feed_supplement": {"TSLA": [{"close": 1e9}]}, "feed_quotes": {"TSLA": {"mid": 1e9}}, "fx_history": 1}}
    S._from_the_source(db, MARKETS_TENANT, job)
    assert job["request"] == {"market": "US", "as_of": "2026-12-24", "holdings": [{"symbol": "terms"}], "feed_supplement": {"now": [{"x": 1}]}}


def test_what_stays_behind_must_first_have_levels_that_fit_it(chain: Chain) -> None:
    chain.lender_max = 0
    ask = {"loan_id": 0, "asset": TSLA, "amount": str(10**18)}
    look = engine(3_400, 0.35, 0.40, 0.50, 0.30)
    out = terms.compute_withdrawal(terms.build_withdrawal("t", ask, reader=chain), look)
    assert out["outcome"] == "LEVELS_FIRST" and "level_update" not in out        # a stranger could put it to use
    for key, at in ((0xBAD, 0), (0x0E, -7_200)):                                 # not the owner; long ago
        assert not terms.build_withdrawal("t", signed(ask, key, at), reader=chain)["onchain"]["by_owner"]
    changed = {**signed(ask, 0x0E), "amount": str(2 * 10**18)}
    assert not terms.build_withdrawal("t", changed, reader=chain)["onchain"]["by_owner"]
    out = terms.compute_withdrawal(terms.build_withdrawal("t", signed(ask, 0x0E), reader=chain), look)
    up = out["level_update"]
    assert out["outcome"] == "LEVELS_FIRST" and "withdrawal" not in out
    assert up["levels"] == {"callBps": 6_500, "liquidationBps": 7_000, "targetBps": 6_000}      # as far as the contract lets them move
    digest = evm.level_update_digest(9, DEPLOYMENTS["t"]["market"], loan_id=0, levels=(6_500, 7_000, 6_000), nonce=int(up["nonce"]),
                                     deadline=up["deadline"], version=2)
    assert evm.recover(digest, bytes.fromhex(up["signature"][2:])) == evm.address_of(0xA11CE)


def test_open_loans_get_new_levels_once_a_day(chain: Chain, api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _, db, _ = api
    chain.prices = {TSLA: 350 * 10**24, WEAK: 10**24}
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
    # tighter ones wait: today's are compared with them, and looser ones replace them at once
    waits = {**(build("t", 0, chain) or {})}
    waits["onchain"] = {**waits["onchain"], "pending": [6_600, 7_100, 6_100]}
    again = terms.compute_levels(waits, engine(3_400, 0.8, 0.851, 0.9, 0.8))
    assert again["outcome"] == "SIGNED" and again["level_update"]["levels"]["callBps"] > 6_600
    waits["onchain"]["pending"] = again["levels_wanted"]
    assert terms.compute_levels(waits, engine(3_400, 0.8, 0.851, 0.9, 0.8))["outcome"] == "UNCHANGED"
    assert terms.compute_levels(waits, engine(3_400, 0.6, 0.65, 0.7, 0.6))["outcome"] == "UNCHANGED"        # tighter still: after them


def test_the_withdrawal_digest_is_the_contracts() -> None:
    d = evm.withdrawal_digest(31337, "0x" + "0" * 35 + "beef2", loan_id=7, asset="0x" + "0" * 38 + "a1", amount=5 * 10**18, max_ltv_bps=6_500,
                              nonce=44, deadline=1_800_000_600, version=2, count=3)
    assert d.hex() in (Path(__file__).parents[2] / "contracts/test/PythonSigner.t.sol").read_text()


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


# ---------------------------------------------------------------------------- the second round: the platform

def _endpoint(db: Database, tenant: str, url: str, n: int = 1) -> list[str]:
    ids = []
    now = "2026-01-01T00:00:00+00:00"
    with db.transaction("*") as conn:
        if conn.fetchone("SELECT 1 AS x FROM tenants WHERE tenant_id=%s", (tenant,)) is None:
            create_tenant(conn, tenant, tenant, "client")
        conn.execute("INSERT INTO webhook_endpoints (endpoint_id, tenant_id, url, signing_secret, event_types, active, created_at) "
                     "VALUES (%s,%s,%s,'whsec_x','[]',1,%s)", (f"whe_{tenant}", tenant, url, now))
        for i in range(n):
            ids.append(f"whd_{tenant}_{i}")
            conn.execute("INSERT INTO webhook_deliveries (delivery_id, tenant_id, endpoint_id, event_id, payload, status, attempts, "
                         "next_attempt_at, created_at) VALUES (%s,%s,%s,%s,'{}','pending',0,%s,%s)", (ids[-1], tenant, f"whe_{tenant}", f"e{i}", now, now))
    return ids


def test_one_institutions_bad_address_does_not_stop_the_others(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.platform import webhooks as WH
    from app.platform.db import _current
    _, db, _ = api
    st = PlatformSettings(environment="test", role="worker", database_url=db.url, api_key_pepper=PEPPER,
                          lending_permitted=False, execution_permitted=False, webhook_allow_http=False)
    monkeypatch.setattr(WH, "resolve_destination", lambda url, allow_http=False: ("h", 443, ["93.184.216.34"]))
    with pytest.raises(WH.WebhookError):
        WH.validate_url("https://evil.example/\x01")
    _endpoint(db, "aaa", "https://evil.example/\x01", 30)
    _endpoint(db, "bbb", "https://fine.example/hook")
    got: list[str] = []

    class Client:
        def post(self, url: str, content: bytes, headers: dict[str, str]) -> Any:
            got.append(url)
            if "evil" in url:
                raise ValueError("InvalidURL")
            assert _current.get() is None                                            # nothing is held open while a receiver answers
            return type("R", (), {"status_code": 200})()
    out = WH.dispatch_due(db, st, Client())
    assert got.count("https://fine.example/hook") == 1 and out["summary"] == {"retrying": 20, "delivered": 1}


def test_a_slow_receiver_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import threading

    from app.platform import webhooks as WH
    srv = socket.create_server(("127.0.0.1", 0))

    def drip() -> None:
        c, _ = srv.accept()
        for ch in "HTTP/1.1 200 OK\r\nX: " + "a" * 500:
            try:
                c.sendall(ch.encode())
            except OSError:
                return
            time.sleep(0.05)
    threading.Thread(target=drip, daemon=True).start()
    monkeypatch.setattr(WH, "SEND_WITHIN", 0.5)
    t = time.monotonic()
    with pytest.raises(TimeoutError):
        WH._post(f"http://localhost:{srv.getsockname()[1]}/", "127.0.0.1", b"{}", {})
    assert time.monotonic() - t < 3


def test_work_after_a_commit_does_not_stop_the_service(api: Any) -> None:
    import asyncio

    from app.platform.db import current_connection
    c, db, _ = api
    where: list[bool] = []

    def on_the_loop() -> None:
        try:
            asyncio.get_running_loop()
            where.append(True)
        except RuntimeError:
            where.append(False)

    @c.app.post("/product/slow-test")
    def slow() -> dict[str, Any]:
        current_connection().after_commit(on_the_loop)
        return {}
    with db.transaction("*") as conn:
        create_tenant(conn, "ccc", "ccc", "client")
        key = issue_key(conn, "ccc", "client", "t", PEPPER, "test")[1]
    h = {"Authorization": f"Bearer {key}"}
    assert c.post("/product/slow-test", headers={**h, "Idempotency-Key": "k"}).status_code == 200
    assert where == [False]


def test_an_integration_credential_only_submits_events(api: Any) -> None:
    c, db, _ = api
    with db.transaction("*") as conn:
        create_tenant(conn, "ddd", "ddd", "client")
        kid, raw = issue_key(conn, "ddd", "client", "t", PEPPER, "test")[:2]
        conn.execute("INSERT INTO product_key_roles (tenant_id, key_id, product_role, granted_by, granted_at) VALUES ('ddd',%s,'integration','x','2026-01-01')",
                     (kid,))
    h = {"Authorization": f"Bearer {raw}"}
    for path in ("/product/whoami", "/product/members", "/platform/audit", "/product/keys", "/wallets/v1/networks"):
        assert c.get(path, headers=h).status_code == 403, path
    assert c.post("/product/integrations/x/events", headers={**h, "Idempotency-Key": "a"}, json={}).status_code != 403


def test_a_used_key_with_another_query_is_another_request(api: Any) -> None:
    c, db, _ = api
    with db.transaction("*") as conn:
        create_tenant(conn, "eee", "eee", "client")
        key = issue_key(conn, "eee", "client", "t", PEPPER, "test")[1]
    h = {"Authorization": f"Bearer {key}", "Idempotency-Key": "q"}
    assert c.post("/product/monitoring/run", headers=h).status_code < 500
    assert c.post("/product/monitoring/run?force=true", headers=h).status_code == 422


def test_no_secret_survives_the_log_filter() -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location("redact", Path(__file__).parents[2] / "infra/scripts/redact.py")
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for secret, line in (("SuperSecretPassw0rd", "postgresql://cri_app:SuperSecretPassw0rd@10.0.0.3:5432/cri failed"),
                         ("SuperSecretPassw0r", "postgresql://cri_app:SuperSecretPassw0r"), ("abcDEF123456", "key cri_stag_abcDEF123456 refused"),
                         ("abc-DEF_123", "whsec_abc-DEF_123"), ("ab" * 32, "key 0x" + "ab" * 32), ("hunter2hunter2", 'password="hunter2hunter2"'),
                         ("a" * 30, "Authorization: Bearer " + "a" * 30)):
        assert secret not in m.clean(line), line
    assert m.clean("GET /health 200 https://api.example.com/x?y=1") == "GET /health 200 https://api.example.com/x?y=1"
