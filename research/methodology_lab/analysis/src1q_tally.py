"""Tally qualification (src1q) results from collected job outputs, merging split components.

A case may arrive whole (component "all") or as components: "decision", "repro1", "repro2"
and "rv". Components are merged per case; F5.1 is computed exactly as the runner does for a
whole case (three builds: LTV and CRI-LTV ranges within 5 pp, all CONFIRMED)."""
import collections
import glob
import json
import os
import sys

# Directory of collected job outputs: <ROOT>/<run id>/*.json (see collect step in the notes).
ROOT = os.environ.get("CRI_CAMPAIGN_DIR", "/home/claude/camp")

US = {'AAPL', 'MSFT', 'NVDA', 'TSLA', 'JPM', 'XOM', 'SPY', 'QQQ', 'TLT', 'etf', 'diversified'}


def base_group(g: str) -> str:
    return g.split("|c=")[0]


def merge(parts: list[dict]) -> dict:
    out: dict = {}
    builds = {}
    for x in parts:
        c = x.get("component", "all")
        if c == "all":
            return x
        if "unsupported" in x or "error" in x:
            out.setdefault("unsupported", x.get("unsupported")) if "unsupported" in x else out.setdefault("error", x["error"])
        if c == "decision":
            out.update({k: v for k, v in x.items() if k not in ("component", "builds", "reproducibility")})
            builds[0] = x.get("decision")
        elif c in ("repro1", "repro2"):
            builds[int(c[-1])] = x.get("build")
        elif c == "rv":
            out["recovery_validation"] = x.get("recovery_validation")
        out.setdefault("group", base_group(x["group"]))
        out.setdefault("labels", x.get("labels"))
    out["_components"] = sorted(x.get("component") for x in parts)
    if len(builds) == 3 and all(isinstance(b, dict) for b in builds.values()):
        bl = [builds[k] for k in (0, 1, 2)]
        ltvs = [b["final_ltv"] for b in bl]
        cri = [b["cri_ltv"] for b in bl]
        out["builds"] = bl[1:]
        out["reproducibility"] = {
            "final_ltvs": ltvs, "cri_ltvs": cri, "range_pp": 100 * (max(ltvs) - min(ltvs)),
            "cri_range_pp": 100 * (max(cri) - min(cri)), "statuses": [b["decision_status"] for b in bl],
            "passes": bool(max(ltvs) - min(ltvs) <= 0.05 and max(cri) - min(cri) <= 0.05
                           and all(str(b["decision_status"]).startswith("CONFIRMED") for b in bl))}
    return out


def collect(runs: list[str]) -> dict[str, dict]:
    parts: dict[str, list] = collections.defaultdict(list)
    for r in runs:
        for f in glob.glob(f'{ROOT}/{r}/*src1q*.json'):
            with open(f) as fh:
                data = json.load(fh)['data']
            for x in data:
                parts[base_group(x['group'])].append(x)
    return {g: merge(p) for g, p in parts.items()}


def failures(x: dict) -> list[str]:
    why = set()
    if "unsupported" in x or "error" in x:
        return ['no_rv:' + str(x.get('unsupported') or x.get('error'))[:40]]
    rv = x.get('recovery_validation')
    comps = x.get("_components")
    if comps is not None and len(comps) < 4:
        why.add('incomplete:' + ','.join(comps))
    if rv:
        for lab in ('call', 'urgent'):
            for k, v in ((rv.get(lab) or {}).get('criteria') or {}).items():
                if not v:
                    why.add(k)
    elif comps is None:
        why.add('no_rv')
    rp = x.get('reproducibility')
    if rp and not rp.get('passes'):
        why.add('F5.1')
    sts = [d.get('decision_status') for d in [x.get('decision')] + (x.get('builds') or []) if isinstance(d, dict)]
    if any(s and not str(s).startswith('CONFIRMED') for s in sts):
        why.add('F5.2:' + ','.join(sorted({str(s) for s in sts})))
    return sorted(why)


if __name__ == "__main__":
    cases = {g: failures(x) for g, x in collect(sys.argv[1:]).items()}
    tot = collections.Counter()
    for g, w in cases.items():
        m = g.split('|')[1]
        tot[('US' if m in US else 'NGX', 'fail' if w else 'pass')] += 1
    print(len(cases), dict(tot))
    print(dict(collections.Counter(z.split(':')[0] for w in cases.values() for z in w)))
    for g, w in sorted(cases.items()):
        if w:
            print(g[6:60], w)
