"""RC2 research analysis of a candidate-validation run: frontier v2 and maturity workouts.

usage: python3 rc2_an.py <run_id> <out.json>
Decodes COHORTS lines from every successful job of the run (exact pooled data), then
computes frontier v2 (corrected) per market and the workout-policy comparison on
matched cohorts with quarter-clustered bootstrap intervals.
"""
import base64
import gzip
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[3]))
from app.optimizer.frontier_v2 import (
    Economics,
    ResearchAppetite,
    capacity,
    frontier,
    loan_rows,
    paired_delta,
)

R = "tiva-dev/collateral-risk-engine"
FUNDING = {"US": 0.05, "NGX": 0.23}


def cohorts_of(run):
    jobs = json.loads(subprocess.check_output(["gh", "run", "view", str(run), "-R", R, "--json", "jobs"]))["jobs"]
    out, shards, failed = defaultdict(list), defaultdict(set), []
    for j in jobs:
        if not j["name"].startswith("run ("):
            continue
        if j["conclusion"] != "success":
            if j["conclusion"] not in ("skipped",):
                failed.append((j["name"], j["conclusion"]))
            continue
        t = subprocess.run(["gh", "api", f"repos/{R}/actions/jobs/{j['databaseId']}/logs"],
                           capture_output=True, text=True, check=False).stdout
        for line in t.splitlines():
            if "COHORTS " in line:
                part, shard, _off, blob = line.split("COHORTS ", 1)[1].split(" ", 3)
                out[part].extend(json.loads(gzip.decompress(base64.b64decode(blob))))
                shards[part].add(shard)
    return out, shards, failed


def quarter(d):
    return f"{d[:4]}Q{(int(d[5:7]) - 1) // 3 + 1}"


def boot_ci(pairs, fn, reps=1000, seed=3):
    """pairs: list of (quarter, item). Cluster bootstrap over quarters."""
    g = defaultdict(list)
    for q, x in pairs:
        g[q].append(x)
    keys = list(g)
    rng = np.random.default_rng(seed)
    vals = []
    for _ in range(reps):
        s = [x for k in rng.choice(keys, len(keys)) for x in g[k]]
        vals.append(fn(s))
    return [float(np.quantile(vals, 0.025)), float(np.quantile(vals, 0.975))]


def summarise_frontier(cohorts, stress_cohorts, market):
    econ = Economics(FUNDING[market])
    rows = loan_rows(cohorts)
    stress = loan_rows(stress_cohorts)
    out = {"loans": len(rows), "unique_cohorts": len({r["cohort_id"] for r in rows}), "stress_loans": len(stress)}
    by_case = defaultdict(list)
    for r in rows:
        by_case[(r["case"], r["term"])].append(r)
    out["cases"] = {f"{c}|term{t}": len(v) for (c, t), v in by_case.items()}
    base = by_case.get(("base", 63), [])
    adverse = by_case.get(("adverse_maturity_zero_cure", 63), [])
    out["base"] = frontier(base, econ, stress=stress + adverse, reps=300)
    out["adverse_maturity_zero_cure"] = frontier(adverse, econ, reps=300) if adverse else None
    for (c, t), v in by_case.items():
        if c == "term":
            out[f"term{t}"] = frontier(v, econ, reps=200)
    out["by_size"] = {}
    for size in ("retail", "institutional"):
        b = [r for r in base if r["size"] == size]
        if b:
            out["by_size"][size] = frontier(b, econ, stress=[r for r in stress + adverse if r["size"] == size],
                                            reps=200)
    out["paired_vs_1"] = {str(s): paired_delta(base, s, econ=econ, reps=300)
                          for s in sorted({r["scale"] for r in base}) if s != 1.0}
    out["capacity"] = {}
    for name, ap in (("EL<=10bp,liq<=10%", ResearchAppetite(0.001, 0.10)),
                     ("EL<=10bp,liq<=10%,stress<=10%", ResearchAppetite(0.001, 0.10, 0.10)),
                     ("EL<=25bp,liq<=20%", ResearchAppetite(0.0025, 0.20))):
        out["capacity"][name] = capacity(base, econ, ap, stress=stress + adverse, reps=200)
    return out


def workout_rows(cohorts):
    out = []
    for c in cohorts:
        v = c.get("variants", {}).get("rc1")
        if not isinstance(v, dict) or "skipped" in v or not v.get("principal"):
            continue
        lab = c["labels"]
        P = float(v["principal"])
        cens = bool(v.get("censored"))
        loss = float(v.get("outstanding_debt", 0.0) if cens else (v.get("lender_loss") or 0.0))
        out.append({
            "key": (lab["cohort_id"], lab["principal_scale"], lab["case"], lab.get("scenario")),
            "scenario": lab.get("scenario"),
            "policy": f'{lab["refinance_policy"]}/{lab["workout_policy"]}',
            "q": quarter(c["origination"]), "market": lab["market"], "size": lab["size"],
            "case": lab["case"], "scale": lab["principal_scale"], "P": P, "censored": cens, "loss": loss,
            "outcome": v.get("maturity_outcome", ""), "status": v.get("status"),
            "wo_cost": float(v.get("execution_costs_workout", 0.0)),
            "wo_gross": float(v.get("executed_gross_workout", 0.0)),
            "borrower": float(v.get("borrower_surplus_cash", 0.0)) + float(v.get("borrower_residual_value", 0.0))
            - float(v.get("refinanced_amount", 0.0)),
            "refinanced": float(v.get("refinanced_amount", 0.0)),
            "wo_sessions": (v["workout_end"] - v["workout_start"]) if v.get("workout_start", -1) >= 0 else 0,
            "in_workout": v.get("workout_start", -1) >= 0,
        })
    return out


def summarise_workouts(cohorts):
    rows = workout_rows(cohorts)
    res = {}
    for market in sorted({r["market"] for r in rows}):
        for case, base_policy in (("default_zero_cure", "refuse/sell_all"), ("refinance", "refuse/sell_all")):
            for size in ("all", "retail", "institutional"):
                for scale in sorted({r["scale"] for r in rows}):
                    sel = [r for r in rows if r["market"] == market and r["case"] == case and r["scale"] == scale
                           and (size == "all" or r["size"] == size)]
                    if not sel:
                        continue
                    by = defaultdict(dict)
                    for r in sel:
                        by[r["key"]][r["policy"]] = r
                    pols = sorted({r["policy"] for r in sel})
                    entry = {}
                    for pol in pols:
                        rs = [r for r in sel if r["policy"] == pol]
                        P = sum(r["P"] for r in rs)
                        wo = [r for r in rs if r["in_workout"]]
                        entry[pol] = {
                            "loans": len(rs), "in_workout": len(wo), "censored": sum(r["censored"] for r in rs),
                            "loss_rate_pw": sum(r["loss"] for r in rs) / P,
                            "loss_events": sum(r["loss"] > 1e-6 * r["P"] for r in rs),
                            "workout_cost_pw": sum(r["wo_cost"] for r in rs) / P,
                            "workout_gross_pw": sum(r["wo_gross"] for r in rs) / P,
                            "mean_workout_sessions": float(np.mean([r["wo_sessions"] for r in wo])) if wo else 0.0,
                            "outcomes": {o: sum(r["outcome"] == o for r in rs) for o in sorted({r["outcome"] for r in rs})},
                        }
                        if pol != base_policy:
                            pairs = [(by[k][base_policy]["q"], (by[k][pol], by[k][base_policy])) for k in by
                                     if pol in by[k] and base_policy in by[k]]
                            if pairs:
                                def d_cost(s):
                                    return sum(a["wo_cost"] - b["wo_cost"] for a, b in s) / sum(b["P"] for a, b in s)

                                def d_loss(s):
                                    return sum(a["loss"] - b["loss"] for a, b in s) / sum(b["P"] for a, b in s)

                                def d_borrower(s):
                                    return sum(a["borrower"] - b["borrower"] for a, b in s) / sum(b["P"] for a, b in s)

                                def d_wo(s):
                                    return float(np.mean([a["in_workout"] - b["in_workout"] for a, b in s]))
                                items = [x for _, x in pairs]
                                entry[pol]["vs_" + base_policy] = {
                                    "matched": len(pairs),
                                    "workout_cost_diff_pw": d_cost(items), "ci95_cost": boot_ci(pairs, d_cost),
                                    "loss_diff_pw": d_loss(items), "ci95_loss": boot_ci(pairs, d_loss),
                                    "borrower_value_diff_pw": d_borrower(items),
                                    "ci95_borrower": boot_ci(pairs, d_borrower),
                                    "workout_share_diff": d_wo(items),
                                    "censoring_changes": sum(a["censored"] != b["censored"] for a, b in items)}
                    res[f"{market}|{case}|{size}|scale{scale}"] = entry
    return res


def main():
    run, out_path = int(sys.argv[1]), sys.argv[2]
    c, shards, failed = cohorts_of(run)
    report = {"run": run, "parts": {k: {"cohorts": len(v), "shards": sorted(shards[k])} for k, v in c.items()},
              "failed_jobs": failed}
    for market in ("US", "NGX"):
        f2, fs = c.get(f"frontier2-{market}"), c.get(f"fstress-{market}", [])
        if f2:
            report[f"frontier_{market}"] = summarise_frontier(f2, fs, market)
    wo = [x for m in ("US", "NGX") for x in c.get(f"workout-{m}", [])]
    if wo:
        report["workouts"] = summarise_workouts(wo)
    Path(out_path).write_text(json.dumps(report, default=float))
    print(json.dumps(report["parts"]), report["failed_jobs"])


if __name__ == "__main__":
    main()
