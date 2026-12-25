"""Product tables (migration 9). Every table carries ``tenant_id`` and is covered by the
Postgres row-level security policy used for the platform's tenant tables."""

from __future__ import annotations

PRODUCT_TABLES = (
    "product_portfolios",
    "product_loans",
    "product_jobs",
    "product_ledger",
    "product_monitoring",
    "product_recommendations",
    "product_market_overlays",
    "product_key_roles",
    "product_clock",
    "product_events",
)

M9 = """
CREATE TABLE IF NOT EXISTS product_portfolios (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  portfolio_id TEXT NOT NULL,
  borrower_ref TEXT NOT NULL,
  market TEXT NOT NULL,
  holdings TEXT NOT NULL,
  cash DOUBLE PRECISION NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK (status IN ('active','archived')),
  created_by TEXT NOT NULL,
  created_at {TS} NOT NULL,
  version {BIGINT} NOT NULL DEFAULT 1,
  PRIMARY KEY (tenant_id, portfolio_id)
);
CREATE TABLE IF NOT EXISTS product_loans (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  loan_id TEXT NOT NULL,
  portfolio_id TEXT NOT NULL,
  policy_id TEXT NOT NULL,
  policy_version INTEGER NOT NULL,
  market TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('proposed','evaluating','evaluated','declined','active','in_recovery',
                                          'settling','closed')),
  requested_amount DOUBLE PRECISION,
  recommended_amount DOUBLE PRECISION,
  decision_status TEXT,
  principal DOUBLE PRECISION,
  opened_on TEXT,
  closed_on TEXT,
  close_reason TEXT,
  stage INTEGER,
  call_open INTEGER NOT NULL DEFAULT 0,
  call_opened_on TEXT,
  last_monitored_on TEXT,
  evaluation_job_id TEXT,
  sandbox INTEGER NOT NULL DEFAULT 1,
  body TEXT NOT NULL,
  version {BIGINT} NOT NULL DEFAULT 1,
  created_by TEXT NOT NULL,
  created_at {TS} NOT NULL,
  updated_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, loan_id)
);
CREATE INDEX IF NOT EXISTS product_loans_state ON product_loans(tenant_id, state);
CREATE TABLE IF NOT EXISTS product_jobs (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  job_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('evaluation','recovery_plan','conditional_risk','transaction','markets_terms','markets_withdrawal','markets_view','markets_levels')),
  loan_id TEXT,
  status TEXT NOT NULL CHECK (status IN ('queued','running','succeeded','failed','superseded')),
  request TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,
  result TEXT,
  error TEXT,
  engine TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_until {TS},
  execution TEXT,
  created_by TEXT NOT NULL,
  created_at {TS} NOT NULL,
  started_at {TS},
  finished_at {TS},
  PRIMARY KEY (tenant_id, job_id)
);
CREATE INDEX IF NOT EXISTS product_jobs_status ON product_jobs(status, created_at);
CREATE TABLE IF NOT EXISTS product_ledger (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  entry_id TEXT NOT NULL,
  loan_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('disbursement','interest','borrower_payment','sale','settlement',
                                      'write_off','collateral_release','collateral_change','order_cancelled')),
  amount DOUBLE PRECISION NOT NULL,
  instrument TEXT,
  quantity DOUBLE PRECISION,
  price DOUBLE PRECISION,
  value_date TEXT NOT NULL,
  settles_on TEXT,
  settled INTEGER NOT NULL DEFAULT 0,
  ref TEXT,
  simulated INTEGER NOT NULL DEFAULT 1,
  created_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, entry_id)
);
CREATE INDEX IF NOT EXISTS product_ledger_loan ON product_ledger(tenant_id, loan_id, value_date);
CREATE TABLE IF NOT EXISTS product_monitoring (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  run_id TEXT NOT NULL,
  loan_id TEXT NOT NULL,
  as_of TEXT NOT NULL,
  stage INTEGER,
  status TEXT NOT NULL,
  recommended_action TEXT,
  body TEXT NOT NULL,
  seconds DOUBLE PRECISION,
  created_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, run_id)
);
CREATE INDEX IF NOT EXISTS product_monitoring_loan ON product_monitoring(tenant_id, loan_id, as_of);
CREATE TABLE IF NOT EXISTS product_recommendations (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  rec_id TEXT NOT NULL,
  loan_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('issue_formal_call','cancel_call','urgent_recovery','recovery_at_grace_end',
                                      'maturity_recovery','data_review','restrict_new_borrowing','recovery_top_up')),
  status TEXT NOT NULL CHECK (status IN ('open','approved','rejected','executed','superseded')),
  approvals_required INTEGER NOT NULL,
  approvals TEXT NOT NULL DEFAULT '[]',
  as_of TEXT NOT NULL,
  body TEXT NOT NULL,
  created_at {TS} NOT NULL,
  decided_at {TS},
  PRIMARY KEY (tenant_id, rec_id)
);
CREATE INDEX IF NOT EXISTS product_recommendations_open ON product_recommendations(tenant_id, status);
CREATE TABLE IF NOT EXISTS product_market_overlays (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  overlay_id TEXT NOT NULL,
  market TEXT NOT NULL,
  symbol TEXT NOT NULL,
  effective_on TEXT NOT NULL,
  multiplier DOUBLE PRECISION NOT NULL,
  reason TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_by TEXT NOT NULL,
  created_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, overlay_id)
);
CREATE TABLE IF NOT EXISTS product_key_roles (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  key_id TEXT NOT NULL,
  product_role TEXT NOT NULL CHECK (product_role IN ('approver')),
  granted_by TEXT NOT NULL,
  granted_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, key_id, product_role)
);
CREATE TABLE IF NOT EXISTS product_events (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  event_id TEXT NOT NULL,
  loan_id TEXT,
  event_type TEXT NOT NULL,
  severity TEXT NOT NULL,
  as_of TEXT,
  body TEXT NOT NULL,
  created_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, event_id)
);
CREATE INDEX IF NOT EXISTS product_events_time ON product_events(tenant_id, created_at);
CREATE TABLE IF NOT EXISTS product_clock (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  market TEXT NOT NULL,
  as_of TEXT NOT NULL,
  updated_by TEXT NOT NULL,
  updated_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, market)
);
"""


# Migration 10: asynchronous forward-looking conditional risk jobs (postgres; a fresh sqlite
# database is created from M9, which already allows the kind).
CUSTODY_TABLES = ("product_custody_positions", "product_collateral_liens")
_M13_CUSTODY = """
CREATE TABLE IF NOT EXISTS product_custody_positions (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  custody_account TEXT NOT NULL,
  symbol TEXT NOT NULL,
  quantity DOUBLE PRECISION NOT NULL,
  adapter TEXT NOT NULL,
  verified_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, custody_account, symbol)
);
CREATE TABLE IF NOT EXISTS product_collateral_liens (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  lien_id TEXT NOT NULL,
  custody_account TEXT NOT NULL,
  symbol TEXT NOT NULL,
  quantity DOUBLE PRECISION NOT NULL,
  loan_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('reserved','pledged','released')),
  adapter TEXT NOT NULL,
  created_at {TS} NOT NULL,
  released_at {TS},
  PRIMARY KEY (tenant_id, lien_id)
);
CREATE INDEX IF NOT EXISTS product_liens_account ON product_collateral_liens(tenant_id, custody_account, symbol, status);
"""

M13_SQLITE = """
ALTER TABLE api_keys ADD COLUMN person_id TEXT;
""" + _M13_CUSTODY

M13_POSTGRES_HEAD = """
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS person_id TEXT;
ALTER TABLE product_ledger DROP CONSTRAINT IF EXISTS product_ledger_kind_check;
ALTER TABLE product_ledger ADD CONSTRAINT product_ledger_kind_check CHECK (kind IN ('disbursement','interest','borrower_payment','sale','settlement','write_off','collateral_release','collateral_change','order_cancelled'));
"""

M13_POSTGRES = """
ALTER TABLE product_loans DROP CONSTRAINT IF EXISTS product_loans_state_check;
ALTER TABLE product_loans ADD CONSTRAINT product_loans_state_check CHECK (state IN ('proposed','evaluating','evaluated','declined','active','in_recovery','settling','closed'));
ALTER TABLE product_jobs DROP CONSTRAINT IF EXISTS product_jobs_kind_check;
ALTER TABLE product_jobs ADD CONSTRAINT product_jobs_kind_check CHECK (kind IN ('evaluation','recovery_plan','conditional_risk','transaction'));
ALTER TABLE product_recommendations DROP CONSTRAINT IF EXISTS product_recommendations_kind_check;
ALTER TABLE product_recommendations ADD CONSTRAINT product_recommendations_kind_check CHECK (kind IN ('issue_formal_call','cancel_call','urgent_recovery','recovery_at_grace_end','maturity_recovery','data_review','restrict_new_borrowing','recovery_top_up'));
ALTER TABLE product_jobs DROP CONSTRAINT IF EXISTS product_jobs_status_check;
ALTER TABLE product_jobs ADD CONSTRAINT product_jobs_status_check CHECK (status IN ('queued','running','succeeded','failed','superseded'));
"""

# Lombard Markets (11 Dec 2026): signed terms and withdrawal approvals for on-chain loans are product jobs.
M23_POSTGRES = """
ALTER TABLE product_jobs DROP CONSTRAINT IF EXISTS product_jobs_kind_check;
ALTER TABLE product_jobs ADD CONSTRAINT product_jobs_kind_check CHECK (kind IN ('evaluation','recovery_plan','conditional_risk','transaction','markets_terms','markets_withdrawal'));
"""

M24_POSTGRES = """
ALTER TABLE product_jobs DROP CONSTRAINT IF EXISTS product_jobs_kind_check;
ALTER TABLE product_jobs ADD CONSTRAINT product_jobs_kind_check CHECK (kind IN ('evaluation','recovery_plan','conditional_risk','transaction','markets_terms','markets_withdrawal','markets_view'));
"""

M27_POSTGRES = """
ALTER TABLE product_jobs DROP CONSTRAINT IF EXISTS product_jobs_kind_check;
ALTER TABLE product_jobs ADD CONSTRAINT product_jobs_kind_check CHECK (kind IN ('evaluation','recovery_plan','conditional_risk','transaction','markets_terms','markets_withdrawal','markets_view','markets_levels'));
"""

M10_POSTGRES = """
ALTER TABLE product_jobs DROP CONSTRAINT IF EXISTS product_jobs_kind_check;
ALTER TABLE product_jobs ADD CONSTRAINT product_jobs_kind_check CHECK (kind IN ('evaluation','recovery_plan','conditional_risk'));
"""


def rls() -> str:
    out = []
    for table in PRODUCT_TABLES:
        out.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        out.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table};")
        out.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true));"
        )
    return "\n".join(out)


def custody_rls() -> str:
    out = []
    for table in CUSTODY_TABLES:
        out.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        out.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table};")
        out.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true));"
        )
    return "\n".join(out)


# ---------------------------------------------------------------- migration 14
# Contract amendments in the ledger (refinancing, resizing); authenticated, idempotent
# external events from custodian/broker adapters (F53); function, account and integration
# permissions on keys (F45).
LEDGER_KINDS = ("disbursement", "interest", "borrower_payment", "sale", "settlement", "write_off", "collateral_release",
                "collateral_change", "order_cancelled", "contract_amendment")
EXTERNAL_TABLES = ("product_external_events",)
_LEDGER_CHECK = "kind IN (" + ",".join(f"'{k}'" for k in LEDGER_KINDS) + ")"
_ROLE_CHECK = ("product_role IN ('approver','integration') OR substr(product_role, 1, 3) = 'fn:' OR "
               "substr(product_role, 1, 8) = 'account:'")
_M14_EXTERNAL = """
CREATE TABLE IF NOT EXISTS product_external_events (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  source TEXT NOT NULL,
  event_id TEXT NOT NULL,
  loan_id TEXT,
  seq {BIGINT} NOT NULL,
  event_type TEXT NOT NULL,
  body TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('applied','late_applied','discrepancy','rejected','corrected')),
  detail TEXT,
  received_by TEXT NOT NULL,
  received_at {TS} NOT NULL,
  PRIMARY KEY (tenant_id, source, event_id)
);
CREATE INDEX IF NOT EXISTS product_external_seq ON product_external_events(tenant_id, source, loan_id, seq);
"""
M14_POSTGRES = (
    "ALTER TABLE product_ledger DROP CONSTRAINT IF EXISTS product_ledger_kind_check;\n"
    f"ALTER TABLE product_ledger ADD CONSTRAINT product_ledger_kind_check CHECK ({_LEDGER_CHECK});\n"
    "ALTER TABLE product_key_roles DROP CONSTRAINT IF EXISTS product_key_roles_product_role_check;\n"
    f"ALTER TABLE product_key_roles ADD CONSTRAINT product_key_roles_product_role_check CHECK ({_ROLE_CHECK});\n"
) + _M14_EXTERNAL
_M14_SQLITE_TEMPLATE = """
CREATE TABLE product_ledger_m14 (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  entry_id TEXT NOT NULL,
  loan_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (@LEDGER_CHECK@),
  amount DOUBLE PRECISION NOT NULL,
  instrument TEXT,
  quantity DOUBLE PRECISION,
  price DOUBLE PRECISION,
  value_date TEXT NOT NULL,
  settles_on TEXT,
  settled INTEGER NOT NULL DEFAULT 0,
  ref TEXT,
  simulated INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, entry_id)
);
INSERT INTO product_ledger_m14 SELECT tenant_id, entry_id, loan_id, kind, amount, instrument, quantity, price, value_date,
  settles_on, settled, ref, simulated, created_at FROM product_ledger;
DROP TABLE product_ledger;
ALTER TABLE product_ledger_m14 RENAME TO product_ledger;
CREATE INDEX IF NOT EXISTS product_ledger_loan ON product_ledger(tenant_id, loan_id, value_date);
CREATE TABLE product_key_roles_m14 (
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  key_id TEXT NOT NULL,
  product_role TEXT NOT NULL CHECK (@ROLE_CHECK@),
  granted_by TEXT NOT NULL,
  granted_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, key_id, product_role)
);
INSERT INTO product_key_roles_m14 SELECT tenant_id, key_id, product_role, granted_by, granted_at FROM product_key_roles;
DROP TABLE product_key_roles;
ALTER TABLE product_key_roles_m14 RENAME TO product_key_roles;
"""
M14_SQLITE = "".join((_M14_SQLITE_TEMPLATE.replace("@LEDGER_CHECK@", _LEDGER_CHECK).replace("@ROLE_CHECK@",
                                                                                           _ROLE_CHECK),
                      _M14_EXTERNAL))


def external_rls() -> str:
    out = []
    for table in EXTERNAL_TABLES:
        out.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        out.append(f"DROP POLICY IF EXISTS tenant_isolation ON {table};")
        out.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK ("
            "current_setting('cri.tenant_id', true) = '*' OR "
            "tenant_id = current_setting('cri.tenant_id', true));"
        )
    return "\n".join(out)
