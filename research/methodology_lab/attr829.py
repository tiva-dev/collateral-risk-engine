"""Path 829 attribution (founder review #71 A): the original v0.3.1 GTCO NGN 100m path,
reproduced with the ORIGINAL code, inputs and decision sequence, plus a controlled
counterfactual that changes only order continuity.

* ``original``: commit 81f9d43 (the final v0.3.1 evidence, run 46271444675), built and
  decided exactly as its ``run_rc2v31`` did; the lifecycle is run at the decided amount
  with the same traced paths. The trace of path 829 must equal the one in that run's log.
* ``continuity``: the same commit with one change to ``app/rc2/v3/lifecycle.py``: when an
  order is escalated or re-planned while quantity is already executable, that quantity
  keeps selling during the new latency (only the added quantity waits). Same paths, same
  seeds, same amount, same decision rules. Every difference is attributable to the
  escalation gap.

Run inside the validation workflow (checkout with full history). Prints one ``ATTR829``
line with the gzip/base64 JSON result.
"""

from __future__ import annotations

import base64
import gzip
import json
import shutil
import subprocess
import sys
from pathlib import Path

COMMIT = "81f9d43"
GROUP = "rc2v31|GTCO|1e+08|2026-11-25|observed"
TRACE = [829, 939, 692, 297, 292]

PATCH = [
    ("    order_start = np.zeros(m, dtype=int)\n",
     ("    order_start = np.zeros(m, dtype=int)\n"
      "    live_q = np.zeros((m, n))      # counterfactual: quantity already executable keeps selling\n")),
    ("""    def start_full(mask: np.ndarray, t: int, why: int) -> None:
        \"\"\"Full recovery: repay the obligation in full (selective) or sell everything.\"\"\"
        if not mask.any():
            return
        idx = np.flatnonzero(mask)
""", """    def start_full(mask: np.ndarray, t: int, why: int) -> None:
        \"\"\"Full recovery: repay the obligation in full (selective) or sell everything.\"\"\"
        if not mask.any():
            return
        idx = np.flatnonzero(mask)
        _prev = order[idx].copy()
        _live = ((status[idx] >= 4) & (status[idx] != 9) & (t >= order_start[idx]))[:, None]
"""),
    ("""        order_start[idx] = t + 1 + L
        status[idx] = 5
""", """        live_q[idx] = np.where(_live, np.minimum(_prev, order[idx]), 0.0)
        order_start[idx] = t + 1 + L
        status[idx] = 5
"""),
    ("""        good, bad = idx[ok], idx[~ok]
        order[good] = qq[ok]
""", """        good, bad = idx[ok], idx[~ok]
        _prev = order[good].copy()
        _live = ((status[good] >= 4) & (status[good] != 9) & (t >= order_start[good]))[:, None]
        order[good] = qq[ok]
        live_q[good] = np.where(_live, np.minimum(_prev, order[good]), 0.0)
"""),
    ("""        selling = (status >= 4) & (status != 9) & (t >= order_start) & (order.sum(axis=1) > 1e-12)
        if selling.any():
            vol = sc.volume[:, t]
            capq = np.where(selling[:, None], np.minimum(np.minimum(order, q), part * vol), 0.0)
""", """        exe = np.where((t >= order_start)[:, None], order, np.minimum(order, live_q))
        selling = (status >= 4) & (status != 9) & (exe.sum(axis=1) > 1e-12)
        if selling.any():
            vol = sc.volume[:, t]
            capq = np.where(selling[:, None], np.minimum(np.minimum(exe, q), part * vol), 0.0)
            np.maximum(0.0, live_q - capq, out=live_q)
"""),
]

RUNNER = r'''
import json, os, sys
# The worktree's code only (cwd stays the data root: the manifest's paths are relative to it).
sys.path[:] = [sys.argv[5]] + [p for p in sys.path if p not in ("", os.getcwd())]
import numpy as np
import research.methodology_lab.candidate_validation as CV
from app.simulations.run_official_validation import _load_replay_inputs
from app.rc2.assess import LenderPolicy, Position
from app.rc2.contract import ContractTerms
from app.rc2.v3 import engine as V3
from app.rc2.v3 import lifecycle as LC
manifest, group, trace, amount = sys.argv[1], sys.argv[2], json.loads(sys.argv[3]), sys.argv[4]
bars, _ = _load_replay_inputs(json.loads(open(manifest).read()))
tasks, _ = CV.build_tasks("rc2v31-NGX", bars)
t = next(x for x in tasks if x["group"] == group)
pos = Position(t["holdings"], t["bars_rc2"], t["prices"], t["origination"], t["priors"], t["ccy"])
m = V3.build(pos, ContractTerms(annual_rate=t["rate"]), LenderPolicy(), paths=CV.V31_PATHS, cash=t["cash"],
             liquidity=t["liquidity"], mode=t["mode"], surface_paths=CV.V31_SURFACE_PATHS)
econ = LC.Economics(funding_rate=0.20 if t["ccy"] == "NGN" else 0.05)
pol = LC.Policy()
out = {"modules": {"candidate_validation": CV.__file__, "engine": V3.__file__, "lifecycle": LC.__file__},
       "paths": m.paths, "seed": m.seed, "contract": {"grace": m.contract.margin_call_grace_sessions,
       "latency": m.contract.liquidation_delay_sessions}}
if amount == "decide":
    dec = V3.decision(m, V3.Appetite(), LC.Borrower(), pol, econ, LenderPolicy(), requested_amount=0.5 * m.value,
                      escalate=t["mode"] == "admissible")
    b = float(dec["final_amount"])
    out["decision"] = {"final_amount": b, "final_ltv": dec["final_ltv"], "binding": dec.get("binding")}
else:
    b = float(amount)
res = V3.run(m, b, LC.Borrower(), pol, econ)
tr = V3.run(m, b, LC.Borrower(), pol, econ, trace_paths=trace)
s = res.summary()
out["amount"] = b
out["summary"] = {k: s.get(k) for k in ("expected_loss_lifetime", "expected_loss_se", "p_loss", "loss_es", "p_sale",
                                        "p_full_recovery", "p_complete_liquidation", "loss_share_by_cause")}
out["loss"] = [float(x) for x in res.loss]
out["sold_net"] = [float(x) for x in res.sold_net]
out["traces"] = {str(i): {"loss": float(tr.loss[i]), "trace": CV._compact_trace(tr.details["trace"][i])} for i in trace}
print("RESULT " + json.dumps(out, default=str))
'''


def _variant(src: Path, dst: Path, patch: bool) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git"))
    if patch:
        p = dst / "app/rc2/v3/lifecycle.py"
        s = p.read_text()
        for a, b in PATCH:
            if s.count(a) != 1:
                raise SystemExit(f"patch anchor not unique/absent: {a[:60]!r}")
            s = s.replace(a, b)
        p.write_text(s)


def _run(root: Path, manifest: str, amount: str) -> dict:
    import os
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    r = subprocess.run([sys.executable, "-c", RUNNER, str(Path(manifest).resolve()), GROUP, json.dumps(TRACE), amount,
                        str(root)], cwd=Path.cwd(), env=env, capture_output=True, text=True, timeout=5400, check=False)
    line = next((x for x in r.stdout.splitlines() if x.startswith("RESULT ")), None)
    if line is None:
        raise SystemExit(f"{root} failed: {r.stderr[-3000:]}")
    out = json.loads(line[7:])
    out["code_root"] = str(root)
    return out


def main() -> None:
    manifest = sys.argv[1]
    repo = Path(__file__).resolve().parents[2]
    base = Path("/tmp/attr829")
    base.mkdir(exist_ok=True)
    wt = base / "v031"
    if not wt.exists():
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(wt), COMMIT], check=True)
    _variant(wt, base / "original", patch=False)
    _variant(wt, base / "continuity", patch=True)
    orig = _run(base / "original", manifest, "decide")
    cf = _run(base / "continuity", manifest, str(orig["amount"]))
    lo, lc_ = orig["loss"], cf["loss"]
    diff = [i for i in range(len(lo)) if abs(lo[i] - lc_[i]) > 1e-6]
    out = {"commit": COMMIT, "group": GROUP, "original": {k: v for k, v in orig.items() if k not in ("loss", "sold_net")},
           "continuity": {k: v for k, v in cf.items() if k not in ("loss", "sold_net")},
           "paths_with_different_loss": len(diff),
           "differences": [{"path": i, "loss_original": lo[i], "loss_continuity": lc_[i],
                            "sold_net_original": orig["sold_net"][i], "sold_net_continuity": cf["sold_net"][i]}
                           for i in diff[:50]],
           "total_loss_original": sum(lo), "total_loss_continuity": sum(lc_)}
    print("ATTR829 " + base64.b64encode(gzip.compress(json.dumps(out, default=str).encode())).decode(), flush=True)
    Path("out").mkdir(exist_ok=True)
    Path("out/attr829.json").write_text(json.dumps(out, default=str, indent=1))


if __name__ == "__main__":
    main()
