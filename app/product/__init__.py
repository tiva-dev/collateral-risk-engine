"""CRI institutional product layer (SRC-1, sandbox release candidate).

Integrates origination, continuous advisory monitoring and recovery recommendations on top
of the RC2 v0.3.2 engine: lending policies, collateral portfolios, loan evaluation jobs,
a simulated loan ledger, monitoring with the shared CRI decision rule, recovery
recommendations with four-eyes approval, simulated execution and settlement (sandbox
tenants only), events and webhooks. Advisory only: no real order or disbursement is ever
made, and production lending, institutional data access and autonomous liquidation are not
enabled by anything here.
"""
