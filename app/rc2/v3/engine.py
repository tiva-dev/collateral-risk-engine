"""RC2 v0.3 origination: recoverability, integrated lifecycle, appetite frontier.

Approved amount = MIN(CRI amount, institutional maximum) (the approved origination
methodology). The CRI amount is determined independently of the institution's ceiling:
the largest drawdown obligation, on the economically justified domain (0, market value of
the collateral] (above it the loan is unsecured at origination), at which the *complete*
lifecycle (``lifecycle.run``: monitoring, cures, recovery, maturity, cash flows) meets the
institution's risk appetite on common scenario paths. No utilisation factor or other
discretionary haircut is applied. The institutional maximum (asset-class LTVs and the
portfolio cap on market value) is applied afterwards as a policy constraint, and the
approved exposure is itself evaluated and verified: expected loss is not monotone in
exposure, so a lower amount is never assumed feasible because a higher one was.

LTVs are on market value (closing prices plus cash), the convention of institutional
policy. Executable value (bid, spreads, costs, impact) enters the risk calculation only.

Search (expected loss is not monotone in exposure): a uniform grid over the domain,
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
import os
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from typing import Any, ClassVar

import numpy as np

from app.candidate.config import CandidateConfig
from app.candidate.engine import data_key
from app.candidate.rc import rc_config
from app.core.enums import AssetType
from app.liquidation.policy import LiquidationExecutionPolicy
from app.markets.rc2_profiles import profile_for_exchange
from app.rc2.assess import LenderPolicy, Position
from app.rc2.contract import ContractTerms, obligation_path
from app.rc2.v3 import lifecycle as lc
from app.rc2.v3.config import CENTRAL_METHOD, with_method
from app.rc2.v3.estimation import estimate_instrument
from app.rc2.v3.market import (
    SessionAudit,
    VolumeModel,
    classify,
    estimate_volume,
    pool_models,
    scenario_volume,
)
from app.rc2.v3.recovery import (
    CARRY_GRID,
    DirectFallback,
    RecoverySurface,
    build_surfaces,
    precision_multiplier,
    summary_faithful,
    support_grids,
)
from app.rc2.v3.scenarios import Instrument, Scenarios, simulate

ENGINE = "rc2-v0.6.2"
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
                if k == "loss_es":
                    # F08: a tail mean from few observations is not a validated tail estimate.
                    a_ = float(s.get("loss_es_alpha") or 0.99)
                    n_tail = math.ceil((1 - a_) * float(s.get("paths") or 0))
                    out[k]["tail_observations"] = n_tail
                    out[k]["tail_reliable"] = n_tail >= TAIL_MIN_OBSERVATIONS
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
    # Market value of the collateral (closing prices plus cash): the denominator of every
    # reported LTV and of the institutional maximum. ``value`` is the executable (bid) value
    # used inside the risk calculation.
    market_value: float = 0.0
    # Direct resolution of out-of-domain lifecycle states, one per scenario set (keyed by the
    # identity of the scenarios it caches results for).
    fallback_state: dict[int, tuple[Any, DirectFallback]] = field(default_factory=dict)
    # Calendar days from the decision date to each exchange session (F13).
    session_days: np.ndarray | None = None
    # v0.5.3: per-instrument recovery representation for multi-instrument collateral.
    portfolio: Any = None
    # Multi-market collateral (9 Dec): the exchange whose sessions are the model's steps.
    grid_market: str | None = None

    @property
    def mv(self) -> float:
        return self.market_value if self.market_value > 0 else self.value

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
                                     inner_seed, a["lam"], m_in=a["m_in"], process=a["process"],
                                     grids=a.get("grids"))
                _SURFACE_CACHE.put(key, got)
                self.timings["surface_build_" + "_".join(map(str, missing))] = time.perf_counter() - t0
            else:
                self.timings["surface_cache_hit_" + "_".join(map(str, missing))] = time.perf_counter() - t0
            self.surfaces.update(got)
            self.surface_fingerprints[",".join(map(str, missing))] = key
        return self.surfaces


    def portfolio_for(self, policy: lc.Policy) -> Any:
        """The per-instrument recovery representation (``portfolio_recovery``) for collateral
        of two or more instruments, at the delays the policy needs; None for one instrument
        (its summary state is exact). Built once per model and cached by its inputs."""
        if len(self.ins) < 2:
            return None
        need = sorted(set(lc.required_delays(policy, self.contract)) | set(self.surfaces))
        if self.portfolio is not None and set(need) <= set(self.portfolio.delays):
            return self.portfolio
        from app.rc2.v3.portfolio_recovery import build_portfolio_recovery
        a = self.surface_args
        inner_seed = self.seed + 11 + int(a.get("inner_seed_offset", 0))
        key = "pr|" + _surface_key(self, need, inner_seed)
        got = _SURFACE_CACHE.get(key)
        if got is None:
            t0 = time.perf_counter()
            got = build_portfolio_recovery(self.ins, self.qty, need, self.settle, a["gdist"], a["alpha"],
                                           self.impact_k, inner_seed + 5, a["lam"], m_in=a["m_in"],
                                           process=a["process"], grids=a.get("grids"))
            _SURFACE_CACHE.put(key, got)
            self.timings["portfolio_recovery_build"] = time.perf_counter() - t0
        self.portfolio = got
        self.surface_fingerprints["portfolio:" + ",".join(map(str, need))] = key
        return got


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
SURFACE_VERSION = "surfaces-7 (per-session discounting; grids cover the scenario support; direct resolution outside; inner paths scale with volatility and measured tail noise)"


def _surface_key(m: Model, delays: list[int], inner_seed: int) -> str:
    h = hashlib.sha256()
    h.update(SURFACE_VERSION.encode())
    for i in m.ins:
        h.update(repr((i.key, i.est.sigma_used, getattr(i.est, "sigma_anchor", None), i.limit, i.price, i.extra_cost, i.participation, i.p_susp_start,
                       i.susp_mean, i.vol.median_volume, i.vol.mu, i.vol.rho, i.vol.beta, i.vol.abs_z_mean,
                       i.vol.zero_share)).encode())
        h.update(np.asarray(i.est.residuals, dtype=float).tobytes())
        h.update(np.asarray(i.vol.eta_pool, dtype=float).tobytes())
        h.update(repr(sorted((i.vol.limit_down or {}).get("ratios") or [])).encode())
    a = m.surface_args
    h.update(repr((m.qty.tolist(), m.settle, a["alpha"], a["m_in"], a["lam"], sorted(a["process"].items()),
                   tuple(delays), inner_seed, m.impact_k)).encode())
    h.update(np.asarray(a["gdist"], dtype=float).tobytes())
    h.update(repr(sorted((a.get("grids") or {}).items())).encode())
    return h.hexdigest()[:24]


_EST_CACHE: dict[str, Any] = {}


def _estimate_shared(key: str, bars: list[dict[str, Any]], as_of: Any, prior: Any, floor: Any, fallback: Any,
                     cfg: Any) -> Any:
    """Instrument-level estimation shared across loans and passes (F50): the return model of
    one instrument at one date from the same bars is computed once. The key covers every
    input exactly (a fingerprint of all bars), so results are identical to recomputation; a
    deep copy is returned so no caller can alter the shared estimate."""
    import copy
    import hashlib as _h
    fp = _h.sha256(repr((key, str(as_of), repr(prior), floor, fallback, repr(cfg),
                         [(str(b.get("bar_date")), b.get("close"), b.get("adj_close"), b.get("volume"),
                           b.get("high"), b.get("low"), b.get("open")) for b in bars])).encode()).hexdigest()
    hit = _EST_CACHE.get(fp)
    if hit is None:
        hit = estimate_instrument(key, bars, as_of, prior, floor, fallback, cfg)
        if len(_EST_CACHE) > 512:
            _EST_CACHE.clear()
        _EST_CACHE[fp] = hit
    return copy.deepcopy(hit)


FALLBACK_BUDGET_STATES = 4000
# Inner paths of the direct estimate for states the surface cannot represent: its noise is
# part of the decision's error, so it is not left at the surface's own (lower) precision.
FALLBACK_MIN_INNER_PATHS = int(os.environ.get("CRI_FALLBACK_MIN_INNER_PATHS", "1000"))


def FALLBACK_INNER_PATHS(m_in: int) -> int:
    return max(int(m_in), FALLBACK_MIN_INNER_PATHS)


# F08: a tail constraint (expected shortfall) is only decided on at least this many tail
# observations; fewer make the assessment numerically uncertain (more paths are needed).
TAIL_MIN_OBSERVATIONS = 50


def direct_fallback(m: Model, sc: Scenarios | None = None, budget: int | None = None) -> DirectFallback:
    """The direct estimator for lifecycle states outside the surface domain, for the scenario
    set ``sc`` (default: the model's own). Its cache is tied to that scenario set."""
    sc = m.sc if sc is None else sc
    hit = m.fallback_state.get(id(sc))
    if hit is not None and hit[0] is sc:
        fb = hit[1]
    else:
        a = m.surface_args
        fb = DirectFallback(m.ins, m.qty, m.settle, a["gdist"], a["alpha"], FALLBACK_INNER_PATHS(int(a["m_in"])), 120,
                            m.impact_k,
                            a["lam"], dict(a["process"]), m.seed + 31)
        m.fallback_state[id(sc)] = (sc, fb)
    fb.budget_states = int(budget or FALLBACK_BUDGET_STATES)
    return fb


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
    # RC2's approved methodology (6 Dec): the central estimates (app.rc2.v3.config). Pass an
    # RC1-style configuration explicitly to reproduce the earlier stacked estimates.
    cfg = cfg or with_method(rc_config(n_paths=paths), **CENTRAL_METHOD)
    elig = []
    keep: list[Any] = []
    excluded: list[Any] = []
    for h in p.holdings:
        prof = profile_for_exchange(h.exchange)
        mk = prof.code if prof else str(h.exchange)
        e = check_instrument(h.asset_id, mk, p.bars.get(data_key(h), []), p.decision_date, h.currency, p.currency,
                             calendar_market=getattr(p, "grid_market", None))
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
        mk = prof.code
        bars = p.bars.get(data_key(h), [])
        # Multi-market collateral: sessions are judged on the grid exchange's calendar (every-day
        # markets are aggregated onto it by the data layer).
        kept, audit, cls = classify(getattr(p, "grid_market", None) or mk, bars, prof.daily_price_limit)
        est_all = _estimate_shared(data_key(h), kept, p.decision_date, p.priors.get(prof.code), prof.spread_floor,
                                   prof.spread_fallback, cfg)
        # Return model on sessions with confirmed trading where there are enough of them
        # (A-35); both estimators are reported.
        traded = [b for b in kept if cls.get(b["bar_date"]) in ("traded", "off_calendar_traded")]
        est, return_basis = est_all, "all stored sessions (fewer than 250 sessions with confirmed trading)"
        if len(traded) >= MIN_TRADED_RETURN_SESSIONS:
            est_t = _estimate_shared(data_key(h), traded, p.decision_date, p.priors.get(prof.code),
                                     prof.spread_floor, prof.spread_fallback, cfg)
            if math.isfinite(est_t.sigma_used) and est_t.residuals.size >= 60:
                est, return_basis = est_t, f"sessions with confirmed trading ({len(traded)})"
        if not (math.isfinite(est.sigma_used) and est.residuals.size >= 60):
            raise ValueError(f"{h.asset_id}: insufficient price history for a return model "
                             f"({est.residuals.size} residuals)")
        vm = estimate_volume(mk, kept, cls, _z_by_date(est), limit=prof.daily_price_limit)
        pooled_ = tuple(getattr(p.priors.get(prof.code), "limit_down_ratios", None) or ())
        if vm.limit_down is not None and not vm.limit_down.get("ratios") and pooled_:
            # No limit-down session of its own with reported volume: the market's record (5 Dec;
            # previously treated as zero executable volume).
            r_ = list(pooled_)
            vm.limit_down = {"sessions": len(r_), "ratios": r_, "dates": [],
                             "zero_share": sum(1 for x in r_ if x <= 0) / len(r_),
                             "median_ratio": float(np.median(r_)),
                             "basis": f"market pooled ({prof.code}): no limit-down session of its own with reported volume"}
        audits[h.asset_id] = audit
        vols.append(vm)
        ests.append((h, est, prof, audit, est_all, return_basis))
        # Point-in-time settlement (app.rc2.settlement): the cycle in force on the decision
        # date, never the profile's static configuration.
        settle = max(settle, settlement_days(mk, p.decision_date))
    settle += int(getattr(p, "fx_settlement_days", 0) or 0)     # converting proceeds (cross-currency)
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
        p_s = (max(1e-4, a.suspected_suspension_spells / max(1, a.calendar_sessions - a.data_gap_sessions))
               if getattr(cfg, "suspension_inference", True) else 0.0)
        s_mean = a.suspected_suspension_sessions / a.suspected_suspension_spells if a.suspected_suspension_spells else 5.0
        part = min(prof.max_participation_rate, lp.max_participation_rate)
        # Live quote (7 Dec): sell at the quoted bid with the quoted spread; otherwise the bid is
        # estimated from the close and the spread from daily price ranges.
        q = (getattr(p, "quotes", None) or {}).get(h.asset_id)
        if q and float(q.get("bid") or 0) > 0 and float(q.get("ask") or 0) >= float(q["bid"]):
            spread = (float(q["ask"]) - float(q["bid"])) / ((float(q["ask"]) + float(q["bid"])) / 2)
            px, spread_source = float(q["bid"]), f"live quote {q.get('source') or ''} {q.get('quoted_at') or ''}".strip()
        else:
            spread = est.spread
            px, spread_source = p.prices[h.asset_id] * (1 - spread / 2), est.spread_source
        extra = (spread / 2 * (cfg.spread_stress_multiplier - 1) + EXECUTION_FEE
                 + float((getattr(p, "fx_costs", None) or {}).get(h.asset_id, 0.0)))    # cross-currency conversion
        ins.append(Instrument(data_key(h), est, vm, prof.daily_price_limit, p_s, s_mean, px, spread, extra, part))
        evidence[h.asset_id] = {"volume_model": vm.summary(), "sessions": a.as_dict(),
                                "return_model": {"basis": return_basis, **_sigma_parts(est),
                                                 "all_sessions_estimator": _sigma_parts(est_all),
                                                 "sigma_daily_used": est.sigma_used, "residuals": int(est.residuals.size),
                                                 "tail_weight": est.tail_weight, "spread": spread,
                                                 "spread_source": spread_source,
                                                 "spread_estimated_from_ranges": est.spread},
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
    # A quarter of an over-limit move is carried to the next session (calibrated on NGX
    # history, 5 Dec: the next session closed at the limit again 13% of the time).
    proc = {"limit_volume": "empirical", "carry": True, "carry_fraction": 0.25, **(process or {})}
    sc = simulate(ins, paths, H, rng, lam=cfg.ewma_lambda, **proc)
    t1 = time.perf_counter()
    gdist = obligation_path(c, H + 400, "distress")
    m = Model(ins, qty, cash, value, np.array([i.est.sigma_used for i in ins]), settle, c.margin_call_grace_sessions,
              cfg.impact_coefficient, ceiling, sc, lc.draws_for(paths, seed + 17), {}, c,
              {k: v.as_dict() for k, v in audits.items()}, evidence, seed, paths)
    m.surface_args = {"gdist": gdist, "alpha": cfg.margin_call_confidence, "lam": cfg.ewma_lambda,
                      "m_in": surface_paths, "process": proc, "inner_seed_offset": inner_seed_offset}
    # F13: exchange sessions from the market's authoritative calendar (calendar, trading and
    # settlement time are not interchangeable).
    try:
        from datetime import timedelta as _td

        from app.rc2.v3.market import calendar_for as _calendar_for
        d0 = p.decision_date
        cal = _calendar_for(getattr(p, "grid_market", None) or mk, d0, d0 + _td(days=int(H * 7 / 5) + 60))
        ses = [x for x in cal.sessions(d0 + _td(days=1), d0 + _td(days=int(H * 7 / 5) + 60))][:H]
        m.session_days = np.array([0.0] + [float((x - d0).days) for x in ses])
    except Exception:  # noqa: BLE001 - recorded; the approximation is then used and stated
        m.session_days = None
    # Surface grids cover the support of the model's own scenarios (no clamping inside it).
    m.surface_args["grids"] = support_grids(sc, ins, m.sigma0, m.sd_x)
    m.market_value = float(sum(h.quantity * p.prices[h.asset_id] for h in p.holdings) + cash)
    m.grid_market = getattr(p, "grid_market", None)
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
                  m.surfaces_for(policy), m.sigma0, m.draws, trace_paths=trace_paths, fallback=direct_fallback(m), session_days=m.session_days, portfolio=m.portfolio_for(policy))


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


SEARCH_DOMAIN = ("(0, market value of the collateral]: a secured loan's initial obligation above the market value of "
                 "its collateral is unsecured at origination; the institutional ceiling is not an input")


def search(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
           rounding: float = 1000.0, grid_points: int = 40, tol_share: float = 0.002,
           top: float | None = None) -> SearchResult:
    """The largest feasible amount on (0, top] (default: the market value of the collateral,
    independent of the institutional ceiling). No utilisation factor is applied: the result
    is rounded down to the currency granularity only, and the rounded amount is itself
    evaluated (stepping down to the largest feasible evaluated amount if it fails)."""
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
    top = float(m.mv if top is None else top)
    step = top / grid_points
    tol = max(tol_share * m.mv, rounding)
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
    target = min(top, best)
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
    grid = np.linspace(m.mv / points, m.mv, points)
    feas = [float(b) for b in grid if all(x["ok"] for x in appetite.check(evaluate(m, float(b), borrower, policy,
                                                                                         econ)).values())]
    best = max(feas, default=0.0)
    return {"dense_points": points, "dense_best": best, "search_sup": found,
            "missed_share_of_value": max(0.0, best - found) / max(m.mv, 1e-12)}


VERIFICATION_SURFACE_SEED = 7_777


def resample(m: Model, seed: int, paths: int | None = None, fresh_surfaces: bool = False) -> Model:
    """The same model (instruments, contract) on independent outer paths and borrower draws:
    for out-of-sample verification of a chosen amount and policy. With ``fresh_surfaces`` the
    recovery surfaces are rebuilt from the new seed's inner paths (same grids and process), so
    the verification does not rest on the surfaces that selected the amount (F06: campaign
    certification found capacities that held only on their own surfaces)."""
    n = paths or m.paths
    sc = simulate(m.ins, n, m.sc.horizon, np.random.default_rng(seed), lam=m.surface_args["lam"],
                  **m.surface_args["process"])
    extra: dict[str, Any] = {}
    if fresh_surfaces:
        # One independent surface set per model for all verification seeds: built from its own
        # inner seed (m.seed + VERIFICATION_SURFACE_SEED), never from the surfaces that chose
        # the amount, and shared across the verification resamples through the surface cache
        # instead of rebuilt for each (v0.5.8: per-seed rebuilds pushed single cases past the
        # 350-minute job limit).
        sa = dict(m.surface_args)
        sa["inner_seed_offset"] = int(m.seed + VERIFICATION_SURFACE_SEED + int(m.surface_args.get(
            "inner_seed_offset", 0))) - int(seed)
        extra = {"surfaces": {}, "surface_fingerprints": {}, "timings": {}, "portfolio": None, "surface_args": sa}
    m2 = replace(m, sc=sc, draws=lc.draws_for(n, seed + 17), seed=seed, paths=n, cache={}, fallback_state={},
                 **extra)
    return m2


def verify_independent(m: Model, amount: float, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy,
                       econ: lc.Economics, seeds: tuple[int, ...] = (1, 2, 3),
                       fresh_surfaces: bool = True) -> dict[str, Any]:
    """The chosen amount and policy re-evaluated on independent paths (several seeds). The
    in-sample estimate selected the amount, so it is optimistically biased near a binding
    constraint; these estimates are not. Reports each constraint's estimate, standard error
    and the one-sided z of the margin to its limit."""
    if amount <= 0:
        return {"amount": 0.0, "runs": []}
    runs: list[dict[str, Any]] = []
    for sk in seeds:
        mm = resample(m, m.seed + 100_003 * sk, fresh_surfaces=fresh_surfaces)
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
               m.surfaces_for(policy), m.sigma0, lc.draws_for(k, seed), censor_at_horizon=True,
               fallback=direct_fallback(m, sc), session_days=m.session_days, portfolio=m.portfolio_for(policy))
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
            m_direct: int = 4000, conditional: bool = True,
            initial_state: dict[str, Any] | None = None,
            recoverable_fn: Any = None, restoration_fn: Any = None) -> dict[str, Any]:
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
    # F22: the safe-waiting boundary is resolved session by session (not only on the wait
    # grid), up to twice the longest grid wait; beyond that it is reported as a lower bound.
    cg = d["call_and_grace"]
    w_max = 2 * max(pol.wait_grid or (1,))
    fine = [cg + w for w in range(w_max + 1)]
    delays_all = sorted(set(delays) | set(fine))
    surf_val: dict[int, float | None] = {dd: (float(m.cash + V[0] * surfs[dd](s_, dx, qs, sus, car)[0])
                                              if need_surfaces else None) for dd in delays}
    in_dom = bool(m.surf_mc.in_domain(s_, dx, qs, qmin, sus, car)[0]) if need_surfaces else None
    if recoverable_fn is not None:
        # Time-to-cash (6 Dec): the recoverable obligation after each action delay comes from
        # the same calculation as the origination decision.
        estimator = "time_to_cash"
        rec_all = {dd: float(v) for dd, v in recoverable_fn(delays_all).items()}
        prev = np.inf
        for dd in delays_all:
            rec_all[dd] = min(rec_all[dd], prev)
            prev = rec_all[dd]
        rec_val = {dd: rec_all[dd] for dd in delays}
    elif estimator == "direct":
        a = m.surface_args
        dm = recoverable_direct_multi(m.ins, m.qty, np.ones(len(m.ins)), np.array([i.vol.x_last for i in m.ins]),
                                      np.zeros(len(m.ins), dtype=bool), delays_all, m.settle, a["gdist"],
                                      a["alpha"], m_direct, 120, m.impact_k, np.random.default_rng(m.seed + 404),
                                      a["lam"], a["process"])
        rec_all = {dd: float(m.cash + V[0] * dm[dd]) for dd in delays_all}
        # Waiting longer never helps (same inner paths; enforce against noise).
        prev = np.inf
        for dd in delays_all:
            rec_all[dd] = min(rec_all[dd], prev)
            prev = rec_all[dd]
        rec_val = {dd: rec_all[dd] for dd in delays}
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
    if restoration_fn is not None:
        # Time-to-cash (6 Dec, approved): restored when the 5-day margin-call notice clears, i.e.
        # the residual loan would survive a 1-in-100 bad week without a formal call.
        restore = float(restoration_fn(rec_val[d["next_observation"]]))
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
    sw_exact: int | None = None
    sw_lower_bound = False
    if estimator in ("direct", "time_to_cash"):
        sw_exact = -1
        for w in range(w_max + 1):
            if ob <= rec_all[cg + w]:
                sw_exact = w
            else:
                break
        sw_lower_bound = sw_exact == w_max
    if stage < 3:
        shown = sw_exact if sw_exact is not None else sw
        action += ((f"; safe to wait {'at least ' if sw_lower_bound else ''}{shown} session(s) before a call "
                    "would be required") if shown >= 0 else "; calling now is already inadequate")
    cond: dict[str, Any] | None = None
    el_now: float | None = None
    if conditional:
        # F19: with the loan's exact state the simulation continues the contract (balances,
        # period boundaries, unsettled proceeds, the open order) instead of restarting it.
        r = lc.run(m.sc, m.ins, m.qty, m.cash, (float(debt) if initial_state else ob), m.contract, bor, pol, eco,
                   m.settle, m.impact_k, surfs, m.sigma0, m.draws,
                   open_call_age=(call_age_sessions if open_call else None), fallback=direct_fallback(m), session_days=m.session_days, portfolio=m.portfolio_for(pol),
                   initial_state=initial_state)
        inc = r.incidence()
        cond = {k: inc[k] for k in ("escalation", "formal_call", "recovery_order", "first_sale", "full_recovery",
                                     "loss", "complete_liquidation", "settled_repayment")}
        el_now = r.summary()["expected_loss_lifetime"]
    return {"stage": stage, "stage_label": STAGE_LABELS[stage], "recommended_action": action, "advisory_only": True,
            "debt": float(debt), "pending_proceeds": float(pending_proceeds), "obligation_used": ob,
            "collateral_value": m.mv, "collateral_market_value": m.mv, "collateral_executable_value": m.value,
            "current_ltv": float(debt) / max(m.mv, 1e-12),
            "open_call": bool(open_call), "call_age_sessions": int(call_age_sessions) if open_call else None,
            "remaining_grace_sessions": g_rem if (open_call or bool(dec["new_call"][0])) else None,
            "estimator": estimator,
            # Every named action (names sharing a delay share the value, e.g. call_and_grace and
            # the last remaining-grace delay).
            "recoverable_by_action_delay": {k: {"delay_sessions": dd, "recoverable_obligation": rec_val[dd],
                                                "surface_value": surf_val[dd]} for k, dd in d.items()},
            "surface_in_domain_at_this_state": in_dom,
            "safe_waiting_sessions": (sw_exact if sw_exact is not None else sw),
            "safe_waiting_sessions_on_grid": sw,
            "safe_waiting_is_lower_bound": sw_lower_bound,
            "safe_waiting_resolution": ("every session up to " + str(w_max) + " sessions (direct estimator); "
                                        "'lower bound' when the boundary lies beyond" if sw_exact is not None
                                        else "wait grid only (surface estimator)"),
            "call_threshold": float(dec["call_threshold"][0]),
            "safe_waiting_drives_call": ("a formal call is due exactly when waiting until the next observation "
                                         f"({pol.monitor_every} session(s)) is not safe"),
            "safe_waiting_basis": ("largest further wait on the grid " + str(list(pol.wait_grid)) + " such that "
                                   "calling after it, and after every smaller grid wait, still leaves the recovery "
                                   "adequate; -1 = calling now is already inadequate; never beyond the grid"),
            "warning_level": warn_level, "warning_basis": warn_basis, "restoration_level": restore,
            "conditional_from_now": cond, "expected_loss_from_now": el_now,
            "conditional_state": ("exact loan state continued (balances, period boundaries, unsettled proceeds, "
                                  "open order)" if initial_state else
                                  "obligation net of pending proceeds over the remaining term (restart)"),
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
                   m.impact_k, m.surfaces_for(pol), m.sigma0, lc.draws_for(1, 1), trace_paths=[0],
                   fallback=direct_fallback(m, sc), session_days=m.session_days, portfolio=m.portfolio_for(pol))
    else:
        never = lc.Borrower(p_miss_payment=0.0, p_cure_full=0.0, p_cure_partial=0.0)
        r = lc.run(sc, m.ins, m.qty, m.cash, ob, m.contract, never, pol, eco0, m.settle, m.impact_k,
                   m.surfaces_for(pol), m.sigma0, lc.draws_for(1, 1), trace_paths=[0], open_call_age=g,
                   fallback=direct_fallback(m, sc), session_days=m.session_days, portfolio=m.portfolio_for(pol))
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


def approved_ltv(cri_ltv: float, institutional_max_ltv: float) -> float:
    """The approved origination rule: Approved LTV = MIN(CRI LTV, Institutional Maximum LTV)."""
    return max(0.0, min(float(cri_ltv), float(institutional_max_ltv)))


def approve(m: Model, cri_amount: float, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy,
            econ: lc.Economics, rounding: float = 1000.0) -> dict[str, Any]:
    """Apply the institutional maximum to the independent CRI amount and verify the approved
    exposure itself. When the ceiling binds, the approved (lower) amount is evaluated: if it
    fails the appetite (expected loss is not monotone in exposure), the largest feasible
    amount at or below it is searched and reported with the resolution."""
    inst = math.floor(m.ceiling / rounding) * rounding if rounding > 0 else m.ceiling
    approved = min(cri_amount, inst)
    resolution: dict[str, Any] | None = None
    if 0 < approved < cri_amount:
        chk = appetite.check(evaluate(m, approved, borrower, policy, econ))
        if not all(x["ok"] for x in chk.values()):
            r2 = search(m, appetite, borrower, policy, econ, rounding, top=approved)
            resolution = {"ceiling_amount": approved, "ceiling_amount_constraints": chk,
                          "resolved_amount": r2.final,
                          "reading": "the institutional maximum lies in an infeasible pocket below the CRI amount "
                                     "(non-monotone risk): the largest feasible amount below it is approved"}
            approved = r2.final
    if inst < cri_amount - 1e-9:
        binding = "institutional maximum"
    elif abs(inst - cri_amount) <= 1e-9:
        binding = "institutional maximum and risk appetite (equal)"
    else:
        binding = "risk appetite"
    return {"institutional_maximum": inst, "approved_amount": approved, "binding_rule": binding,
            "resolution": resolution}


def precision_escalation(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy,
                         econ: lc.Economics, lp: LenderPolicy, rounding: float = 1000.0,
                         factor: int | None = None) -> dict[str, Any]:
    """When independent paths do not confirm the approved amount, the whole decision (the
    independent CRI amount, the institutional maximum and the approved amount) is re-made on
    a larger, independent path set (``factor`` x paths) and verified again on further
    independent sets. The escalated model is returned: every final figure (capacity,
    binding constraint, profiles) comes from it. Precision follows from the verification,
    not from a risk buffer."""
    k = factor or (4 if len(m.ins) <= 2 else 2)
    big = resample(m, m.seed + 7_777_777, paths=m.paths * k)
    r = search(big, appetite, borrower, policy, econ, rounding)
    ap = approve(big, r.final, appetite, borrower, policy, econ, rounding)
    v = verify_independent(big, ap["approved_amount"], appetite, borrower, policy, econ, seeds=(11, 12))
    return {"paths": big.paths, "search": r, "approval": ap, "final_amount": ap["approved_amount"],
            "final_ltv": ap["approved_amount"] / max(m.mv, 1e-12), "cri_amount": r.final,
            "verified_in_sample": r.verified["all_satisfied"], "independent_verification": v,
            "confirmed": bool(v.get("all_satisfied_pooled", True)), "model": big}


RESOLUTION_ROUNDS = 6


def resolve_verified_amount(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy,
                            econ: lc.Economics, start: float, rounding: float = 1000.0,
                            tol_share: float = 0.0025, rounds: int = RESOLUTION_ROUNDS) -> dict[str, Any]:
    """The largest amount at or below ``start`` that both the in-sample estimate and fresh
    independent path sets confirm (directive section 5: the exact exposure is verified;
    statistical uncertainty is resolved by verification, not by a haircut).

    The in-sample search selects the amount, so near a binding constraint its estimate is
    optimistically biased; when independent paths reject it even after precision
    escalation, the verified amount is found by bisection between zero (feasible by
    definition) and the rejected amount, each candidate checked on path sets not used to
    reject it, and the result is confirmed once more on further fresh sets.

    The bisection's own winner is selected on its path sets, so it sits at their boundary
    and the confirmation can reject it too. A rejected candidate is then the new upper
    bound and the resolution repeats on fresh bisection and confirmation sets, up to
    ``rounds`` times (more computation, never a haircut). Only if every round is rejected
    is the amount unconfirmed (NUMERICAL_UNCERTAINTY); it is never resolved to zero merely
    because one confirmation failed."""
    tol = max(rounding, tol_share * m.mv)

    def ok(b: float, seeds: tuple[int, ...]) -> bool:
        if b <= 0:
            return True
        chk = appetite.check(evaluate(m, b, borrower, policy, econ, baseline=appetite.p_avoidable_intervention is not None))
        if not all(x["ok"] for x in chk.values()):
            return False
        return bool(verify_independent(m, b, appetite, borrower, policy, econ, seeds=seeds).get("all_satisfied_pooled"))
    hi, steps, history = float(start), 0, []
    amount, final, confirmed = 0.0, {}, False
    for r in range(max(1, rounds)):
        # Disjoint seed families per round (31/32 and 41-43 in round 0, as before); none
        # coincides with the escalation (11, 12), capacity-verification (51, 52) or default sets.
        bis, conf = (31 + 30 * r, 32 + 30 * r), (41 + 30 * r, 42 + 30 * r, 43 + 30 * r)
        lo, up = 0.0, hi
        while up - lo > tol:
            mid = 0.5 * (lo + up)
            lo, up = (mid, up) if ok(mid, bis) else (lo, mid)
            steps += 1
        amount = math.floor(lo / rounding) * rounding if rounding > 0 else lo
        final = verify_independent(m, amount, appetite, borrower, policy, econ, seeds=conf) if amount > 0 else {}
        confirmed = amount <= 0 or bool(final.get("all_satisfied_pooled"))
        history.append({"round": r, "upper": hi, "candidate": amount, "confirmed": confirmed})
        if confirmed:
            break
        hi = amount                       # rejected by independent sets: the new upper bound
        if hi <= tol:
            break
    return {"start": start, "amount": amount if confirmed else 0.0, "candidate": amount, "steps": steps,
            "rounds": len(history), "history": history, "tolerance": tol, "confirmed": confirmed,
            "confirmation": final,
            "reading": "largest amount confirmed by fresh independent path sets after the first estimate and the "
                       "escalated estimate were not confirmed; binding constraint: statistical verification"}


ASSESSMENT_OUTCOMES = {
    "CAPACITY_SUPPORTED": "a positive exposure is supported and independently verified",
    "NO_SUPPORTABLE_CAPACITY": "no positive exposure satisfies the institution's appetite (verified)",
    "INSUFFICIENT_EVIDENCE": "the data contract is not met (history, prices or volumes insufficient to assess)",
    "NUMERICAL_UNCERTAINTY": ("the computation could not resolve the exposure at the available precision; remediated "
                              "by more computation, never by an eligibility restriction"),
    "LEGAL_OR_INSTITUTIONAL_RESTRICTION": "outside the legal, contractual or institution-configured scope",
}


def assessment_outcome(out: dict[str, Any]) -> dict[str, Any]:
    """One of ASSESSMENT_OUTCOMES for a decision (directive section 4.1), with the reason.
    Every instrument and portfolio is assessed by the same framework; the outcome states
    why an exposure is or is not supported."""
    status = str(out.get("decision_status", ""))
    unresolved = int(((out.get("at_final") or {}).get("direct_fallback") or {}).get("unresolved", 0) or 0)
    cons = (out.get("constraint_satisfaction") or {}).get("constraints") or {}
    thin_tail = any(v.get("tail_reliable") is False for v in cons.values() if isinstance(v, dict))
    if thin_tail:
        return {"code": "NUMERICAL_UNCERTAINTY", "meaning": ASSESSMENT_OUTCOMES["NUMERICAL_UNCERTAINTY"],
                "reason": f"the tail constraint rests on fewer than {TAIL_MIN_OBSERVATIONS} tail observations: "
                          "more paths are required"}
    if status in ("UNCONFIRMED", "UNVERIFIED") or unresolved > 0:
        code = "NUMERICAL_UNCERTAINTY"
        why = (f"decision status {status}" if status in ("UNCONFIRMED", "UNVERIFIED")
               else f"{unresolved} lifecycle states beyond the surface grid were not resolved within the budget")
    elif float(out.get("approved_amount") or 0.0) > 0:
        code, why = "CAPACITY_SUPPORTED", f"binding: {out.get('binding')}"
    elif float(out.get("cri_amount") or 0.0) <= 0:
        code, why = "NO_SUPPORTABLE_CAPACITY", f"binding: {out.get('binding')}"
    else:
        code, why = "CAPACITY_SUPPORTED", "approved amount is zero by the institutional maximum"
    return {"code": code, "meaning": ASSESSMENT_OUTCOMES[code], "reason": why}


def experience_frontier(m: Model, appetite: Appetite, borrower: lc.Borrower, econ: lc.Economics,
                        policies: dict[str, lc.Policy], el_grid: tuple[float, ...] = (0.00025, 0.001, 0.0025, 0.01),
                        five_session_grid: tuple[float | None, ...] = (0.01, 0.05, None),
                        rounding: float = 1000.0) -> list[dict[str, Any]]:
    """Risk / borrower-experience frontier: for each policy, expected-loss appetite and
    five-session first-call limit, the largest verified amount and its lifecycle outcomes.
    No appetite is selected here: the institution chooses."""
    rows = []
    for name, pol in policies.items():
        for el in el_grid:
            for f5 in five_session_grid:
                ap = replace(appetite, expected_loss_lifetime=el, p_first_call_5_sessions=f5)
                r = search(m, ap, borrower, pol, econ, rounding)
                sm = evaluate(m, r.final, borrower, pol, econ, baseline=True) if r.final > 0 else {}
                rows.append({"policy": name, "comparator": name != "selected", "el_appetite": el,
                             "first_call_5_sessions_limit": f5, "cri_amount": r.final, "amount": r.final,
                             "ltv": r.final / max(m.mv, 1e-12), "verified": r.verified["all_satisfied"],
                             "label": "independent CRI capacity (research frontier; not an approved amount)",
                             **{k: sm.get(k) for k in PROFILE_KEYS}})
    return rows


# Every agreed lender-facing metric the lifecycle computes (summary keys), so no product
# field is silently null: intervention stages, first-five-session call, actual sale, repeated
# intervention, full-recovery order, complete liquidation, settled repayment, in-term vs
# maturity sale, timing incidence by horizon (5 sessions, 1/3/6/12 months, maturity) with
# censoring, expected loss in currency and per cent, probability and severity of loss,
# expected shortfall, principal vs interest/fee loss, recovery duration, costs and sale
# amounts, retained collateral, borrower cost, lender income, funding, capital and return.
PROFILE_KEYS = ("obligation", "cash_disbursed", "expected_loss_lifetime", "expected_loss_annualised",
                "expected_loss_se", "expected_loss_currency", "expected_credit_loss", "principal_loss_mean",
                "interest_fee_loss_mean", "loss_severity_given_loss", "loss_es", "loss_es_alpha", "p_loss",
                "paths_with_loss", "p_warning", "p_escalation", "p_margin_call", "p_first_call_5_sessions",
                "p_first_sale_5_sessions", "mean_calls", "p_repeated_call", "p_recovery", "p_sale", "p_in_term_sale",
                "p_maturity_sale", "p_full_recovery", "p_full_recovery_order", "p_complete_liquidation",
                "p_settled_repayment", "p_restoration_failed", "mean_recovery_duration_sessions",
                "expected_sale_gross", "recovery_cost", "borrower_execution_cost", "excess_collateral_sold",
                "retained_collateral_value", "unsold_collateral_at_window_end", "missed_payments_mean",
                "interest_income", "fee_income", "funding_cost", "servicing_cost", "net_income",
                "unexpected_loss_capital", "return_on_capital_annualised", "p_avoidable_intervention",
                "share_of_calls_avoidable", "restricted_sessions_mean", "maturity", "loss_share_by_cause",
                "p_sale_window_capped", "incidence", "unresolved_paths", "reconciliation_max_error",
                "event_profile_note", "paths")


def frontier(m: Model, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
             rounding: float = 1000.0, appetites: tuple[float, ...] = APPETITE_GRID,
             base: Appetite | None = None) -> list[dict[str, Any]]:
    """Exposure / risk frontier over expected-loss appetites, every other appetite constraint
    (including the five-session first-call limit) held at the selected values."""
    rows = []
    base = base or Appetite()
    for a in appetites:
        ap = replace(base, expected_loss_lifetime=a)
        r = search(m, ap, borrower, policy, econ, rounding)
        s = evaluate(m, r.final, borrower, policy, econ, baseline=True) if r.final > 0 else {}
        rows.append({"appetite_expected_loss_lifetime": a, "amount": r.final, "ltv": r.final / max(m.mv, 1e-12),
                     "label": "independent CRI capacity at this appetite (research frontier)",
                     "verified": r.verified["all_satisfied"], **{k: s.get(k) for k in PROFILE_KEYS
                                                                if k not in ("incidence",)}})
    return rows


def profiles(m: Model, amounts: dict[str, float | None], borrower: lc.Borrower, policies: dict[str, lc.Policy],
             econ: lc.Economics, approved: float | None = None) -> dict[str, Any]:
    """Lender-facing risk profiles at named exposures (the independent CRI amount, the
    borrower's request, the institutional maximum and the approved amount), each evaluated at
    its own exposure on common paths, identical contract and borrower draws, for the selected
    policy and labelled comparators. No exposure is capped: an exposure above the approved
    amount is labelled hypothetical (outside approved limits), never relabelled."""
    out: dict[str, Any] = {}
    n = m.paths
    for label, b in amounts.items():
        if b is None:
            continue
        b = float(b)
        hyp = approved is not None and b > approved + 1e-6
        pols: dict[str, dict[str, Any] | None] = {}
        for name, pol in policies.items():
            if b <= 0:
                pols[name] = None
                continue
            sm = evaluate(m, b, borrower, pol, econ, baseline=True)
            row = {k: sm.get(k) for k in PROFILE_KEYS}
            row["ltv_on_executable_value"] = sm.get("ltv")
            ps = [v for k, v in row.items() if k.startswith("p_") and isinstance(v, float)]
            row["uncertainty"] = {"paths": n, "expected_loss_se": sm.get("expected_loss_se"),
                                  "probability_se_max": max((math.sqrt(max(p * (1 - p), 0.0) / max(n, 1)) for p in ps),
                                                            default=None),
                                  "note": "Monte Carlo standard errors at this path count; horizons beyond the "
                                          "contract are censored as reported in incidence"}
            pols[name] = row
        out[label] = {"amount": b, "ltv": b / max(m.mv, 1e-12), "hypothetical": hyp,
                      "provenance": {"engine": ENGINE, "surface_version": SURFACE_VERSION, "paths": n,
                                     "seed": m.seed, "surface_fingerprints": getattr(m, "surface_fingerprints", None),
                                     "valuation": "LTV on market value", "horizons": "incidence by 5 sessions, "
                                     "1/3/6/12 months and maturity (censoring reported)"},
                      "label": ("HYPOTHETICAL: exposure outside approved limits (risk shown for comparison only)"
                                if hyp else "within approved limits"),
                      "policies": pols}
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
        b_req = ltv * m.mv
        b_fixed = min(m.ceiling, b_req)
        conv_simple = lc.Policy(monitoring="conventional", recovery="sell_all", maintenance_ltv=maint, restore_ltv=ltv)
        conv_cri = lc.Policy(monitoring="conventional", recovery="selective", maintenance_ltv=maint, restore_ltv=ltv)
        rows = {}
        for label, pol in (("fixed+conventional+sell_all", conv_simple), ("fixed+conventional+planner", conv_cri),
                           ("fixed+selected_policy", cri)):
            rows[label] = _slim(evaluate(m, b_fixed, borrower, pol, econ, baseline=True))
        out["matched_exposure"][name] = {"reference_ltv": ltv, "evaluated_amount": b_fixed,
                                         "evaluated_ltv": b_fixed / m.mv, "capped_at_ceiling": b_req > m.ceiling,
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


def recovery_validation(m: Model, k: int = 96, m_direct: int = 4000, policy: lc.Policy | None = None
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
    * ``decision``: the estimator the lifecycle actually uses: the surface inside its grid;
      beyond it, the direct fallback (at the surface's own precision) wherever the
      surface's monotone bracket does not decide the comparison. The advisory monitor
      computes directly at the exact state, so its error is the direct-vs-direct noise.

    A third of the states are drawn from states beyond the tabulated grid when any exist,
    on the model's own paths or on an independent path set (the grids cover the model's own
    scenario support, so such states arise on other path sets). The bracket itself is
    checked: ``bracket_violations_beyond_2x_noise`` counts states whose direct value lies
    outside it by more than twice the direct noise.

    Errors are against ``direct_a``. Near-threshold classification: for debts at
    direct_a x (1 + b), b in [-5%, +5%], the share classified differently from direct_a, for
    the decision estimate and, as the Monte Carlo noise baseline, for direct_b."""
    from app.rc2.v3.recovery import recoverable_direct_multi
    pol = policy or lc.Policy()
    d = pol.delays(m.contract)
    surfs = m.surfaces_for(pol)
    pr = m.portfolio_for(pol)
    rng = np.random.default_rng(m.seed + 23)
    mu = np.array([i.vol.mu for i in m.ins])
    sdx = m.sd_x
    price = np.array([i.price for i in m.ins])
    n = len(m.ins)
    tmax = min(m.contract.tenor_sessions, m.sc.horizon - 1)
    w0 = m.qty * price / max(float(m.qty @ price), 1e-12)
    sf0 = surfs[d["next_observation"]]

    def summaries(sc: Scenarios) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        s_all = (sc.sigma[:, 1:tmax] / np.maximum(m.sigma0, 1e-12) * w0).sum(axis=2)
        x_all = ((sc.x[:, 1:tmax] - mu) * w0).sum(axis=2)
        dx_all = (((sc.x[:, 1:tmax] - mu) / np.maximum(sdx, 1e-9)) * w0).sum(axis=2)
        car_all = ((sc.carry[:, 1:tmax] * w0).sum(axis=2) if sc.carry is not None else np.zeros_like(s_all))
        beyond = ((s_all < sf0.grid_s[0]) | (s_all > sf0.grid_s[-1]) | (dx_all < sf0.grid_dx[0])
                  | (dx_all > sf0.grid_dx[-1]))
        if sf0.grid_c is not None:
            beyond |= (car_all < sf0.grid_c[0]) | (car_all > sf0.grid_c[-1])
        return s_all, x_all, beyond, car_all
    s_all, x_all, beyond_own, _ = summaries(m.sc)
    stressed = np.argwhere((s_all >= np.quantile(s_all, 0.9)) | (x_all <= np.quantile(x_all, 0.1)))
    # States beyond the tabulated grid. The grids cover the model's own scenario support, so
    # such states arise on other path sets (independent verification, monitoring): they are
    # sampled from an independent scenario set, where the lifecycle resolves them directly.
    alt = resample(m, m.seed + 977_003)
    _, _, beyond_alt, _ = summaries(alt.sc)
    ood_sources = [(m.sc, st) for st in np.argwhere(beyond_own)] + [(alt.sc, st) for st in np.argwhere(beyond_alt)]
    a_ = m.surface_args
    labels = {"call": d["next_observation"], "urgent": d["urgent"]}
    dl = sorted(set(labels.values()))
    rows: dict[str, list[dict[str, Any]]] = {lab: [] for lab in labels}
    t0 = time.perf_counter()
    for j in range(k):
        kind = ("random", "stressed", "beyond_grid")[j % 3]
        src = m.sc
        if kind == "beyond_grid" and ood_sources:
            src, (i, t) = ood_sources[int(rng.integers(len(ood_sources)))]
            i, t = int(i), int(t) + 1
        elif kind != "random" and stressed.size:
            i, t = (int(v) for v in stressed[int(rng.integers(len(stressed)))])
            t += 1
            kind = "stressed"
        else:
            kind = "random"
            i, t = int(rng.integers(m.sc.level.shape[0])), int(rng.integers(1, tmax))
        u = rng.uniform(0.25, 1.0, size=n)
        qres = m.qty * u
        lvl = src.level[i, t]
        vm = src.sigma[i, t] / np.maximum(m.sigma0, 1e-12)
        x0 = src.x[i, t]
        su = src.susp[i, t]
        car = src.carry[i, t] if src.carry is not None else np.zeros(n)
        ins_t = [replace(ins, price=ins.price * float(lv)) for ins, lv in zip(m.ins, lvl, strict=True)]

        def direct(seed: int, paths: int = m_direct, ins_t: list[Any] = ins_t, qres: np.ndarray = qres,
                   vm: np.ndarray = vm, x0: np.ndarray = x0, su: np.ndarray = su, car: np.ndarray = car,
                   t: int = t, adaptive: bool = False) -> dict[int, float]:
            return recoverable_direct_multi(ins_t, qres, vm, x0, su, dl, m.settle, a_["gdist"], a_["alpha"], paths,
                                            surfs[dl[0]].meta["horizon"], m.impact_k, np.random.default_rng(seed),
                                            a_["lam"], a_["process"], carry0=car, growth_from=t, adaptive=adaptive)
        # References at adaptive precision too: at high volatility two 4,000-path references
        # differed by up to 13 pp (v0.5.6: AIRTELAFRI), more than the 5 pp being tested.
        m_ref = int(m_direct * int(precision_multiplier(float(vm.max()))))
        da, db = direct(int(rng.integers(2**62)), m_ref), direct(int(rng.integers(2**62)), m_ref)
        val = qres * price * lvl
        w = val / max(val.sum(), 1e-12)
        s_ = float((w * vm).sum())
        dx_ = float((w * (x0 - mu) / np.maximum(sdx, 1e-9)).sum())
        sus_ = float((w * su).sum())
        car_ = float((w * car).sum())
        qs_, qmin_ = float(u.max()), float(u.min())
        dom = bool(surfs[dl[0]].in_domain(np.array([s_]), np.array([dx_]), np.array([qs_]), np.array([qmin_]),
                                          np.array([sus_]), np.array([car_]))[0])
        up = (s_ < sf0.grid_s[0] - 1e-9) or (dx_ > sf0.grid_dx[-1] + 1e-9) or (
            sf0.grid_c is not None and car_ > sf0.grid_c[-1] + 1e-9)
        dn = (s_ > sf0.grid_s[-1] + 1e-9) or (dx_ < sf0.grid_dx[0] - 1e-9) or (
            sf0.grid_c is not None and car_ < sf0.grid_c[0] - 1e-9)
        beyond = up or dn
        faithful = bool(summary_faithful(w[None, :], vm[None, :], ((x0 - mu) / np.maximum(sdx, 1e-9))[None, :],
                                         car[None, :])[0])
        # The lifecycle's own rule. Several instruments: the per-instrument representation at
        # the exact state. One instrument: the surface where its summary represents the
        # state, otherwise the direct fallback at the fallback's precision.
        xs_ = (x0 - mu) / np.maximum(sdx, 1e-9)
        prv = (dict(zip(dl, pr.shares(dl, w[None, :], vm[None, :], xs_[None, :], u[None, :],
                                       np.asarray(su, dtype=float)[None, :], car[None, :])[:, 0], strict=True))
               if pr is not None else None)
        pr_beyond = bool(pr.beyond(vm[None, :], xs_[None, :], car[None, :], w[None, :])[0]) if pr is not None else False
        coarse = bool(car_ > CARRY_GRID[-1] + 1e-9 or car_ < CARRY_GRID[0] - 1e-9)
        dc = direct(int(rng.integers(2**62)), FALLBACK_INNER_PATHS(int(a_["m_in"])) * int(precision_multiplier(
            float(vm.max()))), adaptive=True) if (
            pr is None and (beyond or not dom or not faithful or coarse)) else None
        partial = 1e-9 < sus_ < 1 - 1e-9
        for lab, dd in labels.items():
            sur = float(surfs[dd](np.array([s_]), np.array([dx_]), np.array([qs_]), np.array([sus_]),
                                  np.array([car_]))[0])
            lo = float(surfs[dd](np.array([s_]), np.array([dx_]), np.array([qs_]),
                                 np.array([1.0 if partial else sus_]), np.array([car_]))[0])
            hi = float(surfs[dd](np.array([s_]), np.array([dx_]), np.array([qs_]),
                                 np.array([0.0 if partial else sus_]), np.array([car_]))[0])
            # ``decision`` is the estimator the lifecycle actually uses: the surface inside the
            # grid (heterogeneous residuals and partial suspensions interpolated); beyond it,
            # the direct fallback wherever the surface's monotone bracket does not decide.
            # The advisory monitor computes directly at the exact state (``direct_b`` is its
            # independent-seed equivalent).
            rows[lab].append({"direct_a": da[dd], "direct_b": db[dd], "surface": sur,
                              "decision": (prv[dd] if prv is not None else dc[dd] if dc is not None else sur),
                              "portfolio": (prv[dd] if prv is not None else None), "pr_beyond": pr_beyond,
                              "beyond_grid": beyond,
                              "bracket": [(-math.inf if dn else lo), (math.inf if up else hi)],
                              "clamped": sur, "faithful": faithful, "direct_decision": dc is not None,
                              "in_domain": dom, "sample": kind, "stressed": kind != "random", "s": s_, "dx": dx_,
                              "susp_frac": sus_, "carry": car_, "qshare_max": qs_, "qshare_min": qmin_,
                              "session": t})
    out: dict[str, Any] = {}
    band = np.linspace(-0.05, 0.05, 21)

    def above(r: dict[str, Any], key: str, debt: float) -> bool:
        return bool(debt > r[key])

    def mis(rs: list[dict[str, Any]], key: str) -> float:
        return float(np.mean([[above(r, key, r["direct_a"] * (1 + b)) != (r["direct_a"] * (1 + b) > r["direct_a"])
                               for b in band] for r in rs]))
    for lab, rs in rows.items():
        def err(key: str, rs: list[dict[str, Any]] = rs, ref: str = "reference") -> dict[str, float]:
            # The reference is the mean of the two independent direct estimates (2 x m_direct
            # inner paths): a single reference's own noise reached 8 pp on volatile states
            # (campaign v0.5.3: MSFT, where it exceeded the estimator's error), so measuring
            # the 5 pp criterion against one of them measured the reference, not the estimator.
            e = np.array([r[key] - (0.5 * (r["direct_a"] + r["direct_b"]) if ref == "reference" else r[ref])
                          for r in rs])
            return {"mean": float(e.mean()), "mean_abs": float(np.abs(e).mean()),
                    "max_overestimate": float(max(e.max(), 0.0)), "max_underestimate": float(max(-e.min(), 0.0)),
                    "max_abs": float(np.abs(e).max())}
        dec_e, sur_e, noise = err("decision"), err("surface"), err("direct_b", ref="direct_a")
        ref_noise = {k: 0.5 * v for k, v in noise.items()}      # of the mean of the two references
        mis_dec, mis_noise = mis(rs, "decision"), mis(rs, "direct_b")
        ood_rows = [r for r in rs if not r["in_domain"]]
        bey = [r for r in rs if r["beyond_grid"]]
        approx = [r for r in rs if not r["in_domain"] and not r["beyond_grid"]]
        nz = float(np.mean([abs(r["direct_b"] - r["direct_a"]) for r in rs])) if rs else 0.0
        bracket_viol = [r for r in bey if not (r["bracket"][0] - 2 * nz <= r["direct_a"] <= r["bracket"][1] + 2 * nz)]
        out[lab] = {"delay_sessions": labels[lab], "states": len(rs),
                    "estimator": ("the lifecycle estimator: the surface inside its grid (heterogeneous residual legs "
                                  "and partial suspensions interpolated); beyond the grid, the direct fallback where "
                                  "the surface's monotone bracket does not decide"),
                    "out_of_domain_states": len(ood_rows),
                    "out_of_domain_error": err("decision", ood_rows) if ood_rows else None,
                    "beyond_grid_states": len(bey),
                    "beyond_grid_error": err("decision", bey) if bey else None,
                    "beyond_grid_clamped_error": err("clamped", bey) if bey else None,
                    "bracket_violations_beyond_2x_noise": len(bracket_viol),
                    "approximated_states": len(approx),
                    "approximated_error": err("decision", approx) if approx else None,
                    "in_domain_error": (err("decision", [r for r in rs if r["in_domain"]])
                                        if len(ood_rows) < len(rs) else None),
                    "monitor_estimator_error": noise,
                    "decision_error": dec_e, "surface_error": sur_e, "direct_noise": noise,
                    "reference": "mean of two independent direct estimates", "reference_noise": ref_noise,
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


def granularity(market_value: float) -> float:
    """Monetary granularity of decided amounts, scaled to the position (F07: no universal
    rounding): a power of ten no larger than 0.01% of the collateral market value, at least
    one currency unit. NGN 5m -> 100; USD 250k -> 10; NGN 2bn -> 100,000."""
    if market_value <= 0:
        return 1.0
    return float(max(1.0, 10.0 ** math.floor(math.log10(market_value * 1e-4))))


def decision(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
             lp: LenderPolicy, rounding: float | None = None, with_frontier: bool = True,
             with_compare: bool = True, requested_amount: float | None = None,
             with_comparators: bool = True, verify: bool = True, escalate: bool = True) -> dict[str, Any]:
    """Lending decision under the institution-selected policy (default: the approved CRI
    five-stage policy): the independent CRI amount, the institutional maximum and the
    approved amount = MIN(CRI, institutional maximum), each reported separately. The
    approved exposure is evaluated and independently verified; if independent paths do not
    confirm it, the whole decision is re-made on a larger path set and every final figure
    comes from that set. Comparators are reported beside it, labelled; the decision never
    switches policy because a comparator lends more."""
    rounding = granularity(m.mv) if rounding is None else float(rounding)
    r = search(m, appetite, borrower, policy, econ, rounding)
    ap = approve(m, r.final, appetite, borrower, policy, econ, rounding)
    dm, dr = m, r                                    # the model and search behind the final figures
    iv: dict[str, Any] | None = None
    pe: dict[str, Any] | None = None
    if verify:
        iv = verify_independent(m, ap["approved_amount"], appetite, borrower, policy, econ)
        if escalate and not iv.get("all_satisfied_pooled", True):
            pe = precision_escalation(m, appetite, borrower, policy, econ, lp, rounding)
            dm, dr, ap = pe["model"], pe["search"], pe["approval"]
    vr: dict[str, Any] | None = None
    if pe is not None and not pe["confirmed"] and ap["approved_amount"] > 0:
        vr = resolve_verified_amount(dm, appetite, borrower, policy, econ, ap["approved_amount"], rounding)
        ap = {**ap, "approved_amount": vr["amount"], "binding_rule": "statistical verification",
              "verification_resolution": {k: v for k, v in vr.items() if k != "confirmation"}}
    final = ap["approved_amount"]
    at = evaluate(dm, final, borrower, policy, econ, baseline=True) if final > 0 else {}
    # F08: a tail constraint (expected shortfall) that rests on too few tail observations is
    # remediated by computation: the decision is re-made on larger independent path sets
    # (x4, then x16) before NUMERICAL_UNCERTAINTY is reported.
    tail_escalation: list[dict[str, Any]] = []
    if escalate and final > 0:
        for k in (4, 16):
            thin = [c for c, v in appetite.check(at).items() if v.get("tail_reliable") is False]
            if not thin:
                break
            pe_t = precision_escalation(m, appetite, borrower, policy, econ, lp, rounding, factor=k)
            pe, vr = pe_t, None               # the status reflects the escalated verification
            dm, dr, ap = pe_t["model"], pe_t["search"], pe_t["approval"]
            final = ap["approved_amount"]
            at = evaluate(dm, final, borrower, policy, econ, baseline=True) if final > 0 else {}
            tail_escalation.append({"factor": k, "paths": dm.paths, "thin_constraints": thin,
                                    "confirmed": pe_t["confirmed"]})
    mv = dm.mv
    hypothetical = m.mode != "admissible"
    chk = appetite.check(at) if at else {}
    out: dict[str, Any] = {"engine": ENGINE, "mode": m.mode,
           "status": ("HYPOTHETICAL STRESS SCENARIO: not a lending decision" if hypothetical else
                      "decision under an approved appetite" if appetite.approved else
                      "conditional research assessment: no institutional appetite approved"),
           "origination_rule": "approved = MIN(CRI amount, institutional maximum); CRI amount determined "
                               "independently of the institutional maximum; no utilisation factor",
           "valuation": {"market_value": mv, "executable_value": dm.value,
                         "convention": "LTVs and the institutional maximum are on market value (closing prices plus "
                                       "cash); spreads, costs and impact enter only the risk calculation through the "
                                       "executable value and the recovery simulation"},
           "collateral_value": mv,
           "cri_amount": dr.final, "cri_ltv": dr.final / max(mv, 1e-12),
           "risk_capacity_sup": dr.sup, "risk_capacity_ltv": dr.sup / max(mv, 1e-12),
           "search_domain": SEARCH_DOMAIN,
           "institutional_maximum": ap["institutional_maximum"],
           "institutional_maximum_ltv": ap["institutional_maximum"] / max(mv, 1e-12),
           "institutional_ceiling": ap["institutional_maximum"],
           "institutional_ceiling_ltv": ap["institutional_maximum"] / max(mv, 1e-12),
           "approved_amount": final, "approved_ltv": final / max(mv, 1e-12),
           "final_amount": final, "final_ltv": final / max(mv, 1e-12),
           "approval": {k: v for k, v in ap.items()},
           "constraint_satisfaction": {"amount": final, "constraints": chk,
                                       "all_satisfied": final <= 0 or all(x["ok"] for x in chk.values()),
                                       "evaluated_at_final": final > 0, "paths": dm.paths},
           "appetite": asdict(appetite),
           "policy": asdict(policy), "policy_label": "institution-selected policy",
           "at_final": at, "search": {"evaluations": dr.evaluations, "tolerance": dr.tolerance,
                                      "grid_step": dr.grid_step, "grid": dr.grid, "domain": SEARCH_DOMAIN,
                                      "resolution_note": "a feasible region narrower than one grid step between two "
                                                         "infeasible grid points can be missed; validation bounds it"},
           "binding": _binding(appetite, ap, dr, at),
           "eligibility": m.eligibility, "excluded_collateral": m.excluded,
           "evidence": m.evidence, "session_audit": m.audits, "contract": m.contract.to_dict(),
           "borrower_scenario": asdict(borrower), "economics": asdict(econ),
           "scenario_process": m.sc.meta,
           "reproducibility": {"engine": ENGINE, "seed": dm.seed, "paths": dm.paths,
                               "first_estimate_paths": m.paths, "escalated": pe is not None,
                               "surface_version": SURFACE_VERSION,
                               "surface_inner_paths": m.surf_mc.inner_paths, "horizon_sessions": m.sc.horizon,
                               "surface_delays": sorted(m.surfaces), "surface_fingerprints": m.surface_fingerprints,
                               "timings_seconds": m.timings}}
    comps = comparator_policies() if with_comparators else {}
    # Advisory stage 1 measured against this loan's own origination capacity (no cash-flow effect).
    advisory = replace(policy, origination_capacity=dr.final) if policy.monitoring == "cri" else policy
    pols = {"selected": advisory, **comps}
    amounts: dict[str, float | None] = {"cri_capacity": dr.final, "requested": requested_amount,
                                        "institutional_maximum": ap["institutional_maximum"], "approved": final}
    out["profiles"] = profiles(dm, amounts, borrower, pols, econ, approved=final)
    out["profiles"]["recommended"] = out["profiles"]["approved"]          # alias (earlier field name)
    out["profiles"]["institutional_ceiling"] = out["profiles"]["institutional_maximum"]
    if with_comparators:
        cap = {}
        for name, pol in comps.items():
            rc = search(dm, appetite, borrower, pol, econ, rounding)
            cap[name] = {"cri_amount": rc.final, "ltv": rc.final / max(mv, 1e-12),
                         "approved_amount": min(rc.final, ap["institutional_maximum"]),
                         "verified": rc.verified["all_satisfied"],
                         "label": "comparator capacity under the same appetite (research reference, not the decision)"}
        out["comparator_capacity"] = cap
    if policy.monitoring == "cri":
        st0 = lc._State(dm.sc, dm.ins, dm.qty, dm.sigma0, dm.sd_x)
        V0, s0, dx0, su0, qs0 = st0(0, dm.qty[None, :], np.array([0]))
        dn = policy.delays(dm.contract)["next_observation"]
        pr0 = dm.portfolio_for(policy)
        if pr0 is not None:      # several instruments: the same representation as the decisions
            w_, vm_, xs_, q_, su_i, c_i = st0.last_instr
            share0 = float(pr0.shares([dn], w_, vm_, xs_, q_, np.asarray(su_i, dtype=float), c_i)[0, 0])
        else:
            share0 = float(dm.surfaces_for(policy)[dn](s0, dx0, qs0, su0)[0])
        out["monitoring_reference"] = {
            "origination_capacity": dr.final,
            "origination_recoverable": float(dm.cash + V0[0] * share0),
            "use": "stage 1 compares the obligation with the CRI capacity recalculated at the current state; the "
                   "origination figures serve only as a labelled approximation when no refreshed capacity exists"}
    if iv is not None:
        out["independent_verification"] = iv
    if pe is not None:
        out["precision_escalation"] = {k: v for k, v in pe.items() if k not in ("model", "search")}
        out["precision_escalation"]["independent_verification"] = pe["independent_verification"]
        out["decision_before_escalation"] = {"cri_amount": r.final, "approved_amount": min(r.final, m.ceiling),
                                             "paths": m.paths}
        out["status"] += ("; decision re-made on a larger independent path set because independent paths did not "
                          "confirm the first estimate; all final figures come from that set")
    if not verify:
        out["decision_status"] = "UNVERIFIED"
    elif pe is not None and vr is not None:
        out["decision_status"] = "CONFIRMED_AT_VERIFIED_AMOUNT" if vr["confirmed"] else "UNCONFIRMED"
        out["verification_resolution"] = vr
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
    # F06: the independent CRI capacity is verified on its own, not only the (lower) approved
    # amount: the institutional maximum must not mask uncertainty about uncapped capacity.
    if verify and dr.final > final + 1e-9:
        cv = verify_independent(dm, dr.final, appetite, borrower, policy, econ, seeds=(51, 52))
        ok = bool(cv.get("all_satisfied_pooled"))
        out["cri_capacity_verification"] = {
            "amount": dr.final, "confirmed": ok, "pooled": cv.get("pooled"),
            "reading": "independent outer paths at the uncapped CRI capacity; the approved amount is verified "
                       "separately above"}
        if ok:
            out["cri_capacity_verified_amount"] = dr.final
        elif escalate:
            # The capacity the search found is not confirmed on independent paths: the largest
            # independently confirmed capacity is reported (maximum DEFENSIBLE capacity).
            rv_ = resolve_verified_amount(dm, appetite, borrower, policy, econ, dr.final, rounding)
            out["cri_capacity_verification"]["resolution"] = {k: v for k, v in rv_.items() if k != "confirmation"}
            out["cri_capacity_verified_amount"] = rv_["amount"] if rv_["confirmed"] else None
    elif verify and dr.final > 0 and out["decision_status"].startswith("CONFIRMED"):
        out["cri_capacity_verified_amount"] = dr.final           # verified as the approved amount
    if out.get("cri_capacity_verified_amount") is not None:
        out["cri_capacity_verified_ltv"] = out["cri_capacity_verified_amount"] / max(mv, 1e-12)
    out["granularity"] = {"rounding": rounding, "rule": "power of ten <= 0.01% of collateral market value",
                          "search_tolerance": dr.tolerance}
    out["tail_escalation"] = tail_escalation or None
    out["assessment_outcome"] = assessment_outcome(out)
    # F42: the decision is bound to the exact methodology and inputs that produced it.
    import os as _os
    out["model_binding"] = {"engine": ENGINE, "surface_version": SURFACE_VERSION,
                            "code_commit": _os.environ.get("CRI_GIT_SHA", "unknown"),
                            "surface_fingerprints": dm.surface_fingerprints, "seed": dm.seed, "paths": dm.paths,
                            "data": {k: v for k, v in (m.evidence or {}).items() if k == "dataset"} or None}
    if dr.final < 0.05 * mv:
        out["low_ltv_explanation"] = explain_low(dm, appetite, borrower, policy, econ, dr)
    if with_frontier:
        out["frontier"] = frontier(dm, borrower, policy, econ, rounding, base=appetite)
    if with_compare:
        out["comparison"] = compare(dm, borrower, econ, final, policy)
    return out


def _binding(appetite: Appetite, ap: dict[str, Any], r: SearchResult, at: dict[str, Any]) -> str:
    if ap["binding_rule"].startswith("institutional maximum") or ap["binding_rule"] == "statistical verification":
        return ap["binding_rule"]
    if r.final <= 0:
        return "risk appetite (no positive amount satisfies it)"
    chk = appetite.check(at) if at else {}
    ratios = {k: (v["value"] or 0.0) / v["limit"] for k, v in chk.items() if v["limit"]}
    return f"risk appetite ({max(ratios, key=lambda k: ratios[k])})" if ratios else "risk appetite"


def explain_low(m: Model, appetite: Appetite, borrower: lc.Borrower, policy: lc.Policy, econ: lc.Economics,
                r: SearchResult) -> dict[str, Any]:
    """Financial explanation of a decision below 5% LTV (an investigation requirement, not a
    floor): what the lifecycle looks like at 5% and at 25% of collateral value, which
    constraint fails, and where the losses come from."""
    rows = {}
    for share in (0.05, 0.25):
        b = share * m.mv
        s = evaluate(m, b, borrower, policy, econ)
        rows[f"{share:.0%}"] = {"constraints": appetite.check(s), "expected_loss_lifetime": s["expected_loss_lifetime"],
                                "loss_es": s["loss_es"], "p_loss": s["p_loss"], "p_margin_call": s["p_margin_call"],
                                "p_first_call_5_sessions": s["p_first_call_5_sessions"],
                                "maturity_default": s["maturity"]["default"], "p_recovery": s["p_recovery"],
                                "loss_share_by_cause": s.get("loss_share_by_cause"),
                                "p_sale_window_capped": s.get("p_sale_window_capped")}
    ev = [(float(k[0]), c) for k, c in m.cache.items() if isinstance(k[0], float) and float(k[0]) > 0]
    best = min(ev, key=lambda x: x[1]["expected_loss_lifetime"]) if ev else None
    return {"final_ltv": r.final / max(m.mv, 1e-12),
            "lowest_expected_loss_evaluated": ({"ltv": best[0] / m.mv, "expected_loss_lifetime":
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
