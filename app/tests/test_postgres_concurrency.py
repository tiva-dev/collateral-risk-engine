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


@unittest.skipUnless(_PG, "concurrency needs Postgres")
class PostgresWorkflowConcurrencyTests(unittest.TestCase):
    """F48: duplicate external notifications, simultaneous portfolio changes, repeated
    execution of one authorised transaction and duplicate settlement."""

    def setUp(self) -> None:
        import tempfile
        from datetime import date
        from pathlib import Path

        import app.lab.data as labdata
        from app.platform.keys import issue_key
        from app.tests.test_intelligence import write_dataset
        from app.tests.test_platform import _reset_postgres
        self.tmp = tempfile.TemporaryDirectory()
        write_dataset(Path(self.tmp.name) / "NGX", market="NGX", n_sym=2, start=date(2024, 1, 2), seed=3)
        self._old = os.environ.get("CRI_LAB_DATASET_DIR")
        os.environ["CRI_LAB_DATASET_DIR"] = self.tmp.name
        labdata._CACHE.clear()
        self.db = Database(_PG or "")
        _reset_postgres(self.db)
        migrate(self.db)
        with self.db.transaction("*") as conn:
            create_tenant(conn, "sbx", "Sandbox", "sandbox")
            kid, _ = issue_key(conn, "sbx", "client", "op", "pepper", "test", person="person-op")
            iid, _ = issue_key(conn, "sbx", "client", "integ", "pepper", "test", person="person-integ")
            conn.execute("INSERT INTO product_key_roles (tenant_id, key_id, product_role, granted_by, granted_at) VALUES "
                         "('sbx',%s,'integration','t',%s)", (iid, datetime.now(UTC).isoformat()))
        self.op = Principal("sbx", "client", kid, "sandbox", person="person-op")
        self.integ = Principal("sbx", "client", iid, "sandbox", person="person-integ")

    def tearDown(self) -> None:
        import app.lab.data as labdata
        self.db.close()
        if self._old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = self._old
        labdata._CACHE.clear()
        self.tmp.cleanup()

    def _threads(self, fn, n: int = 2) -> list[object]:
        out: list[object] = [None] * n
        barrier = threading.Barrier(n)

        def run(i: int) -> None:
            barrier.wait()
            try:
                out[i] = fn(i)
            except Exception as exc:  # noqa: BLE001 - outcome recorded
                out[i] = exc
        ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        return out

    def _as(self, p: Principal, fn):
        token = set_principal(p)
        try:
            with self.db.transaction("sbx"):
                return fn()
        finally:
            reset_principal(token)

    def _seed_loan(self) -> str:
        import json

        from app.product import custody
        from app.product import service as S

        def go() -> str:
            conn = S.current_connection()
            as_of = S.clock("NGX")
            now = datetime.now(UTC).isoformat()
            conn.execute("INSERT INTO product_portfolios (tenant_id, portfolio_id, borrower_ref, market, holdings, cash, "
                         "status, version, created_by, created_at) VALUES ('sbx','pf1','b1','NGX',%s,0,"
                         "'active',1,'t',%s)", (json.dumps([{"symbol": "S0", "quantity": 1000.0}]), now))
            custody.register(conn, "sbx", "SIM:b1", [{"symbol": "S0", "quantity": 1000.0}])
            custody.reserve(conn, "sbx", "SIM:b1", [{"symbol": "S0", "quantity": 1000.0}], "L1")
            body = {"balance": {"principal": 100.0, "capitalised": 0.0, "accrued": 0.0, "accrued_to": as_of.isoformat()},
                    "policy": {"contract": {"tenor_days": 91, "annual_rate": 0.25}}}
            conn.execute("INSERT INTO product_loans (tenant_id, loan_id, portfolio_id, policy_id, policy_version, market, "
                         "state, principal, opened_on, body, version, created_by, created_at, updated_at) VALUES "
                         "('sbx','L1','pf1','p',1,'NGX','active',100,%s,%s,1,'t',%s,%s)",
                         (as_of.isoformat(), json.dumps(body), now, now))
            return as_of.isoformat()
        return self._as(self.op, go)

    def test_duplicate_external_event_is_applied_once(self) -> None:
        from app.product import custody
        from app.product import service as S
        self._as(self.op, lambda: custody.register(S.current_connection(), "sbx", "SIM:x", [{"symbol": "S1",
                                                                                              "quantity": 5.0}]))
        ev = {"event_id": "e1", "seq": 1, "type": "position_update",
              "data": {"custody_account": "SIM:x", "symbol": "S1", "quantity": 7.0}}
        out = self._threads(lambda i: self._as(self.integ, lambda: S.ingest_external_event("cust", ev)))
        self.assertTrue(all(isinstance(o, dict) for o in out), out)
        self.assertEqual(sorted(bool(o["duplicate"]) for o in out), [False, True])   # type: ignore[index]
        n = self._as(self.op, lambda: S.current_connection().fetchone(
            "SELECT COUNT(*) AS n FROM product_external_events WHERE tenant_id='sbx'"))
        self.assertEqual(int(n["n"]), 1)

    def test_simultaneous_portfolio_changes_keep_liens_consistent(self) -> None:
        from app.product import custody
        from app.product import service as S
        self._seed_loan()
        old = [{"symbol": "S0", "quantity": 1000.0}]

        def change(i: int) -> None:
            new = [{"symbol": "S0", "quantity": 600.0 + 100.0 * i}]
            self._as(self.op, lambda: custody.sync_after_change(S.current_connection(), "sbx", "SIM:b1", "L1", old,
                                                                 new, False))
        self._threads(change)
        q = self._as(self.op, lambda: S.current_connection().fetchone(
            "SELECT SUM(quantity) AS q FROM product_collateral_liens WHERE tenant_id='sbx' AND loan_id='L1' AND "
            "status IN ('reserved','pledged')"))
        self.assertIn(round(float(q["q"])), (600, 700))                  # one writer's state, never both

    def test_one_authorised_transaction_executes_once(self) -> None:
        from app.product import service as S
        as_of = self._seed_loan()

        def authorise() -> None:
            ln = S._loan("L1", lock=True)
            ln["body"]["transactions"] = {"tx1": {"tx_id": "tx1", "kind": "resizing", "params": {"limit": 150.0},
                                                  "status": "authorized", "as_of": as_of,
                                                  "state_fingerprint": S.state_fingerprint("L1")}}
            S._save(ln)
        self._as(self.op, authorise)
        out = self._threads(lambda i: self._as(self.op, lambda: S.execute_transaction(
            "L1", "tx1", "concurrent execution attempt")))
        ok = [o for o in out if isinstance(o, dict)]
        refused = [o for o in out if isinstance(o, S.Conflict)]
        self.assertEqual((len(ok), len(refused)), (1, 1), out)
        n = self._as(self.op, lambda: S.current_connection().fetchone(
            "SELECT COUNT(*) AS n FROM product_ledger WHERE tenant_id='sbx' AND loan_id='L1' AND "
            "kind='contract_amendment'"))
        self.assertEqual(int(n["n"]), 1)

    def test_due_sale_is_settled_once(self) -> None:
        from datetime import date

        from app.product import service as S
        as_of = self._seed_loan()

        def sale() -> None:
            d = date.fromisoformat(as_of)
            S._ledger("L1", "sale", 40.0, d, instrument="S0", quantity=10.0, price=4.0, settles_on=d, ref="t")
        self._as(self.op, sale)

        def settle(i: int) -> float:
            return self._as(self.op, lambda: S._execute_session(S._loan("L1"), date.fromisoformat(as_of), {})["settled"])
        out = self._threads(settle)
        self.assertEqual(sorted(float(o) for o in out), [0.0, 40.0], out)   # type: ignore[arg-type]
        n = self._as(self.op, lambda: S.current_connection().fetchone(
            "SELECT COUNT(*) AS n FROM product_ledger WHERE tenant_id='sbx' AND loan_id='L1' AND kind='settlement'"))
        self.assertEqual(int(n["n"]), 1)
