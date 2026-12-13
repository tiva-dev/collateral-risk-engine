"""F52: the restore drill covers every table (successor and intelligence included) and the
restored financial records' integrity."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from app.learning.store import Stream
from app.platform.db import Database
from app.platform.keys import create_tenant
from app.platform.schema import migrate


def test_restore_drill_covers_successor_and_intelligence_tables() -> None:
    tmp = Path(tempfile.mkdtemp())
    live = Database(f"sqlite:///{tmp / 'live.sqlite3'}")
    migrate(live)
    with live.transaction("*") as conn:
        create_tenant(conn, "sbx", "Sandbox", "sandbox")
    Stream(live, "sbx", "registry").append({"event": "test"})
    shutil.copy(tmp / "live.sqlite3", tmp / "clone.sqlite3")
    clone = Database(f"sqlite:///{tmp / 'clone.sqlite3'}")
    from app.platform import dr
    rep = dr.verify(live, clone)
    assert rep["passed"], rep
    names = set(rep["tables"])
    assert {"product_loans", "product_ledger", "product_jobs", "lending_policies", "intel_events",
            "console_sessions"} <= names
    # A restored clone that lost a successor record (present in live before the backup point) fails.
    with live.transaction("*") as conn:
        conn.execute("INSERT INTO product_portfolios (tenant_id, portfolio_id, borrower_ref, market, holdings, cash, "
                     "status, created_by, created_at) VALUES ('sbx','pf','b','NGX','[]',0,'active','t','1970-01-01')")
    rep2 = dr.verify(live, clone)
    assert not rep2["passed"] and "product_portfolios" in rep2["tables_differing_at_backup_point"]


def test_restore_drill_against_a_snapshot_ignores_later_writes_and_catches_lost_or_changed_rows() -> None:
    tmp = Path(tempfile.mkdtemp())
    live = Database(f"sqlite:///{tmp / 'live.sqlite3'}")
    migrate(live)
    with live.transaction("*") as conn:
        create_tenant(conn, "sbx", "Sandbox", "sandbox")
    Stream(live, "sbx", "registry").append({"event": "test"})
    from app.platform import dr
    snap = dr.snapshot(live)
    assert snap["at"].endswith("Z") and "product_loans" in snap["tables"]
    shutil.copy(tmp / "live.sqlite3", tmp / "clone.sqlite3")  # the clone restored to the snapshot's instant
    # Writes to the live database after the instant (new rows, updated rows) do not count against the clone.
    with live.transaction("*") as conn:
        conn.execute("INSERT INTO product_portfolios (tenant_id, portfolio_id, borrower_ref, market, holdings, cash, "
                     "status, created_by, created_at) VALUES ('sbx','pf','b','NGX','[]',0,'active','t','1970-01-01')")
        conn.execute("UPDATE tenants SET name='Renamed' WHERE tenant_id='sbx'")
    clone = Database(f"sqlite:///{tmp / 'clone.sqlite3'}")
    rep = dr.verify_snapshot(snap, clone)
    assert rep["passed"], rep
    assert rep["method"] == "snapshot" and rep["tables"]["tenants"]["identical"]
    # A clone that lost or changed a row present at the instant fails, naming the table.
    with clone.transaction("*") as conn:
        conn.execute("UPDATE tenants SET name='Changed' WHERE tenant_id='sbx'")
    rep2 = dr.verify_snapshot(snap, clone)
    assert not rep2["passed"] and rep2["tables_differing_at_backup_point"] == ["tenants"]
    # The fingerprint does not depend on row order.
    with clone.transaction("*") as conn:
        a = dr.fingerprint(conn, "sqlite", "audit_log")
    assert a == snap["tables"]["audit_log"]
