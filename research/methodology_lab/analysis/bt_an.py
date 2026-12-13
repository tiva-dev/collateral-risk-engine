"""Summarise the real-price backtest (task `backtest`): per market and size, each method's average
starting LTV, share of loans margin-called, share with any loss and loss as a share of the amount
lent. Methods: time-to-cash, the fixed baselines and the published rules (release item A5).
Usage: python -m research.methodology_lab.analysis.bt_an <directory with the run's JSON outputs>"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path


def rows(root: Path):
    for f in root.rglob("*.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        for r in (d if isinstance(d, list) else [d]):
            if isinstance(r, dict) and str(r.get("group", "")).startswith("backtest|"):
                for row in r.get("rows") or []:
                    yield r.get("labels", {}).get("market"), row


def main() -> None:
    acc: dict = defaultdict(lambda: {"n": 0, "ltv": 0.0, "called": 0, "lossy": 0, "loss_amt": 0.0, "lent": 0.0})
    for market, row in rows(Path(sys.argv[1])):
        methods = {"time_to_cash": (row.get("ttc"), row.get("ttc_ltv"))}
        for k, v in row.items():
            if k.startswith("fixed_") and isinstance(v, dict):
                methods[k] = (v, float(k.split("_")[1]))
            if k.startswith("bench_") and isinstance(v, dict):
                methods[k] = (v, v.get("ltv"))
        for m, (res, ltv) in methods.items():
            if not res or ltv is None:
                continue
            a = acc[(market, row.get("size"), m)]
            a["n"] += 1; a["ltv"] += ltv; a["called"] += bool(res.get("called")); a["lossy"] += res.get("loss", 0) > 0
            a["loss_amt"] += res.get("loss", 0) * ltv; a["lent"] += ltv
    rs: dict = defaultdict(lambda: {"n": 0, "thr": [], "freq": 0.0, "nf": 0, "no_fall_needed": 0})
    for market, row in rows(Path(sys.argv[1])):
        for name, v in (row.get("reverse_stress") or {}).items():
            a = rs[(market, row.get("size"), name)]
            a["n"] += 1; a["thr"].append(v["loss_if_fall_over"]); a["no_fall_needed"] += v["loss_if_fall_over"] <= 0
            if v.get("past_frequency") is not None:
                a["freq"] += v["past_frequency"]; a["nf"] += 1
    for (market, size, name), a in sorted(rs.items(), key=lambda kv: (str(kv[0][0]), kv[0][1] or 0, kv[0][2])):
        th = sorted(a["thr"])
        print("RSSUMMARY", json.dumps({"market": market, "size": size, "scenario": name, "loans": a["n"],
                                       "median_loss_threshold_fall": th[len(th) // 2], "smallest": th[0],
                                       "loss_without_any_fall": round(a["no_fall_needed"] / a["n"], 4),
                                       "mean_past_frequency": round(a["freq"] / a["nf"], 5) if a["nf"] else None}))
    for (market, size, m), a in sorted(acc.items(), key=lambda kv: (str(kv[0][0]), kv[0][1] or 0, kv[0][2])):
        print("BTSUMMARY", json.dumps({"market": market, "size": size, "method": m, "loans": a["n"],
                                       "average_ltv": round(a["ltv"] / a["n"], 4), "called": round(a["called"] / a["n"], 4),
                                       "any_loss": round(a["lossy"] / a["n"], 4),
                                       "loss_share_of_lent": round(a["loss_amt"] / a["lent"], 6) if a["lent"] else 0}))


if __name__ == "__main__":
    main()
