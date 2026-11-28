"""Analyse a wstress validation run: python3 ws_an.py <run_id> <out.json>

Selective recovery under stress: policies compared on identical stressed paths
(matched by cohort, scenario and case), quarter-clustered intervals."""
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rc2_an import boot_ci, cohorts_of, workout_rows


def main() -> None:
    run, path = int(sys.argv[1]), sys.argv[2]
    c, shards, failed = cohorts_of(run)
    cohorts = [x for k, v in c.items() if k.startswith("wstress") for x in v]
    rows = workout_rows(cohorts)
    res = {"run": run, "parts": {k: {"cohorts": len(v), "shards": sorted(shards[k])} for k, v in c.items()},
           "failed_jobs": failed, "groups": {}}
    for market in ("US", "NGX"):
        for scenario in sorted({r["scenario"] for r in rows}) + ["ALL"]:
            for case, base_pol in (("default_zero_cure", "refuse/sell_all"), ("refinance", "refuse/sell_all")):
                sel = [r for r in rows if r["market"] == market and r["case"] == case
                       and (scenario == "ALL" or r["scenario"] == scenario)]
                if not sel:
                    continue
                by = defaultdict(dict)
                for r in sel:
                    by[r["key"]][r["policy"]] = r
                g = {}
                for pol in sorted({r["policy"] for r in sel}):
                    rs = [r for r in sel if r["policy"] == pol]
                    P = sum(r["P"] for r in rs)
                    e = {"loans": len(rs), "censored": sum(r["censored"] for r in rs),
                         "loss_rate_pw": sum(r["loss"] for r in rs) / P,
                         "loss_events": sum(r["loss"] > 1e-6 * r["P"] for r in rs),
                         "workout_cost_pw": sum(r["wo_cost"] for r in rs) / P,
                         "mean_workout_sessions": float(np.mean([r["wo_sessions"] for r in rs if r["in_workout"]]))
                         if any(r["in_workout"] for r in rs) else 0.0}
                    if pol != base_pol:
                        pairs = [(by[k][base_pol]["q"], (by[k][pol], by[k][base_pol])) for k in by
                                 if pol in by[k] and base_pol in by[k]]
                        if pairs:
                            items = [x for _, x in pairs]

                            def dc(s):
                                return sum(a["wo_cost"] - b["wo_cost"] for a, b in s) / sum(b["P"] for a, b in s)

                            def dlo(s):
                                return sum(a["loss"] - b["loss"] for a, b in s) / sum(b["P"] for a, b in s)

                            def dbv(s):
                                return sum(a["borrower"] - b["borrower"] for a, b in s) / sum(b["P"] for a, b in s)
                            e["vs_sell_all"] = {"matched": len(pairs), "cost_diff_pw": dc(items), "ci_cost": boot_ci(pairs, dc),
                                                "loss_diff_pw": dlo(items), "ci_loss": boot_ci(pairs, dlo),
                                                "borrower_diff_pw": dbv(items), "ci_borrower": boot_ci(pairs, dbv),
                                                "censoring_changes": sum(a["censored"] != b["censored"] for a, b in items)}
                    g[pol] = e
                res["groups"][f"{market}|{scenario}|{case}"] = g
    Path(path).write_text(json.dumps(res, default=float))
    print(json.dumps(res["parts"]), failed)


if __name__ == "__main__":
    main()
