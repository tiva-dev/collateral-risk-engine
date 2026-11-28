"""RC2 research: binding-constraint attribution of RC1's lendable value.

For one collateral position at one decision date, RC1's engine (frozen
configuration) is evaluated once as is and then with exactly one constraint
relaxed at a time, holding every other assumption fixed; then with all of them
relaxed together and with each one restored from that all-relaxed state
(leave-one-out), which measures overlapping conservatism: a constraint that
binds only once the others are relaxed is masked by them.

These ablations are diagnostics. None is a proposal to relax a parameter: a
relaxation's uplift says how much lending value that component currently
removes, not that removing it would be prudent.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from datetime import time as dtime
from typing import Any

from app.candidate.engine import CandidateEngine, data_key
from app.candidate.rc import rc_config
from app.core.models import Holding, Loan, MarketData, Policy
from app.credit.interest import InterestPolicy
from app.liquidation.policy import LiquidationExecutionPolicy

# name -> (config overrides, execution-policy overrides, bar transform)
Bars = dict[str, list[dict[str, Any]]]


def _volume_x(k: float) -> Callable[[Bars], Bars]:
    def f(bars: Bars) -> Bars:
        return {key: [{**b, "volume": b["volume"] * k} for b in v] for key, v in bars.items()}
    return f


RELAXATIONS: dict[str, tuple[dict[str, Any], dict[str, Any], Callable[[Bars], Bars] | None]] = {
    "liquidity_volume_x10": ({}, {}, _volume_x(10.0)),
    "liquidation_horizon_250": ({"max_exit_sessions": 250}, {}, None),
    "price_risk_horizon_1": ({"headroom_sessions": 1, "headroom_mode": "fixed"}, {}, None),
    "no_delays": ({}, {"margin_call_grace_observations": 0, "liquidation_delay_observations": 0,
                       "settlement_delay_observations": 0}, None),
    "volatility_no_uncertainty": ({"uncertainty_z": 0.0}, {}, None),
    "no_stale_suspension_limits": ({"no_fill_share_of_stale": 0.0, "suspension_floor": 0.0,
                                    "price_limit_scenarios": False}, {}, None),
    "coverage_conf_95": ({"margin_call_confidence": 0.95, "forced_confidence": 0.90}, {}, None),
    "no_regime_conditioning": ({"regime_conditioning": False}, {}, None),
    "no_market_impact": ({"impact_coefficient": 0.0, "spread_stress_multiplier": 1.0}, {}, None),
}
# Not engine reruns: derived from every evaluation.
DERIVED = ("capacity_utilisation_1", "no_contractual_ceiling")


def _evaluate(holdings: list[Holding], bars: Bars, prices: dict[str, float], as_of: datetime, prior: Any,
              rate: float, ccy: str, cfg_over: dict[str, Any], ex_over: dict[str, Any], seed: int,
              n_paths: int) -> dict[str, Any]:
    cfg = replace(rc_config(n_paths=n_paths), **cfg_over)
    ex = replace(LiquidationExecutionPolicy(), **ex_over)
    md = {h.stable_key: MarketData(h.asset_id, prices[h.asset_id], timestamp=as_of) for h in holdings}
    try:
        ev = CandidateEngine(cfg, prior).evaluate(
            "lvattr", holdings, Loan(1.0, currency=ccy), Policy.default(), md,
            bars={data_key(h): bars[data_key(h)] for h in holdings if data_key(h) in bars}, execution_policy=ex,
            interest_policy=InterestPolicy(rate, accrual_frequency="monthly", compounding="compound"),
            as_of=as_of, seed=seed, plan=False)
    except ValueError as exc:
        return {"error": str(exc)[:200]}
    v = ev.portfolio_market_value or 0.0
    if ev.data_status != "ok" or v <= 0:
        return {"error": f"data_status={ev.data_status}"}
    th = ev.thresholds
    u = cfg.capacity_utilisation
    unc, ceil = max(0.0, th["initial_capacity_uncapped"]), th["client_ceiling"]
    return {"approved": min(unc, ceil) * u / v, "uncapped": unc * u / v, "ceiling": ceil * u / v,
            "uncapped_full_util": unc / v, "approved_full_util": min(unc, ceil) / v,
            "margin_call": th["margin_call"] / v, "headroom_sessions": th.get("headroom_sessions"),
            "exec_sessions_p95": th.get("execution_sessions_p95_mc"),
            "lending_eligible_share": sum(a.market_value for a in ev.asset_results if a.lending_value_eligible) / v,
            "slippage_rate": max((a.estimated_slippage_rate for a in ev.asset_results), default=None),
            "notes": sorted({n[:80] for a in ev.asset_results for n in a.notes})[:4]}


def attribute(holdings: list[Holding], bars: Bars, prices: dict[str, float], d: date, prior: Any, rate: float,
              ccy: str, seed: int, n_paths: int, extra_bars: dict[str, Bars] | None = None) -> dict[str, Any]:
    """All ablations for one position. ``extra_bars``: alternative input data (for example
    another missing-volume assumption), each evaluated with the base configuration."""
    as_of = datetime.combine(d, dtime(21), UTC)

    def run(cfg_over: dict[str, Any], ex_over: dict[str, Any], b: Bars) -> dict[str, Any]:
        return _evaluate(holdings, b, prices, as_of, prior, rate, ccy, cfg_over, ex_over, seed, n_paths)

    out: dict[str, Any] = {"base": run({}, {}, bars)}
    for name, (c, e, f) in RELAXATIONS.items():
        out[name] = run(c, e, f(bars) if f else bars)
    all_c: dict[str, Any] = {}
    all_e: dict[str, Any] = {}
    all_f = [f for _, _, f in RELAXATIONS.values() if f]
    for c, e, _ in RELAXATIONS.values():
        all_c.update(c)
        all_e.update(e)

    def all_bars(skip: Callable[[Bars], Bars] | None = None) -> Bars:
        b = bars
        for f in all_f:
            if f is not skip:
                b = f(b)
        return b
    out["all_relaxed"] = run(all_c, all_e, all_bars())
    for name, (c, e, f) in RELAXATIONS.items():
        cc = {k: v for k, v in all_c.items() if k not in c}
        ee = {k: v for k, v in all_e.items() if k not in e}
        out[f"all_but:{name}"] = run(cc, ee, all_bars(skip=f))
    for name, b in (extra_bars or {}).items():
        out[name] = run({}, {}, b)
    return out
