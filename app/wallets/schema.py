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


# A Tiva wallet's USDC as last read, and at which block. Only Tiva's own transactions take money out of such a wallet, so a
# balance from a block that has everything settled can only be too low by now, never too high: a payment it covers is
# decided without asking the network (26 Dec 2026). Never for a connected wallet, whose owner can move money at any time.
M29 = """
CREATE TABLE IF NOT EXISTS wallet_known (
  wallet_id TEXT NOT NULL REFERENCES wallet_accounts(wallet_id),
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  network TEXT NOT NULL,
  usdc TEXT NOT NULL,
  block INTEGER NOT NULL,
  PRIMARY KEY (wallet_id, network)
);
"""

# A balance as last looked at, to see deposits that leave no log (app/wallets/coins.py). For a token only the first look.
M30 = """
CREATE TABLE IF NOT EXISTS wallet_seen (
  wallet_id TEXT NOT NULL REFERENCES wallet_accounts(wallet_id),
  tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
  network TEXT NOT NULL,
  token TEXT NOT NULL,
  units TEXT NOT NULL,
  block INTEGER NOT NULL,
  first_block INTEGER NOT NULL,
  PRIMARY KEY (wallet_id, network, token)
);
CREATE INDEX IF NOT EXISTS wallet_seen_oldest ON wallet_seen(network, token, block);
"""

# What each token can be sold for on each network, and by which route, as the worker last worked it out and signed it
# (app/wallets/prices.py). Market data: no partner's, so not under row-level security.
M31 = """
CREATE TABLE IF NOT EXISTS wallet_prices (
  network TEXT NOT NULL,
  token TEXT NOT NULL,
  at INTEGER NOT NULL,
  price DOUBLE PRECISION NOT NULL,
  depth DOUBLE PRECISION NOT NULL,
  fee DOUBLE PRECISION NOT NULL,
  daily_vol DOUBLE PRECISION NOT NULL,
  path TEXT NOT NULL,
  per_unit TEXT NOT NULL,
  sig TEXT NOT NULL,
  PRIMARY KEY (network, token)
);
CREATE TABLE IF NOT EXISTS wallet_price_history (
  network TEXT NOT NULL,
  token TEXT NOT NULL,
  at INTEGER NOT NULL,
  price DOUBLE PRECISION NOT NULL,
  PRIMARY KEY (network, token, at)
);
"""


def rls(tables: tuple[str, ...] = ("wallet_accounts", "wallet_transactions")) -> str:
    return "".join(f"""
ALTER TABLE {t} ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON {t};
CREATE POLICY tenant_isolation ON {t} USING (
  current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true)) WITH CHECK (
  current_setting('cri.tenant_id', true) = '*' OR tenant_id = current_setting('cri.tenant_id', true));
""" for t in tables)
