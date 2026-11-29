"""Operational report for a CRI environment, read through its public API.

Prints only non-secret information: accounts and their latest evaluation,
event counts, webhook delivery and receipt status, ingestion runs, audit-chain
verification and the safety controls.
"""

from __future__ import annotations

import argparse
import collections
import json
import time

import httpx


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--admin-key", required=True)
    ap.add_argument("--request-backtest", default="")
    a = ap.parse_args()
    c = httpx.Client(base_url=a.url.rstrip("/"), timeout=60.0)
    sb = {"Authorization": f"Bearer {a.key}"}
    ad = {"Authorization": f"Bearer {a.admin_key}"}
    out: dict = {}
    out["controls"] = c.get("/platform/controls", headers=sb).json()
    out["models"] = c.get("/platform/models", headers=sb).json().get("running")
    accounts = []
    for acct in c.get("/monitoring/accounts", headers=sb).json().get("accounts", []):
        ref = acct["account_ref"]
        body = c.get(f"/monitoring/accounts/{ref}", headers=sb).json()
        full = body.get("account", body)
        ev = full.get("last_evaluation") or {}
        accounts.append({
            "account_ref": ref,
            "margin_state": full.get("last_margin_state"),
            "available_credit": full.get("last_available_credit"),
            "loan_principal": (full.get("loan") or {}).get("principal"),
            "current_ltv": ev.get("current_ltv"),
            "approved_ltv": ev.get("approved_ltv") or ev.get("max_ltv"),
            "maintenance_ltv": ev.get("maintenance_ltv"),
            "collateral_value": ev.get("collateral_value") or ev.get("total_collateral_value"),
            "warnings": list(full.get("last_market_data_warnings") or [])[:6],
            "missing_data": full.get("last_missing_data"),
            "last_checked_at": full.get("last_checked_at"),
            "evaluation_keys": sorted(ev)[:40] if isinstance(ev, dict) else type(ev).__name__,
        })
    out["accounts"] = accounts
    events = c.get("/monitoring/events?limit=500", headers=sb).json().get("events", [])
    out["event_counts"] = collections.Counter(e.get("event_type") for e in events)
    out["latest_events"] = [{k: e.get(k) for k in ("created_at", "account_ref", "event_type", "severity")}
                            for e in events[:12]]
    out["webhook_deliveries"] = collections.Counter(
        d["status"] for d in c.get("/webhooks/deliveries?limit=500", headers=sb).json().get("deliveries", []))
    receipts = c.get("/sandbox/webhook-receipts?limit=500", headers=sb).json().get("receipts", [])
    out["webhook_receipts"] = {"total": len(receipts),
                               "signature_valid": sum(1 for r in receipts if r["signature_valid"])}
    out["audit_chain_sandbox"] = c.get("/platform/audit/verify", headers=sb).json()
    out["audit_chain_operator"] = c.get("/admin/audit/verify", headers=ad).json()
    ops = c.get("/admin/operations", headers=ad).json()
    out["ingestion_runs"] = ops.get("ingestion_runs", [])[:6]
    out["latest_quotes"] = ops.get("latest_quotes")
    out["webhook_backlog"] = ops.get("webhook_backlog")
    out["shadow_summary"] = c.get("/shadow/summary?hours=168", headers=sb).json()
    out["shadow_disagreements"] = c.get("/shadow/disagreements", headers=sb).json().get("disagreements", [])
    if accounts:
        ref = accounts[0]["account_ref"]
        out["explanation_example"] = c.get(f"/explain/accounts/{ref}", headers=sb).json()
        out["shadow_example"] = c.get(f"/shadow/accounts/{ref}", headers=sb).json()
    all_bt = c.get("/backtests", headers=sb).json().get("backtests", [])
    out["backtests"] = [b for b in all_bt if "cli:lifecycle-all" not in str(b.get("requested_by"))][:5]
    # Latest lifecycle validation per account (summary only; cohorts stay in the database).
    seen: set[str] = set()
    out["lifecycle"] = []
    for b in all_bt:
        if "cli:lifecycle-all" in str(b.get("requested_by")) and b["account_ref"] not in seen:
            seen.add(b["account_ref"])
            out["lifecycle"].append({k: b.get(k) for k in ("run_id", "account_ref", "status", "created_at",
                                                            "finished_at", "summary", "error")})
    out["onboarding"] = {k: {"decision": v["decision"], "findings": v["findings"]}
                         for k, v in c.get("/admin/markets/onboarding", headers=ad).json().get("markets", {}).items()}
    out["console_status"] = c.get("/console/").status_code
    out["drills"] = c.get("/admin/drills?limit=20", headers=ad).json().get("drills", [])
    unauth = c.get("/monitoring/accounts").status_code
    cross = c.get("/admin/tenants", headers=sb).status_code
    lend = c.put("/admin/controls/lending_enabled", headers={**ad, "Idempotency-Key": "report-lending-probe"},
                 json={"value": True, "reason": "interlock probe from staging report"}).status_code
    out["security_probes"] = {"no_key_status": unauth, "sandbox_key_on_admin_status": cross,
                              "enable_lending_status": lend}
    if a.request_backtest and accounts:
        r = c.post("/backtests", headers={**sb, "Idempotency-Key": f"report-bt-{a.request_backtest}"},
                   json={"account_ref": a.request_backtest, "step": 5})
        out["backtest_requested"] = {"status": r.status_code, "body": r.json()}
    out["lending_lab"] = lending_lab_check(c, ad)
    print(json.dumps(out, indent=2, default=str))


def lending_lab_check(c: httpx.Client, ad: dict[str, str]) -> dict:
    """End-to-end check of the Lending Lab on the deployed engine: reproduce the reviewed
    GTCO record of 7 Jul 2026 (Report 19 run 46160135589: RC1 approved 1.0947%) with the
    validation seed, and the same position on observed volume only. Public historical
    data; only approved and risk-supported LTVs are printed."""
    import hashlib

    seed = 70_000_000 + int(hashlib.sha256(b"NGX|single_GTCO|retail|2026-07-07").hexdigest()[:7], 16)
    base = {"market": "NGX", "positions": [{"symbol": "GTCO", "market_value": 50e6}], "as_of": "2026-07-07",
            "methods": ["rc1", "rc2", "fixed_regT_50"], "n_paths": 2000, "seed": seed,
            "contract": {"annual_rate": 0.25}}
    res: dict = {"meta_status": c.get("/admin/lab/meta", headers=ad).status_code}
    for label, va in (("validation_volume_scenario", "assume_20d"), ("observed_volume_only", "observed_only")):
        r = c.post("/admin/lab/evaluate", headers={**ad, "Idempotency-Key": f"lab-check-{label}-{time.time_ns()}"},
                   json={**base, "volume_assumption": va}, timeout=280)
        if r.status_code != 200:
            res[label] = {"status": r.status_code, "detail": r.text[:300]}
            continue
        body = r.json()
        res[label] = {"status": 200, "decision_date": body["position"]["decision_date"],
                      "source": body["position"]["source"], "evidence_basis": body["position"].get("evidence_basis"),
                      "results": {x["method"]: {k: x.get(k) for k in ("approved_ltv", "risk_supported_ltv", "binding",
                                                                      "error")} for x in body["results"]}}
    res["v3_decision"] = lending_lab_v3_check(c, ad)
    return res


def lending_lab_v3_check(c: httpx.Client, ad: dict[str, str]) -> dict:
    """RC2 v0.3 decision on the deployed engine (GTCO NGN 100m, 25 Nov 2026, observed evidence):
    the decision verified at the final rounded amount, the monitoring policy selected, and
    the elapsed time; then the full response (frontier, comparisons, recovery validation)."""
    out: dict = {}
    body = {"market": "NGX", "positions": [{"symbol": "GTCO", "market_value": 100e6}], "as_of": "2026-11-25",
            "volume_assumption": "observed_only", "n_paths": 1000, "seed": 2111,
            "contract": {"annual_rate": 0.25}}
    for label, opts in (("decision_only", {"frontier": False, "compare": False, "recovery_validation": False}),
                        ("full", {})):
        t0 = time.time()
        r = c.post("/admin/lab/v3/decision", headers={**ad, "Idempotency-Key": f"lab-v3-{label}-{time.time_ns()}"},
                   json={**body, "options": opts}, timeout=295)
        secs = round(time.time() - t0, 1)
        if r.status_code != 200:
            out[label] = {"status": r.status_code, "seconds": secs, "detail": r.text[:300]}
            continue
        d = r.json()
        out[label] = {"status": 200, "seconds": secs, "final_ltv": d.get("final_ltv"),
                      "policy_selected": d.get("policy_selected"),
                      "verified": (d.get("constraint_satisfaction") or {}).get("all_satisfied"),
                      "has_frontier": bool(d.get("frontier")), "has_comparison": bool(d.get("comparison")),
                      "has_recovery_validation": bool(d.get("recovery_validation"))}
    return out


if __name__ == "__main__":
    main()
