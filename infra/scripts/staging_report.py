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
    """RC2 v0.3.1 on the deployed engine (public historical data):
    1. GTCO NGN 100m on 25 Nov 2026 (observed evidence): decision under the approved CRI
       policy, verified at the final amount, with comparators, profiles at the recommended,
       requested and ceiling amounts, and independent-path verification; elapsed time;
    2. advisory monitoring of that loan at its recommended amount;
    3. gate #69: the same instrument on 1 Sep 2025 (no NGX volume evidence) returns
       UNSUPPORTED_DATA with reasons and no number; a liquidity override in admissible mode
       is refused; in hypothetical stress mode the result is labelled, not a decision."""
    out: dict = {}
    body = {"market": "NGX", "positions": [{"symbol": "GTCO", "market_value": 100e6}], "as_of": "2026-11-25",
            "volume_assumption": "observed_only", "n_paths": 1000, "seed": 2111, "requested_amount": 50e6,
            "contract": {"annual_rate": 0.25}}

    def post(path: str, b: dict, label: str) -> tuple[int, dict, float]:
        t0 = time.time()
        try:
            r = c.post(path, headers={**ad, "Idempotency-Key": f"lab-v31-{label}-{time.time_ns()}"}, json=b,
                       timeout=295)
        except httpx.TimeoutException:
            # A full v3 decision (independent verification and precision escalation on by
            # default) can exceed one 300 s request; institutional decisions run as product jobs.
            return 504, {"status": "TIMEOUT", "detail": "synchronous Lab request exceeded 295 s; "
                                                         "decisions run as product evaluation jobs"}, \
                round(time.time() - t0, 1)
        secs = round(time.time() - t0, 1)
        try:
            return r.status_code, r.json(), secs
        except ValueError:
            return r.status_code, {"detail": r.text[:300]}, secs
    st, d, secs = post("/admin/lab/v3/decision", {**body, "options": {"frontier": False, "compare": False,
                                                                      "recovery_validation": False}}, "decision")
    if st == 200:
        out["decision"] = {"status": st, "seconds": secs, "final_ltv": d.get("final_ltv"), "binding": d.get("binding"),
                           "decision_status": d.get("decision_status"), "engine": d.get("engine"),
                           "policy": (d.get("policy") or {}).get("monitoring"),
                           "verified": (d.get("constraint_satisfaction") or {}).get("all_satisfied"),
                           "p_first_call_5_sessions": (d.get("at_final") or {}).get("p_first_call_5_sessions"),
                           "comparators": {k: v.get("ltv") for k, v in (d.get("comparator_capacity") or {}).items()},
                           "profiles": sorted(d.get("profiles") or {}),
                           "independent": {k: {"estimate": v.get("estimate"), "se": v.get("se"), "ok": v.get("ok")}
                                           for k, v in ((d.get("independent_verification") or {}).get("pooled")
                                                        or {}).items()}}
        ref = d.get("monitoring_reference") or {}
        st2, mo, secs2 = post("/admin/lab/v3/monitor", {**body, "debt": d.get("final_amount") or 1e6,
                                                        "remaining_days": 365,
                                                        "origination_capacity": ref.get("origination_capacity"),
                                                        "origination_recoverable": ref.get("origination_recoverable")},
                              "monitor")
        out["monitor"] = ({"status": st2, "seconds": secs2, "stage": mo.get("stage_label"),
                           "action": mo.get("recommended_action"), "safe_waiting_sessions": mo.get("safe_waiting_sessions"),
                           "p_call_5_sessions": ((mo.get("conditional_from_now") or {}).get("formal_call") or {}).get(
                               "5_sessions")} if st2 == 200 else {"status": st2, "detail": str(mo)[:300]})
    else:
        out["decision"] = {"status": st, "seconds": secs, "detail": str(d)[:300]}
    st3, un, _ = post("/admin/lab/v3/decision", {**body, "as_of": "2025-09-01", "n_paths": 300}, "unsupported")
    out["unsupported_data"] = {"status": st3, "result": un.get("status"), "has_number": "final_ltv" in un,
                               "reasons": sorted({x["code"] for i in un.get("instruments", []) for x in i.get("reasons", [])})}
    st4, ov, _ = post("/admin/lab/v3/decision", {**body, "liquidity": {"GTCO": 1e6}, "n_paths": 300}, "override")
    out["admissible_override_refused"] = {"status": st4, "detail": str(ov.get("detail", ""))[:160]}
    st5, hy, _ = post("/admin/lab/v3/decision", {**body, "as_of": "2025-09-01", "n_paths": 300,
                                                 "mode": "hypothetical_stress", "liquidity": {"GTCO": 2e6},
                                                 "options": {"frontier": False, "compare": False,
                                                             "recovery_validation": False, "comparators": False,
                                                             "independent_verification": False}}, "hypothetical")
    out["hypothetical_stress"] = {"status": st5, "label": hy.get("status"), "mode": hy.get("mode")}
    return out


if __name__ == "__main__":
    main()
