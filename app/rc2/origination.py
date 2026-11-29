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

import math
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy import stats

import app.candidate.engine as _eng
from app.candidate.engine import T4_SCALE, CandidateConfig, CandidateEngine, _Sim

LIQUIDITY_STATES = ("instantaneous", "persistent", "none")
_GROWTH_LOCK = threading.Lock()


@dataclass
class RC2Options:
    liquidity_state: str = "persistent"
    trace: bool = False
    # Optional contractual obligation path G[t] (see app.rc2.contract); None: RC1's.
    growth: np.ndarray | None = None

    def __post_init__(self) -> None:
        if self.liquidity_state not in LIQUIDITY_STATES:
            raise ValueError(f"liquidity_state must be one of {LIQUIDITY_STATES}")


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
        self._trace_target: tuple[int, float] | None = None

    # -------------------------------------------------- simulation (RC1, recorded)

    def _simulate(self, est: list[Any], limits: list[float | None], weights: np.ndarray,
                  horizon: int, rng: np.random.Generator, susp_sessions: np.ndarray | None = None,
                  recent_weight: float = 1.0) -> tuple[np.ndarray, np.ndarray, np.ndarray, bool, dict[str, Any]]:
        """RC1's simulation, draw for draw (same random-number sequence), additionally
        recording the persistent liquidity multiplier and the suspension state."""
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
        p_nf = np.array([cfg.no_fill_share_of_stale * e.stale_share for e in est])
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
        self._liq, self._susp = liq, susp_all
        return level, sigma, volume, joint, st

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
        self._trace_target = (min(headroom or cfg.headroom_sessions, sim.horizon), cfg.headroom_confidence)
        return super()._thresholds(sim, q, cash, grace, delay, headroom, delayed, addon, sim_restore, q_cov)

    def _haircut_path(self, sim: _Sim, q: np.ndarray, h0: float, sessions: int, mode: str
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
        elif mode == "persistent" and self._liq is not None and self._liq.shape[1] > sessions:
            t0 = self._exec_t0
            s_rem = float(self.cfg.suspension_mean_sessions)
            nu_p = self._liq[:, 1:sessions + 1]                       # (M, h, n)
            susp = self._susp[:, 1:sessions + 1] if self._susp is not None else np.zeros_like(nu_p, bool)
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
        breach = balance * sim.growth[1:n + 1][None, :] > level_t
        first = np.where(breach.any(axis=1), breach.argmax(axis=1) + 1, n + 1)
        return {"p_margin_call_within": {str(h): float((first <= min(h, n)).mean()) for h in horizons},
                "horizon_limit_sessions": n, "margin_call_level_share": b_mc / v0}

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


@contextmanager
def contractual_growth(growth: np.ndarray | None):
    """Use a contractual obligation path G[t] (app.rc2.contract) in place of RC1's
    projection for evaluations inside the block. RC1's code is not modified: the
    module-level projection is swapped under a lock and always restored."""
    if growth is None:
        yield
        return
    with _GROWTH_LOCK:
        orig = _eng.obligation_growth

        def g(_loan: Any, _ip: Any, _as_of: Any, max_sessions: int) -> np.ndarray:
            out = np.ones(max_sessions + 1)
            k = min(out.size, growth.size)
            out[:k] = growth[:k]
            if out.size > k:
                out[k:] = growth[-1]
            return out
        _eng.obligation_growth = g    # type: ignore[assignment]
        try:
            yield
        finally:
            _eng.obligation_growth = orig    # type: ignore[assignment]
