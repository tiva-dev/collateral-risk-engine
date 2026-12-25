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
ENGINE_VERSION = "rc2-v0.6.2"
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
    if "integration" in out:
        # An integration credential (custodian/broker adapter) only submits external events.
        out -= {"operator", "approver"}
    return out


FUNCTIONS = ("origination", "transactions", "recovery", "policy", "accounts", "integration")


def require_fn(fn: str, borrower_ref: str | None = None) -> Principal:
    """Function and account permissions (F45, least privilege). A key granted any ``fn:``
    permission may act only in those functions; a key granted any ``account:`` permission
    only on those borrower accounts; ``integration`` keys only ingest external events. Keys
    without such grants keep the role-based behaviour."""
    p = require_principal()
    r = roles(p)
    if fn == "integration":
        if "integration" not in r:
            raise Forbidden("external events need an integration credential")
        return p
    if "integration" in r:
        raise Forbidden("an integration credential can only submit external events and pre-trade checks")
    fns = {x[3:] for x in r if x.startswith("fn:")}
    if fns and fn not in fns:
        raise Forbidden(f"this credential is not permitted the {fn} function (permitted: {sorted(fns)})")
    accts = {x[8:] for x in r if x.startswith("account:")}
    if accts and borrower_ref is not None and str(borrower_ref) not in accts:
        raise Forbidden("this credential is not permitted on this borrower account")
    return p


def _borrower_of(loan: dict[str, Any]) -> str | None:
    p = require_principal()
    r = current_connection().fetchone("SELECT borrower_ref FROM product_portfolios WHERE tenant_id=%s AND portfolio_id=%s",
                                      (p.tenant_id, loan["portfolio_id"]))
    return str(r["borrower_ref"]) if r else None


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
    ok = (role in ("approver", "integration") or (role.startswith("fn:") and role[3:] in FUNCTIONS)
          or (role.startswith("account:") and 0 < len(role) - 8 <= 128))
    if not ok:
        raise ProductError(f"product_role must be approver, integration, fn:<one of {list(FUNCTIONS)}> or "
                           "account:<borrower reference>")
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
    """Sandbox price overlays of the market (for multi-market collateral, of each component
    market: an overlay on a symbol applies wherever it is held)."""
    p = require_principal()
    if p.tenant_kind != "sandbox":
        return {}
    from app.lab.data import components
    ms = components(market)
    rows = current_connection().fetchall(
        "SELECT symbol, effective_on, multiplier FROM product_market_overlays WHERE tenant_id=%s AND market IN ("
        + ",".join(["%s"] * len(ms)) + ") AND active=1", (p.tenant_id, *ms))  # nosec B608 - placeholders only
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
    marked = _reassess_holders(market, sym)
    return {"loans_marked_for_reassessment": marked, "overlay_id": oid, "market": market, "symbol": sym, "effective_on": effective_on.isoformat(),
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
    row = current_connection().fetchone("SELECT market, symbol FROM product_market_overlays WHERE tenant_id=%s AND "
                                        "overlay_id=%s", (p.tenant_id, overlay_id))
    marked = _reassess_holders(row["market"], row["symbol"]) if row else 0
    return {"overlay_id": overlay_id, "active": False, "loans_marked_for_reassessment": marked}


def _reassess_holders(market: str, symbol: str) -> int:
    """F20: a price change (a simulated overlay created or withdrawn) marks the tenant's open
    loans holding ``symbol`` for the next monitoring tick, as ingested market data does;
    otherwise a loan already monitored today would wait for the next session."""
    p = require_principal()
    cur = current_connection().execute(
        "UPDATE product_loans SET last_monitored_on=NULL WHERE tenant_id=%s AND market=%s AND state IN "
        "('active','in_recovery','settling') AND portfolio_id IN (SELECT portfolio_id FROM product_portfolios pf "
        "WHERE pf.tenant_id=%s AND pf.holdings LIKE %s)", (p.tenant_id, market, p.tenant_id, f'%"{symbol}"%'))
    return max(0, int(getattr(cur, "rowcount", 0) or 0))


def _market(market: str) -> None:
    if market not in scope.SCOPE:
        raise ProductError(f"market must be one of {sorted(scope.SCOPE)}")


def _symbols(market: str) -> set[str]:
    from app.lab.data import components, dataset
    return {x for m in components(market) for x in dataset(m)["bars"]}


# ------------------------------------------------------------------ policies

_POLICY_KEYS = {"label", "market", "lender_policy", "contract", "monitoring", "borrower", "economics", "appetite",
                "simulation", "recovery", "allow_partial_collateral", "institutional_restrictions",
                "monitoring_cadence", "decision_method", "time_to_cash", "book_appetite", "stress_test",
                "recovery_target", "currency_conversion"}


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
    method = body.get("decision_method", "time_to_cash")
    if method not in ("time_to_cash", "simulation"):
        raise ProductError("decision_method must be time_to_cash (CRI's method) or simulation (research reference)")
    tt = body.get("time_to_cash")
    if tt is not None:
        if not isinstance(tt, dict) or set(tt) - {"confidence", "first_month_call_share"}:
            raise ProductError("time_to_cash takes confidence and/or first_month_call_share")
        for k_, lo_, hi_ in (("confidence", 0.9, 0.999), ("first_month_call_share", 0.01, 0.5)):
            v_ = tt.get(k_)
            if v_ is not None and (isinstance(v_, bool) or not isinstance(v_, (int, float)) or not lo_ <= v_ <= hi_):
                raise ProductError(f"time_to_cash.{k_} must be a number between {lo_} and {hi_}")
    if body.get("recovery_target") not in (None, "notice", "notice_1in10", "escalation"):
        raise ProductError("recovery_target must be notice (the 5-day notice clears at a 1-in-100 bad week; default), "
                           "notice_1in10 (a 1-in-10 bad week) or escalation (the escalated advisory clears)")
    stt = body.get("stress_test")
    if stt is not None:
        if not isinstance(stt, dict) or set(stt) - {"loans_in_trouble", "rotation_sessions"}:
            raise ProductError("stress_test takes loans_in_trouble (true/false) and/or rotation_sessions")
        if "loans_in_trouble" in stt and not isinstance(stt["loans_in_trouble"], bool):
            raise ProductError("stress_test.loans_in_trouble must be true or false")
        rs = stt.get("rotation_sessions")
        if rs is not None and (isinstance(rs, bool) or not isinstance(rs, int) or not 1 <= rs <= 63):
            raise ProductError("stress_test.rotation_sessions must be a whole number of sessions from 1 (daily) to 63, "
                               "or null")
    ap_in = dict(body.get("appetite") or {})
    if method == "simulation" and ("expected_loss_lifetime" not in ap_in or "p_first_call_5_sessions" not in ap_in):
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
    ba = body.get("book_appetite")
    if ba is not None:
        if not isinstance(ba, dict) or set(ba) - {"max_incremental_es_share", "max_book_es"} or not ba:
            raise ProductError("book_appetite takes max_incremental_es_share and/or max_book_es")
        for k_, v_ in ba.items():
            if isinstance(v_, bool) or not isinstance(v_, (int, float)) or not v_ > 0 or \
                    (k_ == "max_incremental_es_share" and v_ > 1):
                raise ProductError(f"book_appetite.{k_} must be a positive number"
                                   + (" at most 1" if k_ == "max_incremental_es_share" else ""))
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
    if isinstance(ar, bool) or not isinstance(ar, int) or not 0 <= ar <= 3:
        raise ProductError("recovery.approvals_required must be 0 (automatic: the sale advisory and its orders are "
                           "released to the institution's systems as soon as the plan is ready), 1, 2 or 3")
    rec["approvals_required"] = ar
    for k, allowed in (("borrower_cures_calls", (True, False)), ("borrower_at_maturity", ("repay", "default"))):
        if k in rec and rec[k] not in allowed:
            raise ProductError(f"recovery.{k} must be one of {list(allowed)}")
    if "allow_partial_collateral" in body and not isinstance(body["allow_partial_collateral"], bool):
        raise ProductError("allow_partial_collateral must be true or false")
    if "currency_conversion" in body:
        # Naira loans on dollar collateral: what converting the sale proceeds costs this
        # institution and how long it takes (0 and 0 when its treasury converts at once or it
        # keeps the dollars).
        from app.lab.data import conversion_terms, split_market
        if split_market(market)[1] is None:
            raise ProductError("currency_conversion applies only to a loan in another currency than its collateral")
        try:
            cost, days = conversion_terms(body["currency_conversion"])
        except LabDataError as exc:
            raise ProductError(str(exc)) from exc
        body = {**body, "currency_conversion": {"cost": cost, "settlement_days": days}}
    rec.setdefault("borrower_cures_calls", False)
    rec.setdefault("borrower_at_maturity", "repay")
    out = {**{k: v for k, v in body.items() if k in _POLICY_KEYS}, "market": market, "simulation": sim,
           "recovery": rec, "schema": POLICY_SCHEMA, "contract": c.to_dict()}
    if restr:
        out["institutional_restrictions"] = restr
    return out


def create_policy(policy_id: str, body: dict[str, Any]) -> dict[str, Any]:
    p = require("operator")
    require_fn("policy")
    norm = validate_policy(body)
    sub = subscription()
    want = (norm.get("monitoring_cadence") or {}).get("interval_minutes")
    if sub and want is not None and int(want) < int(sub["terms"]["interval_minutes"]):
        raise ProductError(f"the {sub['terms']['name']} plan recalculates every {sub['terms']['interval_minutes']} "
                           f"minutes at most; choose {sub['terms']['interval_minutes']} minutes or longer")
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
    require_fn("policy")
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
    require_fn("accounts", borrower_ref)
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
        # Multi-market collateral: each holding records its market (symbols are unique across them).
        norm.append({"symbol": s, "quantity": float(q),
                     **({"market": compute.sym_market(market, s)} if ("+" in market or "@" in market) else {})})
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
        # With the ingested sessions, as the evaluation sees them (10 Dec 2026: without them a live
        # institution's holdings showed "stale price" while their evaluation used today's prices).
        sup = _feed_supplement({"market": r["market"], "as_of": as_of.isoformat(), "holdings": r["holdings"]})
        r["eligibility"] = compute.eligibility(r["market"], r["holdings"], as_of, ov, supplement=sup or None)
        r["ingested_sessions"] = {k: len(v) for k, v in sup.items()}
    r["scope"] = scope.check(r["market"], r["holdings"], vals, None)
    return r


def update_portfolio(portfolio_id: str, holdings: list[dict[str, Any]], cash: float) -> dict[str, Any]:
    """Replace the holdings and cash of a portfolio whose collateral is not committed to a
    loan (an open loan's collateral changes only through simulated execution)."""
    p = require("operator")
    pf = get_portfolio(portfolio_id)
    require_fn("accounts", pf["borrower_ref"])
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
    # The simulated custodian's position follows the borrower's registered account (no loan
    # holds these shares); shares pledged to another loan cannot be removed (checked).
    _set_holdings(portfolio_id, norm, float(cash), sold=True)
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
    _originations_open()
    pf = get_portfolio(portfolio_id)
    require_fn("origination", pf["borrower_ref"])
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
    used = _plan_charge("assessment", loan_id, (job or {}).get("job_id"))
    return {**loan_view(loan_id), "job": job, "credits_used": used}


def reevaluate(loan_id: str) -> dict[str, Any]:
    require("operator")
    _originations_open()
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
    job = _queue_evaluation(loan, purpose="origination")
    used = _plan_charge("assessment", loan_id, (job or {}).get("job_id"))
    return {**loan_view(loan_id), "job": job, "credits_used": used}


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


def what_if(loan_id: str, ltvs: list[float]) -> dict[str, Any]:
    """What changes with the LTV, for this loan's collateral and policy (nothing is stored)."""
    p = require_principal()
    loan = _loan(loan_id)
    if not ltvs or len(ltvs) > 12 or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 < x < 1.5
                                         for x in ltvs):
        raise ProductError("ltvs: 1 to 12 LTVs, each between 0 and 1.5 (e.g. 0.45 for 45%)")
    pf = get_portfolio(loan["portfolio_id"])
    as_of = clock(loan["market"], p)
    held = [h for h in pf["holdings"] if float(h["quantity"]) > 1e-9]
    c = loan["body"]["policy"]["contract"]
    remaining = int(c["tenor_days"])
    if loan.get("opened_on"):
        remaining = max(1, remaining - (as_of - date.fromisoformat(loan["opened_on"])).days)
    req = {"policy": loan["body"]["policy"], "market": loan["market"], "holdings": held, "cash": float(pf["cash"]),
           "as_of": as_of.isoformat(), "ltvs": [float(x) for x in ltvs], "remaining_days": remaining,
           "overlay": _ov_json(overlays(loan["market"]), [h["symbol"] for h in held])}
    return {"loan_id": loan_id, "as_of": as_of.isoformat(), **compute.what_if(req)}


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
    sup = _feed_supplement(req)
    if sup:
        # F11: the ingested sessions are part of the request (and of its hash), so the
        # result is bound to the exact market-data revisions it used.
        req = {**req, "feed_supplement": sup}
    fq = _feed_quotes(req)
    if fq:
        req = {**req, "feed_quotes": fq}
    if "@" in str(req.get("market") or ""):
        # A loan in another currency: the official rate history is part of the request (and of its
        # hash), so the result is bound to the exact rates it used.
        fxh = compute.fx_history(str(req["market"]))
        if fxh:
            req = {**req, "fx_history": fxh}
    text = _dump(req)
    current_connection().execute(
        "INSERT INTO product_jobs (tenant_id, job_id, kind, loan_id, status, request, request_sha256, engine, "
        "created_by, created_at) VALUES (%s,%s,%s,%s,'queued',%s,%s,%s,%s,%s)",
        (p.tenant_id, jid, kind, loan_id, text, hashlib.sha256(text.encode()).hexdigest(), ENGINE_VERSION, p.actor,
         _now()))
    append_audit("product_job_queued", {"job_id": jid, "kind": kind, "loan_id": loan_id})
    return {"job_id": jid, "kind": kind, "status": "queued", "loan_id": loan_id}


def _feed_supplement(req: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Latest revision of every ingested session up to the request date, for the request's
    instruments (F11)."""
    hs = req.get("holdings") or req.get("holdings_after") or []
    mk_of = {str(h["symbol"]).upper(): compute.holding_market(str(req.get("market") or ""), h) for h in hs
             if req.get("market")}
    syms = sorted(mk_of)
    if not syms or not req.get("market") or not req.get("as_of"):
        return {}
    conn = current_connection()
    try:
        out: dict[str, list[dict[str, Any]]] = {}
        from app.product import datasources
        for sym in syms:
            rows = datasources.supplement_rows(conn, mk_of[sym], sym, str(req["as_of"]))
            if rows:
                out[sym] = rows
        return out
    except Exception as exc:  # noqa: BLE001 - no feed table (older schema): the examined dataset applies
        print(json.dumps({"feed_supplement_failed": f"{type(exc).__name__}: {exc}"[:300]}), flush=True)
        return {}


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
        if ok:
            # F30: the aggregate consequence for the institution's book feeds the decision. The
            # institution's own book appetite (policy input), if set, is a constraint; without
            # it the incremental book risk is reported, never replaced by an arbitrary cap.
            inst = _institution_wide(loan, rec)
            loan["body"]["assessment"]["institution_wide"] = inst
            if inst.get("breaches"):
                ok = False
                _save(loan, state="declined", decision_status="BOOK_APPETITE_EXCEEDED")
            else:
                _save(loan)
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
        if req.get("stress_test"):
            _stress_test_outcome(loan, job, req, result, error)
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
        lim = new_money_limit(loan)
        res_ = result or {}
        ob_after = float(res_.get("obligation_after") or 0.0)
        if tx["status"] == "authorized" and lim is not None and res_.get("risk_increasing") and ob_after > lim + 1e-6:
            # The stress test came in below time-to-cash: new money is held to its figure.
            tx["status"] = "declined"
            tx["assessment"] = {**res_, "authorized": False,
                                "reason": (f"the latest stress test holds new money to {lim:,.0f}; the resulting "
                                           f"obligation would be {ob_after:,.0f}")}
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
        if body["plan_status"] == "ready" and int(r["approvals_required"]) == 0:
            _auto_release(loan, rid)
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
        _prices_on_demand(db, tenant_id, job)
        result: dict[str, Any] | None = None
        error: str | None = None
        import time as _time
        t0 = _time.perf_counter()
        print(json.dumps({"product_job": job_id, "tenant": tenant_id, "kind": job["kind"], "event": "start",
                          "attempt": int(r["attempts"]) + 1}), flush=True)
        try:
            if job["kind"] in SIGNED_JOBS:                   # what gets signed rests on the chain and on Lombard's data as they are now
                _from_the_source(db, tenant_id, job)
            result = _compute(job)
        except Exception as exc:  # noqa: BLE001 - recorded on the job
            error = f"{type(exc).__name__}: {exc}"
        print(json.dumps({"product_job": job_id, "event": "computed", "seconds": round(_time.perf_counter() - t0, 1),
                          "error": (error or "")[:300] or None}), flush=True)
        try:
            with db.transaction(tenant_id):
                published = complete_job(job, result, error, fence=fence)
        except Exception as exc:  # noqa: BLE001 - a job must end, never stay "running" until its lease runs out
            error = f"publishing the result failed: {type(exc).__name__}: {exc}"[:500]
            print(json.dumps({"product_job": job_id, "event": "publish_failed", "error": error}), flush=True)
            with db.transaction(tenant_id):
                published = complete_job(job, None, error, fence=fence)
        if published == "superseded_worker":
            return {"job_id": job_id, "status": "superseded", "error": "lease lost: a newer claim owns this job"}
        return {"job_id": job_id, "status": ("superseded" if published == "superseded_state" else
                                             "failed" if error else "succeeded"), "error": error}
    finally:
        reset_principal(token)


SIGNED_JOBS = {"markets_terms": "terms", "markets_withdrawal": "withdrawal", "markets_levels": "levels"}


def _from_the_source(db: Any, tenant_id: str, job: dict[str, Any]) -> None:
    import time

    from app.onchain import terms
    req = terms.rebuild(SIGNED_JOBS[job["kind"]], job["request"])
    req = {k: v for k, v in req.items() if k not in ("feed_supplement", "feed_quotes", "fx_history")}
    with db.transaction(tenant_id):
        req["as_of"] = clock(str(req["market"])).isoformat()
        more: dict[str, Any] = {"feed_supplement": _feed_supplement(req)}
        stored = _feed_quotes(req)
    more["feed_quotes"] = terms.own_check(stored, req["holdings"], str(req["market"]), time.time())
    job["request"] = {**req, **{k: v for k, v in more.items() if v}}


def _prices_on_demand(db: Any, tenant_id: str, job: dict[str, Any]) -> None:
    """Before computing (10 Dec 2026): a stock nobody has pledged yet has no recent bar in
    Lombard's store; its recent bars are fetched now and the request's ingested sessions are
    read again, so the evaluation uses current prices. Only where provider keys are available
    (the job runner and the worker, not the API); never fatal."""
    import os
    req = job.get("request") or {}
    holdings = req.get("holdings") or req.get("holdings_after")
    if not holdings or not req.get("market") or not (os.environ.get("ALPACA_API_KEY")
                                                    or os.environ.get("NGNMARKET_API_KEY")):
        return
    try:
        from app.platform import ingestion
        got = ingestion.ensure_prices(db, str(req["market"]), list(holdings))
        if got.get("fetched") and "feed_supplement" in req:
            with db.transaction(tenant_id):
                req["feed_supplement"] = _feed_supplement(req)
        print(json.dumps({"product_job": job["job_id"], "event": "prices_on_demand", **got}), flush=True)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"product_job": job["job_id"], "event": "prices_on_demand_failed",
                          "error": str(exc)[:300]}), flush=True)


def _compute(job: dict[str, Any]) -> dict[str, Any]:
    req = job["request"]
    if job["kind"] == "evaluation":
        if req.get("out_of_scope"):
            return {"outcome": "OUT_OF_SCOPE", "decision_status": "OUT_OF_SCOPE", "recommended_amount": 0.0,
                    "explanation": req["out_of_scope"], "scope_version": req.get("scope_version"),
                    "assessment_outcome": {"code": "LEGAL_OR_INSTITUTIONAL_RESTRICTION",
                                           "meaning": "outside the legal, contractual or institution-configured scope",
                                           "reason": "; ".join(req["out_of_scope"])}}
        return compute.with_supplement(req, compute.evaluate)
    if job["kind"] == "recovery_plan":
        return compute.with_supplement(req, compute.recovery_plan)
    if job["kind"] == "conditional_risk":
        return compute.with_supplement(req, compute.monitor)
    if job["kind"] == "transaction":
        return compute.with_supplement(req, compute.assess_transaction)
    if job["kind"] == "markets_terms":
        return compute.with_supplement(req, compute.markets_terms)
    if job["kind"] == "markets_withdrawal":
        return compute.with_supplement(req, compute.markets_withdrawal)
    if job["kind"] == "markets_view":
        return compute.with_supplement(req, compute.markets_view)
    if job["kind"] == "markets_levels":
        return compute.with_supplement(req, compute.markets_levels)
    raise ProductError(f"unknown job kind {job['kind']}")


# F50: urgent risk work first (recovery plans, then transaction assessments), then
# capacity refreshes and conditional assessments, then new origination.
PUBLIC_JOBS = {"markets_terms", "markets_withdrawal", "markets_view"}      # anyone may ask: at most half of a pass
JOB_PRIORITY = {"recovery_plan": 0, "transaction": 1, "markets_levels": 1, "markets_terms": 2, "markets_withdrawal": 2, "markets_view": 4, "conditional_risk": 2, "evaluation": 3}


def partition() -> tuple[int, int]:
    """(index, count) of this worker among parallel workers (Cloud Run job tasks)."""
    import os
    try:
        n = max(1, int(os.environ.get("CLOUD_RUN_TASK_COUNT", "1")))
        k = int(os.environ.get("CLOUD_RUN_TASK_INDEX", "0")) % n
    except ValueError:
        return 0, 1
    return k, n


def in_partition(key: str, part: tuple[int, int] | None = None) -> bool:
    k, n = part or partition()
    return n == 1 or int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % n == k


def pending_jobs(db: Any, limit: int = 20, part: tuple[int, int] | None = None) -> list[dict[str, Any]]:
    """Runnable jobs by priority, fair across tenants (round-robin within a priority level),
    restricted to this worker's partition (by tenant)."""
    with db.transaction("*") as conn:
        # the oldest of each kind from each tenant: a thousand of one can't hide another's urgent one
        rows = conn.fetchall(
            "SELECT tenant_id, job_id, created_by, kind, request, tenant_kind FROM ("
            "SELECT p.tenant_id, p.job_id, p.created_by, p.kind, p.request, p.created_at, t.kind AS tenant_kind, "
            "ROW_NUMBER() OVER (PARTITION BY p.tenant_id, p.kind ORDER BY p.created_at) AS place FROM product_jobs p "
            "JOIN tenants t ON t.tenant_id=p.tenant_id WHERE t.status='active' AND "
            "(p.status='queued' OR (p.status='running' AND p.lease_until < %s))) q "
            "WHERE place <= %s ORDER BY created_at", (_now(), limit))
    rows = [r for r in rows if in_partition(r["tenant_id"], part)]

    def prio(r: dict[str, Any]) -> int:
        base = JOB_PRIORITY.get(r["kind"], 9)
        if r["kind"] == "evaluation":
            base += 0 if (_load(r["request"]) or {}).get("purpose") == "capacity_refresh" else 1
        return base
    out: list[dict[str, Any]] = []
    for level in sorted({prio(r) for r in rows}):
        by_t: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            if prio(r) == level:
                by_t.setdefault(r["tenant_id"], []).append(r)
        while any(by_t.values()):
            for t in sorted(by_t):
                if by_t[t]:
                    out.append(by_t[t].pop(0))
    public = [r for r in out if r["kind"] in PUBLIC_JOBS]
    late = {id(r) for r in public[limit // 2:]}
    out = [r for r in out if id(r) not in late] + public[limit // 2:]
    return [{k: v for k, v in r.items() if k != "request"} for r in out[:limit]]


def search_instruments(q: str, market: str = "ALL", limit: int = 20) -> dict[str, Any]:
    """Instruments Lombard can value, by symbol prefix or name (11 Dec 2026: one search across
    every market; a symbol in two markets is listed once per market)."""
    require_principal()
    from app.lab import data as labdata
    qq = q.strip().upper()
    mkts = list(labdata.components(market)) if market not in labdata.DATASETS else [market]
    exact: list[dict[str, Any]] = []
    prefix: list[dict[str, Any]] = []
    named: list[dict[str, Any]] = []
    for m_ in mkts:
        try:
            ds = labdata.dataset(m_)
        except Exception:  # noqa: BLE001, S112 - no dataset for this market here
            continue
        index = getattr(ds["bars"], "index", None)
        for sym in ds["bars"]:
            name = str((index or {}).get(sym, {}).get("name") or "")
            row = {"symbol": sym, "market": m_, "name": name or None,
                   "asset_type": labdata.asset_type(m_, sym).value}
            if not qq:
                prefix.append(row)
            elif sym == qq:
                exact.append(row)
            elif sym.startswith(qq):
                prefix.append(row)
            elif len(qq) >= 3 and qq in name.upper():
                named.append(row)
            if len(exact) + len(prefix) + len(named) > 4 * limit and qq:
                break
    order = {"CRYPTO": 0, "NGX": 1, "US": 2}
    rows = (sorted(exact, key=lambda x: order.get(x["market"], 9)) + sorted(prefix, key=lambda x: (len(x["symbol"]), x["symbol"]))
            + sorted(named, key=lambda x: x["symbol"]))
    return {"query": q, "market": market, "instruments": rows[:limit]}


def watchlist(db: Any) -> list[dict[str, Any]]:
    """Every loan whose collateral the live watcher follows (all institutions): active and in
    recovery, with each holding's market and quantity (app.platform.watcher)."""
    from app.lab.data import components, market_of_symbol, split_market
    with db.transaction("*") as conn:
        rows = conn.fetchall("SELECT l.tenant_id, l.loan_id, l.market, l.body, p.holdings FROM product_loans l JOIN "
                             "product_portfolios p ON p.tenant_id=l.tenant_id AND p.portfolio_id=l.portfolio_id "
                             "JOIN tenants t ON t.tenant_id=l.tenant_id WHERE t.status='active' AND "
                             "l.state IN ('active','in_recovery')")
    out = []
    for r in rows:
        base = split_market(r["market"])[0]
        comps = components(r["market"])
        hold = []
        for h in _load(r["holdings"]) or []:
            m_ = str(h.get("market") or (comps[0] if len(comps) == 1 else market_of_symbol(base, str(h["symbol"]))))
            hold.append({"market": m_, "symbol": str(h["symbol"]).upper(), "quantity": float(h["quantity"])})
        lm = (_load(r["body"]) or {}).get("latest_monitoring") or {}
        out.append({"tenant_id": r["tenant_id"], "loan_id": r["loan_id"], "market": r["market"], "holdings": hold,
                     "levels": watch_levels(lm)})
    return out


def watch_levels(lm: dict[str, Any]) -> dict[str, Any] | None:
    """The live levels for the watcher from the loan's latest check (11 Dec 2026). The method's
    warning and margin-call levels are the most the obligation may be for the collateral as it
    stood at that check; recomputed at every check (volatility, liquidity, the portfolio, the
    debt), so they move through the loan's life. As collateral values: the warning (or call)
    is reached when the collateral's live value falls to obligation x value / level."""
    v = lm.get("collateral_value")
    ob = (lm.get("margin_call_warning") or {}).get("obligation_with_interest") or lm.get("debt")
    if not v or not ob:
        return None
    out: dict[str, Any] = {"checked_value": float(v), "obligation": float(ob), "as_of": lm.get("as_of"),
                           "stage": lm.get("stage")}
    for name, lvl in (("warning_value", lm.get("warning_level")), ("call_value", lm.get("call_threshold"))):
        if lvl and float(lvl) > 0:
            out[name] = float(ob) * float(v) / float(lvl)
    return out


def principal_for_job(row: dict[str, Any]) -> Principal:
    # Jobs run as the system on behalf of the tenant (the requester is recorded on the job).
    return Principal(tenant_id=row["tenant_id"], role="system", key_id="product-worker",
                     tenant_kind=row.get("tenant_kind") or "client")


def withdraw_loan(loan_id: str, reason: str) -> dict[str, Any]:
    """Withdraw a proposal that will not be booked (F28): the collateral reserved for it at
    proposal is released, so an abandoned evaluation never keeps shares encumbered. The loan
    is recorded as declined with the withdrawal reason; any open evaluation job publishes
    nothing (its state fingerprint no longer matches)."""
    p = require("operator")
    if not isinstance(reason, str) or not 10 <= len(reason.strip()) <= 1000:
        raise ProductError("a reason of 10-1000 characters is required")
    loan = _loan(loan_id, lock=True)
    require_fn("origination", _borrower_of(loan))
    if loan["state"] not in ("proposed", "evaluating", "evaluated"):
        raise Conflict(f"only an unbooked proposal can be withdrawn (state {loan['state']})")
    from app.product import custody
    custody.set_status(current_connection(), p.tenant_id, loan_id, "released")
    loan["body"]["withdrawn"] = {"on": _now(), "by": p.actor, "reason": reason}
    _save(loan, state="declined", decision_status="WITHDRAWN")
    append_audit("product_loan_withdrawn", {"loan_id": loan_id, "reason": reason})
    emit("loan.withdrawn", loan_id, {"reason": reason})
    return loan_view(loan_id)


def book_loan(loan_id: str, amount: float, reason: str) -> dict[str, Any]:
    """Simulated drawdown (sandbox only): the amount may not exceed the confirmed
    recommendation. No money moves."""
    p = require_sandbox()
    require("operator")
    _originations_open()
    from app.platform import controls as ctl
    if not ctl.get_controls().get("rc2_evaluations_enabled", True):
        raise Conflict("new lending is disabled by the rc2_evaluations_enabled control")
    loan = _loan(loan_id, lock=True)
    require_fn("transactions", _borrower_of(loan))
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
            "stress_test": b.get("stress_test"), "stress_test_last_queued": b.get("stress_test_last_queued"),
            "latest_monitoring": b.get("latest_monitoring"), "transactions": list((b.get("transactions") or {}).values()),
            "liens": _liens(loan_id),
            "evaluation_job_id": loan["evaluation_job_id"], "monitoring_history": mon, "recommendations": recs,
            "simulated": bool(loan["sandbox"]), "advisory_only": True, "borrower_ref": _borrower_of(loan),
            "terms": {k: (b.get("policy") or {}).get("contract", {}).get(k) for k in
                      ("tenor_days", "annual_rate", "margin_call_grace_sessions", "settlement_days")}}


def list_loans(state: str | None = None) -> list[dict[str, Any]]:
    """The institution's loans, each with the borrower reference and a compact ``summary`` of
    the latest monitoring pass (LTV now, margin-call level, cushion, chance of a call), so a
    loan book can be listed without loading every loan."""
    p = require_principal()
    sql = ("SELECT l.loan_id, l.portfolio_id, l.policy_id, l.policy_version, l.market, l.state, l.requested_amount, "
           "l.recommended_amount, l.decision_status, l.principal, l.stage, l.call_open, l.opened_on, l.closed_on, "
           "l.last_monitored_on, l.body, pf.borrower_ref FROM product_loans l LEFT JOIN product_portfolios pf "
           "ON pf.tenant_id=l.tenant_id AND pf.portfolio_id=l.portfolio_id WHERE l.tenant_id=%s")
    args: list[Any] = [p.tenant_id]
    if state:
        sql += " AND l.state=%s"
        args.append(state)
    rows = current_connection().fetchall(sql + " ORDER BY l.created_at", args)
    for r in rows:
        r["summary"] = loan_summary(_load(r.pop("body")) or {})
    return rows


def loan_summary(b: dict[str, Any]) -> dict[str, Any]:
    """Compact reading of a loan body for lists: the latest monitoring pass when the loan is
    booked, otherwise the assessment at origination."""
    mon = b.get("latest_monitoring") or {}
    a = b.get("assessment") or {}
    co = mon.get("call_outlook") or {}
    ref = a.get("monitoring_reference") or {}
    value = mon.get("collateral_value") if mon else a.get("collateral_value")
    owed = mon.get("debt") if mon else None
    warn = mon.get("margin_call_warning") or {}
    return {"maturity_on": b.get("maturity_on"), "as_of": mon.get("as_of"), "debt": owed,
            "collateral_value": value,
            "ltv": (owed / value) if owed is not None and value else None,
            "call_ltv": co.get("call_ltv") or ref.get("call_ltv"),
            "fall_to_call": co.get("fall_to_call"),
            "p_call_within": co.get("p_call_within"), "p_call_during_term": co.get("p_call_during_term"),
            "safe_waiting_sessions": mon.get("safe_waiting_sessions"), "stage_label": mon.get("stage_label"),
            "recommended_action": mon.get("recommended_action"), "warning_active": warn.get("active"),
            "starting_ltv": a.get("recommended_ltv"),
            "stress_as_of": (b.get("stress_test") or {}).get("as_of"),
            "stress_disagreement": (b.get("stress_test") or {}).get("disagreement")}


def loan_history(loan_id: str, limit: int = 120) -> dict[str, Any]:
    """The loan's LTV over its monitoring passes (oldest first): debt, collateral value, stage."""
    p = require_principal()
    _loan(loan_id)
    rows = current_connection().fetchall(
        "SELECT as_of, stage, body, created_at FROM product_monitoring WHERE tenant_id=%s AND loan_id=%s "
        "ORDER BY as_of DESC, created_at DESC LIMIT %s", (p.tenant_id, loan_id, max(1, min(int(limit), 500))))
    seen: dict[str, dict[str, Any]] = {}
    for r in rows:  # newest pass per session
        if r["as_of"] in seen:
            continue
        b = _load(r["body"]) or {}
        v, d = b.get("collateral_value"), b.get("debt")
        seen[r["as_of"]] = {"as_of": r["as_of"], "stage": r["stage"], "debt": d, "collateral_value": v,
                            "ltv": (d / v) if d is not None and v else None}
    return {"loan_id": loan_id, "points": sorted(seen.values(), key=lambda x: x["as_of"])}


def collateral_detail(loan_id: str) -> dict[str, Any]:
    """The pledged holdings now: quantity, price, change on the previous session, the live quote
    (bid, ask, spread) when one is fresh, and the value at the bid."""
    from app.product import datasources
    p = require_principal()
    loan = _loan(loan_id)
    pf = get_portfolio(loan["portfolio_id"])
    m = loan["market"]
    as_of = clock(m, p)
    cal = [d for d in calendar(m) if d < as_of]
    prev = cal[-1] if cal else None
    ov = overlays(m)
    now_v = compute.values(m, pf["holdings"], as_of, ov)
    prev_v = compute.values(m, pf["holdings"], prev, ov) if prev else {}
    out = []
    conn = current_connection()
    for h in pf["holdings"]:
        sym, q = str(h["symbol"]).upper(), float(h["quantity"])
        v = now_v.get(sym)
        price = v / q if v is not None and q else None
        pv = prev_v.get(sym)
        quote = datasources.latest_quote(conn, compute.sym_market(m, sym), sym)
        out.append({"symbol": sym, "quantity": q, "price": price, "value": v,
                    "change": (v / pv - 1) if v is not None and pv else None,
                    "bid": quote["bid"] if quote else None, "ask": quote["ask"] if quote else None,
                    "spread": quote["spread"] if quote else None, "quoted_at": quote["quoted_at"] if quote else None,
                    "value_at_bid": q * quote["bid"] if quote else v})
    return {"loan_id": loan_id, "market": m, "as_of": as_of.isoformat(), "previous_session": prev.isoformat() if prev
            else None, "holdings": out, "simulated_prices": pf["valuation"]["simulated_prices"]}


def borrower_payment(loan_id: str, amount: float, reason: str) -> dict[str, Any]:
    """Simulated external repayment by the borrower (sandbox): reduces the obligation; a
    repayment in full closes the loan and releases the collateral."""
    p = require_sandbox()
    require("operator")
    loan = _loan(loan_id, lock=True)
    require_fn("transactions", _borrower_of(loan))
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
    _reassess(loan_id)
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
                     "substitution", "release", "portfolio_trade", "transfer", "refinancing", "resizing")
# Simulated execution of a trade inside the pledged account is valued at the session's actual
# close less the policy's estimated spread cost (sandbox: no broker is connected).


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
    require_fn("transactions", _borrower_of(loan))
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
    if kind == "refinancing" and raw_amount is None:
        raw_amount = 0.0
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
        lim = loan["body"].get("facility_limit")
        if lim is not None and ob_after > float(lim) + 1e-6:
            raise ProductError(f"the drawdown would take the obligation to {ob_after:,.2f}, above the facility limit "
                               f"{float(lim):,.2f} (assess a resizing first)")
    elif kind == "repayment":
        ob_after = max(0.0, cur_debt - float(amount))
    elif kind == "refinancing":
        # Outstanding obligation rolled onto new terms from today (tenor and/or rate), with
        # any additional cash advanced through the same accounting model.
        new_t = params.get("tenor_days")
        if isinstance(new_t, bool) or not isinstance(new_t, int) or not 1 <= new_t <= 730:
            raise ProductError("params.tenor_days must be a whole number of days in [1, 730]")
        rate = params.get("annual_rate", c.get("annual_rate"))
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= float(rate) <= 1:
            raise ProductError("params.annual_rate must be a number in [0, 1]")
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, (int, float)) or raw_amount < 0:
            raise ProductError("params.amount (additional cash, default 0) must be a non-negative number")
        remaining = int(new_t)
        extra = float(drawdown({**c, "tenor_days": remaining, "annual_rate": float(rate)}, amount).obligation) \
            if amount > 0 else 0.0
        ob_after = cur_debt + extra
    elif kind == "resizing":
        # A facility limit is assessed as if fully drawn: the worst obligation it permits.
        lim = params.get("limit")
        if isinstance(lim, bool) or not isinstance(lim, (int, float)) or not lim > 0:
            raise ProductError("params.limit must be a positive number")
        ob_after = max(cur_debt, float(drawdown({**c, "tenor_days": remaining}, float(lim)).obligation)) \
            if loan["state"] == "active" else float(drawdown(c, float(lim)).obligation)
    else:
        ob_after = cur_debt
    conv = params.get("convert")
    if conv is not None:
        # Convert one pledged asset into another (ETH into USDT, one share into another): the
        # proceeds of the sale, less the policy's spread cost, buy the other asset at the
        # session's prices; no cash is left over.
        if kind != "portfolio_trade":
            raise ProductError("params.convert applies to a portfolio trade")
        if not isinstance(conv, dict):
            raise ProductError("params.convert is {from, quantity, to}")
        src, dst, q_ = str(conv.get("from", "")).upper(), str(conv.get("to", "")).upper(), conv.get("quantity")
        if not src or not dst or src == dst:
            raise ProductError("params.convert names two different instruments")
        if isinstance(q_, bool) or not isinstance(q_, (int, float)) or not (q_ > 0 and math.isfinite(q_)):
            raise ProductError("params.convert.quantity must be a positive number")
        _norm_holdings(loan["market"], [{"symbol": src, "quantity": q_}, {"symbol": dst, "quantity": 1.0}])
        ov_ = overlays(loan["market"])
        cost_ = float((loan["body"]["policy"].get("lender_policy") or {}).get("liquidation_spread", 0.002) or 0.002)
        vs_ = compute.values(loan["market"], [{"symbol": src, "quantity": float(q_)}], as_of, ov_)
        unit_ = compute.values(loan["market"], [{"symbol": dst, "quantity": 1.0}], as_of, ov_)
        if src not in vs_ or dst not in unit_ or unit_[dst] <= 0:
            raise ProductError("no actual close for a converted instrument at the current session")
        buy_q = vs_[src] * (1 - cost_) / (unit_[dst] * (1 + cost_))
        params = {**{k: v for k, v in params.items() if k != "convert"}, "convert": {"from": src, "to": dst, "quantity": float(q_)},
                  "sell": [{"symbol": src, "quantity": float(q_)}], "buy": [{"symbol": dst, "quantity": buy_q}]}
    add = _norm_holdings(loan["market"], params.get("add") or params.get("buy"))
    rem = _norm_holdings(loan["market"], params.get("remove") or params.get("sell"))
    if kind == "collateral_addition" and (not add or rem):
        raise ProductError("a collateral addition lists params.add only")
    if kind == "collateral_withdrawal" and (not rem or add):
        raise ProductError("a collateral withdrawal lists params.remove only")
    if kind == "substitution" and not (add and rem):
        raise ProductError("a substitution lists both params.add and params.remove")
    if kind == "portfolio_trade" and not (add or rem):
        raise ProductError("a portfolio trade lists params.buy and/or params.sell")
    if kind == "transfer":
        dest = params.get("to_portfolio_id")
        if not rem or add or not isinstance(dest, str):
            raise ProductError("a transfer lists params.remove and params.to_portfolio_id")
        dpf = get_portfolio(dest)
        if dpf["market"] != loan["market"] or dest == loan["portfolio_id"]:
            raise ProductError("a transfer goes to another portfolio in the same market")
    if kind in ("refinancing", "resizing") and (add or rem):
        raise ProductError(f"a {kind} does not change collateral (assess collateral changes separately)")
    if kind == "release":
        rem = holdings
    holdings_after = _apply_holdings(holdings, add, rem)
    trade_cash = 0.0
    if kind == "portfolio_trade":
        ov = overlays(loan["market"])
        cost = float((loan["body"]["policy"].get("lender_policy") or {}).get("liquidation_spread", 0.002) or 0.002)
        vb = compute.values(loan["market"], add, as_of, ov)
        vs = compute.values(loan["market"], rem, as_of, ov)
        if len(vb) != len(add) or len(vs) != len(rem):
            raise ProductError("no actual close for a traded instrument at the current session")
        trade_cash = sum(vs.values()) * (1 - cost) - sum(vb.values()) * (1 + cost)
        if cash + trade_cash < -1e-6:
            raise ProductError("the purchase exceeds the cash in the pledged account")
        # A conversion spends exactly its proceeds: rounding can leave a few billionths below zero.
        cash = max(0.0, cash + trade_cash)
    tx_id = _id("tx")
    req = {"tx_id": tx_id, "kind": kind, "market": loan["market"], "policy": loan["body"]["policy"],
           "as_of": as_of.isoformat(), "obligation_after": ob_after, "obligation_before": cur_debt,
           "holdings_after": holdings_after, "cash_after": cash, "remaining_days": remaining,
           "overlay": _ov_json(overlays(loan["market"]), [h["symbol"] for h in holdings_after])}
    fp = state_fingerprint(loan_id)
    txs = loan["body"].setdefault("transactions", {})
    txs[tx_id] = {"tx_id": tx_id, "kind": kind, "params": params, "reason": reason, "status": "assessing",
                  "holdings_before": holdings, "cash_before": float(pf["cash"]), "obligation_before": cur_debt,
                  "obligation_after": ob_after, "holdings_after": holdings_after, "cash_after": cash,
                  "trade_cash": trade_cash, "remaining_days_after": remaining, "as_of": as_of.isoformat(),
                  "state_fingerprint": fp, "requested_by": p.actor, "requested_at": _now()}
    job = create_job("transaction", loan_id, {**req, "state_fingerprint": fp})
    txs[tx_id]["job_id"] = job["job_id"]
    _save(loan)
    append_audit("product_transaction_proposed", {"loan_id": loan_id, "tx_id": tx_id, "kind": kind,
                                                  "obligation_after": ob_after})
    return {"tx_id": tx_id, "status": "assessing", "job": job, "obligation_after": ob_after,
            "holdings_after": holdings_after}


def _matches(tx: dict[str, Any], sell: dict[str, float], withdraw: dict[str, float]) -> bool:
    """Whether an authorised transaction covers a requested change: the requested sales and
    withdrawals of pledged units are no more than the transaction authorised, instrument by
    instrument (a smaller part of an authorised trade is covered; anything else is not)."""
    prm = tx.get("params") or {}
    kind = tx.get("kind")
    out = {h["symbol"]: float(h["quantity"]) for h in (prm.get("sell") or prm.get("remove") or [])
           if isinstance(h, dict) and "symbol" in h}
    if kind == "release":
        out = {h["symbol"]: float(h["quantity"]) for h in tx.get("holdings_before") or []} or {"*": float("inf")}
    ask = {k: sell.get(k, 0.0) + withdraw.get(k, 0.0) for k in set(sell) | set(withdraw)}
    if "*" in out:
        return True
    return all(q <= out.get(k, 0.0) * (1 + 1e-6) + 1e-9 for k, q in ask.items() if q > 0)


def pre_trade_check(source: str, body: dict[str, Any]) -> dict[str, Any]:
    """A custodian's or broker's question before it moves pledged units: is this sale,
    conversion or withdrawal on this account allowed? Allowed when it touches only units no
    CRI-assessed loan holds a lien on, or when Lombard has authorised that change for the loan
    and the authorisation is still valid (same loan state and session). Otherwise it is
    blocked, the lender is notified, and the change must be assessed in Lombard first."""
    p = require_fn("integration")
    acct = body.get("custody_account")
    if not isinstance(acct, str) or not acct:
        raise ProductError("custody_account is required")

    def legs(k: str) -> dict[str, float]:
        out: dict[str, float] = {}
        for h in body.get(k) or []:
            q = h.get("quantity") if isinstance(h, dict) else None
            sym = str((h or {}).get("symbol", "")).upper() if isinstance(h, dict) else ""
            if not sym or isinstance(q, bool) or not isinstance(q, (int, float)) or not (q > 0 and math.isfinite(q)):
                raise ProductError(f"invalid {k} leg {h}")
            out[sym] = out.get(sym, 0.0) + float(q)
        return out
    sell, withdraw, buy = legs("sell"), legs("withdraw"), legs("buy")
    if not (sell or withdraw or buy):
        raise ProductError("name at least one sell, withdraw or buy leg")
    conn = current_connection()
    rows = conn.fetchall("SELECT loan_id, symbol, quantity FROM product_collateral_liens WHERE tenant_id=%s AND "
                         "custody_account=%s AND status IN ('reserved','pledged')", (p.tenant_id, acct))
    pos = {r["symbol"]: float(r["quantity"]) for r in conn.fetchall(
        "SELECT symbol, quantity FROM product_custody_positions WHERE tenant_id=%s AND custody_account=%s",
        (p.tenant_id, acct))}
    enc: dict[str, float] = {}
    loans_: set[str] = set()
    for r in rows:
        enc[r["symbol"]] = enc.get(r["symbol"], 0.0) + float(r["quantity"])
        loans_.add(r["loan_id"])
    # Units that leave the account beyond what is free of liens.
    touched = {k: max(0.0, (sell.get(k, 0.0) + withdraw.get(k, 0.0)) - max(0.0, pos.get(k, 0.0) - enc.get(k, 0.0)))
               for k in set(sell) | set(withdraw)}
    touched = {k: v for k, v in touched.items() if v > 1e-9 and enc.get(k)}
    base = {"custody_account": acct, "source": source, "checked_at": _now(),
            "request": {"sell": sell, "withdraw": withdraw, "buy": buy}}
    if not touched:
        out = {**base, "allowed": True, "loan_id": None, "tx_id": None,
               "reason": "no pledged units are affected" if not rows else "only units free of any lien are affected"}
        append_audit("product_pre_trade_check", out)
        return out
    for lid in sorted(loans_):
        loan = _loan(lid)
        as_of = clock(loan["market"], p).isoformat()
        fp = state_fingerprint(lid)
        for tx in (loan["body"].get("transactions") or {}).values():
            if tx.get("status") == "authorized" and tx.get("as_of") == as_of and tx.get("state_fingerprint") == fp \
                    and tx.get("kind") in ("portfolio_trade", "substitution", "collateral_withdrawal", "transfer",
                                           "release") and _matches(tx, sell, withdraw):
                out = {**base, "allowed": True, "loan_id": lid, "tx_id": tx["tx_id"],
                       "reason": f"authorised by Lombard ({tx['kind'].replace('_', ' ')}, assessed {tx.get('assessed_at')})"}
                append_audit("product_pre_trade_check", out)
                return out
    only = min(loans_) if len(loans_) == 1 else None
    out = {**base, "allowed": False, "loan_id": only, "tx_id": None, "pledged": touched,
           "reason": ("these units are pledged to a loan and Lombard has not authorised this change (or the "
                      "authorisation is out of date): assess it in Lombard first")}
    append_audit("product_pre_trade_check", out)
    for l_ in sorted(loans_):
        emit("loan.trade_blocked", l_, {"custody_account": acct, "pledged": touched, "source": source}, "warning",
             clock(_loan(l_)["market"], p).isoformat())
    return out


def execute_transaction(loan_id: str, tx_id: str, reason: str) -> dict[str, Any]:
    """Apply an authorised transaction (simulated, sandbox). The loan's financial state must
    be the version the assessment was computed on (F43)."""
    p = require_sandbox()
    require("operator")
    if len(reason.strip()) < 10:
        raise ProductError("a reason of at least 10 characters is required")
    loan = _loan(loan_id, lock=True)
    require_fn("transactions", _borrower_of(loan))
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
    if kind == "initial_drawdown":
        # Booking verifies the authorised transaction itself (F17), so it is marked executed
        # only after the booking succeeds.
        book_loan(loan_id, float(tx["params"]["amount"]), reason)
        loan = _loan(loan_id, lock=True)
        done = loan["body"]["transactions"][tx_id]
        done["status"] = "executed"
        done["executed_at"] = _now()
        _save(loan)
        return loan_view(loan_id)
    tx["status"] = "executed"
    tx["executed_at"] = _now()
    _save(loan)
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
    elif kind == "refinancing":
        from app.rc2.accounting import drawdown
        c = loan["body"]["policy"]["contract"]
        _accrue(loan, as_of)
        prm = tx["params"]
        rate = float(prm.get("annual_rate", c.get("annual_rate")))
        new_c = {**c, "tenor_days": int(prm["tenor_days"]), "annual_rate": rate}
        extra = float(prm.get("amount") or 0.0)
        if extra > 0:
            dd = drawdown(new_c, extra)
            loan["body"]["balance"]["principal"] = float(loan["body"]["balance"]["principal"]) + float(dd.obligation)
            _ledger(loan_id, "disbursement", float(dd.cash_disbursed), as_of,
                    ref=f"simulated refinancing advance (obligation {float(dd.obligation):,.2f}): {reason}")
        # The outstanding obligation is carried onto the new terms from today: the contract
        # history (previous terms, accrued amounts) is kept in the amendment record.
        loan["body"].setdefault("amendments", []).append(
            {"on": as_of.isoformat(), "tx_id": tx_id, "previous": {k: c.get(k) for k in ("tenor_days", "annual_rate")},
             "previous_opened_on": loan["opened_on"], "carried_obligation": debt(loan)})
        loan["body"]["policy"]["contract"] = {**c, "annual_rate": rate,
                                             "tenor_days": int(prm["tenor_days"]) +
                                             (as_of - date.fromisoformat(loan["opened_on"])).days}
        loan["body"]["maturity_on"] = (as_of + timedelta(days=int(prm["tenor_days"]))).isoformat()
        _ledger(loan_id, "contract_amendment", 0.0, as_of,
                ref=f"refinanced: {int(prm['tenor_days'])} days from today at {rate:.4%}: {reason}")
        _save(loan, principal=float(loan["principal"] or 0) + (float(drawdown(new_c, extra).obligation)
                                                               if extra > 0 else 0.0))
    elif kind == "resizing":
        loan["body"]["facility_limit"] = float(tx["params"]["limit"])
        _ledger(loan_id, "contract_amendment", 0.0, as_of,
                ref=f"facility limit set to {float(tx['params']['limit']):,.2f}: {reason}")
        _save(loan)
    else:
        pf = get_portfolio(loan["portfolio_id"])
        cash_after = float(tx.get("cash_after", pf["cash"])) if kind == "portfolio_trade" else float(pf["cash"])
        _set_holdings(loan["portfolio_id"], tx["holdings_after"], cash_after, sold=(kind == "portfolio_trade"))
        if kind == "transfer":
            from app.product import custody
            dest = tx["params"]["to_portfolio_id"]
            dpf = get_portfolio(dest)
            moved = _norm_holdings(loan["market"], tx["params"]["remove"])
            try:
                custody.move_position(current_connection(), p.tenant_id, custody.account_for(pf),
                                      custody.account_for(dpf), moved)
            except ValueError as exc:
                raise Conflict(str(exc)) from exc
            _set_holdings(dest, _apply_holdings([{"symbol": h["symbol"], "quantity": float(h["quantity"])}
                                                 for h in dpf["holdings"]], moved, []), float(dpf["cash"]))
        _ledger(loan_id, "collateral_" + ("release" if kind == "release" else "change"), float(tx.get("trade_cash", 0.0))
                if kind == "portfolio_trade" else 0.0, as_of,
                ref=f"{kind}: " + ", ".join(f"{h['symbol']} {h['quantity']:,.4f}" for h in tx["holdings_after"]))
        if kind == "release":
            _close(_loan(loan_id, lock=True), as_of, "released")
    append_audit("product_transaction_executed_simulated", {"loan_id": loan_id, "tx_id": tx_id, "kind": kind})
    _reassess(loan_id)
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
    if kind in RECOVERY_KINDS and need == 0 and body.get("plan_status") == "ready":
        _auto_release(loan, rid)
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
    require_fn("recovery", _borrower_of(_loan(r["loan_id"])))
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
        out = _release_recovery(loan, rec_id, body, as_of)
        if out:
            return out
    else:
        _set_rec(rec_id, "executed")
    return {"rec_id": rec_id, "status": "approved", "approvals": len(approvals)}


def _release_recovery(loan: dict[str, Any], rec_id: str, body: dict[str, Any], as_of: date) -> dict[str, Any] | None:
    """Release an approved sale advisory: the orders go to the institution's systems (webhook);
    the CRI never places them. Returns a response when no order is needed."""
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
    return None


def _auto_release(loan: dict[str, Any], rec_id: str) -> None:
    """Automatic approval mode (policy recovery.approvals_required = 0, itself approved by two
    people): a ready sale advisory is released at once. Advisory only: the institution's system
    receives the orders and decides how to execute them."""
    p = require_principal()
    conn = current_connection()
    r = conn.fetchone("SELECT * FROM product_recommendations WHERE tenant_id=%s AND rec_id=%s", (p.tenant_id, rec_id))
    if r is None or r["status"] != "open" or int(r["approvals_required"]) != 0 or r["kind"] not in RECOVERY_KINDS:
        return
    body = _load(r["body"])
    if body.get("plan_status") != "ready":
        return
    approvals = [{"key_id": "policy", "actor": "policy:automatic", "person": None, "at": _now(),
                  "reason": f"automatic release under policy {loan['policy_id']} v{loan['policy_version']}"}]
    conn.execute("UPDATE product_recommendations SET approvals=%s WHERE tenant_id=%s AND rec_id=%s",
                 (_dump(approvals), p.tenant_id, rec_id))
    append_audit("product_recommendation_auto_released", {"rec_id": rec_id, "kind": r["kind"],
                                                          "policy_id": loan["policy_id"],
                                                          "policy_version": loan["policy_version"]})
    _release_recovery(loan, rec_id, body, clock(loan["market"]))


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
        # Conditional transition: a concurrent pass that already settled this entry wins and
        # this one does not apply the proceeds a second time (F48).
        cur = conn.execute("UPDATE product_ledger SET settled=1 WHERE tenant_id=%s AND entry_id=%s AND settled=0",
                           (p.tenant_id, e["entry_id"]))
        if getattr(cur, "rowcount", 1) != 1:
            continue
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
        if b.get("trading_status") in ("suspended", "halted"):
            out.setdefault("no_fill", {})[sym] = f"verified {b['trading_status']} session (market-data feed)"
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


def _initial_state(loan: dict[str, Any], as_of: date) -> dict[str, Any]:
    """The loan's exact financial state for a conditional assessment (F19): balances,
    elapsed contract days (period boundaries), unsettled sale proceeds by settlement date and
    the open recovery order (live and not-yet-executable quantities)."""
    p = require_principal()
    b = loan["body"].get("balance") or {}
    rows = current_connection().fetchall(
        "SELECT amount, settles_on FROM product_ledger WHERE tenant_id=%s AND loan_id=%s AND kind='sale' AND settled=0",
        (p.tenant_id, loan["loan_id"]))
    pend: list[list[float]] = []
    for r in rows:
        so = date.fromisoformat(r["settles_on"]) if r["settles_on"] else as_of
        pend.append([max(1, sessions_between(loan["market"], as_of, so)), float(r["amount"])])
    st: dict[str, Any] = {"principal": float(b.get("principal", 0.0)), "accrued": float(b.get("accrued", 0.0)),
                          "arrears": float(b.get("capitalised", 0.0)),
                          "days_elapsed": float((as_of - date.fromisoformat(loan["opened_on"])).days)
                          if loan.get("opened_on") else 0.0,
                          "pending": pend}
    od = loan["body"].get("order")
    if od and od.get("remaining"):
        fe = date.fromisoformat(od.get("first_executable_on") or as_of.isoformat())
        rem = {k: float(v) for k, v in od["remaining"].items() if float(v) > 0}
        mode = {"restore": 1, "repay in full": 2, "repay_full": 2, "full": 3, "sell all": 3}.get(
            str(od.get("kind") or od.get("order_mode") or "restore"), 1)
        if fe <= as_of:
            st["open_order"] = {"live": rem, "mode": mode, "scheduled": []}
        else:
            st["open_order"] = {"live": {}, "mode": mode,
                                "scheduled": [[max(1, sessions_between(loan["market"], as_of, fe)), rem]]}
    return st


def _reassess(loan_id: str | None) -> None:
    """Event-driven reassessment (F20): a change in a loan's financial state marks it for the
    next monitoring tick (1, 5 or 15 minutes) instead of waiting for the next session."""
    if not loan_id:
        return
    p = require_principal()
    current_connection().execute(
        "UPDATE product_loans SET last_monitored_on=NULL WHERE tenant_id=%s AND loan_id=%s AND state IN "
        "('active','in_recovery','settling')", (p.tenant_id, loan_id))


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
    quotes_v = _quotes_version(loan)
    lm_prev = loan["body"].get("latest_monitoring") or {}
    interval = _interval_minutes(loan)
    new_quotes = bool(quotes_v and quotes_v != lm_prev.get("quotes_version")
                      and _minutes_since((lm_prev.get("freshness") or {}).get("calculated_at")) >= interval)
    if loan["last_monitored_on"] == as_of.isoformat() and not force and last_fp == fp_now and not new_quotes:
        # Event-driven reassessment (F20): within a date the pass is repeated only when the
        # loan's financial state changed, or (8 Dec) when a newer live quote has arrived and the
        # plan's recalculation interval has elapsed. A daily close is never re-evaluated as if
        # it were intraday.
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
    ttc_method = str(pol.get("decision_method", "time_to_cash")) == "time_to_cash"
    # Under time-to-cash the monitoring pass recomputes the capacity itself (seconds), so no
    # separate refresh is queued.
    if not ttc_method and not fresh and not _open_job(loan_id, "evaluation", "capacity_refresh"):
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
        res = compute.with_supplement({**req, "feed_supplement": _feed_supplement(req), "feed_quotes": _feed_quotes(req)},
                                     compute.monitor)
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
         _dump({k: v for k, v in res.items() if k not in ("eligibility", "position")}
               | {"execution": ex, "simulated_prices": bool(req["overlay"]), "outstanding": debt(loan)}), secs,
         _now()))
    prev = loan["stage"]
    summary = {"run_id": run_id, "as_of": as_of.isoformat(), "status": status, "stage": stage,
               "stage_label": res.get("stage_label"), "recommended_action": action, "debt": debt(loan),
               "pending_proceeds": pending, "collateral_value": res.get("collateral_value"),
               "safe_waiting_sessions": res.get("safe_waiting_sessions"), "warning_level": res.get("warning_level"),
               "call_threshold": res.get("call_threshold"),
               "warning_basis": res.get("warning_basis"), "restoration_level": res.get("restoration_level"),
               "recoverable_by_action_delay": res.get("recoverable_by_action_delay"), "seconds": secs,
               "simulated_prices": bool(req["overlay"]), "execution": ex,
               "capacity_freshness": {"current_capacity": cap.get("value") if fresh else None,
                                      "as_of": cap.get("as_of"), "age_sessions": cap_age,
                                      "max_age_sessions": CAPACITY_REFRESH_MAX_SESSIONS, "fresh": fresh,
                                      "refresh_job_queued": refresh_job,
                                      "stage1_basis": res.get("warning_basis")},
               "conditional_risk": _conditional_risk_view(loan, as_of)}
    tt = res.get("time_to_cash") or None
    if tt:
        summary["capacity_freshness"].update({"current_capacity": tt.get("starting_amount"), "as_of": as_of.isoformat(),
                                              "age_sessions": 0, "fresh": True})
        co = res.get("call_outlook") or {}
        summary["call_outlook"] = co or None
        summary["term_outlook"] = {
            "p_margin_call_during_term": co.get("p_call_during_term", tt.get("p_call_during_term")),
            "call_amount": tt.get("call_amount"),
            "starting_amount": tt.get("starting_amount"),
            "basis": "time-to-cash at this pass; the full lifecycle simulation is available on request"}
    summary["state_fingerprint"] = fp_now
    summary["quotes_version"] = quotes_v
    summary["freshness"] = {
        "data_as_of": as_of.isoformat(), "data_frequency": "daily close (examined dataset / sandbox clock)",
        "calculated_at": _now(), "calculation_interval_minutes": _interval_minutes(loan),
        "trigger": "state change" if last_fp not in (None, fp_now) else ("forced" if force else "schedule"),
        "reading": ("calculation frequency and data freshness are distinct: with daily data a shorter interval "
                    "re-evaluates the same close; it reacts within the interval to state changes (payments, "
                    "collateral transactions, executions) and to new data when a live feed is connected")}
    # Advance notice (6 Dec): "margin call possible within 5 trading days" is a notice, not a
    # call. It is sent once when it becomes active (not on every pass) and cleared when the risk
    # passes or a formal call is issued.
    mcw = res.get("margin_call_warning")
    if mcw is not None:
        summary["margin_call_warning"] = mcw
        was = bool(((loan["body"].get("latest_monitoring") or {}).get("margin_call_warning") or {}).get("active"))
        if mcw.get("active") and not was:
            emit("loan.margin_call_warning", loan_id,
                 {"horizon_sessions": mcw["horizon_sessions"], "bad_week_fall": mcw["bad_week_fall"],
                  "obligation": mcw["obligation_with_interest"], "call_threshold": mcw["call_threshold_now"],
                  "notice": mcw["reading"]}, "warning", as_of.isoformat())
        elif was and not mcw.get("active") and (stage or 0) < 3:
            emit("loan.margin_call_warning_cleared", loan_id, {"notice": mcw["reading"]}, "info", as_of.isoformat())
    loan["body"]["latest_monitoring"] = summary
    # Stress-test add-on (6 Dec): scheduled by the institution's policy, paid in credits.
    if ttc_method and status == "MONITORED" and not _open_job(loan_id, "conditional_risk"):
        due = _stress_test_due(loan, stage, as_of)
        if due:
            try:
                q = _queue_stress_test(loan, due, save=False)
                summary["stress_test_queued"] = {"job_id": q["job_id"], "trigger": due, "credits": q["credits"]}
            except InsufficientCredits as exc:
                summary["stress_test_skipped"] = {"trigger": due, "reason": str(exc)}
                if loan["body"].get("stress_test_skipped_on") != as_of.isoformat():
                    loan["body"]["stress_test_skipped_on"] = as_of.isoformat()
                    emit("credits.insufficient", loan_id, {"trigger": due, "reason": str(exc)}, "warning",
                         as_of.isoformat())
    # The full conditional lifecycle simulation is heavy (recovery surfaces per loan): under
    # time-to-cash it runs on request (request_conditional_risk), not after every pass.
    if (not ttc_method and not _open_job(loan_id, "conditional_risk")
            and (summary["conditional_risk"] or {}).get("fresh") is not True):
        create_job("conditional_risk", loan_id, {**req, "conditional": True, "trigger_run_id": run_id,
                                                 "initial_state": _initial_state(loan, as_of)})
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


def method_check(market: str = "NGX", lookback: int = 250) -> dict[str, Any]:
    """The nightly check of the method itself (6 Dec): across the institution's monitoring
    records, how often did the collateral actually fall further, over each record's time at
    risk, than time-to-cash's bad case? At 99% confidence that should happen about 1% of the
    time. Records under sandbox price overlays are excluded (their prices are hypothetical). An
    excess that is statistically clear is reported for a human model review; nothing changes
    the method automatically."""
    import math as _m
    p = require_principal()
    as_of = clock(market, p)
    rows = current_connection().fetchall(
        "SELECT as_of, body FROM product_monitoring WHERE tenant_id=%s AND status='MONITORED' ORDER BY as_of DESC "
        "LIMIT %s", (p.tenant_id, int(lookback) * 20))
    seen: set[tuple[str, str]] = set()
    n = hits = 0
    worst: list[dict[str, Any]] = []
    for r in rows:
        b = _load(r["body"])
        tt = b.get("time_to_cash") or {}
        if b.get("simulated_prices") or not tt.get("holdings") or tt.get("bad_case_fall") is None:
            continue
        d0 = date.fromisoformat(r["as_of"])
        key = (r["as_of"], ",".join(sorted(h["holding"] for h in tt["holdings"])))
        if key in seen:
            continue
        seen.add(key)
        num = den = 0.0
        complete = True
        for h in tt["holdings"]:
            sym = str(h["holding"]).split(":")[1] if ":" in str(h["holding"]) else str(h["holding"])
            k = int(h.get("time_at_risk_sessions") or 1)
            try:
                d1 = session_after(market, d0, k)
            except Exception:  # noqa: BLE001 - beyond the calendar
                complete = False
                break
            if d1 > as_of:
                complete = False
                break
            b0, b1 = compute.bar(market, sym, d0, None), compute.bar(market, sym, d1, None)
            if not b0 or not b1:
                complete = False
                break
            w = float(h.get("market_value") or 0.0)
            num += w * float(b1["close"]) / float(b0["close"])
            den += w
        if not complete or den <= 0:
            continue
        fall = 1 - num / den
        n += 1
        if fall > float(tt["bad_case_fall"]):
            hits += 1
            worst.append({"as_of": r["as_of"], "realised_fall": fall, "bad_case_fall": tt["bad_case_fall"]})
        if n >= lookback:
            break
    expected = 1 - float((rows and _load(rows[0]["body"]).get("time_to_cash", {}).get("confidence")) or 0.99)
    # One-sided binomial tail P(X >= hits | n, expected).
    pval = 1.0
    if n and hits:
        pval = sum(_m.comb(n, i) * expected ** i * (1 - expected) ** (n - i) for i in range(hits, n + 1))
    alert = bool(n and hits / n > expected and pval < 0.01)
    out = {"market": market, "as_of": as_of.isoformat(), "records": n, "exceedances": hits,
           "rate": (hits / n if n else None), "expected_rate": expected, "p_value": pval, "alert": alert,
           "examples": worst[:5],
           "reading": ("too many actual falls beyond the bad case: human model review recommended" if alert else
                       "actual falls beyond the bad case are within what the confidence level implies")}
    emit("model.method_check", None, out, "warning" if alert else "info", as_of.isoformat())
    if alert:
        emit("model.review_recommended", None, {"reason": out["reading"], "method_check": out,
                                                "decision": "human model review; no automatic change to the method"},
             "warning", as_of.isoformat())
    return out


def _interval_minutes(loan: dict[str, Any]) -> int:
    """The scheduled recalculation interval: the policy's, never shorter than the plan allows."""
    from app.product import billing as BL
    cad = (loan["body"]["policy"].get("monitoring_cadence") or {})
    return BL.interval_minutes(subscription(), cad.get("interval_minutes"))


def _minutes_since(ts: str | None) -> float:
    if not ts:
        return float("inf")
    try:
        t = datetime.fromisoformat(str(ts))
    except ValueError:
        return float("inf")
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return (datetime.now(UTC) - t).total_seconds() / 60.0


def _quotes_version(loan: dict[str, Any]) -> str | None:
    """The newest fresh live quote among the loan's holdings (None without live quotes)."""
    from app.product import datasources
    try:
        pf = get_portfolio(loan["portfolio_id"])
        conn = current_connection()
        ts = [q["quoted_at"] for h in pf["holdings"] if h.get("quantity", 0) > 1e-9
              for q in [datasources.latest_quote(conn, compute.sym_market(loan["market"], str(h["symbol"])),
                                                 str(h["symbol"]))] if q]
        return max(ts) if ts else None
    except Exception:  # noqa: BLE001 - no quotes table (older schema): daily closes only
        return None


def check_now(loan_id: str) -> dict[str, Any]:
    """An out-of-schedule check ("Check now"): a monitoring pass now, whatever the schedule. Uses
    one credit (billed after use on a plan)."""
    require("operator")
    out = monitor_loan(loan_id, True)
    if not out.get("skipped"):
        out["credits_used"] = _plan_charge("out-of-schedule check", loan_id)
    return out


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
    # One pass at a time per institution (10 Dec 2026): two passes lock the same loans in
    # different orders (the order follows last_monitored_on, which each pass updates), which
    # deadlocked in the SRC-1 workload. A second pass waits up to a minute for the running one
    # (the job runner's pass can take minutes), then returns and leaves the loans to it.
    t_lock = time.perf_counter()
    while not current_connection().try_advisory_lock(f"monitor_all:{p.tenant_id}"):
        if time.perf_counter() - t_lock > 60:
            return {"skipped": "another monitoring pass for this institution is running", "monitored": [],
                    "deferred": [], "remaining": []}
        time.sleep(1.0)
    loans = current_connection().fetchall(
        "SELECT loan_id, market, last_monitored_on FROM product_loans WHERE tenant_id=%s AND state IN "
        "('active','in_recovery','settling') ORDER BY CASE WHEN state='in_recovery' THEN 0 WHEN state='settling' "
        "THEN 1 ELSE 2 END, COALESCE(last_monitored_on, ''), loan_id", (p.tenant_id,))
    done: list[Any] = []
    skipped: list[Any] = []
    remaining: list[Any] = []
    for r in loans:
        if time.perf_counter() - t0 > budget_seconds:
            remaining.append(r["loan_id"])
            continue
        # A pass is skipped by monitor_loan itself when nothing changed (F20): same date, same
        # financial state, and no newer live quote once the recalculation interval has elapsed.
        res = monitor_loan(r["loan_id"])
        (skipped if res.get("skipped") else done).append(res if not res.get("skipped") else r["loan_id"])
    checks = []
    for mk in sorted({r["market"] for r in loans}):
        today = clock(mk, p).isoformat()
        if not any(e["type"] == "model.method_check" and e.get("as_of") == today and (e.get("data") or {}).get(
                "market") == mk for e in list_events(None, 50)):
            checks.append(method_check(mk))
    return {"monitored": done, "already_current": skipped, "deferred": remaining, "method_checks": checks,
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
    # The ingested sessions up to the clock, as for each loan's own evaluation: without them the
    # book was valued on the examined dataset alone, whose last session can be weeks before the
    # live clock (10 Dec 2026: "AAPL: stale_price; BTC: stale_price" crashed the job runner).
    sup = _feed_supplement({"market": market, "as_of": as_of.isoformat(), "holdings": [{"symbol": s_} for s_ in syms]})
    pos = labdata.build_position(market, [{"symbol": s_, "quantity": agg[s_]} for s_ in syms], as_of,
                                 supplement=sup or None, fx_history=compute.fx_history(market))
    from app.lab.data import loan_currency
    model = V3.build(pos, ContractTerms(annual_rate=0.25 if loan_currency(market) == "NGN" else 0.10), LenderPolicy(),
                     paths=int(paths), build_surfaces=False)
    key_of = {i.key.split(":")[1]: i.key for i in model.ins}
    keys = [i.key for i in model.ins]

    def bl(r: dict[str, Any], hold: dict[str, float], d: float) -> BookLoan:
        terms = ((_load(r["body"]).get("policy") or {}).get("contract") or {}) if r.get("body") else {}
        return BookLoan(r["loan_id"], str(r["borrower_ref"]), {key_of[s_]: q for s_, q in hold.items()}, d,
                        float(r["cash"] or 0.0), annual_rate=float(terms.get("annual_rate") or 0.0))
    loans = [bl(r, h, d) for r, h, d in book]
    from app.rc2.book import book_lifecycle
    out = _book_risk(loans, model, keys, proposed=(bl(*prop) if prop else None))
    # F30: the dynamic book lifecycle (staggered pressure, accruing obligations, recoveries
    # sharing session volume over time); the one-session simultaneous stress above is kept.
    out["dynamic"] = book_lifecycle(loans, model, keys, proposed=(bl(*prop) if prop else None))
    out.update({"market": market, "as_of": as_of.isoformat(), "loans": len(loans), "paths": int(paths),
                "engine": V3.ENGINE, "advisory_only": True})
    return out


def _institution_wide(loan: dict[str, Any], amount: float) -> dict[str, Any]:
    pol = loan["body"]["policy"]
    ba = pol.get("book_appetite") or {}
    try:
        br = book_risk(loan["market"], loan["loan_id"], paths=int((pol.get("simulation") or {}).get("book_paths", 500)))
    except Exception as exc:  # noqa: BLE001 - advisory: the loan's own decision stands without it
        return {"status": "not computed", "reason": f"{type(exc).__name__}: {exc}"[:200]}
    # The book appetite is tested on the dynamic lifecycle (F30); the one-session stress is reported.
    inc = (br.get("dynamic") or {}).get("incremental") or br.get("incremental")
    if not inc:
        return {"status": "no book", "note": br.get("note")}
    out: dict[str, Any] = {"status": "computed", "loans_in_book": br.get("loans"), "amount": amount, **inc,
                           "measure": "dynamic book lifecycle" if (br.get("dynamic") or {}).get("incremental")
                           else "one-session simultaneous stress",
                           "one_session_stress": br.get("incremental"),
                           "book_appetite": ba or None, "breaches": []}
    share = inc["incremental_es"] / max(amount, 1e-12)
    out["incremental_es_share"] = share
    if "max_incremental_es_share" in ba and share > float(ba["max_incremental_es_share"]):
        out["breaches"].append(f"incremental book ES {share:.2%} of the amount exceeds the institution's "
                               f"{float(ba['max_incremental_es_share']):.2%}")
    if "max_book_es" in ba and inc["es_with_proposed"] > float(ba["max_book_es"]):
        out["breaches"].append(f"book ES with the loan {inc['es_with_proposed']:,.0f} exceeds the institution's "
                               f"{float(ba['max_book_es']):,.0f}")
    return out


def hypothetical_stress(loan_id: str, price_change: float, volume_multiplier: float = 1.0) -> dict[str, Any]:
    """Read-only hypothetical stress of an existing loan (F38): the advisory monitor at the
    current state with every pledged instrument's price moved by ``price_change`` from today.
    Nothing is recorded or changed; the result is labelled hypothetical."""
    p = require_principal()
    if isinstance(price_change, bool) or not isinstance(price_change, (int, float)) or not -0.95 <= price_change <= 1.0:
        raise ProductError("price_change must be a number in [-0.95, 1.0]")
    loan = _loan(loan_id)
    if loan["state"] not in ("active", "in_recovery"):
        raise Conflict("a stress applies to an active loan")
    as_of = clock(loan["market"], p)
    pf = get_portfolio(loan["portfolio_id"])
    held = [h for h in pf["holdings"] if h["quantity"] > 1e-9]
    c = loan["body"]["policy"]["contract"]
    remaining = int(c["tenor_days"]) - (as_of - date.fromisoformat(loan["opened_on"])).days
    ov = overlays(loan["market"])
    for h in held:
        ov.setdefault(h["symbol"], []).append((as_of, 1.0 + float(price_change)))
    req = {"policy": loan["body"]["policy"], "market": loan["market"], "holdings": held, "cash": float(pf["cash"]),
           "as_of": as_of.isoformat(), "debt": debt(loan), "remaining_days": max(1, remaining),
           "open_call": bool(loan["call_open"]), "call_age_sessions": 0, "pending_proceeds": _pending(loan_id),
           "overlay": _ov_json(ov, [h["symbol"] for h in held])}
    quotes = _scaled_quotes(_feed_quotes(req), {h["symbol"].upper(): 1.0 + float(price_change) for h in held})
    res = compute.with_supplement({**req, "feed_supplement": _feed_supplement(req), "feed_quotes": quotes},
                                     compute.monitor)
    return {"loan_id": loan_id, "label": "HYPOTHETICAL stress (not a recorded assessment)", "as_of": as_of.isoformat(),
            "price_change": float(price_change), "stage": res.get("stage"), "stage_label": res.get("stage_label"),
            "recommended_action": res.get("recommended_action"), "current_ltv": res.get("current_ltv"),
            "safe_waiting_sessions": res.get("safe_waiting_sessions"),
            "collateral_value": res.get("collateral_value"), "debt": res.get("debt")}


def _scaled_quotes(quotes: dict[str, dict[str, Any]], mult: dict[str, float]) -> dict[str, dict[str, Any]]:
    """Live quotes moved with a hypothetical price change (a fresh quote values the position,
    so an unscaled quote would ignore the shock). Relative spreads are kept."""
    out = {}
    for sym, q in quotes.items():
        k = mult.get(sym.upper(), 1.0)
        out[sym] = {**q, **{f: float(q[f]) * k for f in ("bid", "ask", "last", "mid") if q.get(f) is not None}}
    return out


def run_scenario(spec: dict[str, Any]) -> dict[str, Any]:
    """HYPOTHETICAL what-if over the book (``app.product.scenarios``): each loan in scope is
    evaluated at today's state as it is and with the scenario applied, by the advisory monitor.
    Read-only: nothing is recorded and no loan changes. Amounts stay in each market's currency."""
    from app.product import scenarios as SC
    require_principal()
    try:
        spec = SC.validate(spec)
    except SC.ScenarioError as exc:
        raise ProductError(str(exc)) from exc
    scope = spec.get("scope") or {}
    loans = [r for r in list_loans() if r["state"] in ("active", "in_recovery")]
    if scope.get("loan_ids"):
        want = set(scope["loan_ids"])
        loans = [r for r in loans if r["loan_id"] in want]
    if scope.get("market"):
        loans = [r for r in loans if r["market"] == scope["market"]]
    if scope.get("borrowers"):
        names = {b.strip().lower() for b in scope["borrowers"]}
        loans = [r for r in loans if str(r.get("borrower_ref") or "").strip().lower() in names]
    if scope.get("min_stage") is not None:
        loans = [r for r in loans if int(r.get("stage") or 0) >= int(scope["min_stage"])]

    def sm(r: dict[str, Any], k: str) -> float | None:
        v = (r.get("summary") or {}).get(k)
        return float(v) if isinstance(v, (int, float)) else None
    for key, field, lo in (("min_ltv", "ltv", True), ("max_ltv", "ltv", False),
                           ("min_outstanding", "debt", True), ("max_outstanding", "debt", False)):
        if scope.get(key) is not None:
            lim = float(scope[key])
            loans = [r for r in loans if (v := sm(r, field)) is not None and (v >= lim if lo else v <= lim)]
    if scope.get("maturing_by"):
        loans = [r for r in loans if (r.get("summary") or {}).get("maturity_on")
                 and str(r["summary"]["maturity_on"]) <= scope["maturing_by"]]
    segment_shares: dict[str, float] = {}
    if scope.get("collateral"):
        sel = scope["collateral"]
        keep = []
        for r in loans:
            pf = get_portfolio(r["portfolio_id"])
            held = [h for h in pf["holdings"] if h["quantity"] > 1e-9]
            vals = compute.values(r["market"], held, clock(r["market"]), overlays(r["market"]))
            tot = sum(vals.values()) + float(pf.get("cash") or 0.0)
            seg = sum(v for k, v in vals.items()
                      if SC.collateral_match(sel, compute.sym_market(r["market"], k), k))
            share = seg / tot if tot > 0 else 0.0
            if seg > 0 and share >= float(sel.get("min_share", 0.0)):
                segment_shares[r["loan_id"]] = share
                keep.append(r)
        loans = keep
    loans.sort(key=lambda r: -float((r.get("summary") or {}).get("debt") or r.get("principal") or 0))
    in_scope = len(loans)
    loans = loans[:SC.MAX_LOANS]
    markets = sorted({r["market"] for r in loans})
    results: list[dict[str, Any]] = []
    applied: dict[str, dict[str, dict[str, Any]]] = {}
    errors: list[dict[str, Any]] = []
    for r in loans:
        try:
            loan = _loan(r["loan_id"])
            m = loan["market"]
            as_of = clock(m)
            pf = get_portfolio(loan["portfolio_id"])
            held = [h for h in pf["holdings"] if h["quantity"] > 1e-9]
            syms = [h["symbol"].upper() for h in held]
            groups: dict[str, list[str]] = {}
            for sym in syms:                       # multi-market collateral: each holding's own market
                groups.setdefault(compute.sym_market(m, sym), []).append(sym)
            res_ = {}
            for gm, gs in groups.items():
                for sym, rec in SC.resolve(spec, gm, gs, as_of).items():
                    res_[sym] = rec
                    applied.setdefault(gm, {})[sym] = rec
            c = loan["body"]["policy"]["contract"]
            remaining = int(c["tenor_days"]) - (as_of - date.fromisoformat(loan["opened_on"])).days
            base_req = {"policy": loan["body"]["policy"], "market": m, "holdings": held, "cash": float(pf["cash"]),
                        "as_of": as_of.isoformat(), "debt": debt(loan), "remaining_days": max(1, remaining),
                        "open_call": bool(loan["call_open"]), "call_age_sessions": 0,
                        "pending_proceeds": _pending(loan["loan_id"])}
            ov0 = overlays(m)
            base_req["overlay"] = _ov_json(ov0, syms)
            sup, quotes = _feed_supplement(base_req), _feed_quotes(base_req)
            base = compute.with_supplement({**base_req, "feed_supplement": sup, "feed_quotes": quotes}, compute.monitor)
            ov = {k: list(v) for k, v in ov0.items()}
            for sym, rec in res_.items():
                if rec["price_change"]:
                    ov.setdefault(sym, []).append((as_of, 1.0 + rec["price_change"]))
            st_req = {**base_req, "overlay": _ov_json(ov, syms),
                      "volume_multipliers": {sym: 1.0 + rec["volume_change"] for sym, rec in res_.items()
                                             if rec["volume_change"]} or None}
            sq = _scaled_quotes(quotes, {sym: 1.0 + rec["price_change"] for sym, rec in res_.items()})
            st = compute.with_supplement({**st_req, "feed_supplement": sup, "feed_quotes": sq}, compute.monitor)

            def view(x: dict[str, Any]) -> dict[str, Any]:
                return {"stage": x.get("stage"), "stage_label": x.get("stage_label"),
                        "recommended_action": x.get("recommended_action"), "ltv": x.get("current_ltv"),
                        "collateral_value": x.get("collateral_value"),
                        "safe_waiting_sessions": x.get("safe_waiting_sessions")}
            b, s_ = view(base), view(st)
            owed = float(st.get("debt") or debt(loan))
            cv = float(s_["collateral_value"] or 0.0)
            results.append({"loan_id": loan["loan_id"], "borrower": r.get("borrower_ref"), "market": m,
                            **({"segment_collateral_share": segment_shares[loan["loan_id"]]}
                               if loan["loan_id"] in segment_shares else {}),
                            "as_of": as_of.isoformat(), "debt": owed, "base": b, "stressed": s_,
                            "uncovered_debt": max(0.0, owed - cv),
                            "stage_changed": b["stage"] != s_["stage"]})
        except Exception as exc:  # noqa: BLE001 - one loan's failure is reported, the rest run
            errors.append({"loan_id": r["loan_id"], "error": str(exc)[:200]})
    totals = {}
    for m in markets:
        rs = [x for x in results if x["market"] == m]
        totals[m] = {"loans": len(rs), "debt": sum(x["debt"] for x in rs),
                     "base_collateral_value": sum(float(x["base"]["collateral_value"] or 0) for x in rs),
                     "stressed_collateral_value": sum(float(x["stressed"]["collateral_value"] or 0) for x in rs),
                     "uncovered_debt": sum(x["uncovered_debt"] for x in rs),
                     "loans_changing_stage": sum(1 for x in rs if x["stage_changed"]),
                     "stressed_stage_counts": {k: sum(1 for x in rs if x["stressed"]["stage_label"] == k)
                                               for k in sorted({str(x["stressed"]["stage_label"]) for x in rs})}}
    return {"label": "HYPOTHETICAL scenario (not a recorded assessment; nothing changed)",
            "scenario": spec, "scope": scope or {"all": "every active loan"}, "loans_in_scope": in_scope, "loans_evaluated": len(results),
            "truncated_to_largest": in_scope > len(loans),
            "applied_moves": {m: sorted(v.values(), key=lambda x: x["symbol"]) for m, v in applied.items()},
            "totals_by_market": totals, "loans": results, "errors": errors,
            "notes": [*SC.note_for(spec, markets),
                      ("moves apply instantly at today's state; volumes scale the liquidity the recovery model "
                       "sees; relative bid-ask spreads are kept; each market's amounts are in its own currency")]}


def stress_test_cost(loan_id: str) -> dict[str, Any]:
    """What a stress test of this loan would cost now, and the balance: shown before the
    institution confirms a run."""
    from app.product import credits as CR
    p = require_principal()
    loan = _loan(loan_id)
    if loan["state"] not in ("active", "in_recovery"):
        raise Conflict("a stress test applies to an active loan")
    if not loan["body"].get("latest_monitoring"):
        raise Conflict("no monitoring pass yet: the stress test starts from the latest monitored state")
    req = _stress_request(loan, clock(loan["market"]))
    remaining = max(1, round(int(req["remaining_days"]) * 252 / 365))
    cost = CR.price(len(req["holdings"]), remaining)
    bal = CR.balance(current_connection(), p.tenant_id)
    on_plan = subscription() is not None
    return {"loan_id": loan_id, "credits": cost, "credit_balance": bal, "affordable": on_plan or bal >= cost,
            "billed_after_use": on_plan,
            "already_running": bool(_open_job(loan_id, "conditional_risk"))}


def request_conditional_risk(loan_id: str) -> dict[str, Any]:
    """The full simulation stress test of a loan on request (an add-on paid in credits; it
    changes no financial state). One open run per loan."""
    require("operator")
    loan = _loan(loan_id, lock=True)
    if loan["state"] not in ("active", "in_recovery"):
        raise Conflict("a conditional assessment applies to an active loan")
    if _open_job(loan_id, "conditional_risk"):
        return {"loan_id": loan_id, "status": "already queued or running"}
    if not loan["body"].get("latest_monitoring"):
        raise Conflict("no monitoring pass yet: the conditional assessment starts from the latest monitored state")
    job = _queue_stress_test(loan, "on request")
    return {"loan_id": loan_id, "status": "queued", "job_id": job["job_id"], "credits": job["credits"],
            "credit_balance": credit_balance()["balance"]}


STRESS_TOLERANCE = 0.05            # the simulation's call amount may be up to 5% below time-to-cash's
STRESS_REVIEW_AFTER = 3            # consecutive disagreements on a loan before a model review is recommended


def _stress_test_outcome(loan: dict[str, Any], job: dict[str, Any], req: dict[str, Any],
                         result: dict[str, Any] | None, error: str | None) -> None:
    """Compare the stress test with time-to-cash (6 Dec, agreed): when the simulation's
    recoverable obligation at the formal-call delay is lower than time-to-cash's call amount
    beyond the tolerance, new money is held to the lower figure (new draws, limit increases),
    the institution is warned with the reason, existing borrowers are not called on the
    disagreement alone, and repeated disagreement recommends a human model review. A failed
    run is refunded."""
    from app.product import credits as CR
    p = require_principal()
    conn = current_connection()
    if error or not result:
        CR.record(conn, p.tenant_id, _id("crd"), "refund", float(req.get("credits") or 0.0), _now(),
                  loan_id=loan["loan_id"], job_id=job["job_id"], reason="stress test failed: refunded")
        return
    secs = float(result.get("seconds") or 0.0)
    ref = req.get("ttc_reference") or {}
    ttc_call, ttc_start = ref.get("call_amount"), ref.get("starting_amount")
    rec = ((result.get("recoverable_by_action_delay") or {}).get("call_and_grace") or {}).get("recoverable_obligation")
    out: dict[str, Any] = {"as_of": req["as_of"], "job_id": job["job_id"], "trigger": req.get("trigger"),
                           "credits": req.get("credits"), "compute_seconds": secs,
                           "simulation_call_amount": rec, "time_to_cash_call_amount": ttc_call,
                           "expected_loss_from_now": result.get("expected_loss_from_now"),
                           "tolerance": STRESS_TOLERANCE}
    prev = loan["body"].get("stress_test") or {}
    if rec is None or not ttc_call:
        out.update({"comparison": "not compared: no time-to-cash reference at the monitored state",
                    "disagreement": False})
    else:
        lower = float(rec) < float(ttc_call) * (1 - STRESS_TOLERANCE)
        out["disagreement"] = lower
        out["ratio"] = float(rec) / float(ttc_call)
        if lower:
            limit = float(ttc_start or 0.0) * float(rec) / float(ttc_call)
            out["new_money_limit"] = limit
            out["consecutive_disagreements"] = int(prev.get("consecutive_disagreements") or 0) + 1
            out["comparison"] = (f"the stress test recovers {float(rec):,.0f} at the formal-call delay, "
                                 f"{1 - out['ratio']:.1%} below time-to-cash's call amount {float(ttc_call):,.0f}: "
                                 f"new money is held to {limit:,.0f}; existing terms unchanged (no call on the "
                                 "disagreement alone)")
            emit("loan.stress_test_disagreement", loan["loan_id"],
                 {k: out[k] for k in ("simulation_call_amount", "time_to_cash_call_amount", "ratio", "new_money_limit",
                                      "consecutive_disagreements", "comparison")}, "warning", req["as_of"])
            if out["consecutive_disagreements"] >= STRESS_REVIEW_AFTER:
                emit("model.review_recommended", loan["loan_id"],
                     {"reason": f"{out['consecutive_disagreements']} consecutive stress tests below time-to-cash",
                      "decision": "human model review; no automatic change to the method"}, "warning", req["as_of"])
        else:
            out["consecutive_disagreements"] = 0
            out["comparison"] = "the stress test confirms time-to-cash within the tolerance"
            emit("loan.stress_test_completed", loan["loan_id"],
                 {k: out[k] for k in ("simulation_call_amount", "time_to_cash_call_amount", "ratio", "comparison")},
                 "info", req["as_of"])
    loan["body"]["stress_test"] = out


def new_money_limit(loan: dict[str, Any]) -> float | None:
    """The stress test's lower figure for new money while its result is current."""
    st = loan["body"].get("stress_test") or {}
    return float(st["new_money_limit"]) if st.get("disagreement") and st.get("new_money_limit") is not None else None


class InsufficientCredits(Conflict):
    pass


def subscription() -> dict[str, Any] | None:
    from app.product import billing as BL
    return BL.current(current_connection(), require_principal().tenant_id)


def credits_available(cost: float, what: str) -> float:
    """On a plan, credits are billed after use and never refused; without one, the prepaid
    balance must cover ``cost``. Returns the balance."""
    from app.product import credits as CR
    p = require_principal()
    conn = current_connection()
    bal = CR.balance(conn, p.tenant_id)
    if subscription() is None and bal < cost:
        raise InsufficientCredits(f"{what} needs {cost:g} credit{'s' if cost != 1 else ''}; the balance is {bal:g}; "
                                  "add credits in Settings")
    return bal


def _consume(cost: float, reason: str, loan_id: str | None = None, job_id: str | None = None,
             reference: str | None = None) -> None:
    from app.product import credits as CR
    p = require_principal()
    CR.record(current_connection(), p.tenant_id, _id("crd"), "consume", -float(cost), _now(), loan_id=loan_id,
              job_id=job_id, reason=reason, reference=reference, actor=p.actor)


def _plan_charge(what: str, loan_id: str | None = None, job_id: str | None = None) -> int:
    """Assessments and out-of-schedule checks use credits on a plan (billed after use); an
    institution without a plan (internal sandboxes) is not charged for them."""
    from app.product import billing as BL
    if subscription() is None:
        return 0
    cost = BL.ASSESSMENT_CREDITS if what == "assessment" else BL.CHECK_NOW_CREDITS
    _consume(cost, what, loan_id=loan_id, job_id=job_id)
    return cost


def _originations_open() -> None:
    from app.product import billing as BL
    ok, why = BL.originations_open(subscription(), datetime.now(UTC).date())
    if not ok:
        raise Conflict(why or "new assessments are paused")


def billing_view(month: str | None = None) -> dict[str, Any]:
    """The institution's plan, this month's statement (or ``month``'s) and the plan history."""
    from app.product import billing as BL
    p = require_principal()
    conn = current_connection()
    today = datetime.now(UTC).date()
    m = month or today.strftime("%Y-%m")
    try:
        date.fromisoformat(m + "-01")
    except ValueError as exc:
        raise ProductError("month must be YYYY-MM") from exc
    sub = BL.current(conn, p.tenant_id)
    return {"tenant_id": p.tenant_id, "subscription": sub, "plans": BL.PLANS, "credit_costs": BL.credit_cost_note(),
            "statement": BL.statement(conn, p.tenant_id, m, today), "history": BL.history(conn, p.tenant_id)}


def set_plan(tenant_id: str, plan: str, billing_cycle: str, started_on: str | None, ngn_per_usd: float | None,
             overrides: dict[str, Any] | None, reason: str, actor: str) -> dict[str, Any]:
    """Administrator: put an institution on a plan (a new row; history is kept)."""
    from app.product import billing as BL
    started = started_on or datetime.now(UTC).date().isoformat()
    try:
        BL.validate(plan, billing_cycle, started, ngn_per_usd, overrides)
    except ValueError as exc:
        raise ProductError(str(exc)) from exc
    if len((reason or "").strip()) < 10:
        raise ProductError("a reason of at least 10 characters is required")
    conn = current_connection()
    if conn.fetchone("SELECT tenant_id FROM tenants WHERE tenant_id=%s", (tenant_id,)) is None:
        raise NotFound("tenant not found")
    conn.execute("INSERT INTO product_subscriptions (tenant_id, subscription_id, plan, billing_cycle, started_on, "
                 "ngn_per_usd, overrides, reason, actor, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (tenant_id, _id("sub"), plan, billing_cycle, started, ngn_per_usd, _dump(overrides or {}), reason,
                  actor, _now()))
    append_audit("product_plan_set", {"tenant_id": tenant_id, "plan": plan, "billing_cycle": billing_cycle,
                                      "started_on": started, "ngn_per_usd": ngn_per_usd}, tenant_id=tenant_id)
    return {"tenant_id": tenant_id, "subscription": BL.current(conn, tenant_id)}


def assistant_precheck() -> float:
    """Ask Lombard needs at least one credit before a question is sent to the AI model (on a plan,
    credits are billed after use)."""
    return credits_available(1, "asking Lombard")


def charge_assistant(model_cost_usd: float | None, status: str, question_ref: str) -> dict[str, Any]:
    """Charge an answered question (held-back answers are free) and return the credits used and
    the balance after."""
    from app.product import credits as CR
    p = require_principal()
    conn = current_connection()
    used = CR.assistant_price(model_cost_usd) if status == "answered" else 0
    if used:
        CR.record(conn, p.tenant_id, _id("crd"), "consume", -float(used), _now(), reason="Ask Lombard question",
                  reference=question_ref, actor=p.actor)
    return {"credits_used": used, "credit_balance": CR.balance(conn, p.tenant_id)}


def credit_balance() -> dict[str, Any]:
    """The institution's credit balance (stress tests and Ask Lombard) and its recent ledger."""
    from app.product import credits as CR
    p = require_principal()
    conn = current_connection()
    return {"tenant_id": p.tenant_id, "balance": CR.balance(conn, p.tenant_id),
            "entries": CR.entries(conn, p.tenant_id, 50),
            "pricing": "credits per run = ceil((1 + 0.5 x (holdings - 1)) x ceil(remaining sessions / 63))"}


def grant_credits(tenant_id: str, credits: float, kind: str, reason: str, reference: str | None,
                  actor: str) -> dict[str, Any]:
    """Administrator: add credits to an institution (a grant, a recorded purchase with its
    payment reference, or an adjustment). No payment is processed here."""
    from app.product import credits as CR
    if kind not in ("grant", "purchase", "adjustment"):
        raise ProductError("kind must be grant, purchase or adjustment")
    if isinstance(credits, bool) or not isinstance(credits, (int, float)) or credits == 0 or abs(credits) > 1e6:
        raise ProductError("credits must be a non-zero number")
    if kind != "adjustment" and credits < 0:
        raise ProductError("grants and purchases add credits")
    if kind == "purchase" and not (reference or "").strip():
        raise ProductError("a purchase needs its payment reference")
    if len(reason.strip()) < 10:
        raise ProductError("a reason of at least 10 characters is required")
    conn = current_connection()
    if conn.fetchone("SELECT tenant_id FROM tenants WHERE tenant_id=%s", (tenant_id,)) is None:
        raise NotFound("tenant not found")
    CR.record(conn, tenant_id, _id("crd"), kind, float(credits), _now(), reason=reason, reference=reference,
              actor=actor)
    append_audit("product_credits_" + kind, {"tenant_id": tenant_id, "credits": credits, "reference": reference},
                 tenant_id=tenant_id)
    return {"tenant_id": tenant_id, "balance": CR.balance(conn, tenant_id)}


def _stress_request(loan: dict[str, Any], as_of: date) -> dict[str, Any]:
    pf = get_portfolio(loan["portfolio_id"])
    held = [h for h in pf["holdings"] if h["quantity"] > 1e-9]
    c = loan["body"]["policy"]["contract"]
    lm = loan["body"].get("latest_monitoring") or {}
    return {"policy": loan["body"]["policy"], "market": loan["market"], "holdings": held, "cash": float(pf["cash"]),
            "as_of": as_of.isoformat(), "debt": debt(loan),
            "remaining_days": max(1, int(c["tenor_days"]) - (as_of - date.fromisoformat(loan["opened_on"])).days),
            "open_call": bool(loan["call_open"]), "call_age_sessions": 0, "pending_proceeds": _pending(loan["loan_id"]),
            "overlay": _ov_json(overlays(loan["market"]), [h["symbol"] for h in held]), "conditional": True,
            "initial_state": _initial_state(loan, as_of), "method_override": "simulation",
            "ttc_reference": lm.get("term_outlook"), "trigger_run_id": lm.get("run_id")}


def _queue_stress_test(loan: dict[str, Any], trigger: str, save: bool = True) -> dict[str, Any]:
    """Charge the run's credits and queue it; refused (InsufficientCredits) when the balance is
    short. A failed run is refunded on completion."""
    from app.product import credits as CR
    p = require_principal()
    as_of = clock(loan["market"])
    req = _stress_request(loan, as_of)
    remaining = max(1, round(int(req["remaining_days"]) * 252 / 365))
    cost = CR.price(len(req["holdings"]), remaining)
    conn = current_connection()
    credits_available(cost, "the stress test")
    job = create_job("conditional_risk", loan["loan_id"], {**req, "stress_test": True, "trigger": trigger,
                                                           "credits": cost})
    CR.record(conn, p.tenant_id, _id("crd"), "consume", -float(cost), _now(), loan_id=loan["loan_id"],
              job_id=job["job_id"], reason=f"stress test ({trigger})", actor=p.actor)
    loan["body"]["stress_test_last_queued"] = {"as_of": as_of.isoformat(), "job_id": job["job_id"],
                                               "trigger": trigger, "credits": cost}
    if save:
        _save(loan)
    return {**job, "credits": cost}


def _stress_test_due(loan: dict[str, Any], stage: int | None, as_of: date) -> str | None:
    st = (loan["body"]["policy"].get("stress_test") or {})
    last = (loan["body"].get("stress_test_last_queued") or {}).get("as_of")
    if last == as_of.isoformat():
        return None
    if st.get("loans_in_trouble") and (stage or 0) >= 1:
        return f"loan in trouble (stage {stage})"
    rs = st.get("rotation_sessions")
    if rs and (last is None or sessions_between(loan["market"], date.fromisoformat(last), as_of) >= int(rs)):
        return "daily" if int(rs) == 1 else f"rotation (every {rs} sessions)"
    return None


def governance_drift(market: str) -> dict[str, Any]:
    """Assumption drift for the instruments of the tenant's open loans (F55), recorded in the
    governance stream."""
    from app.product.drift import assumption_drift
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


# ------------------------------------------------------------------ external events (F53)

EXTERNAL_TYPES = ("execution_ack", "fill", "settlement_confirmed", "settlement_failed", "position_update",
                  "correction")


def _ext_hash(ev: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(ev, sort_keys=True, default=str).encode()).hexdigest()


def ingest_external_event(source: str, ev: dict[str, Any]) -> dict[str, Any]:
    """Durable, authenticated, idempotent reconciliation of an external notification from a
    custodian or broker adapter (F53). In this environment the only adapters are simulated;
    a real counterparty connection is an external prerequisite.

    * Authentication: an ``integration`` credential of the tenant (it can do nothing else).
    * Idempotency: (source, event_id) is applied once; a replay returns the recorded outcome;
      a reused event_id with different content is refused.
    * Ordering: ``seq`` is monotone per (source, loan). A late event is recorded and applied
      only where application is order-independent (confirmations); a late position update
      never overwrites a newer one.
    * Reconciliation: each event is compared with CRI's own ledger, custody positions and
      liens; any mismatch is recorded as a discrepancy and raised as a critical event; CRI
      never silently adopts an external figure that contradicts its records.
    * Corrections reference the corrected event, which is marked ``corrected``."""
    p = require_fn("integration")
    if not isinstance(source, str) or not (1 <= len(source) <= 64):
        raise ProductError("source must be a short identifier")
    if not isinstance(ev, dict):
        raise ProductError("the event must be an object")
    bad = sorted(set(ev) - {"event_id", "seq", "type", "loan_id", "data", "occurred_at"})
    if bad:
        raise ProductError(f"unknown event fields: {bad}")
    eid, seq, typ = ev.get("event_id"), ev.get("seq"), ev.get("type")
    if not isinstance(eid, str) or not (1 <= len(eid) <= 128):
        raise ProductError("event_id must be a string of 1-128 characters")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ProductError("seq must be a non-negative whole number")
    if typ not in EXTERNAL_TYPES:
        raise ProductError(f"type must be one of {list(EXTERNAL_TYPES)}")
    data = ev.get("data") or {}
    if not isinstance(data, dict):
        raise ProductError("data must be an object")
    loan_id = ev.get("loan_id")
    if loan_id is not None:
        _loan(str(loan_id))                                           # tenant-scoped existence
    conn = current_connection()
    conn.advisory_lock(f"ext:{p.tenant_id}:{source}")
    h = _ext_hash(ev)
    prior = conn.fetchone("SELECT body, status, detail FROM product_external_events WHERE tenant_id=%s AND source=%s AND "
                          "event_id=%s", (p.tenant_id, source, eid))
    if prior is not None:
        if _load(prior["body"]).get("hash") != h:
            raise Conflict("event_id already used with different content")
        return {"event_id": eid, "status": prior["status"], "detail": _load(prior["detail"] or "null"),
                "duplicate": True}
    last = conn.fetchone("SELECT MAX(seq) AS s FROM product_external_events WHERE tenant_id=%s AND source=%s AND "
                         "loan_id IS NOT DISTINCT FROM %s" if conn_dialect() == "postgres" else
                         "SELECT MAX(seq) AS s FROM product_external_events WHERE tenant_id=%s AND source=%s AND "
                         "loan_id IS %s", (p.tenant_id, source, loan_id))
    late = last is not None and last["s"] is not None and seq <= int(last["s"])
    status, detail = _apply_external(p, source, typ, loan_id, data, late)
    if late and status == "applied":
        status = "late_applied"
    conn.execute("INSERT INTO product_external_events (tenant_id, source, event_id, loan_id, seq, event_type, body, "
                 "status, detail, received_by, received_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (p.tenant_id, source, eid, loan_id, seq, typ, _dump({"event": ev, "hash": h}), status,
                  _dump(detail), p.actor, _now()))
    append_audit("product_external_event", {"source": source, "event_id": eid, "type": typ, "loan_id": loan_id,
                                            "status": status})
    if loan_id is not None and status in ("applied", "late_applied", "discrepancy"):
        _reassess(str(loan_id))
    if status == "discrepancy":
        emit("loan.reconciliation_discrepancy", loan_id, {"source": source, "event_id": eid, "type": typ,
                                                          "detail": detail}, "critical")
    return {"event_id": eid, "status": status, "detail": detail, "duplicate": False, "late": late,
            "adapter_note": "simulated counterparty adapters only in this environment"}


def conn_dialect() -> str:
    return str(current_connection().dialect)


def _apply_external(p: Principal, source: str, typ: str, loan_id: Any, data: dict[str, Any], late: bool
                    ) -> tuple[str, dict[str, Any]]:
    conn = current_connection()
    if typ == "correction":
        tgt = data.get("corrects")
        new = data.get("event")
        row = conn.fetchone("SELECT status FROM product_external_events WHERE tenant_id=%s AND source=%s AND "
                            "event_id=%s", (p.tenant_id, source, tgt))
        if row is None or not isinstance(new, dict) or new.get("type") not in EXTERNAL_TYPES or \
                new.get("type") == "correction":
            return "rejected", {"reason": "a correction names an earlier event of this source and a replacement event"}
        conn.execute("UPDATE product_external_events SET status='corrected' WHERE tenant_id=%s AND source=%s AND "
                     "event_id=%s", (p.tenant_id, source, tgt))
        st, det = _apply_external(p, source, new["type"], new.get("loan_id", loan_id), new.get("data") or {}, late)
        return st, {"corrected": tgt, **det}
    if typ == "position_update":
        acct, sym, qty = data.get("custody_account"), str(data.get("symbol", "")).upper(), data.get("quantity")
        if not isinstance(acct, str) or not sym or isinstance(qty, bool) or not isinstance(qty, (int, float)) or qty < 0:
            return "rejected", {"reason": "custody_account, symbol and a non-negative quantity are required"}
        if late:
            return "applied", {"reason": "older than the position already applied: recorded, not applied"}
        from app.product import custody
        pos = conn.fetchone("SELECT quantity FROM product_custody_positions WHERE tenant_id=%s AND custody_account=%s "
                            "AND symbol=%s", (p.tenant_id, acct, sym))
        enc = conn.fetchone("SELECT COALESCE(SUM(quantity),0) AS q FROM product_collateral_liens WHERE tenant_id=%s AND "
                            "custody_account=%s AND symbol=%s AND status IN ('reserved','pledged')",
                            (p.tenant_id, acct, sym))
        encumbered = float(enc["q"] if enc else 0.0)
        if pos is None:
            custody.register(conn, p.tenant_id, acct, [{"symbol": sym, "quantity": float(qty)}])
        else:
            conn.execute("UPDATE product_custody_positions SET quantity=%s, verified_at=%s WHERE tenant_id=%s AND "
                         "custody_account=%s AND symbol=%s", (float(qty), _now(), p.tenant_id, acct, sym))
        det = {"custody_account": acct, "symbol": sym, "confirmed_quantity": float(qty),
               "previous_quantity": None if pos is None else float(pos["quantity"]), "encumbered": encumbered}
        if float(qty) + 1e-9 < encumbered:
            return "discrepancy", {**det, "reason": "the custodian confirms fewer units than CRI's liens encumber"}
        return "applied", det
    if loan_id is None:
        return "rejected", {"reason": f"a {typ} event names its loan"}
    sym = str(data.get("instrument") or data.get("symbol") or "").upper()
    if typ in ("execution_ack", "fill"):
        q, on = data.get("quantity"), data.get("value_date")
        rows = conn.fetchall("SELECT entry_id, quantity, amount FROM product_ledger WHERE tenant_id=%s AND loan_id=%s AND "
                             "kind='sale' AND instrument=%s AND value_date=%s", (p.tenant_id, loan_id, sym, on))
        got = sum(float(r["quantity"] or 0) for r in rows)
        if isinstance(q, bool) or not isinstance(q, (int, float)):
            return "rejected", {"reason": "quantity is required"}
        if abs(got - float(q)) > 1e-6 * max(1.0, float(q)):
            return "discrepancy", {"reason": "the reported execution differs from CRI's recorded sales", "instrument": sym,
                                   "value_date": on, "reported_quantity": float(q), "recorded_quantity": got}
        return "applied", {"instrument": sym, "value_date": on, "quantity": float(q), "matched_entries":
                           [r["entry_id"] for r in rows]}
    amt = data.get("amount")
    ent = data.get("entry_id")
    row = conn.fetchone("SELECT entry_id, amount, settled, instrument, quantity FROM product_ledger WHERE tenant_id=%s AND "
                        "loan_id=%s AND kind='sale' AND entry_id=%s", (p.tenant_id, loan_id, ent))
    if row is None:
        return "discrepancy", {"reason": "no recorded sale with this entry_id", "entry_id": ent}
    if typ == "settlement_confirmed":
        if isinstance(amt, bool) or not isinstance(amt, (int, float)):
            return "rejected", {"reason": "amount is required"}
        if abs(float(amt) - float(row["amount"])) > 0.01:
            return "discrepancy", {"reason": "settled amount differs from the recorded sale proceeds", "entry_id": ent,
                                   "reported": float(amt), "recorded": float(row["amount"])}
        if int(row["settled"]) == 2:
            return "discrepancy", {"reason": "confirmation of a settlement already reported as failed", "entry_id": ent}
        return "applied", {"entry_id": ent, "amount": float(amt),
                           "ledger_state": "settled" if int(row["settled"]) == 1 else "confirmed ahead of the "
                                                                                       "settlement date"}
    # settlement_failed
    if int(row["settled"]) == 1:
        return "discrepancy", {"reason": "failure reported for proceeds CRI already applied", "entry_id": ent}
    if int(row["settled"]) == 2:
        return "applied", {"entry_id": ent, "reason": "already recorded as failed"}
    loan = _loan(str(loan_id), lock=True)
    conn.execute("UPDATE product_ledger SET settled=2 WHERE tenant_id=%s AND entry_id=%s", (p.tenant_id, ent))
    pf = get_portfolio(loan["portfolio_id"])
    back = [{"symbol": str(row["instrument"]), "quantity": float(row["quantity"] or 0.0)}]
    cur = [{"symbol": h["symbol"], "quantity": float(h["quantity"])} for h in pf["holdings"]]
    _set_holdings(loan["portfolio_id"], _apply_holdings(cur, back, []), float(pf["cash"]), sold=True)
    return "discrepancy", {"reason": "settlement failed: the proceeds are no longer pending and the units are back in "
                                     "the pledged account; recovery is re-planned at the next monitoring pass",
                           "entry_id": ent, "instrument": row["instrument"], "quantity": float(row["quantity"] or 0)}



# ------------------------------------------------------------------ market data (F11)

def ingest_market_bars(bars: list[dict[str, Any]], source: str) -> dict[str, Any]:
    """Operations ingestion of provider bars into the successor's market-data store (admin
    credentials; provider adapters call this). Duplicates, corrections, backfills and late
    publication are distinguished; inconsistent bars are rejected with their reason."""
    from app.product import marketfeed
    p = require_principal()
    if p.role != "admin":
        raise Forbidden("market-data ingestion needs operations (admin) credentials")
    try:
        out = marketfeed.ingest(current_connection(), bars, source, p.actor)
    except ValueError as exc:
        raise ProductError(str(exc)) from exc
    append_audit("market_data_ingested", {"source": source, **{k: v for k, v in out.items() if k != "rejected"},
                                          "rejected": len(out["rejected"])})
    # F20: new or corrected market data marks the loans holding those instruments for the
    # next monitoring tick.
    marked = 0
    conn = current_connection()
    for mk, sym in sorted({(str(b.get("market", "")).upper(), str(b.get("symbol", "")).upper()) for b in bars
                           if isinstance(b, dict)}):
        cur = conn.execute(
            "UPDATE product_loans SET last_monitored_on=NULL WHERE market=%s AND state IN ('active','in_recovery',"
            "'settling') AND portfolio_id IN (SELECT portfolio_id FROM product_portfolios p WHERE "
            "p.tenant_id=product_loans.tenant_id AND p.holdings LIKE %s)", (mk, f'%"{sym}"%'))
        marked += max(0, int(getattr(cur, "rowcount", 0) or 0))
    out["loans_marked_for_reassessment"] = marked
    return out


def ingest_market_quotes(quotes: list[dict[str, Any]], source: str) -> dict[str, Any]:
    """Operations ingestion of live quotes (admin credentials; provider adapters call this).
    Loans holding a quoted instrument are marked for the next monitoring tick."""
    from app.product import marketfeed
    p = require_principal()
    if p.role != "admin":
        raise Forbidden("market-data ingestion needs operations (admin) credentials")
    try:
        out = marketfeed.ingest_quotes(current_connection(), quotes, source, p.actor)
    except ValueError as exc:
        raise ProductError(str(exc)) from exc
    append_audit("market_quotes_ingested", {"source": source, "added": out["added"], "duplicates": out["duplicates"],
                                            "rejected": len(out["rejected"])})
    conn = current_connection()
    marked = 0
    for mk, sym in sorted({(str(q.get("market", "")).upper(), str(q.get("symbol", "")).upper()) for q in quotes
                           if isinstance(q, dict)}):
        cur = conn.execute(
            "UPDATE product_loans SET last_monitored_on=NULL WHERE market=%s AND state IN ('active','in_recovery',"
            "'settling') AND portfolio_id IN (SELECT portfolio_id FROM product_portfolios p WHERE "
            "p.tenant_id=product_loans.tenant_id AND p.holdings LIKE %s)", (mk, f'%"{sym}"%'))
        marked += max(0, int(getattr(cur, "rowcount", 0) or 0))
    out["loans_marked_for_reassessment"] = marked
    return out


def _feed_quotes(req: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Fresh live quotes for the request's instruments (none for a past date)."""
    syms = sorted({str(h["symbol"]).upper() for h in (req.get("holdings") or req.get("holdings_after") or [])})
    if not syms or not req.get("market"):
        return {}
    from app.product import datasources
    try:
        out = {}
        for sym in syms:
            q = datasources.latest_quote(current_connection(), compute.sym_market(str(req["market"]), sym), sym)
            if q is not None and (not req.get("as_of") or q["quoted_at"][:10] >= str(req["as_of"])[:10]):
                out[sym] = q
        return out
    except Exception:  # noqa: BLE001 - no quotes table (older schema): closes and estimated spreads apply
        return {}


# ------------------------------------------------------------------ data sources (9 Dec 2026)

def data_sources() -> dict[str, Any]:
    """The institution's data source per market and data type, with Lombard's defaults."""
    from app.product import datasources
    p = require_principal()
    return {"tenant_id": p.tenant_id, "sources": datasources.overview(current_connection(), p.tenant_id),
            "choices": ["lombard", "client", "venue:<name>"],
            "note": ("client: the institution's own data pushed through the API, used for its account only; "
                     "fallback: Lombard's data when the chosen source has nothing fresh")}


def set_data_source(market: str, data_type: str, source: str, fallback: bool, label: str | None,
                    reason: str | None) -> dict[str, Any]:
    """Change the institution's source for one market and data type (approver; audited,
    append-only). Loans in that market are reassessed at the next tick."""
    from app.product import datasources
    p = require("approver")
    try:
        out = datasources.set_choice(current_connection(), p.tenant_id, market, data_type, source, fallback, label,
                                     reason, p.actor)
    except ValueError as exc:
        raise ProductError(str(exc)) from exc
    append_audit("data_source_changed", out)
    if out["market"] != "FX":
        current_connection().execute("UPDATE product_loans SET last_monitored_on=NULL WHERE tenant_id=%s AND market=%s "
                                     "AND state IN ('active','in_recovery','settling')", (p.tenant_id, out["market"]))
    return out


def ingest_client_bars(bars: list[dict[str, Any]], source: str) -> dict[str, Any]:
    """The institution's own price bars, for its account only (operator)."""
    from app.product import marketfeed
    p = require("operator")
    try:
        out = marketfeed.ingest(current_connection(), bars, source, p.actor, tenant_id=p.tenant_id)
    except ValueError as exc:
        raise ProductError(str(exc)) from exc
    append_audit("client_market_data_ingested", {"source": source, "inserted": out["inserted"],
                                                 "rejected": len(out["rejected"])})
    return out


def ingest_client_quotes(quotes: list[dict[str, Any]], source: str) -> dict[str, Any]:
    """The institution's own live quotes, for its account only (operator)."""
    from app.product import marketfeed
    p = require("operator")
    try:
        out = marketfeed.ingest_quotes(current_connection(), quotes, source, p.actor, tenant_id=p.tenant_id)
    except ValueError as exc:
        raise ProductError(str(exc)) from exc
    append_audit("client_market_quotes_ingested", {"source": source, "added": out["added"],
                                                   "rejected": len(out["rejected"])})
    return out


def ingest_fx_rates(rates: list[dict[str, Any]], source: str) -> dict[str, Any]:
    """Exchange rates: operations (admin) write Lombard's; an institution's operator writes its
    own (used only for its account, when its FX source is ``client``)."""
    from app.product import datasources
    p = require_principal()
    tenant = datasources.LOMBARD if p.role == "admin" else require("operator").tenant_id
    try:
        out = datasources.ingest_fx(current_connection(), rates, source, p.actor, tenant_id=tenant)
    except ValueError as exc:
        raise ProductError(str(exc)) from exc
    append_audit("fx_rates_ingested", {"source": source, "scope": tenant, "added": out["added"],
                                       "rejected": len(out["rejected"])})
    return out


def fx_rate(base: str, quote: str, on: str | None = None) -> dict[str, Any]:
    from app.product import datasources
    require_principal()
    d = date.fromisoformat(on) if on else datetime.now(UTC).date()
    r = datasources.fx_rate(current_connection(), base, quote, d)
    if r is None:
        raise ProductError(f"no {base.upper()}/{quote.upper()} rate within 7 days of {d.isoformat()}")
    return {"base": base.upper(), "quote": quote.upper(), "on": d.isoformat(), **r}


def market_data_status(market: str) -> dict[str, Any]:
    from app.product import marketfeed
    p = require_principal()
    _market(market)
    as_of = clock(market, p)
    return marketfeed.status(current_connection(), market, calendar(market), as_of)
