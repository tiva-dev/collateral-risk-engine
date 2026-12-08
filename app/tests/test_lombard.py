"""Lombard, the client product: served as static files at /lombard with its own CSP, no
authentication for the files themselves (data comes from /product with the institution's
key), and the loan list carries what a loan book needs without loading every loan."""

from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path

import pytest

from app.product import service as S
from app.tests.test_product import POLICY, _run_jobs, as_, env  # noqa: F401

LOMBARD = Path(__file__).resolve().parents[1] / "platform" / "lombard"


def test_lombard_files_present_and_self_contained() -> None:
    index = (LOMBARD / "index.html").read_text()
    assert 'src="js/main.js"' in index and "lombard.css" in index
    for name in ("main.js", "api.js", "ui.js", "preview.js"):
        assert (LOMBARD / "js" / name).is_file()
    views = {p.stem for p in (LOMBARD / "js" / "views").glob("*.js")}
    assert {"signin", "overview", "originate", "decision", "loans", "loan", "calls", "stress", "policies",
            "integrations", "settings", "common"} <= views
    # No inline scripts (the CSP allows script-src 'self' only) and no external script hosts.
    assert "<script>" not in index and "http://" not in index
    for js in (LOMBARD / "js").rglob("*.js"):
        text = js.read_text()
        assert "eval(" not in text and "new Function" not in text, js.name
        assert "localStorage.setItem(\"lombard.session" not in text, js.name  # keys stay in sessionStorage


def test_lombard_served_with_csp(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    # create_app wires the platform into module-level routes; restore them after this test
    # (as test_console_auth does) so later tests of the original app are unaffected.
    from app.api import routes as engine_routes
    for attr in ("audit_logger", "monitoring_service", "monitoring_event_repo"):
        monkeypatch.setattr(engine_routes, attr, getattr(engine_routes, attr, None), raising=False)
    for obj in (engine_routes.engine, engine_routes.lifecycle_engine):
        monkeypatch.setattr(obj, "audit_logger", getattr(obj, "audit_logger", None), raising=False)

    from app.platform.app import create_app
    from app.platform.db import Database
    from app.platform.schema import migrate
    from app.platform.settings import PlatformSettings

    tmp = tempfile.TemporaryDirectory()
    db = Database(f"sqlite:///{Path(tmp.name) / 'cri.sqlite3'}")
    migrate(db)
    s = PlatformSettings(environment="test", role="api", database_url=db.url, api_key_pepper="test-pepper-0123456789",
                         lending_permitted=False, execution_permitted=False, webhook_allow_http=False)
    c = TestClient(create_app(s, db))
    r = c.get("/lombard/")
    assert r.status_code == 200 and "Lombard" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "https://fonts.gstatic.com" in csp
    assert r.headers["x-frame-options"] == "DENY"
    js = c.get("/lombard/js/main.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    # The product API itself still needs a key.
    assert c.get("/product/loans").status_code == 401
    db.close()
    tmp.cleanup()


def test_loan_list_carries_borrower_and_monitoring_summary(env) -> None:  # noqa: F811
    db = env["db"]
    with as_(env, "op"):
        S.create_policy("margin", POLICY)
    from app.platform.context import Principal, reset_principal, set_principal
    with db.transaction("*"):
        t = set_principal(Principal("tiva", "admin", "admin", "internal"))
        try:
            S.grant_role("sbx", env["keys"]["ap1"].key_id, "approver", "admin:test")
        finally:
            reset_principal(t)
    with as_(env, "ap1"):
        S.approve_policy("margin", 1, "approved for sandbox testing")
    with as_(env, "op"):
        S.set_clock("NGX", date(2026, 2, 2))
        pf = S.create_portfolio("pf-1", "Borrower One", "NGX", [{"symbol": "S0", "quantity": 400000.0}])
        S.propose_loan("loan-1", "pf-1", "margin", 0.2 * pf["valuation"]["securities_value"])
    _run_jobs(env)
    with as_(env, "op"):
        offer = S.list_loans()[0]
        assert offer["borrower_ref"] == "Borrower One" and "body" not in offer
        assert offer["summary"]["ltv"] is None and offer["summary"]["collateral_value"] > 0
        a = S.loan_view("loan-1")["assessment"]
        S.book_loan("loan-1", a["recommended_amount"], "booking for the list test")
        S.advance_clock("NGX", 1)
        S.monitor_loan("loan-1")
        row = S.list_loans("active")[0]
        sm = row["summary"]
        assert 0 < sm["ltv"] < sm["call_ltv"] < 1
        assert sm["debt"] > 0 and sm["fall_to_call"] > 0 and sm["stage_label"] == "performing"
        assert set(sm["p_call_within"]) >= {"5", "21"}


def test_stress_test_cost_is_quoted_before_a_run(env) -> None:  # noqa: F811
    with as_(env, "op"):
        active = S.list_loans("active")
        assert active, "the loan list test books a loan first"
        q = S.stress_test_cost(active[0]["loan_id"])
        assert q["credits"] >= 1 and q["credit_balance"] >= 0 and q["affordable"] == (q["credit_balance"] >= q["credits"])


def _booked(env, policy_id: str, body: dict, loan_id: str, pf_id: str) -> None:  # noqa: F811
    from app.platform.context import Principal, reset_principal, set_principal
    db = env["db"]
    with as_(env, "op"):
        S.create_policy(policy_id, body)
    with db.transaction("*"):
        t = set_principal(Principal("tiva", "admin", "admin", "internal"))
        try:
            S.grant_role("sbx", env["keys"]["ap1"].key_id, "approver", "admin:test")
        finally:
            reset_principal(t)
    with as_(env, "ap1"):
        S.approve_policy(policy_id, 1, "approved for sandbox testing")
    with as_(env, "op"):
        if S.clock("NGX") < date(2026, 2, 2):
            S.set_clock("NGX", date(2026, 2, 2))
        pf = S.create_portfolio(pf_id, f"Borrower {pf_id}", "NGX", [{"symbol": "S0", "quantity": 400000.0},
                                                                    {"symbol": "S1", "quantity": 200000.0}])
        S.propose_loan(loan_id, pf_id, policy_id, 0.2 * pf["valuation"]["securities_value"])
    _run_jobs(env)
    with as_(env, "op"):
        a = S.loan_view(loan_id)["assessment"]
        S.book_loan(loan_id, a["recommended_amount"], "booking for the lombard test")


def test_automatic_approval_releases_a_ready_sale_and_history_and_collateral(env) -> None:  # noqa: F811
    body = {**POLICY, "recovery": {**POLICY["recovery"], "approvals_required": 0}}
    assert S.validate_policy(body)["recovery"]["approvals_required"] == 0
    _booked(env, "auto", body, "loan-auto", "pf-auto")
    with as_(env, "op"):
        S.advance_clock("NGX", 1)
        S.monitor_loan("loan-auto")
        nxt = S.session_after("NGX", S.clock("NGX"), 1)
        for sym in ("S0", "S1"):
            S.create_overlay("NGX", sym, nxt, 0.45, "simulated fall for the automatic release test")
        S.advance_clock("NGX", 1)
        S.monitor_loan("loan-auto")
    _run_jobs(env)
    with as_(env, "op"):
        recs = [r for r in S.list_recommendations(None) if r["loan_id"] == "loan-auto" and r["kind"] in S.RECOVERY_KINDS]
        assert recs and recs[0]["approvals_required"] == 0
        assert recs[0]["status"] in ("approved", "executed")
        assert recs[0]["approvals"][0]["actor"] == "policy:automatic"
        if recs[0]["status"] == "approved":
            assert S.loan_view("loan-auto")["state"] == "in_recovery"
        hist = S.loan_history("loan-auto")["points"]
        assert len(hist) >= 2 and hist[-1]["ltv"] > hist[0]["ltv"] > 0
        col = S.collateral_detail("loan-auto")
        assert {h["symbol"] for h in col["holdings"]} == {"S0", "S1"}
        assert all(h["value"] > 0 and h["change"] is not None for h in col["holdings"])


def test_alpaca_end_is_never_within_the_sip_embargo() -> None:
    from datetime import UTC, date, datetime

    from app.historical_data.alpaca import sip_safe_end
    # 22:40 UTC on Thu 3 Dec: the end of 3 Dec in New York is still ahead -> a timestamp.
    assert sip_safe_end(date(2026, 12, 3), datetime(2026, 12, 3, 22, 40, tzinfo=UTC)) == "2026-12-03T22:24:00Z"
    # 03:48 UTC on Fri 5 Dec for the session of 4 Dec: still before midnight in New York.
    assert sip_safe_end(date(2026, 12, 4), datetime(2026, 12, 5, 3, 48, tzinfo=UTC)).startswith("2026-12-05T03:32")
    # Late morning the next day: a plain date.
    assert sip_safe_end(date(2026, 12, 3), datetime(2026, 12, 4, 11, 14, tzinfo=UTC)) == "2026-12-03"


def test_ask_lombard_uses_credits(env) -> None:  # noqa: F811
    from app.product import credits as CR
    assert CR.assistant_price(0.0046) == 1 and CR.assistant_price(0.29) == 3 and CR.assistant_price(None) == 1
    with as_(env, "op"):
        bal = S.credit_balance()["balance"]
        if bal < 1:
            with pytest.raises(S.InsufficientCredits):
                S.assistant_precheck()
    from app.platform.context import Principal, reset_principal, set_principal
    with env["db"].transaction("*"):
        t = set_principal(Principal("tiva", "admin", "admin", "internal"))
        try:
            S.grant_credits("sbx", 5, "grant", "assistant test", None, "admin:test")
        finally:
            reset_principal(t)
    with as_(env, "op"):
        before = S.assistant_precheck()
        held = S.charge_assistant(0.5, "needs_review", "q1")
        assert held == {"credits_used": 0, "credit_balance": before}
        got = S.charge_assistant(0.21, "answered", "q2")
        assert got["credits_used"] == 3 and got["credit_balance"] == before - 3
        assert S.credit_balance()["entries"][0]["reason"] == "Ask Lombard question"


def _admin(env):  # noqa: F811
    from contextlib import contextmanager

    from app.platform.context import Principal, reset_principal, set_principal

    @contextmanager
    def cm():
        with env["db"].transaction("*"):
            t = set_principal(Principal("tiva", "admin", "admin", "internal"))
            try:
                yield
            finally:
                reset_principal(t)
    return cm()


def test_plans_billing_statement_and_credit_use(env) -> None:  # noqa: F811
    """Plans (8 Dec): assessments and checks use credits on a plan, billed after use; the
    statement charges origination once per booked loan (capped) and monitoring on the daily
    outstanding balance; Newcomer pauses new lending after 90 days; the plan sets the fastest
    recalculation."""
    from datetime import UTC, datetime, timedelta

    from app.product import billing as BL
    today = datetime.now(UTC).date()
    with _admin(env):
        with pytest.raises(S.ProductError):
            S.set_plan("sbx", "newcomer", "annual", None, None, None, "newcomer is monthly only", "admin:test")
        S.set_plan("sbx", "newcomer", "monthly", today.isoformat(), 1500.0, None, "evaluation for the test",
                   "admin:test")
    with as_(env, "op"):
        assert S.subscription()["plan"] == "newcomer"
        with pytest.raises(S.ProductError):
            S.create_policy("fast", {**POLICY, "monitoring_cadence": {"interval_minutes": 5}})
    _booked(env, "billed", POLICY, "loan-billed", "pf-billed")
    with as_(env, "op"):
        S.monitor_loan("loan-billed")
        out = S.check_now("loan-billed")
        assert out.get("credits_used") == 1
        q = S.stress_test_cost("loan-billed")
        assert q["affordable"] and q["billed_after_use"]
        view = S.billing_view()
        st = view["statement"]
        assert st["plan"] == "Newcomer" and st["commitment_usd"] == 0.0
        lines = [x for x in st["usage"]["origination"]["lines"] if x["loan_id"] == "loan-billed"]
        assert lines and lines[0]["currency"] == "NGN"
        assert lines[0]["fee_usd"] == pytest.approx(min(lines[0]["amount"] / 1500.0 * 0.001, 50.0))
        assert st["usage"]["monitoring"]["fee_usd"] > 0
        used = st["usage"]["credits"]["used"]
        assert used >= 2                    # the assessment and the check
        assert st["invoice_usd"] == pytest.approx(st["usage"]["usage_usd"])
        assert view["subscription"]["ends_on"] == (today + timedelta(days=90)).isoformat()
    # Annual Standard: the commitment upfront in the first month, nothing more below it.
    with _admin(env):
        S.set_plan("sbx", "standard", "annual", today.replace(day=1).isoformat(), 1500.0, None,
                   "annual standard for the test", "admin:test")
    with as_(env, "op"):
        st = S.billing_view()["statement"]
        assert st["upfront_usd"] == 5000.0 and st["overage_usd"] == 0.0 and st["invoice_usd"] == 5000.0
    # An expired Newcomer pauses new assessments but not monitoring.
    with _admin(env):
        S.set_plan("sbx", "newcomer", "monthly", (today - timedelta(days=91)).isoformat(), 1500.0, None,
                   "expired evaluation for the test", "admin:test")
    with as_(env, "op"):
        with pytest.raises(S.Conflict):
            S.propose_loan("loan-after", "pf-billed", "billed", 1.0)
        assert BL.interval_minutes(S.subscription(), 5) == 15


def test_what_if_scenarios_over_the_book(env) -> None:  # noqa: F811
    """Any what-if is a structured scenario: stated shocks (most specific wins, via beta for
    market-wide moves), historical windows (own move, else sector or market proxy) and volume
    shocks, evaluated read-only by the monitor on every loan in scope."""
    from app.product import scenarios as SC
    from app.product.service import ProductError
    # Specificity: a symbol beats a tag, a tag beats a market, a market beats all.
    shocks = [{"change": -0.1}, {"market": "US", "change": -0.2}, {"tag": "ai", "change": -0.5},
              {"symbol": "NVDA", "change": -0.6}]
    assert SC._pick(shocks, "US", "NVDA")["change"] == -0.6
    assert SC._pick(shocks, "US", "MSFT")["change"] == -0.5
    assert SC._pick(shocks, "US", "XOM")["change"] == -0.2
    assert SC._pick(shocks, "NGX", "GTCO")["change"] == -0.1
    with pytest.raises(SC.ScenarioError):
        SC.validate({"name": "x", "price_shocks": [{"symbol": "NVDA", "change": -0.3, "via": "beta"}]})
    with pytest.raises(SC.ScenarioError):
        SC.validate({"name": "empty"})
    with as_(env, "op"):
        assert S.list_loans("active"), "the loan list test books a loan first"
        before = {r["loan_id"]: r["summary"] for r in S.list_loans("active")}
        r = S.run_scenario({"name": "NGX falls 40%", "price_shocks": [{"market": "NGX", "change": -0.4}]})
        assert r["label"].startswith("HYPOTHETICAL") and r["loans_evaluated"] == r["loans_in_scope"] >= 1
        x = r["loans"][0]
        assert x["stressed"]["ltv"] > x["base"]["ltv"]
        assert x["stressed"]["collateral_value"] == pytest.approx(0.6 * x["base"]["collateral_value"], rel=0.02)
        assert all(m["basis"] == "stated shock" for m in r["applied_moves"]["NGX"])
        assert r["totals_by_market"]["NGX"]["loans"] == r["loans_evaluated"]
        # Market-wide move through measured betas, plus a liquidity collapse.
        rb = S.run_scenario({"name": "beta", "price_shocks": [{"market": "NGX", "change": -0.3, "via": "beta"}],
                             "volume_change": -0.8})
        assert all("beta" in m["basis"] and m["volume_change"] == -0.8 for m in rb["applied_moves"]["NGX"])
        # A historical window inside the data replays each holding's own move.
        rh = S.run_scenario({"name": "replay", "historical": {"start": "2024-06-03", "end": "2024-09-30"}})
        assert all(m["basis"].startswith("historical") for m in rh["applied_moves"]["NGX"])
        # A window before the data says so (the assistant then states shocks instead).
        r0 = S.run_scenario({"name": "2008", "historical": {"start": "2008-09-12", "end": "2009-03-09"}})
        assert any("starts on" in n for n in r0["notes"])
        with pytest.raises(ProductError):
            S.run_scenario({"name": "bad", "price_shocks": [{"change": -2}]})
        # Segments: one loan, a borrower, a collateral segment, an LTV range.
        one = x["loan_id"]
        r1 = S.run_scenario({"name": "one", "scope": {"loan_ids": [one]}, "price_shocks": [{"change": -0.2}]})
        assert [y["loan_id"] for y in r1["loans"]] == [one]
        rb2 = S.run_scenario({"name": "borrower", "scope": {"borrowers": [x["borrower"]]},
                              "price_shocks": [{"change": -0.2}]})
        assert {y["borrower"] for y in rb2["loans"]} == {x["borrower"]}
        rs = S.run_scenario({"name": "S1 holders", "scope": {"collateral": {"symbols": ["S1"], "min_share": 0.01}},
                             "price_shocks": [{"symbol": "S1", "change": -0.5}]})
        assert rs["loans"] and all(0.01 <= y["segment_collateral_share"] < 1 for y in rs["loans"])
        assert S.run_scenario({"name": "none", "scope": {"min_ltv": 4.9},
                               "price_shocks": [{"change": -0.2}]})["loans_evaluated"] == 0
        # Read-only: nothing about the loans changed.
        assert {r_["loan_id"]: r_["summary"] for r_ in S.list_loans("active")} == before
