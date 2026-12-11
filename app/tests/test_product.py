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
               {**POLICY, "recovery": {"approvals_required": 4}},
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


def test_trades_transfers_refinancing_and_resizing_are_assessed_f27(env) -> None:
    """F27: purchases and sales inside the pledged account, transfers, refinancing and
    resizing are successor assessments on the resulting state; execution follows the
    custody position and the contract history is kept."""
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 3, 9))
        S.create_portfolio("pf-tk", "borrower-tk", "NGX", [{"symbol": "S0", "quantity": 300_000.0}], 0.0)
        S.create_portfolio("pf-tk2", "borrower-tk2", "NGX", [{"symbol": "S1", "quantity": 1000.0}], 0.0)
        S.propose_loan("loan-tk", "pf-tk", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        rec = S.loan_view("loan-tk")["recommended_amount"]
        S.book_loan("loan-tk", rec, "simulated drawdown for the transaction kinds test")
        with pytest.raises(S.ProductError, match="cash"):
            S.propose_transaction("loan-tk", "portfolio_trade", {"buy": [{"symbol": "S1", "quantity": 1e9}]},
                                  "purchase larger than the account cash")
        with pytest.raises(S.ProductError, match="tenor_days"):
            S.propose_transaction("loan-tk", "refinancing", {"tenor_days": "90"}, "string tenor is not a number")
        txs = {
            "sell": S.propose_transaction("loan-tk", "portfolio_trade", {"sell": [{"symbol": "S0", "quantity": 1000.0}]},
                                          "sell part of the pledged shares inside the account"),
            "move": S.propose_transaction("loan-tk", "transfer", {"remove": [{"symbol": "S0", "quantity": 500.0}],
                                                                   "to_portfolio_id": "pf-tk2"},
                                          "transfer shares to another account"),
            "refi": S.propose_transaction("loan-tk", "refinancing", {"tenor_days": 120},
                                          "roll the outstanding obligation onto 120 days"),
            "size": S.propose_transaction("loan-tk", "resizing", {"limit": round(1.05 * rec, 2)},
                                          "raise the facility limit by five percent"),
        }
        assert txs["sell"]["holdings_after"][0]["quantity"] == pytest.approx(299_000.0)
    _run_jobs(env)
    with as_(env, "op"):
        view = {t["tx_id"]: t for t in S.loan_view("loan-tk")["transactions"]}
        for k, t in txs.items():
            got = view[t["tx_id"]]
            assert got["status"] in ("authorized", "declined"), (k, got)
            assert got["assessment"]["risk_increasing"] is True and got["assessment"]["reason"]
        # Only one transaction can execute on an assessed state; the others become stale.
        done = None
        for k in ("refi", "sell", "move", "size"):
            if view[txs[k]["tx_id"]]["status"] == "authorized":
                S.execute_transaction("loan-tk", txs[k]["tx_id"], f"execute the assessed {k} transaction")
                done = k
                break
        if done == "refi":
            ln = S._loan("loan-tk")
            assert ln["body"]["amendments"][0]["previous"]["tenor_days"] == 91       # contract history kept
            assert any(e["kind"] == "contract_amendment" for e in S.ledger("loan-tk"))
        if done is not None:
            other = next(k for k in txs if k != done)
            if view[txs[other]["tx_id"]]["status"] == "authorized":
                with pytest.raises(S.Conflict, match="changed"):
                    S.execute_transaction("loan-tk", txs[other]["tx_id"], "a stale assessment cannot execute")


def test_book_risk_is_computed_on_the_successor_f30(env) -> None:
    with as_(env, "op"):
        r = S.book_risk("NGX", paths=200)
        if r.get("loans"):
            assert r["expected_loss"] >= r["expected_loss_standalone"] - 1e-6
            assert r["concentration"]["by_economic_borrower"]
            assert "shared_liquidity_expected_loss" in r
            dyn = r["dynamic"]                                   # F30: the dynamic book lifecycle
            assert dyn["expected_loss"] >= dyn["expected_loss_standalone"] - 1e-6
            assert "peak_simultaneous_p99" in dyn and dyn["horizon_sessions"] > 0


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


def _new_key(env: dict, name: str, grants: list[str]) -> str:
    with env["db"].transaction("*") as conn:
        kid, _ = issue_key(conn, "sbx", "client", name, PEPPER, "test", person=f"test-person-{name}")
        env["keys"][name] = Principal(tenant_id="sbx", role="client", key_id=kid, tenant_kind="sandbox",
                                      person=f"test-person-{name}")
    with as_(env, "op"):
        for g in grants:
            S.grant_role("sbx", kid, g, "test")
    return kid


def test_function_account_and_integration_permissions_f45(env) -> None:
    """F45: least privilege beyond product roles: a key limited to functions or borrower
    accounts cannot act outside them; an integration credential only ingests events."""
    _new_key(env, "fn-acc", ["fn:accounts", "account:borrower-perm"])
    _new_key(env, "integ", ["integration"])
    with as_(env, "op"), pytest.raises(S.ProductError):
        S.grant_role("sbx", env["keys"]["integ"].key_id, "fn:everything", "test")
    with as_(env, "fn-acc"):
        S.create_portfolio("pf-perm", "borrower-perm", "NGX", [{"symbol": "S2", "quantity": 10.0}])
        with pytest.raises(S.Forbidden, match="borrower account"):
            S.create_portfolio("pf-perm2", "someone-else", "NGX", [{"symbol": "S2", "quantity": 10.0}])
        with pytest.raises(S.Forbidden, match="origination"):
            S.propose_loan("loan-perm", "pf-perm", "margin", None)
        with pytest.raises(S.Forbidden):
            S.ingest_external_event("custodian-x", {"event_id": "e0", "seq": 0, "type": "position_update",
                                                    "data": {}})
    with as_(env, "integ"):
        assert "operator" not in S.roles()
        with pytest.raises(S.Forbidden):
            S.create_portfolio("pf-int", "borrower-int", "NGX", [{"symbol": "S2", "quantity": 10.0}])


def test_external_events_are_idempotent_ordered_and_reconciled_f53(env) -> None:
    """F53: duplicate, late and contradictory notifications; a failed settlement restores
    the shares and removes the pending proceeds."""
    if "integ2" not in env["keys"]:
        _new_key(env, "integ2", ["integration"])
    with as_(env, "op"):
        S.create_portfolio("pf-ext", "borrower-ext", "NGX", [{"symbol": "S1", "quantity": 50_000.0}])
        S.propose_loan("loan-ext", "pf-ext", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        rec = S.loan_view("loan-ext")["recommended_amount"]
        S.book_loan("loan-ext", rec, "simulated drawdown for the external events test")
        on = S.clock("NGX")
        S._ledger("loan-ext", "sale", 1000.0, on, instrument="S1", quantity=100.0, price=10.0,
                  settles_on=S.session_after("NGX", on, 2), ref="test sale")
        sale = next(e for e in S.ledger("loan-ext") if e["kind"] == "sale")
        pf = S.get_portfolio("pf-ext")
        acct = "SIM:" + pf["borrower_ref"]
        held0 = next(h["quantity"] for h in pf["holdings"] if h["symbol"] == "S1")
        pend0 = S._pending("loan-ext")
    with as_(env, "integ2"):
        ev = {"event_id": "c1", "seq": 5, "type": "settlement_confirmed", "loan_id": "loan-ext",
              "data": {"entry_id": sale["entry_id"], "amount": 1000.0}}
        a = S.ingest_external_event("custodian-sim", ev)
        assert a["status"] == "applied" and not a["duplicate"]
        b = S.ingest_external_event("custodian-sim", ev)                      # replay
        assert b["duplicate"] and b["status"] == "applied"
        with pytest.raises(S.Conflict, match="different content"):
            S.ingest_external_event("custodian-sim", {**ev, "data": {**ev["data"], "amount": 999.0}})
        bad = S.ingest_external_event("custodian-sim", {**ev, "event_id": "c2", "seq": 6,
                                                        "data": {**ev["data"], "amount": 900.0}})
        assert bad["status"] == "discrepancy"
        late = S.ingest_external_event("custodian-sim", {"event_id": "p0", "seq": 1, "type": "position_update",
                                                         "loan_id": "loan-ext",
                                                         "data": {"custody_account": acct, "symbol": "S1",
                                                                  "quantity": 1.0}})
        assert late["late"] and "not applied" in late["detail"]["reason"]
        failed = S.ingest_external_event("custodian-sim", {"event_id": "f1", "seq": 7, "type": "settlement_failed",
                                                           "loan_id": "loan-ext",
                                                           "data": {"entry_id": sale["entry_id"]}})
        assert failed["status"] == "discrepancy" and "back in" in failed["detail"]["reason"]
        short = S.ingest_external_event("custodian-sim", {"event_id": "p1", "seq": 8, "type": "position_update",
                                                          "loan_id": "loan-ext",
                                                          "data": {"custody_account": acct, "symbol": "S1",
                                                                   "quantity": 1.0}})
        assert short["status"] == "discrepancy"                                  # fewer shares than liens
    with as_(env, "op"):
        assert S._pending("loan-ext") == pytest.approx(pend0 - 1000.0)
        held1 = next(h["quantity"] for h in S.get_portfolio("pf-ext")["holdings"] if h["symbol"] == "S1")
        assert held1 == pytest.approx(held0 + 100.0)
        assert any(e["type"] == "loan.reconciliation_discrepancy" for e in S.list_events("loan-ext"))


def test_jobs_run_by_priority_and_fairly_across_tenants_f50(env) -> None:
    """F50: urgent risk work first (recovery plans, transaction assessments), then capacity
    refreshes and conditional assessments, then origination; round-robin across tenants;
    parallel workers partition the tenants."""
    import json as _json
    db = env["db"]
    rows = [("sbx", "j-orig-1", "evaluation", {"purpose": "origination"}), ("sbx", "j-orig-2", "evaluation",
                                                                            {"purpose": "origination"}),
            ("cli", "j-orig-3", "evaluation", {"purpose": "origination"}), ("sbx", "j-rec", "recovery_plan", {}),
            ("cli", "j-refresh", "evaluation", {"purpose": "capacity_refresh"}), ("sbx", "j-tx", "transaction", {})]
    with db.transaction("*") as conn:
        for i, (t, j, k, rq) in enumerate(rows):
            conn.execute("INSERT INTO product_jobs (tenant_id, job_id, kind, loan_id, status, request, request_sha256, "
                         "engine, attempts, created_by, created_at) VALUES (%s,%s,%s,NULL,'queued',%s,'x','e',0,'t',%s)",
                         (t, j, k, _json.dumps(rq), f"2026-01-01T00:00:0{i}"))
    try:
        order = [r["job_id"] for r in S.pending_jobs(db, limit=50) if r["job_id"].startswith("j-")]
        assert order[:3] == ["j-rec", "j-tx", "j-refresh"]
        assert order[3:] == ["j-orig-3", "j-orig-1", "j-orig-2"]            # round-robin: cli, sbx, sbx
        parts = [{r["job_id"] for r in S.pending_jobs(db, limit=50, part=(k, 2)) if r["job_id"].startswith("j-")}
                 for k in (0, 1)]
        assert parts[0].isdisjoint(parts[1]) and parts[0] | parts[1] == set(order)
    finally:
        with db.transaction("*") as conn:
            conn.execute("DELETE FROM product_jobs WHERE job_id LIKE 'j-%'")


def test_product_execution_equals_the_lifecycle_executor_path_by_path_f23(env) -> None:
    """F23: on the same path (the session's actual close and volume), the product's
    simulated execution fills exactly what the engine's executor fills, session by session:
    participation cap, bid, stressed cost and impact are one semantics."""
    import numpy as np

    from app.rc2.v3.recovery import execute
    from app.rc2.v3.scenarios import Scenarios
    prm = {"participation": 0.1, "spread": 0.004, "extra_cost": 0.006, "impact_k": 0.3, "sigma": 0.02,
           "settlement_sessions": 2}
    with as_(env, "op"):
        S.create_portfolio("pf-eq", "borrower-eq", "NGX", [{"symbol": "S1", "quantity": 400_000.0}])
        S.propose_loan("loan-eq", "pf-eq", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        rec = S.loan_view("loan-eq")["recommended_amount"]
        S.book_loan("loan-eq", rec, "simulated drawdown for the equivalence test")
        start = S.clock("NGX")
        cal = [d for d in S.calendar("NGX") if d > start][:6]
        loan = S._loan("loan-eq", lock=True)
        loan["body"]["order"] = {"rec_id": "rec_eq", "remaining": {"S1": 40_000.0}, "params": {"S1": prm},
                                 "placed_on": start.isoformat(), "first_executable_on": cal[0].isoformat(),
                                 "kind": "restore", "sessions_without_fill": 0}
        S._save(loan)
        fills, bars = [], []
        for d in cal:
            loan = S._loan("loan-eq", lock=True)
            out = S._execute_session(loan, d, {})
            S._save(loan)
            fills.append((out["fills"].get("S1") or {}).get("quantity", 0.0))
            bars.append(S.compute.bar("NGX", "S1", d, {}))
    close0 = bars[0]["close"]
    h = len(cal)
    level = np.array([[[1.0]] + [[b["close"] / close0] for b in bars]]).reshape(1, h + 1, 1)
    vol = np.array([[[0.0]] + [[b["volume"] or 0.0] for b in bars]]).reshape(1, h + 1, 1)
    z = np.zeros((1, h + 1, 1), dtype=bool)
    sc = Scenarios(level=level, sigma=np.full((1, h + 1, 1), prm["sigma"]), volume=vol, susp=z, lock=z,
                   x=np.zeros((1, h + 1, 1)), horizon=h, joint=False)
    from types import SimpleNamespace
    ins = [SimpleNamespace(price=close0 * (1 - 0.5 * prm["spread"]), extra_cost=prm["extra_cost"],
                           participation=prm["participation"])]
    cum = [float(execute(sc, ins, np.array([40_000.0]), np.array([1]), prm["impact_k"], None, k).sold[0, 0])
           for k in range(1, h + 1)]
    engine_fills = [cum[0]] + [cum[i] - cum[i - 1] for i in range(1, h)]
    assert np.allclose(fills, engine_fills, rtol=1e-9, atol=1e-6), (fills, engine_fills)


def test_market_data_feed_revisions_and_statuses_f11(env) -> None:
    """F11: provider-independent ingestion with provenance and timestamps; duplicates,
    corrections, backfills, late publication and inconsistent bars are distinguished; the
    product uses the latest revision, and a verified suspension gives no execution evidence."""
    from datetime import timedelta

    from app.product import compute as C
    with as_(env, "op"):
        last = S.calendar("NGX")[-1]
    d1, d2, d0 = last + timedelta(days=7), last + timedelta(days=8), last + timedelta(days=6)

    def bar(d: date, close: float, **kw: object) -> dict:
        return {"market": "NGX", "symbol": "S2", "bar_date": d.isoformat(), "close": close, "high": close * 1.01,
                "low": close * 0.99, "volume": 1000.0, "volume_status": "reported", "trading_status": "normal",
                "observed_at": f"{d.isoformat()}T14:30:00+01:00", "published_at": f"{d.isoformat()}T18:00:00+01:00",
                **kw}
    admin = Principal(tenant_id="sbx", role="admin", key_id="ops", tenant_kind="sandbox")
    token = set_principal(admin)
    try:
        with env["db"].transaction("*"):
            assert S.ingest_market_bars([bar(d1, 12.0)], "prov-a")["inserted"] == 1
            assert S.ingest_market_bars([bar(d1, 12.0)], "prov-a")["duplicates"] == 1
            assert S.ingest_market_bars([bar(d1, 12.5)], "prov-b")["corrections"] == 1
            r = S.ingest_market_bars([bar(d0, 11.0, published_at=f"{(d0 + timedelta(days=9)).isoformat()}T09:00:00Z"),
                                      bar(d2, 12.0, trading_status="suspended", volume=None,
                                          volume_status="not_reported"),
                                      bar(d2, 12.0, trading_status="suspended")], "prov-a")
            assert r["backfills"] == 1 and r["late_publications"] == 1 and len(r["rejected"]) == 1
    finally:
        reset_principal(token)
    with as_(env, "op"):
        with pytest.raises(S.Forbidden):
            S.ingest_market_bars([bar(d1, 1.0)], "x")
        b1 = C.bar("NGX", "S2", d1, {})
        assert b1["close"] == 12.5 and "rev 2" in b1["source"]
        b2 = C.bar("NGX", "S2", d2, {})
        assert b2["trading_status"] == "suspended" and b2["volume"] is None
        st = S.market_data_status("NGX")
        assert st["symbols"]["S2"]["last_session"] == d2.isoformat() and st["symbols"]["S2"]["max_revision"] == 2
        # Estimation inputs: every request carries the ingested sessions it used (bound by
        # its hash), and the lab merges them over the examined dataset.
        sup = S._feed_supplement({"market": "NGX", "as_of": d2.isoformat(),
                                  "holdings": [{"symbol": "S2", "quantity": 1.0}]})
        assert [r["bar_date"] for r in sup["S2"]] == [d0.isoformat(), d1.isoformat(), d2.isoformat()]
        merged = labdata.merge_supplement(labdata.dataset("NGX")["bars"], sup)["S2"]
        by = {r["date"]: r for r in merged}
        assert by[d1]["close"] == 12.5 and d2 not in by                     # correction used; suspension left out
        assert by[d0]["trade_status"] == "traded" and by[d1]["volume_reported"]
    with env["db"].transaction("*") as conn:
        conn.execute("DELETE FROM product_market_bars WHERE symbol='S2'")


def test_state_changes_trigger_reassessment_within_the_session_f20(env) -> None:
    """F20: a payment (or executed transaction, reconciled external event, new market data)
    marks the loan for the next monitoring tick; without a change the pass is skipped."""
    with as_(env, "op"):
        S.create_portfolio("pf-ev", "borrower-ev", "NGX", [{"symbol": "S0", "quantity": 100_000.0}])
        S.propose_loan("loan-ev", "pf-ev", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        rec = S.loan_view("loan-ev")["recommended_amount"]
        S.book_loan("loan-ev", rec, "simulated drawdown for the reassessment test")
        first = S.monitor_loan("loan-ev")
        assert "skipped" not in first
        again = S.monitor_loan("loan-ev")
        assert "skipped" in again                                   # nothing changed: no recalculation
        S.borrower_payment("loan-ev", 1000.0, "partial repayment within the session")
        assert S._loan("loan-ev")["last_monitored_on"] is None     # marked for the next tick
        out = S.monitor_all()
        assert any(m.get("loan_id") == "loan-ev" and "skipped" not in m for m in out["monitored"])
        assert S.loan_view("loan-ev")["latest_monitoring"]["freshness"]["trigger"] == "state change"
        # A (simulated) price change of a held instrument marks the holder too, and only it.
        assert "skipped" in S.monitor_loan("loan-ev")
        o1 = S.create_overlay("NGX", "S1", S.clock("NGX"), 0.8, "shock of an instrument this loan does not hold")
        assert S._loan("loan-ev")["last_monitored_on"] is not None          # other holders only
        S.deactivate_overlay(o1["overlay_id"])
        ov = S.create_overlay("NGX", "S0", S.clock("NGX"), 0.8, "shock of the pledged instrument")
        assert ov["loans_marked_for_reassessment"] >= 1 and S._loan("loan-ev")["last_monitored_on"] is None
        assert "skipped" not in S.monitor_loan("loan-ev")
        assert S.deactivate_overlay(ov["overlay_id"])["loans_marked_for_reassessment"] >= 1
        assert S._loan("loan-ev")["last_monitored_on"] is None


def test_withdrawn_proposal_releases_its_reservation_f28(env) -> None:
    """F28: an unbooked proposal that is withdrawn releases its collateral reservation, so
    the same shares can back another proposal; a booked loan cannot be withdrawn."""
    with as_(env, "op"):
        S.create_portfolio("pf-wd", "borrower-wd", "NGX", [{"symbol": "S2", "quantity": 500.0}])
        S.propose_loan("loan-wd1", "pf-wd", "margin", None)
        S.create_portfolio("pf-wd2", "borrower-wd", "NGX", [{"symbol": "S2", "quantity": 500.0}])
        with pytest.raises(S.Conflict, match="not available"):
            S.propose_loan("loan-wd2", "pf-wd2", "margin", None)
        with pytest.raises(S.ProductError):
            S.withdraw_loan("loan-wd1", "short")
        v = S.withdraw_loan("loan-wd1", "borrower no longer needs the facility")
        assert v["state"] == "declined" and v["decision_status"] == "WITHDRAWN"
        S.propose_loan("loan-wd2", "pf-wd2", "margin", None)            # the shares are free again
        with pytest.raises(S.Conflict, match="unbooked"):
            S.withdraw_loan("loan-wd1", "a declined proposal cannot be withdrawn twice")


def test_advance_margin_call_notice_precedes_a_call_in_a_steady_decline(env) -> None:
    """6 Dec: 'margin call possible within 5 trading days' is a notice, not a call. In a steady
    decline it is sent once, at least 5 sessions before the formal call or recovery stage."""
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 4, 6))
        S.create_portfolio("pf-mcw", "borrower-mcw", "NGX", [{"symbol": "S0", "quantity": 300_000.0}])
        S.propose_loan("loan-mcw", "pf-mcw", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        S.book_loan("loan-mcw", S.loan_view("loan-mcw")["recommended_amount"], "booking for the notice test")
        warned_at = called_at = None
        for k in range(1, 40):
            nxt = S.session_after("NGX", S.clock("NGX"), 1)
            S.create_overlay("NGX", "S0", nxt, 0.97, "steady decline for the advance-notice test")
            S.advance_clock("NGX", 1)
            m = S.monitor_loan("loan-mcw", force=True)
            if m.get("status") != "MONITORED":
                break
            if warned_at is None and (m.get("margin_call_warning") or {}).get("active"):
                warned_at = k
            if (m.get("stage") or 0) >= 3:
                called_at = k
                break
        ev = [e for e in S.list_events("loan-mcw") if e["type"] == "loan.margin_call_warning"]
    assert called_at is not None, "the decline did not reach the call stage"
    assert warned_at is not None and called_at - warned_at >= 5, (warned_at, called_at)
    assert len(ev) == 1


def test_stress_test_add_on_runs_on_credits_and_compares_with_time_to_cash(env) -> None:
    """6 Dec: the full simulation stress test is an add-on paid in credits, scheduled by the
    institution's policy (here: loans in trouble). Without credits it is skipped and reported;
    with credits it runs, is charged by the published price and is compared with time-to-cash."""
    db = env["db"]
    with as_(env, "op"):
        S.create_policy("margin-st", {**POLICY, "stress_test": {"loans_in_trouble": True}})
    with as_(env, "ap1"):
        S.approve_policy("margin-st", 1, "approve the stress-test policy")
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 5, 4))
        S.create_portfolio("pf-st", "borrower-st", "NGX", [{"symbol": "S0", "quantity": 300_000.0}])
        S.propose_loan("loan-st", "pf-st", "margin-st", None)
    _run_jobs(env)
    with as_(env, "op"):
        S.book_loan("loan-st", S.loan_view("loan-st")["recommended_amount"], "booking for the stress test")
        nxt = S.session_after("NGX", S.clock("NGX"), 1)
        S.create_overlay("NGX", "S0", nxt, 0.7, "a fall that puts the loan in trouble")
        S.advance_clock("NGX", 1)
        m = S.monitor_loan("loan-st", force=True)
        assert (m.get("stage") or 0) >= 1, m
        assert m.get("stress_test_skipped"), m
        assert any(e["type"] == "credits.insufficient" for e in S.list_events("loan-st"))
        with pytest.raises(S.InsufficientCredits):
            S.request_conditional_risk("loan-st")
    with db.transaction("*"):
        token = set_principal(Principal("tiva", "admin", "admin", "internal"))
        try:
            with pytest.raises(S.ProductError):
                S.grant_credits("sbx", 20, "purchase", "a purchase needs its payment reference", None, "admin:test")
            S.grant_credits("sbx", 20, "purchase", "credits bought for the sandbox test", "INV-0001", "admin:test")
        finally:
            reset_principal(token)
    with as_(env, "op"):
        S.advance_clock("NGX", 1)
        m = S.monitor_loan("loan-st", force=True)
        q = m.get("stress_test_queued")
        assert q and q["credits"] >= 1, m
        assert S.credit_balance()["balance"] == 20 - q["credits"]
    _run_jobs(env)
    with as_(env, "op"):
        st = S.loan_view("loan-st")["stress_test"]
        assert st and st["simulation_call_amount"] is not None and st["comparison"], st
        kinds = {e["type"] for e in S.list_events("loan-st")}
        assert kinds & {"loan.stress_test_completed", "loan.stress_test_disagreement"}
        if st["disagreement"]:
            assert S.new_money_limit(S._loan("loan-st")) is not None


def test_nightly_method_check_counts_falls_beyond_the_bad_case(env) -> None:
    """6 Dec: the method itself is checked against what prices actually did; simulated
    (sandbox overlay) prices are excluded; the result is an event, never an automatic change."""
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 6, 1))
        S.create_portfolio("pf-mc", "borrower-mc", "NGX", [{"symbol": "S1", "quantity": 1000.0}])
        S.propose_loan("loan-mc", "pf-mc", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        S.book_loan("loan-mc", S.loan_view("loan-mc")["recommended_amount"], "booking for the method check test")
        for _ in range(12):
            S.advance_clock("NGX", 1)
            S.monitor_loan("loan-mc", force=True)
        out = S.method_check("NGX")
        assert out["records"] >= 1 and out["exceedances"] <= out["records"]
        assert out["expected_rate"] == pytest.approx(0.01)
        assert any(e["type"] == "model.method_check" for e in S.list_events(None, 50))


def test_what_if_shows_what_changes_with_the_ltv(env) -> None:
    """6 Dec: the lender types LTVs and sees the fall that triggers a call, the chance of a call
    (in plain words), interest, and room for new borrowing; nothing is stored."""
    with as_(env, "op"):
        S.create_portfolio("pf-wi", "borrower-wi", "NGX", [{"symbol": "S2", "quantity": 1000.0}])
        S.propose_loan("loan-wi", "pf-wi", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        r = S.what_if("loan-wi", [0.3, 0.5, 0.7])
        rows = r["rows"]
        assert [x["ltv"] for x in rows] == [0.3, 0.5, 0.7]
        assert rows[0]["fall_to_call"] > rows[1]["fall_to_call"] > rows[2]["fall_to_call"]
        assert rows[0]["p_call_during_term"] <= rows[1]["p_call_during_term"] <= rows[2]["p_call_during_term"]
        assert rows[0]["room_for_new_borrowing"] >= rows[1]["room_for_new_borrowing"]
        assert all(x["plain"][0].startswith("At an LTV of") for x in rows)
        with pytest.raises(S.ProductError):
            S.what_if("loan-wi", [2.0])
        guide = __import__("app.product.policy_guide", fromlist=["guide"]).guide()
        assert {o["value"] for o in guide["recovery_target"]["options"]} == {"notice", "notice_1in10", "escalation"}


def test_conversion_is_assessed_and_custodian_trades_are_blocked_unless_authorised(env) -> None:
    """Part 3 (9 Dec 2026): converting one pledged asset into another is assessed before it
    happens (LTV and margin-call chance after the change); a custodian's pre-trade check is
    blocked for pledged units unless Lombard authorised that change and it is still valid."""
    if "integ3" not in env["keys"]:
        _new_key(env, "integ3", ["integration"])
    with as_(env, "op"):
        S.create_portfolio("pf-cv", "borrower-cv", "NGX", [{"symbol": "S0", "quantity": 200_000.0}], 0.0)
        S.propose_loan("loan-cv", "pf-cv", "margin", None)
    _run_jobs(env)
    with as_(env, "op"):
        rec = S.loan_view("loan-cv")["recommended_amount"]
        S.book_loan("loan-cv", rec, "simulated drawdown for the conversion test")
        with pytest.raises(S.ProductError, match="different"):
            S.propose_transaction("loan-cv", "portfolio_trade", {"convert": {"from": "S0", "to": "S0", "quantity": 1.0}},
                                  "converting an asset into itself")
        with pytest.raises(S.ProductError, match="portfolio trade"):
            S.propose_transaction("loan-cv", "substitution", {"convert": {"from": "S0", "to": "S1", "quantity": 1.0}},
                                  "convert only applies to a trade")
        tx = S.propose_transaction("loan-cv", "portfolio_trade", {"convert": {"from": "S0", "to": "S1", "quantity": 50_000.0}},
                                   "convert a quarter of S0 into S1")
        after = {h["symbol"]: h["quantity"] for h in tx["holdings_after"]}
        assert after["S0"] == pytest.approx(150_000.0) and after["S1"] > 0
        acct = "SIM:borrower-cv"
    with as_(env, "integ3"):
        blocked = S.pre_trade_check("custodian-sim", {"custody_account": acct, "sell": [{"symbol": "S0", "quantity": 50_000.0}]})
        assert not blocked["allowed"] and blocked["loan_id"] == "loan-cv", blocked      # not yet assessed
        free = S.pre_trade_check("custodian-sim", {"custody_account": "SIM:nobody", "sell": [{"symbol": "S0", "quantity": 5.0}]})
        assert free["allowed"]
    _run_jobs(env)
    with as_(env, "op"):
        t = next(x for x in S.loan_view("loan-cv")["transactions"] if x["tx_id"] == tx["tx_id"])
        a = t["assessment"]
        assert t["status"] in ("authorized", "declined"), t
        assert a["ltv_after"] > 0 and a["collateral_value_after"] > 0 and "call_outlook_after" in a, a
        assert a["obligation_before"] == pytest.approx(a["obligation_after"])
        assert any(e["type"] == "loan.trade_blocked" for e in S.list_events("loan-cv"))
    with as_(env, "integ3"):
        res = S.pre_trade_check("custodian-sim", {"custody_account": acct, "sell": [{"symbol": "S0", "quantity": 50_000.0}],
                                                  "buy": [{"symbol": "S1", "quantity": 1.0}]})
        assert res["allowed"] == (t["status"] == "authorized"), res
        if res["allowed"]:
            assert res["tx_id"] == tx["tx_id"]
            more = S.pre_trade_check("custodian-sim", {"custody_account": acct, "sell": [{"symbol": "S0", "quantity": 60_000.0}]})
            assert not more["allowed"]                                   # beyond what was authorised
    with as_(env, "op"):
        if t["status"] == "authorized":
            S.execute_transaction("loan-cv", tx["tx_id"], "apply the authorised conversion")
            hs = {h["symbol"]: h["quantity"] for h in S.get_portfolio("pf-cv")["holdings"]}
            assert hs["S0"] == pytest.approx(150_000.0) and hs.get("S1", 0) > 0


def test_ingested_sessions_move_lombards_date_forward_once_most_instruments_have_them(env) -> None:
    """10 Dec 2026: sessions in Lombard's price store after the examined dataset extend the
    calendar (and a live institution's date) once at least half the market's instruments have
    them; one instrument alone does not move the market's date."""
    from datetime import timedelta

    from app.product import compute as C
    with as_(env, "op"):
        last = S.calendar("NGX")[-1]
        syms = sorted(labdata.dataset("NGX")["bars"])
    nxt = next(d for d in (last + timedelta(days=i) for i in range(1, 10)) if d.weekday() < 5)

    def bar(sym: str) -> dict:
        return {"market": "NGX", "symbol": sym, "bar_date": nxt.isoformat(), "close": 10.0, "high": 10.1, "low": 9.9,
                "volume": 1000.0, "volume_status": "reported", "trading_status": "normal",
                "observed_at": f"{nxt.isoformat()}T14:30:00+01:00", "published_at": f"{nxt.isoformat()}T18:00:00+01:00"}
    admin = Principal(tenant_id="sbx", role="admin", key_id="ops", tenant_kind="sandbox")
    try:
        token = set_principal(admin)
        with env["db"].transaction("*"):
            S.ingest_market_bars([bar(syms[0])], "feed-test")
        reset_principal(token)
        C._FEED_CACHE.clear()
        with as_(env, "op"):
            assert S.calendar("NGX")[-1] == last                          # one instrument: not yet the market's
        token = set_principal(admin)
        with env["db"].transaction("*"):
            S.ingest_market_bars([bar(s_) for s_ in syms[1:]], "feed-test")
        reset_principal(token)
        C._FEED_CACHE.clear()
        with as_(env, "op"):
            assert S.calendar("NGX")[-1] == nxt
            assert C.values("NGX", [{"symbol": syms[0], "quantity": 2.0}], nxt, {})[syms[0]] == 20.0
            # The portfolio view's eligibility sees the same ingested session (not "stale price").
            S.set_clock("NGX", nxt)
            S.create_portfolio("pf-feed", "borrower-feed", "NGX", [{"symbol": syms[0], "quantity": 2.0}])
            el = S.get_portfolio("pf-feed", with_eligibility=True)["eligibility"][0]
            assert not any(x["code"] == "stale_price" for x in el["reasons"]), el
    finally:
        with env["db"].transaction("*") as conn:
            conn.execute("DELETE FROM product_market_bars WHERE source='feed-test'")
        C._CAL_CACHE.clear()
        C._FEED_CACHE.clear()


def test_a_job_whose_result_cannot_be_published_ends_failed_not_running(env, monkeypatch) -> None:
    """10 Dec 2026: an exception while publishing a computed result (the institution-wide book
    step raised on stale prices) escaped the job runner, which exited and left the job "running"
    until its lease expired. The job now ends as failed with the reason."""
    with as_(env, "op"):
        S.create_portfolio("pf-pub", "borrower-pub", "NGX", [{"symbol": "S1", "quantity": 200_000.0}])
        S.propose_loan("loan-pub", "pf-pub", "margin", None)
    real = S.complete_job
    calls = {"n": 0}

    def flaky(job, result, error, fence=None):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("book step failed")
        return real(job, result, error, fence=fence)
    monkeypatch.setattr(S, "complete_job", flaky)
    res = _run_jobs(env)
    assert [r["status"] for r in res] == ["failed"] and "book step failed" in res[0]["error"], res
    with as_(env, "op"):
        assert S.get_job(res[0]["job_id"])["status"] == "failed"
        assert S.loan_view("loan-pub")["state"] == "declined"


def test_institution_wide_step_never_raises(env, monkeypatch) -> None:
    """The institution-wide book measure is advisory: if it cannot be computed it says why."""
    def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise ValueError("AAPL: stale_price")
    monkeypatch.setattr(S, "book_risk", boom)
    out = S._institution_wide({"market": "NGX", "loan_id": "x", "body": {"policy": {}}}, 1.0)
    assert out["status"] == "not computed" and "stale_price" in out["reason"]


def test_live_watcher_rechecks_a_loan_on_live_prices(env) -> None:
    """The watcher follows every active loan; a re-check records the live quotes and runs the
    same monitoring pass as the scheduled one, at once."""
    from types import SimpleNamespace

    from app.platform import watcher as W
    wl = S.watchlist(env["db"])
    assert wl and all(h["market"] == "NGX" for x in wl for h in x["holdings"])
    w = W.Watcher(SimpleNamespace(db=env["db"]))
    w.watch.load(wl)
    lw = next(iter(w.watch.loans.values()))
    sym = next(iter(lw.holdings))[1]
    with as_(env, "op"):
        last = S.get_portfolio(S._loan(lw.loan_id)["portfolio_id"])["valuation"]["by_instrument"][sym]
    w.on_price("NGX", sym, 10.0)
    res = w.recheck(lw, "test: collateral value down 3.0% since the last check")
    assert "stage" in res and lw.last_check > 0 and last is not None
    with as_(env, "op"):
        ev = [e for e in S.list_events(lw.loan_id) if e.get("event_type", e.get("type")) == "loan.live_recheck"]
    assert ev, S.list_events(lw.loan_id)[:3]


def test_instrument_search_across_markets(env) -> None:
    with as_(env, "op"):
        out = S.search_instruments("S", "ALL", 5)
        assert out["instruments"] and all(i["market"] in ("US", "NGX", "CRYPTO") for i in out["instruments"])
        one = S.search_instruments(out["instruments"][0]["symbol"], "NGX", 5)["instruments"][0]
        assert one["symbol"] == out["instruments"][0]["symbol"] and one["market"] == "NGX"
