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
    "UPDATE webhook_endpoints SET url='https://x'", "SELECT * FROM wallet_transactions", "UPDATE wallet_transactions SET status='failed'", "INSERT INTO wallet_accounts (tenant_id) VALUES ('x')",
    "UPDATE platform_controls SET value='1'", "SELECT * FROM console_sessions", "DELETE FROM audit_log", "UPDATE product_credits SET reason='x'", "DELETE FROM product_fx_rates", "UPDATE markets_lender_settings SET lender='x'",
    "UPDATE product_jobs SET result='{}'", "DELETE FROM product_jobs", "INSERT INTO product_jobs (tenant_id, job_id, kind, status, request, request_sha256, engine, created_by, created_at) VALUES ('x','y','markets_view','queued','{}','x','x','x','2099-01-01')", "INSERT INTO product_jobs (tenant_id, job_id, result) VALUES ('x','y','{}')", "UPDATE product_market_bars SET close=1",
    "INSERT INTO product_data_sources (tenant_id) VALUES ('x')", "INSERT INTO product_client_bars (tenant_id) VALUES ('x')"])
def test_the_watch_login_is_refused(watch: object, sql: str) -> None:
    import psycopg
    with pytest.raises(psycopg.errors.InsufficientPrivilege), watch.transaction("*") as conn:  # type: ignore[attr-defined]
        conn.execute(sql)


@pytest.mark.parametrize("sql", ["SELECT tenant_id, status FROM tenants", "SELECT endpoint_id, event_types FROM webhook_endpoints",
                                 "SELECT * FROM product_jobs", "SELECT * FROM product_loans", "DELETE FROM market_quotes WHERE stable_key='none'",
                                 "SELECT product_role FROM product_key_roles", "SELECT network, type, token, reference FROM wallet_transactions",
                                 "UPDATE wallet_prices SET price=1", "DELETE FROM wallet_price_history"])
def test_the_watch_login_does_its_own_work(watch: object, sql: str) -> None:
    with watch.transaction("*") as conn:  # type: ignore[attr-defined]
        conn.execute(sql)


def test_only_the_watch_login_says_what_coins_are_worth(watch: object) -> None:
    import psycopg

    from app.platform.db import Database
    app = os.environ.get("CRI_TEST_APP_DATABASE_URL")
    if not app:
        pytest.skip("needs the application's login")
    db = Database(app)
    with db.transaction("*") as conn:
        conn.execute("SELECT * FROM wallet_prices")
    for sql in ("UPDATE wallet_prices SET price=1", "DELETE FROM wallet_price_history"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction("*") as conn:
            conn.execute(sql)
    db.close()


def test_logins_lose_what_cloud_sql_gives_them(watch: object) -> None:
    """Cloud SQL puts every login in cloudsqlsuperuser. The migration takes it out again, or says that it couldn't."""
    import psycopg

    from app.platform.db import Database
    from app.platform.schema import plain_logins
    admin = os.environ.get("CRI_TEST_ADMIN_DATABASE_URL")
    if not admin:
        pytest.skip("needs a superuser")
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute("DROP ROLE IF EXISTS cloudsqlsuperuser")
        c.execute("CREATE ROLE cloudsqlsuperuser CREATEROLE")
        c.execute("GRANT cloudsqlsuperuser TO cri_watch")
        c.execute("ALTER ROLE cri_watch CREATEROLE")
    db = Database(str(OWNER))
    with db.transaction("*") as conn:
        left = plain_logins(conn)
        may = conn.fetchone("SELECT rolsuper AS s FROM pg_roles WHERE rolname=current_user")
        assert (left == []) if may and may["s"] else any("cri_watch" in x and "cloudsqlsuperuser" in x for x in left)      # or it is said
    db.close()
    db = Database(admin)
    with db.transaction("*") as conn:
        assert plain_logins(conn) == []
    db.close()
