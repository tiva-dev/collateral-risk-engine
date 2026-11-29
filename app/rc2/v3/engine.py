"""RC2 v0.3 origination: recoverability, integrated lifecycle, appetite frontier.

The lending decision is the largest drawdown obligation, within the institutional
ceiling, at which the *complete* lifecycle (``lifecycle.run``: monitoring, cures,
recovery, maturity, cash flows) meets the institution's selected risk appetite on
common scenario paths. Utilisation and the ceiling are part of the domain, the amount is
rounded, and every constraint is re-evaluated at the final rounded amount: an amount
that was not evaluated, or failed, is never reported as satisfying the appetite.

Search (expected loss is not monotone in exposure): a uniform grid over (0, ceiling],
bisection inside every feasible-to-infeasible bracket to a stated tolerance, and a
documented resolution: a feasible region narrower than one grid step that lies wholly
between two infeasible grid points can be missed; validation runs a dense scan to bound
that gap (``dense_check``).

No appetite approved: the frontier over a range of lifetime expected-loss appetites is
the result, and decisions are reported as conditional research assessments.
"""
from __future__ import annotations

import hashlib
import itertools
import math
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from typing import Any

import numpy as np

from app.candidate.config import CandidateConfig
from app.candidate.engine import data_key
from app.candidate.estimation import estimate_instrument
from app.candidate.rc import rc_config
from app.core.enums import AssetType
from app.liquidation.policy import LiquidationExecutionPolicy
from app.markets.profiles import profile_for_exchange
from app.rc2.assess import LenderPolicy, Position
from app.rc2.contract import ContractTerms, obligation_path
from app.rc2.v3 import lifecycle as lc
from app.rc2.v3.market import (
    SessionAudit,
    VolumeModel,
    classify,
    estimate_volume,
    pool_models,
    scenario_volume,
)
from app.rc2.v3.recovery import RecoverySurface, build_surface, validate
from app.rc2.v3.scenarios import Instrument, Scenarios, simulate

ENGINE = "rc2-v0.3"
MAX_HORIZON = 520
EXECUTION_FEE = LiquidationExecutionPolicy().execution_cost_rate
APPETITE_GRID = (0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025)
FIXED_REFERENCES = {"fixed_50": (0.50, 0.75), "fixed_64.6": (1 - 0.25 * math.sqrt(2), 0.75),
                    "fixed_78.8": (1 - 0.15 * math.sqrt(2), 0.85), "fixed_80": (0.80, 0.85)}


@dataclass
class Appetite:
    """The institution's risk appetite for one loan. ``approved`` False: research only."""
    expected_loss_lifetime: float | None = 0.001
    loss_es: float | None = None
    p_margin_call: float | None = None
    p_avoidable_intervention: float | None = None
    approved: bool = False
    label: str = "provisional research assumption (not an approved Tiva standard)"

    def check(self, s: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for k in ("expected_loss_lifetime", "loss_es", "p_margin_call", "p_avoidable_intervention"):
            lim = getattr(self, k)
            if lim is not None:
                v = s.get(k)
                out[k] = {"limit": lim, "value": v, "ok": v is not None and v <= lim + 1e-12}
                if k == "expected_loss_lifetime":
                    se = s.get("expected_loss_se")
                    out[k]["monte_carlo_se"] = se
                    out[k]["paths_with_loss"] = s.get("paths_with_loss")
                    out[k]["within_2se_of_limit"] = (se is not None and v is not None and abs(v - lim) <= 2 * se)
        return out


@dataclass
class Model:
    ins: list[Instrument]
    qty: np.ndarray
    cash: float
    value: float
    sigma0: np.ndarray
    settle: int
    grace: int
    impact_k: float
    ceiling: float
    sc: Scenarios
    draws: dict[str, np.ndarray]
    surf_mc: RecoverySurface
    surf_now: RecoverySurface
    contract: ContractTerms
    audits: dict[str, Any]
    evidence: dict[str, Any]
    seed: int
    paths: int
    timings: dict[str, float] = field(default_factory=dict)
    cache: dict[tuple[Any, ...], dict[str, Any]] = field(default_factory=dict)


MIN_TRADED_RETURN_SESSIONS = 250


def _sigma_parts(est: Any) -> dict[str, float]:
    """Decomposition of the daily volatility used: raw x sqrt(variance ratio), pooled, then the
    credible bound from the effective sample."""
    return {"sigma_raw": est.sigma_raw, "variance_ratio": est.variance_ratio, "sigma_own": est.sigma_own,
            "sigma_posterior": est.sigma_posterior, "sigma_used": est.sigma_used,
            "effective_observations": est.effective_observations, "pooling_weight": est.pooling_weight,
            "unchanged_close_share": est.stale_share, "sessions": est.sessions}


def _z_by_date(est: Any) -> dict[date, float]:
    dts = est.dates[-est.residuals.size:]
    return {d: float(z) for d, z in zip(dts, est.residuals, strict=True)}


def build(p: Position, c: ContractTerms, lp: LenderPolicy, paths: int = 1000, seed: int | None = None,
          cash: float = 0.0, liquidity: dict[str, float] | None = None, cfg: CandidateConfig | None = None,
          surface_paths: int = 1000) -> Model:
    """``liquidity``: explicit scenario median executable volume (shares per session) for
    instruments without execution evidence. Never derived from the collateral size."""
    t0 = time.perf_counter()
    cfg = cfg or rc_config(n_paths=paths)
    seed = seed if seed is not None else 90_000_000 + int(hashlib.sha256(
        f"{sorted(data_key(h) for h in p.holdings)}|{p.decision_date}".encode()).hexdigest()[:7], 16)
    ins, audits, vols, ests = [], {}, [], []
    settle = c.settlement_days
    for h in p.holdings:
        prof = profile_for_exchange(h.exchange)
        if prof is None:
            raise ValueError(f"{h.asset_id}: exchange {h.exchange} has no market profile")
        bars = p.bars.get(data_key(h), [])
        kept, audit, cls = classify("NGX" if prof.code == "NGX" else "US", bars, prof.daily_price_limit)
        est_all = estimate_instrument(data_key(h), kept, p.decision_date, p.priors.get(prof.code), prof.spread_floor,
                                      prof.spread_fallback, cfg)
        # Return model on sessions with confirmed trading where there are enough of them. Closes
        # carried forward on sessions without a reported trade are a data-quality property: in
        # the all-rows estimator they enter as zero returns, inflate the stale-price variance
        # ratio and shrink the effective sample, so quality becomes risk (review §6).
        traded = [b for b in kept if cls.get(b["bar_date"]) in ("traded", "off_calendar_traded")]
        est, return_basis = est_all, "all stored sessions (fewer than 250 sessions with confirmed trading)"
        if len(traded) >= MIN_TRADED_RETURN_SESSIONS:
            est_t = estimate_instrument(data_key(h), traded, p.decision_date, p.priors.get(prof.code),
                                        prof.spread_floor, prof.spread_fallback, cfg)
            if math.isfinite(est_t.sigma_used) and est_t.residuals.size >= 60:
                est, return_basis = est_t, f"sessions with confirmed trading ({len(traded)})"
        if not (math.isfinite(est.sigma_used) and est.residuals.size >= 60):
            raise ValueError(f"{h.asset_id}: insufficient price history for a return model "
                             f"({est.residuals.size} residuals)")
        vm = estimate_volume("NGX" if prof.code == "NGX" else "US", kept, cls, _z_by_date(est))
        audits[h.asset_id] = audit
        vols.append(vm)
        ests.append((h, est, prof, audit))
        settle = max(settle, prof.settlement_days)
    pooled = pool_models(vols)
    evidence: dict[str, Any] = {}
    for (h, est, prof, audit), vm in zip(ests, vols, strict=True):
        if vm.basis != "observed":
            liq = (liquidity or {}).get(h.asset_id)
            if liq is None:
                raise ValueError(f"{h.asset_id}: no execution evidence (fewer than 60 observed volume sessions); "
                                 "give an explicit liquidity scenario (median executable volume per session)")
            if pooled is not None:
                vm = scenario_volume(pooled, liq, f"median executable volume {liq:,.0f} shares per session, "
                                     "dynamics pooled from instruments with evidence (stated scenario, not evidence)")
            else:
                vm = VolumeModel(f"scenario: constant executable volume {liq:,.0f} shares per session, no "
                                 "dynamics and no zero-volume sessions (no instrument in the position has volume "
                                 "evidence; stated scenario, not evidence)", 0, float(liq), 0.0, 0.0, 0.0, 0.8)
        a: SessionAudit = audit
        p_s = max(1e-4, a.suspected_suspension_spells / max(1, a.calendar_sessions - a.data_gap_sessions))
        s_mean = a.suspected_suspension_sessions / a.suspected_suspension_spells if a.suspected_suspension_spells else 5.0
        part = min(prof.max_participation_rate, lp.max_participation_rate)
        px = p.prices[h.asset_id] * (1 - est.spread / 2)
        extra = est.spread / 2 * (cfg.spread_stress_multiplier - 1) + EXECUTION_FEE
        ins.append(Instrument(data_key(h), est, vm, prof.daily_price_limit, p_s, s_mean, px, est.spread, extra, part))
        evidence[h.asset_id] = {"volume_model": vm.summary(), "sessions": a.as_dict(),
                                "return_model": {"basis": return_basis, **_sigma_parts(est),
                                                 "all_sessions_estimator": _sigma_parts(est_all),
                                                 "sigma_daily_used": est.sigma_used, "residuals": int(est.residuals.size),
                                                 "tail_weight": est.tail_weight, "spread": est.spread,
                                                 "spread_source": est.spread_source},
                                "suspension": {"p_start_per_session": p_s, "mean_sessions": s_mean,
                                               "basis": "suspected (runs of 3-60 missing calendar sessions; longer "
                                                        "runs are data gaps)"},
                                "price_data_quality": {"missing_share": est.missing_share,
                                                       "unchanged_close_share": est.stale_share,
                                                       "note": "quality is reported, not converted into risk"}}
    qty = np.array([h.quantity for h in p.holdings], dtype=float)
    value = float(qty @ np.array([i.price for i in ins])) + cash
    base = lp.to_policy().base_ltv
    ceiling = (sum(h.quantity * p.prices[h.asset_id] * base.get(h.asset_type, 0.0) for h in p.holdings)
               + cash * base.get(AssetType.CASH, 1.0)) * lp.portfolio_cap
    tail = c.margin_call_grace_sessions + c.liquidation_delay_sessions + 120 + settle + 8
    if c.tenor_sessions + tail > MAX_HORIZON:
        raise ValueError(f"tenor of {c.tenor_days} days is beyond the supported horizon: at most "
                         f"{int((MAX_HORIZON - tail) * 7 / 5)} days (the lifecycle must reach maturity and the "
                         "recovery that may follow it)")
    H = int(c.tenor_sessions + tail)
    rng = np.random.default_rng(seed)
    sc = simulate(ins, paths, H, rng, lam=cfg.ewma_lambda)
    t1 = time.perf_counter()
    gdist = obligation_path(c, H + 200, "distress")
    s_mc = build_surface(ins, qty, c.margin_call_grace_sessions + c.liquidation_delay_sessions, settle, gdist, cfg.margin_call_confidence,
                         cfg.impact_coefficient, seed + 11, cfg.ewma_lambda, m_in=surface_paths)
    s_now = build_surface(ins, qty, c.liquidation_delay_sessions, settle, gdist, cfg.margin_call_confidence, cfg.impact_coefficient, seed + 13,
                          cfg.ewma_lambda, m_in=surface_paths)
    t2 = time.perf_counter()
    m = Model(ins, qty, cash, value, np.array([i.est.sigma_used for i in ins]), settle, c.margin_call_grace_sessions,
              cfg.impact_coefficient, ceiling, sc, lc.draws_for(paths, seed + 17), s_mc, s_now, c,
              {k: v.as_dict() for k, v in audits.items()}, evidence, seed, paths)
    m.timings = {"estimate_and_scenarios": t1 - t0, "recovery_surfaces": t2 - t1}
    return m


def evaluate(m: Model, obligation: float, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
             baseline: bool = False) -> dict[str, Any]:
    """Lifecycle summary at one drawdown obligation (cached: identical inputs, identical paths)."""
    key = (round(obligation, 4), borrower, policy, econ, baseline)
    if key not in m.cache:
        m.cache[key] = _evaluate(m, obligation, borrower, policy, econ, baseline)
    return m.cache[key]


def _evaluate(m: Model, obligation: float, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
              baseline: bool) -> dict[str, Any]:
    r = lc.run(m.sc, m.ins, m.qty, m.cash, obligation, m.contract, borrower, policy, econ, m.settle, m.impact_k,
               m.surf_mc, m.surf_now, m.sigma0, m.draws)
    base = None
    if baseline:
        b = lc.run(m.sc, m.ins, m.qty, m.cash, obligation, m.contract, borrower, replace(policy, monitoring="none"),
                   econ, m.settle, m.impact_k, m.surf_mc, m.surf_now, m.sigma0, m.draws)
        base = b.loss
    s = r.summary(baseline_loss=base)
    return s


@dataclass
class SearchResult:
    final: float
    sup: float
    target: float
    verified: dict[str, Any]
    evaluations: int
    tolerance: float
    grid_step: float
    grid: list[tuple[float, bool]]


def search(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
           utilisation: float = 0.925, rounding: float = 1000.0, grid_points: int = 24,
           tol_share: float = 0.002) -> SearchResult:
    cache: dict[float, dict[str, Any]] = {}
    need_base = appetite.p_avoidable_intervention is not None

    def ev(b: float) -> dict[str, Any]:
        b = round(b, 6)
        if b not in cache:
            cache[b] = evaluate(m, b, borrower, policy, econ, baseline=need_base)
        return cache[b]

    def feasible(b: float) -> bool:
        if b <= 0:
            return True
        chk = appetite.check(ev(b))
        return all(x["ok"] for x in chk.values())
    top = m.ceiling
    step = top / grid_points
    tol = max(tol_share * m.value, rounding)
    pts = [step * k for k in range(1, grid_points + 1)]
    # Zero is feasible by definition: including it brackets a feasible region below the
    # first grid point (a tight appetite or weak recoverability).
    flags = [(0.0, True)] + [(b, feasible(b)) for b in pts]
    best = max([b for b, f in flags if f], default=0.0)
    for (b1, f1), (b2, f2) in itertools.pairwise(flags):
        if f1 and not f2:
            lo, hi = b1, b2
            while hi - lo > tol:
                mid = 0.5 * (lo + hi)
                lo, hi = (mid, hi) if feasible(mid) else (lo, mid)
            best = max(best, lo)
    target = min(top, utilisation * best)
    final = math.floor(target / rounding) * rounding if rounding > 0 else target
    # The final amount must itself be feasible: otherwise step down to the largest
    # feasible evaluated (and rounded) amount below it.
    while final > 0 and not feasible(final):
        below = [b for b in sorted(cache) if b < final and feasible(b)]
        nxt = math.floor((below[-1] if below else 0.0) / rounding) * rounding
        final = nxt if nxt < final else final - rounding
    s = ev(final) if final > 0 else {}
    verified = {"amount": final, "constraints": appetite.check(s) if final > 0 else {},
                "all_satisfied": final <= 0 or all(x["ok"] for x in appetite.check(s).values()),
                "evaluated_at_final": final > 0}
    return SearchResult(final, best, target, verified, len(cache), tol, step,
                        [(round(b, 2), f) for b, f in flags])


def dense_check(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
                found: float, points: int = 120) -> dict[str, Any]:
    """Validation: the largest feasible amount on a dense grid, against the search."""
    grid = np.linspace(m.ceiling / points, m.ceiling, points)
    feas = [float(b) for b in grid if all(x["ok"] for x in appetite.check(evaluate(m, float(b), borrower, policy,
                                                                                         econ)).values())]
    best = max(feas, default=0.0)
    return {"dense_points": points, "dense_best": best, "search_sup": found,
            "missed_share_of_value": max(0.0, best - found) / max(m.value, 1e-12)}


def frontier(m: Model, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics, utilisation: float = 0.925,
             rounding: float = 1000.0, appetites: tuple[float, ...] = APPETITE_GRID) -> list[dict[str, Any]]:
    rows = []
    for a in appetites:
        r = search(m, Appetite(expected_loss_lifetime=a), borrower, policy, econ, utilisation, rounding)
        s = evaluate(m, r.final, borrower, policy, econ, baseline=True) if r.final > 0 else {}
        rows.append({"appetite_expected_loss_lifetime": a, "amount": r.final, "ltv": r.final / max(m.value, 1e-12),
                     "verified": r.verified["all_satisfied"], **{k: s.get(k) for k in (
                         "cash_disbursed", "expected_loss_lifetime", "expected_loss_annualised", "loss_es",
                         "expected_credit_loss", "interest_income", "fee_income", "funding_cost", "servicing_cost",
                         "recovery_cost", "unexpected_loss_capital", "net_income", "return_on_capital_annualised",
                         "p_margin_call", "p_avoidable_intervention", "p_necessary_intervention",
                         "borrower_execution_cost", "excess_collateral_sold", "retained_collateral_value",
                         "restricted_sessions_mean", "p_repeated_call")}})
    return rows


def compare(m: Model, borrower: lc.Borrower, econ: lc.Economics, cri_amount: float,
            cri_policy: lc.Policy | None = None) -> dict[str, Any]:
    """Controlled comparison on identical paths, contract, borrower draws and ceilings:
    origination (fixed references, CRI) x monitoring (conventional, CRI) x recovery
    (sell-all, selective), at matched exposure and at each policy's own amount."""
    cri = cri_policy or lc.Policy()
    out: dict[str, Any] = {"matched_exposure": {}, "own_amounts": {}}
    for name, (ltv, maint) in FIXED_REFERENCES.items():
        b_fixed = min(m.ceiling, ltv * m.value)
        conv_simple = lc.Policy(monitoring="conventional", recovery="sell_all", maintenance_ltv=maint, restore_ltv=ltv)
        conv_cri = lc.Policy(monitoring="conventional", recovery="selective", maintenance_ltv=maint, restore_ltv=ltv)
        cri_cri = lc.Policy(monitoring="cri", recovery="selective")
        rows = {}
        for label, pol in (("fixed+conventional+simple", conv_simple), ("fixed+conventional+cri_recovery", conv_cri),
                           ("fixed+cri_monitoring+cri_recovery", cri_cri)):
            rows[label] = _slim(evaluate(m, b_fixed, borrower, pol, econ, baseline=True))
        out["matched_exposure"][name] = {"amount": b_fixed, "ltv": b_fixed / m.value, "policies": rows}
        out["own_amounts"][name] = {"amount": b_fixed, **rows["fixed+conventional+simple"]}
    if cri_amount > 0:
        out["own_amounts"]["cri+cri+cri"] = {"amount": cri_amount, "policy": asdict(cri),
                                             **_slim(evaluate(m, cri_amount, borrower, cri, econ, baseline=True))}
    return out


def _slim(s: dict[str, Any]) -> dict[str, Any]:
    return {k: s.get(k) for k in ("ltv", "cash_disbursed", "expected_loss_lifetime", "loss_es", "p_loss",
                                  "net_income", "return_on_capital_annualised", "p_margin_call", "mean_calls",
                                  "p_avoidable_intervention", "share_of_calls_avoidable", "p_recovery",
                                  "borrower_execution_cost", "excess_collateral_sold", "retained_collateral_value",
                                  "restricted_sessions_mean", "unresolved_paths", "reconciliation_max_error")}


def recovery_validation(m: Model, k: int = 24, m_direct: int = 4000) -> dict[str, Any]:
    """Direct nested recovery at actual simulated states vs the surface and RC1's formula."""
    rng = np.random.default_rng(m.seed + 23)
    states = []
    mu = np.array([i.vol.mu for i in m.ins])
    sdx = np.array(m.surf_mc.meta["sd_x"])
    price = np.array([i.price for i in m.ins])
    w = m.qty * price / max(float(m.qty @ price), 1e-12)
    # Half the states at random, half from stressed states (top-decile volatility or
    # bottom-decile volume state), where the approximations differ most.
    tmax = min(64, m.sc.horizon)
    s_all = (m.sc.sigma[:, 1:tmax] / np.maximum(m.sigma0, 1e-12) * w).sum(axis=2)
    x_all = ((m.sc.x[:, 1:tmax] - mu) * w).sum(axis=2)
    stressed = np.argwhere((s_all >= np.quantile(s_all, 0.9)) | (x_all <= np.quantile(x_all, 0.1)))
    for j in range(k):
        if j % 2 and stressed.size:
            i, t = (int(v) for v in stressed[int(rng.integers(len(stressed)))])
            t += 1
        else:
            i = int(rng.integers(m.sc.level.shape[0]))
            t = int(rng.integers(1, tmax))
        vm = m.sc.sigma[i, t] / np.maximum(m.sigma0, 1e-12)
        x0 = m.sc.x[i, t]
        su = m.sc.susp[i, t]
        nu = float((w * np.exp(x0 - mu)).sum())
        states.append({"var_mult": vm, "x0": x0, "susp0": su, "qshare": 1.0, "stressed": bool(j % 2),
                       "s": float((w * vm).sum()),
                       "dx": float((w * (x0 - mu) / np.maximum(sdx, 1e-9)).sum()), "susp_frac": float((w * su).sum()),
                       "nu": nu})
    gdist = obligation_path(m.contract, m.sc.horizon + 200, "distress")
    h0 = 1.0 - float(m.surf_mc(np.array([1.0]), np.array([0.0]), np.array([1.0]), np.array([0.0]))[0])
    return validate(m.surf_mc, m.ins, m.qty, states, m.settle, gdist, m.impact_k, h0, m.seed + 29,
                    rc_config().ewma_lambda, m_direct)


def candidate_policies(user: lc.Policy) -> dict[str, lc.Policy]:
    """Monitoring and recovery policies evaluated jointly with the amount: the user's, CRI
    recoverability monitoring, and conventional maintenance monitoring at 65/75/85%
    restoring to the origination LTV, all with selective recovery. Each is judged by its
    complete lifecycle consequences on the same paths; none is assumed better."""
    out = {"selected": user, "cri_recoverability": lc.Policy(monitoring="cri", recovery="selective")}
    for mt in (0.65, 0.75, 0.85):
        out[f"maintenance_{int(mt * 100)}"] = lc.Policy(monitoring="conventional", recovery="selective",
                                                        maintenance_ltv=mt)
    return out


def decision(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
             lp: LenderPolicy, rounding: float = 1000.0, with_frontier: bool = True,
             with_compare: bool = True, optimise_policy: bool = True) -> dict[str, Any]:
    policies = candidate_policies(policy) if optimise_policy else {"selected": policy}
    results = {}
    for name, pol in policies.items():
        rr = search(m, appetite, borrower, pol, econ, lp.capacity_utilisation, rounding)
        at_p = evaluate(m, rr.final, borrower, pol, econ, baseline=True) if rr.final > 0 else {}
        results[name] = (rr, pol, at_p)
    # Largest verified amount; ties broken by fewer avoidable interventions.
    best_name = max(results, key=lambda k: (results[k][0].final if results[k][0].verified["all_satisfied"] else -1,
                                            -(results[k][2].get("p_avoidable_intervention") or 0.0)))
    r, policy, _ = results[best_name]
    policy_table = {k: {"final_ltv": v[0].final / max(m.value, 1e-12), "verified": v[0].verified["all_satisfied"],
                        "policy": asdict(v[1]), **{q: v[2].get(q) for q in (
                            "expected_loss_lifetime", "loss_es", "p_margin_call", "p_avoidable_intervention",
                            "net_income", "return_on_capital_annualised", "borrower_execution_cost")}}
                    for k, v in results.items()}
    at = evaluate(m, r.final, borrower, policy, econ, baseline=True) if r.final > 0 else {}
    out = {"engine": ENGINE, "collateral_value": m.value, "institutional_ceiling": m.ceiling,
           "institutional_ceiling_ltv": m.ceiling / max(m.value, 1e-12),
           "risk_capacity_sup": r.sup, "risk_capacity_ltv": r.sup / max(m.value, 1e-12),
           "utilised_target": r.target, "final_amount": r.final, "final_ltv": r.final / max(m.value, 1e-12),
           "constraint_satisfaction": r.verified, "appetite": asdict(appetite),
           "policy_selected": best_name, "policy_comparison": policy_table,
           "status": ("decision under an approved appetite" if appetite.approved else
                      "conditional research assessment: no institutional appetite approved"),
           "at_final": at, "search": {"evaluations": r.evaluations, "tolerance": r.tolerance,
                                      "grid_step": r.grid_step, "grid": r.grid,
                                      "resolution_note": "a feasible region narrower than one grid step between two "
                                                         "infeasible grid points can be missed; validation bounds it"},
           "binding": ("institutional ceiling" if r.sup >= m.ceiling - r.tolerance else "risk appetite"),
           "evidence": m.evidence, "session_audit": m.audits, "contract": m.contract.to_dict(),
           "borrower_scenario": asdict(borrower), "policy": asdict(policy), "economics": asdict(econ),
           "reproducibility": {"engine": ENGINE, "seed": m.seed, "paths": m.paths,
                               "surface_inner_paths": m.surf_mc.inner_paths, "horizon_sessions": m.sc.horizon,
                               "timings_seconds": m.timings}}
    if r.final < 0.05 * m.value:
        out["low_ltv_explanation"] = explain_low(m, appetite, borrower, policy, econ, r)
    if with_frontier:
        out["frontier"] = frontier(m, borrower, policy, econ, lp.capacity_utilisation, rounding)
    if with_compare:
        out["comparison"] = compare(m, borrower, econ, r.final, policy)
    return out


def explain_low(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
                r: SearchResult) -> dict[str, Any]:
    """Financial explanation of a decision below 5% LTV (an investigation requirement, not a
    floor): what the lifecycle looks like at 5% and at 25% of collateral value, which
    constraint fails, and where the losses come from."""
    rows = {}
    for share in (0.05, 0.25):
        b = min(m.ceiling, share * m.value)
        s = evaluate(m, b, borrower, policy, econ)
        rows[f"{share:.0%}"] = {"constraints": appetite.check(s), "expected_loss_lifetime": s["expected_loss_lifetime"],
                                "loss_es": s["loss_es"], "p_loss": s["p_loss"], "p_margin_call": s["p_margin_call"],
                                "maturity_default": s["maturity"]["default"], "p_recovery": s["p_recovery"],
                                "loss_share_by_cause": s.get("loss_share_by_cause"),
                                "p_sale_window_capped": s.get("p_sale_window_capped")}
    ev = [(float(k[0]), c) for k, c in m.cache.items() if isinstance(k[0], float) and float(k[0]) > 0]
    best = min(ev, key=lambda x: x[1]["expected_loss_lifetime"]) if ev else None
    return {"final_ltv": r.final / max(m.value, 1e-12),
            "lowest_expected_loss_evaluated": ({"ltv": best[0] / m.value, "expected_loss_lifetime":
                                                best[1]["expected_loss_lifetime"]} if best else None),
            "at": rows,
            "reading": "the appetite fails at every evaluated amount above the final one; see the losses by cause "
                       "(maturity default and failed cures are borrower-scenario driven, unsold collateral is "
                       "execution driven) before treating the decision as a market-risk result"}


def conservative_scenarios() -> dict[str, lc.Borrower]:
    return {"base": lc.Borrower(),
            "weak_borrower": lc.Borrower(p_miss_payment=0.1, p_cure_full=0.2, p_cure_partial=0.2, p_repay_maturity=0.4,
                                         p_refinance_maturity=0.2, label="weak borrower (unvalidated)"),
            "strong_borrower": lc.Borrower(p_miss_payment=0.0, p_cure_full=0.8, p_cure_partial=0.1,
                                           p_repay_maturity=0.8, label="strong borrower (unvalidated)")}


__all__ = [
    "Appetite",
    "Model",
    "VolumeModel",
    "build",
    "compare",
    "decision",
    "dense_check",
    "evaluate",
    "frontier",
    "recovery_validation",
    "search",
]
