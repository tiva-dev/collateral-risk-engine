"""Create institutions and Lombard members (Google sign-in) on a deployment, idempotently.

Reads ``lombard_members`` from infra/requests/deploy.json: a list of
``{tenant_id, tenant_name, kind, email, display_name, access[, previous_tenant_id, demo_credits, plan, billing_cycle, ngn_per_usd]}``. A
missing institution is created (its initial API key is discarded, never printed); each person
is added or updated; with ``previous_tenant_id`` they are first moved out of that institution.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

import httpx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--admin-key", required=True)
    ap.add_argument("--request", default="infra/requests/deploy.json")
    a = ap.parse_args()
    rows = json.loads(Path(a.request).read_text()).get("lombard_members") or []
    c = httpx.Client(base_url=a.url, timeout=60, headers={"Authorization": f"Bearer {a.admin_key}"})

    def post(path: str, body: dict) -> httpx.Response:
        return c.post(path, json=body, headers={"Idempotency-Key": str(uuid.uuid4())})

    tenants = {t["tenant_id"] for t in c.get("/admin/tenants").raise_for_status().json()["tenants"]}
    failed = 0
    for r in rows:
        tid = r["tenant_id"]
        if tid not in tenants:
            resp = post("/admin/tenants", {"tenant_id": tid, "name": r.get("tenant_name") or tid, "kind": r.get("kind", "sandbox")})
            print(f"institution {tid}: created ({resp.status_code})")  # the response's key is not printed
            resp.raise_for_status()
            tenants.add(tid)
        prev = r.get("previous_tenant_id")
        if prev and prev != tid:
            # Moving a person: they leave the previous institution first (404: they were not there).
            left = c.request("DELETE", f"/admin/tenants/{prev}/members/{r['email']}",
                             headers={"Idempotency-Key": str(uuid.uuid4())})
            print(f"member {r['display_name']} left {prev}: {left.status_code}")
        resp = post(f"/admin/tenants/{tid}/members", {"email": r["email"], "display_name": r["display_name"],
                                                      "access": r.get("access", "operator")})
        ok = resp.status_code in (200, 201)
        failed += not ok
        print(f"member {r['display_name']} -> {tid} as {r.get('access', 'operator')}: "
              f"{'ok' if ok else resp.status_code} {'' if ok else resp.text[:200]}")
        # A plan (8 Dec): set once when the institution has none (a change of plan is made by an
        # administrator with its own reason, not re-applied on every deploy).
        plan = r.get("plan")
        if plan:
            bv = c.get("/product/billing", headers={"X-CRI-Tenant": tid})
            has = bv.status_code == 200 and (bv.json().get("subscription") or None) is not None
            if not has and bv.status_code == 200:
                ps = post(f"/admin/product/tenants/{tid}/plan", {
                    "plan": plan, "billing_cycle": r.get("billing_cycle", "monthly"),
                    "ngn_per_usd": r.get("ngn_per_usd"),
                    "reason": f"initial plan from the deploy request ({plan})"})
                print(f"plan for {tid}: {plan} ({ps.status_code})")
            else:
                print(f"plan for {tid}: {'already set' if has else bv.status_code}")
        # Sandbox institutions only: a demonstration credit grant when the balance has run out
        # (stress tests and Ask Lombard questions use credits).
        demo = r.get("demo_credits")
        if demo and r.get("kind", "sandbox") == "sandbox":
            cr = c.get("/product/credits", headers={"X-CRI-Tenant": tid})
            bal = cr.json().get("balance") if cr.status_code == 200 else None
            if bal is not None and bal < 1:
                g = post(f"/admin/product/tenants/{tid}/credits", {"credits": float(demo), "kind": "grant",
                                                                    "reason": "sandbox demonstration credits"})
                print(f"demo credits for {tid}: {g.status_code}")
            else:
                print(f"demo credits for {tid}: balance {bal}, no grant")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
