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
    SC.SCOPE["NGX"] = replace(SC.SCOPE["NGX"], qualified_instruments=None, qualified_baskets=None,
                                   max_collateral_value=1e13)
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
            kid, _ = issue_key(conn, tenant, "client", name, PEPPER, "test")
            keys[name] = Principal(tenant_id=tenant, role="client", key_id=kid,
                                   tenant_kind="sandbox" if tenant == "sbx" else "client")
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
               {**POLICY, "contract": {**POLICY["contract"], "tenor_days": 120}},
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


def test_supported_scope_excludes_unqualified_segments() -> None:
    from app.product import scope as SC

    def _chk(*a: object) -> list[str]:  # the qualified table, whatever the workflow fixtures substituted
        return SC.check(*a, table=SC.QUALIFIED)  # type: ignore[arg-type]
    ok = _chk("NGX", [{"symbol": "GTCO"}], {"GTCO": 9e7}, {"tenor_days": 182, "interest_treatment": "serviced"})
    assert ok == []
    assert any("DANGCEM" in r for r in _chk("NGX", [{"symbol": "DANGCEM"}], {"DANGCEM": 1e6}, None))
    assert any("exceeds" in r for r in _chk("NGX", [{"symbol": "UBA"}], {"UBA": 2e9}, None))
    assert any("qualified" in r for r in _chk("NGX", [{"symbol": "SEPLAT"}], {"SEPLAT": 1e6}, None))
    assert any("tenor" in r for r in _chk("US", [{"symbol": "AAPL"}], {"AAPL": 1e6}, {"tenor_days": 120}))
    assert any("cross-currency" in r for r in _chk("US", [{"symbol": "AAPL"}], {"AAPL": 1e6},
                                                       {"tenor_days": 91, "currency": "NGN"}))
    # v0.4.0 runtime scope = qualified scope: failed instruments and untested combinations.
    assert any("MSFT" in r for r in _chk("US", [{"symbol": "MSFT"}], {"MSFT": 1e6}, None))
    assert any("QQQ" in r for r in _chk("US", [{"symbol": "QQQ"}], {"QQQ": 1e6}, None))
    assert any("combination" in r for r in _chk("US", [{"symbol": "AAPL"}, {"symbol": "JPM"}],
                                                  {"AAPL": 1e6, "JPM": 1e6}, None))
    assert _chk("NGX", [{"symbol": "GTCO"}, {"symbol": "UBA"}], {"GTCO": 1e6, "UBA": 1e6}, None) == []
    assert any("combination" in r for r in _chk("NGX", [{"symbol": "GTCO"}, {"symbol": "MTNN"}],
                                                  {"GTCO": 1e6, "MTNN": 1e6}, None))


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
