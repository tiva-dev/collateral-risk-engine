"""Runs after test_monitoring_v04 (as test_product_api does): building the platform app first leaves
shared router state the legacy monitoring test is sensitive to.

Lombard Markets terms API (11 Dec 2026): public, invited wallets only on test networks; a
request becomes a markets_terms job in the Lombard Markets tenant."""
from __future__ import annotations

from datetime import date

import pytest

pytest.importorskip("fastapi")

from app.tests.test_product_api import api  # noqa: F401  (fixture)

DEPLOYER = "0x85f2b87F17F8a9c911200E6364a1dd3dF229861F"
TSLA = "0xC9f9c86933092BbbfFF3CCb4b105A4A94bf3Bd4E"


def test_deployments_are_public(api):  # noqa: F811
    r = api["c"].get("/markets/v1/deployments")
    assert r.status_code == 200
    assert r.json()["deployments"]["robinhood-testnet"]["chain_id"] == 46630


def test_an_uninvited_wallet_gets_no_terms(api):  # noqa: F811
    r = api["c"].post("/markets/v1/terms/robinhood-testnet", json={
        "borrower": "0x" + "1" * 40, "assets": [TSLA], "amounts": ["1000000000000000000"], "amount": "1000000"})
    assert r.status_code == 422


def test_an_invited_wallet_queues_a_terms_job(api, monkeypatch):  # noqa: F811
    from app.product import service as S
    monkeypatch.setattr(S, "clock", lambda market, p=None: date(2026, 12, 10))
    r = api["c"].post("/markets/v1/terms/robinhood-testnet", json={
        "borrower": DEPLOYER, "assets": [TSLA], "amounts": ["2000000000000000000"], "amount": "200000000"})
    assert r.status_code == 202, r.text
    job = r.json()
    g = api["c"].get(job["poll"])
    assert g.status_code == 200
    assert g.json()["status"] == "queued"
    assert api["c"].get(f"/markets/v1/terms/base-sepolia/{job['job_id']}").status_code == 404
    # a second request reuses the tenant
    assert api["c"].post("/markets/v1/terms/robinhood-testnet", json={
        "borrower": DEPLOYER, "assets": [TSLA], "amounts": ["1"], "amount": "1"}).status_code == 202


def test_a_withdrawal_check_needs_a_listed_asset_and_reads_the_loan_from_the_chain(api, monkeypatch):  # noqa: F811
    r = api["c"].post("/markets/v1/withdrawals/robinhood-testnet", json={
        "loan_id": 0, "asset": "0x" + "1" * 40, "amount": "1"})
    assert r.status_code == 422
    from app.onchain import rpc
    from app.product import service as S
    from app.tests.test_onchain_evm import _Chain
    monkeypatch.setattr(rpc, "loan_state", _Chain().loan_state)
    monkeypatch.setattr(rpc, "collateral", _Chain().collateral)
    monkeypatch.setattr(S, "clock", lambda market, p=None: date(2026, 12, 10))
    r = api["c"].post("/markets/v1/withdrawals/robinhood-testnet", json={
        "loan_id": 0, "asset": TSLA, "amount": str(2 * 10**18)})
    assert r.status_code == 202, r.text
    assert api["c"].get(r.json()["poll"]).json()["status"] == "queued"
