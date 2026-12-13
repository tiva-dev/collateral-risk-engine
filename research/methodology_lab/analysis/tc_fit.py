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


if __name__ == "__main__":
    main()
