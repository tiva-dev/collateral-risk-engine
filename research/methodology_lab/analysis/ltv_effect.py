"""The effect of the proposed US and NGX bad-case calibration on time-to-cash's starting LTV and
margin-call level (task `ttcltv`). Prints LTVEFFECT lines per market.
Usage: python -m research.methodology_lab.analysis.ltv_effect <directory>"""
from __future__ import annotations

import json
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path


def _walk(x):
    if isinstance(x, dict):
        if str(x.get("group", "")).startswith("ttcltv|"):
            yield x
        else:
            for v in x.values():
                yield from _walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk(v)


def main() -> None:
    acc: dict = defaultdict(lambda: {"now": [], "prop": [], "dl": [], "dc": []})
    for f in Path(sys.argv[1]).rglob("*.json"):
        try:
            doc = json.loads(f.read_text())
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        for r in _walk(doc):
            for row in r.get("rows") or []:
                a, b = row.get("now") or {}, row.get("proposed") or {}
                if a.get("starting_ltv") is None or b.get("starting_ltv") is None:
                    continue
                k = r["labels"]["market"]
                acc[k]["now"].append(a["starting_ltv"]); acc[k]["prop"].append(b["starting_ltv"])
                acc[k]["dl"].append(b["starting_ltv"] - a["starting_ltv"])
                acc[k]["dc"].append((b.get("call_ltv") or 0) - (a.get("call_ltv") or 0))
    for k, v in sorted(acc.items()):
        q = sorted(v["dl"])
        print("LTVEFFECT " + json.dumps({"market": k, "loans": len(q), "starting_ltv_now_median": round(st.median(v["now"]), 4),
              "starting_ltv_proposed_median": round(st.median(v["prop"]), 4), "change_median_pp": round(100 * st.median(q), 2),
              "change_mean_pp": round(100 * st.mean(q), 2), "change_largest_cut_pp": round(100 * q[0], 2),
              "call_level_change_median_pp": round(100 * st.median(v["dc"]), 2)}), flush=True)


if __name__ == "__main__":
    main()
