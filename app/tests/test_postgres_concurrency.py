"""F48: financial invariants under concurrency on PostgreSQL (production-equivalent).

Skipped without CRI_TEST_DATABASE_URL; Platform CI runs it against PostgreSQL 16."""

from __future__ import annotations

import os
import threading
import unittest
from datetime import UTC, datetime, timedelta

from app.platform.context import Principal, reset_principal, set_principal
from app.platform.db import Database
from app.platform.keys import create_tenant
from app.platform.schema import migrate

_PG = os.environ.get("CRI_TEST_DATABASE_URL")


@unittest.skipUnless(_PG, "concurrency needs Postgres")
class PostgresConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        from app.tests.test_platform import _reset_postgres
        self.db = Database(_PG or "")
        _reset_postgres(self.db)
        migrate(self.db)
        with self.db.transaction("*") as conn:
            create_tenant(conn, "sbx", "Sandbox", "sandbox")

    def tearDown(self) -> None:
        self.db.close()

    def test_concurrent_reservations_never_double_pledge(self) -> None:
        from app.product import custody
        with self.db.transaction("sbx") as conn:
            custody.register(conn, "sbx", "SIM:b1", [{"symbol": "GTCO", "quantity": 1000.0}])
        results: list[str] = []
        barrier = threading.Barrier(8)

        def worker(i: int) -> None:
            barrier.wait()
            try:
                with self.db.transaction("sbx") as conn:
                    custody.reserve(conn, "sbx", "SIM:b1", [{"symbol": "GTCO", "quantity": 400.0}], f"loan-{i}")
                results.append("ok")
            except ValueError:
                results.append("refused")
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(results.count("ok"), 2)                 # 2 x 400 <= 1000 < 3 x 400
        with self.db.transaction("sbx") as conn:
            q = conn.fetchone("SELECT SUM(quantity) AS q FROM product_collateral_liens WHERE tenant_id='sbx' AND "
                              "status IN ('reserved','pledged')")
        self.assertLessEqual(float(q["q"]), 1000.0)

    def test_superseded_worker_cannot_publish(self) -> None:
        from app.product import service as S
        now = datetime.now(UTC)
        with self.db.transaction("sbx") as conn:
            conn.execute("INSERT INTO product_jobs (tenant_id, job_id, kind, loan_id, status, request, request_sha256, "
                         "engine, attempts, lease_until, created_by, created_at) VALUES ('sbx','job1','evaluation',"
                         "NULL,'running','{}','x','e',2,%s,'t',%s)",
                         ((now + timedelta(minutes=5)).isoformat(), now.isoformat()))
        outcomes: dict[int, str] = {}

        def publish(fence: int) -> None:
            # Each worker thread has its own context (principal and connection).
            token = set_principal(Principal("sbx", "system", "worker", "sandbox"))
            try:
                with self.db.transaction("sbx"):
                    outcomes[fence] = S.complete_job({"job_id": "job1", "kind": "evaluation", "request": {},
                                                      "loan_id": None}, {"ok": fence}, None, fence=fence)
            finally:
                reset_principal(token)
        ta, tb = threading.Thread(target=publish, args=(1,)), threading.Thread(target=publish, args=(2,))
        ta.start()
        tb.start()
        ta.join()
        tb.join()
        self.assertEqual(outcomes[1], "superseded_worker")
        self.assertEqual(outcomes[2], "succeeded")
        with self.db.transaction("sbx") as conn:
            r = conn.fetchone("SELECT status, result FROM product_jobs WHERE tenant_id='sbx' AND job_id='job1'")
        self.assertEqual(r["status"], "succeeded")
        import json
        self.assertEqual(json.loads(r["result"])["ok"], 2)
