"""SRC-1 product layer: end-to-end sandbox workflow at the service level (sqlite), with
tenant isolation, permissions, four-eyes approval, idempotent monitoring, job resume,
simulated execution, settlement and the audit chain (acceptance P1-P7, S1-S4, S6)."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pytest

import app.lab.data as labdata
from app.platform.audit import verify_chain
from app.platform.context import Principal, reset_principal, set_principal
from app.platform.db import Database
from app.platform.keys import create_tenant, issue_key
from app.platform.schema import migrate
from app.product import service as S
from app.tests.test_intelligence import write_dataset

PEPPER = "test-pepper"

POLICY = {
    "label": "sandbox margin lending (test)", "market": "NGX",
    "contract": {"tenor_days": 91, "annual_rate": 0.25, "interest_treatment": "capitalised",
                 "margin_call_grace_sessions": 2, "liquidation_delay_sessions": 0, "settlement_days": 1},
    "lender_policy": {"listed_equity_ltv": 0.5},
    "monitoring": {"monitoring": "cri", "restore_to": "escalation_clear"},
    "appetite": {"expected_loss_lifetime": 0.002, "p_first_call_5_sessions": 0.05},
    "simulation": {"paths": 400, "surface_paths": 300, "seed": 7},
    "recovery": {"approvals_required": 2, "borrower_cures_calls": False, "borrower_at_maturity": "repay"},
}


@pytest.fixture(scope="module")
def env() -> Iterator[dict]:
    tmp = tempfile.TemporaryDirectory()
    write_dataset(Path(tmp.name) / "lab" / "NGX", market="NGX", n_sym=3, start=date(2024, 1, 2), seed=11)
    from dataclasses import replace

    from app.product import scope as SC
    saved = dict(SC.SCOPE)
    # Synthetic instruments (S0, S1, ...) are not on the qualified list: lift the allow-list and
    # the size ceiling for these workflow tests only (scope rules have their own test).
    SC.SCOPE["NGX"] = replace(SC.SCOPE["NGX"])
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(Path(tmp.name) / "lab")
    labdata._CACHE.clear()
    db = Database(f"sqlite:///{Path(tmp.name) / 'cri.sqlite3'}")
    migrate(db)
    keys = {}
    with db.transaction("*") as conn:
        create_tenant(conn, "sbx", "Sandbox Bank", "sandbox")
        create_tenant(conn, "cli", "Client Bank", "client")
        for name, tenant in (("op", "sbx"), ("ap1", "sbx"), ("ap2", "sbx"), ("cop", "cli")):
            kid, _ = issue_key(conn, tenant, "client", name, PEPPER, "test", person=f"test-person-{name}")
            keys[name] = Principal(tenant_id=tenant, role="client", key_id=kid,
                                   tenant_kind="sandbox" if tenant == "sbx" else "client",
                                   person=f"test-person-{name}")
        # A second key of the same person as ap1 (F45: must not satisfy four-eyes).
        kid, _ = issue_key(conn, "sbx", "client", "ap1-second", PEPPER, "test", person="test-person-ap1")
        keys["ap1b"] = Principal(tenant_id="sbx", role="client", key_id=kid, tenant_kind="sandbox",
                                 person="test-person-ap1")
        rid, _ = issue_key(conn, "sbx", "readonly", "ro", PEPPER, "test")
        keys["ro"] = Principal(tenant_id="sbx", role="readonly", key_id=rid, tenant_kind="sandbox")
        conn.execute("INSERT INTO webhook_endpoints (endpoint_id, tenant_id, url, signing_secret, event_types, active, "
                     "created_at) VALUES ('ep1','sbx','https://receiver.example/hook','s','[\"loan.*\"]',1,'2026-11-29')")
    yield {"db": db, "keys": keys}
    db.close()
    labdata._CACHE.clear()
    SC.SCOPE.clear()
    SC.SCOPE.update(saved)
    if old is None:
        os.environ.pop("CRI_LAB_DATASET_DIR", None)
    else:
        os.environ["CRI_LAB_DATASET_DIR"] = old
    tmp.cleanup()


@contextmanager
def as_(env: dict, who: str) -> Iterator[None]:
    p = env["keys"][who]
    token = set_principal(p)
    try:
        with env["db"].transaction(p.tenant_id):
            yield
    finally:
        reset_principal(token)


def _run_jobs(env: dict) -> list[dict]:
    out = []
    for row in S.pending_jobs(env["db"]):
        out.append(S.run_job(env["db"], row["tenant_id"], row["job_id"], S.principal_for_job(row)))
    return out


def test_policy_validation_rejects_out_of_domain_inputs(env) -> None:
    with as_(env, "op"):
        bad = [{**POLICY, "monitoring": {"monitoring": "cri", "restore_to": 0.5}},
               {**POLICY, "monitoring": {"monitoring": "cri", "legacy_v031_scheduler": True}},
               {**POLICY, "monitoring": {"monitoring": "conventional"}},
               {**POLICY, "contract": {**POLICY["contract"], "tenor_days": 4000}},
               {**POLICY, "contract": {**POLICY["contract"], "tenor_days": "91"}},
               {**POLICY, "contract": {**POLICY["contract"], "fee_financed": "false"}},
               {**POLICY, "simulation": {"paths": 400.5}},
               {**POLICY, "recovery": {"approvals_required": 1}},
               {**POLICY, "unknown": 1}]
        for b in bad:
            with pytest.raises(S.ProductError):
                S.validate_policy(b)
        assert S.validate_policy(POLICY)["schema"] == S.POLICY_SCHEMA


def test_permissions_and_isolation(env) -> None:
    with as_(env, "op"):
        S.create_policy("pol-iso", POLICY)
        with pytest.raises(S.Forbidden):
            S.approve_policy("pol-iso", 1, "operator cannot approve policies")
    with as_(env, "ro"), pytest.raises(S.Forbidden):
        S.create_portfolio("pf-ro", "b", "NGX", [{"symbol": "S0", "quantity": 10}])
    with as_(env, "cop"):
        assert S.list_policies() == []                         # another tenant's policies are invisible
        with pytest.raises(S.Forbidden):
            S.set_clock("NGX", date(2025, 9, 1))               # client tenants have no simulated clock
        assert S.clock("NGX") == S.calendar("NGX")[-1]


def test_end_to_end_sandbox_workflow(env) -> None:
    db = env["db"]
    with as_(env, "op"):
        S.create_policy("margin", POLICY)
    with as_(env, "op"), pytest.raises(S.Forbidden):
        S.approve_policy("margin", 1, "author is not an approver")
    with as_(env, "ap1"), pytest.raises(S.Forbidden):
        S.approve_policy("margin", 1, "no approver role yet")
    with db.transaction("*"):
        token = set_principal(Principal("tiva", "admin", "admin", "internal"))
        try:
            S.grant_role("sbx", env["keys"]["ap1"].key_id, "approver", "admin:test")
            S.grant_role("sbx", env["keys"]["ap2"].key_id, "approver", "admin:test")
            S.grant_role("sbx", env["keys"]["ap1b"].key_id, "approver", "admin:test")
        finally:
            reset_principal(token)
    with as_(env, "ap1"):
        S.approve_policy("margin", 1, "approved for sandbox testing")
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 2, 2))
        pf = S.create_portfolio("pf-1", "borrower-1", "NGX", [{"symbol": "S0", "quantity": 400_000.0}])
        assert pf["valuation"]["securities_value"] > 0
        out = S.propose_loan("loan-1", "pf-1", "margin", 0.2 * pf["valuation"]["securities_value"])
        assert out["state"] == "evaluating" and out["job"]["status"] == "queued"
        with pytest.raises(S.Conflict):
            S.propose_loan("loan-2", "pf-1", "margin", None)   # collateral pledged once
    res = _run_jobs(env)
    assert [r["status"] for r in res] == ["succeeded"], res
    assert S.run_job(db, "sbx", res[0]["job_id"], Principal("sbx", "system", "w", "sandbox"))["skipped"]
    with as_(env, "op"):
        loan = S.loan_view("loan-1")
        a = loan["assessment"]
        assert loan["state"] == "evaluated", a
        assert a["decision_status"].startswith("CONFIRMED")
        assert 0 < a["recommended_amount"] <= a["institutional_ceiling"] + 1e-6
        assert a["explanation"] and a["binding_constraint"]
        with pytest.raises(S.ProductError):
            S.book_loan("loan-1", a["recommended_amount"] * 1.5, "above the recommendation")
        S.book_loan("loan-1", a["recommended_amount"], "simulated drawdown for the sandbox demo")
        assert S.loan_view("loan-1")["state"] == "active"
    with as_(env, "cop"), pytest.raises(S.NotFound):
        S.loan_view("loan-1")                              # tenant isolation
    # A performing session: monitoring is idempotent per date.
    with as_(env, "op"):
        S.advance_clock("NGX", 1)
        m1 = S.monitor_loan("loan-1")
        assert m1["status"] == "MONITORED" and m1["stage"] is not None
        assert S.monitor_loan("loan-1")["skipped"]
        # Adverse market move (sandbox overlay): the CRI decision escalates.
        nxt = S.session_after("NGX", S.clock("NGX"), 1)
        S.create_overlay("NGX", "S0", nxt, 0.6, "simulated 40% price fall for the recovery demo")
        S.advance_clock("NGX", 1)
        m2 = S.monitor_loan("loan-1")
        assert m2["simulated_prices"] and m2["stage"] >= 3, m2
        recs = {r["kind"]: r for r in S.list_recommendations("open")}
        assert recs, m2
    # Formal call (one approval) or urgent recovery (four-eyes).
    with as_(env, "op"):
        recs = {r["kind"]: r for r in S.list_recommendations("open")}
        if "issue_formal_call" in recs:
            S.decide(recs["issue_formal_call"]["rec_id"], True, "issue the formal call to the borrower")
            for _ in range(3):
                S.advance_clock("NGX", 1)
                S.monitor_loan("loan-1")
        recs = {r["kind"]: r for r in S.list_recommendations("open")}
        rk = next(k for k in S.RECOVERY_KINDS if k in recs)
        rid = recs[rk]["rec_id"]
        with pytest.raises(S.Forbidden):
            S.decide(rid, True, "operators cannot approve recovery orders")
    assert all(r["status"] == "succeeded" for r in _run_jobs(env))     # the recovery plan
    with as_(env, "ap1"):
        r1 = S.decide(rid, True, "first approval of the recovery order")
        assert r1["status"] == "open" and r1["approvals"] == 1
        with pytest.raises(S.Conflict):
            S.decide(rid, True, "the same approver cannot approve twice")
    with as_(env, "ap1b"), pytest.raises(S.Conflict, match="person"):
        S.decide(rid, True, "same person with a second key (F45)")
    with as_(env, "ap2"):
        assert S.decide(rid, True, "second approval: four-eyes satisfied")["status"] == "approved"
    with as_(env, "op"):
        assert S.loan_view("loan-1")["state"] == "in_recovery"
        for _ in range(8):
            S.advance_clock("NGX", 1)
            S.monitor_loan("loan-1")
            if S.loan_view("loan-1")["state"] != "in_recovery":
                break
        v = S.loan_view("loan-1")
        led = S.ledger("loan-1")
        kinds = {e["kind"] for e in led}
        assert {"disbursement", "interest", "sale", "settlement"} <= kinds, kinds
        assert all(e["simulated"] for e in led)
        sales = [e for e in led if e["kind"] == "sale"]
        assert sales and all("bid" in (e["ref"] or "") for e in sales)   # proceeds at the bid, not the close
        assert all(e["settled"] for e in sales if e["settles_on"] <= S.clock("NGX").isoformat())
        assert v["state"] in ("active", "closed")
        ev = {e["type"] for e in S.list_events("loan-1")}
        assert {"loan.evaluated", "loan.booked", "loan.stage_changed", "loan.recommendation",
                "loan.recovery_order_approved"} <= ev, ev
    with db.transaction("*") as conn:
        # P7: every product event is queued for the subscribed endpoint, signed at delivery.
        n_ev = conn.fetchone("SELECT COUNT(*) AS n FROM product_events WHERE tenant_id='sbx'")["n"]
        n_del = conn.fetchone("SELECT COUNT(*) AS n FROM webhook_deliveries WHERE tenant_id='sbx' AND "
                              "endpoint_id='ep1'")["n"]
        assert n_ev > 0 and n_del == n_ev
        token = set_principal(Principal("sbx", "system", "w", "sandbox"))
        try:
            assert verify_chain("sbx")["valid"]
        finally:
            reset_principal(token)


def test_kill_switch_stops_recurring_monitoring(env) -> None:
    from app.platform import controls as ctl
    from app.platform.settings import PlatformSettings
    with env["db"].transaction("*"):
        token = set_principal(Principal("tiva", "admin", "admin", "internal"))
        try:
            ctl.set_control(PlatformSettings(), "rc2_advisory_monitoring", False, "kill switch test for SRC-1",
                            "admin:test")
        finally:
            reset_principal(token)
    with as_(env, "op"):
        assert S.monitor_all()["skipped"]
    with env["db"].transaction("*"):
        token = set_principal(Principal("tiva", "admin", "admin", "internal"))
        try:
            ctl.set_control(PlatformSettings(), "rc2_advisory_monitoring", True, "kill switch test restore",
                            "admin:test")
        finally:
            reset_principal(token)


def test_portfolio_eligibility_update_and_overlay_isolation(env) -> None:
    with as_(env, "op"):
        pf = S.create_portfolio("pf-upd", "b2", "NGX", [{"symbol": "S1", "quantity": 1000.0}])
        assert pf["eligibility"] and "eligible" in pf["eligibility"][0]
        up = S.update_portfolio("pf-upd", [{"symbol": "S1", "quantity": 2000.0}, {"symbol": "S2", "quantity": 10.0}],
                                5.0)
        assert {h["symbol"] for h in up["holdings"]} == {"S1", "S2"} and up["cash"] == 5.0
    with as_(env, "cop"):
        # S7: overlays exist only for sandbox tenants; a client tenant cannot create one and
        # never sees another tenant's.
        with pytest.raises(S.Forbidden):
            S.create_overlay("NGX", "S1", date(2026, 3, 2), 0.5, "client tenants cannot shock prices")
        assert S.list_overlays() == [] and S.overlays("NGX") == {}


def test_overlays_apply_from_their_own_dates() -> None:
    rows = [{"date": date(2026, 1, d), "close": 10.0, "adj_close": 10.0} for d in (1, 5, 10, 12)]
    out = labdata.apply_overlay(rows, [(date(2026, 1, 5), 0.8), (date(2026, 1, 10), 0.5)])
    assert [r["close"] for r in out] == [10.0, 8.0, 4.0, 4.0]
    assert rows[1]["close"] == 10.0                            # the source rows are never modified


def test_borrower_label_is_a_string_field() -> None:
    from app.rc2.v3 import schema as SCH
    assert SCH.borrower({"label": "no cures (unvalidated)", "p_cure_full": 0.0}).label == "no cures (unvalidated)"
    with pytest.raises(SCH.InputError):
        SCH.borrower({"p_cure_full": "high"})


def test_full_recovery_plan_keeps_selective_sizing(env) -> None:
    from app.product import compute
    with as_(env, "op"):
        pol = S.validate_policy(POLICY)
        q = 400_000.0
        val = compute.values("NGX", [{"symbol": "S0", "quantity": q}], date(2026, 2, 2), None)["S0"]
        plan = compute.recovery_plan({"policy": pol, "market": "NGX", "holdings": [{"symbol": "S0", "quantity": q}],
                                      "cash": 0.0, "as_of": "2026-02-02", "debt": 0.2 * val, "remaining_days": 1,
                                      "pending_proceeds": 0.0, "kind": "full"})
        assert plan["order_needed"], plan
        sold = plan["order_quantity"]["S0"]
        assert 0 < sold < 0.5 * q                              # repays the obligation, does not sell everything
        assert plan["order_mode"] == "repay in full"
        assert plan["execution_parameters"]["S0"]["spread"] >= 0


def test_scope_has_no_whitelist_and_names_each_restriction() -> None:
    """Directive section 4.1: no instrument whitelist, permitted combinations or size ceiling;
    DANGCEM, MSFT, QQQ and TSLA are assessed by the same framework. Only legal, contractual
    and institution-configured restrictions remain, each named by kind."""
    from app.product import scope as SC
    for mk, syms in (("NGX", ["DANGCEM", "GTCO", "SEPLAT"]), ("US", ["MSFT", "QQQ", "TSLA", "AAPL"])):
        for s_ in syms:
            assert SC.check(mk, [{"symbol": s_}], {s_: 5e9}, {"tenor_days": 182}) == []
    assert SC.check("US", [{"symbol": "AAPL"}, {"symbol": "JPM"}, {"symbol": "MSFT"}],
                    {"AAPL": 1e6, "JPM": 1e6, "MSFT": 1e6}, None) == []
    assert SC.check("NGX", [{"symbol": "GTCO"}, {"symbol": "MTNN"}, {"symbol": "DANGCEM"}],
                    {"GTCO": 1e6, "MTNN": 1e6, "DANGCEM": 1e9}, None) == []
    assert any(r.startswith("legal/validation restriction") and "cross-currency" in r
               for r in SC.check("US", [{"symbol": "AAPL"}], {"AAPL": 1e6}, {"tenor_days": 91, "currency": "NGN"}))
    assert any(r.startswith("legal/data restriction") for r in SC.check("LSE", [], None, None))
    assert any(r.startswith("contract structure") for r in SC.check("US", [], None, {"amortisation": "linear"}))
    # Institution-configured restrictions are the institution's, reported as such.
    restr = SC.institutional_restrictions({"institutional_restrictions": SC.validate_restrictions(
        {"excluded_instruments": {"seplat": "board decision 2026-11"}, "max_collateral_value": 1e9})})
    got = SC.check("NGX", [{"symbol": "SEPLAT"}], {"SEPLAT": 2e9}, None, restrictions=restr)
    assert len(got) == 2 and all(r.startswith("institutional restriction") for r in got)
    with pytest.raises(ValueError):
        SC.validate_restrictions({"excluded_instruments": {"X": ""}})
    d = SC.describe()
    assert d["instrument_whitelist"] is None and d["size_ceiling"] is None
    assert set(d["assessment_outcomes"]) == {"CAPACITY_SUPPORTED", "NO_SUPPORTABLE_CAPACITY", "INSUFFICIENT_EVIDENCE",
                                             "NUMERICAL_UNCERTAINTY", "LEGAL_OR_INSTITUTIONAL_RESTRICTION"}


def test_stale_leg_cannot_pass_eligibility_through_an_earlier_common_date(env) -> None:
    # #69: when one leg stops trading, build_position values at the last COMMON session, but
    # freshness must be measured at the requested decision date.
    from app.rc2.eligibility import check_instrument
    ds = labdata.dataset("NGX")
    saved = ds["bars"]["S1"]
    try:
        ds["bars"]["S1"] = saved[:-10]                                   # S1 stale for 10 sessions
        want = ds["bars"]["S0"][-1]["date"]
        pos = labdata.build_position("NGX", [{"symbol": "S0", "quantity": 10.0}, {"symbol": "S1", "quantity": 10.0}],
                                     want)
        assert pos.decision_date == want
        assert pos.data_notes["valuation_date"] < want.isoformat()
        stale = next(h for h in pos.holdings if h.asset_id == "S1")
        from app.candidate.engine import data_key
        e = check_instrument("S1", "NGX", pos.bars[data_key(stale)], pos.decision_date, stale.currency, pos.currency)
        assert not e.eligible
    finally:
        ds["bars"]["S1"] = saved


def test_superseded_worker_and_stale_state_cannot_publish_f43_f44(env) -> None:
    """F44: a worker whose lease expired and was superseded by a newer claim publishes
    nothing. F43: a result computed against an earlier financial state is not applied; the
    evaluation is queued again on the current state."""
    db = env["db"]
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 2, 2))
        S.create_portfolio("pf-fence", "borrower-fence", "NGX", [{"symbol": "S2", "quantity": 100_000.0}])
        out = S.propose_loan("loan-fence", "pf-fence", "margin", None)
        jid = out["job"]["job_id"]
        job = S.get_job(jid)
        assert job["request"]["state_fingerprint"] == S.state_fingerprint("loan-fence")
    from app.platform.db import current_connection
    with as_(env, "op"):
        conn = current_connection()
        # Worker A claimed (attempt 1); its lease expired and worker B claimed (attempt 2).
        conn.execute("UPDATE product_jobs SET status='running', attempts=2 WHERE tenant_id='sbx' AND job_id=%s", (jid,))
        fake = {"outcome": "EVALUATED", "decision_status": "CONFIRMED", "recommended_amount": 1.0}
        assert S.complete_job(job, fake, None, fence=1) == "superseded_worker"
        assert S.get_job(jid)["status"] == "running"                       # nothing published by A
        assert S._loan("loan-fence")["state"] == "evaluating"
        # Worker B holds the claim, but the pledged portfolio changed after the request was queued.
        S._set_holdings("pf-fence", [{"symbol": "S2", "quantity": 90_000.0}], 0.0)   # e.g. a simulated execution
        assert S.complete_job(job, fake, None, fence=2) == "superseded_state"
        assert S.get_job(jid)["status"] == "superseded"
        loan = S._loan("loan-fence")
        assert loan["evaluation_job_id"] != jid and loan["state"] == "evaluating"   # re-queued on current state
    del db


def test_repayment_with_unsettled_proceeds_reconciles_before_closing_f24(env) -> None:
    """F24: debt 100, a sale of 30 pending settlement, the borrower repays in full. The loan
    is not closed: it waits in ``settling``; the proceeds settle later and go to the borrower,
    and only then is the loan closed."""
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 3, 2))
        S.create_portfolio("pf-f24", "borrower-f24", "NGX", [{"symbol": "S1", "quantity": 200_000.0}])
        S.propose_loan("loan-f24", "pf-f24", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        a = S.loan_view("loan-f24")["assessment"]
        assert a["decision_status"].startswith("CONFIRMED"), a
        S.book_loan("loan-f24", a["recommended_amount"], "simulated drawdown for the settlement test")
        as_of = S.clock("NGX")
        S._ledger("loan-f24", "sale", 30.0, as_of, instrument="S1", quantity=1.0, price=30.0,
                  settles_on=S.session_after("NGX", as_of, 2), ref="test: sale pending settlement")
        d = S.debt(S._loan("loan-f24"))
        S.borrower_payment("loan-f24", d, "borrower repays the whole obligation")
        v = S.loan_view("loan-f24")
        assert v["state"] == "settling"
        for _ in range(4):
            S.advance_clock("NGX", 1)
            S.monitor_loan("loan-f24")
            if S.loan_view("loan-f24")["state"] == "closed":
                break
        assert S.loan_view("loan-f24")["state"] == "closed"
        led = S.ledger("loan-f24")
        assert any(e["kind"] == "collateral_release" and abs(e["amount"] - 30.0) < 1e-6 for e in led), led


def test_transaction_control_on_the_successor_f17_f27(env) -> None:
    """F17: an amount below the approved one is not presumed safe; it is booked only after
    the exact amount has been assessed. F27: transactions are assessed by the successor on
    the resulting financial state before they can be executed."""
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 3, 9))
        S.create_portfolio("pf-tx", "borrower-tx", "NGX", [{"symbol": "S0", "quantity": 300_000.0}])
        S.propose_loan("loan-tx", "pf-tx", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        rec = S.loan_view("loan-tx")["recommended_amount"]
        assert rec > 0
        with pytest.raises(S.Conflict, match="exact amount"):
            S.book_loan("loan-tx", round(0.5 * rec, 2), "an unverified smaller amount")
        tx = S.propose_transaction("loan-tx", "initial_drawdown", {"amount": round(0.5 * rec, 2)},
                                   "verify the smaller drawdown first")
    _run_jobs(env)
    with as_(env, "op"):
        t = next(x for x in S.loan_view("loan-tx")["transactions"] if x["tx_id"] == tx["tx_id"])
        assert t["status"] in ("authorized", "declined") and "reason" in t["assessment"], t
        if t["status"] == "authorized":
            S.execute_transaction("loan-tx", tx["tx_id"], "execute the verified drawdown")
            assert S.loan_view("loan-tx")["state"] == "active"
            rel = S.propose_transaction("loan-tx", "release", {}, "release requested while debt is outstanding")
    if t["status"] == "authorized":
        _run_jobs(env)
        with as_(env, "op"):
            r = next(x for x in S.loan_view("loan-tx")["transactions"] if x["tx_id"] == rel["tx_id"])
            assert r["status"] == "declined" and not r["assessment"]["authorized"]
            with pytest.raises(S.Conflict):
                S.execute_transaction("loan-tx", rel["tx_id"], "cannot execute a declined release")


def test_book_risk_is_computed_on_the_successor_f30(env) -> None:
    with as_(env, "op"):
        r = S.book_risk("NGX", paths=200)
        if r.get("loans"):
            assert r["expected_loss"] >= r["expected_loss_standalone"] - 1e-6
            assert r["concentration"]["by_economic_borrower"]
            assert "shared_liquidity_expected_loss" in r


def test_double_pledging_is_refused_atomically_f28(env) -> None:
    """F28: two portfolios of one borrower (one custody account) cannot pledge the same
    shares to two loans; the simulated custodian is labelled as such."""
    with as_(env, "op"):
        S.create_portfolio("pf-dp1", "borrower-dp", "NGX", [{"symbol": "S2", "quantity": 1000.0}])
        S.create_portfolio("pf-dp2", "borrower-dp", "NGX", [{"symbol": "S2", "quantity": 1000.0}])
        S.propose_loan("loan-dp1", "pf-dp1", "margin", None)
        with pytest.raises(S.Conflict, match="unencumbered"):
            S.propose_loan("loan-dp2", "pf-dp2", "margin", None)
        liens = S.loan_view("loan-dp1")["liens"]
        assert liens and liens[0]["status"] == "reserved" and "simulated" in liens[0]["adapter"]


def test_open_order_is_replanned_on_the_residual_f23(env) -> None:
    """F23: an open recovery order is re-planned: quantity no longer needed is cancelled at
    once; a larger requirement becomes a new four-eyes recommendation (with latency)."""
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 3, 16))
        S.create_portfolio("pf-rp", "borrower-rp", "NGX", [{"symbol": "S0", "quantity": 200_000.0},
                                                           {"symbol": "S1", "quantity": 100_000.0}])
        S.propose_loan("loan-rp", "pf-rp", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        rec = S.loan_view("loan-rp")["recommended_amount"]
        S.book_loan("loan-rp", rec, "simulated drawdown for the re-planning test")
        loan = S._loan("loan-rp", lock=True)
        loan["body"]["order"] = {"rec_id": "rec_test", "remaining": {"S0": 5000.0, "S1": 1000.0}, "params": {},
                                 "placed_on": "2026-03-16", "first_executable_on": "2026-03-17", "kind": "restore",
                                 "sessions_without_fill": 0}
        S._save(loan)
        loan = S._loan("loan-rp", lock=True)
        plan = {"order_needed": True, "order_quantity": {"S0": 3000.0, "S1": 4000.0}, "order_mode": "restore",
                "execution_parameters": {}, "kind": "restore"}
        S._apply_replan(loan, {"as_of": "2026-03-16", "replan_for": "rec_test"}, plan, None)
        v = S.loan_view("loan-rp")
        assert v["order"]["remaining"]["S0"] == 3000.0 and v["order"]["remaining"]["S1"] == 1000.0
        assert any(e["kind"] == "order_cancelled" for e in S.ledger("loan-rp"))
        top = [r for r in v["recommendations"] if r["kind"] == "recovery_top_up"]
        assert top and top[0]["approvals_required"] >= 2 and top[0]["status"] == "open"
