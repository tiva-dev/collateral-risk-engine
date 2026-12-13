"""Summary of the recovery sequencing comparison and the pre-registered decision rule.

Usage: python -m research.methodology_lab.seqsummary <attribution.json> [...]

Reads the ``layers-*_attribution.json`` files of a validation run with tasks ``seqreplay`` and
``seqsim`` and prints, per market and pooled, each metric for both planners, the paired
difference (challenger minus incumbent) with a 95% bootstrap interval over baskets, and the
verdict of docs/research/RECOVERY_SEQUENCING_PROTOCOL.md, section 5.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

B = 2000
LOSS_MARGIN = 0.001        # +0.1 percentage points
MATERIAL = 0.05            # 5% relative


def _replay_metrics(rows: list[dict[str, Any]]) -> dict[str, float]:
    """Aggregate metrics over replayed loans (each row a loan for one planner)."""
    ok = [r for r in rows if "error" not in r]
    if not ok:
        return {}
    sold = [r for r in ok if r.get("orders")]
    orders = [o for r in ok for o in r.get("orders", [])]
    sv = sum(r.get("sold_value", 0.0) for r in ok)
    return {
        "loans": float(len(ok)),
        "loss_frequency": float(np.mean([r["loss"] > 0 for r in ok])),
        "mean_loss": float(np.mean([r["loss"] for r in ok])),
        "loss_frequency_default_at_maturity": float(np.mean([r["loss_default_at_maturity"] > 0 for r in ok])),
        "mean_loss_default_at_maturity": float(np.mean([r["loss_default_at_maturity"] for r in ok])),
        "failed_restoration": float(np.mean([bool(r.get("failed_restoration")) for r in sold])) if sold else 0.0,
        "collateral_sold_share": float(np.mean([r.get("sold_value", 0.0) / max(r["collateral_value_start"], 1e-9)
                                                for r in ok])),
        "selling_cost_share": sum(r.get("selling_cost", 0.0) for r in ok) / sv if sv > 0 else 0.0,
        "sessions_to_cash": float(np.mean([o["sessions_to_cash"] for o in orders])) if orders else 0.0,
        "loans_with_sales": float(len(sold)),
    }


LOWER_IS_BETTER = {"loss_frequency", "mean_loss", "loss_frequency_default_at_maturity",
                   "mean_loss_default_at_maturity", "failed_restoration", "collateral_sold_share",
                   "selling_cost_share", "sessions_to_cash", "restore_fail", "full_shortfall_share"}


def _sim_metrics(rows: list[dict[str, Any]], who: str, volume: str) -> dict[str, float]:
    restore = [r for r in rows if r.get("order_needed") and r.get("incumbent_mode") == "restore"
               and f"{who}_{volume}" in r]
    full = [r for r in rows if r.get("order_needed") and r.get("incumbent_mode") != "restore"
            and f"{who}_{volume}_full" in r]
    out: dict[str, float] = {"restore_cases": float(len(restore)), "full_cases": float(len(full))}
    if restore:
        x = [r[f"{who}_{volume}"] for r in restore]
        out.update({"restore_fail": float(np.mean([1 - o["p_success"] for o in x])),
                    "restore_collateral_sold_share": float(np.mean([o["market_value_sold"] / r["collateral_value"]
                                                                   for o, r in zip(x, restore, strict=True)])),
                    "restore_selling_cost_share": sum(o["selling_cost"] for o in x)
                    / max(sum(o["market_value_sold"] for o in x), 1e-9),
                    "restore_sessions_to_cash": float(np.mean([o["sessions_to_cash"] for o in x]))})
    if full:
        x = [r[f"{who}_{volume}_full"] for r in full]
        out.update({"full_repayment": float(np.mean([o["p_full"] for o in x])),
                    "full_shortfall_share": float(np.mean([o["expected_shortfall"] / r["obligation"]
                                                           for o, r in zip(x, full, strict=True)])),
                    "full_collateral_sold_share": float(np.mean([o["market_value_sold"] / r["collateral_value"]
                                                                for o, r in zip(x, full, strict=True)])),
                    "full_selling_cost_share": sum(o["selling_cost"] for o in x)
                    / max(sum(o["market_value_sold"] for o in x), 1e-9),
                    "full_sessions_to_cash": float(np.mean([o["sessions_to_cash"] for o in x]))})
    return out


def _lower_better(k: str) -> bool:
    return k != "full_repayment" and (k in LOWER_IS_BETTER or k.endswith(("_share", "_to_cash", "_fail")))


def _boot(groups: dict[str, Any], fn: Any) -> dict[str, dict[str, float]]:
    """Paired metrics and the 95% interval of challenger - incumbent, resampling baskets."""
    keys = sorted(groups)
    inc, ch = fn([groups[k] for k in keys])
    rng = np.random.default_rng(1208)
    diffs: dict[str, list[float]] = defaultdict(list)
    for _ in range(B):
        pick = [keys[i] for i in rng.integers(0, len(keys), len(keys))]
        a, b = fn([groups[k] for k in pick])
        for m in inc:
            if m in b and m in a:
                diffs[m].append(b[m] - a[m])
    out = {}
    for m in inc:
        if m not in ch:
            continue
        d = np.array(diffs[m]) if diffs[m] else np.zeros(1)
        out[m] = {"incumbent": inc[m], "challenger": ch[m], "difference": ch[m] - inc[m],
                  "ci95": [float(np.quantile(d, 0.025)), float(np.quantile(d, 0.975))],
                  "relative": (ch[m] - inc[m]) / abs(inc[m]) if abs(inc[m]) > 1e-12 else 0.0}
    return out


def _replay_pair(gs: list[list[dict[str, Any]]]) -> tuple[dict[str, float], dict[str, float]]:
    rows = [r for g in gs for r in g]
    # Loans present for both planners only (paired).
    by = defaultdict(dict)
    for r in rows:
        if "error" not in r:
            by[(r.get("_g"), r["date"])][r["planner"]] = r
    both = [v for v in by.values() if len(v) == 2]
    return (_replay_metrics([v["incumbent"] for v in both]), _replay_metrics([v["challenger"] for v in both]))


def verdict(rep: dict[str, dict[str, float]]) -> dict[str, Any]:
    """Section 5 of the protocol on the primary test (A)."""
    loss_ok = all(rep[m]["ci95"][1] <= LOSS_MARGIN for m in ("loss_frequency", "mean_loss",
                                                             "loss_frequency_default_at_maturity",
                                                             "mean_loss_default_at_maturity") if m in rep)
    better, worse = [], []
    for m in ("failed_restoration", "collateral_sold_share", "selling_cost_share", "sessions_to_cash"):
        if m not in rep:
            continue
        r = rep[m]
        good = -r["relative"] if _lower_better(m) else r["relative"]
        hi, lo = r["ci95"][1], r["ci95"][0]
        excl = hi < 0 if _lower_better(m) else lo > 0
        if good >= MATERIAL and excl:
            better.append(m)
        if good <= -MATERIAL:
            worse.append(m)
    return {"no_worse_on_losses": loss_ok, "clearly_better_on": better, "materially_worse_on": worse,
            "rule_met": bool(loss_ok and better and not worse)}


def main(paths: list[str]) -> None:
    replay: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    sim: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for p in paths:
        for task in json.loads(Path(p).read_text()):
            g = str(task.get("group", ""))
            mk = str((task.get("labels") or {}).get("market", "?"))
            kind = g.split("|")[0]
            for r in task.get("rows", []):
                r["_g"] = g
                (replay if kind.startswith("seqreplay") else sim)[mk][g.split("|", 1)[-1]].append(r)
    report: dict[str, Any] = {}
    for mk in sorted(set(replay) | set(sim)) + ["ALL"]:
        rg = {f"{m}|{k}": v for m, d in replay.items() for k, v in d.items()} if mk == "ALL" else \
            {f"{mk}|{k}": v for k, v in replay.get(mk, {}).items()}
        sg = {f"{m}|{k}": v for m, d in sim.items() for k, v in d.items()} if mk == "ALL" else \
            {f"{mk}|{k}": v for k, v in sim.get(mk, {}).items()}
        entry: dict[str, Any] = {}
        if rg:
            rep = _boot(rg, _replay_pair)
            entry["replay"] = rep
            entry["verdict"] = verdict(rep)
        tags = sorted({k.split("_", 1)[1].removesuffix("_full") for g in sg.values() for r in g
                       for k in r if k.startswith("incumbent_") and isinstance(r[k], dict)})
        for vol in tags:
            if sg:
                entry[f"simulated_{vol}"] = _boot(sg, lambda gs, vol=vol: (
                    _sim_metrics([r for g in gs for r in g], "incumbent", vol),
                    _sim_metrics([r for g in gs for r in g], "challenger", vol)))
        report[mk] = entry
    print(json.dumps(report, indent=1, default=float))


if __name__ == "__main__":
    main(sys.argv[1:])
