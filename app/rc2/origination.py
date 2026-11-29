"""RC2 origination: first-passage capacity with a persistent liquidity state, traced.

RC1 (frozen, ``app/candidate/engine.py``) computes origination capacity as the
largest balance B with

    P( B * G(t) > L(t) for some t <= h ) <= 1 - confidence,
    L(t) = cash + V(t) * (1 - H(t)),
    H(t) = clip( H0 * (sigma_t / sigma_0) * sqrt(1 / max(nu_t, 0.05)), 0, 0.99 ),

where H0 is the margin-call haircut already implied by the stressed (ES99)
recovery simulation and nu_t is the simulated *volume* of session t: the
persistent liquidity multiplier times a fill indicator that is zero on a
no-fill, suspended or limit-locked session.

Defect (Report 20): the fill indicator is an independent draw each session in
the simulation (no persistence: the next session fills with the same
probability). Reading it as the liquidity state turns one session without a
trade into a persistent collapse of liquidity to 5% of normal; H(t) is then
scaled by sqrt(20) = 4.47 and, for a 20% haircut with any rise in volatility,
reaches the 0.99 ceiling: the margin-call level, and with it the lending value,
falls to about 1% of the collateral. With a no-fill probability of about 24%
per session on NGX, about 75% of paths contain such a session within five
sessions, so the 1% first-passage quantile is set by it. Volume x10 does not
help because nu_t is a relative multiplier. Moreover the same no-fill sessions
are already in H0: the recovery simulation that produces the margin-call
level sells through them. The fill indicator is therefore counted twice, once
correctly (as delay inside the recovery simulation) and once as near-total
impairment.

RC2 ``liquidity_state="persistent"`` replaces nu_t by the persistent state:
the expected exit duration given the state at t, relative to today,

    R(t) = ( T0 / nu_p(t) + S * suspended(t) ) / T0,
    H(t) = clip( H0 * (sigma_t / sigma_0) * sqrt(R(t)), 0, 0.99 ),

with nu_p the AR(1) liquidity multiplier (including its fall with drawdown),
T0 the median execution duration at the margin call and S the expected
remaining suspension. A temporary inability to execute is a delay, already
priced in H0; only a persistent fall in liquidity or a suspension lengthens
the exit. Everything else is RC1's.

``liquidity_state="instantaneous"`` reproduces RC1 exactly (tested).
"""
from __future__ import annotations

import contextvars
import hashlib
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np
from scipy import stats

import app.candidate.engine as _eng
from app.candidate.engine import T4_SCALE, CandidateConfig, CandidateEngine, _Sim
from app.rc2.v3.breakpoints import FirstBreachModel, largest_feasible

LIQUIDITY_STATES = ("instantaneous", "persistent", "none")


NO_FILL_MODELS = ("rc1_stale", "evidence")


@dataclass
class RC2Options:
    liquidity_state: str = "persistent"
    trace: bool = False
    # No-fill probability per session. rc1_stale: RC1's 0.5 x share of unchanged closes.
    # evidence: from observed sessions only (app/rc2/bars.py): the share of sessions whose
    # reported volume is below thin_print_fraction x the median traded volume (zero
    # included: a positive print is not by itself executable liquidity), as the
    # no_fill_quantile of its Beta(0.5 + k, 0.5 + n - k) posterior, times no_fill_stress.
    # With fewer than no_fill_min_sessions observed sessions the instrument has no
    # evidence: RC1's mapping is used and the result is flagged as an assumption.
    no_fill_model: str = "rc1_stale"
    no_fill_window: int = 250
    no_fill_quantile: float = 0.95
    no_fill_stress: float = 1.5
    thin_print_fraction: float = 0.2
    no_fill_min_sessions: int = 40

    def __post_init__(self) -> None:
        if self.liquidity_state not in LIQUIDITY_STATES:
            raise ValueError(f"liquidity_state must be one of {LIQUIDITY_STATES}")
        if self.no_fill_model not in NO_FILL_MODELS:
            raise ValueError(f"no_fill_model must be one of {NO_FILL_MODELS}")


def no_fill_evidence(bars: list[dict[str, Any]], opt: RC2Options) -> dict[str, Any]:
    """Per-instrument no-fill estimate from observed sessions only."""
    ev = [b for b in bars[-opt.no_fill_window:]
          if b.get("volume_source", "observed" if b.get("volume_reported") else "missing")
          in ("observed", "observed_no_trade")]
    n = len(ev)
    if n < opt.no_fill_min_sessions:
        return {"basis": "insufficient observed sessions", "observed_sessions": n, "p_no_fill": None}
    pos = sorted(float(b["volume"]) for b in ev if float(b["volume"]) > 0)
    med = pos[len(pos) // 2] if pos else 0.0
    thr = opt.thin_print_fraction * med
    k = sum(1 for b in ev if float(b["volume"]) < thr or float(b["volume"]) <= 0)
    zero = sum(1 for b in ev if float(b["volume"]) <= 0)
    q = float(stats.beta.ppf(opt.no_fill_quantile, 0.5 + k, 0.5 + n - k))
    return {"basis": "observed sessions", "observed_sessions": n, "no_trade_sessions": zero,
            "thin_or_no_trade_sessions": k, "median_traded_volume": med, "thin_threshold": thr,
            "share": k / n, "posterior_quantile": q, "stress": opt.no_fill_stress,
            "p_no_fill": min(0.95, q * opt.no_fill_stress)}


@dataclass
class FirstPassageTrace:
    """What set the origination capacity: the quantile path and the mechanism."""
    sessions: int = 0
    confidence: float = 0.0
    v0: float = 0.0
    margin_call_level: float = 0.0
    h0: float = 0.0
    capacity: dict[str, float] = field(default_factory=dict)          # by liquidity state, same paths
    quantile_path: dict[str, Any] = field(default_factory=dict)
    shares: dict[str, float] = field(default_factory=dict)


@dataclass
class LifetimeSpec:
    term_sessions: int
    performing: np.ndarray            # G_p[t]: obligation with scheduled payments
    distress: np.ndarray              # G_d[t]: obligation with no payments
    cure: float = 0.5
    el_budget: float = 0.001          # expected lifetime loss, share of the drawdown obligation
    max_p_intervention: float | None = None   # optional appetite: P(intervention within the term)
    grid_step: int = 5
    max_sessions: int = 420


class RC2Engine(CandidateEngine):
    model_id = "candidate_rc2"

    def __init__(self, config: CandidateConfig | None = None, priors: dict[str, Any] | None = None,
                 options: RC2Options | None = None):
        super().__init__(config, priors)
        self.opt = options or RC2Options()
        self._liq: np.ndarray | None = None
        self._susp: np.ndarray | None = None
        self._exec_t0: float = 1.0
        self.trace: FirstPassageTrace | None = None
        self._ctx: tuple[_Sim, np.ndarray, float, float] | None = None
        self.no_fill: dict[str, dict[str, Any]] = {}
        self._growth: np.ndarray | None = None
        self.lifetime_spec: LifetimeSpec | None = None
        self._long: dict[str, Any] | None = None
        self._grace = 1

    def evaluate(self, *args: Any, **kw: Any) -> Any:
        """RC1's evaluation, with this engine's no-fill estimates and, when set
        (``set_growth``), its contractual obligation path, both local to this engine."""
        bars = kw.get("bars") or {}
        self.no_fill = ({k: no_fill_evidence(v, self.opt) for k, v in bars.items()}
                        if self.opt.no_fill_model == "evidence" else {})
        if self._growth is None:            # no contract of its own: the caller's context applies
            return super().evaluate(*args, **kw)
        token = _ACTIVE_GROWTH.set(self._growth)
        try:
            return super().evaluate(*args, **kw)
        finally:
            _ACTIVE_GROWTH.reset(token)

    def set_growth(self, growth: np.ndarray | None) -> RC2Engine:
        self._growth = None if growth is None else np.asarray(growth, dtype=float)
        return self
        self._trace_target: tuple[int, float] | None = None

    # -------------------------------------------------- simulation (RC1, recorded)

    def _simulate(self, est: list[Any], limits: list[float | None], weights: np.ndarray,
                  horizon: int, rng: np.random.Generator, susp_sessions: np.ndarray | None = None,
                  recent_weight: float = 1.0) -> tuple[np.ndarray, np.ndarray, np.ndarray, bool, dict[str, Any]]:
        """RC1's simulation, draw for draw (same random-number sequence), additionally
        recording the persistent liquidity multiplier and the suspension state. With a
        lifetime specification, a second, independently seeded scenario set covers the
        contractual term (the near-term scenarios, and so near-term capacity, are unchanged)."""
        seed_long = int(hashlib.sha256(repr(rng.bit_generator.state).encode()).hexdigest()[:15], 16)
        level, sigma, volume, joint, st, liq, susp = self._sim_core(est, limits, weights, horizon, rng,
                                                                   susp_sessions, recent_weight)
        self._liq, self._susp = liq, susp
        self._long = None
        if self.lifetime_spec is not None:
            h_long = int(min(self.lifetime_spec.max_sessions, horizon + self.lifetime_spec.term_sessions))
            lv, sg, vo, _, _, lq, su = self._sim_core(est, limits, weights, h_long, np.random.default_rng(seed_long),
                                                     susp_sessions, recent_weight)
            # Over a full term a few extreme paths can overflow; bound them so that unsold
            # quantities (zero) never multiply an infinite price (0 x inf = nan).
            lv = np.nan_to_num(np.clip(lv, 0.0, 1e6), nan=0.0, posinf=1e6)
            sg = np.nan_to_num(np.clip(sg, 0.0, 10.0), nan=10.0, posinf=10.0)
            self._long = {"level": lv, "sigma": sg, "volume": vo, "liq": lq, "susp": su, "horizon": h_long}
        return level, sigma, volume, joint, st

    def _sim_core(self, est: list[Any], limits: list[float | None], weights: np.ndarray, horizon: int,
                  rng: np.random.Generator, susp_sessions: np.ndarray | None, recent_weight: float
                  ) -> tuple[np.ndarray, np.ndarray, np.ndarray, bool, dict[str, Any], np.ndarray, np.ndarray]:
        cfg = self.cfg
        m, n = cfg.n_paths, len(est)
        res_dates = [e.dates[-e.residuals.size:] for e in est]
        common = sorted(set.intersection(*[set(d) for d in res_dates])) if n else []
        joint = len(common) >= 60
        z = np.empty((m, horizon, n))
        if joint:
            pos = [{d: i for i, d in enumerate(ds)} for ds in res_dates]
            table = np.array([[e.residuals[pos[j][d]] for j, e in enumerate(est)] for d in common])
            if recent_weight > 1.0:
                wts = np.ones(len(common))
                wts[-cfg.regime_recent_sessions:] = recent_weight
                z[:] = table[rng.choice(len(common), size=(m, horizon), p=wts / wts.sum())]
            else:
                z[:] = table[rng.integers(0, len(common), size=(m, horizon))]
        else:
            u = rng.random((m, horizon))
            for j, e in enumerate(est):
                z[:, :, j] = np.quantile(e.residuals, u)
        for j, e in enumerate(est):
            if e.tail_weight < 1.0:
                pool = np.sort(e.residuals)
                ranks = (np.searchsorted(pool, z[:, :, j], side="left") + 0.5) / pool.size
                swap = rng.random((m, horizon)) >= e.tail_weight
                t = stats.t.ppf(np.clip(ranks, 1e-6, 1 - 1e-6), 4) * T4_SCALE
                z[:, :, j] = np.where(swap, t, z[:, :, j])
        sig0 = np.array([e.sigma_used for e in est])
        var = np.broadcast_to(sig0**2, (m, n)).copy()
        logp = np.zeros((m, n))
        level = np.ones((m, horizon + 1, n))
        sigma = np.empty((m, horizon + 1, n))
        sigma[:, 0] = sig0
        volume = np.ones((m, horizon + 1, n))
        liq = np.ones((m, horizon + 1, n))
        susp_all = np.zeros((m, horizon + 1, n), dtype=bool)
        a = np.zeros((m, n))
        p_nf = np.array([self._p_no_fill(e) for e in est])
        p_susp = np.array([max(cfg.suspension_floor, e.missing_share / max(cfg.suspension_mean_sessions, 1.0))
                           for e in est])
        suspended = np.zeros((m, n), dtype=bool)
        carry = np.zeros((m, n))
        lim = np.array([math.log(1 - x) if (x and cfg.price_limit_scenarios) else -np.inf for x in limits])
        counts = {"limit_down_sessions": 0, "suspended_sessions": 0, "no_fill_sessions": 0}
        for t in range(horizon):
            s = np.sqrt(var)
            r = s * z[:, t] + carry
            carry = np.zeros((m, n))
            start = rng.random((m, n)) < p_susp
            stay = suspended & (rng.random((m, n)) > 1.0 / max(cfg.suspension_mean_sessions, 1.0))
            suspended = stay | start
            if susp_sessions is not None:
                suspended = suspended | (t < susp_sessions)[None, :]
            carry = np.where(suspended, r, carry)
            r = np.where(suspended, 0.0, r)
            locked = r < lim
            carry = carry + np.where(locked, r - lim, 0.0)
            r = np.where(locked, lim, r)
            logp = logp + r
            level[:, t + 1] = np.exp(logp)
            sigma[:, t + 1] = s
            port = np.exp(logp) @ weights
            dd = np.clip(1.0 - port, 0.0, 1.0)[:, None]
            a = cfg.liquidity_persistence * a + cfg.liquidity_noise_sd * math.sqrt(
                1 - cfg.liquidity_persistence**2) * rng.standard_normal((m, n))
            nu = np.clip(np.exp(a - 0.5 * cfg.liquidity_noise_sd**2) * (1 - cfg.volume_drawdown_elasticity * dd),
                         cfg.min_volume_multiplier, 3.0)
            no_fill = rng.random((m, n)) < p_nf
            fill = ~(suspended | locked | no_fill)
            volume[:, t + 1] = nu * fill
            liq[:, t + 1] = nu
            susp_all[:, t + 1] = suspended
            counts["limit_down_sessions"] += int(locked.sum())
            counts["suspended_sessions"] += int(suspended.sum())
            counts["no_fill_sessions"] += int(no_fill.sum())
            var = cfg.ewma_lambda * var + (1 - cfg.ewma_lambda) * (s * z[:, t]) ** 2
        tot = m * horizon * max(n, 1)
        st = {k: v / tot for k, v in counts.items()}
        return level, sigma, volume, joint, st, liq, susp_all

    def _p_no_fill(self, e: Any) -> float:
        rc1 = self.cfg.no_fill_share_of_stale * e.stale_share
        if self.opt.no_fill_model != "evidence":
            return rc1
        x = self.no_fill.get(e.key)
        if not x or x.get("p_no_fill") is None:
            if x is not None:
                x["used"] = "rc1_stale (no observed evidence: assumption)"
                x["p_used"] = rc1
            return rc1
        x["used"] = "evidence"
        x["p_used"] = float(x["p_no_fill"])
        x["rc1_stale_equivalent"] = rc1
        return float(x["p_no_fill"])

    # -------------------------------------------------- thresholds and first passage

    def _thresholds(self, sim: _Sim, q: np.ndarray, cash: float, grace: int, delay: int,
                    headroom: int | None = None, delayed: float = 0.0, addon: float = 0.0,
                    sim_restore: _Sim | None = None, q_cov: np.ndarray | None = None) -> dict[str, float]:
        cfg = self.cfg
        _, mc_med, _ = self._coverage_es(sim, q, cash, 1 + grace, cfg.margin_call_confidence)
        self._exec_t0 = max(1.0, float(mc_med))
        if headroom is not None:          # the final, capacity-setting call: keep its context
            b_mc_l, _, _ = self._coverage_es(sim, q, cash, 1 + grace, cfg.margin_call_confidence)
            self._ctx = (sim, q, cash, b_mc_l)
            self._grace = grace
        self._trace_target = (min(headroom or cfg.headroom_sessions, sim.horizon), cfg.headroom_confidence)
        return super()._thresholds(sim, q, cash, grace, delay, headroom, delayed, addon, sim_restore, q_cov)

    def _haircut_path(self, sim: _Sim, q: np.ndarray, h0: float, sessions: int, mode: str,
                      liq: np.ndarray | None = None, susp_arr: np.ndarray | None = None
                      ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """H(t) per path and session, and the liquidity factor and volatility ratio used."""
        v0 = float(q @ sim.price)
        w = q * sim.price / v0
        sig_t = np.sqrt(((sim.sigma[:, 1:sessions + 1] * w) ** 2).sum(axis=2))
        sig_0 = float(np.sqrt(((sim.sigma[:, 0].mean(axis=0) * w) ** 2).sum())) or 1e-12
        vol_ratio = sig_t / sig_0
        if mode == "instantaneous":                                   # RC1
            nu_t = np.maximum((sim.volume[:, 1:sessions + 1] * w).sum(axis=2), 0.05)
            liq_factor = np.sqrt(1.0 / nu_t)
        elif mode == "persistent" and (liq if liq is not None else self._liq) is not None \
                and (liq if liq is not None else self._liq).shape[1] > sessions:    # type: ignore[union-attr]
            lq = liq if liq is not None else self._liq
            sp = susp_arr if susp_arr is not None else self._susp
            t0 = self._exec_t0
            s_rem = float(self.cfg.suspension_mean_sessions)
            nu_p = lq[:, 1:sessions + 1]                               # type: ignore[index]
            susp = sp[:, 1:sessions + 1] if sp is not None else np.zeros_like(nu_p, bool)
            ratio = ((t0 / nu_p + s_rem * susp) / t0 * w).sum(axis=2)
            liq_factor = np.sqrt(np.maximum(ratio, 0.0))
        else:                                                         # "none", or no recorded state
            liq_factor = np.ones_like(vol_ratio)
        h_t = np.clip(h0 * vol_ratio * liq_factor, 0.0, 0.99)
        return h_t, liq_factor, vol_ratio

    def _fp_from(self, sim: _Sim, q: np.ndarray, cash: float, b_mc: float, sessions: int, conf: float,
                 mode: str) -> tuple[float, dict[str, Any]]:
        v0 = float(q @ sim.price)
        c_part = cash / sim.growth[min(sim.growth.size - 1, 1 + sim.settle)]
        if v0 <= 0 or b_mc <= c_part:
            return max(0.0, min(b_mc, c_part)), {}
        wv = q * sim.price
        mult = (sim.level[:, 1:sessions + 1] @ wv) / v0
        h0 = float(np.clip(1.0 - (b_mc - c_part) / v0, 0.0, 0.99))
        h_t, liq_f, vol_r = self._haircut_path(sim, q, h0, sessions, mode)
        level_t = c_part + v0 * mult * (1.0 - h_t)
        g = sim.growth[1:sessions + 1][None, :]
        per_t = level_t / g
        admissible = per_t.min(axis=1)
        cap = float(min(b_mc, np.quantile(admissible, 1 - conf)))
        info = {"h0": h0, "c_part": c_part, "mult": mult, "h_t": h_t, "liq": liq_f, "vol": vol_r,
                "per_t": per_t, "admissible": admissible}
        return cap, info

    def _first_passage_level(self, sim: _Sim, q: np.ndarray, cash: float, b_mc: float, sessions: int,
                             conf: float) -> float:
        cap, info = self._fp_from(sim, q, cash, b_mc, sessions, conf, self.opt.liquidity_state)
        if self.opt.trace and self._trace_target == (sessions, conf) and info:
            self._record_trace(sim, q, cash, b_mc, sessions, conf, cap, info)
            self._trace_target = None        # the capacity call only, not restoration
        return cap

    def intervention_profile(self, balance: float, horizons: tuple[int, ...] = (5, 21, 63)) -> dict[str, Any]:
        """For a given drawdown obligation: probability of reaching the margin-call level
        within each horizon (sessions), on the engine's scenario paths, with the obligation
        growing on the contract's path (``sim.growth``) and the margin-call level moving
        with prices, volatility and the liquidity state (this engine's mode)."""
        if self._ctx is None:
            return {}
        sim, q, cash, b_mc = self._ctx
        v0 = float(q @ sim.price)
        if v0 <= 0 or balance <= 0:
            return {}
        n = min(max(horizons), sim.horizon)
        c_part = cash / sim.growth[min(sim.growth.size - 1, 1 + sim.settle)]
        h0 = float(np.clip(1.0 - (b_mc - c_part) / v0, 0.0, 0.99))
        mult = (sim.level[:, 1:n + 1] @ (q * sim.price)) / v0
        h_t, _, _ = self._haircut_path(sim, q, h0, n, self.opt.liquidity_state)
        level_t = c_part + v0 * mult * (1.0 - h_t)
        g = sim.growth[1:n + 1]
        if self.lifetime_spec is not None:            # interventions happen while the loan performs
            perf = self.lifetime_spec.performing
            g = np.array([perf[min(t, perf.size - 1)] for t in range(1, n + 1)])
        breach = balance * g[None, :] > level_t
        first = np.where(breach.any(axis=1), breach.argmax(axis=1) + 1, n + 1)
        return {"p_margin_call_within": {str(h): float((first <= min(h, n)).mean()) for h in horizons},
                "horizon_limit_sessions": n, "margin_call_level_share": b_mc / v0}

    def lifetime(self, near_capacity: float, maintenance_ltv: float | None = None) -> dict[str, Any]:
        """Lifetime risk over the contractual term (``lifetime_spec``) on the long scenario set.

        Per path, at drawdown obligation B: the first session t <= term at which the
        performing obligation B x Gp(t) exceeds the margin-call level L(t) (prices,
        volatility and the persistent liquidity state move it, as in origination) is an
        intervention. The borrower cures within grace with probability ``cure``;
        otherwise recovery sells the lendable collateral from the end of grace (on a
        grid of start sessions no earlier than the actual start), within participation
        and costs, and settles; the obligation grows on the distress path from t. The
        shortfall is the loss. Expected lifetime loss EL(B) is non-decreasing in B, so the
        lifetime capacity, the largest B <= near_capacity with EL(B) <= budget, is found
        by bisection; with an intervention appetite (``max_p_intervention``) the capacity
        also keeps the probability of an intervention within the term at or below it.
        ``maintenance_ltv``: a fixed rule's own price-based call (obligation above that
        share of collateral value) replaces the engine's margin-call level.
        Returns capacity and the intervention and loss profile at B."""
        spec, lg = self.lifetime_spec, self._long
        if spec is None or lg is None or self._ctx is None:
            return {}
        sim, q, cash, b_mc = self._ctx
        v0 = float(q @ sim.price)
        if v0 <= 0:
            return {}
        grace = self._grace
        h_long = lg["horizon"]
        term = int(min(spec.term_sessions, h_long - grace - 2))
        if term < 1:
            return {}
        dist = np.ones(h_long + sim.settle + 3)
        k = min(dist.size, spec.distress.size)
        dist[:k] = spec.distress[:k]
        dist[k:] = spec.distress[-1]
        perf = np.ones(term + 1)
        kp = min(perf.size, spec.performing.size)
        perf[:kp] = spec.performing[:kp]
        perf[kp:] = spec.performing[-1]
        sim_l = replace(sim, level=lg["level"], sigma=lg["sigma"], volume=lg["volume"], horizon=h_long, growth=dist)
        c_part = cash
        h0 = float(np.clip(1.0 - (b_mc - cash / sim.growth[min(sim.growth.size - 1, 1 + sim.settle)]) / v0, 0.0, 0.99))
        mult = (lg["level"][:, 1:term + 1] @ (q * sim.price)) / v0
        h_t, _, _ = self._haircut_path(sim_l, q, h0, term, self.opt.liquidity_state, lg["liq"], lg["susp"])
        level_t = c_part + v0 * mult * (1.0 - h_t)                                   # (M, term)
        if maintenance_ltv is not None:
            level_t = maintenance_ltv * (c_part + v0 * mult)
        grid = list(range(1, term + 1, spec.grid_step))
        if grid[-1] != term:
            grid.append(term)
        g_arr = np.array(grid)
        proceeds = np.empty((len(grid), level_t.shape[0]))
        due_idx = np.empty((len(grid), level_t.shape[0]), dtype=int)
        for i, tau in enumerate(grid):
            start = min(h_long - 1, tau + grace)
            p, t_exec = self._proceeds(sim_l, q, start)
            proceeds[i] = p
            due_idx[i] = np.minimum(start + t_exec + sim.settle, dist.size - 1)

        def profile(balance: float) -> dict[str, Any]:
            breach = balance * perf[1:term + 1][None, :] > level_t
            hit = breach.any(axis=1)
            tau = np.where(hit, breach.argmax(axis=1) + 1, 0)
            gi = np.clip(np.searchsorted(g_arr, tau, side="left"), 0, len(grid) - 1)
            rows = np.arange(tau.size)
            due = balance * perf[np.clip(tau, 0, term)] * dist[due_idx[gi, rows]] / dist[np.clip(tau, 0, dist.size - 1)]
            loss = np.where(hit, np.maximum(0.0, due - cash - proceeds[gi, rows]), 0.0)
            if not np.all(np.isfinite(loss)):
                raise FloatingPointError("non-finite lifetime loss")
            el = (1.0 - spec.cure) * float(loss.mean()) / max(balance, 1e-12)
            first = np.where(hit, tau, term + 1)
            return {"expected_loss_share": el, "p_intervention_term": float(hit.mean()),
                    "p_loss": (1.0 - spec.cure) * float((loss > 0).mean()),
                    "p_intervention_within": {str(h): float((first <= h).mean()) for h in (21, 63, 126, 252)
                                              if h <= term},
                    "loss_given_loss_mean_share": (float(loss[loss > 0].mean()) / balance if (loss > 0).any() else 0.0)}

        def within(pr: dict[str, Any]) -> bool:
            return pr["expected_loss_share"] <= spec.el_budget and (
                spec.max_p_intervention is None or pr["p_intervention_term"] <= spec.max_p_intervention)

        # Exact search (app/rc2/v3/breakpoints.py): expected loss is not monotone in exposure,
        # because exposure moves the first intervention. Replaces the bisection that produced
        # loss-budget violations at the approved amount (Report 20 review, section 3).
        tau_idx = np.arange(1, term + 1)
        gi_all = np.clip(np.searchsorted(g_arr, tau_idx, side="left"), 0, len(grid) - 1)       # (term,)
        c_mat = (perf[tau_idx][None, :] * dist[due_idx[gi_all, :].T] / dist[np.clip(tau_idx, 0, dist.size - 1)][None, :])
        d_mat = cash + proceeds[gi_all, :].T                                                     # (M, term)
        model = FirstBreachModel(level_t / perf[1:term + 1][None, :], c_mat, d_mat, cure=spec.cure)

        def best_below(cap_b: float) -> float:
            """Largest feasible amount <= cap_b, re-verified with the reporting function
            (``profile``): an amount that fails verification is never returned; the search
            continues strictly below it."""
            if cap_b <= 0:
                return 0.0
            b = float(largest_feasible(model, cap_b, spec.el_budget, spec.max_p_intervention)["b"])
            for _ in range(60):
                if b <= 0:
                    return 0.0
                pr = profile(b)
                if pr["expected_loss_share"] <= spec.el_budget + 1e-15 and (
                        spec.max_p_intervention is None or pr["p_intervention_term"] <= spec.max_p_intervention + 1e-15):
                    return b
                verify_failures.append(b)
                b = float(largest_feasible(model, b * (1 - 1e-6), spec.el_budget, spec.max_p_intervention)["b"])
            return 0.0

        verify_failures: list[float] = []

        hi = max(0.0, near_capacity)
        at_hi = profile(hi) if hi > 0 else None
        cap = best_below(hi)
        return {"capacity": cap, "capacity_share": cap / v0, "binding": cap < hi - 1e-9,
                "term_sessions": term, "budget_expected_loss_share": spec.el_budget, "cure_probability": spec.cure,
                "max_p_intervention": spec.max_p_intervention,
                "intervention_rule": ("fixed maintenance LTV" if maintenance_ltv is not None
                                      else "engine margin-call level"),
                "at_near_capacity": at_hi, "at_capacity": profile(cap) if cap > 0 else None,
                "scenario_horizon_sessions": h_long, "start_grid_step": spec.grid_step,
                "profile": profile, "best_below": best_below, "search": "exact breakpoint scan, re-verified",
                "model": model, "verify_failures": verify_failures}

    def rule_call_profile(self, balance: float, maintenance_ltv: float,
                          horizons: tuple[int, ...] = (5, 21, 63)) -> dict[str, Any]:
        """Probability that a fixed rule's own maintenance call is triggered (obligation above
        ``maintenance_ltv`` x collateral value) within each horizon, on the same paths."""
        if self._ctx is None:
            return {}
        sim, q, _cash, _ = self._ctx
        v0 = float(q @ sim.price)
        if v0 <= 0 or balance <= 0:
            return {}
        n = min(max(horizons), sim.horizon)
        mult = (sim.level[:, 1:n + 1] @ (q * sim.price)) / v0
        breach = balance * sim.growth[1:n + 1][None, :] > maintenance_ltv * v0 * mult
        first = np.where(breach.any(axis=1), breach.argmax(axis=1) + 1, n + 1)
        return {str(h): float((first <= min(h, n)).mean()) for h in horizons}

    def _record_trace(self, sim: _Sim, q: np.ndarray, cash: float, b_mc: float, sessions: int, conf: float,
                      cap: float, info: dict[str, Any]) -> None:
        v0 = float(q @ sim.price)
        caps = {m: self._fp_from(sim, q, cash, b_mc, sessions, conf, m)[0] / v0 for m in LIQUIDITY_STATES}
        adm = info["admissible"]
        k = int(np.argsort(adm)[max(0, min(adm.size - 1, math.ceil((1 - conf) * adm.size) - 1))])
        w = q * sim.price / v0
        fill = (sim.volume[k, 1:sessions + 1] > 0)
        nf_any = ((sim.volume[:, 1:sessions + 1] * w).sum(axis=2) <= 1e-12).any(axis=1)
        floor_hit = ((sim.volume[:, 1:sessions + 1] * w).sum(axis=2) < 0.05).any(axis=1)
        ceil_hit = (info["h_t"] >= 0.99 - 1e-12).any(axis=1)
        t_bind = int(np.argmin(info["per_t"][k]))
        self.trace = FirstPassageTrace(
            sessions=sessions, confidence=conf, v0=v0, margin_call_level=b_mc / v0, h0=info["h0"],
            capacity={**caps, "used": cap / v0, "liquidity_state": self.opt.liquidity_state},  # type: ignore[dict-item]
            quantile_path={
                "path_index": k, "binding_session": t_bind + 1,
                "price_multiplier": [round(float(x), 5) for x in info["mult"][k]],
                "volatility_ratio": [round(float(x), 4) for x in info["vol"][k]],
                "liquidity_factor": [round(float(x), 4) for x in info["liq"][k]],
                "haircut": [round(float(x), 4) for x in info["h_t"][k]],
                "filled": [[bool(x) for x in row] for row in fill],
                "admissible_level_share": [round(float(x / v0), 5) for x in info["per_t"][k]],
                "persistent_liquidity": ([round(float(x), 4) for x in (self._liq[k, 1:sessions + 1] @ w)]
                                         if self._liq is not None else None),
            },
            shares={"paths_with_a_no_fill_session": float(nf_any.mean()),
                    "paths_below_volume_floor": float(floor_hit.mean()),
                    "paths_at_haircut_ceiling": float(ceil_hit.mean()),
                    "execution_sessions_median_mc": self._exec_t0})


# Contract-local obligation paths. RC1's ``evaluate`` calls the module-level
# ``obligation_growth``; it is wrapped once by a dispatcher that returns the active
# engine's contractual path when one is set in the *current context* (thread or task)
# and otherwise calls RC1's own projection unchanged. Concurrent evaluations, RC1's
# included, never see another request's contract.
_ACTIVE_GROWTH: contextvars.ContextVar[np.ndarray | None] = contextvars.ContextVar("rc2_growth", default=None)
_RC1_GROWTH = getattr(_eng.obligation_growth, "__wrapped_rc1__", _eng.obligation_growth)


def _dispatch_growth(loan: Any, interest_policy: Any, as_of: Any, max_sessions: int) -> np.ndarray:
    g = _ACTIVE_GROWTH.get()
    if g is None:
        return _RC1_GROWTH(loan, interest_policy, as_of, max_sessions)
    out = np.ones(max_sessions + 1)
    k = min(out.size, g.size)
    out[:k] = g[:k]
    if out.size > k:
        out[k:] = g[-1]
    return out


_dispatch_growth.__wrapped_rc1__ = _RC1_GROWTH       # type: ignore[attr-defined]
_eng.obligation_growth = _dispatch_growth            # type: ignore[assignment]


@contextmanager
def contractual_growth(growth: np.ndarray | None) -> Iterator[None]:
    """Context-local contractual path for evaluations inside the block (tests, tools)."""
    token = _ACTIVE_GROWTH.set(None if growth is None else np.asarray(growth, dtype=float))
    try:
        yield
    finally:
        _ACTIVE_GROWTH.reset(token)
