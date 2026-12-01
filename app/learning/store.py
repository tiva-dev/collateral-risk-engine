"""Persistent intelligence-governance storage (migration 11).

One append-only, hash-chained, tenant-scoped event table (``intel_events``) holds every
stream that must survive restarts and be shared by service instances:

* ``registry``            model registry events (register, metrics, transitions with
                          signed approvals, rollback) - the registry's state is a pure
                          function of this stream;
* ``artifacts``           immutable model artifacts (content hash, size, location);
* ``experiments``         experiment-tracking runs (config hash, dataset hashes, metrics);
* ``federation``          coordinator round records, each signed by the coordinator;
* ``privacy:<scope>``     the differential-privacy ledger (replayed on start);
* ``workflows``           scheduled challenger and learning workflow runs;
* ``analyst``             tenant-isolated Analyst audit (argument/result hashes only).

Rows are never updated or deleted (Postgres trigger; the application role has no
UPDATE/DELETE grant). Each row carries ``prev_hash`` and ``hash`` over its canonical body,
so a gap, edit or reorder is detected on replay (``verify``). Writers serialise per stream
with a transaction-scoped advisory lock, so concurrent instances cannot fork a chain.

``intel_usage`` holds per-tenant, per-day Analyst token and cost counters and the request
timestamps used for the cross-instance rate limit.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

TABLES = ("intel_events", "intel_usage")

M11 = """
CREATE TABLE IF NOT EXISTS intel_events (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  stream TEXT NOT NULL,
  seq {BIGINT} NOT NULL,
  at {TS} NOT NULL,
  body TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL,
  PRIMARY KEY (tenant_id, stream, seq)
);
CREATE TABLE IF NOT EXISTS intel_usage (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  kind TEXT NOT NULL CHECK (kind IN ('request','tokens','cost')),
  day TEXT NOT NULL,
  at {TS} NOT NULL,
  amount DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS intel_usage_tenant_day ON intel_usage(tenant_id, day, kind);
"""

M11_POSTGRES_EXTRA = """
DROP TRIGGER IF EXISTS intel_events_append_only ON intel_events;
CREATE TRIGGER intel_events_append_only BEFORE UPDATE OR DELETE ON intel_events
  FOR EACH ROW EXECUTE FUNCTION cri_forbid_mutation();
"""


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
            "tenant_id = current_setting('cri.tenant_id', true));")
    return "\n".join(out)


def revoke() -> str:
    template = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '@ROLE@') THEN
    REVOKE UPDATE, DELETE, TRUNCATE ON intel_events FROM @ROLE@;
  END IF;
END $$;
"""
    return "".join(template.replace("@ROLE@", role) for role in ("cri_app", "cri_app_b"))


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def chain_hash(prev: str, body: dict[str, Any]) -> str:
    return hashlib.sha256((prev + "|" + canonical(body)).encode()).hexdigest()


class IntegrityError(RuntimeError):
    pass


class Stream:
    """An append-only hash-chained stream in ``intel_events``.

    ``db`` is the platform ``Database``. Each call opens its own transaction scoped to
    ``tenant_id`` (row-level security), unless ``conn`` is given (the caller's transaction)."""

    def __init__(self, db: Any, tenant_id: str, stream: str, conn: Any = None):
        self.db, self.tenant_id, self.stream, self._conn = db, tenant_id, stream, conn

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        if self._conn is not None:
            yield self._conn
        else:
            with self.db.transaction(self.tenant_id) as c:
                yield c

    @contextmanager
    def exclusive(self) -> Iterator[Any]:
        """Serialise read-modify-append across instances (transaction-scoped advisory lock)."""
        with self._tx() as c:
            c.advisory_lock(f"intel:{self.tenant_id}:{self.stream}")
            prev, self._conn = self._conn, c
            try:
                yield c
            finally:
                self._conn = prev

    def append(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.exclusive() as c:
            last = c.fetchone("SELECT seq, hash FROM intel_events WHERE tenant_id=%s AND stream=%s "
                              "ORDER BY seq DESC LIMIT 1", (self.tenant_id, self.stream))
            seq = int(last["seq"]) + 1 if last else 1
            prev = last["hash"] if last else ""
            at = body.get("at") or datetime.now(UTC).isoformat()
            body = {"at": at, **body}
            h = chain_hash(prev, body)
            c.execute("INSERT INTO intel_events (tenant_id, stream, seq, at, body, prev_hash, hash) "
                      "VALUES (%s,%s,%s,%s,%s,%s,%s)", (self.tenant_id, self.stream, seq, at, canonical(body), prev, h))
            return {"seq": seq, "hash": h, "prev_hash": prev, **body}

    def events(self, verify: bool = True) -> list[dict[str, Any]]:
        with self._tx() as c:
            rows = c.fetchall("SELECT seq, body, prev_hash, hash FROM intel_events WHERE tenant_id=%s AND stream=%s "
                              "ORDER BY seq", (self.tenant_id, self.stream))
        out, prev = [], ""
        for i, r in enumerate(rows, start=1):
            body = json.loads(r["body"])
            if verify and (int(r["seq"]) != i or r["prev_hash"] != prev or r["hash"] != chain_hash(prev, body)):
                raise IntegrityError(f"stream {self.stream} failed its integrity check at seq {r['seq']}")
            prev = r["hash"]
            out.append(body)
        return out

    def head(self) -> dict[str, Any]:
        with self._tx() as c:
            r = c.fetchone("SELECT seq, hash FROM intel_events WHERE tenant_id=%s AND stream=%s "
                           "ORDER BY seq DESC LIMIT 1", (self.tenant_id, self.stream))
        return {"stream": self.stream, "length": int(r["seq"]) if r else 0, "head": r["hash"] if r else ""}


class DbMeter:
    """Cross-instance Analyst budgets: requests per minute, daily tokens and cost per tenant,
    counted in ``intel_usage`` (every instance sees the same counters)."""

    def __init__(self, db: Any):
        self.db = db

    def admit(self, tenant_id: str, per_minute: int) -> None:
        from app.analyst.gateway import BudgetExceeded
        now = datetime.now(UTC)
        with self.db.transaction(tenant_id) as c:
            c.advisory_lock(f"analyst-meter:{tenant_id}")
            n = c.fetchone("SELECT COUNT(*) AS n FROM intel_usage WHERE tenant_id=%s AND kind='request' AND at > %s",
                           (tenant_id, (now - timedelta(seconds=60)).isoformat()))
            if int((n or {}).get("n") or 0) >= per_minute:
                raise BudgetExceeded("rate limit: too many Analyst requests this minute")
            c.execute("INSERT INTO intel_usage (tenant_id, kind, day, at, amount) VALUES (%s,'request',%s,%s,1)",
                      (tenant_id, now.date().isoformat(), now.isoformat()))

    def charge(self, tenant_id: str, tokens: int, cost_usd: float, token_budget: int, cost_budget: float) -> None:
        from app.analyst.gateway import BudgetExceeded
        now = datetime.now(UTC)
        day = now.date().isoformat()
        with self.db.transaction(tenant_id) as c:
            c.advisory_lock(f"analyst-meter:{tenant_id}")
            for kind, amt in (("tokens", float(tokens)), ("cost", float(cost_usd))):
                c.execute("INSERT INTO intel_usage (tenant_id, kind, day, at, amount) VALUES (%s,%s,%s,%s,%s)",
                          (tenant_id, kind, day, now.isoformat(), amt))
            tot = {r["kind"]: float(r["s"] or 0) for r in c.fetchall(
                "SELECT kind, SUM(amount) AS s FROM intel_usage WHERE tenant_id=%s AND day=%s GROUP BY kind",
                (tenant_id, day))}
        if tot.get("tokens", 0.0) > token_budget:
            raise BudgetExceeded("daily token budget for this tenant exhausted")
        if tot.get("cost", 0.0) > cost_budget:
            raise BudgetExceeded("daily LLM cost budget for this tenant exhausted")

    def usage(self, tenant_id: str) -> dict[str, float]:
        day = datetime.now(UTC).date().isoformat()
        with self.db.transaction(tenant_id) as c:
            return {r["kind"]: float(r["s"] or 0) for r in c.fetchall(
                "SELECT kind, SUM(amount) AS s FROM intel_usage WHERE tenant_id=%s AND day=%s GROUP BY kind",
                (tenant_id, day))}
