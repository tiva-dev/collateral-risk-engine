"""Institutional product API (``/product/...``) and its internal worker endpoints."""

from __future__ import annotations

import time
from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.platform.context import (
    Principal,
    require_principal,
    reset_principal,
    set_principal,
)
from app.platform.db import current_connection
from app.product import scope
from app.product import service as S

ID = r"^[A-Za-z0-9._-]{1,80}$"


class AnalystIn(BaseModel):
    question: str = Field(min_length=3, max_length=2000)


class InviteIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=120)
    access: str = Field(pattern=r"^(viewer|operator|approver)$")


class InviteDecisionIn(BaseModel):
    confirm: bool


class PolicyIn(BaseModel):
    policy_id: str = Field(pattern=ID)
    body: dict[str, Any]


class Reason(BaseModel):
    reason: str = Field(min_length=10, max_length=1000)


class Holding(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    quantity: float = Field(gt=0)


class PortfolioIn(BaseModel):
    portfolio_id: str = Field(pattern=ID)
    borrower_ref: str = Field(min_length=1, max_length=120)
    market: str
    holdings: list[Holding]
    cash: float = Field(default=0.0, ge=0)


class PortfolioUpdate(BaseModel):
    holdings: list[Holding]
    cash: float = Field(default=0.0, ge=0)


class LoanIn(BaseModel):
    loan_id: str = Field(pattern=ID)
    portfolio_id: str = Field(pattern=ID)
    policy_id: str = Field(pattern=ID)
    requested_amount: float | None = Field(default=None, gt=0)


class ReasonIn(BaseModel):
    reason: str = Field(min_length=10, max_length=1000)


class BookIn(BaseModel):
    amount: float = Field(gt=0)
    reason: str = Field(min_length=10, max_length=1000)


class PaymentIn(BaseModel):
    amount: float = Field(gt=0)
    reason: str = Field(min_length=10, max_length=1000)


class TransactionIn(BaseModel):
    kind: str = Field(pattern=r"^(initial_drawdown|drawdown|repayment|collateral_addition|collateral_withdrawal|"
                              r"substitution|release|portfolio_trade|transfer|refinancing|resizing)$")
    params: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=10, max_length=500)


class DecisionIn(BaseModel):
    approve: bool
    reason: str = Field(min_length=10, max_length=1000)


class ClockIn(BaseModel):
    market: str
    as_of: date


class AdvanceIn(BaseModel):
    market: str
    sessions: int = Field(ge=1, le=63)


class OverlayIn(BaseModel):
    market: str
    symbol: str
    effective_on: date
    multiplier: float = Field(ge=0.05, le=5.0)
    reason: str = Field(min_length=10, max_length=1000)


class BarsIn(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    bars: list[dict[str, Any]] = Field(min_length=1, max_length=5000)


class DataSourceIn(BaseModel):
    market: str = Field(min_length=2, max_length=8)
    data_type: str = Field(min_length=2, max_length=8)
    source: str = Field(min_length=3, max_length=40)
    fallback: bool = True
    label: str | None = Field(default=None, max_length=120)
    reason: str | None = Field(default=None, max_length=500)


class FxIn(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    rates: list[dict[str, Any]] = Field(min_length=1, max_length=5000)


class QuotesIn(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    quotes: list[dict[str, Any]] = Field(min_length=1, max_length=5000)


class RoleIn(BaseModel):
    product_role: str = "approver"


class WhatIfIn(BaseModel):
    ltvs: list[float] = Field(min_length=1, max_length=12)


class PlanIn(BaseModel):
    plan: str = Field(pattern="^(newcomer|standard|growth|enterprise)$")
    billing_cycle: str = Field(default="monthly", pattern="^(monthly|annual)$")
    started_on: str | None = Field(default=None, max_length=10)
    ngn_per_usd: float | None = None
    overrides: dict[str, float] | None = None
    reason: str = Field(min_length=10, max_length=1000)


class CreditsIn(BaseModel):
    credits: float
    kind: str = Field(pattern="^(grant|purchase|adjustment)$")
    reason: str = Field(min_length=10, max_length=1000)
    reference: str | None = Field(default=None, max_length=200)


def _is_integration() -> bool:
    try:
        p = require_principal()
    except Exception:  # noqa: BLE001 - no principal: the route's own checks apply
        return False
    if p.role != "client":
        return False
    try:
        return "integration" in S.roles(p)
    except Exception:  # noqa: BLE001 - no connection in this context: the service checks apply
        return False


def _call(fn: Any, *a: Any, **k: Any) -> Any:
    try:
        if fn not in (S.ingest_external_event, S.pre_trade_check) and _is_integration():
            # F45: an integration credential (custodian/broker adapter) only submits events and
            # asks the pre-trade check (9 Dec 2026).
            raise S.Forbidden("an integration credential can only submit external events and pre-trade checks")
        return fn(*a, **k)
    except S.ProductError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


def build_product_router(platform: Any) -> APIRouter:
    r = APIRouter(prefix="/product", tags=["product"])

    def _start(job: dict[str, Any] | None) -> dict[str, Any] | None:
        """Start a queued job on the Cloud Run job runner when configured; otherwise the
        worker sweep (/internal/product/run-pending) picks it up."""
        if not job:
            return job
        st = platform.settings
        if st.gcp_project:
            from app.platform import gcp
            try:
                # The product runner runs every queued product job (leases prevent double runs).
                op = gcp.run_job(st.gcp_project, st.gcp_region, "cri-product", None)
                job["execution"] = (op.get("metadata") or {}).get("name") or op.get("name")
            except Exception as exc:  # noqa: BLE001 - stays queued; the recurring tick starts the runner
                job["execution"] = f"not started: {type(exc).__name__}: {str(exc)[:200]}"
            from app.platform.db import current_connection
            current_connection().execute("UPDATE product_jobs SET execution=%s WHERE tenant_id=%s AND job_id=%s",
                                         (job["execution"], require_principal().tenant_id, job["job_id"]))
        return job

    @r.get("/scope")
    def get_scope() -> dict[str, Any]:
        from app.rc2.v3 import schema as SCH
        return {"scope": scope.describe(), "policy_schema": S.POLICY_SCHEMA, "input_domains": SCH.describe(),
                "engine": S.ENGINE_VERSION, "product": S.PRODUCT_VERSION}

    @r.get("/whoami")
    def whoami() -> dict[str, Any]:
        p = require_principal()
        from app.platform import console_auth as ca
        m = ca.member_for_key(current_connection(), p.tenant_id, p.key_id)
        t = current_connection().fetchone("SELECT name FROM tenants WHERE tenant_id=%s", (p.tenant_id,))
        return {"tenant_id": p.tenant_id, "tenant_kind": p.tenant_kind, "key_id": p.key_id,
                "product_roles": sorted(_call(S.roles, p)), "institution": (t or {}).get("name") or p.tenant_id,
                "person": (m or {}).get("display_name"), "email": (m or {}).get("email"),
                "signed_in_with": "google" if m else "access key"}

    @r.get("/members")
    def members() -> dict[str, Any]:
        """The institution's Lombard members (people who sign in with Google) and their access."""
        from app.platform import console_auth as ca
        p = require_principal()
        return {"members": ca.list_members(current_connection(), p.tenant_id)}

    def _approver() -> Principal:
        p = require_principal()
        if "approver" not in _call(S.roles, p):
            raise HTTPException(403, "the approver product role is required")
        return p

    @r.get("/members/invitations")
    def invitations() -> dict[str, Any]:
        from app.platform import console_auth as ca
        return {"invitations": ca.list_invitations(current_connection(), require_principal().tenant_id)}

    @r.post("/members/invitations", status_code=201)
    def invite(req: InviteIn) -> dict[str, Any]:
        """Invite a person (four-eyes: a different approver confirms before they can sign in)."""
        from app.platform import console_auth as ca
        p = _approver()
        try:
            return ca.invite(current_connection(), p.tenant_id, req.email, req.display_name, req.access, p.actor,
                             p.person)
        except ca.MemberError as exc:
            raise HTTPException(422, str(exc)) from exc

    @r.post("/members/invitations/{invitation_id}/decision")
    def decide_invitation(invitation_id: str, req: InviteDecisionIn) -> dict[str, Any]:
        from app.platform import console_auth as ca
        p = _approver()
        try:
            return ca.decide_invitation(current_connection(), p.tenant_id, invitation_id, req.confirm, p.actor,
                                        p.person)
        except ca.MemberError as exc:
            raise HTTPException(422, str(exc)) from exc

    @r.delete("/members/{email}")
    def remove_member(email: str) -> dict[str, Any]:
        """Remove a person: their access and sessions end at once. Not yourself."""
        from app.platform import console_auth as ca
        p = _approver()
        if p.person and p.person == f"google:{email.strip().lower()}":
            raise HTTPException(422, "you cannot remove yourself")
        try:
            return ca.remove_member(current_connection(), p.tenant_id, email, p.actor)
        except ca.MemberError as exc:
            raise HTTPException(404, str(exc)) from exc

    @r.get("/keys")
    def keys() -> dict[str, Any]:
        """The institution's access keys for integrations (never the secret)."""
        p = require_principal()
        rows = current_connection().fetchall(
            "SELECT key_id, role, label, created_at, last_used_at, revoked_at FROM api_keys WHERE tenant_id=%s AND "
            "key_hash NOT LIKE 'member-identity:%%' ORDER BY created_at", (p.tenant_id,))
        return {"keys": rows}

    # policies
    @r.post("/policies", status_code=201)
    def create_policy(req: PolicyIn) -> dict[str, Any]:
        return _call(S.create_policy, req.policy_id, req.body)

    @r.get("/policies")
    def list_policies() -> dict[str, Any]:
        return {"policies": _call(S.list_policies)}

    @r.post("/policies/{policy_id}/{version}/approve")
    def approve_policy(policy_id: str, version: int, req: Reason) -> dict[str, Any]:
        return _call(S.approve_policy, policy_id, version, req.reason)

    # portfolios
    @r.post("/portfolios", status_code=201)
    def create_portfolio(req: PortfolioIn) -> dict[str, Any]:
        # Tokenized stocks' recent prices come from Kraken's public data, which needs no key, so a
        # new portfolio is valued on them at once (stocks wait for the job runner or the feed).
        try:
            from app.platform import ingestion
            crypto = [h.model_dump() for h in req.holdings if (h.model_dump().get("market") or req.market).upper().startswith(("CRYPTO", "ALL"))]
            if crypto:
                ingestion.ensure_prices(platform.db, "CRYPTO", [{**x, "market": "CRYPTO"} for x in crypto])
        except Exception:  # noqa: BLE001, S110 - the data checks say so if a price is still stale
            pass
        return _call(S.create_portfolio, req.portfolio_id, req.borrower_ref, req.market.upper(),
                     [h.model_dump() for h in req.holdings], req.cash)

    @r.put("/portfolios/{portfolio_id}")
    def update_portfolio(portfolio_id: str, req: PortfolioUpdate) -> dict[str, Any]:
        return _call(S.update_portfolio, portfolio_id, [h.model_dump() for h in req.holdings], req.cash)

    @r.get("/portfolios")
    def list_portfolios() -> dict[str, Any]:
        return {"portfolios": _call(S.list_portfolios)}

    @r.get("/portfolios/{portfolio_id}")
    def get_portfolio(portfolio_id: str) -> dict[str, Any]:
        return _call(S.get_portfolio, portfolio_id, True)

    # loans
    @r.post("/loans", status_code=202)
    def propose(req: LoanIn) -> dict[str, Any]:
        out = _call(S.propose_loan, req.loan_id, req.portfolio_id, req.policy_id, req.requested_amount)
        out["job"] = _start(out.get("job"))
        return out

    @r.get("/loans")
    def list_loans(state: str | None = None) -> dict[str, Any]:
        return {"loans": _call(S.list_loans, state)}

    @r.get("/loans/{loan_id}")
    def get_loan(loan_id: str) -> dict[str, Any]:
        return _call(S.loan_view, loan_id)

    @r.get("/loans/{loan_id}/ledger")
    def get_ledger(loan_id: str) -> dict[str, Any]:
        _call(S.loan_view, loan_id)
        return {"loan_id": loan_id, "entries": _call(S.ledger, loan_id), "simulated": True}

    @r.get("/loans/{loan_id}/events")
    def loan_events(loan_id: str) -> dict[str, Any]:
        return {"events": _call(S.list_events, loan_id)}

    @r.post("/loans/{loan_id}/evaluate", status_code=202)
    def reevaluate(loan_id: str) -> dict[str, Any]:
        out = _call(S.reevaluate, loan_id)
        out["job"] = _start(out.get("job"))
        return out

    @r.post("/loans/{loan_id}/refresh-capacity", status_code=202)
    def refresh(loan_id: str) -> dict[str, Any]:
        out = _call(S.refresh_capacity, loan_id)
        out["job"] = _start(out.get("job"))
        return out

    @r.post("/loans/{loan_id}/what-if")
    def what_if(loan_id: str, req: WhatIfIn) -> dict[str, Any]:
        """What changes with the LTV (fall that triggers a call, chance of a call, interest, room
        for new borrowing), for this loan's collateral; nothing is stored."""
        return _call(S.what_if, loan_id, req.ltvs)

    @r.get("/loans/{loan_id}/history")
    def history(loan_id: str, limit: int = 120) -> dict[str, Any]:
        """LTV, debt and collateral value at each monitored session."""
        return _call(S.loan_history, loan_id, limit)

    @r.get("/loans/{loan_id}/collateral")
    def collateral(loan_id: str) -> dict[str, Any]:
        """Pledged holdings now: price, change, live bid/ask and value at the bid."""
        return _call(S.collateral_detail, loan_id)

    @r.get("/loans/{loan_id}/stress-test-cost")
    def stress_cost(loan_id: str) -> dict[str, Any]:
        """Credits a stress test of this loan would cost now, and the balance (shown before a run)."""
        return _call(S.stress_test_cost, loan_id)

    @r.post("/loans/{loan_id}/conditional-risk", status_code=202)
    def conditional_risk(loan_id: str) -> dict[str, Any]:
        """The full conditional lifecycle simulation for one loan, on request (under time-to-cash
        it no longer runs after every monitoring pass)."""
        out = _call(S.request_conditional_risk, loan_id)
        if out.get("job_id"):
            out["job"] = _start({"job_id": out["job_id"]})
        return out

    @r.post("/loans/{loan_id}/withdraw")
    def withdraw(loan_id: str, req: ReasonIn) -> dict[str, Any]:
        return _call(S.withdraw_loan, loan_id, req.reason)

    @r.post("/loans/{loan_id}/book")
    def book(loan_id: str, req: BookIn) -> dict[str, Any]:
        return _call(S.book_loan, loan_id, req.amount, req.reason)

    @r.post("/loans/{loan_id}/monitor")
    def monitor(loan_id: str) -> dict[str, Any]:
        out = _call(S.check_now, loan_id)
        _start_new_jobs()
        return out

    @r.post("/loans/{loan_id}/transactions", status_code=202)
    def propose_transaction(loan_id: str, req: TransactionIn) -> dict[str, Any]:
        """Successor transaction control (F27): the resulting financial state is assessed by
        the same engine as origination before the transaction can be executed."""
        out = _call(S.propose_transaction, loan_id, req.kind, req.params, req.reason)
        out["job"] = _start(out.get("job"))
        return out

    @r.post("/loans/{loan_id}/transactions/{tx_id}/execute")
    def execute_transaction(loan_id: str, tx_id: str, req: Reason) -> dict[str, Any]:
        return _call(S.execute_transaction, loan_id, tx_id, req.reason)

    @r.get("/instruments")
    def instruments(q: str = "", market: str = "ALL", limit: int = 20) -> dict[str, Any]:
        """Lombard's instruments matching a symbol or name (every market by default)."""
        return _call(S.search_instruments, q, market.upper(), max(1, min(limit, 50)))

    @r.get("/market-data/status")
    def market_data_status(market: str) -> dict[str, Any]:
        return _call(S.market_data_status, market.upper())

    @r.get("/data-sources")
    def data_sources() -> dict[str, Any]:
        """The institution's data source per market and data type (Lombard's default or its own)."""
        return _call(S.data_sources)

    @r.put("/data-sources")
    def set_data_source(req: DataSourceIn) -> dict[str, Any]:
        """Choose the source for one market and data type: lombard, client or venue:<name>."""
        return _call(S.set_data_source, req.market, req.data_type, req.source, req.fallback, req.label, req.reason)

    @r.post("/data-sources/bars", status_code=201)
    def client_bars(req: BarsIn) -> dict[str, Any]:
        """The institution's own price bars (used for its account only)."""
        return _call(S.ingest_client_bars, req.bars, req.source)

    @r.post("/data-sources/quotes", status_code=201)
    def client_quotes(req: QuotesIn) -> dict[str, Any]:
        """The institution's own live quotes (used for its account only)."""
        return _call(S.ingest_client_quotes, req.quotes, req.source)

    @r.post("/data-sources/fx", status_code=201)
    def client_fx(req: FxIn) -> dict[str, Any]:
        """The institution's own exchange rates (used for its account only)."""
        return _call(S.ingest_fx_rates, req.rates, req.source)

    @r.get("/fx")
    def fx(base: str, quote: str, on: str | None = None) -> dict[str, Any]:
        """The exchange rate from the institution's chosen source, with its source and date."""
        return _call(S.fx_rate, base, quote, on)

    @r.post("/integrations/{source}/pre-trade-check")
    def pre_trade_check(source: str, body: dict[str, Any]) -> dict[str, Any]:
        """A custodian's or broker's check before it moves pledged units (integration
        credentials only): allowed only if no lien is touched or Lombard authorised the change."""
        return _call(S.pre_trade_check, source, body)

    @r.post("/integrations/{source}/events")
    def external_event(source: str, ev: dict[str, Any]) -> dict[str, Any]:
        """Authenticated, idempotent external notification from a custodian/broker adapter
        (integration credentials only)."""
        return _call(S.ingest_external_event, source, ev)

    @r.post("/loans/{loan_id}/borrower-payment")
    def payment(loan_id: str, req: PaymentIn) -> dict[str, Any]:
        return _call(S.borrower_payment, loan_id, req.amount, req.reason)

    @r.post("/monitoring/run")
    def run_monitoring() -> dict[str, Any]:
        _call(S.require, "operator")
        out = _call(S.monitor_all)
        _start_new_jobs()
        return out

    def _start_new_jobs() -> None:
        """One runner execution serves every newly queued job of the tenant."""
        from app.platform.db import current_connection
        p = require_principal()
        new = current_connection().fetchall(
            "SELECT job_id, kind, loan_id FROM product_jobs WHERE tenant_id=%s AND status='queued' AND "
            "execution IS NULL", (p.tenant_id,))
        if new:
            started = _start(dict(new[0]))
            for j in new[1:]:
                current_connection().execute("UPDATE product_jobs SET execution=%s WHERE tenant_id=%s AND job_id=%s",
                                             ((started or {}).get("execution"), p.tenant_id, j["job_id"]))

    @r.get("/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        return _call(S.get_job, job_id)

    @r.get("/book")
    def book_summary() -> dict[str, Any]:
        return _call(S.book_summary)

    @r.get("/governance/drift")
    def drift(market: str) -> dict[str, Any]:
        """Assumption drift of the market inputs (F55): recorded for human review."""
        return _call(S.governance_drift, market.upper())

    @r.get("/book/risk")
    def book_risk(market: str, proposed_loan_id: str | None = None) -> dict[str, Any]:
        """Institution-wide risk (F30): shared liquidity, simultaneous recoveries, connected
        borrowers, concentrations, book loss distribution, incremental risk of a proposal."""
        return _call(S.book_risk, market.upper(), proposed_loan_id)

    @r.get("/policy-guide")
    def policy_guide() -> dict[str, Any]:
        """Plain-language meaning and real-price evidence of each lending-policy choice."""
        from app.product.policy_guide import guide
        return guide()

    @r.get("/credits")
    def credits() -> dict[str, Any]:
        """The institution's stress-test credit balance, recent ledger and pricing."""
        return _call(S.credit_balance)

    @r.get("/billing")
    def billing(month: str | None = None) -> dict[str, Any]:
        """The institution's plan, the month's statement (usage, commitment, amount to invoice in USD,
        excluding tax) and the plan history. No payment is processed here."""
        return _call(S.billing_view, month)

    @r.get("/events")
    def events(limit: int = 200) -> dict[str, Any]:
        return {"events": _call(S.list_events, None, limit)}

    # recommendations
    @r.get("/recommendations")
    def recommendations(status: str | None = None) -> dict[str, Any]:
        return {"recommendations": _call(S.list_recommendations, status)}

    @r.post("/recommendations/{rec_id}/decision")
    def decide(rec_id: str, req: DecisionIn) -> dict[str, Any]:
        return _call(S.decide, rec_id, req.approve, req.reason)

    # sandbox controls
    @r.get("/sandbox/clock")
    def get_clock(market: str) -> dict[str, Any]:
        m = market.upper()
        if m not in scope.SCOPE:
            raise HTTPException(422, "unknown market")
        cal = _call(S.calendar, m)
        return {"market": m, "as_of": _call(S.clock, m).isoformat(), "history_starts": cal[0].isoformat(),
                "history_ends": cal[-1].isoformat(), "simulated": require_principal().tenant_kind == "sandbox"}

    @r.put("/sandbox/clock")
    def put_clock(req: ClockIn) -> dict[str, Any]:
        return _call(S.set_clock, req.market.upper(), req.as_of)

    @r.post("/sandbox/clock/advance")
    def advance(req: AdvanceIn) -> dict[str, Any]:
        return _call(S.advance_clock, req.market.upper(), req.sessions)

    @r.post("/sandbox/market-overlays", status_code=201)
    def create_overlay(req: OverlayIn) -> dict[str, Any]:
        return _call(S.create_overlay, req.market.upper(), req.symbol, req.effective_on, req.multiplier, req.reason)

    # ------------------------------------------------------------------ Analyst
    @r.post("/analyst/ask")
    def analyst_ask(req: AnalystIn) -> dict[str, Any]:
        """Grounded, read-only investigation of the tenant's book by the CRI Analyst on the
        successor engine. Viewer role; the Analyst cannot change anything."""
        import hashlib

        from app.analyst.agent import Analyst
        from app.analyst.gateway import ToolGateway
        from app.analyst.product_tools import ProductToolset
        from app.learning.store import DbMeter, Stream
        p = require_principal()
        # Self-transacting endpoint (see SELF_TRANSACTING_PATHS): short transactions only, never
        # one held open while the LLM thinks.
        with platform.db.transaction(p.tenant_id):
            _call(S.require, "viewer")
            _call(S.assistant_precheck)
        provider = platform.analyst_provider()
        audit = Stream(platform.db, p.tenant_id, "analyst")
        gw = ToolGateway(ProductToolset(p.tenant_id, db=platform.db), p.key_id, external_provider=bool(provider.external),
                         audit_stream=audit, db_meter=DbMeter(platform.db))
        res = Analyst(provider, gw).ask(req.question)
        audit.append({"kind": "question", "principal": p.key_id,
                      "question_sha256": hashlib.sha256(req.question.encode()).hexdigest()[:16],
                      "status": res.status, "tools": [c["tool"] for c in res.tool_calls],
                      "ungrounded": len(res.ungrounded), "usage": res.usage})
        qref = hashlib.sha256(req.question.encode()).hexdigest()[:16]
        with platform.db.transaction(p.tenant_id):
            charge = _call(S.charge_assistant, (res.usage or {}).get("estimated_cost_usd"), res.status, qref)
        return {**charge, "status": res.status, "answer": res.answer, "tool_calls": res.tool_calls,
                "ungrounded": res.ungrounded, "provenance": res.provenance, "usage": res.usage,
                "read_only": True, "audit": audit.head()}

    @r.get("/analyst/audit")
    def analyst_audit(limit: int = 100) -> dict[str, Any]:
        """The tenant's persistent Analyst audit (hash chain verified on read)."""
        from app.learning.store import DbMeter, Stream
        _call(S.require, "viewer")
        p = require_principal()
        st = Stream(platform.db, p.tenant_id, "analyst")
        ev = st.events(verify=True)
        return {"tenant_id": p.tenant_id, **st.head(), "integrity": "verified", "records": ev[-max(1, min(limit, 500)):],
                "usage_today": DbMeter(platform.db).usage(p.tenant_id)}

    @r.get("/sandbox/market-overlays")
    def list_overlays() -> dict[str, Any]:
        return {"overlays": _call(S.list_overlays)}

    @r.delete("/sandbox/market-overlays/{overlay_id}")
    def delete_overlay(overlay_id: str) -> dict[str, Any]:
        return _call(S.deactivate_overlay, overlay_id)

    return r


def build_product_admin_router() -> APIRouter:
    r = APIRouter(prefix="/admin/product", tags=["product-admin"])

    @r.post("/tenants/{tenant_id}/keys/{key_id}/roles", status_code=201)
    def grant(tenant_id: str, key_id: str, req: RoleIn) -> dict[str, Any]:
        return _call(S.grant_role, tenant_id, key_id, req.product_role, require_principal().actor)

    @r.post("/tenants/{tenant_id}/credits", status_code=201)
    def add_credits(tenant_id: str, req: CreditsIn) -> dict[str, Any]:
        """Stress-test credits for an institution: a grant, a recorded purchase (with its payment
        reference; no payment is processed here) or an adjustment."""
        return _call(S.grant_credits, tenant_id, req.credits, req.kind, req.reason, req.reference,
                     require_principal().actor)

    @r.post("/tenants/{tenant_id}/plan", status_code=201)
    def set_plan(tenant_id: str, req: PlanIn) -> dict[str, Any]:
        """Put an institution on a plan (history kept; the latest applies)."""
        return _call(S.set_plan, tenant_id, req.plan, req.billing_cycle, req.started_on, req.ngn_per_usd,
                     req.overrides, req.reason, require_principal().actor)

    @r.post("/market-data/bars", status_code=201)
    def ingest_bars(req: BarsIn) -> dict[str, Any]:
        """Provider-independent ingestion of market bars (F11)."""
        return _call(S.ingest_market_bars, req.bars, req.source)

    @r.post("/market-data/fx", status_code=201)
    def ingest_fx(req: FxIn) -> dict[str, Any]:
        """Lombard's exchange rates (operations): official CBN, ECB reference and others."""
        return _call(S.ingest_fx_rates, req.rates, req.source)

    @r.post("/market-data/quotes", status_code=201)
    def ingest_quotes(req: QuotesIn) -> dict[str, Any]:
        """Live quotes (bid, ask, last; time-zoned quote times). A fresh quote is used for the
        valuation (mid) and the sale price (bid, quoted spread)."""
        return _call(S.ingest_market_quotes, req.quotes, req.source)

    return r


def run_pending(platform: Any, budget_seconds: float = 240.0) -> dict[str, Any]:
    """Run queued product jobs (and resume jobs whose lease expired) within a time budget."""
    t0 = time.perf_counter()
    out = []
    for row in S.pending_jobs(platform.db):
        if time.perf_counter() - t0 > budget_seconds:
            break
        try:
            out.append(S.run_job(platform.db, row["tenant_id"], row["job_id"], S.principal_for_job(row)))
        except Exception as exc:  # noqa: BLE001 - one job's failure must not stop the runner (10 Dec 2026)
            out.append({"job_id": row["job_id"], "status": "error", "error": f"{type(exc).__name__}: {exc}"[:500]})
    return {"jobs": out, "seconds": time.perf_counter() - t0}


def monitor_all_tenants(platform: Any, budget_seconds: float = 200.0) -> list[dict[str, Any]]:
    with platform.db.transaction("*") as conn:
        tenants = conn.fetchall("SELECT DISTINCT l.tenant_id, t.kind FROM product_loans l JOIN tenants t ON "
                                "t.tenant_id=l.tenant_id WHERE t.status='active' AND l.state IN "
                                "('active','in_recovery','settling')")
    # F50: parallel workers (Cloud Run job tasks) partition the tenants.
    tenants = [t for t in tenants if S.in_partition(t["tenant_id"])]
    out = []
    t0 = time.perf_counter()
    for t in tenants:
        left = budget_seconds - (time.perf_counter() - t0)
        if left <= 0:
            out.append({"tenant_id": t["tenant_id"], "deferred": True})
            continue
        token = set_principal(Principal(tenant_id=t["tenant_id"], role="system", key_id="product-monitor",
                                        tenant_kind=t["kind"]))
        try:
            with platform.db.transaction(t["tenant_id"]):
                out.append({"tenant_id": t["tenant_id"], "result": S.monitor_all(left)})
        except Exception as exc:  # noqa: BLE001 - one tenant's failure must not stop the rest
            out.append({"tenant_id": t["tenant_id"], "error": str(exc)[:500]})
        finally:
            reset_principal(token)
    return out


def build_product_internal_router(platform: Any) -> APIRouter:
    r = APIRouter(prefix="/internal/product")

    @r.post("/run-pending")
    def pending() -> dict[str, Any]:
        return run_pending(platform)

    @r.post("/monitor-all")
    def monitor_all() -> dict[str, Any]:
        from app.platform import controls as ctl
        with platform.db.transaction("*"):
            c = ctl.effective(platform.settings)
        if not c.get("monitoring_enabled") or not c.get("rc2_advisory_monitoring"):
            return {"skipped": "monitoring_enabled or rc2_advisory_monitoring is off"}
        return {"tenants": monitor_all_tenants(platform)}

    return r
