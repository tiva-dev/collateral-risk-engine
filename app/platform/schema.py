"""Versioned, forward-only schema migrations.

Each migration is applied once and recorded in ``schema_migrations``. Cloud
environments run migrations from the dedicated ``cri-migrate`` Cloud Run job
before a new revision receives traffic, as the database owner role; the
application connects as a non-owner role so Postgres row-level security
applies to it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.learning import store as _intel
from app.onchain import screening as _screening
from app.platform import console_auth as _console
from app.platform.db import Database
from app.product import billing as _billing
from app.product import credits as _credits
from app.product import datasources as _sources
from app.product import marketfeed as _feed
from app.product import store as _product
from app.wallets import schema as _wallets

_TYPES = {
    "postgres": {"TS": "TIMESTAMPTZ", "SERIAL_PK": "BIGSERIAL PRIMARY KEY", "BIGINT": "BIGINT"},
    "sqlite": {"TS": "TEXT", "SERIAL_PK": "INTEGER PRIMARY KEY AUTOINCREMENT", "BIGINT": "INTEGER"},
}

TENANT_TABLES = (
    "api_keys",
    "monitored_accounts",
    "account_instruments",
    "monitoring_events",
    "idempotency_keys",
    "lending_policies",
    "webhook_endpoints",
    "webhook_deliveries",
)

_M1 = """
CREATE TABLE IF NOT EXISTS tenants (
  tenant_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('client','sandbox','internal')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended')),
  created_at {TS} NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
  key_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  key_hash TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL CHECK (role IN ('client','readonly','admin')),
  label TEXT NOT NULL DEFAULT '',
  created_at {TS} NOT NULL,
  revoked_at {TS},
  last_used_at {TS}
);
CREATE TABLE IF NOT EXISTS monitored_accounts (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  account_ref TEXT NOT NULL,
  state TEXT NOT NULL,
  monitoring_status TEXT NOT NULL,
  margin_state TEXT,
  version {BIGINT} NOT NULL DEFAULT 1,
  created_at {TS} NOT NULL,
  updated_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, account_ref)
);
CREATE TABLE IF NOT EXISTS account_instruments (
  tenant_id TEXT NOT NULL,
  account_ref TEXT NOT NULL,
  instrument_key TEXT NOT NULL,
  PRIMARY KEY (tenant_id, account_ref, instrument_key),
  FOREIGN KEY (tenant_id, account_ref) REFERENCES monitored_accounts(tenant_id, account_ref) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS account_instruments_key ON account_instruments(instrument_key);
CREATE TABLE IF NOT EXISTS monitoring_events (
  event_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  account_ref TEXT,
  event_type TEXT NOT NULL,
  severity TEXT NOT NULL,
  dedupe_key TEXT,
  audit_id TEXT,
  created_at {TS} NOT NULL,
  body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS monitoring_events_tenant_time ON monitoring_events(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS monitoring_events_dedupe ON monitoring_events(tenant_id, dedupe_key);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  idem_key TEXT NOT NULL,
  method TEXT NOT NULL,
  path TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('in_progress','completed')),
  response_status INTEGER,
  response_body TEXT,
  response_content_type TEXT,
  created_at {TS} NOT NULL,
  completed_at {TS},
  PRIMARY KEY (tenant_id, idem_key)
);
CREATE TABLE IF NOT EXISTS audit_log (
  seq {SERIAL_PK},
  audit_id TEXT NOT NULL UNIQUE,
  tenant_id TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  created_at {TS} NOT NULL,
  payload TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  record_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_log_tenant ON audit_log(tenant_id, seq);
CREATE TABLE IF NOT EXISTS platform_controls (
  control_key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  reason TEXT NOT NULL,
  updated_by TEXT NOT NULL,
  updated_at {TS} NOT NULL
);
CREATE TABLE IF NOT EXISTS model_versions (
  component TEXT NOT NULL,
  version TEXT NOT NULL,
  git_sha TEXT NOT NULL,
  first_seen_at {TS} NOT NULL,
  PRIMARY KEY (component, version, git_sha)
);
CREATE TABLE IF NOT EXISTS lending_policies (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  policy_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  body TEXT NOT NULL,
  body_sha256 TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('draft','approved','retired')),
  created_by TEXT NOT NULL,
  created_at {TS} NOT NULL,
  approved_by TEXT,
  approved_at {TS},
  PRIMARY KEY (tenant_id, policy_id, version)
);
CREATE TABLE IF NOT EXISTS webhook_endpoints (
  endpoint_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  url TEXT NOT NULL,
  signing_secret TEXT NOT NULL,
  event_types TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at {TS} NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_deliveries (
  delivery_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  endpoint_id TEXT NOT NULL REFERENCES webhook_endpoints(endpoint_id),
  event_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending','delivered','dead')),
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at {TS} NOT NULL,
  last_error TEXT,
  last_status_code INTEGER,
  created_at {TS} NOT NULL,
  delivered_at {TS},
  UNIQUE (endpoint_id, event_id)
);
CREATE INDEX IF NOT EXISTS webhook_deliveries_due ON webhook_deliveries(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS market_quotes (
  quote_key TEXT PRIMARY KEY,
  stable_key TEXT NOT NULL,
  quote TEXT NOT NULL,
  observed_at {TS} NOT NULL,
  source TEXT NOT NULL,
  ingested_at {TS} NOT NULL
);
CREATE TABLE IF NOT EXISTS market_quote_history (
  id {SERIAL_PK},
  stable_key TEXT NOT NULL,
  price DOUBLE PRECISION NOT NULL,
  observed_at {TS} NOT NULL,
  source TEXT NOT NULL,
  ingested_at {TS} NOT NULL
);
CREATE TABLE IF NOT EXISTS fx_rates (
  pair TEXT PRIMARY KEY,
  rate TEXT NOT NULL,
  observed_at {TS} NOT NULL,
  ingested_at {TS} NOT NULL
);
CREATE TABLE IF NOT EXISTS ingestion_runs (
  run_id TEXT PRIMARY KEY,
  started_at {TS} NOT NULL,
  finished_at {TS},
  instruments INTEGER NOT NULL DEFAULT 0,
  quotes_written INTEGER NOT NULL DEFAULT 0,
  errors TEXT NOT NULL DEFAULT '[]'
);
"""

# Postgres-only hardening: append-only audit log and row-level security.
_M2_POSTGRES = """
CREATE OR REPLACE FUNCTION cri_forbid_mutation() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION cri_forbid_mutation();
"""


def _rls_statements() -> str:
    out = []
    for table in TENANT_TABLES:
        out.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        out.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table};")
        # '*' is set only by internal worker paths and migrations, never by
        # tenant-authenticated requests.
        out.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true));"
        )
    return "\n".join(out)


def _shadow_rls() -> str:
    return (
        "ALTER TABLE backtest_runs ENABLE ROW LEVEL SECURITY;\n"
        "DROP POLICY IF EXISTS tenant_isolation ON backtest_runs;\n"
        "CREATE POLICY tenant_isolation ON backtest_runs USING ("
        "current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true)) "
        "WITH CHECK (current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true));\n"
        "ALTER TABLE shadow_evaluations ENABLE ROW LEVEL SECURITY;\n"
        "DROP POLICY IF EXISTS tenant_isolation ON shadow_evaluations;\n"
        "CREATE POLICY tenant_isolation ON shadow_evaluations USING ("
        "current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true)) "
        "WITH CHECK (current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true));\n"
    )


# F49: two alternating application logins (cri_app, cri_app_b) hold identical privileges,
# so the application credential can be rotated without downtime (docs/operations/
# DB_CREDENTIAL_ROTATION.md): the inactive login is rotated, then made active.
APP_ROLES = ("cri_app", "cri_app_b")


def _grants() -> str:
    out = []
    template = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '@ROLE@') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO @ROLE@;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO @ROLE@;
    REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM @ROLE@;
    REVOKE UPDATE, DELETE, TRUNCATE ON market_quote_history FROM @ROLE@;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO @ROLE@;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO @ROLE@;
  END IF;
END $$;
"""
    for role in APP_ROLES:
        out.append(template.replace("@ROLE@", role))
    return "".join(out)


_M4 = """
CREATE TABLE IF NOT EXISTS sandbox_webhook_receipts (
  receipt_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  delivery_id TEXT NOT NULL,
  signature_valid INTEGER NOT NULL,
  received_at {TS} NOT NULL,
  event_type TEXT
);
"""

_M5 = """
CREATE TABLE IF NOT EXISTS market_bars (
  stable_key TEXT NOT NULL,
  bar_date TEXT NOT NULL,
  open DOUBLE PRECISION,
  high DOUBLE PRECISION,
  low DOUBLE PRECISION,
  close DOUBLE PRECISION NOT NULL,
  volume DOUBLE PRECISION,
  range_reported INTEGER NOT NULL DEFAULT 0,
  volume_reported INTEGER NOT NULL DEFAULT 0,
  provider TEXT NOT NULL,
  ingested_at {TS} NOT NULL,
  PRIMARY KEY (stable_key, bar_date)
);
CREATE TABLE IF NOT EXISTS shadow_runs (
  run_id TEXT PRIMARY KEY,
  started_at {TS} NOT NULL,
  finished_at {TS},
  accounts INTEGER NOT NULL DEFAULT 0,
  evaluations INTEGER NOT NULL DEFAULT 0,
  errors TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS shadow_evaluations (
  evaluation_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  account_ref TEXT NOT NULL,
  model_id TEXT NOT NULL,
  model_version TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('baseline','candidate')),
  evaluated_at {TS} NOT NULL,
  collateral_value DOUBLE PRECISION,
  loan_balance DOUBLE PRECISION,
  approved_credit DOUBLE PRECISION,
  available_credit DOUBLE PRECISION,
  capacity_ltv DOUBLE PRECISION,
  risk_state TEXT,
  margin_call INTEGER NOT NULL DEFAULT 0,
  estimated_recovery DOUBLE PRECISION,
  liquidation TEXT NOT NULL DEFAULT '[]',
  explanation TEXT NOT NULL DEFAULT '{{}}',
  error TEXT
);
CREATE INDEX IF NOT EXISTS shadow_eval_account ON shadow_evaluations(tenant_id, account_ref, evaluated_at);
CREATE INDEX IF NOT EXISTS shadow_eval_model ON shadow_evaluations(tenant_id, model_id, evaluated_at);
CREATE TABLE IF NOT EXISTS backtest_runs (
  run_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  account_ref TEXT NOT NULL,
  requested_by TEXT NOT NULL,
  models TEXT NOT NULL,
  params TEXT NOT NULL DEFAULT '{{}}',
  status TEXT NOT NULL CHECK (status IN ('queued','running','succeeded','failed')),
  created_at {TS} NOT NULL,
  started_at {TS},
  finished_at {TS},
  execution TEXT,
  summary TEXT,
  series TEXT,
  error TEXT
);
"""

_M6 = """
CREATE TABLE IF NOT EXISTS operational_drills (
  drill_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  environment TEXT NOT NULL,
  recorded_at {TS} NOT NULL,
  source TEXT NOT NULL,
  passed INTEGER,
  result TEXT NOT NULL
);
"""

_M7 = """
CREATE TABLE IF NOT EXISTS excluded_runs (
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('shadow','backtest')),
  model_id TEXT NOT NULL,
  reason TEXT NOT NULL,
  recorded_at {TS} NOT NULL,
  source TEXT NOT NULL,
  PRIMARY KEY (run_id, model_id)
);
"""

# Approved LTV (approved credit / collateral value) and uncapped risk-capacity LTV
# reported separately for every model. capacity_ltv is retained as the legacy
# column (its meaning differed between models) and is no longer summarised.
_M8_POSTGRES = """
ALTER TABLE shadow_evaluations ADD COLUMN IF NOT EXISTS approved_ltv DOUBLE PRECISION;
ALTER TABLE shadow_evaluations ADD COLUMN IF NOT EXISTS uncapped_capacity_ltv DOUBLE PRECISION;
"""
_M8_SQLITE = """
ALTER TABLE shadow_evaluations ADD COLUMN approved_ltv DOUBLE PRECISION;
ALTER TABLE shadow_evaluations ADD COLUMN uncapped_capacity_ltv DOUBLE PRECISION;
"""

# Answers to /admin requests were stored whole for replays, new keys and signing secrets included.
M27 = """
UPDATE idempotency_keys SET response_body='{{"detail": "this answer held a secret and was not kept"}}'
  WHERE replace(replace(response_body, '"api_key"', ''), '"signing_secret"', '') <> response_body;
CREATE INDEX IF NOT EXISTS idempotency_keys_created ON idempotency_keys(created_at);
"""

MIGRATIONS: list[tuple[int, str, dict[str, str]]] = [
    (1, "initial platform schema", {"postgres": _M1, "sqlite": _M1}),
    (2, "append-only audit and row-level security", {"postgres": _M2_POSTGRES + _rls_statements(), "sqlite": ""}),
    (3, "application role grants", {"postgres": _grants(), "sqlite": ""}),
    (4, "sandbox webhook receiver", {"postgres": _M4 + _grants(), "sqlite": _M4}),
    (5, "market bars and shadow model evaluations", {"postgres": _M5 + _shadow_rls() + _grants(), "sqlite": _M5}),
    (6, "operational drill records", {"postgres": _M6 + _grants(), "sqlite": _M6}),
    (7, "defective or superseded model runs excluded from summaries", {"postgres": _M7 + _grants(), "sqlite": _M7}),
    (8, "approved LTV and uncapped risk capacity reported separately", {"postgres": _M8_POSTGRES, "sqlite": _M8_SQLITE}),
    (9, "institutional product: portfolios, loans, jobs, simulated ledger, monitoring, recommendations",
     {"postgres": _product.M9 + _product.rls() + _grants(), "sqlite": _product.M9}),
    (10, "asynchronous conditional-risk jobs", {"postgres": _product.M10_POSTGRES, "sqlite": ""}),
    (11, ("persistent intelligence governance: registry, artifacts, experiments, federation transcripts, "
          "privacy ledger, workflows, Analyst audit and usage"),
     {"postgres": _intel.M11 + _intel.M11_POSTGRES_EXTRA + _intel.rls() + _grants() + _intel.revoke(),
      "sqlite": _intel.M11}),
    (12, "Control Centre Google sign-in: staff identities and server-side sessions",
     {"postgres": _console.M12 + _grants() + _intel.revoke(), "sqlite": _console.M12}),
    (13, ("v0.5.0 successor: results superseded by a state change or a newer claim are recorded as superseded; "
          "keys bound to individual persons for four-eyes"),
     {"postgres": (_product.M13_POSTGRES_HEAD + _product.M13_POSTGRES + _product._M13_CUSTODY
                   + _product.custody_rls() + _grants()), "sqlite": _product.M13_SQLITE}),
    (14, ("contract amendments in the ledger; authenticated idempotent external events (custodian/broker "
          "adapters); function, account and integration permissions on keys"),
     {"postgres": _product.M14_POSTGRES + _product.external_rls() + _grants() + _intel.revoke(),
      "sqlite": _product.M14_SQLITE}),
    (15, "successor operational market-data store: provenance, observation/publication/ingestion times, revisions",
     {"postgres": _feed.M15 + _grants() + _intel.revoke(), "sqlite": _feed.M15}),
    (16, "second application login (cri_app_b) with identical privileges, for zero-downtime credential rotation",
     {"postgres": _grants() + _intel.revoke(), "sqlite": ""}),
    (17, "stress-test credits: append-only per-institution ledger of grants, purchases, consumption and refunds",
     {"postgres": _credits.M17 + _credits.rls() + _grants() + _intel.revoke() + _credits.revoke(),
      "sqlite": _credits.M17}),
    (18, "live quotes (bid, ask, last) for real-time valuation and the quoted spread",
     {"postgres": _feed.M18 + _grants() + _intel.revoke(), "sqlite": _feed.M18}),
    (19, "Lombard institution members: Google sign-in for institution staff, access per person",
     {"postgres": _console.M19 + _console.members_rls() + _grants() + _intel.revoke(), "sqlite": _console.M19}),
    (20, "Lombard member invitations: an approver invites, a different person confirms (four-eyes)",
     {"postgres": _console.M20 + _console.invitations_rls() + _grants() + _intel.revoke(), "sqlite": _console.M20}),
    (21, "plans and billing: append-only history of each institution's plan, billing cycle and reference FX rate",
     {"postgres": _billing.M21 + _billing.rls() + _grants() + _intel.revoke() + _credits.revoke() + _billing.revoke(),
      "sqlite": _billing.M21}),
    (22, ("data sources: each institution's choice of source per market and data type, its own prices and "
          "quotes (its account only) and exchange rates with their source"),
     {"postgres": _sources.M22 + _sources.rls() + _grants() + _intel.revoke() + _credits.revoke()
      + _billing.revoke() + _sources.revoke(), "sqlite": _sources.M22}),
    (23, "Lombard Markets: signed terms and withdrawal approvals for on-chain loans (product jobs)",
     {"postgres": _product.M23_POSTGRES, "sqlite": ""}),
    (24, "Lombard Markets: Lombard's own view of the collateral in Aave and Morpho markets (product jobs)",
     {"postgres": _product.M24_POSTGRES, "sqlite": ""}),
    (25, "Lombard Markets: each lender's sanctions-screening setting, changed only with the lender's signature",
     {"postgres": _screening.M25_SQL + _screening.M25_RLS + _grants() + _intel.revoke() + _credits.revoke()
      + _billing.revoke() + _sources.revoke(), "sqlite": _screening.M25_SQL}),
    (26, "Tiva wallets: user wallets, treasuries, child wallets and their transactions",
     {"postgres": _wallets.M26 + _wallets.rls() + _grants() + _intel.revoke() + _credits.revoke()
      + _billing.revoke() + _sources.revoke(), "sqlite": _wallets.M26}),
    (27, "levels of open on-chain loans (product jobs); no stored answer keeps a key or signing secret",
     {"postgres": _product.M27_POSTGRES + M27, "sqlite": M27}),
    (28, "the wallet operator's transaction numbers; a sent transaction always has its number",
     {"postgres": _wallets.M28 + _wallets.M28_PG + _grants() + _intel.revoke() + _credits.revoke() + _billing.revoke() + _sources.revoke(),
      "sqlite": _wallets.M28}),
    (29, "Tiva wallets: the balance last read, so that a payment is decided without waiting for the network",
     {"postgres": _wallets.M29 + _wallets.rls(("wallet_known",)) + _grants() + _intel.revoke() + _credits.revoke() + _billing.revoke()
      + _sources.revoke(), "sqlite": _wallets.M29}),
    (30, "Tiva wallets: balances as last looked at, for deposits that leave no log",
     {"postgres": _wallets.M30 + _wallets.rls(("wallet_seen",)) + _grants() + _intel.revoke() + _credits.revoke() + _billing.revoke()
      + _sources.revoke(), "sqlite": _wallets.M30}),
    (31, "Tiva wallets: what each token can be sold for, and by which route",
     {"postgres": _wallets.M31 + _grants() + _intel.revoke() + _credits.revoke() + _billing.revoke() + _sources.revoke(), "sqlite": _wallets.M31}),
]


def _split(sql: str) -> list[str]:
    # Split on semicolons outside $$-quoted bodies.
    parts, buf, in_dollar = [], [], False
    for line in sql.splitlines():
        if line.count("$$") % 2 == 1:
            in_dollar = not in_dollar
        buf.append(line)
        if not in_dollar and line.rstrip().endswith(";"):
            stmt = "\n".join(buf).strip()
            if stmt:
                parts.append(stmt)
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


# The price and keeper services' own login (agents' audit, 25 Dec 2026): it reads what it watches and records what it
# finds, and can't touch who may do what, API keys, wallets or where webhooks go.
WATCH_ROLE = "cri_watch"
NOT_FOR_WATCH = ("api_keys", "tenants", "product_key_roles", "platform_controls", "console_identities", "console_sessions", "product_members",
                 "product_member_invitations", "webhook_endpoints", "markets_lender_settings", "wallet_accounts", "wallet_scan",
                 "wallet_transactions", "wallet_numbers", "wallet_known", "wallet_seen", "idempotency_keys", "schema_migrations")
# What the risk signer goes by, and its answers: the services that hold the price and keeper keys add jobs, and change
# none; they write live quotes, which the signer checks against its own, and nothing else it takes prices from.
WATCH_ADDS = {"product_jobs": "tenant_id, job_id, kind, loan_id, status, request, request_sha256, engine, created_by, created_at"}
WATCH_ONLY_READS = ("market_bars", "product_market_bars", "product_client_bars", "product_client_quotes", "product_data_sources", "fx_rates",
                    "product_fx_rates", "product_clock")
WATCH_READS = {"tenants": "", "product_key_roles": "", "platform_controls": "",
               "webhook_endpoints": " (endpoint_id, tenant_id, event_types, active)",
               "wallet_transactions": " (network, type, token, reference)"}      # whether anybody has a coin to sell
# What it alone writes, once it has its login: whoever holds the payment service must not tell it what a coin was worth.
WATCH_ONLY_WRITES = ("wallet_prices", "wallet_price_history")


def plain_logins(conn: Any) -> list[str]:
    """Cloud SQL makes every login it creates a member of cloudsqlsuperuser, able to create roles and so to become the
    tables' owner, whom row-level security doesn't bind. Takes that away from the services' logins. Returns what is still
    wrong: a deploy prints it."""
    if conn.dialect != "postgres":
        return []
    left = []
    for role in (*APP_ROLES, WATCH_ROLE):
        if not conn.fetchone("SELECT 1 AS x FROM pg_roles WHERE rolname=%s", (role,)):
            continue
        for sql in (f"REVOKE cloudsqlsuperuser FROM {role}", f"ALTER ROLE {role} NOCREATEROLE NOCREATEDB"):
            conn.execute("SAVEPOINT plain_login")
            try:
                conn.execute(sql)
                conn.execute("RELEASE SAVEPOINT plain_login")
            except Exception:  # noqa: BLE001 - not Cloud SQL, or not ours to change: what counts is how it is afterwards
                conn.execute("ROLLBACK TO SAVEPOINT plain_login")
        r = conn.fetchone("SELECT rolcreaterole OR rolcreatedb OR rolsuper OR rolbypassrls AS more, ARRAY(SELECT g.rolname::text FROM pg_auth_members m "
                          "JOIN pg_roles g ON g.oid=m.roleid WHERE m.member=r.oid) AS groups FROM pg_roles r WHERE rolname=%s", (role,))
        if r["more"] or r["groups"]:
            left.append(f"{role} still has rights beyond its tables (groups: {', '.join(r['groups']) or 'none'})")
    return left


def grant_watch(conn: Any) -> None:
    """Runs with every migration, so a login made after the tables, or a table made after the login, is covered."""
    if conn.dialect != "postgres" or not conn.fetchone("SELECT 1 AS x FROM pg_roles WHERE rolname=%s", (WATCH_ROLE,)):
        return
    conn.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {WATCH_ROLE}")
    conn.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {WATCH_ROLE}")
    for t in ("audit_log", "market_quote_history", "product_credits", "product_subscriptions", "product_data_sources", "product_fx_rates",
              "intel_events", "schema_migrations"):          # as the application's own logins: added to, never changed
        if conn.fetchone("SELECT to_regclass(%s) AS t", (f"public.{t}",))["t"]:
            conn.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON {t} FROM {WATCH_ROLE}")
    for t in (*WATCH_ADDS, *WATCH_ONLY_READS):
        if conn.fetchone("SELECT to_regclass(%s) AS t", (f"public.{t}",))["t"]:
            conn.execute(f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON {t} FROM {WATCH_ROLE}")
            if t in WATCH_ADDS:                          # not the result
                conn.execute(f"GRANT INSERT ({WATCH_ADDS[t]}) ON {t} TO {WATCH_ROLE}")
                conn.execute(f"DROP POLICY IF EXISTS watch_adds ON {t}")
                # nor what borrowers ask for themselves, or the view of other markets that the site shows
                conn.execute(f"CREATE POLICY watch_adds ON {t} AS RESTRICTIVE FOR INSERT TO {WATCH_ROLE} "
                             "WITH CHECK (kind NOT IN ('markets_terms','markets_withdrawal','markets_view'))")
    for t in NOT_FOR_WATCH:
        if conn.fetchone("SELECT to_regclass(%s) AS t", (f"public.{t}",))["t"]:
            conn.execute(f"REVOKE ALL ON {t} FROM {WATCH_ROLE}")
            if t in WATCH_READS:
                conn.execute(f"GRANT SELECT{WATCH_READS[t]} ON {t} TO {WATCH_ROLE}")
    for role in APP_ROLES:
        if conn.fetchone("SELECT 1 AS x FROM pg_roles WHERE rolname=%s", (role,)):
            for t in WATCH_ONLY_WRITES:
                conn.execute(f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON {t} FROM {role}")


def migrate(db: Database) -> list[int]:
    applied: list[int] = []
    with db.transaction("*") as conn:
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, "
            f"description TEXT NOT NULL, applied_at {_TYPES[db.dialect]['TS']} NOT NULL)"
        )
        conn.advisory_lock("cri-schema-migrations")
        done = {r["version"] for r in conn.fetchall("SELECT version FROM schema_migrations")}
        for version, description, by_dialect in MIGRATIONS:
            if version in done:
                continue
            sql = by_dialect[db.dialect].format(**_TYPES[db.dialect]) if by_dialect[db.dialect] else ""
            if db.dialect == "postgres":
                sql = sql.replace("{{", "{").replace("}}", "}")
            for stmt in _split(sql):
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations (version, description, applied_at) VALUES (%s, %s, %s)",
                (version, description, datetime.now(UTC).isoformat()),
            )
            applied.append(version)
        grant_watch(conn)
        for trouble in plain_logins(conn):
            print(f"DATABASE LOGIN: {trouble}", flush=True)
    return applied
