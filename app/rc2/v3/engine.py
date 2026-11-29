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
from typing import Any, ClassVar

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
from app.rc2.v3.recovery import RecoverySurface, build_surfaces
from app.rc2.v3.scenarios import Instrument, Scenarios, simulate

ENGINE = "rc2-v0.3.2"
MAX_HORIZON = 520
EXECUTION_FEE = LiquidationExecutionPolicy().execution_cost_rate
APPETITE_GRID = (0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025)
FIXED_REFERENCES = {"fixed_50": (0.50, 0.75), "fixed_64.6": (1 - 0.25 * math.sqrt(2), 0.75),
                    "fixed_78.8": (1 - 0.15 * math.sqrt(2), 0.85), "fixed_80": (0.80, 0.85)}


@dataclass
class Appetite:
    """The institution's risk appetite for one loan. ``approved`` False: research only.

    ``p_first_call_5_sessions``: probability of a first formal margin call within five
    trading sessions of drawdown (the approved borrower-experience safeguard). 5% is the
    provisional research setting carried from the v0.2 first-passage constraint, not a
    universal policy; it is evaluated on the integrated lifecycle (actual first formal
    calls), not on multiplied stressed haircuts. An excessive first-week call probability
    fails the appetite however low the expected loss is."""
    expected_loss_lifetime: float | None = 0.001
    p_first_call_5_sessions: float | None = 0.05
    loss_es: float | None = None
    p_margin_call: float | None = None
    p_first_sale_5_sessions: float | None = None
    p_avoidable_intervention: float | None = None
    approved: bool = False
    label: str = "provisional research assumption (not an approved Tiva standard)"

    FIELDS: ClassVar[tuple[str, ...]] = ("expected_loss_lifetime", "p_first_call_5_sessions", "loss_es", "p_margin_call",
              "p_first_sale_5_sessions", "p_avoidable_intervention")

    def check(self, s: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for k in self.FIELDS:
            lim = getattr(self, k)
            if lim is not None:
                v = s.get(k)
                out[k] = {"limit": lim, "value": v, "ok": v is not None and v <= lim + 1e-12}
                se = s.get("expected_loss_se") if k == "expected_loss_lifetime" else (
                    float(np.sqrt(max(v * (1 - v), 0.0) / max(1, s.get("paths") or 1))) if v is not None and k.startswith("p_")
                    else None)
                out[k]["monte_carlo_se"] = se
                out[k]["within_2se_of_limit"] = (se is not None and v is not None and abs(v - lim) <= 2 * se)
                if k == "expected_loss_lifetime":
                    out[k]["paths_with_loss"] = s.get("paths_with_loss")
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
    surfaces: dict[int, RecoverySurface]
    contract: ContractTerms
    audits: dict[str, Any]
    evidence: dict[str, Any]
    seed: int
    paths: int
    timings: dict[str, float] = field(default_factory=dict)
    cache: dict[tuple[Any, ...], dict[str, Any]] = field(default_factory=dict)
    surface_args: dict[str, Any] = field(default_factory=dict)
    eligibility: list[dict[str, Any]] = field(default_factory=list)
    excluded: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "admissible"
    surface_fingerprints: dict[str, str] = field(default_factory=dict)

    @property
    def sd_x(self) -> np.ndarray:
        """Stationary standard deviation of each instrument's log-volume state (the surface
        volume coordinate unit), from the volume model itself (no surface needed)."""
        return np.array([float(np.std(i.vol.eta_pool)) / math.sqrt(max(1e-6, 1 - i.vol.rho ** 2)) for i in self.ins])

    @property
    def surf_mc(self) -> RecoverySurface:
        return self.surfaces[self.contract.margin_call_grace_sessions + self.contract.liquidation_delay_sessions]

    def surfaces_for(self, policy: lc.Policy) -> dict[int, RecoverySurface]:
        """Recovery surfaces at the delays the policy needs. Missing delays are built together
        in one shared-path build (``build_surfaces``) and cached by a fingerprint of every
        input, so identical models (same data, contract, seed and process) reuse them."""
        missing = [d for d in lc.required_delays(policy, self.contract) if d not in self.surfaces]
        if missing:
            a = self.surface_args
            inner_seed = self.seed + 11 + int(a.get("inner_seed_offset", 0))
            key = _surface_key(self, missing, inner_seed)
            t0 = time.perf_counter()
            got = _SURFACE_CACHE.get(key)
            if got is None:
                got = build_surfaces(self.ins, self.qty, missing, self.settle, a["gdist"], a["alpha"], self.impact_k,
                                     inner_seed, a["lam"], m_in=a["m_in"], process=a["process"])
                _SURFACE_CACHE.put(key, got)
                self.timings["surface_build_" + "_".join(map(str, missing))] = time.perf_counter() - t0
            else:
                self.timings["surface_cache_hit_" + "_".join(map(str, missing))] = time.perf_counter() - t0
            self.surfaces.update(got)
            self.surface_fingerprints[",".join(map(str, missing))] = key
        return self.surfaces


class _LRU:
    def __init__(self, size: int = 24) -> None:
        self.size, self.data = size, {}  # type: ignore[var-annotated]

    def get(self, k: str) -> Any:
        v = self.data.pop(k, None)
        if v is not None:
            self.data[k] = v
        return v

    def put(self, k: str, v: Any) -> None:
        self.data.pop(k, None)
        self.data[k] = v
        while len(self.data) > self.size:
            self.data.pop(next(iter(self.data)))


_SURFACE_CACHE = _LRU()
SURFACE_VERSION = "surfaces-2 (shared-path delays, carry, extended grid)"


def _surface_key(m: Model, delays: list[int], inner_seed: int) -> str:
    h = hashlib.sha256()
    h.update(SURFACE_VERSION.encode())
    for i in m.ins:
        h.update(repr((i.key, i.est.sigma_used, i.limit, i.price, i.extra_cost, i.participation, i.p_susp_start,
                       i.susp_mean, i.vol.median_volume, i.vol.mu, i.vol.rho, i.vol.beta, i.vol.abs_z_mean,
                       i.vol.zero_share)).encode())
        h.update(np.asarray(i.est.residuals, dtype=float).tobytes())
        h.update(np.asarray(i.vol.eta_pool, dtype=float).tobytes())
        h.update(repr(sorted((i.vol.limit_down or {}).get("ratios") or [])).encode())
    a = m.surface_args
    h.update(repr((m.qty.tolist(), m.settle, a["alpha"], a["m_in"], a["lam"], sorted(a["process"].items()),
                   tuple(delays), inner_seed, m.impact_k)).encode())
    h.update(np.asarray(a["gdist"], dtype=float).tobytes())
    return h.hexdigest()[:24]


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


MODES = ("admissible", "hypothetical_stress")


def common_seed(p: Position) -> int:
    """Seed from the instruments and the decision date only: identical paths across collateral
    sizes, liquidity scenarios and contract variants (review #71 §5)."""
    return 90_000_000 + int(hashlib.sha256(
        f"{sorted(data_key(h) for h in p.holdings)}|{p.decision_date}".encode()).hexdigest()[:7], 16)


def build(p: Position, c: ContractTerms, lp: LenderPolicy, paths: int = 1000, seed: int | None = None,
          cash: float = 0.0, liquidity: dict[str, float] | None = None, cfg: CandidateConfig | None = None,
          surface_paths: int = 1000, mode: str = "admissible", allow_partial_collateral: bool = False,
          policy: lc.Policy | None = None, process: dict[str, Any] | None = None,
          build_surfaces: bool = True, settlement_override: int | None = None,
          inner_seed_offset: int = 0) -> Model:
    """``mode="admissible"``: the data eligibility contract (``app.rc2.eligibility``, #69) is
    enforced; unsupported collateral raises ``UnsupportedData`` (or is excluded and listed when
    the institution permits partial collateral); explicit liquidity overrides are refused.
    ``mode="hypothetical_stress"``: labelled stress scenarios, never lending decisions;
    ``liquidity`` gives the scenario median executable volume (shares per session) for
    instruments without execution evidence. Never derived from the collateral size."""
    from app.rc2.eligibility import UnsupportedData, check_instrument
    from app.rc2.settlement import settlement_days
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if mode == "admissible" and liquidity:
        raise ValueError("liquidity overrides are hypothetical stress inputs: use mode='hypothetical_stress' "
                         "(results are never lending decisions)")
    t0 = time.perf_counter()
    cfg = cfg or rc_config(n_paths=paths)
    elig = []
    keep: list[Any] = []
    excluded: list[Any] = []
    for h in p.holdings:
        prof = profile_for_exchange(h.exchange)
        mk = "NGX" if (prof and prof.code == "NGX") else ("US" if prof else str(h.exchange))
        e = check_instrument(h.asset_id, mk, p.bars.get(data_key(h), []), p.decision_date, h.currency, p.currency)
        elig.append(e)
        (keep if (e.eligible or mode != "admissible") else excluded).append(h)
    if excluded:
        if not (allow_partial_collateral and keep):
            raise UnsupportedData(elig)
        p = replace(p, holdings=keep)
    seed = seed if seed is not None else common_seed(p)
    ins, audits, vols, ests = [], {}, [], []
    settle = c.settlement_days
    for h in p.holdings:
        prof = profile_for_exchange(h.exchange)
        if prof is None:
            raise ValueError(f"{h.asset_id}: exchange {h.exchange} has no market profile")
        mk = "NGX" if prof.code == "NGX" else "US"
        bars = p.bars.get(data_key(h), [])
        kept, audit, cls = classify(mk, bars, prof.daily_price_limit)
        est_all = estimate_instrument(data_key(h), kept, p.decision_date, p.priors.get(prof.code), prof.spread_floor,
                                      prof.spread_fallback, cfg)
        # Return model on sessions with confirmed trading where there are enough of them
        # (A-35); both estimators are reported.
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
        vm = estimate_volume(mk, kept, cls, _z_by_date(est), limit=prof.daily_price_limit)
        audits[h.asset_id] = audit
        vols.append(vm)
        ests.append((h, est, prof, audit, est_all, return_basis))
        # Point-in-time settlement (app.rc2.settlement): the cycle in force on the decision
        # date, never the profile's static configuration.
        settle = max(settle, settlement_days(mk, p.decision_date))
    if settlement_override is not None:          # attribution only (e.g. the stale static T+2)
        settle = int(settlement_override)
    pooled = pool_models(vols)
    evidence: dict[str, Any] = {}
    for (h, est, prof, audit, est_all, return_basis), vm in zip(ests, vols, strict=True):
        if vm.basis != "observed":
            if mode == "admissible":
                raise UnsupportedData(elig, f"{h.asset_id}: no execution evidence")
            liq = (liquidity or {}).get(h.asset_id)
            if liq is None:
                raise ValueError(f"{h.asset_id}: no execution evidence; a hypothetical stress run needs an explicit "
                                 "liquidity scenario (median executable volume per session)")
            if pooled is not None:
                vm = scenario_volume(pooled, liq, f"HYPOTHETICAL: median executable volume {liq:,.0f} shares per "
                                     "session, dynamics pooled from instruments with evidence (not evidence)")
            else:
                vm = VolumeModel(f"HYPOTHETICAL: constant executable volume {liq:,.0f} shares per session, no "
                                 "dynamics (not evidence)", 0, float(liq), 0.0, 0.0, 0.0, 0.8)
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
    pol = policy or lc.Policy()
    tail = c.margin_call_grace_sessions + c.liquidation_delay_sessions + 120 + settle + 8
    if c.tenor_sessions + tail > MAX_HORIZON:
        raise ValueError(f"tenor of {c.tenor_days} days is beyond the supported horizon: at most "
                         f"{int((MAX_HORIZON - tail) * 7 / 5)} days (the lifecycle must reach maturity and the "
                         "recovery that may follow it)")
    H = int(c.tenor_sessions + c.margin_call_grace_sessions + c.liquidation_delay_sessions + 120 + settle + 8)
    rng = np.random.default_rng(seed)
    proc = {"limit_volume": "empirical", "carry": True, **(process or {})}
    sc = simulate(ins, paths, H, rng, lam=cfg.ewma_lambda, **proc)
    t1 = time.perf_counter()
    gdist = obligation_path(c, H + 400, "distress")
    m = Model(ins, qty, cash, value, np.array([i.est.sigma_used for i in ins]), settle, c.margin_call_grace_sessions,
              cfg.impact_coefficient, ceiling, sc, lc.draws_for(paths, seed + 17), {}, c,
              {k: v.as_dict() for k, v in audits.items()}, evidence, seed, paths)
    m.surface_args = {"gdist": gdist, "alpha": cfg.margin_call_confidence, "lam": cfg.ewma_lambda,
                      "m_in": surface_paths, "process": proc, "inner_seed_offset": inner_seed_offset}
    m.eligibility = [e.as_dict() for e in elig]
    m.excluded = [e.as_dict() for e in elig if not e.eligible] if mode == "admissible" else []
    m.mode = mode
    if build_surfaces:
        # One shared build for the selected policy and the labelled comparators.
        union = lc.Policy(monitoring="cri", wait_grid=tuple(sorted(set(pol.wait_grid))))
        m.surfaces_for(union if pol.monitoring != "cri" else pol)
        m.surfaces_for(lc.Policy(monitoring="cri_fixed_grace"))
    m.timings.update({"estimate_and_scenarios": t1 - t0, "recovery_surfaces": time.perf_counter() - t1})
    return m


def evaluate(m: Model, obligation: float, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
             baseline: bool = False) -> dict[str, Any]:
    """Lifecycle summary at one drawdown obligation (cached: identical inputs, identical paths)."""
    key = (round(obligation, 4), borrower, policy, econ, baseline)
    if key not in m.cache:
        m.cache[key] = _evaluate(m, obligation, borrower, policy, econ, baseline)
    return m.cache[key]


def run(m: Model, obligation: float, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
        trace_paths: list[int] | None = None) -> lc.LifecycleResult:
    return lc.run(m.sc, m.ins, m.qty, m.cash, obligation, m.contract, borrower, policy, econ, m.settle, m.impact_k,
                  m.surfaces_for(policy), m.sigma0, m.draws, trace_paths=trace_paths)


def _evaluate(m: Model, obligation: float, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
              baseline: bool) -> dict[str, Any]:
    r = run(m, obligation, borrower, policy, econ)
    base = None
    if baseline:
        base = run(m, obligation, borrower, replace(policy, monitoring="none"), econ).loss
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


def resample(m: Model, seed: int, paths: int | None = None) -> Model:
    """The same model (instruments, contract, recovery surfaces) on independent outer paths and
    borrower draws: for out-of-sample verification of a chosen amount and policy."""
    n = paths or m.paths
    sc = simulate(m.ins, n, m.sc.horizon, np.random.default_rng(seed), lam=m.surface_args["lam"],
                  **m.surface_args["process"])
    m2 = replace(m, sc=sc, draws=lc.draws_for(n, seed + 17), seed=seed, paths=n, cache={})
    return m2


def verify_independent(m: Model, amount: float, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy,
                       econ: lc.Economics, seeds: tuple[int, ...] = (1, 2, 3)) -> dict[str, Any]:
    """The chosen amount and policy re-evaluated on independent paths (several seeds). The
    in-sample estimate selected the amount, so it is optimistically biased near a binding
    constraint; these estimates are not. Reports each constraint's estimate, standard error
    and the one-sided z of the margin to its limit."""
    if amount <= 0:
        return {"amount": 0.0, "runs": []}
    runs: list[dict[str, Any]] = []
    for sk in seeds:
        mm = resample(m, m.seed + 100_003 * sk)
        sm = evaluate(mm, amount, borrower, policy, econ, baseline=appetite.p_avoidable_intervention is not None)
        chk = appetite.check(sm)
        runs.append({"seed": mm.seed, "constraints": chk, "all_satisfied": all(x["ok"] for x in chk.values())})
    pooled: dict[str, Any] = {}
    for k in Appetite.FIELDS:
        vals = [r["constraints"][k] for r in runs if k in r["constraints"]]
        if not vals:
            continue
        v = float(np.mean([x["value"] for x in vals]))
        se = float(np.sqrt(np.mean([(x["monte_carlo_se"] or 0.0) ** 2 for x in vals]) / len(vals)))
        lim = vals[0]["limit"]
        pooled[k] = {"limit": lim, "estimate": v, "se": se, "ok": v <= lim + 1e-12,
                     "margin_z": (lim - v) / se if se > 0 else None}
    return {"amount": amount, "runs": runs, "pooled": pooled,
            "all_satisfied_pooled": all(x["ok"] for x in pooled.values()),
            "paths_per_run": m.paths,
            "reading": "independent outer paths and borrower draws, same recovery surfaces; a margin_z below about 2 "
                       "means the constraint is not resolved at this precision (more paths are needed to distinguish "
                       "the amount from the limit); no risk buffer is applied"}


def actual_path(m: Model, future: dict[str, list[dict[str, Any]]], market: str, start: date, end: date | None = None
                ) -> tuple[Scenarios, list[date]]:
    """The realised history after the decision date as one scenario path (historical
    replay): prices from the stored closes (rows missing on a venue session carry the last
    price and are treated as suspended), executable volume from provider-reported volume only
    (a session without reported volume has no execution evidence and allows no sale: stated),
    limit closes from the realised returns, volatility state by the same EWMA recursion from
    the estimate, log-volume state against the estimated median."""
    from app.rc2.v3.market import calendar_for
    last = max((b["bar_date"] for rows in future.values() for b in rows), default=start)
    end = min(end or last, last)
    sess = [d for d in calendar_for(market, start, end).sessions(start, end) if d > start]
    n, h = len(m.ins), len(sess)
    lvl = np.ones((1, h + 1, n))
    vol = np.zeros((1, h + 1, n))
    sig = np.empty((1, h + 1, n))
    x = np.zeros((1, h + 1, n))
    susp = np.zeros((1, h + 1, n), dtype=bool)
    lock = np.zeros((1, h + 1, n), dtype=bool)
    lock_dn = np.zeros((1, h + 1, n), dtype=bool)
    lam = m.surface_args["lam"]
    for j, ins in enumerate(m.ins):
        rows = {b["bar_date"]: b for b in future.get(ins.key, [])}
        p0 = ins.price / max(1 - ins.spread / 2, 1e-12)
        prev, var = p0, ins.est.sigma_used ** 2
        sig[0, 0, j] = math.sqrt(var)
        x[0, 0, j] = ins.vol.x_last
        for t, d in enumerate(sess, start=1):
            b = rows.get(d)
            px = float(b["close"]) if b else prev
            r = math.log(max(px, 1e-12) / max(prev, 1e-12))
            lvl[0, t, j] = px / p0
            susp[0, t, j] = b is None
            if ins.limit:
                lock_dn[0, t, j] = r <= math.log(1 - ins.limit) + 0.0025
                lock[0, t, j] = lock_dn[0, t, j] or r >= math.log(1 + ins.limit) - 0.0025
            rep = b is not None and b.get("volume_source") in ("observed", "observed_no_trade")
            v = float(b["volume"]) if (rep and b is not None) else 0.0
            vol[0, t, j] = v
            x[0, t, j] = math.log(v / ins.vol.median_volume) if (v > 0 and ins.vol.median_volume > 0) \
                else x[0, t - 1, j]
            sig[0, t, j] = math.sqrt(var)
            var = lam * var + (1 - lam) * r * r
            prev = px
    return Scenarios(lvl, sig, vol, susp, lock, x, h, True, lock_dn,
                     {"kind": "historical replay", "sessions": h, "end": sess[-1].isoformat() if sess else None}), sess


def replay(m: Model, future: dict[str, list[dict[str, Any]]], market: str, start: date, obligation: float,
           borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics, borrower_draws: int = 200,
           seed: int = 5) -> dict[str, Any]:
    """Lifecycle on the realised market history after the decision (one market path; the
    borrower scenario is sampled ``borrower_draws`` times on it). Loans still open when the
    history ends are censored, never counted as safe or as losses."""
    sc1, _ = actual_path(m, future, market, start)
    if sc1.horizon < 5:
        return {"status": "insufficient realised history", "sessions": sc1.horizon}
    k = borrower_draws

    def rep(a: np.ndarray) -> np.ndarray:
        return np.repeat(a, k, axis=0)
    sc = Scenarios(rep(sc1.level), rep(sc1.sigma), rep(sc1.volume), rep(sc1.susp), rep(sc1.lock), rep(sc1.x),
                   sc1.horizon, True, rep(sc1.lock_dn) if sc1.lock_dn is not None else None, sc1.meta)
    r = lc.run(sc, m.ins, m.qty, m.cash, obligation, m.contract, borrower, policy, econ, m.settle, m.impact_k,
               m.surfaces_for(policy), m.sigma0, lc.draws_for(k, seed), censor_at_horizon=True)
    s = r.summary()
    cens = r.details["censored"]
    return {"sessions_observed": sc1.horizon, "history_end": sc1.meta["end"],
            "term_sessions": m.contract.tenor_sessions, "complete": sc1.horizon >= m.contract.tenor_sessions,
            "censored_share": float(cens.mean()),
            **{q: s.get(q) for q in ("expected_loss_lifetime", "p_loss", "p_first_call_5_sessions",
                                     "p_margin_call", "p_sale", "p_full_recovery", "borrower_execution_cost",
                                     "retained_collateral_value", "maturity", "incidence")},
            "observed_so_far": {k: s["incidence"][e]["ever_observed"] for k, e in
                                (("p_margin_call", "formal_call"), ("p_sale", "first_sale"),
                                 ("p_full_recovery_order", "full_recovery"), ("p_loss", "loss"),
                                 ("p_settled_repayment", "settled_repayment"))},
            "horizon_note": ("lifetime and horizon probabilities beyond the observed sessions are not reported "
                             "(None) when the history is shorter than the term; 'observed_so_far' counts events "
                             "within the observed sessions only"),
            "price_path_min": float(sc1.level[0].min()), "price_path_end": float(sc1.level[0, -1].mean()),
            "note": "one realised market path (dependent across overlapping decisions); borrower behaviour "
                    "sampled from the stated scenario; previously examined history (category A)"}


STAGE_LABELS = {0: "performing", 1: "warning: restrict new borrowing", 2: "escalated advisory",
                3: "formal margin call", 4: "urgent recovery"}


def monitor(m: Model, debt: float, policy: lc.Policy | None = None, borrower: lc.Borrower | None = None,
            econ: lc.Economics | None = None, origination_capacity: float | None = None,
            origination_recoverable: float | None = None, open_call: bool = False,
            call_age_sessions: int = 0, pending_proceeds: float = 0.0, current_capacity: float | None = None,
            current_capacity_as_of: str | None = None, estimator: str = "direct",
            m_direct: int = 4000, conditional: bool = True) -> dict[str, Any]:
    """Advisory monitoring of an existing loan, using the same decision rule as the lifecycle
    (``lifecycle.cri_decision`` and ``lifecycle.safe_wait``).

    ``m`` is built from the loan's current holdings at the monitoring date with the
    contract's remaining term. The obligation used is the debt less sale proceeds already
    executed but not yet settled. Recoverability at every action delay is computed
    **directly** at the loan's exact state (``estimator="direct"``, one nested simulation for
    all delays) rather than read from the surface, so out-of-grid states are handled exactly;
    the surface value and its domain flag are reported beside it. With an open call, the
    remaining enforceable grace is ``g - call_age``. Stage 1 compares the obligation with
    ``current_capacity`` (the origination search re-run at the current state) when supplied;
    otherwise with the R-scaled approximation, labelled as such. Advisory only."""
    from app.rc2.v3.recovery import recoverable_direct_multi
    pol = policy or lc.Policy()
    bor, eco = borrower or lc.Borrower(), econ or lc.Economics()
    if pol.monitoring != "cri":
        raise ValueError("monitoring advice is defined for the approved CRI policy")
    c = m.contract
    d = pol.delays(c)
    g = int(c.margin_call_grace_sessions)
    if estimator != "direct" and not conditional:
        raise ValueError("the surface estimator needs the surfaces; use estimator='direct'")
    need_surfaces = conditional or estimator != "direct"
    surfs = m.surfaces_for(pol) if need_surfaces else {}
    st = lc._State(m.sc, m.ins, m.qty, m.sigma0, m.sd_x)
    V, s_, dx, sus, qs = st(0, m.qty[None, :], np.array([0]))
    qmin = st.last_qmin
    car = np.zeros(1)
    delays = sorted(set(d.values()))
    surf_val: dict[int, float | None] = {dd: (float(m.cash + V[0] * surfs[dd](s_, dx, qs, sus, car)[0])
                                              if need_surfaces else None) for dd in delays}
    in_dom = bool(m.surf_mc.in_domain(s_, dx, qs, qmin, sus, car)[0]) if need_surfaces else None
    if estimator == "direct":
        a = m.surface_args
        dm = recoverable_direct_multi(m.ins, m.qty, np.ones(len(m.ins)), np.array([i.vol.x_last for i in m.ins]),
                                      np.zeros(len(m.ins), dtype=bool), delays, m.settle, a["gdist"], a["alpha"],
                                      m_direct, 120, m.impact_k, np.random.default_rng(m.seed + 404), a["lam"],
                                      a["process"])
        rec_val = {dd: float(m.cash + V[0] * dm[dd]) for dd in delays}
        # Waiting longer never helps (same inner paths; enforce against noise).
        prev = np.inf
        for dd in delays:
            rec_val[dd] = min(rec_val[dd], prev)
            prev = rec_val[dd]
    else:
        rec_val = {dd: float(v) for dd, v in surf_val.items() if v is not None}
    ob = max(0.0, float(debt) - float(pending_proceeds))
    Rd = {dd: np.array([v]) for dd, v in rec_val.items()}
    if current_capacity is not None:
        warn_level = float(current_capacity)
        warn_basis = f"origination capacity re-computed at the current state ({current_capacity_as_of or 'date n/a'})"
    elif origination_capacity is not None and origination_recoverable:
        warn_level = origination_capacity * rec_val[d["next_observation"]] / origination_recoverable
        warn_basis = ("APPROXIMATION: origination capacity scaled by current / origination recoverability "
                      "(no re-computed capacity supplied)")
    elif origination_capacity is not None:
        warn_level, warn_basis = origination_capacity, "origination capacity (no origination state supplied)"
    else:
        warn_level = rec_val[d["warning"]]
        warn_basis = f"recoverable after the {pol.warning_horizon}-session warning horizon"
    restore = rec_val[d[{"call_clear": "next_observation", "escalation_clear": "escalation",
                         "warning_clear": "warning"}[pol.restore_to]]]
    immediate = bool(pol.immediate_threshold and c.immediate_recovery_allowed)
    dec = lc.cri_decision(np.array([ob]), Rd, d, np.array([bool(open_call)]), np.array([int(call_age_sessions)]), g,
                          immediate, np.array([restore]), np.array([warn_level]))
    stage = int(dec["stage"][0])
    g_rem = int(dec["remaining_grace"][0])
    waiting_unsafe = ob > rec_val[d["call_and_grace"]]
    if stage == 4:
        action = "urgent recovery now (contractual immediate authority; remaining grace unsafe)"
    elif (open_call or bool(dec["new_call"][0])) and bool(dec["cancel"][0]):
        action = "cancel the open call: the obligation is back within the restoration level"
    elif stage == 3 and waiting_unsafe and not immediate:
        action = "formal call; the grace right binds (no immediate authority) although waiting is unsafe"
    elif stage == 3:
        action = ("keep the open call; recovery at grace end if not restored" if open_call
                  else "issue a formal call (external repayment or additional collateral)")
    else:
        action = {2: "escalated advisory to the borrower", 1: "restrict new draws; advisory warning",
                  0: "none"}[stage]
    sw = int(lc.safe_wait(np.array([ob]), Rd, d, pol.wait_grid)[0])
    cond: dict[str, Any] | None = None
    el_now: float | None = None
    if conditional:
        r = lc.run(m.sc, m.ins, m.qty, m.cash, ob, m.contract, bor, pol, eco, m.settle, m.impact_k,
                   surfs, m.sigma0, m.draws, open_call_age=(call_age_sessions if open_call else None))
        inc = r.incidence()
        cond = {k: inc[k] for k in ("escalation", "formal_call", "recovery_order", "first_sale", "full_recovery",
                                     "loss", "complete_liquidation", "settled_repayment")}
        el_now = r.summary()["expected_loss_lifetime"]
    return {"stage": stage, "stage_label": STAGE_LABELS[stage], "recommended_action": action, "advisory_only": True,
            "debt": float(debt), "pending_proceeds": float(pending_proceeds), "obligation_used": ob,
            "collateral_value": m.value,
            "open_call": bool(open_call), "call_age_sessions": int(call_age_sessions) if open_call else None,
            "remaining_grace_sessions": g_rem if (open_call or bool(dec["new_call"][0])) else None,
            "estimator": estimator,
            # Every named action (names sharing a delay share the value, e.g. call_and_grace and
            # the last remaining-grace delay).
            "recoverable_by_action_delay": {k: {"delay_sessions": dd, "recoverable_obligation": rec_val[dd],
                                                "surface_value": surf_val[dd]} for k, dd in d.items()},
            "surface_in_domain_at_this_state": in_dom,
            "safe_waiting_sessions": sw,
            "safe_waiting_basis": ("largest further wait on the grid " + str(list(pol.wait_grid)) + " such that "
                                   "calling after it, and after every smaller grid wait, still leaves the recovery "
                                   "adequate; -1 = calling now is already inadequate; never beyond the grid"),
            "warning_level": warn_level, "warning_basis": warn_basis, "restoration_level": restore,
            "conditional_from_now": cond, "expected_loss_from_now": el_now,
            "conditional_on": (f"an open formal call aged {call_age_sessions} sessions (remaining grace and borrower "
                               "response modelled)") if open_call else "no open call",
            "decision_rule": "lifecycle.cri_decision (identical to the lifecycle simulation)",
            "paths": m.paths, "eligibility": m.eligibility, "mode": m.mode}


def recovery_plan(m: Model, debt: float, policy: lc.Policy | None = None, kind: str = "restore",
                  pending_proceeds: float = 0.0) -> dict[str, Any]:
    """The order the lifecycle's unified planner would place now, and its execution on the
    central path (prices unchanged from the monitoring date, volatility at its current level,
    executable volume at the recent observed median). ``kind``: ``restore`` (sell what restores
    the obligation to the restoration level, as at urgent recovery or grace end) or ``full``
    (sell what repays the whole obligation). Sizing includes the planner's price-risk buffer;
    the central-path schedule shows timing and proceeds absent further price moves, and the
    product executes the approved order against observed (sandbox) market data, never this
    schedule. Advisory only: no order is placed."""
    pol = policy or lc.Policy()
    if kind not in ("restore", "full"):
        raise ValueError("kind must be restore or full")
    n = len(m.ins)
    H = m.sc.horizon
    one = np.ones((1, H + 1, n))
    sig = np.broadcast_to(m.sc.sigma[:1, :1, :], (1, H + 1, n)).copy()
    vol = np.broadcast_to(np.array([i.vol.median_volume for i in m.ins]), (1, H + 1, n)).copy()
    xs = np.broadcast_to(np.array([i.vol.mu for i in m.ins]), (1, H + 1, n)).copy()
    nb = np.zeros((1, H + 1, n), dtype=bool)
    sc = Scenarios(one, sig, vol, nb, nb.copy(), xs, H, True, nb.copy(), {"central_path": True})
    g = int(m.contract.margin_call_grace_sessions)
    ob = max(0.0, float(debt) - float(pending_proceeds))
    eco0 = lc.Economics(servicing_rate=0.0, recovery_cost_rate=0.0)
    if kind == "full":
        # Repay in full now under the configured recovery policy (selective: the planner sizes
        # what repays the obligation; sell_all only if the policy says so): the borrower
        # neither repays nor refinances at an immediate maturity, so the lifecycle's own
        # maturity-default path places the order.
        nopay = lc.Borrower(p_miss_payment=0.0, p_cure_full=0.0, p_cure_partial=0.0, p_repay_maturity=0.0,
                            p_refinance_maturity=0.0, p_paydown_refinance=0.0)
        r = lc.run(sc, m.ins, m.qty, m.cash, ob, replace(m.contract, tenor_days=1), nopay, pol, eco0, m.settle,
                   m.impact_k, m.surfaces_for(pol), m.sigma0, lc.draws_for(1, 1), trace_paths=[0])
    else:
        never = lc.Borrower(p_miss_payment=0.0, p_cure_full=0.0, p_cure_partial=0.0)
        r = lc.run(sc, m.ins, m.qty, m.cash, ob, m.contract, never, pol, eco0, m.settle, m.impact_k,
                   m.surfaces_for(pol), m.sigma0, lc.draws_for(1, 1), trace_paths=[0], open_call_age=g)
    tr = r.details["trace"][0]
    start = next((x for x in tr if x["status"] in (4, 5)), None)
    keys = [i.key for i in m.ins]
    if start is None:
        return {"order_needed": False, "kind": kind, "obligation_used": ob,
                "reason": "on the central path the obligation is within the call level at grace end: no sale",
                "advisory_only": True}
    sched: list[dict[str, Any]] = []
    prev_q, prev_net = np.asarray(start["holdings"], dtype=float), 0.0
    for x in tr:
        if x["t"] < start["t"]:
            prev_net = x["sold_net_cum"]
            continue
        q = np.asarray(x["holdings"], dtype=float)
        fills = np.maximum(prev_q - q, 0.0)
        net = x["sold_net_cum"] - prev_net
        if fills.sum() > 0:
            sched.append({"session_offset": int(x["t"] - start["t"]), "fills": dict(zip(keys, fills.tolist(),
                                                                                      strict=True)),
                          "net_proceeds": float(net), "settles_after_sessions": int(m.settle)})
        prev_q, prev_net = q, x["sold_net_cum"]
        if x["status"] == 9:
            break
    order = dict(zip(keys, np.asarray(start["open_order"], dtype=float).tolist(), strict=True))
    return {"order_needed": True, "kind": kind, "obligation_used": ob, "order_session": int(start["t"]),
            "order_quantity": order, "order_mode": {1: "restore", 2: "repay in full", 3: "sell all"}.get(
                int(start["order_mode"]), str(start["order_mode"])),
            "expected_schedule_central_path": sched,
            "expected_net_proceeds_central_path": float(sum(float(x["net_proceeds"]) for x in sched)),
            "loss_on_central_path": float(r.loss[0]),
            "execution_parameters": {i.key: {"participation": i.participation, "extra_cost": i.extra_cost,
                                             "spread": i.spread, "impact_k": m.impact_k,
                                             "sigma": float(m.sc.sigma[0, 0, j]),
                                             "settlement_sessions": m.settle, "price": i.price,
                                             "price_basis": "bid = close x (1 - spread / 2)"}
                                     for j, i in enumerate(m.ins)},
            "basis": "unified planner sizing at the monitoring state (price-risk buffer included); schedule on the "
                     "central path only", "advisory_only": True}


def precision_escalation(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy,
                         econ: lc.Economics, lp: LenderPolicy, rounding: float = 1000.0,
                         factor: int | None = None) -> dict[str, Any]:
    """When independent paths do not confirm the chosen amount, the decision is re-made on a
    larger, independent path set (``factor`` x paths) and verified again on further
    independent sets. Precision follows from the verification, not from a risk buffer: the
    amount is the one whose constraints hold at a precision at which independent estimates
    agree."""
    k = factor or (4 if len(m.ins) <= 2 else 2)
    big = resample(m, m.seed + 7_777_777, paths=m.paths * k)
    r = search(big, appetite, borrower, policy, econ, lp.capacity_utilisation, rounding)
    v = verify_independent(big, r.final, appetite, borrower, policy, econ, seeds=(11, 12))
    return {"paths": big.paths, "final_amount": r.final, "final_ltv": r.final / max(m.value, 1e-12),
            "verified_in_sample": r.verified["all_satisfied"], "independent_verification": v,
            "confirmed": bool(v.get("all_satisfied_pooled", True))}


def experience_frontier(m: Model, appetite: Appetite, borrower: lc.Borrower, econ: lc.Economics,
                        policies: dict[str, lc.Policy], el_grid: tuple[float, ...] = (0.00025, 0.001, 0.0025, 0.01),
                        five_session_grid: tuple[float | None, ...] = (0.01, 0.05, None),
                        utilisation: float = 0.925, rounding: float = 1000.0) -> list[dict[str, Any]]:
    """Risk / borrower-experience frontier: for each policy, expected-loss appetite and
    five-session first-call limit, the largest verified amount and its lifecycle outcomes.
    No appetite is selected here: the institution chooses."""
    rows = []
    for name, pol in policies.items():
        for el in el_grid:
            for f5 in five_session_grid:
                ap = replace(appetite, expected_loss_lifetime=el, p_first_call_5_sessions=f5)
                r = search(m, ap, borrower, pol, econ, utilisation, rounding)
                sm = evaluate(m, r.final, borrower, pol, econ, baseline=True) if r.final > 0 else {}
                rows.append({"policy": name, "comparator": name != "selected", "el_appetite": el,
                             "first_call_5_sessions_limit": f5, "amount": r.final,
                             "ltv": r.final / max(m.value, 1e-12), "verified": r.verified["all_satisfied"],
                             **{k: sm.get(k) for k in PROFILE_KEYS}})
    return rows


PROFILE_KEYS = ("cash_disbursed", "expected_loss_lifetime", "expected_loss_se", "expected_loss_currency",
                "principal_loss_mean", "interest_fee_loss_mean", "loss_severity_given_loss", "loss_es", "p_loss",
                "p_first_call_5_sessions", "p_first_sale_5_sessions", "p_warning", "p_escalation", "p_margin_call",
                "mean_calls", "p_repeated_call", "p_recovery", "p_sale", "p_full_recovery", "p_restoration_failed",
                "mean_recovery_duration_sessions", "expected_sale_gross", "borrower_execution_cost",
                "excess_collateral_sold", "retained_collateral_value", "unsold_collateral_at_window_end",
                "net_income", "return_on_capital_annualised", "p_avoidable_intervention", "share_of_calls_avoidable",
                "restricted_sessions_mean", "maturity", "loss_share_by_cause", "incidence", "unresolved_paths",
                "reconciliation_max_error")


def frontier(m: Model, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics, utilisation: float = 0.925,
             rounding: float = 1000.0, appetites: tuple[float, ...] = APPETITE_GRID,
             base: Appetite | None = None) -> list[dict[str, Any]]:
    """Exposure / risk frontier over expected-loss appetites, every other appetite constraint
    (including the five-session first-call limit) held at the selected values."""
    rows = []
    base = base or Appetite()
    for a in appetites:
        ap = replace(base, expected_loss_lifetime=a)
        r = search(m, ap, borrower, policy, econ, utilisation, rounding)
        s = evaluate(m, r.final, borrower, policy, econ, baseline=True) if r.final > 0 else {}
        rows.append({"appetite_expected_loss_lifetime": a, "amount": r.final, "ltv": r.final / max(m.value, 1e-12),
                     "verified": r.verified["all_satisfied"], **{k: s.get(k) for k in PROFILE_KEYS
                                                                if k not in ("incidence",)}})
    return rows


def profiles(m: Model, amounts: dict[str, float | None], borrower: lc.Borrower, policies: dict[str, lc.Policy],
             econ: lc.Economics) -> dict[str, Any]:
    """Lender-facing risk profile at named amounts (recommended, requested, ceiling), on common
    paths, identical contract and borrower draws, for the selected policy and labelled
    comparators. A ceiling profile is a comparator, not an authorisation to lend."""
    out: dict[str, Any] = {}
    for label, b in amounts.items():
        if b is None:
            continue
        b = float(min(b, m.ceiling)) if label != "risk_capacity_research" else float(b)
        out[label] = {"amount": b, "ltv": b / max(m.value, 1e-12),
                      "policies": {name: ({k: v for k, v in evaluate(m, b, borrower, pol, econ, baseline=True).items()
                                           if k in PROFILE_KEYS} if b > 0 else None)
                                   for name, pol in policies.items()}}
    return out


def compare(m: Model, borrower: lc.Borrower, econ: lc.Economics, cri_amount: float,
            cri_policy: lc.Policy | None = None) -> dict[str, Any]:
    """Controlled comparison on identical paths, contract, borrower draws and ceilings:
    fixed origination references x monitoring x recovery, at matched exposure, and the
    selected policy at its own amount. A reference whose LTV exceeds the institutional
    ceiling is evaluated at the ceiling and reported as capped (never relabelled)."""
    cri = cri_policy or lc.Policy()
    out: dict[str, Any] = {"matched_exposure": {}, "own_amounts": {}}
    for name, (ltv, maint) in FIXED_REFERENCES.items():
        b_req = ltv * m.value
        b_fixed = min(m.ceiling, b_req)
        conv_simple = lc.Policy(monitoring="conventional", recovery="sell_all", maintenance_ltv=maint, restore_ltv=ltv)
        conv_cri = lc.Policy(monitoring="conventional", recovery="selective", maintenance_ltv=maint, restore_ltv=ltv)
        rows = {}
        for label, pol in (("fixed+conventional+sell_all", conv_simple), ("fixed+conventional+planner", conv_cri),
                           ("fixed+selected_policy", cri)):
            rows[label] = _slim(evaluate(m, b_fixed, borrower, pol, econ, baseline=True))
        out["matched_exposure"][name] = {"reference_ltv": ltv, "evaluated_amount": b_fixed,
                                         "evaluated_ltv": b_fixed / m.value, "capped_at_ceiling": b_req > m.ceiling,
                                         "policies": rows}
    if cri_amount > 0:
        out["own_amounts"]["selected_policy_decision"] = {"amount": cri_amount, "policy": asdict(cri),
                                                          **_slim(evaluate(m, cri_amount, borrower, cri, econ,
                                                                           baseline=True))}
    return out


def _slim(s: dict[str, Any]) -> dict[str, Any]:
    return {k: s.get(k) for k in ("ltv", "cash_disbursed", "expected_loss_lifetime", "loss_es", "p_loss",
                                  "net_income", "return_on_capital_annualised", "p_first_call_5_sessions",
                                  "p_first_sale_5_sessions", "p_margin_call", "mean_calls",
                                  "p_avoidable_intervention", "share_of_calls_avoidable", "p_recovery", "p_sale",
                                  "p_full_recovery", "borrower_execution_cost", "excess_collateral_sold",
                                  "retained_collateral_value", "restricted_sessions_mean", "unresolved_paths",
                                  "reconciliation_max_error")}


def recovery_validation(m: Model, k: int = 24, m_direct: int = 4000, policy: lc.Policy | None = None
                        ) -> dict[str, Any]:
    """Acceptance measurement for the recoverable value used in decisions (SRC-1 F2.1-F2.3).

    States come from the simulated paths: half at random, half stressed (top-decile
    volatility or bottom-decile volume state). Residual holdings are heterogeneous (each
    leg's remaining share drawn independently in [0.25, 1]). The direct calculation starts
    from the exact state: per-leg quantities, current prices, outstanding limit carry, a
    suspension in progress, and the debt growth already elapsed. For each state and for the
    call and urgent delays:

    * ``direct_a``, ``direct_b``: direct nested recovery on two independent inner seeds;
    * ``surface``: the tabulated value (what the lifecycle simulation uses);
    * ``decision``: the surface inside its domain, otherwise a direct computation on a third
      seed (what the advisory monitor uses).

    Errors are against ``direct_a``. Near-threshold classification: for debts at
    direct_a x (1 + b), b in [-5%, +5%], the share classified differently from direct_a, for
    the decision estimate and, as the Monte Carlo noise baseline, for direct_b."""
    from app.rc2.v3.recovery import recoverable_direct_multi
    pol = policy or lc.Policy()
    d = pol.delays(m.contract)
    surfs = m.surfaces_for(pol)
    rng = np.random.default_rng(m.seed + 23)
    mu = np.array([i.vol.mu for i in m.ins])
    sdx = m.sd_x
    price = np.array([i.price for i in m.ins])
    n = len(m.ins)
    tmax = min(m.contract.tenor_sessions, m.sc.horizon - 1)
    w0 = m.qty * price / max(float(m.qty @ price), 1e-12)
    s_all = (m.sc.sigma[:, 1:tmax] / np.maximum(m.sigma0, 1e-12) * w0).sum(axis=2)
    x_all = ((m.sc.x[:, 1:tmax] - mu) * w0).sum(axis=2)
    stressed = np.argwhere((s_all >= np.quantile(s_all, 0.9)) | (x_all <= np.quantile(x_all, 0.1)))
    a_ = m.surface_args
    labels = {"call": d["next_observation"], "urgent": d["urgent"]}
    dl = sorted(set(labels.values()))
    rows: dict[str, list[dict[str, Any]]] = {lab: [] for lab in labels}
    t0 = time.perf_counter()
    for j in range(k):
        if j % 2 and stressed.size:
            i, t = (int(v) for v in stressed[int(rng.integers(len(stressed)))])
            t += 1
        else:
            i, t = int(rng.integers(m.sc.level.shape[0])), int(rng.integers(1, tmax))
        u = rng.uniform(0.25, 1.0, size=n)
        qres = m.qty * u
        lvl = m.sc.level[i, t]
        vm = m.sc.sigma[i, t] / np.maximum(m.sigma0, 1e-12)
        x0 = m.sc.x[i, t]
        su = m.sc.susp[i, t]
        car = m.sc.carry[i, t] if m.sc.carry is not None else np.zeros(n)
        ins_t = [replace(ins, price=ins.price * float(lv)) for ins, lv in zip(m.ins, lvl, strict=True)]

        def direct(seed: int, ins_t: list[Any] = ins_t, qres: np.ndarray = qres, vm: np.ndarray = vm,
                   x0: np.ndarray = x0, su: np.ndarray = su, car: np.ndarray = car, t: int = t) -> dict[int, float]:
            return recoverable_direct_multi(ins_t, qres, vm, x0, su, dl, m.settle, a_["gdist"], a_["alpha"], m_direct,
                                            surfs[dl[0]].meta["horizon"], m.impact_k, np.random.default_rng(seed),
                                            a_["lam"], a_["process"], carry0=car, growth_from=t)
        da, db = direct(int(rng.integers(2**62))), direct(int(rng.integers(2**62)))
        val = qres * price * lvl
        w = val / max(val.sum(), 1e-12)
        s_ = float((w * vm).sum())
        dx_ = float((w * (x0 - mu) / np.maximum(sdx, 1e-9)).sum())
        sus_ = float((w * su).sum())
        car_ = float(min((w * car).sum(), 0.0))
        qs_, qmin_ = float(u.max()), float(u.min())
        dom = bool(surfs[dl[0]].in_domain(np.array([s_]), np.array([dx_]), np.array([qs_]), np.array([qmin_]),
                                          np.array([sus_]), np.array([car_]))[0])
        dc = None if dom else direct(int(rng.integers(2**62)))
        for lab, dd in labels.items():
            sur = float(surfs[dd](np.array([s_]), np.array([dx_]), np.array([qs_]), np.array([sus_]),
                                  np.array([car_]))[0])
            rows[lab].append({"direct_a": da[dd], "direct_b": db[dd], "surface": sur,
                              "decision": sur if dom else (dc or {}).get(dd, sur), "in_domain": dom,
                              "stressed": bool(j % 2), "s": s_, "dx": dx_, "susp_frac": sus_, "carry": car_,
                              "qshare_max": qs_, "qshare_min": qmin_, "session": t})
    out: dict[str, Any] = {}
    band = np.linspace(-0.05, 0.05, 21)

    def mis(rs: list[dict[str, Any]], key: str) -> float:
        return float(np.mean([[(r["direct_a"] * (1 + b) > r[key]) != (r["direct_a"] * (1 + b) > r["direct_a"])
                               for b in band] for r in rs]))
    for lab, rs in rows.items():
        def err(key: str, rs: list[dict[str, Any]] = rs) -> dict[str, float]:
            e = np.array([r[key] - r["direct_a"] for r in rs])
            return {"mean": float(e.mean()), "mean_abs": float(np.abs(e).mean()),
                    "max_overestimate": float(max(e.max(), 0.0)), "max_underestimate": float(max(-e.min(), 0.0)),
                    "max_abs": float(np.abs(e).max())}
        dec_e, sur_e, noise = err("decision"), err("surface"), err("direct_b")
        mis_dec, mis_noise = mis(rs, "decision"), mis(rs, "direct_b")
        out[lab] = {"delay_sessions": labels[lab], "states": len(rs),
                    "out_of_domain_states": int(sum(not r["in_domain"] for r in rs)),
                    "decision_error": dec_e, "surface_error": sur_e, "direct_noise": noise,
                    "near_threshold_misclassification": {"decision": mis_dec, "surface": mis(rs, "surface"),
                                                         "direct_b_noise": mis_noise},
                    "criteria": {"F2.1_max_overestimate_le_5pp": dec_e["max_overestimate"] <= 0.05,
                                 "F2.1_max_underestimate_le_10pp": dec_e["max_underestimate"] <= 0.10,
                                 "F2.1_mean_abs_le_2pp": dec_e["mean_abs"] <= 0.02,
                                 "F2.2_misclassification_within_noise_plus_3pp": mis_dec <= mis_noise + 0.03},
                    "rows": rs}
        out[lab]["passes"] = all(out[lab]["criteria"].values())
    out["seconds"] = time.perf_counter() - t0
    out["direct_paths"] = m_direct
    out["passes"] = all(out[lab]["passes"] for lab in labels)
    return out


def comparator_policies() -> dict[str, lc.Policy]:
    """Labelled comparators, evaluated on the same paths and never substituted for the
    institution-selected policy: the v0.3 fixed-grace CRI rule and conventional maintenance
    monitoring at 65 / 75 / 85% restoring to the origination LTV, all with the corrected
    planner."""
    out = {"cri_fixed_grace": lc.Policy(monitoring="cri_fixed_grace")}
    for mt in (0.65, 0.75, 0.85):
        out[f"conventional_maintenance_{int(mt * 100)}"] = lc.Policy(monitoring="conventional", maintenance_ltv=mt)
    return out


def decision(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
             lp: LenderPolicy, rounding: float = 1000.0, with_frontier: bool = True,
             with_compare: bool = True, requested_amount: float | None = None,
             with_comparators: bool = True, verify: bool = True, escalate: bool = True) -> dict[str, Any]:
    """Lending decision under the institution-selected policy (default: the approved CRI
    five-stage policy). Comparators are reported, labelled, beside it; the decision never
    switches policy because a comparator lends more."""
    r = search(m, appetite, borrower, policy, econ, lp.capacity_utilisation, rounding)
    final = r.final
    iv: dict[str, Any] | None = None
    pe: dict[str, Any] | None = None
    if verify:
        iv = verify_independent(m, r.final, appetite, borrower, policy, econ)
        if escalate and not iv.get("all_satisfied_pooled", True):
            pe = precision_escalation(m, appetite, borrower, policy, econ, lp, rounding)
            final = pe["final_amount"]
    at = evaluate(m, final, borrower, policy, econ, baseline=True) if final > 0 else {}
    hypothetical = m.mode != "admissible"
    out: dict[str, Any] = {"engine": ENGINE, "mode": m.mode,
           "status": ("HYPOTHETICAL STRESS SCENARIO: not a lending decision" if hypothetical else
                      "decision under an approved appetite" if appetite.approved else
                      "conditional research assessment: no institutional appetite approved"),
           "collateral_value": m.value, "institutional_ceiling": m.ceiling,
           "institutional_ceiling_ltv": m.ceiling / max(m.value, 1e-12),
           "risk_capacity_sup": r.sup, "risk_capacity_ltv": r.sup / max(m.value, 1e-12),
           "utilised_target": r.target, "final_amount": final, "final_ltv": final / max(m.value, 1e-12),
           "constraint_satisfaction": ({"amount": final, "constraints": appetite.check(at) if at else {},
                                        "all_satisfied": final <= 0 or all(x["ok"] for x in appetite.check(at).values()),
                                        "evaluated_at_final": final > 0, "paths": m.paths}
                                       if pe else r.verified),
           "appetite": asdict(appetite),
           "policy": asdict(policy), "policy_label": "institution-selected policy",
           "at_final": at, "search": {"evaluations": r.evaluations, "tolerance": r.tolerance,
                                      "grid_step": r.grid_step, "grid": r.grid,
                                      "resolution_note": "a feasible region narrower than one grid step between two "
                                                         "infeasible grid points can be missed; validation bounds it"},
           "binding": _binding(m, appetite, r, at),
           "eligibility": m.eligibility, "excluded_collateral": m.excluded,
           "evidence": m.evidence, "session_audit": m.audits, "contract": m.contract.to_dict(),
           "borrower_scenario": asdict(borrower), "economics": asdict(econ),
           "scenario_process": m.sc.meta,
           "reproducibility": {"engine": ENGINE, "seed": m.seed, "paths": m.paths,
                               "surface_inner_paths": m.surf_mc.inner_paths, "horizon_sessions": m.sc.horizon,
                               "surface_delays": sorted(m.surfaces), "timings_seconds": m.timings}}
    comps = comparator_policies() if with_comparators else {}
    # Advisory stage 1 measured against this loan's own origination capacity (no cash-flow effect).
    advisory = replace(policy, origination_capacity=r.sup) if policy.monitoring == "cri" else policy
    pols = {"selected": advisory, **comps}
    amounts: dict[str, float | None] = {"recommended": final, "requested": requested_amount,
                                        "institutional_ceiling": m.ceiling}
    out["profiles"] = profiles(m, amounts, borrower, pols, econ)
    if with_comparators:
        cap = {}
        for name, pol in comps.items():
            rc = search(m, appetite, borrower, pol, econ, lp.capacity_utilisation, rounding)
            cap[name] = {"amount": rc.final, "ltv": rc.final / max(m.value, 1e-12),
                         "verified": rc.verified["all_satisfied"],
                         "label": "comparator capacity under the same appetite (research reference, not the decision)"}
        out["comparator_capacity"] = cap
    if policy.monitoring == "cri":
        st0 = lc._State(m.sc, m.ins, m.qty, m.sigma0, m.sd_x)
        V0, s0, dx0, su0, qs0 = st0(0, m.qty[None, :], np.array([0]))
        dn = policy.delays(m.contract)["next_observation"]
        out["monitoring_reference"] = {
            "origination_capacity": r.sup,
            "origination_recoverable": float(m.cash + V0[0] * m.surfaces_for(policy)[dn](s0, dx0, qs0, su0)[0]),
            "use": "pass both to the monitoring endpoint: stage 1 compares debt with the origination capacity "
                   "recalculated at the current state"}
    if iv is not None:
        out["independent_verification"] = iv
    if pe is not None:
        out["precision_escalation"] = pe
        out["decision_before_escalation"] = {"final_amount": r.final, "final_ltv": r.final / max(m.value, 1e-12)}
        out["status"] += ("; amount re-made on a larger independent path set because independent paths did not "
                          "confirm the first estimate")
        if pe["final_amount"] > 0 and not pe["verified_in_sample"]:
            out["status"] += " (escalated amount not verified in sample)"
    # Decision status (SRC-1 F5.2): an amount is CONFIRMED only when independent path sets
    # confirm its constraints, directly or after precision escalation.
    if not verify:
        out["decision_status"] = "UNVERIFIED"
    elif pe is not None:
        out["decision_status"] = "CONFIRMED_AFTER_ESCALATION" if pe["confirmed"] else "UNCONFIRMED"
    elif iv is not None and not iv.get("all_satisfied_pooled", True):
        out["decision_status"] = "UNCONFIRMED"
    else:
        out["decision_status"] = "CONFIRMED"
    if out["decision_status"] in ("UNCONFIRMED", "UNVERIFIED"):
        out["status"] += ("; UNCONFIRMED: independent paths do not confirm this amount, so it is not a lending "
                          "recommendation" if out["decision_status"] == "UNCONFIRMED" else
                          "; UNVERIFIED: independent verification was not run")
    if final < 0.05 * m.value:
        out["low_ltv_explanation"] = explain_low(m, appetite, borrower, policy, econ, r)
    if with_frontier:
        out["frontier"] = frontier(m, borrower, policy, econ, lp.capacity_utilisation, rounding, base=appetite)
    if with_compare:
        out["comparison"] = compare(m, borrower, econ, final, policy)
    return out


def _binding(m: Model, appetite: Appetite, r: SearchResult, at: dict[str, Any]) -> str:
    if r.sup >= m.ceiling - r.tolerance:
        return "institutional ceiling"
    if r.final <= 0:
        return "risk appetite (no positive amount satisfies it)"
    # The constraint closest to its limit at the final amount.
    chk = appetite.check(at)
    ratios = {k: (v["value"] or 0.0) / v["limit"] for k, v in chk.items() if v["limit"]}
    return f"risk appetite ({max(ratios, key=lambda k: ratios[k])})" if ratios else "risk appetite"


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
                                "p_first_call_5_sessions": s["p_first_call_5_sessions"],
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
    "comparator_policies",
    "compare",
    "decision",
    "dense_check",
    "evaluate",
    "frontier",
    "profiles",
    "recovery_validation",
    "search",
    "verify_independent",
]
