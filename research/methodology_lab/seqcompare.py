"""Recovery sequencing: incumbent vs recovery-optimized sequencing (8 Dec 2026).

Protocol: docs/research/RECOVERY_SEQUENCING_PROTOCOL.md (pre-registered before any result).

* ``replay_basket`` (test A, primary): a multi-holding loan decided by the product's
  ``ttc_decision`` and monitored session by session with ``v3_monitor`` on real daily history,
  the borrower never topping up. When a sale is ordered, the planner under test sizes it on the
  model at that date; the order executes on the following real sessions at the allowed share of
  each session's real volume (times the planner's pace), at the close less the selling cost at
  that pace, and monitoring resumes on what is left. At maturity the borrower defaults and the
  remainder is sold. Only the planner differs between the two runs of a loan.
* ``sim_cases`` (test B): the same basket and date put in a margin call (2% and 8% past the call
  level) and in a default; both orders executed on 20,000 fresh block-sampled paths, and at half
  the volume.

Data: the examined datasets, dates before the RC1 locked period only.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from datetime import date
from typing import Any

import numpy as np

PLAN_PATHS = 8000          # research speed for both planners (the product uses 50,000)
AFTER = 5
EVAL_PATHS = 20000


def _model(lab: Any, market: str, qty: dict[str, float], as_of: date, contract: dict[str, Any],
           ceil: dict[str, float], remaining_days: int) -> tuple[Any, dict[str, int], dict[str, str]]:
    from app.candidate.engine import data_key
    lr = {"market": market, "positions": [{"symbol": s, "quantity": q} for s, q in qty.items() if q > 1e-9],
          "as_of": as_of.isoformat(), "contract": contract, "policy": ceil, "n_paths": 200}
    (_mk, pos, c, lp, n_paths, seed, mode, _b, policy, _e, liq, cash, partial) = lab._v3_inputs(lr)
    c = replace(c, tenor_days=max(1, int(remaining_days)))
    m = lab._v3_model(pos, c, lp, min(n_paths, 1000), seed, cash, liq, mode, partial, policy, surfaces=False)
    return m, policy.delays(c), {data_key(h): h.asset_id for h in pos.holdings}


CHALLENGER = "v1"          # "v1": recovery_opt; "v2": recovery_lp (protocol addendum A)


def _plan(which: str, m: Any, debt: float, delays: dict[str, int], kind: str) -> dict[str, Any]:
    from app.rc2.v3 import recovery_lp as RL
    from app.rc2.v3 import recovery_opt as RO
    from app.rc2.v3 import ttc as T
    from app.rc2.v3 import ttc_recovery as TR
    pol = T.TTCPolicy(paths=PLAN_PATHS)
    if which == "incumbent":
        out = TR.plan(m, debt, delays, kind, 0.0, pol)
        out["pace"] = {k: 1.0 for k in (out.get("order_quantity") or {})}
        return out
    if CHALLENGER == "v2":
        return RL.plan(m, debt, delays, kind, 0.0, pol)
    return RO.plan(m, debt, delays, kind, 0.0, pol)


def _costs(m: Any) -> dict[str, dict[str, float]]:
    """Per instrument: participation, extra cost, impact constant and volatility (the executor's)."""
    out = {}
    for j, i in enumerate(m.ins):
        out[str(i.key)] = {"participation": float(i.participation), "extra": float(i.extra_cost),
                           "k": float(m.impact_k), "sigma": float(m.sc.sigma[0, 0, j])}
    return out


def replay_basket(lab: Any, market: str, weights: dict[str, float], d0: date, sessions: list[date],
                  closes: dict[str, dict[date, float]], volumes: dict[str, dict[date, float]], size: float,
                  planner: str, tenor_days: int = 30, grace: int = 1, rate: float = 0.10,
                  spy: int = 252) -> dict[str, Any]:
    contract = {"tenor_days": tenor_days, "margin_call_grace_sessions": grace, "annual_rate": rate}
    ceil = {"listed_equity_ltv": 0.95, "etf_ltv": 0.95, "crypto_ltv": 0.95}
    syms = list(weights)
    pos = [{"symbol": s, "market_value": size * w} for s, w in weights.items()]
    dec = lab.ttc_decision({"market": market, "positions": pos, "as_of": d0.isoformat(), "contract": contract,
                            "policy": ceil, "n_paths": 200})
    if "approved_amount" not in dec:
        return {"date": d0.isoformat(), "planner": planner,
                "error": str(dec.get("status") or dec.get("reason") or "unsupported")[:120]}
    qty = {s: size * w / closes[s][d0] for s, w in weights.items()}
    debt = float(dec["approved_amount"])
    debt0, v0 = debt, size
    out: dict[str, Any] = {"date": d0.isoformat(), "planner": planner, "symbols": syms, "ltv0": debt / size,
                           "orders": [], "calls": 0}
    if debt <= 0:
        return {**out, "loss": 0.0, "loss_default_at_maturity": 0.0}
    n = round(tenor_days * spy / 365)
    future = [s for s in sessions if s > d0 and all(s in closes[x] for x in syms)][:n]
    open_call, age = False, 0
    order: dict[str, Any] | None = None
    watch_until: int | None = None
    last_cost = {s: 0.002 for s in syms}
    for k, t in enumerate(future):
        debt *= 1 + rate / spy
        px = {s: closes[s][t] for s in syms}
        if sum(qty.values()) <= 1e-12 or debt <= 0:
            break
        if order is not None:
            _fill(order, qty, px, volumes, t, k)
            debt -= order.pop("_proceeds_now", 0.0)
            if order["done"] or k - order["start"] + 1 >= order["window"]:
                order["sessions_to_cash"] = k - order["start"] + 1 + order["settle"]
                out["orders"].append({x: v for x, v in order.items() if not x.startswith("_")})
                watch_until = k + order["settle"] + AFTER
                order = None
            continue
        value = sum(qty[s] * px[s] for s in syms)
        req = {"market": market, "positions": [{"symbol": s, "quantity": q} for s, q in qty.items() if q > 1e-9],
               "as_of": t.isoformat(), "debt": debt, "contract": contract, "policy": ceil,
               "remaining_days": max(1, tenor_days - round((k + 1) * 365 / spy)), "open_call": open_call,
               "call_age_sessions": age, "conditional": False, "recovery_target": "notice", "n_paths": 200}
        mon = lab.v3_monitor(req)
        st = int(mon.get("stage", 0))
        sell = st == 4 or (open_call and age >= grace and st >= 3)
        if st >= 3 and watch_until is not None and k <= watch_until:
            out["failed_restoration"] = True
        if sell:
            t0 = time.perf_counter()
            try:
                m, delays, sym = _model(lab, market, qty, t, contract, ceil,
                                        max(1, tenor_days - round((k + 1) * 365 / spy)))
                plan = _plan(planner, m, debt, delays, "restore")
            except Exception as exc:  # noqa: BLE001 - recorded; the loan stops here
                out["error"] = f"plan: {type(exc).__name__}: {str(exc)[:120]}"
                break
            costs = _costs(m)
            oq = {sym.get(i, i): float(v) for i, v in (plan.get("order_quantity") or {}).items()}
            pace = {sym.get(i, i): float(v) for i, v in (plan.get("pace") or {}).items()}
            cinfo = {sym.get(i, i): v for i, v in costs.items()}
            for s in syms:
                c = cinfo.get(s)
                if c:
                    last_cost[s] = min(0.99, c["extra"] + c["k"] * c["sigma"] * math.sqrt(min(1.0, c["participation"])))
            order = {"start": k, "on": t.isoformat(), "mode": plan.get("order_mode"), "strategy": plan.get("strategy"),
                     "stage": st, "value_at_order": value, "debt_at_order": debt,
                     "planned": oq, "pace": pace, "cinfo": cinfo, "remaining": dict(oq), "sold_value": 0.0,
                     "selling_cost": 0.0, "done": False, "settle": int(m.settle),
                     "window": 10 if plan.get("order_mode") == "restore" else 120,
                     "plan_seconds": time.perf_counter() - t0}
            open_call, age = False, 0
            if sum(oq.values()) <= 1e-12:
                order = None
                continue
            _fill(order, qty, px, volumes, t, k)
            debt -= order.pop("_proceeds_now", 0.0)
            if order["done"]:
                order["sessions_to_cash"] = 1 + order["settle"]
                out["orders"].append({x: v for x, v in order.items() if not x.startswith("_")})
                watch_until = k + order["settle"] + AFTER
                order = None
            continue
        if st >= 3 and not open_call:
            open_call, age = True, 0
            out["calls"] += 1
        elif open_call and st < 3:
            open_call, age = False, 0
        if open_call:
            age += 1
    if order is not None:
        order["sessions_to_cash"] = len(future) - order["start"] + order["settle"]
        out["orders"].append({x: v for x, v in order.items() if not x.startswith("_")})
    last = future[-1] if future else d0
    left = sum(qty[s] * closes[s][last] * (1 - last_cost[s]) for s in syms)
    gone = sum(qty.values()) <= 1e-12
    out.update({"loss": (max(0.0, debt - left) / debt0) if gone else 0.0,
                "loss_default_at_maturity": max(0.0, debt - left) / debt0,
                "sold_value": sum(o["sold_value"] for o in out["orders"]),
                "selling_cost": sum(o["selling_cost"] for o in out["orders"]),
                "collateral_value_start": v0,
                "failed_restoration": bool(out.get("failed_restoration", False))})
    return out


def _fill(order: dict[str, Any], qty: dict[str, float], px: dict[str, float],
          volumes: dict[str, dict[date, float]], t: date, k: int) -> None:
    proceeds = 0.0
    for s, rem in order["remaining"].items():
        if rem <= 1e-12 or s not in qty:
            continue
        c = order["cinfo"].get(s) or {"participation": 0.1, "extra": 0.002, "k": 0.0, "sigma": 0.0}
        pace = float(order["pace"].get(s, 1.0))
        part = pace * c["participation"]
        cap = part * float(volumes.get(s, {}).get(t) or 0.0)
        f = min(rem, cap, qty[s])
        if f <= 0:
            continue
        cost = min(0.99, c["extra"] + c["k"] * c["sigma"] * math.sqrt(min(1.0, part)))
        gross = f * px[s]
        proceeds += gross * (1 - cost)
        order["sold_value"] += gross
        order["selling_cost"] += gross * cost
        order["remaining"][s] = rem - f
        qty[s] -= f
    order["_proceeds_now"] = proceeds
    order["done"] = all(v <= 1e-9 for v in order["remaining"].values())


def sim_cases(lab: Any, market: str, weights: dict[str, float], d: date, size: float, tenor_days: int = 30,
              grace: int = 1, rate: float = 0.10) -> list[dict[str, Any]]:
    """Test B: both planners on the same model; executed on fresh block-sampled paths."""
    from app.rc2.v3 import recovery_lp as RL
    from app.rc2.v3 import recovery_opt as RO
    from app.rc2.v3 import ttc as T
    from app.rc2.v3 import ttc_recovery as TR
    contract = {"tenor_days": tenor_days, "margin_call_grace_sessions": grace, "annual_rate": rate}
    ceil = {"listed_equity_ltv": 0.95, "etf_ltv": 0.95, "crypto_ltv": 0.95}
    qty0 = {}
    import app.lab.data as labdata
    bars = labdata.dataset(market)["bars"]
    for s, w in weights.items():
        row = next((r for r in reversed(bars[s]) if r["date"] <= d and (r["close"] or r["adj_close"])), None)
        if row is None:
            return [{"date": d.isoformat(), "error": f"no price for {s}"}]
        qty0[s] = size * w / float(row["close"] or row["adj_close"])
    m, delays, _sym = _model(lab, market, qty0, d, contract, ceil, tenor_days)
    pol = T.TTCPolicy(paths=PLAN_PATHS)
    t = T.assess(m, pol, action_delay=int(delays["call_and_grace"]))
    call = float(t["call_amount"])
    rows = []
    for case, debt, kind in (("call +2%", 1.02 * call, "restore"), ("call +8%", 1.08 * call, "restore"),
                             ("default", call, "full")):
        t0 = time.perf_counter()
        ch = (RL if CHALLENGER == "v2" else RO).plan(m, debt, delays, kind, 0.0, pol)
        secs = time.perf_counter() - t0
        if not ch.get("order_needed"):
            rows.append({"date": d.isoformat(), "case": case, "order_needed": False})
            continue
        inc = ch["incumbent"]
        p = T.prepare(m, int(delays["call_and_grace"]))
        keys = [h.key for h in p.holdings]
        q_inc = np.array([float(inc["order_quantity"].get(k, 0.0)) for k in keys])
        q_ch = np.array([float(ch["order_quantity"].get(k, 0.0)) for k in keys])
        pace_ch = np.array([float(ch["pace"].get(k, 1.0)) for k in keys])
        res: dict[str, Any] = {"date": d.isoformat(), "case": case, "kind": kind, "order_needed": True,
                               "incumbent_mode": inc["order_mode"], "challenger_mode": ch["order_mode"],
                               "challenger_strategy": ch.get("strategy"), "challenger_seconds": secs,
                               "collateral_value": float(sum(h.value for h in p.holdings)), "obligation": debt}
        models = ((("base", 1.0, "block", False), ("half_volume", 0.5, "block", False)) if CHALLENGER != "v2" else
                  (("block", 1.0, "block", False), ("block_half", 0.5, "block", False),
                   ("feedback", 1.0, "feedback", False), ("crash", 1.0, "block", True),
                   ("crash_half", 0.5, "block", True)))
        for label, vs, sampling, crash in models:
            # Joint crash: every holding takes its shocks together (no diversification).
            pe = replace(p, common=None) if crash else p
            for full_window in (False, True):
                window = T.SALE_WINDOW if full_window else TR.SALE_SESSIONS
                sim = RO.Simulator(m, pe, debt, int(delays["next_observation"]), pol, paths=EVAL_PATHS, seed=90210,
                                   sampling=sampling, volume_scale=vs, window=window,
                                   check_residual=not full_window)
                tag = f"{label}{'_full' if full_window else ''}"
                for who, q, pace in (("incumbent", q_inc, np.ones(len(keys))), ("challenger", q_ch, pace_ch)):
                    o = sim.run(q, pace)
                    res[f"{who}_{tag}"] = {"p_success": o.p_success, "p_full": o.p_full,
                                           "market_value_sold": o.market_value_sold, "selling_cost": o.selling_cost,
                                           "sessions_to_cash": o.sessions_to_cash,
                                           "expected_shortfall": o.expected_shortfall}
        rows.append(res)
    return rows
