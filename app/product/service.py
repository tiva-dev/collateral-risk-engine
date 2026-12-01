"""Institutional product services (SRC-1). All functions run inside a tenant transaction
(``current_connection()``) with an authenticated principal in context; every state change
is recorded in the tenant's hash-chained audit trail.

Lifecycle of a loan:
  proposed -> evaluating -> evaluated | declined -> active (simulated booking, sandbox only)
  -> in_recovery (approved recovery order, simulated execution) -> closed.

Nothing here lends, places an order or moves money: booking, sales, settlement and borrower
payments are simulated ledger entries for sandbox tenants.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.platform.audit import append_audit
from app.platform.context import Principal, require_principal
from app.platform.db import current_connection
from app.product import compute, scope

PRODUCT_VERSION = "src-1"
ENGINE_VERSION = "rc2-v0.5.0"
POLICY_SCHEMA = "rc2-v0.4.0-product-1"   # backward-compatible: v0.5.0 adds optional fields only
JOB_LEASE = timedelta(minutes=45)
MAX_JOB_ATTEMPTS = 3
CAPACITY_REFRESH_MAX_SESSIONS = 5      # Stage 1 compares with a capacity at most this old
CONDITIONAL_RISK_MAX_SESSIONS = 1      # forward-looking conditional risk: refreshed every session
STALL_SESSIONS = 10


class ProductError(Exception):
    status = 422


class NotFound(ProductError):
    status = 404


class Conflict(ProductError):
    status = 409


class Forbidden(ProductError):
    status = 403


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _dump(x: Any) -> str:
    return json.dumps(x, sort_keys=True, separators=(",", ":"), default=str)


def _load(x: Any) -> Any:
    return json.loads(x) if isinstance(x, str) and x else x


# ------------------------------------------------------------------ permissions

def roles(p: Principal | None = None) -> set[str]:
    """Product roles: viewer (every key), operator (client keys), approver (explicit grant,
    never implied by a key role). Operator views by Tiva staff are read-only."""
    p = p or require_principal()
    out = {"viewer"}
    if p.role == "client":
        out.add("operator")
    if p.role == "client":
        rows = current_connection().fetchall(
            "SELECT product_role FROM product_key_roles WHERE tenant_id=%s AND key_id=%s", (p.tenant_id, p.key_id))
        out |= {r["product_role"] for r in rows}
    return out


def require(role: str) -> Principal:
    p = require_principal()
    if role not in roles(p):
        raise Forbidden(f"the {role} product role is required")
    return p


def require_sandbox() -> Principal:
    p = require_principal()
    if p.tenant_kind != "sandbox":
        raise Forbidden("simulated booking, execution, clock and market overlays are available to sandbox tenants only")
    return p


def grant_role(tenant_id: str, key_id: str, role: str, actor: str) -> dict[str, Any]:
    if role != "approver":
        raise ProductError("product_role must be approver")
    conn = current_connection()
    k = conn.fetchone("SELECT key_id, role, revoked_at FROM api_keys WHERE tenant_id=%s AND key_id=%s",
                      (tenant_id, key_id))
    if k is None or k["revoked_at"] is not None:
        raise NotFound("active key not found for this tenant")
    if k["role"] != "client":
        raise ProductError("only tenant client keys can hold the approver role (read-only keys cannot act)")
    conn.execute("INSERT INTO product_key_roles (tenant_id, key_id, product_role, granted_by, granted_at) "
                 "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (tenant_id, key_id, product_role) DO NOTHING",
                 (tenant_id, key_id, role, actor, _now()))
    append_audit("product_role_granted", {"tenant_id": tenant_id, "key_id": key_id, "role": role}, tenant_id=tenant_id)
    return {"tenant_id": tenant_id, "key_id": key_id, "product_role": role}


# ------------------------------------------------------------------ clock and market data

def calendar(market: str) -> list[date]:
    return compute.calendar(market)


def clock(market: str, p: Principal | None = None) -> date:
    """The tenant's as-of date. Sandbox tenants run a simulated clock over the recorded
    market history (default: its last session); other tenants always see the last session."""
    p = p or require_principal()
    cal = calendar(market)
    if p.tenant_kind == "sandbox":
        r = current_connection().fetchone("SELECT as_of FROM product_clock WHERE tenant_id=%s AND market=%s",
                                          (p.tenant_id, market))
        if r:
            return date.fromisoformat(r["as_of"])
    return cal[-1]


def set_clock(market: str, as_of: date) -> dict[str, Any]:
    p = require_sandbox()
    require("operator")
    _market(market)
    cal = calendar(market)
    if as_of not in cal:
        prior = [d for d in cal if d <= as_of]
        if not prior:
            raise ProductError(f"no {market} session on or before {as_of}")
        as_of = prior[-1]
    cur = clock(market, p)
    active = current_connection().fetchone(
        "SELECT COUNT(*) AS n FROM product_loans WHERE tenant_id=%s AND market=%s AND state IN "
        "('active','in_recovery','settling')",
        (p.tenant_id, market))
    if active and int(active["n"]) and as_of < cur:
        raise Conflict("the clock cannot move backwards while loans are active")
    current_connection().execute(
        "INSERT INTO product_clock (tenant_id, market, as_of, updated_by, updated_at) VALUES (%s,%s,%s,%s,%s) "
        "ON CONFLICT (tenant_id, market) DO UPDATE SET as_of=excluded.as_of, updated_by=excluded.updated_by, "
        "updated_at=excluded.updated_at", (p.tenant_id, market, as_of.isoformat(), p.actor, _now()))
    append_audit("sandbox_clock_set", {"market": market, "as_of": as_of.isoformat(), "previous": cur.isoformat()})
    return {"market": market, "as_of": as_of.isoformat(), "simulated": True}


def advance_clock(market: str, sessions: int) -> dict[str, Any]:
    if not 1 <= sessions <= 63:
        raise ProductError("sessions must be between 1 and 63")
    p = require_sandbox()
    cal = calendar(market)
    cur = clock(market, p)
    i = cal.index(cur) if cur in cal else max(k for k, d in enumerate(cal) if d <= cur)
    if i + sessions >= len(cal):
        raise Conflict(f"the recorded {market} history ends on {cal[-1]}")
    return set_clock(market, cal[i + sessions])


def sessions_between(market: str, a: date, b: date) -> int:
    cal = calendar(market)
    return sum(1 for d in cal if a < d <= b)


def session_after(market: str, d: date, k: int) -> date:
    cal = calendar(market)
    later = [x for x in cal if x > d]
    return later[k - 1] if len(later) >= k else d + timedelta(days=math.ceil(k * 7 / 5))


def overlays(market: str) -> dict[str, list[tuple[date, float]]]:
    p = require_principal()
    if p.tenant_kind != "sandbox":
        return {}
    rows = current_connection().fetchall(
        "SELECT symbol, effective_on, multiplier FROM product_market_overlays WHERE tenant_id=%s AND market=%s "
        "AND active=1", (p.tenant_id, market))
    return compute.overlay_map(rows)


def _ov_json(ov: dict[str, list[tuple[date, float]]], symbols: list[str]) -> dict[str, list[list[Any]]]:
    return {s: [[d.isoformat(), k] for d, k in ov[s]] for s in symbols if s in ov}


def create_overlay(market: str, symbol: str, effective_on: date, multiplier: float, reason: str) -> dict[str, Any]:
    p = require_sandbox()
    require("operator")
    _market(market)
    if not (0.05 <= multiplier <= 5.0):
        raise ProductError("multiplier must be between 0.05 and 5")
    if len(reason.strip()) < 10:
        raise ProductError("a reason of at least 10 characters is required")
    sym = symbol.upper()
    if sym not in _symbols(market):
        raise ProductError(f"{sym} is not in the {market} market data")
    oid = _id("ovl")
    current_connection().execute(
        "INSERT INTO product_market_overlays (tenant_id, overlay_id, market, symbol, effective_on, multiplier, reason, "
        "active, created_by, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,1,%s,%s)",
        (p.tenant_id, oid, market, sym, effective_on.isoformat(), multiplier, reason, p.actor, _now()))
    append_audit("sandbox_market_overlay_created", {"overlay_id": oid, "market": market, "symbol": sym,
                                                    "effective_on": effective_on.isoformat(), "multiplier": multiplier,
                                                    "reason": reason})
    return {"overlay_id": oid, "market": market, "symbol": sym, "effective_on": effective_on.isoformat(),
            "multiplier": multiplier, "label": "SANDBOX SIMULATION: prices are hypothetical, never evidence"}


def list_overlays() -> list[dict[str, Any]]:
    p = require_principal()
    return current_connection().fetchall(
        "SELECT overlay_id, market, symbol, effective_on, multiplier, reason, active, created_by, created_at "
        "FROM product_market_overlays WHERE tenant_id=%s ORDER BY created_at", (p.tenant_id,))


def deactivate_overlay(overlay_id: str) -> dict[str, Any]:
    p = require_sandbox()
    require("operator")
    cur = current_connection().execute(
        "UPDATE product_market_overlays SET active=0 WHERE tenant_id=%s AND overlay_id=%s AND active=1",
        (p.tenant_id, overlay_id))
    if not cur.rowcount:
        raise NotFound("active overlay not found")
    append_audit("sandbox_market_overlay_deactivated", {"overlay_id": overlay_id})
    return {"overlay_id": overlay_id, "active": False}


def _market(market: str) -> None:
    if market not in scope.SCOPE:
        raise ProductError(f"market must be one of {sorted(scope.SCOPE)}")


def _symbols(market: str) -> set[str]:
    from app.lab.data import dataset
    return set(dataset(market)["bars"])


# ------------------------------------------------------------------ policies

_POLICY_KEYS = {"label", "market", "lender_policy", "contract", "monitoring", "borrower", "economics", "appetite",
                "simulation", "recovery", "allow_partial_collateral", "institutional_restrictions",
                "monitoring_cadence"}


def validate_policy(body: dict[str, Any]) -> dict[str, Any]:
    """Validate a v0.4.0 product lending policy; returns the normalised body. Every field is
    checked against its declared domain (``app.rc2.v3.schema``) and the supported scope."""
    from app.lab.service import LabDataError, parse_contract, parse_policy
    from app.rc2.v3 import schema as SCH
    bad = sorted(set(body) - _POLICY_KEYS)
    if bad:
        raise ProductError(f"unknown policy fields: {bad}")
    market = str(body.get("market", "")).upper()
    _market(market)
    try:
        c = parse_contract(dict(body.get("contract") or {}), market)
        parse_policy(dict(body.get("lender_policy") or {}))
        mon = SCH.policy(body.get("monitoring"), admissible=True)
        SCH.borrower(body.get("borrower"))
        SCH.economics(body.get("economics"))
        SCH.appetite(body.get("appetite"))
    except (LabDataError, SCH.InputError, ValueError, TypeError) as exc:
        raise ProductError(str(exc)) from exc
    ap_in = dict(body.get("appetite") or {})
    if "expected_loss_lifetime" not in ap_in or "p_first_call_5_sessions" not in ap_in:
        # The research references (10 bp lifetime expected loss, 5% five-session first-call
        # probability) are not universal appetites: an institution states its own, explicitly
        # (null switches a constraint off).
        raise ProductError("appetite.expected_loss_lifetime and appetite.p_first_call_5_sessions must be stated "
                           "explicitly by the institution (use null to switch a constraint off); research "
                           "references are not applied by default")
    if mon.monitoring != "cri":
        raise ProductError("the product supports the approved CRI monitoring policy only (monitoring.monitoring=cri); "
                           "comparators are research references")
    try:
        restr = scope.validate_restrictions(body.get("institutional_restrictions"))
    except ValueError as exc:
        raise ProductError(str(exc)) from exc
    reasons = scope.check(market, [], None, c.to_dict())
    if reasons:
        raise ProductError("out of the supported scope: " + "; ".join(reasons))
    sim = dict(body.get("simulation") or {})
    bad = sorted(set(sim) - {"paths", "seed", "surface_paths", "comparators"})
    if bad:
        raise ProductError(f"unknown simulation fields: {bad}")
    for k, lo, hi in (("paths", 400, 2000), ("surface_paths", 300, 2000), ("seed", 0, 2**62)):
        if k in sim:
            v = sim[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v) or not lo <= v <= hi:
                raise ProductError(f"simulation.{k} must be a whole number between {lo} and {hi}")
            sim[k] = int(v)
    if "comparators" in sim and not isinstance(sim["comparators"], bool):
        raise ProductError("simulation.comparators must be true or false")
    cad = body.get("monitoring_cadence")
    if cad is not None and (not isinstance(cad, dict) or set(cad) - {"interval_minutes"}
                            or isinstance(cad.get("interval_minutes"), bool)
                            or cad.get("interval_minutes") not in (1, 5, 15)):
        raise ProductError("monitoring_cadence.interval_minutes must be 1, 5 or 15")
    rec = dict(body.get("recovery") or {})
    bad = sorted(set(rec) - {"approvals_required", "borrower_cures_calls", "borrower_at_maturity"})
    if bad:
        raise ProductError(f"unknown recovery fields: {bad}")
    ar = rec.get("approvals_required", 2)
    if isinstance(ar, bool) or not isinstance(ar, int) or not 2 <= ar <= 3:
        raise ProductError("recovery.approvals_required must be 2 or 3 (four-eyes at least)")
    rec["approvals_required"] = ar
    for k, allowed in (("borrower_cures_calls", (True, False)), ("borrower_at_maturity", ("repay", "default"))):
        if k in rec and rec[k] not in allowed:
            raise ProductError(f"recovery.{k} must be one of {list(allowed)}")
    if "allow_partial_collateral" in body and not isinstance(body["allow_partial_collateral"], bool):
        raise ProductError("allow_partial_collateral must be true or false")
    rec.setdefault("borrower_cures_calls", False)
    rec.setdefault("borrower_at_maturity", "repay")
    out = {**{k: v for k, v in body.items() if k in _POLICY_KEYS}, "market": market, "simulation": sim,
           "recovery": rec, "schema": POLICY_SCHEMA, "contract": c.to_dict()}
    if restr:
        out["institutional_restrictions"] = restr
    return out


def create_policy(policy_id: str, body: dict[str, Any]) -> dict[str, Any]:
    p = require("operator")
    norm = validate_policy(body)
    conn = current_connection()
    conn.advisory_lock(f"policy:{p.tenant_id}:{policy_id}")
    row = conn.fetchone("SELECT MAX(version) AS v FROM lending_policies WHERE tenant_id=%s AND policy_id=%s",
                        (p.tenant_id, policy_id))
    version = int(row["v"] or 0) + 1 if row else 1
    text = _dump(norm)
    digest = hashlib.sha256(text.encode()).hexdigest()
    conn.execute("INSERT INTO lending_policies (tenant_id, policy_id, version, body, body_sha256, status, created_by, "
                 "created_at) VALUES (%s,%s,%s,%s,%s,'draft',%s,%s)",
                 (p.tenant_id, policy_id, version, text, digest, p.actor, _now()))
    append_audit("product_policy_version_created", {"policy_id": policy_id, "version": version, "body_sha256": digest})
    return {"policy_id": policy_id, "version": version, "status": "draft", "body_sha256": digest, "body": norm}


def approve_policy(policy_id: str, version: int, reason: str) -> dict[str, Any]:
    p = require("approver")
    if len(reason.strip()) < 10:
        raise ProductError("approval needs a reason of at least 10 characters")
    conn = current_connection()
    row = conn.fetchone("SELECT status, created_by, body FROM lending_policies WHERE tenant_id=%s AND policy_id=%s "
                        "AND version=%s", (p.tenant_id, policy_id, version))
    if row is None:
        raise NotFound("policy version not found")
    if _load(row["body"]).get("schema") != POLICY_SCHEMA:
        raise Conflict("this policy version is not a product policy; create it through /product/policies")
    if row["status"] != "draft":
        raise Conflict(f"policy version is {row['status']}")
    if row["created_by"] == p.actor:
        raise Conflict("four-eyes: the author of a policy version cannot approve it")
    if not p.person:
        raise Forbidden("four-eyes approval needs a credential bound to an individual person")
    author = conn.fetchone("SELECT person_id FROM api_keys WHERE key_id=%s",
                           (str(row["created_by"]).split(":", 1)[-1],))
    if author and author.get("person_id") and author["person_id"] == p.person:
        raise Conflict("four-eyes: the same person authored this policy version (another credential)")
    now = _now()
    conn.execute("UPDATE lending_policies SET status='retired' WHERE tenant_id=%s AND policy_id=%s AND "
                 "status='approved'", (p.tenant_id, policy_id))
    conn.execute("UPDATE lending_policies SET status='approved', approved_by=%s, approved_at=%s WHERE tenant_id=%s "
                 "AND policy_id=%s AND version=%s", (p.actor, now, p.tenant_id, policy_id, version))
    append_audit("product_policy_approved", {"policy_id": policy_id, "version": version, "reason": reason})
    return {"policy_id": policy_id, "version": version, "status": "approved", "approved_by": p.actor}


def get_policy(policy_id: str, version: int | None = None, approved: bool = True) -> dict[str, Any]:
    p = require_principal()
    conn = current_connection()
    if version is None:
        row = conn.fetchone("SELECT * FROM lending_policies WHERE tenant_id=%s AND policy_id=%s AND status='approved'",
                            (p.tenant_id, policy_id))
    else:
        row = conn.fetchone("SELECT * FROM lending_policies WHERE tenant_id=%s AND policy_id=%s AND version=%s",
                            (p.tenant_id, policy_id, version))
    if row is None:
        raise NotFound("no approved version of this policy" if version is None else "policy version not found")
    if approved and row["status"] != "approved" and version is None:
        raise Conflict("policy is not approved")
    body = _load(row["body"])
    if body.get("schema") != POLICY_SCHEMA:
        raise Conflict("not a product policy")
    return {**row, "body": body}


def list_policies() -> list[dict[str, Any]]:
    p = require_principal()
    rows = current_connection().fetchall(
        "SELECT policy_id, version, status, body_sha256, created_by, created_at, approved_by, approved_at, body FROM "
        "lending_policies WHERE tenant_id=%s ORDER BY policy_id, version", (p.tenant_id,))
    return [{**r, "body": _load(r["body"])} for r in rows if _load(r["body"]).get("schema") == POLICY_SCHEMA]


# ------------------------------------------------------------------ portfolios

def create_portfolio(portfolio_id: str, borrower_ref: str, market: str, holdings: list[dict[str, Any]],
                     cash: float = 0.0) -> dict[str, Any]:
    p = require("operator")
    _market(market)
    if not holdings or len(holdings) > 12:
        raise ProductError("a portfolio holds 1 to 12 securities")
    syms = _symbols(market)
    norm, seen = [], set()
    for h in holdings:
        s = str(h.get("symbol", "")).upper()
        q = h.get("quantity")
        if s not in syms:
            raise ProductError(f"{s} is not in the {market} market data")
        if s in seen:
            raise ProductError(f"{s} appears twice")
        if isinstance(q, bool) or not isinstance(q, (int, float)) or not (q > 0 and math.isfinite(q)):
            raise ProductError(f"{s}: quantity must be a positive number")
        seen.add(s)
        norm.append({"symbol": s, "quantity": float(q)})
    if isinstance(cash, bool) or not (0 <= float(cash) < 1e13):
        raise ProductError("cash must be a non-negative number")
    conn = current_connection()
    if conn.fetchone("SELECT 1 AS x FROM product_portfolios WHERE tenant_id=%s AND portfolio_id=%s",
                     (p.tenant_id, portfolio_id)):
        raise Conflict("portfolio exists")
    conn.execute("INSERT INTO product_portfolios (tenant_id, portfolio_id, borrower_ref, market, holdings, cash, "
                 "status, created_by, created_at) VALUES (%s,%s,%s,%s,%s,%s,'active',%s,%s)",
                 (p.tenant_id, portfolio_id, borrower_ref, market, _dump(norm), float(cash), p.actor, _now()))
    from app.product import custody
    custody.register(conn, p.tenant_id, custody.account_for({"borrower_ref": borrower_ref}), norm)
    append_audit("product_portfolio_registered", {"portfolio_id": portfolio_id, "market": market,
                                                  "instruments": [h["symbol"] for h in norm]})
    return get_portfolio(portfolio_id, with_eligibility=True)


def get_portfolio(portfolio_id: str, with_eligibility: bool = False) -> dict[str, Any]:
    p = require_principal()
    r = current_connection().fetchone("SELECT * FROM product_portfolios WHERE tenant_id=%s AND portfolio_id=%s",
                                      (p.tenant_id, portfolio_id))
    if r is None:
        raise NotFound("portfolio not found")
    r["holdings"] = _load(r["holdings"])
    as_of = clock(r["market"], p)
    ov = overlays(r["market"])
    vals = compute.values(r["market"], r["holdings"], as_of, ov)
    r["valuation"] = {"as_of": as_of.isoformat(), "by_instrument": vals, "securities_value": sum(vals.values()),
                      "cash": r["cash"], "total": sum(vals.values()) + float(r["cash"]),
                      "simulated_prices": bool(_ov_json(ov, list(vals)))}
    r["loans"] = current_connection().fetchall(
        "SELECT loan_id, state, principal, recommended_amount, stage FROM product_loans WHERE tenant_id=%s AND "
        "portfolio_id=%s ORDER BY created_at", (p.tenant_id, portfolio_id))
    if with_eligibility:
        r["eligibility"] = compute.eligibility(r["market"], r["holdings"], as_of, ov)
    r["scope"] = scope.check(r["market"], r["holdings"], vals, None)
    return r


def update_portfolio(portfolio_id: str, holdings: list[dict[str, Any]], cash: float) -> dict[str, Any]:
    """Replace the holdings and cash of a portfolio whose collateral is not committed to a
    loan (an open loan's collateral changes only through simulated execution)."""
    p = require("operator")
    pf = get_portfolio(portfolio_id)
    if any(x["state"] in ("evaluating", "evaluated", "active", "in_recovery") for x in pf["loans"]):
        raise Conflict("the portfolio's collateral is committed to an open loan")
    # The registration validation, applied to the new holdings.
    syms = _symbols(pf["market"])
    norm = []
    for h in holdings:
        s = str(h.get("symbol", "")).upper()
        q = h.get("quantity")
        if s not in syms or isinstance(q, bool) or not isinstance(q, (int, float)) or not (q > 0 and math.isfinite(q)):
            raise ProductError(f"invalid holding {h}")
        norm.append({"symbol": s, "quantity": float(q)})
    if len({h["symbol"] for h in norm}) != len(norm) or not norm or len(norm) > 12:
        raise ProductError("a portfolio holds 1 to 12 distinct securities")
    _set_holdings(portfolio_id, norm, float(cash))
    append_audit("product_portfolio_updated", {"portfolio_id": portfolio_id, "instruments": [h["symbol"] for h in norm],
                                               "by": p.actor})
    return get_portfolio(portfolio_id, with_eligibility=True)


def list_portfolios() -> list[dict[str, Any]]:
    p = require_principal()
    rows = current_connection().fetchall(
        "SELECT portfolio_id, borrower_ref, market, holdings, cash, status, created_at FROM product_portfolios "
        "WHERE tenant_id=%s ORDER BY created_at", (p.tenant_id,))
    for r in rows:
        r["holdings"] = _load(r["holdings"])
    return rows


def _set_holdings(portfolio_id: str, holdings: list[dict[str, Any]], cash: float, sold: bool = False) -> None:
    """Replace a portfolio's holdings; the custody position and the open loan's liens
    follow (F28). ``sold``: the reduction left the account through a sale."""
    from app.product import custody
    p = require_principal()
    conn = current_connection()
    row = conn.fetchone("SELECT borrower_ref, holdings FROM product_portfolios WHERE tenant_id=%s AND portfolio_id=%s",
                        (p.tenant_id, portfolio_id))
    conn.execute(
        "UPDATE product_portfolios SET holdings=%s, cash=%s, version=version+1 WHERE tenant_id=%s AND portfolio_id=%s",
        (_dump(holdings), cash, p.tenant_id, portfolio_id))
    if row is not None:
        ln = conn.fetchone("SELECT loan_id FROM product_loans WHERE tenant_id=%s AND portfolio_id=%s AND state IN "
                           "('evaluating','evaluated','active','in_recovery','settling')", (p.tenant_id, portfolio_id))
        try:
            custody.sync_after_change(conn, p.tenant_id, custody.account_for(row), ln["loan_id"] if ln else None,
                                      _load(row["holdings"]), holdings, sold)
        except ValueError as exc:
            raise Conflict(str(exc)) from exc


# ------------------------------------------------------------------ events and webhooks

def emit(event_type: str, loan_id: str | None, data: dict[str, Any], severity: str = "info",
         as_of: str | None = None) -> str:
    """Record a product event and queue it for every subscribed webhook endpoint."""
    from app.platform import controls as ctl
    p = require_principal()
    conn = current_connection()
    eid = _id("pev")
    now = _now()
    sandbox = p.tenant_kind == "sandbox"
    payload = {"id": eid, "tenant_id": p.tenant_id, "type": event_type, "created_at": now, "as_of": as_of,
               "loan_id": loan_id, "data": data, "advisory_only": True, "simulated": sandbox,
               "engine": ENGINE_VERSION, "product": PRODUCT_VERSION}
    conn.execute("INSERT INTO product_events (tenant_id, event_id, loan_id, event_type, severity, as_of, body, "
                 "created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                 (p.tenant_id, eid, loan_id, event_type, severity, as_of, _dump(payload), now))
    if not ctl.get_controls().get("webhooks_enabled", True):
        return eid
    text = _dump(payload)
    created = []
    for ep in conn.fetchall("SELECT endpoint_id, event_types FROM webhook_endpoints WHERE tenant_id=%s AND active=1",
                            (p.tenant_id,)):
        types = json.loads(ep["event_types"])
        if types and event_type not in types and "*" not in types and "loan.*" not in types:
            continue
        did = "whd_" + uuid.uuid4().hex[:20]
        conn.execute("INSERT INTO webhook_deliveries (delivery_id, tenant_id, endpoint_id, event_id, payload, status, "
                     "attempts, next_attempt_at, created_at) VALUES (%s,%s,%s,%s,%s,'pending',0,%s,%s) "
                     "ON CONFLICT (endpoint_id, event_id) DO NOTHING",
                     (did, p.tenant_id, ep["endpoint_id"], eid, text, now, now))
        created.append(did)
    try:   # fast-path Cloud Tasks delivery for requests (the sweep delivers otherwise)
        from app.platform import webhooks
        pending = webhooks._pending_ids.get()
        if pending is not None:
            pending.extend(created)
    except ImportError:    # pragma: no cover - web stack absent (offline tooling)
        pass
    return eid


def list_events(loan_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    p = require_principal()
    sql = "SELECT body FROM product_events WHERE tenant_id=%s"
    args: list[Any] = [p.tenant_id]
    if loan_id:
        sql += " AND loan_id=%s"
        args.append(loan_id)
    sql += " ORDER BY created_at DESC LIMIT %s"
    args.append(max(1, min(limit, 1000)))
    return [_load(r["body"]) for r in current_connection().fetchall(sql, args)]


# ------------------------------------------------------------------ loans and jobs

def _loan(loan_id: str, lock: bool = False) -> dict[str, Any]:
    p = require_principal()
    conn = current_connection()
    if lock:
        conn.advisory_lock(f"loan:{p.tenant_id}:{loan_id}")
    r = conn.fetchone("SELECT * FROM product_loans WHERE tenant_id=%s AND loan_id=%s", (p.tenant_id, loan_id))
    if r is None:
        raise NotFound("loan not found")
    r["body"] = _load(r["body"])
    return r


_LOAN_COLUMNS = frozenset({"state", "recommended_amount", "decision_status", "principal", "opened_on", "closed_on",
                           "close_reason", "stage", "call_open", "call_opened_on", "last_monitored_on",
                           "evaluation_job_id"})


def _save(loan: dict[str, Any], **cols: Any) -> None:
    p = require_principal()
    bad = set(cols) - _LOAN_COLUMNS
    if bad:
        raise ValueError(f"not a loan column: {sorted(bad)}")
    # Column names come only from the fixed allow-list above; values are bound parameters.
    sets = "".join(f"{k}=%s, " for k in sorted(cols))
    args = [cols[k] for k in sorted(cols)]
    current_connection().execute(
        f"UPDATE product_loans SET {sets}body=%s, version=version+1, updated_at=%s "  # nosec B608
        "WHERE tenant_id=%s AND loan_id=%s", (*args, _dump(loan["body"]), _now(), p.tenant_id, loan["loan_id"]))
    loan.update(cols)


def propose_loan(loan_id: str, portfolio_id: str, policy_id: str, requested_amount: float | None) -> dict[str, Any]:
    from app.platform import controls as ctl
    p = require("operator")
    if not ctl.get_controls().get("rc2_evaluations_enabled", True):
        raise Conflict("new evaluations are disabled by the rc2_evaluations_enabled control")
    pf = get_portfolio(portfolio_id)
    if pf["status"] != "active":
        raise Conflict("portfolio is archived")
    pol = get_policy(policy_id)
    if pol["body"]["market"] != pf["market"]:
        raise ProductError("the policy and the portfolio are for different markets")
    conn = current_connection()
    if conn.fetchone("SELECT 1 AS x FROM product_loans WHERE tenant_id=%s AND loan_id=%s", (p.tenant_id, loan_id)):
        raise Conflict("loan exists")
    busy = conn.fetchone("SELECT loan_id FROM product_loans WHERE tenant_id=%s AND portfolio_id=%s AND state IN "
                         "('evaluating','evaluated','active','in_recovery')", (p.tenant_id, portfolio_id))
    if busy:
        raise Conflict(f"portfolio collateral is already committed to loan {busy['loan_id']}")
    if requested_amount is not None and (isinstance(requested_amount, bool) or not 0 < float(requested_amount) < 1e13):
        raise ProductError("requested_amount must be positive")
    from app.product import custody
    try:
        # Atomic reservation against the custody account's unencumbered quantity (F28). A
        # portfolio registered before custody records existed opens its simulated position here.
        custody.register(conn, p.tenant_id, custody.account_for(pf), pf["holdings"])
        custody.reserve(conn, p.tenant_id, custody.account_for(pf), pf["holdings"], loan_id)
    except ValueError as exc:
        raise Conflict(f"collateral is not available: {exc}") from exc
    now = _now()
    body = {"policy": pol["body"], "requested_amount": requested_amount, "evaluations": []}
    conn.execute("INSERT INTO product_loans (tenant_id, loan_id, portfolio_id, policy_id, policy_version, market, "
                 "state, requested_amount, sandbox, body, created_by, created_at, updated_at) VALUES "
                 "(%s,%s,%s,%s,%s,%s,'proposed',%s,%s,%s,%s,%s,%s)",
                 (p.tenant_id, loan_id, portfolio_id, policy_id, int(pol["version"]), pf["market"], requested_amount,
                  1 if p.tenant_kind == "sandbox" else 0, _dump(body), p.actor, now, now))
    append_audit("product_loan_proposed", {"loan_id": loan_id, "portfolio_id": portfolio_id, "policy_id": policy_id,
                                           "policy_version": int(pol["version"]), "requested_amount": requested_amount})
    job = _queue_evaluation(_loan(loan_id), purpose="origination")
    return {**loan_view(loan_id), "job": job}


def reevaluate(loan_id: str) -> dict[str, Any]:
    require("operator")
    loan = _loan(loan_id, lock=True)
    if loan["state"] not in ("evaluated", "declined"):
        raise Conflict(f"a loan in state {loan['state']} cannot be re-evaluated for origination")
    if loan["state"] == "declined":
        from app.product import custody
        pf = get_portfolio(loan["portfolio_id"])
        try:
            custody.reserve(current_connection(), require_principal().tenant_id, custody.account_for(pf),
                            pf["holdings"], loan_id)
        except ValueError as exc:
            raise Conflict(f"collateral is not available: {exc}") from exc
    return {**loan_view(loan_id), "job": _queue_evaluation(loan, purpose="origination")}


def refresh_capacity(loan_id: str) -> dict[str, Any]:
    """Re-run the origination search on the loan's current collateral at the current date:
    the warning stage then compares the obligation with a genuinely refreshed capacity."""
    require("operator")
    loan = _loan(loan_id, lock=True)
    if loan["state"] not in ("active", "in_recovery"):
        raise Conflict("capacity is refreshed for active loans")
    return {"job": _queue_evaluation(loan, purpose="capacity_refresh")}


def _queue_evaluation(loan: dict[str, Any], purpose: str) -> dict[str, Any]:
    p = require_principal()
    pf = get_portfolio(loan["portfolio_id"])
    as_of = clock(loan["market"], p)
    ov = overlays(loan["market"])
    vals = pf["valuation"]["by_instrument"]
    reasons = scope.check(loan["market"], pf["holdings"], vals, loan["body"]["policy"]["contract"],
                          restrictions=scope.institutional_restrictions(loan["body"]["policy"]))
    req = {"purpose": purpose, "loan_id": loan["loan_id"], "market": loan["market"], "holdings": pf["holdings"],
           "cash": float(pf["cash"]), "as_of": as_of.isoformat(), "policy": loan["body"]["policy"],
           "policy_id": loan["policy_id"], "policy_version": loan["policy_version"],
           "requested_amount": loan["requested_amount"] if purpose == "origination" else None,
           "overlay": _ov_json(ov, [h["symbol"] for h in pf["holdings"]]), "scope_version": scope.SCOPE_VERSION,
           "out_of_scope": reasons}
    job = create_job("evaluation", loan["loan_id"], req)
    if purpose == "origination":
        _save(loan, state="evaluating", evaluation_job_id=job["job_id"])
    return job


def _open_job(loan_id: str, kind: str, purpose: str | None = None) -> bool:
    p = require_principal()
    rows = current_connection().fetchall(
        "SELECT request FROM product_jobs WHERE tenant_id=%s AND loan_id=%s AND kind=%s AND status IN "
        "('queued','running')", (p.tenant_id, loan_id, kind))
    return any(purpose is None or _load(r["request"]).get("purpose") == purpose for r in rows)


def _conditional_risk_view(loan: dict[str, Any], as_of: date) -> dict[str, Any] | None:
    """The cached forward-looking conditional risk with its freshness and provenance."""
    cr = loan["body"].get("conditional_risk")
    if not cr:
        return None
    age = sessions_between(loan["market"], date.fromisoformat(cr["as_of"]), as_of)
    return {**cr, "age_sessions": age, "fresh": age <= CONDITIONAL_RISK_MAX_SESSIONS and not cr.get("error"),
            "label": "cached asynchronous result" + ("" if age <= CONDITIONAL_RISK_MAX_SESSIONS
                                                     else f" (STALE: {age} sessions old; refresh queued)")}


def state_fingerprint(loan_id: str) -> str:
    """Version of the loan's financial state that a result depends on (F43): the pledged
    holdings and cash, the loan's principal and pinned policy version, and every
    ledger movement other than interest accrual. A result computed against another version
    is never published as current."""
    p = require_principal()
    conn = current_connection()
    ln = conn.fetchone("SELECT loan_id, portfolio_id, state, principal, policy_id, policy_version FROM product_loans "
                       "WHERE tenant_id=%s AND loan_id=%s", (p.tenant_id, loan_id))
    if ln is None:
        return "missing"
    pf = conn.fetchone("SELECT holdings, cash FROM product_portfolios WHERE tenant_id=%s AND portfolio_id=%s",
                       (p.tenant_id, ln["portfolio_id"]))
    led = conn.fetchall("SELECT entry_id, kind, amount, settled FROM product_ledger WHERE tenant_id=%s AND loan_id=%s "
                        "AND kind <> 'interest' ORDER BY entry_id", (p.tenant_id, loan_id))
    blob = _dump({"loan": {k: ln[k] for k in ("principal", "policy_id", "policy_version")},
                  "holdings": _load(pf["holdings"]) if pf else None, "cash": (float(pf["cash"]) if pf else None),
                  "ledger": [[r["entry_id"], r["kind"], round(float(r["amount"]), 6), int(r["settled"] or 0)]
                             for r in led]})
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


def create_job(kind: str, loan_id: str | None, req: dict[str, Any]) -> dict[str, Any]:
    p = require_principal()
    jid = _id("job")
    if loan_id and "state_fingerprint" not in req:
        req = {**req, "state_fingerprint": state_fingerprint(loan_id)}
    text = _dump(req)
    current_connection().execute(
        "INSERT INTO product_jobs (tenant_id, job_id, kind, loan_id, status, request, request_sha256, engine, "
        "created_by, created_at) VALUES (%s,%s,%s,%s,'queued',%s,%s,%s,%s,%s)",
        (p.tenant_id, jid, kind, loan_id, text, hashlib.sha256(text.encode()).hexdigest(), ENGINE_VERSION, p.actor,
         _now()))
    append_audit("product_job_queued", {"job_id": jid, "kind": kind, "loan_id": loan_id})
    return {"job_id": jid, "kind": kind, "status": "queued", "loan_id": loan_id}


def get_job(job_id: str) -> dict[str, Any]:
    p = require_principal()
    r = current_connection().fetchone("SELECT * FROM product_jobs WHERE tenant_id=%s AND job_id=%s",
                                      (p.tenant_id, job_id))
    if r is None:
        raise NotFound("job not found")
    r["request"] = _load(r["request"])
    r["result"] = _load(r["result"]) if r.get("result") else None
    return r


def complete_job(job: dict[str, Any], result: dict[str, Any] | None, error: str | None,
                 fence: int | None = None) -> str:
    """Apply a finished job's result to the loan (inside the tenant transaction).

    ``fence``: the claim generation of the worker publishing (F44). Publication is
    conditional: only the worker holding the current claim of a still-running job may
    publish; a worker whose lease expired and was superseded publishes nothing. The result
    is applied to the loan only if the loan's financial state is the version the request
    was computed against (F43); otherwise it is recorded as superseded and the evaluation
    is queued again on the current state."""
    p = require_principal()
    conn = current_connection()
    if fence is not None:
        conn.advisory_lock(f"job:{p.tenant_id}:{job['job_id']}")
        cur = conn.fetchone("SELECT status, attempts FROM product_jobs WHERE tenant_id=%s AND job_id=%s",
                            (p.tenant_id, job["job_id"]))
        if cur is None or cur["status"] != "running" or int(cur["attempts"]) != int(fence):
            append_audit("product_job_publication_refused", {"job_id": job["job_id"], "fence": fence,
                                                             "current_attempt": (cur or {}).get("attempts"),
                                                             "status": (cur or {}).get("status")})
            return "superseded_worker"
    status = "failed" if error else "succeeded"
    conn.execute("UPDATE product_jobs SET status=%s, result=%s, error=%s, finished_at=%s, lease_until=NULL WHERE "
                 "tenant_id=%s AND job_id=%s", (status, _dump(result) if result is not None else None, error, _now(),
                                                p.tenant_id, job["job_id"]))
    append_audit("product_job_finished", {"job_id": job["job_id"], "status": status,
                                          "error": (error or "")[:300] or None})
    req = job["request"]
    if not job.get("loan_id"):
        return status
    loan = _loan(job["loan_id"], lock=True)
    want = req.get("state_fingerprint")
    if want and not error and want != state_fingerprint(job["loan_id"]):
        conn.execute("UPDATE product_jobs SET status='superseded' WHERE tenant_id=%s AND job_id=%s",
                     (p.tenant_id, job["job_id"]))
        emit("loan.result_superseded", loan["loan_id"], {"job_id": job["job_id"], "kind": job["kind"],
                                                        "reason": "the loan's financial state changed after the "
                                                                  "request was queued; not published as current"},
             "warning", req.get("as_of"))
        if job["kind"] == "evaluation" and loan.get("evaluation_job_id") == job["job_id"] \
                and loan["state"] == "evaluating":
            _queue_evaluation(loan, req.get("purpose") or "origination")
        return "superseded_state"
    if job["kind"] == "evaluation" and req.get("purpose") == "origination":
        if loan["evaluation_job_id"] != job["job_id"]:
            return status                            # superseded by a newer evaluation
        if error:
            _save(loan, state="declined", decision_status="FAILED")
            from app.product import custody
            custody.set_status(conn, p.tenant_id, loan["loan_id"], "released")
            emit("loan.evaluation_failed", loan["loan_id"], {"job_id": job["job_id"], "error": error[:300]}, "error",
                 req["as_of"])
            return status
        assert result is not None
        from app.platform import controls as ctl
        if not ctl.get_controls().get("rc2_evaluations_enabled", True):
            # F47: the control also governs work that was already running.
            _save(loan, state="declined", decision_status="BLOCKED_BY_CONTROL")
            from app.product import custody
            custody.set_status(conn, p.tenant_id, loan["loan_id"], "released")
            emit("loan.evaluation_blocked", loan["loan_id"], {"job_id": job["job_id"],
                                                             "control": "rc2_evaluations_enabled"}, "warning",
                 req["as_of"])
            return status
        rec = float(result.get("recommended_amount") or 0.0)
        ok = result.get("outcome") == "EVALUATED" and str(result.get("decision_status", "")).startswith("CONFIRMED") \
            and rec > 0
        loan["body"]["evaluations"] = (loan["body"].get("evaluations") or [])[-4:] + [
            {"job_id": job["job_id"], "as_of": req["as_of"], "decision_status": result.get("decision_status"),
             "recommended_amount": rec}]
        loan["body"]["assessment"] = {k: v for k, v in result.items() if k != "full"}
        _save(loan, state="evaluated" if ok else "declined", recommended_amount=rec,
              decision_status=result.get("decision_status"))
        if not ok:
            from app.product import custody
            custody.set_status(conn, p.tenant_id, loan["loan_id"], "released")
        emit("loan.evaluated", loan["loan_id"], {"job_id": job["job_id"], "decision_status": result.get("decision_status"),
                                                "recommended_amount": rec, "state": loan["state"],
                                                "binding_constraint": result.get("binding_constraint"),
                                                "cri_amount": result.get("cri_amount"),
                                                "institutional_maximum": result.get("institutional_maximum"),
                                                "approved_amount": result.get("approved_amount"),
                                                "institutional_ceiling": result.get("institutional_ceiling"),
                                                "requested_amount": result.get("requested_amount")},
             "info", req["as_of"])
    elif job["kind"] == "evaluation" and req.get("purpose") == "capacity_refresh" and result and not error:
        cap = result.get("risk_capacity") if str(result.get("decision_status", "")).startswith("CONFIRMED") else None
        loan["body"]["current_capacity"] = {"value": cap, "as_of": req["as_of"], "job_id": job["job_id"],
                                            "decision_status": result.get("decision_status")}
        _save(loan)
        emit("loan.capacity_refreshed", loan["loan_id"], loan["body"]["current_capacity"], "info", req["as_of"])
    elif job["kind"] == "conditional_risk":
        loan["body"]["conditional_risk"] = {
            "as_of": req["as_of"], "job_id": job["job_id"], "computed_at": _now(), "error": (error or "")[:300] or None,
            "trigger_run_id": req.get("trigger_run_id"), "engine": ENGINE_VERSION,
            "provenance": {"request_sha256": hashlib.sha256(_dump(req).encode()).hexdigest(),
                           "estimator": "integrated lifecycle from the current state (paths from the scenario model)",
                           "paths": (result or {}).get("paths")},
            "conditional_from_now": (result or {}).get("conditional_from_now"),
            "expected_loss_from_now": (result or {}).get("expected_loss_from_now"),
            "conditional_on": (result or {}).get("conditional_on"), "stage_at_compute": (result or {}).get("stage")}
        lm = loan["body"].get("latest_monitoring")
        if lm and lm.get("as_of"):
            # Publish the completed result into the monitoring snapshot the views expose.
            lm["conditional_risk"] = _conditional_risk_view(loan, date.fromisoformat(lm["as_of"]))
        _save(loan)
        emit("loan.conditional_risk_ready", loan["loan_id"],
             {k: loan["body"]["conditional_risk"][k] for k in ("as_of", "job_id", "expected_loss_from_now", "error")},
             "info", req["as_of"])
    elif job["kind"] == "transaction":
        tx = (loan["body"].get("transactions") or {}).get(req.get("tx_id"))
        if tx is None:
            return status
        tx["status"] = ("failed" if error else "authorized" if (result or {}).get("authorized") else "declined")
        tx["assessment"] = result if not error else {"error": error[:300]}
        tx["assessed_at"] = _now()
        _save(loan)
        emit("loan.transaction_assessed", loan["loan_id"], {"tx_id": req.get("tx_id"), "kind": tx["kind"],
                                                           "status": tx["status"],
                                                           "reason": (result or {}).get("reason")},
             "info" if tx["status"] == "authorized" else "warning", req["as_of"])
    elif job["kind"] == "recovery_plan" and req.get("replan_for"):
        _apply_replan(loan, req, result, error)
    elif job["kind"] == "recovery_plan":
        rid = req.get("rec_id")
        r = conn.fetchone("SELECT * FROM product_recommendations WHERE tenant_id=%s AND rec_id=%s", (p.tenant_id, rid))
        if r is None:
            return status
        body = _load(r["body"])
        body["plan"] = result if not error else {"order_needed": False, "error": error[:300]}
        body["plan_status"] = "failed" if error else "ready"
        conn.execute("UPDATE product_recommendations SET body=%s WHERE tenant_id=%s AND rec_id=%s",
                     (_dump(body), p.tenant_id, rid))
        emit("loan.recovery_plan_ready", loan["loan_id"], {"rec_id": rid, "plan_status": body["plan_status"],
                                                           "order_quantity": (result or {}).get("order_quantity")},
             "warning", req["as_of"])
    return status


def run_job(db: Any, tenant_id: str, job_id: str, principal: Principal) -> dict[str, Any]:
    """Claim, compute (outside any transaction) and complete a job. Safe to call twice: a
    job is claimed with a lease, and a finished job is never recomputed."""
    from app.platform.context import reset_principal, set_principal
    token = set_principal(principal)
    try:
        with db.transaction(tenant_id) as conn:
            conn.advisory_lock(f"job:{tenant_id}:{job_id}")
            r = conn.fetchone("SELECT * FROM product_jobs WHERE tenant_id=%s AND job_id=%s", (tenant_id, job_id))
            if r is None:
                raise NotFound("job not found")
            now = datetime.now(UTC)
            lease = r.get("lease_until")
            lease_dt = (datetime.fromisoformat(lease) if isinstance(lease, str) else lease) if lease else None
            if r["status"] in ("succeeded", "failed"):
                return {"job_id": job_id, "status": r["status"], "skipped": "already finished"}
            if r["status"] == "running" and lease_dt and lease_dt > now:
                return {"job_id": job_id, "status": "running", "skipped": "leased by another worker"}
            if int(r["attempts"]) >= MAX_JOB_ATTEMPTS:
                job = {**r, "request": _load(r["request"])}
                complete_job(job, None, f"abandoned after {MAX_JOB_ATTEMPTS} attempts")
                return {"job_id": job_id, "status": "failed"}
            conn.execute("UPDATE product_jobs SET status='running', attempts=attempts+1, lease_until=%s, "
                         "started_at=%s WHERE tenant_id=%s AND job_id=%s",
                         ((now + JOB_LEASE).isoformat(), now.isoformat(), tenant_id, job_id))
            job = {**r, "request": _load(r["request"])}
            fence = int(r["attempts"]) + 1             # this worker's claim generation
        result: dict[str, Any] | None = None
        error: str | None = None
        import time as _time
        t0 = _time.perf_counter()
        print(json.dumps({"product_job": job_id, "tenant": tenant_id, "kind": job["kind"], "event": "start",
                          "attempt": int(r["attempts"]) + 1}), flush=True)
        try:
            result = _compute(job)
        except Exception as exc:  # noqa: BLE001 - recorded on the job
            error = f"{type(exc).__name__}: {exc}"
        print(json.dumps({"product_job": job_id, "event": "computed", "seconds": round(_time.perf_counter() - t0, 1),
                          "error": (error or "")[:300] or None}), flush=True)
        with db.transaction(tenant_id):
            published = complete_job(job, result, error, fence=fence)
        if published == "superseded_worker":
            return {"job_id": job_id, "status": "superseded", "error": "lease lost: a newer claim owns this job"}
        return {"job_id": job_id, "status": ("superseded" if published == "superseded_state" else
                                             "failed" if error else "succeeded"), "error": error}
    finally:
        reset_principal(token)


def _compute(job: dict[str, Any]) -> dict[str, Any]:
    req = job["request"]
    if job["kind"] == "evaluation":
        if req.get("out_of_scope"):
            return {"outcome": "OUT_OF_SCOPE", "decision_status": "OUT_OF_SCOPE", "recommended_amount": 0.0,
                    "explanation": req["out_of_scope"], "scope_version": req.get("scope_version"),
                    "assessment_outcome": {"code": "LEGAL_OR_INSTITUTIONAL_RESTRICTION",
                                           "meaning": "outside the legal, contractual or institution-configured scope",
                                           "reason": "; ".join(req["out_of_scope"])}}
        return compute.evaluate(req)
    if job["kind"] == "recovery_plan":
        return compute.recovery_plan(req)
    if job["kind"] == "conditional_risk":
        return compute.monitor(req)
    if job["kind"] == "transaction":
        return compute.assess_transaction(req)
    raise ProductError(f"unknown job kind {job['kind']}")


def pending_jobs(db: Any, limit: int = 20) -> list[dict[str, Any]]:
    with db.transaction("*") as conn:
        return conn.fetchall(
            "SELECT p.tenant_id, p.job_id, p.created_by, t.kind AS tenant_kind FROM product_jobs p JOIN tenants t ON "
            "t.tenant_id=p.tenant_id WHERE p.status='queued' OR (p.status='running' AND p.lease_until < %s) "
            "ORDER BY p.created_at LIMIT %s", (_now(), limit))


def principal_for_job(row: dict[str, Any]) -> Principal:
    # Jobs run as the system on behalf of the tenant (the requester is recorded on the job).
    return Principal(tenant_id=row["tenant_id"], role="system", key_id="product-worker",
                     tenant_kind=row.get("tenant_kind") or "client")


def book_loan(loan_id: str, amount: float, reason: str) -> dict[str, Any]:
    """Simulated drawdown (sandbox only): the amount may not exceed the confirmed
    recommendation. No money moves."""
    p = require_sandbox()
    require("operator")
    from app.platform import controls as ctl
    if not ctl.get_controls().get("rc2_evaluations_enabled", True):
        raise Conflict("new lending is disabled by the rc2_evaluations_enabled control")
    loan = _loan(loan_id, lock=True)
    if loan["state"] != "evaluated":
        raise Conflict(f"only an evaluated loan can be booked (state {loan['state']})")
    if not str(loan["decision_status"] or "").startswith("CONFIRMED"):
        raise Conflict("the evaluation is not confirmed by independent paths")
    if isinstance(amount, bool) or not 0 < float(amount) <= float(loan["recommended_amount"] or 0) + 1e-6:
        raise ProductError(f"amount must be positive and at most the recommendation "
                           f"{float(loan['recommended_amount'] or 0):,.2f}")
    if abs(float(amount) - float(loan["recommended_amount"] or 0)) > 0.005:
        # F17: a smaller exposure is not presumed safe (feasibility need not be monotone): the
        # exact amount must have been assessed and authorised on the current state.
        tx = next((t for t in (loan["body"].get("transactions") or {}).values()
                   if t["kind"] == "initial_drawdown" and t["status"] == "authorized"
                   and abs(float(t["params"]["amount"]) - float(amount)) <= 0.005
                   and t.get("state_fingerprint") == state_fingerprint(loan_id)), None)
        if tx is None:
            raise Conflict("this exact amount has not been verified: assess it first with an initial_drawdown "
                           "transaction (POST /product/loans/{loan_id}/transactions)")
    if len(reason.strip()) < 10:
        raise ProductError("a reason of at least 10 characters is required")
    as_of = clock(loan["market"], p)
    ev = loan["body"].get("evaluations") or []
    if not ev or ev[-1]["as_of"] != as_of.isoformat():
        raise Conflict("the evaluation is for another date: re-evaluate at the current date before booking")
    c = loan["body"]["policy"]["contract"]
    # The booked amount is the OBLIGATION (the debt), which is what CRI verified; it can never
    # exceed the approved exposure. Financed fees are inside it; cash fees and prepaid interest
    # come out of the cash advanced (app/rc2/accounting.py: one model everywhere).
    from app.rc2.accounting import drawdown
    dd = drawdown(c, amount)
    amt = float(dd.obligation)
    if amt > float(loan["recommended_amount"] or 0) + 1e-6:
        raise ProductError("the booked obligation would exceed the verified approved exposure")
    ref = loan["body"].get("assessment", {}).get("monitoring_reference") or {}
    loan["body"]["balance"] = {"principal": amt, "capitalised": 0.0, "accrued": 0.0,
                               "last_accrual_on": as_of.isoformat(), "last_period_on": as_of.isoformat()}
    loan["body"]["drawdown"] = dd.as_dict()
    fee = float(dd.financed_fee + dd.cash_fee)
    loan["body"]["origination"] = {"as_of": as_of.isoformat(), "capacity": ref.get("origination_capacity"),
                                   "recoverable": ref.get("origination_recoverable"), "amount": amt, "fee": fee,
                                   "cash_disbursed": float(dd.cash_disbursed)}
    loan["body"]["maturity_on"] = (as_of + timedelta(days=int(c["tenor_days"]))).isoformat()
    _ledger(loan_id, "disbursement", float(dd.cash_disbursed), as_of,
            ref=f"simulated drawdown (cash advanced; obligation {amt:,.2f}): {reason}")
    if dd.cash_fee:
        _ledger(loan_id, "borrower_payment", float(dd.cash_fee), as_of, ref="upfront fee paid by the borrower")
    if dd.prepaid_interest:
        _ledger(loan_id, "borrower_payment", float(dd.prepaid_interest), as_of,
                ref="interest for the term prepaid (deducted from the cash advanced)")
    _save(loan, state="active", principal=amt, opened_on=as_of.isoformat(), stage=0, last_monitored_on=None)
    from app.product import custody
    custody.set_status(current_connection(), p.tenant_id, loan_id, "pledged")
    append_audit("product_loan_booked_simulated", {"loan_id": loan_id, "amount": amt, "as_of": as_of.isoformat(),
                                                   "reason": reason})
    emit("loan.booked", loan_id, {"amount": amt, "simulated": True, "maturity_on": loan["body"]["maturity_on"]},
         "info", as_of.isoformat())
    return loan_view(loan_id)


def _ledger(loan_id: str, kind: str, amount: float, on: date, *, instrument: str | None = None,
            quantity: float | None = None, price: float | None = None, settles_on: date | None = None,
            ref: str | None = None) -> str:
    p = require_principal()
    eid = _id("led")
    current_connection().execute(
        "INSERT INTO product_ledger (tenant_id, entry_id, loan_id, kind, amount, instrument, quantity, price, "
        "value_date, settles_on, settled, ref, simulated, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)",
        (p.tenant_id, eid, loan_id, kind, float(amount), instrument, quantity, price, on.isoformat(),
         settles_on.isoformat() if settles_on else None, 0 if kind == "sale" else 1, ref, _now()))
    return eid


def ledger(loan_id: str) -> list[dict[str, Any]]:
    p = require_principal()
    return current_connection().fetchall(
        "SELECT entry_id, kind, amount, instrument, quantity, price, value_date, settles_on, settled, ref, simulated "
        "FROM product_ledger WHERE tenant_id=%s AND loan_id=%s ORDER BY value_date, created_at", (p.tenant_id, loan_id))


def debt(loan: dict[str, Any]) -> float:
    b = loan["body"].get("balance") or {}
    return float(b.get("principal", 0.0)) + float(b.get("capitalised", 0.0)) + float(b.get("accrued", 0.0))


def _accrue(loan: dict[str, Any], to: date) -> float:
    """Accrue contractual interest (and periodic fees) on the balance from the last accrual
    date to ``to``, by calendar day; capitalise at period ends (capitalised contracts) or
    simulate the scheduled interest payment (serviced contracts). Returns interest accrued."""
    c = loan["body"]["policy"]["contract"]
    b = loan["body"]["balance"]
    last = date.fromisoformat(b["last_accrual_on"])
    if to <= last:
        return 0.0
    rate = float(c["annual_rate"]) + float(c.get("periodic_fee_rate", 0.0))
    period = int(c.get("accrual_period_days", 30))
    opened = date.fromisoformat(loan["opened_on"])
    maturity = date.fromisoformat(loan["body"].get("maturity_on") or (opened + timedelta(days=int(c["tenor_days"])))
                                  .isoformat())
    total = 0.0
    d = last
    while d < to:
        nxt = min(to, opened + timedelta(days=period * ((d - opened).days // period + 1)))
        base = b["principal"] + (b["capitalised"] if c.get("interest_treatment") == "capitalised" else 0.0)
        # Prepaid contracts: contract interest for the term was paid at drawdown; only periodic
        # fees accrue until maturity (same rule as the lifecycle simulator).
        r_ = (float(c.get("periodic_fee_rate", 0.0)) if c.get("interest_treatment") == "prepaid" and nxt <= maturity
              else rate)
        inc = base * r_ * (nxt - d).days / 365.0
        b["accrued"] += inc
        total += inc
        if (nxt - opened).days % period == 0 and nxt <= to:
            if c.get("interest_treatment") == "capitalised":
                b["capitalised"] += b["accrued"]
                b["accrued"] = 0.0
            elif c.get("interest_treatment") == "serviced" and loan["state"] == "active" and not loan["call_open"]:
                paid = b["accrued"]
                b["accrued"] = 0.0
                _ledger(loan["loan_id"], "borrower_payment", paid, nxt, ref="scheduled interest (simulated as paid)")
        d = nxt
    b["last_accrual_on"] = to.isoformat()
    if total:
        _ledger(loan["loan_id"], "interest", total, to, ref=f"accrued to {to.isoformat()}")
    return total


def _pay(loan: dict[str, Any], amount: float) -> float:
    """Waterfall (accrued interest, capitalised interest, principal); returns any surplus."""
    b = loan["body"]["balance"]
    x = max(0.0, float(amount))
    for k in ("accrued", "capitalised", "principal"):
        take = min(x, b[k])
        b[k] -= take
        x -= take
    return x


def _liens(loan_id: str) -> list[dict[str, Any]]:
    from app.product import custody
    return custody.liens(current_connection(), require_principal().tenant_id, loan_id)


def loan_view(loan_id: str) -> dict[str, Any]:
    p = require_principal()
    loan = _loan(loan_id)
    conn = current_connection()
    mon = conn.fetchall("SELECT run_id, as_of, stage, status, recommended_action, seconds FROM product_monitoring "
                        "WHERE tenant_id=%s AND loan_id=%s ORDER BY as_of DESC, created_at DESC LIMIT 30",
                        (p.tenant_id, loan_id))
    recs = conn.fetchall("SELECT rec_id, kind, status, approvals_required, approvals, as_of, created_at, decided_at "
                         "FROM product_recommendations WHERE tenant_id=%s AND loan_id=%s ORDER BY created_at DESC",
                         (p.tenant_id, loan_id))
    for r in recs:
        r["approvals"] = _load(r["approvals"])
    b = loan["body"]
    return {"loan_id": loan_id, "portfolio_id": loan["portfolio_id"], "policy_id": loan["policy_id"],
            "policy_version": loan["policy_version"], "market": loan["market"], "state": loan["state"],
            "requested_amount": loan["requested_amount"], "recommended_amount": loan["recommended_amount"],
            "decision_status": loan["decision_status"], "principal": loan["principal"], "opened_on": loan["opened_on"],
            "maturity_on": b.get("maturity_on"), "closed_on": loan["closed_on"], "close_reason": loan["close_reason"],
            "stage": loan["stage"], "call_open": bool(loan["call_open"]), "call_opened_on": loan["call_opened_on"],
            "last_monitored_on": loan["last_monitored_on"], "debt": debt(loan) if b.get("balance") else None,
            "balance": b.get("balance"), "assessment": b.get("assessment"), "order": b.get("order"),
            "current_capacity": b.get("current_capacity"), "conditional_risk": b.get("conditional_risk"),
            "latest_monitoring": b.get("latest_monitoring"), "transactions": list((b.get("transactions") or {}).values()),
            "liens": _liens(loan_id),
            "evaluation_job_id": loan["evaluation_job_id"], "monitoring_history": mon, "recommendations": recs,
            "simulated": bool(loan["sandbox"]), "advisory_only": True}


def list_loans(state: str | None = None) -> list[dict[str, Any]]:
    p = require_principal()
    sql = ("SELECT loan_id, portfolio_id, policy_id, policy_version, market, state, requested_amount, "
           "recommended_amount, decision_status, principal, stage, call_open, opened_on, closed_on, last_monitored_on "
           "FROM product_loans WHERE tenant_id=%s")
    args: list[Any] = [p.tenant_id]
    if state:
        sql += " AND state=%s"
        args.append(state)
    return current_connection().fetchall(sql + " ORDER BY created_at", args)


def borrower_payment(loan_id: str, amount: float, reason: str) -> dict[str, Any]:
    """Simulated external repayment by the borrower (sandbox): reduces the obligation; a
    repayment in full closes the loan and releases the collateral."""
    p = require_sandbox()
    require("operator")
    loan = _loan(loan_id, lock=True)
    if loan["state"] not in ("active", "in_recovery"):
        raise Conflict("the loan is not active")
    if isinstance(amount, bool) or not float(amount) > 0:
        raise ProductError("amount must be positive")
    as_of = clock(loan["market"], p)
    _accrue(loan, as_of)
    surplus = _pay(loan, float(amount))
    _ledger(loan_id, "borrower_payment", float(amount) - surplus, as_of, ref=f"simulated borrower payment: {reason}")
    append_audit("product_borrower_payment_simulated", {"loan_id": loan_id, "amount": float(amount) - surplus})
    emit("loan.borrower_payment", loan_id, {"amount": float(amount) - surplus, "debt": debt(loan)}, "info",
         as_of.isoformat())
    if debt(loan) <= 1e-6:
        _close(loan, as_of, "repaid")
    else:
        _save(loan)
    return loan_view(loan_id)


def _close(loan: dict[str, Any], on: date, reason: str) -> None:
    """Close a loan. With sale proceeds still unsettled (F24) the loan is not closed: open
    orders are cancelled and it moves to ``settling``; monitoring settles the trades, applies
    proceeds (any surplus to the borrower) and closes it after reconciliation."""
    pending = _pending(loan["loan_id"])
    if pending > 1e-9:
        if loan["body"].pop("order", None) is not None:
            _ledger(loan["loan_id"], "order_cancelled", 0.0, on, ref=f"open order cancelled at closure ({reason})")
        loan["body"]["closing"] = {"reason": reason, "requested_on": on.isoformat(), "unsettled_proceeds": pending}
        for r in current_connection().fetchall(
                "SELECT rec_id FROM product_recommendations WHERE tenant_id=%s AND loan_id=%s AND status='open'",
                (require_principal().tenant_id, loan["loan_id"])):
            _set_rec(r["rec_id"], "superseded")
        _save(loan, state="settling", call_open=0)
        append_audit("product_loan_settling", {"loan_id": loan["loan_id"], "reason": reason,
                                               "unsettled_proceeds": pending})
        emit("loan.settling", loan["loan_id"], {"reason": reason, "unsettled_proceeds": pending}, "info",
             on.isoformat())
        return
    loss = debt(loan)
    if loss > 1e-6:
        # F25: the unsecured residual is IMPAIRED in the simulated ledger; the claim against
        # the borrower is not extinguished (legal extinguishment is outside CRI) and is kept.
        _ledger(loan["loan_id"], "write_off", loss, on,
                ref=f"impairment of the unsecured residual claim ({reason}); claim against the borrower retained, "
                    "not legally extinguished")
        loan["body"]["residual_claim"] = {"amount": loss, "as_of": on.isoformat(), "status": "impaired, outstanding",
                                          "reason": reason}
        b = loan["body"]["balance"]
        b["principal"] = b["capitalised"] = b["accrued"] = 0.0
    pf = get_portfolio(loan["portfolio_id"])
    if any(h["quantity"] > 0 for h in pf["holdings"]):
        _ledger(loan["loan_id"], "collateral_release", 0.0, on,
                ref="remaining collateral released: " + ", ".join(f"{h['symbol']} {h['quantity']:,.4f}"
                                                                    for h in pf["holdings"] if h["quantity"] > 0))
    for r in current_connection().fetchall(
            "SELECT rec_id FROM product_recommendations WHERE tenant_id=%s AND loan_id=%s AND status='open'",
            (require_principal().tenant_id, loan["loan_id"])):
        _set_rec(r["rec_id"], "superseded")
    loan["body"].pop("order", None)
    _save(loan, state="closed", closed_on=on.isoformat(), close_reason=reason, call_open=0)
    from app.product import custody
    custody.set_status(current_connection(), require_principal().tenant_id, loan["loan_id"], "released")
    append_audit("product_loan_closed", {"loan_id": loan["loan_id"], "reason": reason, "write_off": loss})
    emit("loan.closed", loan["loan_id"], {"reason": reason, "write_off": loss}, "warning" if loss > 1e-6 else "info",
         on.isoformat())


# ------------------------------------------------------------------ transaction control (F27)

TRANSACTION_KINDS = ("initial_drawdown", "drawdown", "repayment", "collateral_addition", "collateral_withdrawal",
                     "substitution", "release")


def _norm_holdings(market: str, hs: Any) -> list[dict[str, Any]]:
    syms = _symbols(market)
    out = []
    for h in hs or []:
        s_ = str(h.get("symbol", "")).upper()
        q = h.get("quantity")
        if s_ not in syms or isinstance(q, bool) or not isinstance(q, (int, float)) or not (q > 0 and math.isfinite(q)):
            raise ProductError(f"invalid holding {h}")
        out.append({"symbol": s_, "quantity": float(q)})
    return out


def _apply_holdings(cur: list[dict[str, Any]], add: list[dict[str, Any]], remove: list[dict[str, Any]]
                    ) -> list[dict[str, Any]]:
    q = {h["symbol"]: float(h["quantity"]) for h in cur}
    for h in add:
        q[h["symbol"]] = q.get(h["symbol"], 0.0) + h["quantity"]
    for h in remove:
        if q.get(h["symbol"], 0.0) + 1e-9 < h["quantity"]:
            raise ProductError(f"cannot remove {h['quantity']:,.4f} {h['symbol']}: only {q.get(h['symbol'], 0.0):,.4f} "
                               "pledged")
        q[h["symbol"]] = q[h["symbol"]] - h["quantity"]
    return [{"symbol": k, "quantity": v} for k, v in sorted(q.items()) if v > 1e-9]


def propose_transaction(loan_id: str, kind: str, params: dict[str, Any], reason: str) -> dict[str, Any]:
    """Queue the successor's assessment of a proposed transaction on a loan's financial
    state: the resulting obligation and collateral are assessed before authorisation."""
    p = require("operator")
    if kind not in TRANSACTION_KINDS:
        raise ProductError(f"kind must be one of {list(TRANSACTION_KINDS)}")
    from app.platform import controls as ctl
    if kind in ("initial_drawdown", "drawdown") and not ctl.get_controls().get("rc2_evaluations_enabled", True):
        raise Conflict("new lending is disabled by the rc2_evaluations_enabled control")
    if len(reason.strip()) < 10:
        raise ProductError("a reason of at least 10 characters is required")
    loan = _loan(loan_id, lock=True)
    want = "evaluated" if kind == "initial_drawdown" else "active"
    if loan["state"] != want:
        raise Conflict(f"a {kind} needs a loan in state {want} (state {loan['state']})")
    as_of = clock(loan["market"], p)
    pf = get_portfolio(loan["portfolio_id"])
    c = loan["body"]["policy"]["contract"]
    from app.rc2.accounting import drawdown
    holdings = [{"symbol": h["symbol"], "quantity": float(h["quantity"])} for h in pf["holdings"]]
    cash = float(pf["cash"])
    remaining = None
    if loan["state"] == "active":
        _accrue(loan, as_of)
        cur_debt = debt(loan) - _pending(loan_id)
        remaining = int(c["tenor_days"]) - (as_of - date.fromisoformat(loan["opened_on"])).days
        if remaining <= 0:
            raise Conflict("the loan is at or past maturity")
    else:
        cur_debt = 0.0
    raw_amount = params.get("amount")
    if kind in ("initial_drawdown", "drawdown", "repayment") and (
            isinstance(raw_amount, bool) or not isinstance(raw_amount, (int, float)) or not raw_amount > 0):
        raise ProductError("params.amount must be a positive number")
    amount = float(raw_amount) if isinstance(raw_amount, (int, float)) else 0.0
    if kind == "initial_drawdown":
        if float(amount) > float(loan["recommended_amount"] or 0) + 1e-6:
            raise ProductError("an initial drawdown cannot exceed the approved amount")
        ob_after = float(drawdown(c, amount).obligation)
    elif kind == "drawdown":
        ob_after = cur_debt + float(drawdown({**c, "tenor_days": remaining}, amount).obligation)
    elif kind == "repayment":
        ob_after = max(0.0, cur_debt - float(amount))
    else:
        ob_after = cur_debt
    add = _norm_holdings(loan["market"], params.get("add"))
    rem = _norm_holdings(loan["market"], params.get("remove"))
    if kind == "collateral_addition" and (not add or rem):
        raise ProductError("a collateral addition lists params.add only")
    if kind == "collateral_withdrawal" and (not rem or add):
        raise ProductError("a collateral withdrawal lists params.remove only")
    if kind == "substitution" and not (add and rem):
        raise ProductError("a substitution lists both params.add and params.remove")
    if kind == "release":
        rem = holdings
    holdings_after = _apply_holdings(holdings, add, rem)
    tx_id = _id("tx")
    req = {"tx_id": tx_id, "kind": kind, "market": loan["market"], "policy": loan["body"]["policy"],
           "as_of": as_of.isoformat(), "obligation_after": ob_after, "obligation_before": cur_debt,
           "holdings_after": holdings_after, "cash_after": cash, "remaining_days": remaining,
           "overlay": _ov_json(overlays(loan["market"]), [h["symbol"] for h in holdings_after])}
    fp = state_fingerprint(loan_id)
    txs = loan["body"].setdefault("transactions", {})
    txs[tx_id] = {"tx_id": tx_id, "kind": kind, "params": params, "reason": reason, "status": "assessing",
                  "obligation_after": ob_after, "holdings_after": holdings_after, "as_of": as_of.isoformat(),
                  "state_fingerprint": fp, "requested_by": p.actor, "requested_at": _now()}
    job = create_job("transaction", loan_id, {**req, "state_fingerprint": fp})
    txs[tx_id]["job_id"] = job["job_id"]
    _save(loan)
    append_audit("product_transaction_proposed", {"loan_id": loan_id, "tx_id": tx_id, "kind": kind,
                                                  "obligation_after": ob_after})
    return {"tx_id": tx_id, "status": "assessing", "job": job, "obligation_after": ob_after,
            "holdings_after": holdings_after}


def execute_transaction(loan_id: str, tx_id: str, reason: str) -> dict[str, Any]:
    """Apply an authorised transaction (simulated, sandbox). The loan's financial state must
    be the version the assessment was computed on (F43)."""
    p = require_sandbox()
    require("operator")
    if len(reason.strip()) < 10:
        raise ProductError("a reason of at least 10 characters is required")
    loan = _loan(loan_id, lock=True)
    tx = (loan["body"].get("transactions") or {}).get(tx_id)
    if tx is None:
        raise NotFound("transaction not found")
    if tx["status"] != "authorized":
        raise Conflict(f"the transaction is {tx['status']}, not authorized")
    if tx["state_fingerprint"] != state_fingerprint(loan_id):
        tx["status"] = "stale"
        _save(loan)
        raise Conflict("the loan's financial state changed since the assessment: assess the transaction again")
    as_of = clock(loan["market"], p)
    if tx["as_of"] != as_of.isoformat():
        raise Conflict("the assessment is for another date: assess the transaction again")
    kind = tx["kind"]
    tx["status"] = "executed"
    tx["executed_at"] = _now()
    _save(loan)
    if kind == "initial_drawdown":
        return book_loan(loan_id, float(tx["params"]["amount"]), reason)
    if kind == "repayment":
        return borrower_payment(loan_id, float(tx["params"]["amount"]), reason)
    if kind == "drawdown":
        from app.rc2.accounting import drawdown
        c = loan["body"]["policy"]["contract"]
        remaining = int(c["tenor_days"]) - (as_of - date.fromisoformat(loan["opened_on"])).days
        _accrue(loan, as_of)
        dd = drawdown({**c, "tenor_days": remaining}, float(tx["params"]["amount"]))
        loan["body"]["balance"]["principal"] = float(loan["body"]["balance"]["principal"]) + float(dd.obligation)
        _ledger(loan_id, "disbursement", float(dd.cash_disbursed), as_of,
                ref=f"simulated additional drawdown (obligation {float(dd.obligation):,.2f}): {reason}")
        _save(loan, principal=float(loan["principal"] or 0) + float(dd.obligation))
    else:
        pf = get_portfolio(loan["portfolio_id"])
        _set_holdings(loan["portfolio_id"], tx["holdings_after"], float(pf["cash"]))
        _ledger(loan_id, "collateral_" + ("release" if kind == "release" else "change"), 0.0, as_of,
                ref=f"{kind}: " + ", ".join(f"{h['symbol']} {h['quantity']:,.4f}" for h in tx["holdings_after"]))
        if kind == "release":
            _close(_loan(loan_id, lock=True), as_of, "released")
    append_audit("product_transaction_executed_simulated", {"loan_id": loan_id, "tx_id": tx_id, "kind": kind})
    emit("loan.transaction_executed", loan_id, {"tx_id": tx_id, "kind": kind, "simulated": True}, "info",
         as_of.isoformat())
    return loan_view(loan_id)


# ------------------------------------------------------------------ recommendations

APPROVALS = {"issue_formal_call": 1, "cancel_call": 1, "data_review": 1, "restrict_new_borrowing": 1}
RECOVERY_KINDS = ("urgent_recovery", "recovery_at_grace_end", "maturity_recovery", "recovery_top_up")


def _open_recs(loan_id: str) -> list[dict[str, Any]]:
    p = require_principal()
    rows = current_connection().fetchall(
        "SELECT * FROM product_recommendations WHERE tenant_id=%s AND loan_id=%s AND status IN ('open','approved')",
        (p.tenant_id, loan_id))
    for r in rows:
        r["body"] = _load(r["body"])
        r["approvals"] = _load(r["approvals"])
    return rows


def _set_rec(rec_id: str, status: str, body: dict[str, Any] | None = None) -> None:
    p = require_principal()
    if body is None:
        current_connection().execute("UPDATE product_recommendations SET status=%s, decided_at=%s WHERE tenant_id=%s "
                                     "AND rec_id=%s", (status, _now(), p.tenant_id, rec_id))
    else:
        current_connection().execute("UPDATE product_recommendations SET status=%s, decided_at=%s, body=%s WHERE "
                                     "tenant_id=%s AND rec_id=%s", (status, _now(), _dump(body), p.tenant_id, rec_id))


def _recommend(loan: dict[str, Any], kind: str, as_of: date, body: dict[str, Any]) -> str | None:
    """Create a recommendation unless an open one of the same kind exists; supersede open
    recommendations that the current state no longer supports."""
    p = require_principal()
    for r in _open_recs(loan["loan_id"]):
        if r["kind"] == kind and r["status"] == "open":
            return None
    need = APPROVALS.get(kind, int(loan["body"]["policy"]["recovery"]["approvals_required"]))
    rid = _id("rec")
    if kind in RECOVERY_KINDS and body.get("plan_status") != "ready":
        job = create_job("recovery_plan", loan["loan_id"], {**body["plan_request"], "rec_id": rid})
        body = {**body, "plan_job": job["job_id"], "plan_status": "pending"}
    current_connection().execute(
        "INSERT INTO product_recommendations (tenant_id, rec_id, loan_id, kind, status, approvals_required, approvals, "
        "as_of, body, created_at) VALUES (%s,%s,%s,%s,'open',%s,'[]',%s,%s,%s)",
        (p.tenant_id, rid, loan["loan_id"], kind, need, as_of.isoformat(), _dump(body), _now()))
    append_audit("product_recommendation_created", {"rec_id": rid, "loan_id": loan["loan_id"], "kind": kind})
    emit("loan.recommendation", loan["loan_id"], {"rec_id": rid, "kind": kind, "approvals_required": need,
                                                  "summary": body.get("summary")},
         "critical" if kind in RECOVERY_KINDS else "warning", as_of.isoformat())
    return rid


def list_recommendations(status: str | None = None) -> list[dict[str, Any]]:
    p = require_principal()
    sql = "SELECT * FROM product_recommendations WHERE tenant_id=%s"
    args: list[Any] = [p.tenant_id]
    if status:
        sql += " AND status=%s"
        args.append(status)
    rows = current_connection().fetchall(sql + " ORDER BY created_at DESC", args)
    for r in rows:
        r["body"] = _load(r["body"])
        r["body"].pop("plan_request", None)
        r["approvals"] = _load(r["approvals"])
    return rows


def decide(rec_id: str, approve: bool, reason: str) -> dict[str, Any]:
    """Approve or reject a recommendation. Recovery orders need ``approvals_required``
    distinct approvers (four-eyes); other recommendations one operator or approver."""
    p = require_principal()
    conn = current_connection()
    conn.advisory_lock(f"rec:{p.tenant_id}:{rec_id}")
    r = conn.fetchone("SELECT * FROM product_recommendations WHERE tenant_id=%s AND rec_id=%s", (p.tenant_id, rec_id))
    if r is None:
        raise NotFound("recommendation not found")
    if r["status"] != "open":
        raise Conflict(f"recommendation is {r['status']}")
    if len(reason.strip()) < 10:
        raise ProductError("a reason of at least 10 characters is required")
    kind = r["kind"]
    body = _load(r["body"])
    approvals = _load(r["approvals"])
    rl = roles(p)
    if kind in RECOVERY_KINDS:
        if "approver" not in rl:
            raise Forbidden("recovery orders need the approver product role")
    elif not ({"operator", "approver"} & rl):
        raise Forbidden("the operator or approver product role is required")
    loan = _loan(r["loan_id"], lock=True)
    if not approve:
        _set_rec(rec_id, "rejected")
        append_audit("product_recommendation_rejected", {"rec_id": rec_id, "reason": reason})
        emit("loan.recommendation_rejected", loan["loan_id"], {"rec_id": rec_id, "kind": kind, "reason": reason},
             "warning", r["as_of"])
        return {"rec_id": rec_id, "status": "rejected"}
    if any(a["key_id"] == p.key_id for a in approvals):
        raise Conflict("four-eyes: this key has already approved; a different approver is required")
    if kind in RECOVERY_KINDS or int(r["approvals_required"]) > 1:
        if not p.person:
            raise Forbidden("four-eyes approval needs a credential bound to an individual person")
        if any(a.get("person") == p.person for a in approvals):
            raise Conflict("four-eyes: this person has already approved (with another credential); a different "
                           "person is required")
    if kind in RECOVERY_KINDS and body.get("plan_status") != "ready":
        raise Conflict("the recovery plan is not ready yet (job " + str(body.get("plan_job") or "") + ")")
    approvals.append({"key_id": p.key_id, "actor": p.actor, "person": p.person, "at": _now(), "reason": reason})
    conn.execute("UPDATE product_recommendations SET approvals=%s WHERE tenant_id=%s AND rec_id=%s",
                 (_dump(approvals), p.tenant_id, rec_id))
    append_audit("product_recommendation_approval", {"rec_id": rec_id, "kind": kind, "approvals": len(approvals),
                                                     "required": int(r["approvals_required"]), "reason": reason})
    if len(approvals) < int(r["approvals_required"]):
        return {"rec_id": rec_id, "status": "open", "approvals": len(approvals),
                "approvals_required": int(r["approvals_required"])}
    as_of = clock(loan["market"])
    if kind == "issue_formal_call":
        _save(loan, call_open=1, call_opened_on=as_of.isoformat())
        emit("loan.call_issued", loan["loan_id"], {"rec_id": rec_id, "grace_sessions": int(
            loan["body"]["policy"]["contract"]["margin_call_grace_sessions"])}, "warning", as_of.isoformat())
        _set_rec(rec_id, "executed")
    elif kind == "cancel_call":
        _save(loan, call_open=0, call_opened_on=None)
        emit("loan.call_cancelled", loan["loan_id"], {"rec_id": rec_id}, "info", as_of.isoformat())
        _set_rec(rec_id, "executed")
    elif kind in RECOVERY_KINDS:
        plan = body.get("plan") or {}
        if not plan.get("order_needed"):
            _set_rec(rec_id, "executed")
            return {"rec_id": rec_id, "status": "executed", "note": "no order needed on the plan"}
        loan["body"]["order"] = {"rec_id": rec_id, "remaining": dict(plan["order_quantity"]),
                                 "params": plan["execution_parameters"], "placed_on": as_of.isoformat(),
                                 "first_executable_on": session_after(loan["market"], as_of, 1 + int(
                                     loan["body"]["policy"]["contract"].get("liquidation_delay_sessions", 0))).isoformat(),
                                 "kind": plan.get("kind"), "sessions_without_fill": 0}
        _save(loan, state="in_recovery")
        _set_rec(rec_id, "approved")
        emit("loan.recovery_order_approved", loan["loan_id"], {"rec_id": rec_id, "order": plan["order_quantity"],
                                                               "simulated": True}, "critical", as_of.isoformat())
    else:
        _set_rec(rec_id, "executed")
    return {"rec_id": rec_id, "status": "approved", "approvals": len(approvals)}


# ------------------------------------------------------------------ monitoring and simulated execution

def _execute_session(loan: dict[str, Any], on: date, ov: dict[str, list[tuple[date, float]]]) -> dict[str, Any]:
    """Settle due sale proceeds, then fill the approved order within participation of the
    session's observed volume at the session price (sandbox simulation)."""
    p = require_principal()
    conn = current_connection()
    out: dict[str, Any] = {"fills": {}, "settled": 0.0}
    due = conn.fetchall("SELECT entry_id, amount FROM product_ledger WHERE tenant_id=%s AND loan_id=%s AND kind='sale' "
                        "AND settled=0 AND settles_on <= %s", (p.tenant_id, loan["loan_id"], on.isoformat()))
    for e in due:
        conn.execute("UPDATE product_ledger SET settled=1 WHERE tenant_id=%s AND entry_id=%s", (p.tenant_id, e["entry_id"]))
        surplus = _pay(loan, float(e["amount"]))
        _ledger(loan["loan_id"], "settlement", float(e["amount"]) - surplus, on, ref=f"proceeds of {e['entry_id']}")
        if surplus > 1e-9:
            _ledger(loan["loan_id"], "collateral_release", surplus, on, ref="sale proceeds above the obligation")
        out["settled"] += float(e["amount"])
    order = loan["body"].get("order")
    if not order or on < date.fromisoformat(order["first_executable_on"]):
        return out
    if order.get("last_session") == on.isoformat():
        return out                                   # one execution per session (a forced re-run never refills)
    order["last_session"] = on.isoformat()
    pf = get_portfolio(loan["portfolio_id"])
    hold = {h["symbol"]: h for h in pf["holdings"]}
    pending = _pending(loan["loan_id"])
    if pending >= debt(loan) - 1e-6:
        order["remaining"] = {k: 0.0 for k in order["remaining"]}         # not needed: proceeds cover it
        out["cancelled_not_needed"] = True
    any_fill = False
    for sym, rem in list(order["remaining"].items()):
        if rem <= 1e-12:
            continue
        b = compute.bar(loan["market"], sym, on, ov)
        prm = order["params"][sym]
        # F12: execution needs EVIDENCE of executable volume. A missing row (no data, a
        # suspected suspension), a row without reported volume and an observed no-trade
        # session are distinguished and recorded; none of them fills.
        if b is None:
            out.setdefault("no_fill", {})[sym] = "no market data for the session (missing or suspected suspension)"
            continue
        if b["volume"] is None:
            out.setdefault("no_fill", {})[sym] = "volume not reported: no execution evidence"
            continue
        if not b["volume"]:
            out.setdefault("no_fill", {})[sym] = "observed zero volume (no trade)"
            continue
        fill = min(rem, prm["participation"] * b["volume"], hold[sym]["quantity"])
        if fill <= 0:
            continue
        frac = fill / b["volume"]
        # The planner's reference price is the bid (close less half the spread); extra_cost is
        # the stressed spread beyond the bid plus the execution fee.
        bid = b["close"] * (1 - 0.5 * float(prm.get("spread", 0.0)))
        net = fill * bid * max(0.0, 1 - prm["extra_cost"] - prm["impact_k"] * prm["sigma"] * math.sqrt(frac))
        settle = session_after(loan["market"], on, int(prm["settlement_sessions"]))
        _ledger(loan["loan_id"], "sale", net, on, instrument=sym, quantity=fill, price=bid, settles_on=settle,
                ref=f"simulated sale under {order['rec_id']} (bid {bid:.6g}; close {b['close']:.6g})")
        order["remaining"][sym] = rem - fill
        hold[sym]["quantity"] -= fill
        out["fills"][sym] = {"quantity": fill, "bid": bid, "close": b["close"], "net": net,
                             "settles_on": settle.isoformat()}
        any_fill = True
    _set_holdings(loan["portfolio_id"], list(hold.values()), float(pf["cash"]), sold=True)
    order["sessions_without_fill"] = 0 if any_fill else order["sessions_without_fill"] + 1
    if order["sessions_without_fill"] >= STALL_SESSIONS:
        out["stalled"] = True
    if all(v <= 1e-12 for v in order["remaining"].values()) and _pending(loan["loan_id"]) <= 1e-9:
        loan["body"].pop("order", None)
        conn.execute("UPDATE product_recommendations SET status='executed', decided_at=%s WHERE tenant_id=%s AND "
                     "rec_id=%s", (_now(), p.tenant_id, order["rec_id"]))
        out["order_complete"] = True
    return out


def _pending(loan_id: str) -> float:
    p = require_principal()
    r = current_connection().fetchone("SELECT COALESCE(SUM(amount),0) AS s FROM product_ledger WHERE tenant_id=%s AND "
                                      "loan_id=%s AND kind='sale' AND settled=0", (p.tenant_id, loan_id))
    return float(r["s"] if r else 0.0)


def monitor_loan(loan_id: str, force: bool = False) -> dict[str, Any]:
    """One advisory monitoring pass of a loan at the tenant's current date: accrue, settle
    and execute (simulated), handle grace end and maturity, run the CRI decision, and raise
    recommendations and events. Idempotent per date unless ``force``."""
    import time
    p = require_principal()
    loan = _loan(loan_id, lock=True)
    if loan["state"] == "settling":
        # Post-closure reconciliation (F24): settle what is due, then close once nothing is
        # outstanding. The debt is already repaid, so settled proceeds go to the borrower.
        as_of = clock(loan["market"], p)
        _accrue(loan, as_of)
        ex = _execute_session(loan, as_of, overlays(loan["market"]))
        if _pending(loan_id) <= 1e-9:
            _close(loan, as_of, (loan["body"].get("closing") or {}).get("reason", "repaid"))
            return {"loan_id": loan_id, "as_of": as_of.isoformat(), "status": "CLOSED", "closed": True,
                    "execution": ex}
        _save(loan, last_monitored_on=as_of.isoformat())
        return {"loan_id": loan_id, "as_of": as_of.isoformat(), "status": "SETTLING", "execution": ex,
                "pending_proceeds": _pending(loan_id)}
    if loan["state"] not in ("active", "in_recovery"):
        return {"loan_id": loan_id, "skipped": f"state {loan['state']}"}
    as_of = clock(loan["market"], p)
    fp_now = state_fingerprint(loan_id)
    last_fp = (loan["body"].get("latest_monitoring") or {}).get("state_fingerprint")
    if loan["last_monitored_on"] == as_of.isoformat() and not force and last_fp == fp_now:
        # Event-driven reassessment (F20): within a date the pass is repeated only when the
        # loan's financial state changed. The market data is a DAILY close: recalculating it
        # every minute would re-evaluate the same close, which is never presented as intraday.
        return {"loan_id": loan_id, "skipped": "no new market data (daily close unchanged) and no change in the "
                                               "loan's financial state since the last pass", "as_of": as_of.isoformat(),
                "data_frequency": "daily close"}
    t0 = time.perf_counter()
    pol = loan["body"]["policy"]
    c = pol["contract"]
    ov = overlays(loan["market"])
    _accrue(loan, as_of)
    ex = _execute_session(loan, as_of, ov) if loan["state"] == "in_recovery" or _pending(loan_id) > 0 else {}
    if debt(loan) <= 1e-6 and _pending(loan_id) <= 1e-9:
        _close(loan, as_of, "repaid_from_recovery" if loan["state"] == "in_recovery" else "repaid")
        return {"loan_id": loan_id, "as_of": as_of.isoformat(), "status": "CLOSED", "closed": True, "execution": ex}
    if loan["state"] == "in_recovery" and not loan["body"].get("order") and _pending(loan_id) <= 1e-9:
        loan["body"]["post_sale_verification_due"] = as_of.isoformat()
        _save(loan, state="active")
    pf = get_portfolio(loan["portfolio_id"])
    held = [h for h in pf["holdings"] if h["quantity"] > 1e-9]
    opened = date.fromisoformat(loan["opened_on"])
    remaining = int(c["tenor_days"]) - (as_of - opened).days
    pending = _pending(loan_id)
    matured = remaining <= 0
    g = int(c["margin_call_grace_sessions"])
    call_age = sessions_between(loan["market"], date.fromisoformat(loan["call_opened_on"]), as_of) \
        if loan["call_open"] and loan["call_opened_on"] else 0
    if not held:
        # Nothing left to monitor: any remaining claim after settlement is a loss.
        if pending <= 1e-9:
            _close(loan, as_of, "collateral_exhausted")
        _save(loan, last_monitored_on=as_of.isoformat())
        return {"loan_id": loan_id, "as_of": as_of.isoformat(), "status": "AWAITING_SETTLEMENT", "execution": ex,
                "pending_proceeds": pending, "note": "all collateral sold; waiting for the sale proceeds to settle"}
    cap = loan["body"].get("current_capacity") or {}
    cap_age = (sessions_between(loan["market"], date.fromisoformat(cap["as_of"]), as_of)
               if cap.get("as_of") else None)
    fresh = cap.get("value") is not None and cap_age is not None and cap_age <= CAPACITY_REFRESH_MAX_SESSIONS
    # Stage 1 must use a CURRENT capacity: a stale one triggers an automatic asynchronous
    # refresh, and until it lands the pass says so explicitly (never silently stale).
    refresh_job = None
    if not fresh and not _open_job(loan_id, "evaluation", "capacity_refresh"):
        refresh_job = _queue_evaluation(loan, purpose="capacity_refresh")["job_id"]
    org = loan["body"].get("origination") or {}
    req = {"policy": pol, "market": loan["market"], "holdings": held, "cash": float(pf["cash"]),
           "as_of": as_of.isoformat(), "debt": debt(loan), "remaining_days": max(1, remaining),
           "open_call": bool(loan["call_open"]), "call_age_sessions": call_age, "pending_proceeds": pending,
           "origination_capacity": org.get("capacity"), "origination_recoverable": org.get("recoverable"),
           "current_capacity": cap.get("value") if fresh else None,
           "current_capacity_as_of": cap.get("as_of") if fresh else None,
           "overlay": _ov_json(ov, [h["symbol"] for h in held])}
    try:
        res = compute.monitor(req)
    except Exception as exc:  # noqa: BLE001 - recorded; a failed pass is a data review, never a sale
        res = {"status": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    secs = time.perf_counter() - t0
    status = res.get("status", "MONITORED")
    stage = res.get("stage")
    action = res.get("recommended_action") or ("data review" if status != "MONITORED" else None)
    run_id = _id("mon")
    current_connection().execute(
        "INSERT INTO product_monitoring (tenant_id, run_id, loan_id, as_of, stage, status, recommended_action, body, "
        "seconds, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (p.tenant_id, run_id, loan_id, as_of.isoformat(), stage, status, action,
         _dump({k: v for k, v in res.items() if k not in ("eligibility", "position")} | {"execution": ex}), secs,
         _now()))
    prev = loan["stage"]
    summary = {"run_id": run_id, "as_of": as_of.isoformat(), "status": status, "stage": stage,
               "stage_label": res.get("stage_label"), "recommended_action": action, "debt": debt(loan),
               "pending_proceeds": pending, "collateral_value": res.get("collateral_value"),
               "safe_waiting_sessions": res.get("safe_waiting_sessions"), "warning_level": res.get("warning_level"),
               "warning_basis": res.get("warning_basis"), "restoration_level": res.get("restoration_level"),
               "recoverable_by_action_delay": res.get("recoverable_by_action_delay"), "seconds": secs,
               "simulated_prices": bool(req["overlay"]), "execution": ex,
               "capacity_freshness": {"current_capacity": cap.get("value") if fresh else None,
                                      "as_of": cap.get("as_of"), "age_sessions": cap_age,
                                      "max_age_sessions": CAPACITY_REFRESH_MAX_SESSIONS, "fresh": fresh,
                                      "refresh_job_queued": refresh_job,
                                      "stage1_basis": res.get("warning_basis")},
               "conditional_risk": _conditional_risk_view(loan, as_of)}
    cad = (pol.get("monitoring_cadence") or {})
    summary["state_fingerprint"] = fp_now
    summary["freshness"] = {
        "data_as_of": as_of.isoformat(), "data_frequency": "daily close (examined dataset / sandbox clock)",
        "calculated_at": _now(), "calculation_interval_minutes": int(cad.get("interval_minutes", 5)),
        "trigger": "state change" if last_fp not in (None, fp_now) else ("forced" if force else "schedule"),
        "reading": ("calculation frequency and data freshness are distinct: with daily data a shorter interval "
                    "re-evaluates the same close; it reacts within the interval to state changes (payments, "
                    "collateral transactions, executions) and to new data when a live feed is connected")}
    loan["body"]["latest_monitoring"] = summary
    if not _open_job(loan_id, "conditional_risk") and (summary["conditional_risk"] or {}).get("fresh") is not True:
        create_job("conditional_risk", loan_id, {**req, "conditional": True, "trigger_run_id": run_id})
    out = {"loan_id": loan_id, **summary, "recommendations": []}
    plan_req = {"policy": pol, "market": loan["market"], "holdings": held, "cash": float(pf["cash"]),
                "as_of": as_of.isoformat(), "debt": debt(loan), "remaining_days": max(1, remaining),
                "pending_proceeds": pending, "overlay": req["overlay"]}
    rec_pol = pol["recovery"]
    if status != "MONITORED":
        rid = _recommend(loan, "data_review", as_of, {"summary": "data outage or ineligible data: restrict new "
                                                                 "borrowing and review; no automatic sale",
                                                      "detail": res.get("data") or res.get("error")})
        out["recommendations"].append(rid)
        _save(loan, last_monitored_on=as_of.isoformat())
        emit("loan.data_review", loan_id, {"status": status}, "warning", as_of.isoformat())
        return out
    ob = max(0.0, debt(loan) - pending)
    rd = res.get("recoverable_by_action_delay") or {}
    call_level = float((rd.get("next_observation") or {}).get("recoverable_obligation") or 0.0)
    restore = float(res.get("restoration_level") or 0.0)
    if loan["body"].pop("post_sale_verification_due", None):
        # P6: after the order has executed and settled, verify the result at the current state.
        ver = {"obligation": ob, "restoration_level": restore, "call_level": call_level,
               "restored": ob <= restore + 1e-6, "within_call_level": ob <= call_level + 1e-6}
        loan["body"]["last_post_sale_verification"] = {"as_of": as_of.isoformat(), **ver}
        out["post_sale_verification"] = ver
        emit("loan.recovery_verified", loan_id, ver, "info" if ver["restored"] else "warning", as_of.isoformat())
    in_order = bool(loan["body"].get("order"))
    od = loan["body"].get("order") or {}
    if in_order and od.get("last_replan_requested") != as_of.isoformat() \
            and as_of.isoformat() > od.get("placed_on", "") and not _open_job(loan_id, "recovery_plan"):
        od["last_replan_requested"] = as_of.isoformat()
        create_job("recovery_plan", loan_id, {**plan_req, "kind": od.get("kind") or "restore",
                                              "replan_for": od["rec_id"]})
    if not in_order:
        if matured:
            if rec_pol.get("borrower_at_maturity") == "repay" and not loan["call_open"]:
                pay = debt(loan)
                _pay(loan, pay)
                _ledger(loan_id, "borrower_payment", pay, as_of, ref="repayment at maturity (simulated)")
                _close(loan, as_of, "repaid_at_maturity")
                return {**out, "closed": True}
            out["recommendations"].append(_recommend(loan, "maturity_recovery", as_of, {
                "summary": "maturity without repayment or refinancing: recover the obligation from the collateral",
                "plan_request": {**plan_req, "kind": "full"}}))
        elif loan["call_open"] and call_age >= g:
            # Grace end: the borrower's response, then recovery only if still in breach.
            if rec_pol.get("borrower_cures_calls") and ob > restore:
                need = ob - restore
                _pay(loan, need)
                _ledger(loan_id, "borrower_payment", need, as_of, ref="margin call cured by the borrower (simulated)")
                _save(loan, call_open=0, call_opened_on=None)
                emit("loan.call_cured", loan_id, {"amount": need}, "info", as_of.isoformat())
            elif ob > call_level:
                out["recommendations"].append(_recommend(loan, "recovery_at_grace_end", as_of, {
                    "summary": f"grace ended with the obligation {ob:,.0f} above the call level {call_level:,.0f}: "
                               "sell what restores it to the restoration level", "plan_request": {**plan_req,
                                                                                               "kind": "restore"}}))
            else:
                _save(loan, call_open=0, call_opened_on=None)
                emit("loan.call_closed", loan_id, {"reason": "below the call level at grace end: no sale"}, "info",
                     as_of.isoformat())
        if stage == 4 and not matured:
            out["recommendations"].append(_recommend(loan, "urgent_recovery", as_of, {
                "summary": "waiting the remaining grace is unsafe and the contract grants immediate authority",
                "plan_request": {**plan_req, "kind": "restore"}}))
        elif stage == 3 and not loan["call_open"] and not matured:
            out["recommendations"].append(_recommend(loan, "issue_formal_call", as_of, {
                "summary": f"obligation {ob:,.0f} above the call level {call_level:,.0f}: issue a formal call "
                           f"({g} sessions grace)", "call_level": call_level}))
        elif loan["call_open"] and "cancel" in str(action):
            out["recommendations"].append(_recommend(loan, "cancel_call", as_of, {
                "summary": "the obligation is back within the restoration level: cancel the open call",
                "restoration_level": restore}))
        elif stage in (1, 2) and (prev or 0) < 1:
            out["recommendations"].append(_recommend(loan, "restrict_new_borrowing", as_of, {
                "summary": f"stage {stage} ({res.get('stage_label')}): restrict new borrowing; advise the borrower"}))
        # Supersede open recommendations the current state no longer supports.
        for r in _open_recs(loan_id):
            stale = (r["kind"] == "issue_formal_call" and (stage or 0) < 3) or \
                    (r["kind"] == "restrict_new_borrowing" and (stage or 0) == 0) or \
                    (r["kind"] == "urgent_recovery" and stage != 4 and r["status"] == "open") or \
                    (r["kind"] == "cancel_call" and not loan["call_open"])
            if stale and r["status"] == "open":
                _set_rec(r["rec_id"], "superseded")
    out["recommendations"] = [x for x in out["recommendations"] if x]
    _save(loan, stage=stage, last_monitored_on=as_of.isoformat())
    if stage != prev:
        emit("loan.stage_changed", loan_id, {"from": prev, "to": stage, "label": res.get("stage_label"),
                                             "recommended_action": action}, "warning" if (stage or 0) >= 3 else "info",
             as_of.isoformat())
    return out


def _apply_replan(loan: dict[str, Any], req: dict[str, Any], result: dict[str, Any] | None,
                  error: str | None) -> None:
    """F23: an open recovery order is re-planned on the residual after fills and pending
    proceeds, with the lifecycle planner's semantics: quantity no longer needed is cancelled
    at once (risk-reducing); an increase is a new order that needs the four-eyes approval
    and executes after the contractual latency; an infeasible restoration escalates."""
    order = loan["body"].get("order")
    as_of = date.fromisoformat(req["as_of"])
    if not order or order.get("rec_id") != req["replan_for"] or error or not result:
        return
    new = {k: float(v) for k, v in (result.get("order_quantity") or {}).items()}
    cur = {k: float(v) for k, v in order["remaining"].items()}
    cancelled = {k: cur[k] - new.get(k, 0.0) for k in cur if cur[k] - new.get(k, 0.0) > 1e-9}
    increase = {k: new[k] - cur.get(k, 0.0) for k in new if new[k] - cur.get(k, 0.0) > 1e-9}
    if not result.get("order_needed"):
        cancelled = {k: v for k, v in cur.items() if v > 1e-9}
        increase = {}
    for k, q in cancelled.items():
        order["remaining"][k] = max(0.0, cur[k] - q)
        _ledger(loan["loan_id"], "order_cancelled", 0.0, as_of, instrument=k, quantity=q,
                ref="re-planned on the residual: quantity no longer needed is cancelled")
    order["last_replan"] = {"as_of": req["as_of"], "cancelled": cancelled, "increase_requested": increase,
                            "plan_mode": result.get("order_mode")}
    _save(loan)
    if increase:
        _recommend(loan, "recovery_top_up", as_of, {
            "summary": "re-planned on the residual: the open order no longer restores the loan; the larger order "
                       "needs approval and executes after the contractual latency",
            "plan": result, "plan_status": "ready", "replaces_order_of": order["rec_id"], "increase": increase})
    emit("loan.recovery_replanned", loan["loan_id"], {"cancelled": cancelled, "increase_requested": increase},
         "warning" if increase else "info", req["as_of"])


def monitor_all(budget_seconds: float = 200.0) -> dict[str, Any]:
    """Recurring advisory pass over the tenant's active loans (behind the
    ``rc2_advisory_monitoring`` kill switch). Stops at the time budget; the next pass resumes
    with the loans not yet monitored at the current date."""
    import time

    from app.platform import controls as ctl
    p = require_principal()
    if not ctl.get_controls().get("rc2_advisory_monitoring", True):
        return {"skipped": "rc2_advisory_monitoring is off"}
    t0 = time.perf_counter()
    loans = current_connection().fetchall(
        "SELECT loan_id, market, last_monitored_on FROM product_loans WHERE tenant_id=%s AND state IN "
        "('active','in_recovery','settling') ORDER BY CASE WHEN state='in_recovery' THEN 0 WHEN state='settling' "
        "THEN 1 ELSE 2 END, COALESCE(last_monitored_on, ''), loan_id", (p.tenant_id,))
    done, skipped, remaining = [], [], []
    for r in loans:
        if time.perf_counter() - t0 > budget_seconds:
            remaining.append(r["loan_id"])
            continue
        if r["last_monitored_on"] == clock(r["market"], p).isoformat():
            skipped.append(r["loan_id"])
            continue
        done.append(monitor_loan(r["loan_id"]))
    return {"monitored": done, "already_current": skipped, "deferred": remaining,
            "seconds": time.perf_counter() - t0}


def book_summary() -> dict[str, Any]:
    """Tenant-level exposure across active loans (sandbox ledger)."""
    p = require_principal()
    rows = current_connection().fetchall(
        "SELECT loan_id, market, state, stage, body FROM product_loans WHERE tenant_id=%s AND state IN "
        "('active','in_recovery')", (p.tenant_id,))
    by_market: dict[str, dict[str, float]] = {}
    for r in rows:
        loan = {**r, "body": _load(r["body"])}
        m = by_market.setdefault(r["market"], {"loans": 0, "debt": 0.0, "in_call_or_recovery": 0})
        m["loans"] += 1
        m["debt"] += debt(loan)
        m["in_call_or_recovery"] += 1 if (r["state"] == "in_recovery" or (r["stage"] or 0) >= 3) else 0
    return {"by_market": by_market, "advisory_only": True,
            "note": "counts and debt only; the institution-wide risk measures are at /product/book/risk"}


def book_risk(market: str, proposed_loan_id: str | None = None, paths: int = 1000) -> dict[str, Any]:
    """Institution-wide risk of the tenant's active loans in ``market`` (F30): shared
    executable liquidity, simultaneous recoveries on joint paths, connected borrowers,
    concentrations and the book loss distribution; with ``proposed_loan_id`` (an evaluated
    loan) the incremental risk of adding it at its approved amount."""
    from app.rc2.book import BookLoan
    from app.rc2.book import book_risk as _book_risk
    from app.rc2.v3 import engine as V3
    p = require_principal()
    _market(market)
    as_of = clock(market, p)
    conn = current_connection()
    rows = conn.fetchall("SELECT l.loan_id, l.state, l.body, l.recommended_amount, p.borrower_ref, p.holdings, p.cash "
                         "FROM product_loans l JOIN product_portfolios p ON p.tenant_id=l.tenant_id AND "
                         "p.portfolio_id=l.portfolio_id WHERE l.tenant_id=%s AND l.market=%s AND l.state IN "
                         "('active','in_recovery','evaluated')", (p.tenant_id, market))
    book, prop = [], None
    for r in rows:
        hold = {h["symbol"]: float(h["quantity"]) for h in _load(r["holdings"]) if float(h["quantity"]) > 0}
        body = _load(r["body"])
        if r["state"] == "evaluated":
            if r["loan_id"] == proposed_loan_id:
                prop = (r, hold, float(r["recommended_amount"] or 0.0))
            continue
        book.append((r, hold, debt({**r, "body": body}) if body.get("balance") else 0.0))
    if proposed_loan_id and prop is None:
        raise NotFound("the proposed loan is not an evaluated loan of this market")
    syms = sorted({s_ for _, h, _ in book + ([prop] if prop else []) for s_ in h})
    if not syms:
        return {"market": market, "loans": 0, "note": "no active loans"}
    agg = {s_: sum(h.get(s_, 0.0) for _, h, _ in book + ([prop] if prop else [])) for s_ in syms}
    from app.lab import data as labdata
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    pos = labdata.build_position(market, [{"symbol": s_, "quantity": agg[s_]} for s_ in syms], as_of)
    model = V3.build(pos, ContractTerms(annual_rate=0.25 if market == "NGX" else 0.10), LenderPolicy(),
                     paths=int(paths), build_surfaces=False)
    key_of = {i.key.split(":")[1]: i.key for i in model.ins}
    keys = [i.key for i in model.ins]

    def bl(r: dict[str, Any], hold: dict[str, float], d: float) -> BookLoan:
        return BookLoan(r["loan_id"], str(r["borrower_ref"]), {key_of[s_]: q for s_, q in hold.items()}, d,
                        float(r["cash"] or 0.0))
    loans = [bl(r, h, d) for r, h, d in book]
    out = _book_risk(loans, model, keys, proposed=(bl(*prop) if prop else None))
    out.update({"market": market, "as_of": as_of.isoformat(), "loans": len(loans), "paths": int(paths),
                "engine": V3.ENGINE, "advisory_only": True})
    return out


def governance_drift(market: str) -> dict[str, Any]:
    """Assumption drift for the instruments of the tenant's open loans (F55), recorded in the
    governance stream."""
    from app.learning.drift import assumption_drift
    p = require_principal()
    _market(market)
    as_of = clock(market, p)
    rows = current_connection().fetchall(
        "SELECT p.holdings FROM product_loans l JOIN product_portfolios p ON p.tenant_id=l.tenant_id AND "
        "p.portfolio_id=l.portfolio_id WHERE l.tenant_id=%s AND l.market=%s AND l.state IN "
        "('active','in_recovery','evaluated')", (p.tenant_id, market))
    syms = sorted({h["symbol"] for r in rows for h in _load(r["holdings"])})
    out = assumption_drift(market, as_of, syms)
    append_audit("governance_drift_assessed", {"market": market, "as_of": as_of.isoformat(),
                                               "material_drift": out["material_drift"]})
    return out
