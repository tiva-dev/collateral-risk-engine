"""Multi-market collateral in the product (9 Dec 2026): a US+CRYPTO policy, portfolio, assessment,
booking and monitoring in the sandbox, with each holding's own market, prices and quotes."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from pathlib import Path

import app.lab.data as labdata
from app.platform.context import Principal, reset_principal, set_principal
from app.product import service as S
from app.tests.test_intelligence import write_dataset
from app.tests.test_multimarket import _crypto_dataset
from app.tests.test_product import POLICY, _run_jobs, as_, env  # noqa: F401

MIX = {**POLICY, "label": "US and crypto (test)", "market": "US+CRYPTO",
       "contract": {**POLICY["contract"], "annual_rate": 0.10},
       "lender_policy": {"listed_equity_ltv": 0.6, "etf_ltv": 0.6, "crypto_ltv": 0.4}}


def test_us_and_crypto_loan_end_to_end(env: dict) -> None:  # noqa: F811
    lab = Path(os.environ["CRI_LAB_DATASET_DIR"])
    write_dataset(lab / "US", market="US", n_sym=2, start=date(2024, 1, 2), seed=4)
    _crypto_dataset(lab / "CRYPTO", start=date(2024, 1, 1))
    labdata._CACHE.clear()
    db = env["db"]
    with as_(env, "op"):
        S.create_policy("mix", MIX)
    with db.transaction("*"):
        t = set_principal(Principal("tiva", "admin", "admin", "internal"))
        try:
            S.grant_role("sbx", env["keys"]["ap1"].key_id, "approver", "admin:test")
        finally:
            reset_principal(t)
    with as_(env, "ap1"):
        S.approve_policy("mix", 1, "approved for the multi-market test")
    with as_(env, "op"):
        S.set_clock("US+CRYPTO", date(2026, 9, 4))
        assert S.clock("US+CRYPTO") == date(2026, 9, 4)
        pf = S.create_portfolio("pf-mix", "Borrower Mix", "US+CRYPTO", [{"symbol": "S0", "quantity": 5000.0},
                                                                        {"symbol": "CBTC", "quantity": 100.0}])
        assert {h["symbol"]: h["market"] for h in pf["holdings"]} == {"S0": "US", "CBTC": "CRYPTO"}
        assert set(pf["valuation"]["by_instrument"]) == {"S0", "CBTC"}
        assert all(e["eligible"] for e in pf["eligibility"]), pf["eligibility"]
        S.propose_loan("loan-mix", "pf-mix", "mix", 0.2 * pf["valuation"]["securities_value"])
    _run_jobs(env)
    with as_(env, "op"):
        v = S.loan_view("loan-mix")
        a = v["assessment"]
        assert a["recommended_amount"] > 0, a
        S.book_loan("loan-mix", a["recommended_amount"], "booking the multi-market test loan")
        # A crypto quote moves the loan's value between exchange sessions.
        with db.transaction("*"):
            t = set_principal(Principal("tiva", "admin", "admin", "internal"))
            try:
                S.ingest_market_quotes([{"market": "CRYPTO", "symbol": "CBTC", "bid": 10.0, "ask": 10.1,
                                         "quoted_at": datetime(2026, 9, 5, 12, tzinfo=UTC).isoformat()}], "test_feed")
            finally:
                reset_principal(t)
        S.monitor_loan("loan-mix")
        row = next(r for r in S.list_loans("active") if r["loan_id"] == "loan-mix")
        assert row["market"] == "US+CRYPTO" and row["summary"]["ltv"] > 0
        sc = S.run_scenario({"name": "crypto halves", "scope": {"loan_ids": ["loan-mix"]},
                             "price_shocks": [{"market": "CRYPTO", "change": -0.5}]})
        moves = {m["symbol"]: m["price_change"] for ms in sc["applied_moves"].values() for m in ms}
        assert moves == {"S0": 0.0, "CBTC": -0.5}
