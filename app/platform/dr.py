"""Disaster-recovery verification of the complete financial state (F52).

A restore drill passes only when the restored clone reproduces every table the platform
holds (original platform, successor product, intelligence and console tables, discovered
from the database catalogue, not a fixed list) and its financial records are internally
consistent. Rows written to the live database after the backup point legitimately differ;
for tables with a creation timestamp the comparison is made on rows created at or before
the backup point (the clone's latest audit record).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.learning.store import chain_hash

TIME_COLUMNS = ("updated_at", "created_at", "recorded_at", "at", "evaluated_at", "requested_at")


def tables(conn: Any, dialect: str) -> list[str]:
    if dialect == "postgres":
        rows = conn.fetchall("SELECT table_name AS t FROM information_schema.tables WHERE table_schema='public' "
                             "AND table_type='BASE TABLE' ORDER BY table_name")
    else:
        rows = conn.fetchall("SELECT name AS t FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                             "ORDER BY name")
    return [str(r["t"]) for r in rows]


def columns(conn: Any, dialect: str, table: str) -> list[str]:
    if dialect == "postgres":
        rows = conn.fetchall("SELECT column_name AS c FROM information_schema.columns WHERE table_schema='public' "
                             "AND table_name=%s ORDER BY ordinal_position", (table,))
        return [str(r["c"]) for r in rows]
    cur = conn.execute(f"SELECT * FROM {table} LIMIT 0")  # nosec B608 - catalogue name
    return [d[0] for d in cur.description]


def rows_of(conn: Any, dialect: str, table: str, cutoff: str | None) -> tuple[list[str], str | None]:
    """Canonical rows of ``table`` (all, or those last written at or before ``cutoff`` when the
    table records a write time; the latest-write column is preferred)."""
    cols = columns(conn, dialect, table)
    tcol = next((c for c in TIME_COLUMNS if c in cols), None)
    # Table and column names come from the database catalogue, never from input.
    if cutoff and tcol:
        rows = conn.fetchall(f"SELECT * FROM {table} WHERE CAST({tcol} AS TEXT) <= %s", (cutoff,))  # nosec B608
    else:
        rows = conn.fetchall(f"SELECT * FROM {table}")  # nosec B608
    return sorted(json.dumps(r, sort_keys=True, default=str) for r in rows), tcol


def digest(conn: Any, dialect: str, table: str, cutoff: str | None) -> dict[str, Any]:
    canon, tcol = rows_of(conn, dialect, table, cutoff)
    return {"rows": len(canon), "sha256": hashlib.sha256("\n".join(canon).encode()).hexdigest(), "time_column": tcol}


def integrity(conn: Any) -> dict[str, Any]:
    """Referential and financial consistency of the restored successor records."""
    out: dict[str, Any] = {}

    def n(sql: str) -> int:
        r = conn.fetchone(sql)
        return int(r["n"]) if r else 0
    out["loans_without_policy_version"] = n(
        "SELECT COUNT(*) AS n FROM product_loans l WHERE NOT EXISTS (SELECT 1 FROM lending_policies p WHERE "
        "p.tenant_id=l.tenant_id AND p.policy_id=l.policy_id AND p.version=l.policy_version)")
    out["loans_without_portfolio"] = n(
        "SELECT COUNT(*) AS n FROM product_loans l WHERE NOT EXISTS (SELECT 1 FROM product_portfolios p WHERE "
        "p.tenant_id=l.tenant_id AND p.portfolio_id=l.portfolio_id)")
    out["ledger_without_loan"] = n(
        "SELECT COUNT(*) AS n FROM product_ledger e WHERE NOT EXISTS (SELECT 1 FROM product_loans l WHERE "
        "l.tenant_id=e.tenant_id AND l.loan_id=e.loan_id)")
    out["jobs_without_loan"] = n(
        "SELECT COUNT(*) AS n FROM product_jobs j WHERE j.loan_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM "
        "product_loans l WHERE l.tenant_id=j.tenant_id AND l.loan_id=j.loan_id)")
    out["recommendations_without_loan"] = n(
        "SELECT COUNT(*) AS n FROM product_recommendations r WHERE NOT EXISTS (SELECT 1 FROM product_loans l "
        "WHERE l.tenant_id=r.tenant_id AND l.loan_id=r.loan_id)")
    out["active_loans_without_disbursement"] = n(
        "SELECT COUNT(*) AS n FROM product_loans l WHERE l.state IN ('active','in_recovery','settling') AND NOT "
        "EXISTS (SELECT 1 FROM product_ledger e WHERE e.tenant_id=l.tenant_id AND e.loan_id=l.loan_id AND "
        "e.kind='disbursement')")
    # Intelligence event streams: every hash chain intact.
    bad = []
    streams = conn.fetchall("SELECT DISTINCT tenant_id, stream FROM intel_events")
    for s in streams:
        rows = conn.fetchall("SELECT seq, body, prev_hash, hash FROM intel_events WHERE tenant_id=%s AND stream=%s "
                             "ORDER BY seq", (s["tenant_id"], s["stream"]))
        prev = ""
        for i, r in enumerate(rows, start=1):
            body = json.loads(r["body"]) if isinstance(r["body"], str) else r["body"]
            if int(r["seq"]) != i or r["prev_hash"] != prev or r["hash"] != chain_hash(prev, body):
                bad.append(f"{s['tenant_id']}/{s['stream']}@{r['seq']}")
                break
            prev = r["hash"]
    out["intelligence_streams"] = len(streams)
    out["intelligence_chains_broken"] = bad
    out["passed"] = all(v == 0 for k, v in out.items() if isinstance(v, int) and k != "intelligence_streams") \
        and not bad
    return out


def row_hashes(conn: Any, dialect: str, table: str, cutoff: str | None) -> tuple[set[str], int, str | None]:
    """One fingerprint per row (on Postgres computed in the database: md5 of the row as JSON), so a
    table of millions of rows costs a set of short strings, not the rows themselves."""
    cols = columns(conn, dialect, table)
    tcol = next((c for c in TIME_COLUMNS if c in cols), None)
    where = f" WHERE CAST(x.{tcol} AS TEXT) <= %s" if cutoff and tcol else ""
    args = (cutoff,) if where else ()
    if dialect == "postgres":
        rows = conn.fetchall(f"SELECT md5(CAST(row_to_json(x) AS TEXT)) AS h FROM {table} x{where}", args)  # nosec B608 - catalogue names
        hs = [str(r["h"]) for r in rows]
    else:
        canon, tcol = rows_of(conn, dialect, table, cutoff)
        hs = [hashlib.sha256(c.encode()).hexdigest() for c in canon]
    return set(hs), len(hs), tcol


def verify(live: Any, clone: Any) -> dict[str, Any]:
    """Every live row written at or before the backup point must be present, identical, in
    the restored clone (rows written later legitimately differ); the clone's financial
    records must be consistent and its audit and intelligence chains intact. Compared table by
    table on row fingerprints, so memory stays small as the database grows."""
    from app.platform.audit import verify_chain
    report: dict[str, Any] = {"tables": {}}
    with clone.transaction("*") as c:
        cut = c.fetchone("SELECT MAX(created_at) AS m FROM audit_log")
        cutoff = str(cut["m"]) if cut and cut["m"] is not None else None
        clone_tables = tables(c, clone.dialect)
        report["clone_integrity"] = integrity(c)
        tenants = [r["tenant_id"] for r in c.fetchall("SELECT DISTINCT tenant_id FROM audit_log")]
        report["clone_audit_chains_valid"] = {t: verify_chain(t)["valid"] for t in tenants}
    with live.transaction("*") as lc:
        live_tables = tables(lc, live.dialect)
    # one table at a time, each side in its own transaction (two open at once would share a connection)
    for t in sorted(set(clone_tables) | set(live_tables)):
        e = report["tables"].setdefault(t, {})
        if t not in clone_tables or t not in live_tables:
            continue
        with clone.transaction("*") as c:
            cset, cn, _ = row_hashes(c, clone.dialect, t, None)
        with live.transaction("*") as lc:
            lset, ln, tcol = row_hashes(lc, live.dialect, t, cutoff)
        e.update({"clone_rows": cn, "live_rows_at_backup_point": ln, "time_column": tcol,
                  "missing_or_different_in_clone": len(lset - cset)})
        del cset, lset
    missing = [t for t, v in report["tables"].items() if "clone_rows" not in v or "live_rows_at_backup_point" not in v]
    differ = [t for t, v in report["tables"].items() if v.get("missing_or_different_in_clone")]
    untimed = [t for t, v in report["tables"].items() if v.get("time_column") is None and "clone_rows" in v]
    report.update({"backup_point": cutoff, "tables_compared": len(report["tables"]), "tables_missing": missing,
                   "tables_differing_at_backup_point": differ,
                   "tables_without_write_time": untimed,
                   "note": ("tables without a write time are compared in full: a change made after the backup "
                            "point shows as a difference there"),
                   "passed": (not missing and not differ and report["clone_integrity"]["passed"]
                              and all(report["clone_audit_chains_valid"].values()))})
    return report
