"""Financial evaluation of federated learning (F41): what the learned parameters would do
to the successor engine's lending outcomes, in an isolated research scenario.

Reporting learned statistics is not enough: the learned full-cure probability and
execution slippage are substituted into the successor's borrower and execution models on
the SAME scenario paths, and capacity, expected loss and borrower outcomes are compared with
the engine's current assumptions. Research only: nothing here changes a lending parameter;
adoption needs a new methodology version, independent validation and signed human approval.
The learned recovery duration is applied as a change of the liquidation delay: the learned
duration (sessions) minus the engine's modelled mean recovery duration at the same exposure,
bounded to [-L, +10] sessions; the recovery surfaces for the new delays are built for the
variant (isolated research model)."""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

KEYS = ("expected_loss_lifetime", "loss_es", "p_margin_call", "p_sale", "p_complete_liquidation",
        "borrower_execution_cost", "expected_sale_gross", "net_economic_cash_flow")


def financial_effect(model: Any, learned: dict[str, Any], appetite: Any, econ: Any, borrower: Any = None,
                     exposure_ltv: float = 0.5) -> dict[str, Any]:
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import lifecycle as LC
    pol = LC.Policy()
    bor0 = borrower or LC.Borrower()
    b = exposure_ltv * model.mv
    base = V3.evaluate(model, b, bor0, pol, econ)
    cap0 = V3.search(model, appetite, bor0, pol, econ)
    bor1 = bor0
    if learned.get("p_cure_full") is not None:
        pc = float(min(max(learned["p_cure_full"], 0.0), 1.0 - bor0.p_cure_partial))
        bor1 = replace(bor0, p_cure_full=pc)
    m1 = model
    factor = None
    gross = float(base.get("expected_sale_gross") or 0.0)
    cost_frac = float(base.get("borrower_execution_cost") or 0.0) / gross if gross > 0 else None
    if learned.get("slippage_fraction") is not None and cost_frac:
        factor = float(min(max(learned["slippage_fraction"] / cost_frac, 0.25), 4.0))
        m1 = copy.copy(model)
        m1.impact_k = model.impact_k * factor
        m1.cache = {}
    dur: dict[str, Any] = {"learned_log": learned.get("recovery_duration_log"), "applied": False}
    if learned.get("recovery_duration_log") is not None:
        import math
        learned_sessions = float(math.exp(float(learned["recovery_duration_log"])))
        modelled = float(base.get("mean_recovery_duration_sessions") or 0.0)
        L0 = int(model.contract.liquidation_delay_sessions)
        shift = int(max(-L0, min(10, round(learned_sessions - modelled)))) if modelled > 0 else 0
        dur.update({"learned_sessions": learned_sessions, "modelled_sessions": modelled, "delay_shift_sessions": shift})
        if shift != 0:
            m1 = replace(m1, contract=replace(model.contract, liquidation_delay_sessions=L0 + shift), cache={},
                         fallback_state={}, surfaces=dict(model.surfaces),
                         surface_fingerprints=dict(model.surface_fingerprints))
            dur["applied"] = True
        else:
            dur["reason"] = "learned duration matches the modelled one within a session (or no recoveries)"
    var = V3.evaluate(m1, b, bor1, pol, econ)
    cap1 = V3.search(m1, appetite, bor1, pol, econ)
    return {"exposure": b, "exposure_ltv": exposure_ltv,
            "engine_assumptions": {"p_cure_full": bor0.p_cure_full, "impact_k": model.impact_k,
                                   "execution_cost_fraction": cost_frac},
            "learned": learned, "applied": {"p_cure_full": bor1.p_cure_full, "impact_multiplier": factor},
            "baseline": {k: base.get(k) for k in KEYS} | {"cri_capacity": cap0.final},
            "with_learned": {k: var.get(k) for k in KEYS} | {"cri_capacity": cap1.final},
            "delta": {"cri_capacity": cap1.final - cap0.final,
                      **{k: (var.get(k) or 0.0) - (base.get(k) or 0.0) for k in KEYS}},
            "recovery_duration": dur,
            "status": "research only: no lending parameter changed"}
