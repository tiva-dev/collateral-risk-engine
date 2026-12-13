"""Plans and billing (8 Dec 2026; commercial plan approved by the founder).

| | Newcomer | Standard | Growth | Enterprise |
|---|---|---|---|---|
| Monthly commitment | $0 | $500 | $1,000 | $5,000 fixed |
| Annual commitment (billed annually) | n/a | $5,000 | $10,000 | $50,000 fixed |
| Origination (per booked loan) | 0.10%, cap $50 | 0.10%, cap $50 | 0.10%, cap $25 | included |
| Monitoring (annualised, on outstanding) | 2% | 1% | 0.5% | included |
| Scheduled recalculation | 15 min | 15 min | 5 min | 1 min |
| Duration | 90 days | ongoing | ongoing | ongoing |
| Credits included per month | 50 | 100 | 250 | 500 |

Credits beyond the month's allowance cost $0.25 (allowances 10x the first draft, 8 Dec, founder's
decision). Uses: an assessment 1, an out-of-schedule check
1, a stress test by its formula (``credits.price``), an Ask Lombard question by its model cost.

Rules (defaults where the plan is silent, each a setting):

* **Monthly invoice** = max(monthly commitment, usage); Enterprise = fixed fee + credits beyond the
  allowance. No rollover of unused commitment or credits.
* **Annual billing**: the commitment is paid upfront at the start of each subscription year; usage
  accumulates over the year and the part above the commitment is billed in the month it arises.
* **Origination**: once per loan, on its first disbursement, at the rate with the cap per loan.
* **Monitoring**: the annual rate x each calendar day's outstanding balance / 365 (the balance of
  the latest monitoring pass on or before the day, while the loan is open).
* **Currency**: fees are in USD; NGN amounts convert at the subscription's reference rate
  (``ngn_per_usd``), set by an administrator. Without one, NGN fees are reported in NGN and the
  statement says the rate is missing.
* **Credits on a plan are billed after use**: usage is never refused for lack of a prepaid
  balance. Grants and purchases in a month reduce that month's billable credits. An institution
  without a plan keeps the prepaid balance rule.
* **Newcomer** ends 90 days after it starts: new assessments and bookings then pause until a paid
  plan is chosen; monitoring of existing loans continues, billed at Newcomer rates.
* An institution without a plan (internal sandboxes) keeps prepaid credits for stress tests and
  Ask Lombard and is not charged for assessments or out-of-schedule checks.
* Statements exclude taxes (VAT, withholding). No payment is processed here.
"""

from __future__ import annotations

import json
import math
from calendar import monthrange
from datetime import date, datetime, timedelta
from typing import Any

CREDIT_PRICE_USD = 0.25
ASSESSMENT_CREDITS = 1
CHECK_NOW_CREDITS = 1

PLANS: dict[str, dict[str, Any]] = {
    "newcomer": {"name": "Newcomer", "monthly_commitment": 0.0, "annual_commitment": None,
                 "origination_rate": 0.001, "origination_cap_usd": 50.0, "monitoring_rate": 0.02,
                 "interval_minutes": 15, "duration_days": 90, "included_credits": 50, "fixed": False,
                 "markets": "NGX, US, crypto (NGN, USD)"},
    "standard": {"name": "Standard", "monthly_commitment": 500.0, "annual_commitment": 5000.0,
                 "origination_rate": 0.001, "origination_cap_usd": 50.0, "monitoring_rate": 0.01,
                 "interval_minutes": 15, "duration_days": None, "included_credits": 100, "fixed": False,
                 "markets": "NGX, US, crypto (NGN, USD)"},
    "growth": {"name": "Growth", "monthly_commitment": 1000.0, "annual_commitment": 10000.0,
               "origination_rate": 0.001, "origination_cap_usd": 25.0, "monitoring_rate": 0.005,
               "interval_minutes": 5, "duration_days": None, "included_credits": 250, "fixed": False,
               "markets": "NGX, US, crypto (NGN, USD); expansion subject to data availability"},
    "enterprise": {"name": "Enterprise", "monthly_commitment": 5000.0, "annual_commitment": 50000.0,
                   "origination_rate": 0.0, "origination_cap_usd": 0.0, "monitoring_rate": 0.0,
                   "interval_minutes": 1, "duration_days": None, "included_credits": 500, "fixed": True,
                   "markets": "unlimited; a new market on request, subject to data availability"},
}
CYCLES = ("monthly", "annual")
MARKET_CCY = {"NGX": "NGN", "US": "USD", "CRYPTO": "USD", "US+CRYPTO": "USD", "US@NGN": "NGN",
              "CRYPTO@NGN": "NGN", "US+CRYPTO@NGN": "NGN", "ALL": "USD", "ALL@NGN": "NGN"}

M21 = """
CREATE TABLE IF NOT EXISTS product_subscriptions (
  tenant_id TEXT NOT NULL,
  subscription_id TEXT PRIMARY KEY,
  plan TEXT NOT NULL CHECK (plan IN ('newcomer','standard','growth','enterprise')),
  billing_cycle TEXT NOT NULL CHECK (billing_cycle IN ('monthly','annual')),
  started_on TEXT NOT NULL,
  ngn_per_usd DOUBLE PRECISION,
  overrides TEXT,
  reason TEXT,
  actor TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS product_subscriptions_tenant ON product_subscriptions(tenant_id, created_at);
"""

TABLES = ("product_subscriptions",)


def rls() -> str:
    out = []
    for table in TABLES:
        out.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        out.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table};")
        out.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true));"
        )
    return "\n".join(out)


def revoke() -> str:
    """Plan history is append-only for the application logins (a change is a new row)."""
    template = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '@ROLE@') THEN
    REVOKE UPDATE, DELETE, TRUNCATE ON product_subscriptions FROM @ROLE@;
  END IF;
END $$;
"""
    return "".join(template.replace("@ROLE@", role) for role in ("cri_app", "cri_app_b"))


# --------------------------------------------------------------------------- subscriptions

def terms(sub: dict[str, Any] | None) -> dict[str, Any] | None:
    """The plan's terms with any contract overrides (Enterprise) applied."""
    if not sub:
        return None
    t = dict(PLANS[sub["plan"]])
    ov = sub.get("overrides") or {}
    if isinstance(ov, str):
        ov = json.loads(ov or "{}")
    for k in ("monthly_commitment", "annual_commitment", "origination_rate", "origination_cap_usd",
              "monitoring_rate", "interval_minutes", "included_credits"):
        if k in ov:
            t[k] = ov[k]
    return t


def current(conn: Any, tenant_id: str) -> dict[str, Any] | None:
    r = conn.fetchone("SELECT subscription_id, plan, billing_cycle, started_on, ngn_per_usd, overrides, reason, actor, "
                      "created_at FROM product_subscriptions WHERE tenant_id=%s ORDER BY created_at DESC, "
                      "subscription_id DESC LIMIT 1", (tenant_id,))
    if not r:
        return None
    sub = dict(r)
    sub["overrides"] = json.loads(sub.get("overrides") or "{}")
    t = terms(sub)
    assert t is not None
    sub["terms"] = t
    if t.get("duration_days"):
        sub["ends_on"] = (date.fromisoformat(sub["started_on"]) + timedelta(days=int(t["duration_days"]))).isoformat()
    return sub


def history(conn: Any, tenant_id: str) -> list[dict[str, Any]]:
    rows = conn.fetchall("SELECT subscription_id, plan, billing_cycle, started_on, ngn_per_usd, reason, actor, "
                         "created_at FROM product_subscriptions WHERE tenant_id=%s ORDER BY created_at DESC",
                         (tenant_id,))
    return [dict(r) for r in rows]


def validate(plan: str, cycle: str, started_on: str, ngn_per_usd: float | None,
             overrides: dict[str, Any] | None) -> None:
    if plan not in PLANS:
        raise ValueError(f"plan must be one of {sorted(PLANS)}")
    if cycle not in CYCLES:
        raise ValueError("billing_cycle must be monthly or annual")
    if plan == "newcomer" and cycle != "monthly":
        raise ValueError("Newcomer is billed monthly (it has no annual commitment)")
    date.fromisoformat(started_on)
    if ngn_per_usd is not None and (isinstance(ngn_per_usd, bool) or not 1 <= float(ngn_per_usd) <= 1e6):
        raise ValueError("ngn_per_usd must be between 1 and 1,000,000")
    ov = overrides or {}
    if ov and plan != "enterprise":
        raise ValueError("contract overrides apply to Enterprise only")
    bad = set(ov) - {"monthly_commitment", "annual_commitment", "included_credits"}
    if bad:
        raise ValueError(f"unknown overrides: {sorted(bad)}")
    for k, v in ov.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise ValueError(f"{k} must be a non-negative number")


def interval_minutes(sub: dict[str, Any] | None, policy_minutes: int | None) -> int:
    """The effective recalculation interval: the policy's, never shorter than the plan allows."""
    pm = int(policy_minutes or 5)
    if not sub:
        return pm
    return max(pm, int(sub["terms"]["interval_minutes"]))


def originations_open(sub: dict[str, Any] | None, today: date) -> tuple[bool, str | None]:
    if sub and sub.get("ends_on") and today >= date.fromisoformat(sub["ends_on"]):
        return False, (f"the Newcomer evaluation ended on {sub['ends_on']}: choose a plan to make new assessments "
                       "and bookings (existing loans are still monitored)")
    return True, None


# --------------------------------------------------------------------------- statements

def _month_bounds(month: str) -> tuple[date, date]:
    y, m = (int(x) for x in month.split("-"))
    return date(y, m, 1), date(y, m, monthrange(y, m)[1])


def _to_usd(amount: float, ccy: str, rate: float | None) -> float | None:
    if ccy == "USD":
        return amount
    return amount / rate if rate else None


def _day(ts: Any) -> date:
    return datetime.fromisoformat(str(ts)).date() if not isinstance(ts, date) else ts


def usage(conn: Any, tenant_id: str, sub: dict[str, Any], start: date, end: date) -> dict[str, Any]:
    """Usage between two calendar dates (inclusive): origination, monitoring and credits."""
    t = sub["terms"]
    rate = sub.get("ngn_per_usd")
    loans = {r["loan_id"]: dict(r) for r in conn.fetchall(
        "SELECT loan_id, market, state, updated_at FROM product_loans WHERE tenant_id=%s", (tenant_id,))}
    # Origination: each loan's first disbursement.
    orig_lines: list[dict[str, Any]] = []
    orig_usd = 0.0
    orig_missing: dict[str, float] = {}
    first: dict[str, dict[str, Any]] = {}
    for r in conn.fetchall("SELECT loan_id, amount, created_at FROM product_ledger WHERE tenant_id=%s AND "
                           "kind='disbursement' ORDER BY created_at, entry_id", (tenant_id,)):
        first.setdefault(r["loan_id"], dict(r))
    for lid, r in first.items():
        d = _day(r["created_at"])
        if not start <= d <= end or lid not in loans:
            continue
        ccy = MARKET_CCY.get(loans[lid]["market"], "USD")
        amt = abs(float(r["amount"]))
        usd = _to_usd(amt, ccy, rate)
        fee = None if usd is None else min(usd * t["origination_rate"], t["origination_cap_usd"])
        line: dict[str, Any] = {"loan_id": lid, "booked_on": d.isoformat(), "amount": amt, "currency": ccy,
                                "fee_usd": fee}
        if fee is None:
            local_fee = amt * float(t["origination_rate"])
            line["fee_local"] = local_fee
            orig_missing[ccy] = orig_missing.get(ccy, 0.0) + local_fee
        else:
            orig_usd += fee
        orig_lines.append(line)
    # Monitoring: the daily outstanding balance from the monitoring passes.
    passes: dict[str, list[tuple[date, float]]] = {}
    for r in conn.fetchall("SELECT loan_id, body, created_at FROM product_monitoring WHERE tenant_id=%s "
                           "ORDER BY created_at", (tenant_id,)):
        b = json.loads(r["body"]) if isinstance(r["body"], str) else (r["body"] or {})
        debt = (b.get("outstanding", b.get("debt")) if isinstance(b, dict) else None)
        if debt is None:
            continue
        passes.setdefault(r["loan_id"], []).append((_day(r["created_at"]), float(debt)))
    mon_usd, loan_days = 0.0, 0
    mon_missing: dict[str, float] = {}
    mon_lines: list[dict[str, Any]] = []
    for lid, ps in passes.items():
        if lid not in loans:
            continue
        ccy = MARKET_CCY.get(loans[lid]["market"], "USD")
        closed_on = _day(loans[lid]["updated_at"]) if loans[lid]["state"] in ("closed", "declined") else None
        bal_days = 0.0
        days = 0
        d = start
        k = -1
        while d <= end:
            while k + 1 < len(ps) and ps[k + 1][0] <= d:
                k += 1
            if k >= 0 and (closed_on is None or d < closed_on) and ps[k][1] > 0:
                bal_days += ps[k][1]
                days += 1
            d += timedelta(days=1)
        if not days:
            continue
        local = t["monitoring_rate"] * bal_days / 365.0
        usd = _to_usd(local, ccy, rate)
        loan_days += days
        mon_lines.append({"loan_id": lid, "currency": ccy, "days": days, "average_balance": bal_days / days,
                          "fee_usd": usd, **({"fee_local": local} if usd is None else {})})
        if usd is None:
            mon_missing[ccy] = mon_missing.get(ccy, 0.0) + local
        else:
            mon_usd += usd
    # Credits.
    used = granted = 0.0
    for r in conn.fetchall("SELECT kind, credits, created_at FROM product_credits WHERE tenant_id=%s", (tenant_id,)):
        if not start <= _day(r["created_at"]) <= end:
            continue
        c = float(r["credits"])
        if r["kind"] in ("consume", "refund"):
            used -= c
        elif c > 0:
            granted += c
    months = max(1, (end.year - start.year) * 12 + end.month - start.month + 1)
    allowance = float(t["included_credits"]) * months
    billable = max(0.0, used - allowance - granted)
    credits_usd = billable * CREDIT_PRICE_USD
    fees_usd = 0.0 if t["fixed"] else orig_usd + mon_usd
    return {"origination": {"loans": len(orig_lines), "fee_usd": 0.0 if t["fixed"] else orig_usd,
                            "unconverted": orig_missing, "lines": orig_lines,
                            "included_in_contract": bool(t["fixed"])},
            "monitoring": {"loan_days": loan_days, "fee_usd": 0.0 if t["fixed"] else mon_usd,
                           "unconverted": mon_missing, "lines": mon_lines, "included_in_contract": bool(t["fixed"])},
            "credits": {"used": used, "included": allowance, "granted_or_purchased": granted, "billable": billable,
                        "price_usd": CREDIT_PRICE_USD, "fee_usd": credits_usd},
            "usage_usd": fees_usd + credits_usd,
            "rate_missing": bool(orig_missing or mon_missing)}


def _year_start(sub: dict[str, Any], d: date) -> date:
    s = date.fromisoformat(sub["started_on"])
    ys = s
    while True:
        try:
            nxt = ys.replace(year=ys.year + 1)
        except ValueError:          # 29 February
            nxt = ys.replace(year=ys.year + 1, day=28)
        if nxt > d:
            return ys
        ys = nxt


def statement(conn: Any, tenant_id: str, month: str, today: date | None = None) -> dict[str, Any]:
    """The month's statement: usage, commitment and the amount to invoice (USD, excluding tax)."""
    sub = current(conn, tenant_id)
    if sub is None:
        return {"plan": None, "month": month, "note": "no plan: credits are prepaid; nothing is invoiced"}
    t = sub["terms"]
    m0, m1 = _month_bounds(month)
    started = date.fromisoformat(sub["started_on"])
    if today:
        m1 = min(m1, today)
    lo = max(m0, started)
    u = usage(conn, tenant_id, sub, lo, m1) if lo <= m1 else usage(conn, tenant_id, sub, m1, m0)
    out: dict[str, Any] = {"month": month, "plan": t["name"], "plan_id": sub["plan"],
                           "billing_cycle": sub["billing_cycle"], "currency": "USD", "taxes": "excluded",
                           "period": [lo.isoformat(), m1.isoformat()], "usage": u,
                           "ngn_per_usd": sub.get("ngn_per_usd"), "in_progress": bool(today and today < _month_bounds(
                               month)[1])}
    if sub["billing_cycle"] == "monthly" or t.get("annual_commitment") is None:
        commit = float(t["monthly_commitment"])
        invoice = commit + u["usage_usd"] if t["fixed"] else max(commit, u["usage_usd"])
        out.update({"commitment_usd": commit, "invoice_usd": invoice,
                    "rule": ("fixed fee plus credits beyond the allowance" if t["fixed"] else
                             "the larger of the monthly commitment and usage")})
    else:
        annual = float(t["annual_commitment"])
        ys = _year_start(sub, max(m0, started))
        before = usage(conn, tenant_id, sub, ys, m0 - timedelta(days=1))["usage_usd"] if m0 > ys else 0.0
        through = before + u["usage_usd"]
        overage = max(0.0, through - annual) - max(0.0, before - annual)
        upfront = annual if ys.year == m0.year and ys.month == m0.month else 0.0
        out.update({"commitment_usd": annual, "year_started_on": ys.isoformat(), "year_usage_through_month_usd": through,
                    "overage_usd": overage, "upfront_usd": upfront, "invoice_usd": upfront + overage,
                    "rule": "annual commitment paid upfront; usage above it billed in the month it arises"})
    if sub.get("ends_on"):
        out["evaluation_ends_on"] = sub["ends_on"]
    return out


def credit_cost_note() -> dict[str, Any]:
    return {"assessment": ASSESSMENT_CREDITS, "check_now": CHECK_NOW_CREDITS,
            "stress_test": "1 to 8 by holdings and remaining term", "ask_lombard": "usually 1, up to 3",
            "price_usd_beyond_allowance": CREDIT_PRICE_USD}


def ceil_credits(x: float) -> int:
    return max(0, math.ceil(x))
