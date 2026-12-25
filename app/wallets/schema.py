"""Tables of the wallet infrastructure. Amounts are whole numbers of the token's smallest unit, kept as text."""
from __future__ import annotations

M26 = """
CREATE TABLE IF NOT EXISTS wallet_accounts (
  wallet_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  kind TEXT NOT NULL CHECK (kind IN ('user','treasury','child','master','connected')),
  ref TEXT NOT NULL,
  owner TEXT NOT NULL,
  parent_id TEXT REFERENCES wallet_accounts(wallet_id),
  auto_sweep INTEGER NOT NULL DEFAULT 0,
  address TEXT NOT NULL,
  spend_order TEXT NOT NULL DEFAULT '[]',
  transfers_allowed INTEGER NOT NULL DEFAULT 1,
  created_at {TS} NOT NULL,
  UNIQUE (tenant_id, ref)
);
CREATE INDEX IF NOT EXISTS wallet_accounts_address ON wallet_accounts(address);
CREATE INDEX IF NOT EXISTS wallet_accounts_parent ON wallet_accounts(parent_id);
CREATE TABLE IF NOT EXISTS wallet_transactions (
  tx_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  wallet_id TEXT NOT NULL REFERENCES wallet_accounts(wallet_id),
  type TEXT NOT NULL CHECK (type IN ('debit','transfer','deposit','sweep','create')),
  status TEXT NOT NULL CHECK (status IN ('awaiting_signature','submitted','confirmed','failed','declined')),
  reference TEXT NOT NULL,
  network TEXT NOT NULL DEFAULT '',
  token TEXT NOT NULL DEFAULT '',
  amount TEXT NOT NULL,
  counterparty TEXT NOT NULL DEFAULT '',
  details TEXT NOT NULL DEFAULT '{{}}',
  reason TEXT NOT NULL DEFAULT '',
  sender TEXT NOT NULL DEFAULT '',
  nonce INTEGER,
  raw_tx TEXT NOT NULL DEFAULT '',
  tx_hash TEXT NOT NULL DEFAULT '',
  created_at {TS} NOT NULL,
  updated_at {TS} NOT NULL,
  UNIQUE (wallet_id, type, reference)
);
CREATE INDEX IF NOT EXISTS wallet_transactions_tenant ON wallet_transactions(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS wallet_transactions_open ON wallet_transactions(status, network);
CREATE TABLE IF NOT EXISTS wallet_scan (
  network TEXT PRIMARY KEY,
  block INTEGER NOT NULL
);
"""

# The operator's next transaction number on each network. No partner's row and no partner's to see: not under row-level
# security, which would hide other partners' numbers from the one asking (agents' audit, 25 Dec 2026).
M28 = """
CREATE TABLE IF NOT EXISTS wallet_numbers (
  network TEXT NOT NULL,
  sender TEXT NOT NULL,
  next INTEGER NOT NULL,
  PRIMARY KEY (network, sender)
);
INSERT INTO wallet_numbers (network, sender, next)
  SELECT network, sender, MAX(nonce) + 1 FROM wallet_transactions WHERE nonce IS NOT NULL GROUP BY network, sender
  ON CONFLICT (network, sender) DO NOTHING;
"""
M28_PG = """
ALTER TABLE wallet_transactions DROP CONSTRAINT IF EXISTS wallet_transactions_sent;
ALTER TABLE wallet_transactions ADD CONSTRAINT wallet_transactions_sent CHECK (status<>'submitted' OR (nonce IS NOT NULL AND raw_tx<>'')) NOT VALID;
"""


def rls() -> str:
    return "".join(f"""
ALTER TABLE {t} ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON {t};
CREATE POLICY tenant_isolation ON {t} USING (
  current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK (
  current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true));
""" for t in ("wallet_accounts", "wallet_transactions"))
