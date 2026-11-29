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
LOAD_SYMBOLS = ("GTCO", "ZENITHBANK", "ACCESSCORP", "UBA", "MTNN", "SEPLAT", "AIRTELAFRI", "DANGCEM", "GTCO",
                "ZENITHBANK")


class Run:
    def __init__(self, url: str, admin: str) -> None:
        self.c = httpx.Client(base_url=url.rstrip("/"), timeout=120.0)
        self.admin = admin
        self.keys: dict[str, tuple[str, str]] = {}
        self.log: list[dict[str, Any]] = []
        self.tag = uuid.uuid4().hex[:6]

    def call(self, who: str, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201, 202),
             note: str = "") -> Any:
        key = self.admin if who == "admin" else self.keys[who][1]
        h = {"Authorization": f"Bearer {key}"}
        if method != "GET":
            h["Idempotency-Key"] = uuid.uuid4().hex
        t0 = time.perf_counter()
        r = self.c.request(method, path, headers=h, json=body)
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

    def wait_job(self, who: str, job_id: str, limit: float = 3600.0) -> dict[str, Any]:
        t0 = time.time()
        while time.time() - t0 < limit:
            j = self.call(who, "GET", f"/product/jobs/{job_id}")
            if j["status"] in ("succeeded", "failed"):
                j["wall_seconds"] = time.time() - t0
                return j
            time.sleep(15)
        raise RuntimeError(f"job {job_id} did not finish in {limit} s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--admin-key", required=True)
    ap.add_argument("--sandbox-key", required=True, help="the standing sandbox tenant key (isolation probe)")
    ap.add_argument("--out", default="src1_e2e.json")
    ap.add_argument("--load-loans", type=int, default=10)
    a = ap.parse_args()
    run = Run(a.url, a.admin_key)
    ev: dict[str, Any] = {"tenant": TENANT, "run_tag": run.tag, "steps": {}}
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
        ev["requests"] = run.log
        with open(a.out, "w") as f:
            json.dump(ev, f, indent=1, default=str)
        print(json.dumps({k: v for k, v in ev.items() if k != "requests"}, indent=1, default=str)[:20000])
    return 0 if ev["result"] == "completed" else 1


def _run(run: Run, a: argparse.Namespace, ev: dict[str, Any]) -> None:
    st = ev["steps"]
    # 1. Sandbox tenant and keys (operator, two approvers), product roles by the operator.
    r = run.call("admin", "POST", "/admin/tenants", {"tenant_id": TENANT, "name": "SRC-1 demonstration bank",
                                                     "kind": "sandbox"}, ok=(201, 409))
    for name in ("op", "ap1", "ap2"):
        k = run.call("admin", "POST", f"/admin/tenants/{TENANT}/keys", {"role": "client", "label": f"src1-{name}"})
        run.keys[name] = (k["key_id"], k["api_key"])
    if isinstance(r, dict) and r.get("key_id"):
        run.call("admin", "DELETE", f"/admin/keys/{r['key_id']}", ok=(200, 404), note="revoke initial key")
    for name in ("ap1", "ap2"):
        run.call("admin", "POST", f"/admin/product/tenants/{TENANT}/keys/{run.keys[name][0]}/roles",
                 {"product_role": "approver"})
    st["roles"] = {n: run.call(n, "GET", "/product/whoami")["product_roles"] for n in ("op", "ap1", "ap2")}
    st["scope"] = run.call("op", "GET", "/product/scope")["scope"]["version"]
    # 2. Webhooks to the signature-verifying sandbox receiver.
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
    clk = run.call("op", "GET", "/product/sandbox/clock?market=NGX")
    start = date.fromisoformat(clk["history_ends"]) - timedelta(days=150)
    clk = run.call("op", "PUT", "/product/sandbox/clock", {"market": "NGX", "as_of": start.isoformat()})
    st["clock_start"] = clk["as_of"]
    # 5. Portfolio registration and origination.
    pf = run.call("op", "POST", "/product/portfolios", {"portfolio_id": f"pf-{run.tag}", "borrower_ref": "borrower-A",
                                                        "market": "NGX",
                                                        "holdings": [{"symbol": "GTCO", "quantity": 1_000_000}]})
    st["portfolio_value"] = pf["valuation"]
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
    st["assessment"] = {k: asm.get(k) for k in ("decision_status", "recommended_amount", "recommended_ltv",
                                                "institutional_ceiling", "institutional_ceiling_ltv", "risk_capacity",
                                                "binding_constraint", "requested_amount",
                                                "requested_within_recommendation", "explanation",
                                                "profile_at_recommendation", "profile_at_requested")}
    if loan["state"] != "evaluated":
        raise RuntimeError(f"loan not evaluated: {loan['state']} {asm.get('decision_status')}")
    run.call("op", "POST", f"/product/loans/{loan_id}/book", {"amount": loan["recommended_amount"],
                                                             "reason": "simulated drawdown (SRC-1 demonstration)"})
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
    # 9. Events, webhooks (signature-verified receipts), audit chain.
    events = run.call("op", "GET", f"/product/loans/{loan_id}/events")["events"]
    st["events"] = sorted({e["type"] for e in events})
    time.sleep(90)                                  # the webhook sweep runs every minute
    rc = run.call("op", "GET", "/sandbox/webhook-receipts?limit=500").get("receipts", [])
    st["webhook_receipts"] = {"total": len(rc), "signature_valid": sum(1 for x in rc if x["signature_valid"]),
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


def _load(run: Run, policy_id: str, n: int) -> dict[str, Any]:
    run.call("op", "DELETE", "/product/sandbox/market-overlays/" + _active_overlay(run), ok=(200, 404))
    jobs, ids = [], []
    for i in range(n):
        sym = LOAD_SYMBOLS[i % len(LOAD_SYMBOLS)]
        pf = run.call("op", "POST", "/product/portfolios", {"portfolio_id": f"lpf-{run.tag}-{i}", "borrower_ref": f"b{i}",
                                                            "market": "NGX",
                                                            "holdings": [{"symbol": sym, "quantity": 200_000}]})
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


def _active_overlay(run: Run) -> str:
    ov = run.call("op", "GET", "/product/sandbox/market-overlays")["overlays"]
    act = [o for o in ov if o["active"]]
    return act[0]["overlay_id"] if act else "none"


def _next_day(iso: str) -> str:
    return (date.fromisoformat(iso) + timedelta(days=1)).isoformat()


if __name__ == "__main__":
    sys.exit(main())
