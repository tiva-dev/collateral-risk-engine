"""Credits (6 Dec 2026): stress tests and, since 8 Dec, Ask Lombard questions.

The full simulation stress test (the conditional lifecycle simulation from a loan's current
state) is an add-on: each run consumes credits from the institution's balance. Institutions
choose when it runs (loans in trouble, a rotation, on request) in their lending policy; runs
that cannot be paid for are skipped and reported, never silently dropped.

Pricing follows the computation, which grows with the number of holdings (one joint simulation
over all of them) and with the remaining term (the simulated horizon):

    credits = ceil((1 + 0.5 x (holdings - 1)) x ceil(remaining sessions / 63))

so a single-holding loan with up to about three months left costs 1 credit, a three-holding
loan with a year left costs 8. The measured compute time of each run is recorded with its
result (loan stress_test.compute_seconds), so the price can be reviewed against actual cost.

The ledger is append-only: grants and purchases add credits, runs consume them, a failed run is
refunded. Purchases are recorded by an administrator with the payment reference; no payment is
processed here.
"""

from __future__ import annotations

import math
from typing import Any

KINDS = ("grant", "purchase", "consume", "refund", "adjustment")

M17 = """
CREATE TABLE IF NOT EXISTS product_credits (
  tenant_id TEXT NOT NULL,
  entry_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('grant','purchase','consume','refund','adjustment')),
  credits DOUBLE PRECISION NOT NULL,
  loan_id TEXT,
  job_id TEXT,
  reason TEXT,
  reference TEXT,
  actor TEXT,
  compute_seconds DOUBLE PRECISION,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS product_credits_tenant ON product_credits(tenant_id, created_at);
"""

CREDIT_TABLES = ("product_credits",)


def rls() -> str:
    out = []
    for table in CREDIT_TABLES:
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
    """The ledger is append-only for the application logins (appended after every grant, as
    the intelligence store's revoke is)."""
    template = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '@ROLE@') THEN
    REVOKE UPDATE, DELETE, TRUNCATE ON product_credits FROM @ROLE@;
  END IF;
END $$;
"""
    return "".join(template.replace("@ROLE@", role) for role in ("cri_app", "cri_app_b"))


def price(holdings: int, remaining_sessions: int) -> int:
    """Credits for one stress-test run."""
    n = max(1, int(holdings))
    term = max(1, math.ceil(max(1, int(remaining_sessions)) / 63))
    return math.ceil((1 + 0.5 * (n - 1)) * term)


# Ask Lombard (8 Dec 2026): each answered question consumes credits in proportion to what the AI
# model actually cost for it, at least 1. A question whose answer is held back (figures that
# could not be traced to the records) is not charged.
ASSISTANT_USD_PER_CREDIT = 0.10


def assistant_price(model_cost_usd: float | None) -> int:
    """Credits for one answered assistant question."""
    c = max(0.0, float(model_cost_usd or 0.0))
    return max(1, math.ceil(round(c / ASSISTANT_USD_PER_CREDIT, 6)))


def balance(conn: Any, tenant_id: str) -> float:
    row = conn.fetchone("SELECT COALESCE(SUM(credits), 0) AS b FROM product_credits WHERE tenant_id=%s", (tenant_id,))
    return float(row["b"] if row else 0.0)


def entries(conn: Any, tenant_id: str, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.fetchall("SELECT entry_id, kind, credits, loan_id, job_id, reason, reference, actor, compute_seconds, "
                         "created_at FROM product_credits WHERE tenant_id=%s ORDER BY created_at DESC, entry_id DESC "
                         "LIMIT %s", (tenant_id, int(limit)))
    return [dict(r) for r in rows]


def record(conn: Any, tenant_id: str, entry_id: str, kind: str, credits: float, created_at: str, *,
           loan_id: str | None = None, job_id: str | None = None, reason: str | None = None,
           reference: str | None = None, actor: str | None = None, compute_seconds: float | None = None) -> None:
    if kind not in KINDS:
        raise ValueError(f"credit entry kind must be one of {KINDS}")
    conn.execute("INSERT INTO product_credits (tenant_id, entry_id, kind, credits, loan_id, job_id, reason, reference, "
                 "actor, compute_seconds, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (tenant_id, entry_id, kind, float(credits), loan_id, job_id, reason, reference, actor,
                  compute_seconds, created_at))
