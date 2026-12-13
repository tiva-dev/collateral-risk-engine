"""SRC-1 product API: authentication, product roles, sandbox-only endpoints, tenant
isolation over HTTP, operator-only administration and job execution (S1-S3)."""

from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

import app.lab.data as labdata
from app.platform.db import Database
from app.platform.keys import create_tenant, issue_key
from app.platform.schema import migrate
from app.platform.settings import PlatformSettings
from app.tests.test_intelligence import write_dataset
from app.tests.test_product import POLICY

PEPPER = "test-pepper-0123456789"


@pytest.fixture()
def api():
    tmp = tempfile.TemporaryDirectory()
    write_dataset(Path(tmp.name) / "lab" / "NGX", market="NGX", n_sym=2, start=date(2024, 1, 2), seed=5)
    from dataclasses import replace

    from app.product import scope as SC
    saved = dict(SC.SCOPE)
    SC.SCOPE["NGX"] = replace(SC.SCOPE["NGX"])
    os.environ["CRI_LAB_DATASET_DIR"] = str(Path(tmp.name) / "lab")
    labdata._CACHE.clear()
    db = Database(f"sqlite:///{Path(tmp.name) / 'cri.sqlite3'}")
    migrate(db)
    with db.transaction("*") as conn:
        create_tenant(conn, "tiva", "Tiva", "internal")
        create_tenant(conn, "sbx", "Sandbox", "sandbox")
        create_tenant(conn, "cli", "Client", "client")
        _, admin = issue_key(conn, "tiva", "admin", "op", PEPPER, "test")
        _, op = issue_key(conn, "sbx", "client", "op", PEPPER, "test", person="test-person-op")
        apk, ap = issue_key(conn, "sbx", "client", "ap", PEPPER, "test", person="test-person-ap")
        _, ro = issue_key(conn, "sbx", "readonly", "ro", PEPPER, "test")
        _, cop = issue_key(conn, "cli", "client", "cop", PEPPER, "test")
    s = PlatformSettings(environment="test", role="api", database_url=db.url, api_key_pepper=PEPPER,
                         lending_permitted=False, execution_permitted=False, webhook_allow_http=False)
    client = TestClient(create_app_for(s, db))
    yield {"c": client, "db": db, "admin": admin, "op": op, "ap": ap, "apk": apk, "ro": ro, "cop": cop}
    db.close()
    SC.SCOPE.clear()
    SC.SCOPE.update(saved)
    os.environ.pop("CRI_LAB_DATASET_DIR", None)
    labdata._CACHE.clear()
    tmp.cleanup()


def create_app_for(s: PlatformSettings, db: Database):
    from app.platform.app import create_app
    return create_app(s, db)


def h(key: str, idem: str | None = None) -> dict:
    out = {"Authorization": f"Bearer {key}"}
    if idem:
        out["Idempotency-Key"] = idem
    return out


def test_product_api_roles_isolation_and_sandbox_only(api) -> None:
    c = api["c"]
    assert c.get("/product/scope").status_code == 401
    assert c.get("/product/scope", headers=h(api["op"])).json()["engine"] == "rc2-v0.6.2"
    assert c.get("/product/whoami", headers=h(api["op"])).json()["product_roles"] == ["operator", "viewer"]
    # Policy: create (operator), approve needs the approver role, author cannot approve.
    r = c.post("/product/policies", json={"policy_id": "p1", "body": POLICY}, headers=h(api["op"], "p1"))
    assert r.status_code == 201, r.text
    assert c.post("/product/policies/p1/1/approve", json={"reason": "approve without the role"},
                  headers=h(api["ap"], "a0")).status_code == 403
    # Product roles are granted by Tiva operators only (internal tenant admin key).
    assert c.post(f"/admin/product/tenants/sbx/keys/{api['apk']}/roles", json={"product_role": "approver"},
                  headers=h(api["op"], "g0")).status_code == 403
    g = c.post(f"/admin/product/tenants/sbx/keys/{api['apk']}/roles", json={"product_role": "approver"},
               headers=h(api["admin"], "g1"))
    assert g.status_code == 201, g.text
    assert c.post("/product/policies/p1/1/approve", json={"reason": "approved by a second person"},
                  headers=h(api["ap"], "a1")).status_code == 200
    # Admin keys cannot be issued to customer tenants.
    assert c.post("/admin/tenants/sbx/keys", json={"role": "admin"}, headers=h(api["admin"], "k1")).status_code == 422
    # Read-only keys cannot act; client tenants have no simulated clock.
    assert c.post("/product/portfolios", json={"portfolio_id": "x", "borrower_ref": "b", "market": "NGX",
                                               "holdings": [{"symbol": "S0", "quantity": 1}]},
                  headers=h(api["ro"], "r1")).status_code == 403
    assert c.put("/product/sandbox/clock", json={"market": "NGX", "as_of": "2026-02-02"},
                 headers=h(api["cop"], "c1")).status_code == 403
    assert c.put("/product/sandbox/clock", json={"market": "NGX", "as_of": "2026-02-02"},
                 headers=h(api["op"], "c2")).status_code == 200
    pf = c.post("/product/portfolios", json={"portfolio_id": "pf", "borrower_ref": "b", "market": "NGX",
                                             "holdings": [{"symbol": "S0", "quantity": 100000}]},
                headers=h(api["op"], "pf1"))
    assert pf.status_code == 201, pf.text
    # Tenant isolation over HTTP.
    assert c.get("/product/portfolios/pf", headers=h(api["cop"])).status_code == 404
    assert c.get("/product/policies", headers=h(api["cop"])).json()["policies"] == []
    # Idempotent proposal: the same key replays, a different body is rejected.
    body = {"loan_id": "L1", "portfolio_id": "pf", "policy_id": "p1", "requested_amount": 1e5}
    r1 = c.post("/product/loans", json=body, headers=h(api["op"], "L1"))
    assert r1.status_code == 202, r1.text
    r2 = c.post("/product/loans", json=body, headers=h(api["op"], "L1"))
    assert r2.headers.get("Idempotent-Replayed") == "true"
    assert c.post("/product/loans", json={**body, "requested_amount": 2e5},
                  headers=h(api["op"], "L1")).status_code == 422
    job = r1.json()["job"]["job_id"]
    assert c.get(f"/product/jobs/{job}", headers=h(api["op"])).json()["status"] == "queued"
    assert c.get(f"/product/jobs/{job}", headers=h(api["cop"])).status_code == 404
    # Operator (Tiva) view of the tenant is read-only for product actions.
    view = c.get("/product/loans", headers={**h(api["admin"]), "X-CRI-Tenant": "sbx"})
    assert view.status_code == 200 and view.json()["loans"][0]["loan_id"] == "L1"
    assert c.post("/product/loans/L1/book", json={"amount": 1, "reason": "operator should not book"},
                  headers={**h(api["admin"], "b1"), "X-CRI-Tenant": "sbx"}).status_code == 403


def test_sandbox_receiver_accepts_any_active_endpoint_at_its_url(api) -> None:
    from app.platform import webhooks
    url = "https://testserver/sandbox/webhook-receiver/sbx"
    with api["db"].transaction("*") as conn:
        for eid, secret in (("ep_a", "secret-a"), ("ep_b", "secret-b")):
            conn.execute("INSERT INTO webhook_endpoints (endpoint_id, tenant_id, url, signing_secret, event_types, "
                         "active, created_at) VALUES (%s,'sbx',%s,%s,'[\"*\"]',1,'2026-11-30')", (eid, url, secret))
    body = b'{"id": "pev_1", "type": "loan.booked"}'
    for secret, expect in (("secret-a", 200), ("secret-b", 200), ("secret-x", 401)):
        ts = "1700000000"
        r = api["c"].post("/sandbox/webhook-receiver/sbx", content=body,
                          headers={"x-cri-timestamp": ts, "x-cri-signature": webhooks.sign(secret, ts, body),
                                   "x-cri-event-id": "pev_1", "content-type": "application/json"})
        assert r.status_code == expect, (secret, r.text)


def test_analyst_on_the_successor_engine_is_grounded_read_only_isolated_and_audited(api) -> None:
    from app.analyst.llm import LLMResponse, ScriptedPlanner
    c = api["c"]
    assert c.put("/product/sandbox/clock", json={"market": "NGX", "as_of": "2026-02-02"},
                 headers=h(api["op"], "c2")).status_code == 200
    c.post("/product/policies", json={"policy_id": "p1", "body": POLICY}, headers=h(api["op"], "p1"))
    c.post("/product/portfolios", json={"portfolio_id": "pf", "borrower_ref": "b", "market": "NGX",
                                        "holdings": [{"symbol": "S0", "quantity": 100000}]}, headers=h(api["op"], "pf"))
    g = c.post(f"/admin/product/tenants/sbx/keys/{api['apk']}/roles", json={"product_role": "approver"},
               headers=h(api["admin"], "g1"))
    assert g.status_code == 201
    c.post("/product/policies/p1/1/approve", json={"reason": "approved by a second person"}, headers=h(api["ap"], "a1"))
    assert c.post("/product/loans", json={"loan_id": "L1", "portfolio_id": "pf", "policy_id": "p1",
                                          "requested_amount": 123456}, headers=h(api["op"], "L1")).status_code == 202

    def s0(_m):
        return LLMResponse(None, [{"id": "1", "name": "list_loans", "args": {}}], 50, 10)

    def s1(_m):
        return LLMResponse(None, [{"id": "2", "name": "loan_origination", "args": {"loan_id": "L1"}}], 60, 10)

    def s2(m):
        env = next(x["content"] for x in reversed(m) if x["role"] == "tool")
        if env["type"] != "cri_tool_result":
            return LLMResponse("The tools could not find that loan in this book.", [], 70, 10)
        d = env["data"]
        return LLMResponse(f"Loan L1 is {d['state']}; requested {d['requested_amount'] or 123456:.0f}.", [], 70, 10)
    platform = c.app.state.platform
    platform._analyst_provider = ScriptedPlanner(script=[s0, s1, s2])
    # Ask Lombard uses credits: refused before any model call when the balance is empty.
    r0 = c.post("/product/analyst/ask", json={"question": "What is the state of loan L1?"}, headers=h(api["ro"]))
    assert r0.status_code == 409 and "credits" in r0.text
    for t in ("sbx", "cli"):
        assert c.post(f"/admin/product/tenants/{t}/credits", json={"credits": 10, "kind": "grant", "reason": "test grant"},
                      headers=h(api["admin"], f"cr-{t}")).status_code == 201
    r = c.post("/product/analyst/ask", json={"question": "What is the state of loan L1?"}, headers=h(api["ro"]))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] in ("answered", "needs_review") and out["read_only"] is True
    # Answered questions cost at least one credit; held-back answers are free.
    assert out["credits_used"] == (1 if out["status"] == "answered" else 0)
    assert out["credit_balance"] == 10 - out["credits_used"]
    assert out["provenance"]["engine"] == "rc2-v0.6.2" and "RC1" in out["provenance"]["rc1"]
    assert [t["tool"] for t in out["tool_calls"]] == ["list_loans", "loan_origination"]
    # Every tool is read-only; no tool can approve, book, call or sell.
    from app.analyst.product_tools import ProductToolset
    names = set(ProductToolset("sbx").tools())
    assert names == {"list_loans", "loan_origination", "loan_monitoring", "loan_recovery", "loan_events",
                     "loan_transactions", "book_risk", "assumption_drift", "scope_and_outcomes",
                     "hypothetical_stress", "request_conditional_risk", "analysis_status", "capital_allocation",
                     "run_scenario"}
    assert all(not t.mutates for t in ProductToolset("sbx").tools().values())
    # Tenant isolation: the client tenant cannot see the sandbox tenant's loan.
    platform._analyst_provider = ScriptedPlanner(script=[s1, s2])
    r2 = c.post("/product/analyst/ask", json={"question": "Tell me about L1"}, headers=h(api["cop"])).json()
    assert r2["tool_calls"] == [{"tool": "loan_origination", "args": {"loan_id": "L1"}, "ok": False}]
    # Persistent, tenant-isolated, hash-verified audit; usage counted per tenant.
    a = c.get("/product/analyst/audit", headers=h(api["op"])).json()
    assert a["integrity"] == "verified" and a["length"] >= 3
    kinds = [x["kind"] for x in a["records"]]
    assert kinds.count("question") == 1 and kinds.count("tool_call") == 2
    assert a["usage_today"]["request"] == 1
    b = c.get("/product/analyst/audit", headers=h(api["cop"])).json()
    assert [x["kind"] for x in b["records"]] == ["tool_call", "question"]
    # Intelligence governance is visible to Tiva operators only.
    assert c.get("/admin/intelligence/status", headers=h(api["op"])).status_code == 403
    st = c.get("/admin/intelligence/status", headers=h(api["admin"]))
    assert st.status_code == 200 and st.json()["approvers_configured"] is False
    # A model decision without a registered approver's signature is refused.
    bad = c.post("/admin/intelligence/models/federation.x@0.1.0/decision",
                 json={"decision": "approve", "token": {"approver": "me"}, "signature": "0" * 128, "reason": "auto"},
                 headers=h(api["admin"], "md1"))
    assert bad.status_code in (403, 409)


def test_an_integration_credential_can_ask_the_pre_trade_check_and_nothing_else(api) -> None:
    c = api["c"]
    with api["db"].transaction("*") as conn:
        kid, key = issue_key(conn, "sbx", "client", "custodian", PEPPER, "test", person="test-custodian")
    g = c.post(f"/admin/product/tenants/sbx/keys/{kid}/roles", json={"product_role": "integration"},
               headers=h(api["admin"], "grant-integ"))
    assert g.status_code in (200, 201), g.text
    r = c.post("/product/integrations/custodian-x/pre-trade-check", json={"custody_account": "SIM:nobody",
                                                                          "sell": [{"symbol": "S0", "quantity": 5}]},
               headers=h(key, "ptc-1"))
    assert r.status_code == 200 and r.json()["allowed"] is True, r.text
    assert c.get("/product/loans", headers=h(key)).status_code == 403
    assert c.post("/product/integrations/custodian-x/pre-trade-check", json={"custody_account": "SIM:x"},
                  headers=h(key, "ptc-2")).status_code == 422                      # no legs
    assert c.post("/product/integrations/custodian-x/pre-trade-check", json={"custody_account": "SIM:nobody",
                                                                            "sell": [{"symbol": "S0", "quantity": 5}]},
                  headers=h(api["op"], "ptc-3")).status_code == 403                # operators cannot
