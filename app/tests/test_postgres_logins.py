"""The price and keeper services' own login, on a real PostgreSQL (Platform CI): what it may and may not touch."""
from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

OWNER, WATCH = os.environ.get("CRI_TEST_DATABASE_URL"), os.environ.get("CRI_TEST_WATCH_DATABASE_URL")
pytestmark = pytest.mark.skipif(not (OWNER and WATCH), reason="needs PostgreSQL")


@pytest.fixture()
def watch() -> Iterator[object]:
    from app.platform.db import Database
    from app.platform.schema import migrate
    owner = Database(str(OWNER))
    migrate(owner)
    owner.close()
    db = Database(str(WATCH))
    yield db
    db.close()


@pytest.mark.parametrize("sql", [
    "SELECT * FROM api_keys", "INSERT INTO api_keys (key_id) VALUES ('x')", "UPDATE tenants SET kind='internal'",
    "INSERT INTO product_key_roles (tenant_id) VALUES ('x')", "SELECT signing_secret FROM webhook_endpoints",
    "UPDATE webhook_endpoints SET url='https://x'", "SELECT * FROM wallet_transactions", "INSERT INTO wallet_accounts (tenant_id) VALUES ('x')",
    "UPDATE platform_controls SET value='1'", "SELECT * FROM console_sessions", "DELETE FROM audit_log", "UPDATE markets_lender_settings SET lender='x'"])
def test_the_watch_login_is_refused(watch: object, sql: str) -> None:
    import psycopg
    with pytest.raises(psycopg.errors.InsufficientPrivilege), watch.transaction("*") as conn:  # type: ignore[attr-defined]
        conn.execute(sql)


@pytest.mark.parametrize("sql", ["SELECT tenant_id, status FROM tenants", "SELECT endpoint_id, event_types FROM webhook_endpoints",
                                 "SELECT * FROM product_jobs", "SELECT * FROM product_loans", "DELETE FROM market_quotes WHERE stable_key='none'",
                                 "SELECT product_role FROM product_key_roles"])
def test_the_watch_login_does_its_own_work(watch: object, sql: str) -> None:
    with watch.transaction("*") as conn:  # type: ignore[attr-defined]
        conn.execute(sql)
