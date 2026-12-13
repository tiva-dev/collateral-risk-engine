"""Fit time-to-cash's bad-case level for a market on earlier history and check it on later history
(the method used for crypto on 7 Dec 2026, now for US and NGX, founder 13 Dec 2026).

Input: the JSON outputs of a `ttccal` run. Each row holds, for a past date, where the real lowest
point over the next 1, 5 and 10 sessions fell within the simulated distribution (`<sampling>_pit`,
`low`). The stated bad case is the simulated 1-in-100 low; it is exceeded when pit <= 0.01.

Rule (fixed before looking at the later period): for each market, sampling `feedback`, horizon 5
sessions, the level is the 1st percentile of the pit values for dates before 2024-01-01 (so that
the earlier period's exceedance is exactly 1%); it is then checked on dates from 2024-01-01 on.
Prints TCFIT lines. Usage: python -m research.methodology_lab.analysis.tc_fit <directory>"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

SPLIT = "2024-01-01"


def _walk(x):
    if isinstance(x, dict):
        if str(x.get("group", "")).startswith("ttccal|"):
            yield x
        else:
            for v in x.values():
                yield from _walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk(v)


def rows(root: Path):
    files = [f for f in root.rglob("*") if f.is_file()]
    print("TCFIT_FILES", len(files), sorted({f.suffix for f in files}), flush=True)
    seen: dict = {}
    for f in files[:40]:
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        top = d if isinstance(d, dict) else (d[0] if isinstance(d, list) and d else {})
        key = (f.name[:40], type(d).__name__, tuple(sorted(top.keys()))[:12] if isinstance(top, dict) else ())
        seen[key] = str(top.get("group") or top.get("kind") or "")[:40] if isinstance(top, dict) else ""
    for k, v in list(seen.items())[:12]:
        print("TCFIT_SHAPE", k, v, flush=True)
    for f in files:
        try:
            text = f.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        docs = []
        try:
            docs = [json.loads(text)]
        except ValueError:
            for line in text.splitlines():
                try:
                    docs.append(json.loads(line))
                except ValueError:
                    pass
        for d in docs:
            for r in _walk(d):
                for row in r.get("rows") or []:
                    if "real" in row:
                        yield r.get("labels", {}).get("market"), r.get("labels", {}).get("symbol"), row


def quantile(xs: list[float], q: float) -> float:
    s = sorted(xs)
    if not s:
        return float("nan")
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def main() -> None:
    pit: dict = defaultdict(lambda: {"early": [], "late": []})
    for market, _sym, row in rows(Path(sys.argv[1])):
        for smp in ("iid", "feedback"):
            for h in ("1", "5", "10"):
                v = ((row.get(f"{smp}_pit") or {}).get(h) or {}).get("low")
                if v is not None:
                    pit[(market, smp, h)]["early" if row["date"] < SPLIT else "late"].append(float(v))
    for (market, smp, h), d in sorted(pit.items()):
        e, l_ = d["early"], d["late"]
        out = {"market": market, "sampling": smp, "sessions": int(h), "dates_early": len(e), "dates_late": len(l_),
               "stated_exceedance_early": round(sum(x <= 0.01 for x in e) / len(e), 4) if e else None,
               "stated_exceedance_late": round(sum(x <= 0.01 for x in l_) / len(l_), 4) if l_ else None}
        if smp == "feedback" and e:
            lvl = quantile(e, 0.01)
            out.update({"fitted_level": round(lvl, 5),
                        "late_exceedance_at_fitted": round(sum(x <= lvl for x in l_) / len(l_), 4) if l_ else None})
        print("TCFIT " + json.dumps(out), flush=True)
    # 13 Dec 2026: the pre-2024 split leaves NGX with no earlier dates and does not carry to later
    # US dates. Per calendar year (feedback sampling, 5 sessions): the level that makes that year's
    # exceedance 1%, and each year's exceedance at the most cautious of them (the worst-year rule).
    by_year: dict = defaultdict(list)
    for market, _sym, row in rows(Path(sys.argv[1])):
        v = ((row.get("feedback_pit") or {}).get("5") or {}).get("low")
        if v is not None:
            by_year[(market, row["date"][:4])].append(float(v))
    for market in sorted({m for m, _ in by_year}):
        years = sorted(y for m, y in by_year if m == market)
        lv = {y: quantile(by_year[(market, y)], 0.01) for y in years if len(by_year[(market, y)]) >= 100}
        if not lv:
            continue
        worst = min(lv.values())
        allx = [x for y in years for x in by_year[(market, y)]]
        print("TCYEAR " + json.dumps({"market": market, "level_by_year": {y: round(v, 5) for y, v in lv.items()},
                                      "dates_by_year": {y: len(by_year[(market, y)]) for y in years},
                                      "worst_year_level": round(worst, 5), "all_dates_level": round(quantile(allx, 0.01), 5),
                                      "exceedance_by_year_at_worst": {y: round(sum(x <= worst for x in by_year[(market, y)]) / len(by_year[(market, y)]), 4) for y in years},
                                      "stated_exceedance_by_year": {y: round(sum(x <= 0.01 for x in by_year[(market, y)]) / len(by_year[(market, y)]), 4) for y in years}}),
              flush=True)


if __name__ == "__main__":
    main()
