"""Operational commands run as Cloud Run Jobs.

  python -m app.platform.cli migrate      apply schema migrations
  python -m app.platform.cli bootstrap    ensure the Tiva admin tenant and the keys held in Secret Manager
  python -m app.platform.cli ingest       one market-data ingestion pass (also exposed on the worker)
"""

from __future__ import annotations

import json
import os
import sys

from app.platform import keys as keymod
from app.platform.db import Database
from app.platform.schema import migrate
from app.platform.settings import load_settings


def _ensure_key(conn, tenant_id: str, name: str, kind: str, role: str, raw: str, pepper: str, label: str) -> str:
    if not conn.fetchone("SELECT tenant_id FROM tenants WHERE tenant_id=%s", (tenant_id,)):
        keymod.create_tenant(conn, tenant_id, name, kind)
    digest = keymod.hash_key(raw, pepper)
    row = conn.fetchone("SELECT key_id FROM api_keys WHERE key_hash=%s", (digest,))
    if row:
        return "exists"
    import uuid
    from datetime import UTC, datetime

    conn.execute(
        "INSERT INTO api_keys (key_id, tenant_id, key_hash, role, label, created_at) VALUES (%s,%s,%s,%s,%s,%s)",
        ("key_" + uuid.uuid4().hex[:16], tenant_id, digest, role, label, datetime.now(UTC).isoformat()))
    return "created"


def bootstrap(db: Database) -> dict[str, str]:
    s = load_settings()
    out = {}
    admin = os.environ.get("CRI_BOOTSTRAP_ADMIN_KEY", "")
    sandbox = os.environ.get("CRI_BOOTSTRAP_SANDBOX_KEY", "")
    with db.transaction("*") as conn:
        if admin:
            if not admin.startswith(keymod.KEY_PREFIX):
                raise SystemExit("bootstrap admin key must start with cri_")
            out["admin"] = _ensure_key(conn, "tiva", "Tiva Finance (operator)", "internal", "admin", admin,
                                       s.api_key_pepper, "bootstrap-admin")
        if sandbox:
            out["sandbox"] = _ensure_key(conn, "tiva-sandbox", "Tiva staging sandbox", "sandbox", "client", sandbox,
                                         s.api_key_pepper, "bootstrap-sandbox")
    return out


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    s = load_settings()
    db = Database(s.database_url)
    try:
        if cmd == "migrate":
            print(json.dumps({"applied": migrate(db)}))
        elif cmd == "bootstrap":
            migrate(db)
            print(json.dumps(bootstrap(db)))
        elif cmd == "backtest":
            from app.platform import backtest
            from app.platform.app import Platform

            platform = Platform(s, db)
            print(json.dumps(backtest.run(db, platform.services, argv[2]), default=str)[:4000])
        elif cmd == "product-job":
            from app.product import service as PS

            with db.transaction("*") as conn:
                row = conn.fetchone("SELECT p.tenant_id, p.job_id, t.kind AS tenant_kind FROM product_jobs p JOIN "
                                    "tenants t ON t.tenant_id=p.tenant_id WHERE p.tenant_id=%s AND p.job_id=%s",
                                    (argv[2], argv[3]))
            if row is None:
                print(json.dumps({"error": "job not found"}))
                return 1
            print(json.dumps(PS.run_job(db, row["tenant_id"], row["job_id"], PS.principal_for_job(row)),
                             default=str)[:4000])
        elif cmd == "product-pass":
            # Recurring advisory monitoring of product loans, then any queued product jobs
            # (recovery plans raised by the pass, evaluations not started on request).
            from app.platform.app import Platform
            from app.product import routes as PR

            platform = Platform(s, db)
            # Queued jobs first (a tenant is waiting on them), then the monitoring pass, then
            # any recovery-plan jobs that the pass raised.
            out = {"jobs": PR.run_pending(platform, budget_seconds=1500.0),
                   "monitoring": PR.monitor_all_tenants(platform, budget_seconds=900.0),
                   "jobs_after_monitoring": PR.run_pending(platform, budget_seconds=900.0)}
            print(json.dumps(out, default=str)[:8000])
        elif cmd == "backtest-pending":
            from app.platform import backtest
            from app.platform.app import Platform

            platform = Platform(s, db)
            with db.transaction("*") as conn:
                queued = [r["run_id"] for r in conn.fetchall(
                    "SELECT run_id FROM backtest_runs WHERE status='queued' ORDER BY created_at")]
            done = {}
            for run_id in queued:
                try:
                    done[run_id] = backtest.run(db, platform.services, run_id)["models"]
                except Exception as exc:  # noqa: BLE001 - recorded as failed in the run row
                    done[run_id] = {"error": str(exc)[:300]}
            print(json.dumps(done, default=str)[:6000])
        elif cmd == "lifecycle-all":
            # Queue and run a lifecycle validation for every active account.
            import uuid as _uuid
            from datetime import UTC, datetime

            from app.candidate.config import VERSION as CANDIDATE_VERSION
            from app.platform import backtest
            from app.platform.app import Platform

            platform = Platform(s, db)
            every = int(argv[2]) if len(argv) > 2 else 10
            with db.transaction("*") as conn:
                accounts = conn.fetchall("SELECT tenant_id, account_ref FROM monitored_accounts "
                                         "WHERE monitoring_status='active' ORDER BY tenant_id, account_ref")
                ids = []
                for a in accounts:
                    rid = "btr_" + _uuid.uuid4().hex[:16]
                    conn.execute(
                        "INSERT INTO backtest_runs (run_id, tenant_id, account_ref, requested_by, models, params, "
                        "status, created_at) VALUES (%s,%s,%s,'cli:lifecycle-all',%s,%s,'queued',%s)",
                        (rid, a["tenant_id"], a["account_ref"], json.dumps(["candidate"]),
                         json.dumps({"kind": "lifecycle", "term_sessions": 63, "every": every,
                                     "cure_probability": 0.5, "engine_version": CANDIDATE_VERSION}),
                         datetime.now(UTC).isoformat()))
                    ids.append(rid)
            done = {}
            for rid in ids:
                try:
                    done[rid] = backtest.run(db, platform.services, rid)["variants"]
                except Exception as exc:  # noqa: BLE001 - recorded as failed in the run row
                    done[rid] = {"error": str(exc)[:300]}
            print(json.dumps(done, default=str)[:8000])
        elif cmd == "apply-exclusions":
            # Record defective or superseded runs (governance file in the repo)
            # so summaries omit them; the runs themselves are never deleted.
            from datetime import UTC, datetime
            from pathlib import Path

            spec = json.loads((Path(__file__).resolve().parent / "governance" / "excluded_runs.json").read_text())
            now = datetime.now(UTC).isoformat()
            added = []
            with db.transaction("*") as conn:
                for e in spec["entries"]:
                    if e.get("run_id"):
                        ids = [e["run_id"]]
                    else:
                        sel = e["selector"]
                        if sel.get("requested_by", "*") == "*":
                            rows = conn.fetchall("SELECT run_id, params, created_at, summary FROM backtest_runs")
                        else:
                            rows = conn.fetchall("SELECT run_id, params, created_at, summary FROM backtest_runs "
                                                 "WHERE requested_by=%s", (sel["requested_by"],))
                        ids = []
                        for r in rows:
                            if "window_end_after" in sel:
                                # Runs whose data window reached into the locked period.
                                try:
                                    win = (json.loads(r["summary"] or "{}") or {}).get("window") or []
                                except (TypeError, ValueError):
                                    win = []
                                if not win or str(win[-1])[:10] <= sel["window_end_after"]:
                                    continue
                                ids.append(r["run_id"])
                                continue
                            ver = json.loads(r["params"] or "{}").get("engine_version")
                            if "created_before" in sel and str(r["created_at"]) >= sel["created_before"]:
                                continue
                            if "engine_version_not" in sel and ver == sel["engine_version_not"]:
                                continue
                            ids.append(r["run_id"])
                    for rid in ids:
                        if conn.fetchone("SELECT 1 AS x FROM excluded_runs WHERE run_id=%s AND model_id=%s",
                                         (rid, e["model_id"])):
                            continue
                        conn.execute("INSERT INTO excluded_runs (run_id, kind, model_id, reason, recorded_at, source) "
                                     "VALUES (%s,%s,%s,%s,%s,%s)",
                                     (rid, e["kind"], e["model_id"], e["reason"], now,
                                      "app/platform/governance/excluded_runs.json"))
                        added.append(rid)
            print(json.dumps({"excluded": added}))
        elif cmd == "dr-snapshot":
            # Fingerprint every table at one instant and record it; the drill then restores a clone
            # to that instant and runs dr-verify <clone address> <snapshot id>.
            import uuid as _uuid
            from datetime import UTC, datetime

            from app.platform import dr

            snap = dr.snapshot(db)
            sid = "drs_" + _uuid.uuid4().hex[:16]
            with db.transaction("*") as conn:
                conn.execute(
                    "INSERT INTO operational_drills (drill_id, kind, environment, recorded_at, source, passed, result) "
                    "VALUES (%s,'dr_snapshot',%s,%s,'cri-migrate dr-snapshot',NULL,%s)",
                    (sid, s.environment, datetime.now(UTC).isoformat(), json.dumps(snap)))
            print("DR_SNAPSHOT " + json.dumps({"snapshot_id": sid, "at": snap["at"], "tables": len(snap["tables"])}))
        elif cmd == "dr-verify":
            # Compare the live database with a restored clone reached at argv[2] (F52: every
            # table, successor and intelligence records included, plus integrity checks).
            import re as _re
            import uuid as _uuid
            from datetime import UTC, datetime

            from app.platform import dr

            clone_url = _re.sub(r"@[^:/]+:", f"@{argv[2]}:", s.database_url, count=1)
            clone = Database(clone_url)
            if len(argv) > 3:
                # argv[3]: the snapshot recorded by dr-snapshot; the clone was restored to its instant.
                with db.transaction("*") as conn:
                    row = conn.fetchone("SELECT result FROM operational_drills WHERE drill_id=%s AND kind='dr_snapshot'",
                                        (argv[3],))
                if row is None:
                    print(json.dumps({"error": f"no snapshot {argv[3]}"}))
                    return 1
                report = dr.verify_snapshot(json.loads(row["result"]), clone)
                report["snapshot_id"] = argv[3]
            else:
                report = dr.verify(db, clone)
            clone.close()
            with db.transaction("*") as conn:
                conn.execute(
                    "INSERT INTO operational_drills (drill_id, kind, environment, recorded_at, source, passed, result) "
                    "VALUES (%s,'disaster_recovery',%s,%s,'cri-migrate dr-verify',%s,%s)",
                    ("drl_" + _uuid.uuid4().hex[:16], s.environment, datetime.now(UTC).isoformat(),
                     1 if report["passed"] else 0, json.dumps(report, default=str)))
            print(json.dumps(report, default=str))
        elif cmd == "shadow":
            from app.platform import shadow
            from app.platform.app import Platform

            platform = Platform(s, db)
            print(json.dumps(shadow.run_all(db, platform.services), default=str)[:4000])
        elif cmd == "ingest":
            from fastapi.testclient import TestClient

            from app.platform.app import create_app

            os.environ["CRI_SERVICE_ROLE"] = "worker"
            client = TestClient(create_app(db=db))
            r = client.post("/internal/market-data/ingest")
            print(r.text)
            return 0 if r.status_code == 200 else 1
        else:
            print(__doc__)
            return 2
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
