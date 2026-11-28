"""Analyse an lvattr validation run: python3 lv_an.py <run_id> <out.json>"""
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from rc2_an import cohorts_of

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[3]))
from app.rc2.lendable_value import RELAXATIONS


def summarise(rows):
    ok = [r for r in rows if "error" not in r["variants"]["base"]]
    out = {"positions": len(rows), "evaluated": len(ok),
           "errors": sorted({r["variants"]["base"].get("error", "") for r in rows if "error" in r["variants"]["base"]})[:5]}
    if not ok:
        return out

    def m(name, key="uncapped"):
        v = [r["variants"][name].get(key) for r in ok if name in r["variants"] and "error" not in r["variants"][name]]
        v = [x for x in v if x is not None]
        return float(np.mean(v)) if v else None
    base_unc, base_app, base_ceil = m("base"), m("base", "approved"), m("base", "ceiling")
    out["base"] = {"approved": base_app, "uncapped_risk_capacity": base_unc, "contractual_ceiling": base_ceil,
                   "ceiling_binding_share": float(np.mean([r["variants"]["base"]["uncapped"] > r["variants"]["base"]["ceiling"]
                                                           for r in ok])),
                   "utilisation_effect_on_uncapped": m("base", "uncapped_full_util") - base_unc,
                   "lending_eligible_share": m("base", "lending_eligible_share"),
                   "exec_sessions_p95": m("base", "exec_sessions_p95"),
                   "headroom_sessions": m("base", "headroom_sessions")}
    single = {}
    binding = defaultdict(int)
    for r in ok:
        b = r["variants"]["base"]["uncapped"]
        ups = {n: r["variants"][n]["uncapped"] - b for n in RELAXATIONS if "error" not in r["variants"].get(n, {"error": 1})}
        if ups and max(ups.values()) > 1e-4:
            binding[max(ups, key=ups.get)] += 1
        else:
            binding["none_material"] += 1
    for n in RELAXATIONS:
        single[n] = {"uncapped_uplift_pp": 100 * (m(n) - base_unc), "approved_uplift_pp": 100 * (m(n, "approved") - base_app),
                     "binding_share": binding[n] / len(ok),
                     "marginal_in_all_relaxed_pp": 100 * (m("all_relaxed") - m(f"all_but:{n}"))}
    out["single_relaxations"] = single
    out["binding_none_material_share"] = binding["none_material"] / len(ok)
    allr = m("all_relaxed") - base_unc
    out["all_relaxed_uncapped_uplift_pp"] = 100 * allr
    out["sum_of_single_uplifts_pp"] = sum(v["uncapped_uplift_pp"] for v in single.values())
    out["overlap_note"] = ("all-relaxed uplift above the sum of singles = constraints mask each other "
                           "(overlapping conservatism); below = substitutes")
    for alt in ("ngx_volume_assumption_10d", "ngx_volume_assumption_60d", "ngx_observed_volume_only"):
        if any(alt in r["variants"] for r in ok):
            out[alt] = {"uncapped": m(alt), "approved": m(alt, "approved"),
                        "errors": sum("error" in r["variants"].get(alt, {}) for r in ok)}
    return out


def main():
    run, path = int(sys.argv[1]), sys.argv[2]
    c, shards, failed = cohorts_of(run)
    rows = [x for k, v in c.items() if k.startswith("lvattr") for x in v]
    res = {"run": run, "parts": {k: {"rows": len(v), "shards": sorted(shards[k])} for k, v in c.items()},
           "failed_jobs": failed}
    groups = defaultdict(list)
    for r in rows:
        lab = r["labels"]
        kind = "single" if lab["single_security"] else "portfolio"
        groups[f'{lab["market"]}|{lab["size"]}|{kind}'].append(r)
        groups[f'{lab["market"]}|all|all'].append(r)
        if lab["market"] == "NGX":
            vk = "volume_observed" if lab["volume_assumed_share_60s"] == 0 else "volume_partly_assumed"
            groups[f'NGX|{lab["size"]}|{kind}|{vk}'].append(r)
        groups[f'{lab["market"]}|{lab["size"]}|{lab["position"]}'].append(r)
    res["groups"] = {k: summarise(v) for k, v in sorted(groups.items())}
    Path(path).write_text(json.dumps(res, default=float))
    print(json.dumps(res["parts"]), failed)


if __name__ == "__main__":
    main()
