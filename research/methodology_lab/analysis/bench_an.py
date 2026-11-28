"""Analyse a bench/diag validation run: python3 bench_an.py <run_id> <out.json>"""
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from rc2_an import R, boot_ci, cohorts_of, quarter


def diag_lines(run):
    jobs = json.loads(subprocess.check_output(["gh", "run", "view", str(run), "-R", R, "--json", "jobs"]))["jobs"]
    out = {}
    for j in jobs:
        if j["name"].startswith("run (diag") and j["conclusion"] == "success":
            t = subprocess.run(["gh", "api", f"repos/{R}/actions/jobs/{j['databaseId']}/logs"],
                               capture_output=True, text=True, check=False).stdout
            for line in t.splitlines():
                if "DIAG " in line:
                    st = json.loads(line.split("DIAG ", 1)[1])["stale_trading"]; out[j["name"].split(",")[0]] = {"total": st["_total"], "rows_quality": st.get("_rows_quality")}
    return out


def rows_of(cohorts):
    out = []
    for c in cohorts:
        lab = c["labels"]
        for name, v in c.get("variants", {}).items():
            if not isinstance(v, dict) or "skipped" in v or not v.get("principal"):
                continue
            cens = bool(v.get("censored"))
            out.append({"key": lab["cohort_id"], "case": lab["case"], "omode": lab["origination"],
                        "market": lab["market"], "size": lab["size"], "q": quarter(c["origination"]),
                        "method": name, "P": float(v["principal"]), "ltv0": float(v["initial_ltv"]),
                        "loss": float(v.get("outstanding_debt", 0.0) if cens else (v.get("lender_loss") or 0.0)),
                        "censored": cens, "calls": float(v.get("margin_calls", 0)),
                        "liq": float(v.get("liquidation_episodes", 0) > 0),
                        "cost": float(v.get("execution_costs", 0.0)),
                        "interest": float(v.get("interest_received", v.get("interest_accrued", 0.0)))})
    return out


def main():
    run, path = int(sys.argv[1]), sys.argv[2]
    c, shards, failed = cohorts_of(run)
    rows = rows_of([x for k, v in c.items() if k.startswith("bench") for x in v])
    res = {"run": run, "parts": {k: {"cohorts": len(v), "shards": sorted(shards[k])} for k, v in c.items()},
           "failed_jobs": failed, "diag": diag_lines(run), "groups": {}}
    for market in ("US", "NGX"):
        for case in ("base", "adverse_zero_cure"):
            for omode in ("policy", "matched"):
                for size in ("all", "retail", "institutional"):
                    sel = [r for r in rows if r["market"] == market and r["case"] == case and r["omode"] == omode
                           and (size == "all" or r["size"] == size)]
                    if not sel:
                        continue
                    by = defaultdict(dict)
                    for r in sel:
                        by[r["key"]][r["method"]] = r
                    g = {}
                    for m in sorted({r["method"] for r in sel}):
                        rs = [r for r in sel if r["method"] == m]
                        P = sum(r["P"] for r in rs)
                        e = {"loans": len(rs), "mean_ltv": float(np.mean([r["ltv0"] for r in rs])),
                             "loss_rate_pw": sum(r["loss"] for r in rs) / P,
                             "loss_events": sum(r["loss"] > 1e-6 * r["P"] for r in rs),
                             "censored": sum(r["censored"] for r in rs),
                             "margin_calls_per_loan": float(np.mean([r["calls"] for r in rs])),
                             "liquidation_frequency": float(np.mean([r["liq"] for r in rs])),
                             "borrower_cost_pw": sum(r["cost"] for r in rs) / P,
                             "interest_pw": sum(r["interest"] for r in rs) / P}
                        if m != "rc1":
                            pairs = [(by[k]["rc1"]["q"], (by[k][m], by[k]["rc1"])) for k in by if m in by[k] and "rc1" in by[k]]
                            if pairs:
                                items = [x for _, x in pairs]

                                def dl(s):
                                    return sum(a["loss"] / a["P"] - b["loss"] / b["P"] for a, b in s) / len(s)

                                def dliq(s):
                                    return float(np.mean([a["liq"] - b["liq"] for a, b in s]))

                                def dltv(s):
                                    return float(np.mean([a["ltv0"] - b["ltv0"] for a, b in s]))
                                e["vs_rc1"] = {"matched": len(pairs), "ltv_diff": dltv(items), "ci_ltv": boot_ci(pairs, dltv),
                                               "loss_rate_diff": dl(items), "ci_loss": boot_ci(pairs, dl),
                                               "liq_diff": dliq(items), "ci_liq": boot_ci(pairs, dliq)}
                        g[m] = e
                    res["groups"][f"{market}|{case}|{omode}|{size}"] = g
    Path(path).write_text(json.dumps(res, default=float))
    print(json.dumps(res["parts"]), failed, json.dumps(res["diag"]))


if __name__ == "__main__":
    main()
