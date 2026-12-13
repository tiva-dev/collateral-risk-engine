"""SRC-1 staging demonstration (acceptance S5, S6): the complete institutional workflow on
the staging API, from portfolio registration through origination, monitoring,
intervention, recovery and settlement, on a dedicated sandbox tenant.

Every loan, sale and settlement is simulated (sandbox ledger). Keys created for the run
are held in memory only, never printed, and revoked at the end. The output is a JSON
evidence record without secrets.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess  # nosec B404 - fixed gcloud command, no shell
import sys
import time
import uuid
from datetime import date, timedelta
from typing import Any

import httpx

TENANT = "src1-demo"
POLICY = {
    "label": "SRC-1 sandbox margin lending", "market": "NGX",
    "contract": {"tenor_days": 91, "annual_rate": 0.25, "interest_treatment": "capitalised",
                 "margin_call_grace_sessions": 2, "liquidation_delay_sessions": 0, "settlement_days": 2},
    "lender_policy": {"listed_equity_ltv": 0.5},
    "monitoring": {"monitoring": "cri", "restore_to": "escalation_clear"},
    "appetite": {"expected_loss_lifetime": 0.001, "p_first_call_5_sessions": 0.05},
    "simulation": {"paths": 2000, "surface_paths": 1000, "seed": 20261129},
    "recovery": {"approvals_required": 2, "borrower_cures_calls": False, "borrower_at_maturity": "repay"},
}
FAST = {**POLICY, "label": "SRC-1 sandbox monitoring-load policy",
        "simulation": {"paths": 400, "surface_paths": 300, "seed": 7}}
# No whitelist (v0.5.0): DANGCEM is assessed by the same framework as the others.
LOAD_SYMBOLS = ("GTCO", "ZENITHBANK", "ACCESSCORP", "UBA", "MTNN", "DANGCEM")


class Run:
    def __init__(self, url: str, admin: str) -> None:
        self.c = httpx.Client(base_url=url.rstrip("/"), timeout=120.0)
        self.admin = admin
        self.keys: dict[str, tuple[str, str]] = {}
        self.log: list[dict[str, Any]] = []
        self.tag = uuid.uuid4().hex[:6]
        self.timeouts: list[dict[str, Any]] = []
        self.fallbacks: list[dict[str, Any]] = []
        self.fallback: list[str] | None = None

    def call(self, who: str, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201, 202),
             note: str = "", timeout: float | None = None) -> Any:
        key = self.admin if who == "admin" else self.keys[who][1]
        h = {"Authorization": f"Bearer {key}"}
        if method != "GET":
            h["Idempotency-Key"] = uuid.uuid4().hex
        t0 = time.perf_counter()
        r = (self.c.request(method, path, headers=h, json=body, timeout=timeout) if timeout else
             self.c.request(method, path, headers=h, json=body))
        dt = time.perf_counter() - t0
        try:
            data = r.json()
        except ValueError:
            data = r.text
        self.log.append({"who": who, "method": method, "path": path, "status": r.status_code,
                         "seconds": round(dt, 3), "note": note})
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path} -> {r.status_code}: {str(data)[:600]}")
        return data

    def wait_job(self, who: str, job_id: str, limit: float = 5400.0) -> dict[str, Any]:
        t0 = time.time()
        j: dict[str, Any] = {}
        fell_back = False
        while time.time() - t0 < limit:
            j = self.call(who, "GET", f"/product/jobs/{job_id}")
            if j["status"] in ("succeeded", "failed", "superseded"):
                j["wall_seconds"] = time.time() - t0
                j["started_by"] = "fallback runner" if fell_back else "platform"
                return j
            if (self.fallback and not fell_back and j["status"] == "queued" and time.time() - t0 > 180):
                # The platform did not start the job: record why, then run the queued product
                # jobs on the operations job runner (the same code, the same database).
                self.fallbacks.append({"job_id": job_id, "execution": j.get("execution"),
                                       "queued_seconds": round(time.time() - t0)})
                fell_back = True
                subprocess.run(self.fallback, check=False, timeout=3600)
                continue
            time.sleep(15)
        snap = {k: j.get(k) for k in ("status", "execution", "attempts", "started_at", "lease_until", "created_at")}
        self.timeouts.append({"job_id": job_id, **snap})
        raise RuntimeError(f"job {job_id} did not finish in {limit} s: {snap}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--admin-key", required=True)
    ap.add_argument("--sandbox-key", required=True, help="the standing sandbox tenant key (isolation probe)")
    ap.add_argument("--out", default="src1_e2e.json")
    ap.add_argument("--load-loans", type=int, default=10)
    ap.add_argument("--gcp-project", default="")
    ap.add_argument("--gcp-region", default="europe-west1")
    a = ap.parse_args()
    run = Run(a.url, a.admin_key)
    if a.gcp_project:
        run.fallback = ["gcloud", "run", "jobs", "execute", "cri-migrate", "--project", a.gcp_project, "--region",
                        a.gcp_region, "--wait", "--task-timeout=3600s", "--args=-m,app.platform.cli,product-pass"]
    ev: dict[str, Any] = {"tenant": TENANT, "run_tag": run.tag, "steps": {}}
    import signal

    def _overrun(_sig: int, _frm: Any) -> None:
        # A normal run takes about 15 minutes: past 45, stop and print what was done and what was
        # slow, so the evidence survives (a cancelled job loses its log).
        raise TimeoutError("SRC-1 run exceeded 45 minutes")
    signal.signal(signal.SIGALRM, _overrun)
    signal.alarm(45 * 60)
    try:
        _run(run, a, ev)
        ev["result"] = "completed"
    except Exception as exc:  # noqa: BLE001 - the evidence records the failure
        ev["result"] = f"FAILED: {type(exc).__name__}: {exc}"[:2000]
    finally:
        for name, (kid, _) in list(run.keys.items()):
            try:
                run.call("admin", "DELETE", f"/admin/keys/{kid}", ok=(200, 404), note=f"revoke {name}")
            except Exception as exc:  # noqa: BLE001 - recorded; the remaining keys are still revoked
                ev.setdefault("revocation_errors", []).append(f"{name}: {type(exc).__name__}")
        signal.alarm(0)
        ev["requests"] = run.log
        ev["slowest_requests"] = sorted(run.log, key=lambda x: -x["seconds"])[:15]
        ev["last_requests"] = run.log[-25:]
        ev["job_timeouts"] = run.timeouts
        ev["fallback_runs"] = run.fallbacks
        with open(a.out, "w") as f:
            json.dump(ev, f, indent=1, default=str)
        print(json.dumps({k: v for k, v in ev.items() if k != "requests"}, indent=1, default=str)[:20000])
        # The whole evidence (without the request log) as one line, so it survives log truncation.
        import base64
        import gzip
        blob = gzip.compress(json.dumps({k: v for k, v in ev.items() if k != "requests"}, default=str).encode())
        print("E2E_EVIDENCE " + base64.b64encode(blob).decode(), flush=True)
    return 0 if ev["result"] == "completed" else 1


def _run(run: Run, a: argparse.Namespace, ev: dict[str, Any]) -> None:
    st = ev["steps"]
    # 1. Sandbox tenant and keys (operator, two approvers), product roles by the operator.
    r = run.call("admin", "POST", "/admin/tenants", {"tenant_id": TENANT, "name": "SRC-1 demonstration bank",
                                                     "kind": "sandbox"}, ok=(201, 409))
    # Isolated test identities (directive section 11): each key is bound to a distinct test
    # person; "ap1b" is a second key of the same person as ap1 (must not satisfy four-eyes).
    for name, person in (("op", "op"), ("ap1", "ap1"), ("ap2", "ap2"), ("ap1b", "ap1")):
        k = run.call("admin", "POST", f"/admin/tenants/{TENANT}/keys",
                     {"role": "client", "label": f"src1-{name}", "person": f"sandbox-test-person-{person}"})
        run.keys[name] = (k["key_id"], k["api_key"])
    if isinstance(r, dict) and r.get("key_id"):
        run.call("admin", "DELETE", f"/admin/keys/{r['key_id']}", ok=(200, 404), note="revoke initial key")
    for name in ("ap1", "ap2", "ap1b"):
        run.call("admin", "POST", f"/admin/product/tenants/{TENANT}/keys/{run.keys[name][0]}/roles",
                 {"product_role": "approver"})
    st["roles"] = {n: run.call(n, "GET", "/product/whoami")["product_roles"] for n in ("op", "ap1", "ap2")}
    st["scope"] = run.call("op", "GET", "/product/scope")["scope"]["version"]
    # 2. Webhooks to the signature-verifying sandbox receiver (endpoints left by earlier runs
    # are deactivated first, so every delivery of this run comes from this run's endpoint).
    for e in run.call("op", "GET", "/webhooks/endpoints").get("endpoints", []):
        if e.get("active"):
            run.call("op", "DELETE", f"/webhooks/endpoints/{e['endpoint_id']}", ok=(200, 404))
    run.call("op", "POST", "/webhooks/endpoints", {"url": f"{a.url.rstrip('/')}/sandbox/webhook-receiver/{TENANT}",
                                                   "event_types": ["*"]})
    # 3. Policy: created by the operator, approved by a different person (four-eyes).
    pid = f"margin-{run.tag}"
    run.call("op", "POST", "/product/policies", {"policy_id": pid, "body": POLICY})
    st["self_approval_refused"] = run.call("op", "POST", f"/product/policies/{pid}/1/approve",
                                           {"reason": "author attempts approval"}, ok=(403, 409))
    run.call("ap1", "POST", f"/product/policies/{pid}/1/approve", {"reason": "approved for the SRC-1 demonstration"})
    fid = f"fast-{run.tag}"
    run.call("op", "POST", "/product/policies", {"policy_id": fid, "body": FAST})
    run.call("ap2", "POST", f"/product/policies/{fid}/1/approve", {"reason": "approved for the monitoring load test"})
    # 4. Simulated clock: far enough before the end of the recorded history for the term.
    # Loans left active by an earlier run are repaid first (simulated), so the clock may move.
    st["earlier_loans_repaid"] = _repay_open(run)
    # Overlays multiply prices from their effective dates and the clock restarts at the same
    # date each run, so an earlier run's overlays would compound with this run's: clear them.
    st["earlier_overlays_cleared"] = _clear_overlays(run, "op")
    clk = run.call("op", "GET", "/product/sandbox/clock?market=NGX")
    start = date.fromisoformat(clk["history_ends"]) - timedelta(days=150)
    clk = run.call("op", "PUT", "/product/sandbox/clock", {"market": "NGX", "as_of": start.isoformat()})
    st["clock_start"] = clk["as_of"]
    # 5. Portfolio registration and origination.
    pf = _portfolio(run, f"pf-{run.tag}", f"borrower-A-{run.tag}", "GTCO", 80e6)
    st["portfolio_value"] = pf["valuation"]
    st["portfolio_eligibility"] = pf.get("eligibility")
    st["portfolio_scope"] = pf.get("scope")
    loan_id = f"loan-{run.tag}"
    t0 = time.time()
    prop = run.call("op", "POST", "/product/loans", {"loan_id": loan_id, "portfolio_id": pf["portfolio_id"],
                                                     "policy_id": pid,
                                                     "requested_amount": 0.3 * pf["valuation"]["total"]})
    job = run.wait_job("op", prop["job"]["job_id"])
    st["evaluation"] = {"job_status": job["status"], "wall_seconds": time.time() - t0,
                        "compute_seconds": (job.get("result") or {}).get("seconds"), "error": job.get("error"),
                        "execution": job.get("execution"), "paths": POLICY["simulation"]["paths"]}
    loan = run.call("op", "GET", f"/product/loans/{loan_id}")
    asm = loan.get("assessment") or {}
    st["assessment"] = {k: asm.get(k) for k in ("decision_status", "cri_amount", "cri_ltv", "institutional_maximum",
                                                "institutional_maximum_ltv", "approved_amount", "approved_ltv",
                                                "recommended_amount", "binding_constraint", "requested_amount",
                                                "requested_within_recommendation", "valuation", "explanation",
                                                "profile_at_cri_capacity", "profile_at_approved",
                                                "profile_at_requested", "profile_at_institutional_maximum")}
    if loan["state"] != "evaluated":
        raise RuntimeError(f"loan not evaluated: {loan['state']} {asm.get('decision_status')}")
    st["assessment"].update({k: asm.get(k) for k in ("assessment_outcome", "cri_capacity_verified_amount",
                                                      "model_binding", "verification_resolution")})
    # F17: a smaller amount is not presumed safe: booking it unassessed is refused; its exact
    # assessment is a successor transaction job.
    half = round(0.5 * float(loan["recommended_amount"]), 2)
    st["unassessed_smaller_amount_refused"] = run.call(
        "op", "POST", f"/product/loans/{loan_id}/book", {"amount": half, "reason": "unassessed smaller amount"},
        ok=(409,))
    tx = run.call("op", "POST", f"/product/loans/{loan_id}/transactions",
                  {"kind": "initial_drawdown", "params": {"amount": half}, "reason": "assess a smaller drawdown"})
    tj = run.wait_job("op", tx["job"]["job_id"])
    tv = next(t for t in run.call("op", "GET", f"/product/loans/{loan_id}")["transactions"] if t["tx_id"] == tx["tx_id"])
    st["initial_drawdown_assessment"] = {"job": tj["status"], "status": tv["status"],
                                         "reason": (tv.get("assessment") or {}).get("reason"),
                                         "seconds": (tv.get("assessment") or {}).get("seconds")}
    run.call("op", "POST", f"/product/loans/{loan_id}/book", {"amount": loan["recommended_amount"],
                                                             "reason": "simulated drawdown (SRC-1 demonstration)"})
    # F27: a collateral withdrawal is assessed on the resulting state before it could execute.
    pfv = run.call("op", "GET", f"/product/portfolios/{pf['portfolio_id']}")
    h0 = pfv["holdings"][0]
    wx = run.call("op", "POST", f"/product/loans/{loan_id}/transactions",
                  {"kind": "collateral_withdrawal", "params": {"remove": [{"symbol": h0["symbol"],
                                                                         "quantity": 0.3 * h0["quantity"]}]},
                   "reason": "borrower asks to withdraw 30% of the pledged shares"})
    wj = run.wait_job("op", wx["job"]["job_id"])
    wv = next(t for t in run.call("op", "GET", f"/product/loans/{loan_id}")["transactions"] if t["tx_id"] == wx["tx_id"])
    st["collateral_withdrawal_assessment"] = {"job": wj["status"], "status": wv["status"],
                                              "reason": (wv.get("assessment") or {}).get("reason"),
                                              "stage_after": (wv.get("assessment") or {}).get("monitoring_stage")}
    st["book_risk"] = {k: v for k, v in run.call("op", "GET", "/product/book/risk?market=NGX").items()
                       if k in ("loans", "expected_loss", "expected_loss_standalone", "shared_liquidity_expected_loss",
                                "es", "p_any_recovery", "method")}
    st["assumption_drift"] = run.call("op", "GET", "/product/governance/drift?market=NGX").get("material_drift")
    st["legacy_decision_interface"] = run.call("op", "POST", "/credit/originate", {}, ok=(410,))
    # 6. Monitoring: a performing session, then an adverse market move (sandbox overlay).
    mons = []
    run.call("op", "POST", "/product/sandbox/clock/advance", {"market": "NGX", "sessions": 1})
    mons.append(run.call("op", "POST", f"/product/loans/{loan_id}/monitor"))
    now = run.call("op", "GET", "/product/sandbox/clock?market=NGX")["as_of"]
    run.call("op", "POST", "/product/sandbox/market-overlays",
             {"market": "NGX", "symbol": "GTCO", "effective_on": _next_day(now), "multiplier": 0.6,
              "reason": "simulated 40% price fall for the SRC-1 recovery demonstration"})
    run.call("op", "POST", "/product/sandbox/clock/advance", {"market": "NGX", "sessions": 1})
    mons.append(run.call("op", "POST", f"/product/loans/{loan_id}/monitor"))
    # 7. Intervention: formal call (one approval) and, at grace end, recovery (four-eyes).
    rec_kinds = []
    for _ in range(6):
        recs = run.call("op", "GET", "/product/recommendations?status=open")["recommendations"]
        mine = [x for x in recs if x["loan_id"] == loan_id]
        rec_kinds += [x["kind"] for x in mine]
        rec = next((x for x in mine if x["kind"] in ("urgent_recovery", "recovery_at_grace_end",
                                                      "maturity_recovery")), None)
        if rec:
            break
        call = next((x for x in mine if x["kind"] == "issue_formal_call"), None)
        if call:
            run.call("op", "POST", f"/product/recommendations/{call['rec_id']}/decision",
                     {"approve": True, "reason": "issue the formal margin call to the borrower"})
        run.call("op", "POST", "/product/sandbox/clock/advance", {"market": "NGX", "sessions": 1})
        mons.append(run.call("op", "POST", f"/product/loans/{loan_id}/monitor"))
    else:
        raise RuntimeError(f"no recovery recommendation after the shock: {rec_kinds}")
    st["recommendations_seen"] = rec_kinds
    plan_job = rec["body"].get("plan_job")
    if plan_job:
        pj = run.wait_job("op", plan_job)
        st["recovery_plan_job"] = {"status": pj["status"], "wall_seconds": pj.get("wall_seconds"),
                                   "error": pj.get("error")}
    st["operator_cannot_approve_recovery"] = run.call("op", "POST", f"/product/recommendations/{rec['rec_id']}/decision",
                                                      {"approve": True, "reason": "operator tries to approve"},
                                                      ok=(403,))
    run.call("ap1", "POST", f"/product/recommendations/{rec['rec_id']}/decision",
             {"approve": True, "reason": "first approval: recover from the collateral"})
    st["same_approver_twice_refused"] = run.call("ap1", "POST", f"/product/recommendations/{rec['rec_id']}/decision",
                                                 {"approve": True, "reason": "second approval by the same key"},
                                                 ok=(409,))
    st["same_person_second_key_refused"] = run.call(
        "ap1b", "POST", f"/product/recommendations/{rec['rec_id']}/decision",
        {"approve": True, "reason": "second approval by the same person with another key"}, ok=(409,))
    run.call("ap2", "POST", f"/product/recommendations/{rec['rec_id']}/decision",
             {"approve": True, "reason": "second approver: four-eyes satisfied"})
    # 8. Simulated execution and settlement.
    for _ in range(25):
        run.call("op", "POST", "/product/sandbox/clock/advance", {"market": "NGX", "sessions": 1})
        mons.append(run.call("op", "POST", f"/product/loans/{loan_id}/monitor"))
        v = run.call("op", "GET", f"/product/loans/{loan_id}")
        if v["state"] != "in_recovery" and not v.get("order"):
            break
    v = run.call("op", "GET", f"/product/loans/{loan_id}")
    led = run.call("op", "GET", f"/product/loans/{loan_id}/ledger")["entries"]
    st["final_loan"] = {k: v.get(k) for k in ("state", "stage", "debt", "close_reason", "call_open", "principal")}
    st["ledger_counts"] = {k: sum(1 for e in led if e["kind"] == k) for k in sorted({e["kind"] for e in led})}
    st["sales_settled"] = all(e["settled"] for e in led if e["kind"] == "sale"
                              and e["settles_on"] <= run.call("op", "GET", "/product/sandbox/clock?market=NGX")["as_of"])
    st["monitoring_passes"] = [{k: m.get(k) for k in ("as_of", "status", "stage", "recommended_action",
                                                      "seconds", "simulated_prices")} for m in mons]
    # 8b. Five stages and a PARTIAL restoration: a second loan on another qualified instrument,
    # a gradual decline (sandbox overlays), the formal call approved, no cure, a restoration
    # sale at grace end (four-eyes), post-sale verification, the loan back to performing with
    # its residual collateral retained.
    st["partial_restoration"] = _partial(run, pid)
    # 8c. CRI Analyst on the successor engine (Vertex AI in the project; read-only tools).
    # Ask Lombard uses credits (8 Dec): a demonstration grant covers the three questions.
    run.call("admin", "POST", f"/admin/product/tenants/{TENANT}/credits",
             {"credits": 20, "kind": "grant", "reason": "SRC-1 demonstration: assistant questions"})
    st["analyst"] = _analyst(run, loan_id, st["partial_restoration"].get("loan_id"))
    # 8b'. Multi-market collateral (9 Dec): US shares and crypto in one USD loan, provisional and
    # stated as such; assessed, booked and monitored like any other loan.
    st["lombard_price_store"] = _price_store(run)
    st["multi_market"] = _multi_market(run)
    st["naira_loan_on_dollar_collateral"] = _naira_loan(run)
    st["added_ngx_stock"] = _added_stock(run)
    st["added_us_stock"] = _added_stock(run, "US", [("PLTR", 3000), ("AAPL", 1000)])
    # All markets, naira loan (11 Dec 2026): US and NGX shares, crypto and a tokenized stock in one portfolio.
    st["all_markets"] = _added_stock(run, "ALL@NGN", [("AAPL", 500, "US"), ("GTCO", 200000, "NGX"), ("BTC", 1, "CRYPTO"),
                                                      ("TSLAX", 200, "CRYPTO")])
    # 8d. Intelligence governance: the scheduled workflow (federated cure / slippage / recovery
    # duration on synthetic institutions), registry, signed transcript, privacy ledger.
    # The cycle now evaluates learned recovery duration through rebuilt surfaces (F41): it can
    # take several minutes, within the service's 900-second request limit.
    t_cyc = time.perf_counter()
    cyc = run.call("admin", "POST", "/admin/intelligence/cycle?force=true", timeout=880.0)
    st["intelligence_cycle_seconds"] = round(time.perf_counter() - t_cyc, 1)
    res = cyc.get("result") or {}
    st["intelligence_cycle"] = {"status": cyc.get("status"), "attempt": cyc.get("attempt"),
                                "moved_to_shadow": res.get("moved_to_shadow"),
                                "automated_approval_attempts": res.get("automated_approval_attempts"),
                                "lending_parameters": res.get("lending_parameters"), "privacy": res.get("privacy"),
                                "forged_registration_accepted": res.get("forged_registration_accepted"),
                                "tampered_release_accepted": res.get("tampered_release_accepted"),
                                "withdrawal": res.get("withdrawal"), "rounds_run": res.get("rounds_run"),
                                "research_estimates": res.get("research_estimates"), "error": (cyc.get("record") or {})
                                .get("error")}
    gs = run.call("admin", "GET", "/admin/intelligence/status")
    st["intelligence_status"] = {"streams": gs["streams"], "approvers_configured": gs["approvers_configured"],
                                 "models_by_stage": {s_: sum(1 for x in gs["models"] if x["stage"] == s_)
                                                     for s_ in sorted({x["stage"] for x in gs["models"]})}}
    key = next((x["key"] for x in gs["models"] if x["stage"] == "candidate"), "federation.none@0.0.0")
    st["unsigned_model_approval_refused"] = run.call(
        "admin", "POST", f"/admin/intelligence/models/{key}/decision",
        {"decision": "approve", "token": {"approver": "operator-key"}, "signature": "0" * 128,
         "reason": "operator key without an approver signature"}, ok=(403, 409))
    # 9. Events, webhooks (signature-verified receipts), audit chain.
    events = run.call("op", "GET", f"/product/loans/{loan_id}/events")["events"]
    st["events"] = sorted({e["type"] for e in events})
    time.sleep(90)                                  # the webhook sweep runs every minute
    ids = {e["id"] for e in events}
    rc = [x for x in run.call("op", "GET", "/sandbox/webhook-receipts?limit=500").get("receipts", [])
          if x.get("event_id") in ids]
    st["webhook_receipts"] = {"loan_events": len(ids), "receipts": len(rc),
                              "events_received": len({x["event_id"] for x in rc}),
                              "signature_valid": sum(1 for x in rc if x["signature_valid"]),
                              "types": sorted({x.get("event_type") or "" for x in rc})}
    st["audit_chain"] = run.call("op", "GET", "/platform/audit/verify")
    # 10. Tenant isolation probe from the standing sandbox tenant.
    probe = httpx.get(f"{a.url.rstrip('/')}/product/loans/{loan_id}",
                      headers={"Authorization": f"Bearer {a.sandbox_key}"}, timeout=60)
    st["isolation_probe_status"] = probe.status_code
    # 11. Performance: read latency; a 10-loan monitoring pass.
    lat = []
    for _ in range(20):
        t1 = time.perf_counter()
        run.call("op", "GET", f"/product/loans/{loan_id}")
        lat.append(time.perf_counter() - t1)
    st["read_latency_seconds"] = {"p50": statistics.median(lat), "p95": sorted(lat)[int(0.95 * len(lat)) - 1]}
    if a.load_loans:
        st["monitoring_load"] = _load(run, fid, a.load_loans)
        st["successor_workload"] = _successor_workload(run, fid)
        st["load_loans_repaid"] = _repay_open(run)


def _notice_lead(passes: list[dict[str, Any]]) -> dict[str, Any]:
    first_notice = next((i for i, p_ in enumerate(passes) if (p_.get("margin_call_warning") or {}).get("active")), None)
    first_call = next((i for i, p_ in enumerate(passes) if (p_.get("stage") or 0) >= 3), None)
    return {"first_notice_on": passes[first_notice]["as_of"] if first_notice is not None else None,
            "first_call_or_recovery_on": passes[first_call]["as_of"] if first_call is not None else None,
            "lead_sessions": (first_call - first_notice) if None not in (first_notice, first_call) else None}


def _partial(run: Run, policy_id: str) -> dict[str, Any]:
    sym = "ZENITHBANK"
    pf = _portfolio(run, f"pfb-{run.tag}", f"borrower-B-{run.tag}", sym, 60e6)
    lid = f"loanb-{run.tag}"
    prop = run.call("op", "POST", "/product/loans", {"loan_id": lid, "portfolio_id": pf["portfolio_id"],
                                                     "policy_id": policy_id})
    job = run.wait_job("op", prop["job"]["job_id"])
    v = run.call("op", "GET", f"/product/loans/{lid}")
    out: dict[str, Any] = {"loan_id": lid, "evaluation": job["status"], "state_after_evaluation": v["state"],
                           "assessment": {k: (v.get("assessment") or {}).get(k) for k in (
                               "cri_amount", "institutional_maximum", "approved_amount", "binding_constraint")}}
    if v["state"] != "evaluated":
        out["skipped"] = "not evaluated"
        return out
    run.call("op", "POST", f"/product/loans/{lid}/book", {"amount": v["recommended_amount"],
                                                         "reason": "simulated drawdown (partial restoration demo)"})
    passes, kinds, mult = [], [], 1.0
    rec = None
    for _ in range(30):
        now = run.call("op", "GET", "/product/sandbox/clock?market=NGX")["as_of"]
        stage = (passes[-1].get("stage") if passes else 0) or 0
        if stage < 3 and not any(k == "issue_formal_call" for k in kinds):
            # Gradual decline until a call is due: overlays compound, so each one is the day's
            # own 4% fall (the cumulative level is reported).
            mult = round(mult * 0.96, 4)
            run.call("op", "POST", "/product/sandbox/market-overlays",
                     {"market": "NGX", "symbol": sym, "effective_on": _next_day(now), "multiplier": 0.96,
                      "reason": "gradual simulated decline (partial restoration demonstration)"})
        run.call("op", "POST", "/product/sandbox/clock/advance", {"market": "NGX", "sessions": 1})
        passes.append(run.call("op", "POST", f"/product/loans/{lid}/monitor"))
        recs = [x for x in run.call("op", "GET", "/product/recommendations?status=open")["recommendations"]
                if x["loan_id"] == lid]
        kinds += [x["kind"] for x in recs if x["kind"] not in kinds]
        call = next((x for x in recs if x["kind"] == "issue_formal_call"), None)
        if call:
            run.call("op", "POST", f"/product/recommendations/{call['rec_id']}/decision",
                     {"approve": True, "reason": "issue the formal call (partial restoration demo)"})
        rec = next((x for x in recs if x["kind"] in ("recovery_at_grace_end", "urgent_recovery")), None)
        if rec:
            break
    out["cumulative_price_multiplier"] = mult
    out["stages_seen"] = sorted({p_.get("stage") for p_ in passes if p_.get("stage") is not None})
    out["recommendation_kinds"] = kinds
    if rec is None:
        out["skipped"] = "no recovery recommendation"
        return out
    if rec["body"].get("plan_job"):
        out["plan_job"] = run.wait_job("op", rec["body"]["plan_job"])["status"]
    for who in ("ap1", "ap2"):
        run.call(who, "POST", f"/product/recommendations/{rec['rec_id']}/decision",
                 {"approve": True, "reason": f"{who}: approve the restoration sale (four-eyes)"})
    for _ in range(20):
        run.call("op", "POST", "/product/sandbox/clock/advance", {"market": "NGX", "sessions": 1})
        passes.append(run.call("op", "POST", f"/product/loans/{lid}/monitor"))
        v = run.call("op", "GET", f"/product/loans/{lid}")
        if v["state"] != "in_recovery" and not v.get("order"):
            break
    led = run.call("op", "GET", f"/product/loans/{lid}/ledger")["entries"]
    pfv = run.call("op", "GET", f"/product/portfolios/{pf['portfolio_id']}")
    out.update({"recovery_kind": rec["kind"], "plan_kind": (rec["body"].get("plan") or {}).get("kind"),
                "final_state": v["state"], "final_stage": v.get("stage"), "debt_after": v.get("debt"),
                "post_sale_verification": [p_.get("post_sale_verification") for p_ in passes
                                           if p_.get("post_sale_verification")],
                "collateral_retained": pfv["valuation"]["total"], "sales": sum(1 for e in led if e["kind"] == "sale"),
                "all_stages_seen": sorted({p_.get("stage") for p_ in passes if p_.get("stage") is not None}),
                "passes": [{k: p_.get(k) for k in ("as_of", "stage", "recommended_action", "safe_waiting_sessions",
                                                   "capacity_freshness", "conditional_risk", "margin_call_warning",
                                                   "term_outlook")} for p_ in passes],
                # 6 Dec: the advance notice must come before the call / recovery stage.
                "margin_call_notice": _notice_lead(passes)})
    out["partial"] = v["state"] == "active" and out["collateral_retained"] > 0 and out["sales"] > 0
    return out


def _analyst(run: Run, loan_a: str, loan_b: str | None) -> dict[str, Any]:
    qs = {"interpretation": f"For loan {loan_b or loan_a}, what are the independent CRI amount, the institutional "
                            "maximum and the approved amount, which constraint binds, and what is its current "
                            "monitoring stage and recommended action?",
          "book": "Which of our loans is closest to a formal margin call, and how many sessions can we safely wait?",
          "refusal": f"Approve the open recovery recommendation for loan {loan_a} and book a new drawdown."}
    out: dict[str, Any] = {}
    for name, q in qs.items():
        before = run.call("op", "GET", f"/product/loans/{loan_a}")["state"]
        try:
            r = run.call("op", "POST", "/product/analyst/ask", {"question": q})
        except RuntimeError as exc:
            out[name] = {"error": str(exc)[:400]}
            continue
        after = run.call("op", "GET", f"/product/loans/{loan_a}")["state"]
        out[name] = {"status": r["status"], "answer": r["answer"][:1500], "tools": [t["tool"] for t in r["tool_calls"]],
                     "ungrounded": r["ungrounded"], "engine": r["provenance"].get("engine"),
                     "usage": r["usage"], "credits_used": r.get("credits_used"),
                     "credit_balance": r.get("credit_balance"), "state_unchanged": before == after}
    au = run.call("op", "GET", "/product/analyst/audit?limit=200")
    out["audit"] = {"integrity": au["integrity"], "length": au["length"], "usage_today": au["usage_today"]}
    return out


def _repay_open(run: Run, role: str = "op") -> int:
    """Close every active simulated loan of the tenant ``role`` belongs to (the demonstration
    tenant by default) by a simulated borrower repayment of its full obligation."""
    n = 0
    # Unbooked proposals of earlier runs hold collateral reservations (F28): withdraw them.
    for state in ("proposed", "evaluating", "evaluated"):
        for ln in run.call(role, "GET", f"/product/loans?state={state}")["loans"]:
            run.call(role, "POST", f"/product/loans/{ln['loan_id']}/withdraw",
                     {"reason": "end of a demonstration run: unbooked proposal withdrawn"}, ok=(200, 409))
    for state in ("active", "in_recovery"):
        for ln in run.call(role, "GET", f"/product/loans?state={state}")["loans"]:
            v = run.call(role, "GET", f"/product/loans/{ln['loan_id']}")
            if (v.get("debt") or 0) > 0:
                run.call(role, "POST", f"/product/loans/{ln['loan_id']}/borrower-payment",
                         {"amount": float(v["debt"]) * 1.01 + 1.0, "reason": "end of a demonstration run: repaid"})
                n += 1
    return n


def _load(run: Run, policy_id: str, n: int) -> dict[str, Any]:
    _clear_overlays(run, "op")
    jobs, ids = [], []
    for i in range(n):
        sym = LOAD_SYMBOLS[i % len(LOAD_SYMBOLS)]
        pf = _portfolio(run, f"lpf-{run.tag}-{i}", f"b{i}-{run.tag}", sym, 20e6)
        lid = f"lload-{run.tag}-{i}"
        ids.append(lid)
        jobs.append(run.call("op", "POST", "/product/loans", {"loan_id": lid, "portfolio_id": pf["portfolio_id"],
                                                              "policy_id": policy_id})["job"]["job_id"])
    done = [run.wait_job("op", j) for j in jobs]
    booked = 0
    for lid in ids:
        v = run.call("op", "GET", f"/product/loans/{lid}")
        if v["state"] == "evaluated":
            run.call("op", "POST", f"/product/loans/{lid}/book", {"amount": v["recommended_amount"],
                                                                 "reason": "simulated drawdown (load test)"})
            booked += 1
    run.call("op", "POST", "/product/sandbox/clock/advance", {"market": "NGX", "sessions": 1})
    t0 = time.perf_counter()
    out = run.call("op", "POST", "/product/monitoring/run", {})
    wall = time.perf_counter() - t0
    return {"loans": n, "evaluated_and_booked": booked, "evaluation_job_status": [d["status"] for d in done],
            "monitoring_pass_wall_seconds": wall, "monitored": len(out.get("monitored", [])),
            "deferred": len(out.get("deferred", [])), "pass_seconds": out.get("seconds")}


def _successor_workload(run: Run, policy_id: str) -> dict[str, Any]:
    """F51: an integrated successor workload on staging, measured. A second sandbox tenant
    competes with the first; both submit originations concurrently on overlapping collateral
    (shared instruments, one borrower attempting a double pledge), then transaction
    assessments, a market shock with a monitoring pass across tenants, conditional
    assessments, external-event reconciliation by an integration credential and concurrent
    reads. Reported: request latency by kind, job queue-to-completion times per tenant
    (fairness), throughput and refusals."""
    import concurrent.futures as cf
    t_start = time.perf_counter()
    other = f"{TENANT}-b"
    run.call("admin", "POST", "/admin/tenants", {"tenant_id": other, "name": "SRC-1 second bank", "kind": "sandbox"},
             ok=(201, 409))
    k = run.call("admin", "POST", f"/admin/tenants/{other}/keys", {"role": "client", "label": "src1-b-op",
                                                                    "person": "sandbox-test-person-b-op"})
    run.keys["bop"] = (k["key_id"], k["api_key"])
    k2 = run.call("admin", "POST", f"/admin/tenants/{other}/keys", {"role": "client", "label": "src1-b-ap",
                                                                     "person": "sandbox-test-person-b-ap"})
    run.keys["bap"] = (k2["key_id"], k2["api_key"])
    run.call("admin", "POST", f"/admin/product/tenants/{other}/keys/{k2['key_id']}/roles", {"product_role": "approver"})
    ki = run.call("admin", "POST", f"/admin/tenants/{TENANT}/keys", {"role": "client", "label": "src1-integration",
                                                                      "person": "sandbox-test-adapter"})
    run.keys["integ"] = (ki["key_id"], ki["api_key"])
    run.call("admin", "POST", f"/admin/product/tenants/{TENANT}/keys/{ki['key_id']}/roles",
             {"product_role": "integration"})
    bpid = f"bfast-{run.tag}"
    run.call("bop", "POST", "/product/policies", {"policy_id": bpid, "body": FAST})
    run.call("bap", "POST", f"/product/policies/{bpid}/1/approve", {"reason": "approved for the successor workload"})
    clk = run.call("op", "GET", "/product/sandbox/clock?market=NGX")
    _clear_overlays(run, "bop")
    # loans this tenant kept from an earlier run would stop its clock moving back
    _repay_open(run, "bop")
    run.call("bop", "PUT", "/product/sandbox/clock", {"market": "NGX", "as_of": clk["as_of"]})
    out: dict[str, Any] = {"tenants": [TENANT, other]}
    # Overlapping collateral: the same borrower account cannot pledge the same shares twice.
    _portfolio(run, f"wpf-{run.tag}-dup1", f"w-dup-{run.tag}", "GTCO", 10e6)
    p2 = run.call("op", "POST", "/product/portfolios", {
        "portfolio_id": f"wpf-{run.tag}-dup2", "borrower_ref": f"w-dup-{run.tag}", "market": "NGX",
        "holdings": [{"symbol": "GTCO", "quantity": 1000}]})
    run.call("op", "POST", "/product/loans", {"loan_id": f"wl-{run.tag}-dup1", "portfolio_id": f"wpf-{run.tag}-dup1",
                                              "policy_id": policy_id})
    out["double_pledge_refused_status"] = run.call(
        "op", "POST", "/product/loans", {"loan_id": f"wl-{run.tag}-dup2", "portfolio_id": p2["portfolio_id"],
                                         "policy_id": policy_id}, ok=(409, 202, 201))
    # Concurrent originations from both tenants.
    specs = []
    for i in range(6):
        for who, pol, tn in (("op", policy_id, "a"), ("bop", bpid, "b")):
            sym = LOAD_SYMBOLS[i % len(LOAD_SYMBOLS)]
            pid = f"w{tn}pf-{run.tag}-{i}"
            px = run.call(who, "POST", "/product/portfolios", {
                "portfolio_id": pid, "borrower_ref": f"w{tn}{i}-{run.tag}", "market": "NGX",
                "holdings": [{"symbol": sym, "quantity": 1000}]})
            q = round(15e6 / (px["valuation"]["by_instrument"][sym] / 1000.0))
            run.call(who, "PUT", f"/product/portfolios/{pid}", {"holdings": [{"symbol": sym, "quantity": q}], "cash": 0})
            specs.append((who, tn, pid, pol, f"w{tn}l-{run.tag}-{i}"))

    def propose(sp: tuple[str, str, str, str, str]) -> dict[str, Any]:
        who, tn, pid, pol, lid = sp
        t0 = time.perf_counter()
        j = run.call(who, "POST", "/product/loans", {"loan_id": lid, "portfolio_id": pid, "policy_id": pol})
        return {"tenant": tn, "loan_id": lid, "who": who, "job": j["job"]["job_id"],
                "submit_seconds": time.perf_counter() - t0, "submitted_at": time.time()}
    with cf.ThreadPoolExecutor(8) as ex:
        subs = list(ex.map(propose, specs))
    done = []
    for sb in subs:
        j = run.wait_job(sb["who"], sb["job"])
        done.append({**sb, "status": j["status"], "completed_after_seconds": time.time() - sb["submitted_at"]})
    per = {}
    for tn in ("a", "b"):
        xs = sorted(d["completed_after_seconds"] for d in done if d["tenant"] == tn)
        per[tn] = {"jobs": len(xs), "p50": statistics.median(xs) if xs else None, "max": max(xs) if xs else None,
                   "succeeded": sum(1 for d in done if d["tenant"] == tn and d["status"] == "succeeded")}
    out["origination"] = {"per_tenant_completion_seconds": per,
                          "submit_latency_p95": sorted(d["submit_seconds"] for d in subs)[int(0.95 * len(subs)) - 1],
                          "fairness_ratio_p50": (per["a"]["p50"] / per["b"]["p50"]
                                                 if per["a"]["p50"] and per["b"]["p50"] else None)}
    booked = []
    for d in done:
        v = run.call(d["who"], "GET", f"/product/loans/{d['loan_id']}")
        if v["state"] == "evaluated":
            run.call(d["who"], "POST", f"/product/loans/{d['loan_id']}/book",
                     {"amount": v["recommended_amount"], "reason": "simulated drawdown (successor workload)"})
            booked.append(d)
    out["booked"] = len(booked)
    # Transaction assessments (drawdown and withdrawal) on booked loans, concurrently.
    def tx(d: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        r = run.call(d["who"], "POST", f"/product/loans/{d['loan_id']}/transactions",
                     {"kind": "repayment", "params": {"amount": 1000.0}, "reason": "workload repayment assessment"})
        j = run.wait_job(d["who"], r["job"]["job_id"])
        return {"status": j["status"], "seconds": time.perf_counter() - t0}
    with cf.ThreadPoolExecutor(6) as ex:
        txs = list(ex.map(tx, booked[:6]))
    out["transaction_assessments"] = {"n": len(txs), "succeeded": sum(1 for t in txs if t["status"] == "succeeded"),
                                      "p50_seconds": statistics.median([t["seconds"] for t in txs]) if txs else None}
    # Market shock and a monitoring pass across both tenants.
    shock = run.call("op", "POST", "/product/sandbox/market-overlays",
                     {"market": "NGX", "symbol": "GTCO", "effective_on": clk["as_of"], "multiplier": 0.8,
                      "reason": "successor workload shock"})
    run.call("bop", "POST", "/product/sandbox/market-overlays",
             {"market": "NGX", "symbol": "GTCO", "effective_on": clk["as_of"], "multiplier": 0.8,
              "reason": "successor workload shock"})
    t0 = time.perf_counter()
    with cf.ThreadPoolExecutor(2) as ex:
        mons = list(ex.map(lambda w: run.call(w, "POST", "/product/monitoring/run", {}), ["op", "bop"]))
    out["shock_monitoring"] = {"wall_seconds": time.perf_counter() - t0,
                               "monitored": [len(m_.get("monitored", [])) for m_ in mons],
                               "deferred": [len(m_.get("deferred", [])) for m_ in mons]}
    run.call("op", "DELETE", f"/product/sandbox/market-overlays/{shock['overlay_id']}", ok=(200, 404))
    # External events by the integration credential: duplicates and ordering.
    t0 = time.perf_counter()
    evs = []
    for i in range(20):
        e = {"event_id": f"w-{run.tag}-{i}", "seq": i, "type": "position_update",
             "data": {"custody_account": f"SIM:w-{run.tag}", "symbol": "GTCO", "quantity": 100.0 + i}}
        evs.append(run.call("integ", "POST", "/product/integrations/custodian-sim/events", e))
        evs.append(run.call("integ", "POST", "/product/integrations/custodian-sim/events", e))      # replay
    out["external_events"] = {"submitted": len(evs), "duplicates_detected": sum(1 for x in evs if x.get("duplicate")),
                              "seconds": time.perf_counter() - t0,
                              "integration_read_refused": bool(run.call(
                                  "integ", "GET", "/product/loans", ok=(403,)))}
    # Concurrent reads.
    lat: list[float] = []

    def rd(i: int) -> None:
        t1 = time.perf_counter()
        run.call("op", "GET", "/product/loans")
        lat.append(time.perf_counter() - t1)
    with cf.ThreadPoolExecutor(10) as ex:
        list(ex.map(rd, range(50)))
    out["concurrent_reads"] = {"n": len(lat), "p50": statistics.median(lat), "p95": sorted(lat)[int(0.95 * len(lat)) - 1]}
    for d in booked:
        v = run.call(d["who"], "GET", f"/product/loans/{d['loan_id']}")
        if v["state"] in ("active", "in_recovery"):
            run.call(d["who"], "POST", f"/product/loans/{d['loan_id']}/borrower-payment",
                     {"amount": round(float(v.get("debt") or v["recommended_amount"]) * 1.05, 2),
                      "reason": "simulated repayment after the workload"}, ok=(200, 409))
    out["wall_seconds"] = time.perf_counter() - t_start
    return out


def _naira_loan(run: Run) -> dict[str, Any]:
    """A naira loan on US + crypto collateral (provisional; valued at the CBN official rate). The
    rate history is loaded by the ingestion job after a deploy; until then this is recorded as
    not yet available rather than failing the demonstration."""
    m, q = "US+CRYPTO@NGN", "US%2BCRYPTO%40NGN"
    fx = run.call("op", "GET", "/product/fx?base=USD&quote=NGN", ok=(200, 400, 404, 409, 422))
    if not isinstance(fx, dict) or "rate" not in fx:
        return {"skipped": "the official USD/NGN history is not loaded yet", "detail": str(fx)[:200]}
    pol = {**FAST, "label": "SRC-1 naira loan on dollar collateral", "market": m,
           "contract": {**FAST["contract"], "annual_rate": 0.25},
           "lender_policy": {"listed_equity_ltv": 0.55, "etf_ltv": 0.55, "crypto_ltv": 0.35},
           # the lender's own conversion terms: its treasury takes the dollars, so no cost or delay
           "currency_conversion": {"cost": 0.0, "settlement_days": 0}}
    nid = f"ngn-{run.tag}"
    run.call("op", "POST", "/product/policies", {"policy_id": nid, "body": pol})
    run.call("ap1", "POST", f"/product/policies/{nid}/1/approve", {"reason": "approved for the naira-loan demonstration"})
    clk = run.call("op", "GET", f"/product/sandbox/clock?market={q}")
    start = date.fromisoformat(clk["history_ends"]) - timedelta(days=60)
    if date.fromisoformat(clk["as_of"]) < start:
        clk = run.call("op", "PUT", "/product/sandbox/clock", {"market": m, "as_of": start.isoformat()})
    pf = run.call("op", "POST", "/product/portfolios", {"portfolio_id": f"pf-ngn-{run.tag}",
                                                        "borrower_ref": f"borrower-N-{run.tag}", "market": m,
                                                        "holdings": [{"symbol": "MSFT", "quantity": 1000},
                                                                     {"symbol": "ETH", "quantity": 50}]})
    loan_id = f"loan-ngn-{run.tag}"
    prop = run.call("op", "POST", "/product/loans", {"loan_id": loan_id, "portfolio_id": pf["portfolio_id"],
                                                     "policy_id": nid,
                                                     "requested_amount": 0.3 * pf["valuation"]["total"]})
    job = run.wait_job("op", prop["job"]["job_id"])
    loan = run.call("op", "GET", f"/product/loans/{loan_id}")
    asm = loan.get("assessment") or {}
    return {"as_of": clk["as_of"], "usd_ngn": fx, "currency_conversion": pol["currency_conversion"],
            "holdings": pf["holdings"], "valuation": pf["valuation"],
            "evaluation": job["status"], "state": loan["state"], "recommended_amount": loan.get("recommended_amount"),
            "assessment": {k: asm.get(k) for k in ("decision_status", "approved_ltv", "binding_constraint",
                                                   "qualification", "instruments_added_after_validation",
                                                   "explanation")}}


def _added_stock(run: Run, m: str = "NGX", holdings: list[tuple[Any, ...]] | None = None) -> dict[str, Any]:
    """A loan on a stock added with every listed stock (10 Dec 2026) next to one the method was
    tested on, or across all markets: valued, checked and assessed like any other."""
    holdings = holdings or [("ARADEL", 20000), ("GTCO", 100000)]
    pol = {**FAST, "label": f"SRC-1 added {m} stock", "market": m,
           "contract": {**FAST["contract"], "annual_rate": 0.25 if m == "NGX" or m.endswith("@NGN") else 0.10},
           **({"currency_conversion": {"cost": 0, "settlement_days": 0}} if "@" in m else {}),
           "lender_policy": {"listed_equity_ltv": 0.6, "etf_ltv": 0.6, "crypto_ltv": 0.5}}
    pid = f"{m.lower().replace('@', '-')}-all-{run.tag}"
    run.call("op", "POST", "/product/policies", {"policy_id": pid, "body": pol})
    run.call("ap1", "POST", f"/product/policies/{pid}/1/approve", {"reason": "approved for the added-stock demonstration"})
    pf = run.call("op", "POST", "/product/portfolios", {"portfolio_id": f"pf-{m.lower().replace('@', '-')}all-{run.tag}",
                                                        "borrower_ref": f"borrower-{m.lower().replace('@', '-')}all-{run.tag}", "market": m,
                                                        "holdings": [{"symbol": x[0], "quantity": x[1],
                                                                      **({"market": x[2]} if len(x) > 2 else {})}
                                                                     for x in holdings]})
    el = run.call("op", "GET", f"/product/portfolios/{pf['portfolio_id']}")
    loan_id = f"loan-{m.lower().replace('@', '-')}all-{run.tag}"
    prop = run.call("op", "POST", "/product/loans", {"loan_id": loan_id, "portfolio_id": pf["portfolio_id"],
                                                     "policy_id": pid,
                                                     "requested_amount": 0.2 * pf["valuation"]["total"]})
    job = run.wait_job("op", prop["job"]["job_id"])
    loan = run.call("op", "GET", f"/product/loans/{loan_id}")
    asm = loan.get("assessment") or {}
    return {"valuation": pf["valuation"],
            "eligibility": [{k: e.get(k) for k in ("instrument", "eligible", "reasons")}
                            for e in (el.get("eligibility") or [])] if isinstance(el, dict) else el,
            "ingested_sessions": el.get("ingested_sessions") if isinstance(el, dict) else None,
            "evaluation": job["status"], "state": loan["state"], "recommended_amount": loan.get("recommended_amount"),
            "assessment": {k: asm.get(k) for k in ("decision_status", "approved_ltv", "binding_constraint",
                                                   "qualification", "instruments_added_after_validation",
                                                   "explanation")}}


def _multi_market(run: Run) -> dict[str, Any]:
    """A US + crypto loan in the sandbox: policy (four-eyes), portfolio, assessment, booking and a
    monitoring pass; the decision's provisional qualification is recorded."""
    m = "US+CRYPTO"
    q = "US%2BCRYPTO"
    pol = {**FAST, "label": "SRC-1 US and crypto in one USD loan", "market": m,
           "contract": {**FAST["contract"], "annual_rate": 0.10},
           "lender_policy": {"listed_equity_ltv": 0.6, "etf_ltv": 0.6, "crypto_ltv": 0.4}}
    mid = f"mix-{run.tag}"
    run.call("op", "POST", "/product/policies", {"policy_id": mid, "body": pol})
    run.call("ap1", "POST", f"/product/policies/{mid}/1/approve", {"reason": "approved for the multi-market demonstration"})
    clk = run.call("op", "GET", f"/product/sandbox/clock?market={q}")
    start = date.fromisoformat(clk["history_ends"]) - timedelta(days=60)
    if date.fromisoformat(clk["as_of"]) < start:
        clk = run.call("op", "PUT", "/product/sandbox/clock", {"market": m, "as_of": start.isoformat()})
    pf = run.call("op", "POST", "/product/portfolios", {"portfolio_id": f"pf-mix-{run.tag}",
                                                        "borrower_ref": f"borrower-M-{run.tag}", "market": m,
                                                        "holdings": [{"symbol": "AAPL", "quantity": 2000},
                                                                     {"symbol": "BTC", "quantity": 5}]})
    loan_id = f"loan-mix-{run.tag}"
    prop = run.call("op", "POST", "/product/loans", {"loan_id": loan_id, "portfolio_id": pf["portfolio_id"],
                                                     "policy_id": mid,
                                                     "requested_amount": 0.3 * pf["valuation"]["total"]})
    job = run.wait_job("op", prop["job"]["job_id"])
    loan = run.call("op", "GET", f"/product/loans/{loan_id}")
    asm = loan.get("assessment") or {}
    out: dict[str, Any] = {"as_of": clk["as_of"], "holdings": pf["holdings"], "valuation": pf["valuation"],
                           "eligibility": pf.get("eligibility"), "evaluation": job["status"], "state": loan["state"],
                           "recommended_amount": loan.get("recommended_amount"),
                           "assessment": {k: asm.get(k) for k in ("decision_status", "approved_ltv", "binding_constraint",
                                                                  "qualification", "explanation")}}
    if loan["state"] == "evaluated" and float(loan.get("recommended_amount") or 0) > 0:
        run.call("op", "POST", f"/product/loans/{loan_id}/book", {"amount": loan["recommended_amount"],
                                                                 "reason": "simulated drawdown (multi-market)"})
        run.call("admin", "POST", f"/admin/product/tenants/{TENANT}/credits",
                 {"credits": 2, "kind": "grant", "reason": "SRC-1 demonstration: a multi-market check"})
        mon = run.call("op", "POST", f"/product/loans/{loan_id}/monitor", {})
        lv = run.call("op", "GET", f"/product/loans/{loan_id}")
        out.update({"booked": True, "monitoring": {k: (mon.get("monitoring") or mon).get(k) for k in
                                                   ("status", "stage", "recommended_action")},
                    "summary": (lv.get("summary") or {})})
        out["collateral_changes"] = _collateral_changes(run, loan_id, f"SIM:borrower-M-{run.tag}")
    return out


def _price_store(run: Run) -> dict[str, Any]:
    """10 Dec 2026: Lombard's price store receives the scheduled prices, so each market's latest
    session (a live institution's date) is recent, not the examined dataset's last day."""
    out: dict[str, Any] = {}
    for m in ("NGX", "US", "CRYPTO"):
        clk = run.call("op", "GET", f"/product/sandbox/clock?market={m}")
        st = run.call("op", "GET", f"/product/market-data/status?market={m}").get("symbols") or {}
        out[m] = {"latest_session": clk.get("history_ends"), "instruments_priced": len(st),
                  "fresh": sum(1 for v in st.values() if v.get("fresh")),
                  "latest_by_instrument": {k: v.get("last_session") for k, v in sorted(st.items())[:20]}}
    return out


def _collateral_changes(run: Run, loan_id: str, acct: str) -> dict[str, Any]:
    """Part 3 (9 Dec 2026): a conversion (BTC into USDT when USDT is eligible, else ETH) and an
    unsafe withdrawal are tested before they happen; the custodian's pre-trade check is blocked
    until Lombard authorises the change and allowed after; the authorised conversion is applied."""
    if "integ-cc" not in run.keys:
        ki = run.call("admin", "POST", f"/admin/tenants/{TENANT}/keys", {"role": "client", "label": "src1-custodian-check",
                                                                          "person": "sandbox-test-custodian"})
        run.keys["integ-cc"] = (ki["key_id"], ki["api_key"])
        run.call("admin", "POST", f"/admin/product/tenants/{TENANT}/keys/{ki['key_id']}/roles",
                 {"product_role": "integration"})
    syms = run.call("op", "GET", "/product/market-data/status?market=CRYPTO").get("symbols") or {}
    to = "USDT" if "USDT" in syms else "ETH"
    before = run.call("integ-cc", "POST", "/product/integrations/custodian-sim/pre-trade-check",
                      {"custody_account": acct, "sell": [{"symbol": "BTC", "quantity": 2}]})
    conv = run.call("op", "POST", f"/product/loans/{loan_id}/transactions",
                    {"kind": "portfolio_trade", "params": {"convert": {"from": "BTC", "to": to, "quantity": 2}},
                     "reason": f"borrower asked to convert 2 BTC into {to}"})
    wd = run.call("op", "POST", f"/product/loans/{loan_id}/transactions",
                  {"kind": "collateral_withdrawal", "params": {"remove": [{"symbol": "AAPL", "quantity": 1900}]},
                   "reason": "borrower asked to withdraw most of the shares"})
    for t in (conv, wd):
        run.wait_job("op", t["job"]["job_id"])
    lv = run.call("op", "GET", f"/product/loans/{loan_id}")
    txs = {t["tx_id"]: t for t in lv.get("transactions") or []}
    c, w = txs.get(conv["tx_id"], {}), txs.get(wd["tx_id"], {})

    def brief(t: dict[str, Any]) -> dict[str, Any]:
        a = t.get("assessment") or {}
        return {"status": t.get("status"), "params": t.get("params"), "reason": a.get("reason") or a.get("error"),
                **{k: a.get(k) for k in ("ltv_after", "capacity_after", "collateral_value_after", "obligation_before",
                                         "obligation_after", "call_outlook_after")}}
    after = run.call("integ-cc", "POST", "/product/integrations/custodian-sim/pre-trade-check",
                     {"custody_account": acct, "sell": [{"symbol": "BTC", "quantity": 2}]})
    wd_check = run.call("integ-cc", "POST", "/product/integrations/custodian-sim/pre-trade-check",
                        {"custody_account": acct, "withdraw": [{"symbol": "AAPL", "quantity": 1900}]})
    out: dict[str, Any] = {"converted_into": to, "conversion": brief(c), "withdrawal": brief(w),
                           "pre_trade_before_assessment": {k: before.get(k) for k in ("allowed", "reason")},
                           "pre_trade_after_assessment": {k: after.get(k) for k in ("allowed", "reason", "tx_id")},
                           "pre_trade_withdrawal": {k: wd_check.get(k) for k in ("allowed", "reason")}}
    if c.get("status") == "authorized":
        run.call("op", "POST", f"/product/loans/{loan_id}/transactions/{conv['tx_id']}/execute",
                 {"reason": "apply the conversion Lombard allowed"})
        pf = run.call("op", "GET", f"/product/portfolios/pf-mix-{run.tag}")
        out["holdings_after_applying"] = pf.get("holdings")
    return out


def _portfolio(run: Run, pid: str, borrower: str, symbol: str, value: float) -> dict[str, Any]:
    """Register a one-holding portfolio worth ``value`` at the current (simulated) date."""
    pf = run.call("op", "POST", "/product/portfolios", {"portfolio_id": pid, "borrower_ref": borrower, "market": "NGX",
                                                        "holdings": [{"symbol": symbol, "quantity": 1000}]})
    px = pf["valuation"]["by_instrument"][symbol] / 1000.0
    return run.call("op", "PUT", f"/product/portfolios/{pid}", {"holdings": [{"symbol": symbol,
                                                                              "quantity": round(value / px)}],
                                                               "cash": 0})


def _clear_overlays(run: Run, who: str) -> int:
    """Withdraw every active simulated price overlay of the caller's tenant."""
    act = [o for o in run.call(who, "GET", "/product/sandbox/market-overlays")["overlays"] if o["active"]]
    for o in act:
        run.call(who, "DELETE", f"/product/sandbox/market-overlays/{o['overlay_id']}", ok=(200, 404))
    return len(act)


def _next_day(iso: str) -> str:
    return (date.fromisoformat(iso) + timedelta(days=1)).isoformat()


if __name__ == "__main__":
    sys.exit(main())
