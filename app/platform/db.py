"""Database access with request-scoped transactions.

Postgres (psycopg 3) is used in every cloud environment. SQLite is supported
for local development and the unit tests, using the same SQL with ``%s``
placeholders translated. A request or job opens one transaction with
``Database.transaction()``; every repository call inside it uses that
connection, so account state, monitoring events, webhook outbox rows, audit
records and the idempotency record commit or roll back together.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger("cri.db")

_current: contextvars.ContextVar[Connection | None] = contextvars.ContextVar(
    "cri_db_connection", default=None
)


class Connection:
    def __init__(self, raw: Any, dialect: str) -> None:
        self.raw = raw
        self.dialect = dialect
        self.after: list[Callable[[], None]] = []

    def after_commit(self, f: Callable[[], None]) -> None:
        """Runs once this transaction is saved, outside it, and never if it is undone: for what can't be taken back
        (a signed transaction sent to a network). Its own errors are logged, since the record already stands."""
        self.after.append(f)

    def _sql(self, sql: str) -> str:
        if self.dialect == "sqlite":
            sql = sql.replace("%s", "?")
            sql = re.sub(r"\s+FOR UPDATE\b", "", sql)
        return sql

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        cur = self.raw.cursor()
        cur.execute(self._sql(sql), tuple(params))
        return cur

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        cur = self.execute(sql, params)
        row = cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row, strict=True))

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cur = self.execute(sql, params)
        cols = [d[0] for d in cur.description] if cur.description else []
        return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

    def set_tenant(self, tenant_id: str | None) -> None:
        """Bind the tenant for Postgres row-level security for this transaction."""
        if self.dialect == "postgres":
            self.execute("SELECT set_config('cri.tenant_id', %s, true)", (tenant_id or "",))

    def advisory_lock(self, key: str) -> None:
        if self.dialect == "postgres":
            self.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    def try_advisory_lock(self, key: str) -> bool:
        """Take the transaction-scoped lock if it is free; never wait."""
        if self.dialect != "postgres":
            return True
        r = self.fetchone("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS ok", (key,))
        return bool(r and r["ok"])


def run_all(after: list[Any]) -> None:
    for f in after:
        try:
            f()
        except Exception:
            logger.warning("work after a commit failed", exc_info=True)


class Database:
    def __init__(self, url: str) -> None:
        self.url = url
        if url.startswith("sqlite:"):
            self.dialect = "sqlite"
            self.pool_size = 64
            path = url.split("sqlite:///", 1)[-1] or ":memory:"
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._sqlite_path = path
            self._sqlite_lock = threading.RLock()
            self._sqlite_conn = sqlite3.connect(
                path, check_same_thread=False, isolation_level=None
            )
            self._sqlite_conn.execute("PRAGMA foreign_keys=ON")
            self._pool = None
        elif url.startswith(("postgres://", "postgresql://")):
            self.dialect = "postgres"
            from psycopg_pool import ConnectionPool

            # Pool size by service (9 Dec 2026): the API serves 8 requests at once per instance and
            # also runs short background work, so 8 connections could run out under bursts
            # (PoolTimeout after 30 s, seen twice in the SRC-1 workload); the worker serves 4.
            # Job-runner executions (role "job") run one computation at a time and may run several
            # at once, so each keeps at most 3 (10 Dec 2026: 12 per API instance with 8 per job
            # execution exhausted the small staging database's ~50 connections and the job runner
            # crashed). Staging: 3 API x 10 + 2 workers x 6 = 42, leaving room for job executions.
            # Override with CRI_DB_POOL_MAX.
            role = os.environ.get("CRI_SERVICE_ROLE", "")
            size = int(os.environ.get("CRI_DB_POOL_MAX") or {"api": 10, "worker": 6, "job": 3}.get(role, 8))
            self.pool_size = size
            self._pool = ConnectionPool(
                url, min_size=1, max_size=size, kwargs={"autocommit": False}, open=True
            )
        else:
            raise ValueError("CRI_DATABASE_URL must be a sqlite:/// or postgresql:// URL")

    @contextlib.contextmanager
    def transaction(self, tenant_id: str | None = None, later: list[Any] | None = None) -> Iterator[Connection]:
        """``later``: the caller runs what waits for the commit itself (``run_all``), off the event loop."""
        existing = _current.get()
        if existing is not None:
            # Nested use joins the outer transaction.
            yield existing
            return
        if self.dialect == "sqlite":
            with self._sqlite_lock:
                conn = Connection(self._sqlite_conn, "sqlite")
                self._sqlite_conn.execute("BEGIN IMMEDIATE")
                token = _current.set(conn)
                try:
                    yield conn
                    self._sqlite_conn.execute("COMMIT")
                except BaseException:
                    self._sqlite_conn.execute("ROLLBACK")
                    raise
                finally:
                    _current.reset(token)
            if later is None:
                run_all(conn.after)
            else:
                later.extend(conn.after)
            return
        assert self._pool is not None
        with self._pool.connection() as raw:
            conn = Connection(raw, "postgres")
            token = _current.set(conn)
            try:
                conn.set_tenant(tenant_id)
                yield conn
                raw.commit()
            except BaseException:
                raw.rollback()
                raise
            finally:
                _current.reset(token)
        if later is None:
            run_all(conn.after)
        else:
            later.extend(conn.after)

    @contextlib.contextmanager
    def snapshot(self, tenant_id: str | None = None) -> Iterator[Connection]:
        """A read-only transaction in which every statement sees the same committed state (Postgres
        REPEATABLE READ; SQLite's write lock gives the same). For restore drills: the database as it
        was at one instant, however long the reads take."""
        if self.dialect == "sqlite":
            with self.transaction(tenant_id) as conn:
                yield conn
            return
        assert self._pool is not None
        with self._pool.connection() as raw:
            raw.rollback()
            raw.autocommit = True
            try:
                raw.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
                conn = Connection(raw, "postgres")
                token = _current.set(conn)
                try:
                    conn.set_tenant(tenant_id)
                    yield conn
                finally:
                    _current.reset(token)
                    raw.execute("ROLLBACK")
            finally:
                raw.autocommit = False

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
        else:
            self._sqlite_conn.close()


def current_connection() -> Connection:
    conn = _current.get()
    if conn is None:
        raise RuntimeError("no active database transaction; wrap the call in Database.transaction()")
    return conn


def has_transaction() -> bool:
    return _current.get() is not None
