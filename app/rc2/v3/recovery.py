"""Recovery execution and state-conditional recoverable obligation (RC2 v0.3).

Execution: from a start session (per path), each instrument sells at most
participation x executable market volume per session; nothing sells on a zero-volume,
suspended or limit-locked session; a low positive volume sells partially. The net price
is P x level x (1 - extra_cost - k x sigma_t x sqrt(sold / volume)): stressed spread
beyond the bid, execution fee and square-root impact at the actual participation.
Proceeds settle ``settle`` sessions after the sale. A target value stops the sale once
cumulative net proceeds reach it (selective recovery); without a target the whole
remaining collateral is sold. Quantity unsold within the recovery horizon has no
recovery value (stated assumption; inventory A-12).

Recoverable obligation at a state: the alpha expected shortfall, over continuation
scenarios started from that state, of (cash + net proceeds) divided by the distress
obligation growth until settlement, as a share of current market value. This is the
direct calculation the review asked for; it replaces RC1's

    1 - H0 x sigma_t / sigma_0 x sqrt(1 / nu_t)

which multiplies an already-stressed haircut by further risk factors. ``RecoverySurface``
tabulates the direct calculation on a grid of portfolio states (volatility multiplier,
volume state, suspension, remaining-quantity share) and interpolates; ``validate``
measures the interpolation, and RC1's formula, against direct nested simulation at
actual simulated states.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from app.rc2.v3.scenarios import Instrument, Scenarios, simulate


@dataclass
class Execution:
    proceeds: np.ndarray        # (M,) net proceeds
    gross: np.ndarray           # (M,) value at the reference price before costs
    sold: np.ndarray            # (M, n) quantity sold
    last_sale: np.ndarray       # (M,) session of the last sale (start if nothing sold)
    complete: np.ndarray        # (M,) bool: target or full quantity reached


def execute(sc: Scenarios, ins: list[Instrument], qty: np.ndarray, start: np.ndarray, impact_k: float,
            target: np.ndarray | None = None, max_sessions: int = 120) -> Execution:
    m = sc.level.shape[0]
    n = len(ins)
    q = np.broadcast_to(np.asarray(qty, dtype=float), (m, n)).copy() if np.ndim(qty) == 1 else np.asarray(qty).copy()
    start = np.asarray(start, dtype=int)
    price = np.array([i.price for i in ins])
    extra = np.array([i.extra_cost for i in ins])
    part = np.array([i.participation for i in ins])
    tgt = np.full(m, np.inf) if target is None else np.asarray(target, dtype=float)
    got = np.zeros(m)
    gross = np.zeros(m)
    sold = np.zeros((m, n))
    last = start.copy()
    rem = q.copy()
    t_end = min(sc.horizon, int(start.max()) + max_sessions) if m else 0
    rows = np.arange(m)
    for t in range(int(start.min()) if m else 0, t_end + 1):
        active = (t >= start) & (t < start + max_sessions) & (got < tgt - 1e-12) & (rem.sum(axis=1) > 1e-12)
        if not active.any():
            if t > int(start.max()):
                break
            continue
        vol = sc.volume[:, t]
        cap = np.minimum(rem, part * vol)
        cap = np.where(active[:, None], cap, 0.0)
        frac = np.where(vol > 0, cap / np.maximum(vol, 1e-12), 0.0)
        px = price * sc.level[:, t]
        net = px * np.maximum(0.0, 1 - extra - impact_k * sc.sigma[:, t] * np.sqrt(frac))
        val = (cap * net).sum(axis=1)
        need = tgt - got
        scale = np.ones_like(val)
        over = val > need
        scale[over] = np.where(val[over] > 0, np.maximum(need[over], 0.0) / np.maximum(val[over], 1e-300), 0.0)
        cap = cap * scale[:, None]
        got += (cap * net).sum(axis=1)
        gross += (cap * px).sum(axis=1)
        sold += cap
        rem -= cap
        last = np.where(cap.sum(axis=1) > 0, t, last)
    done = (got >= tgt - 1e-9) | (rem.sum(axis=1) <= 1e-9)
    del rows
    return Execution(got, gross, sold, last, done)


def growth_factor(g: np.ndarray, sessions: np.ndarray) -> np.ndarray:
    return g[np.clip(sessions, 0, g.size - 1)]


@dataclass
class RecoverySurface:
    grid_s: np.ndarray
    grid_dx: np.ndarray
    grid_q: np.ndarray
    table: np.ndarray            # (2 susp, s, dx, q)
    grace: int
    alpha: float
    inner_paths: int
    seconds: float
    meta: dict[str, Any] = field(default_factory=dict)

    def __call__(self, s: np.ndarray, dx: np.ndarray, qshare: np.ndarray, susp: np.ndarray) -> np.ndarray:
        ls = np.log(np.clip(s, self.grid_s[0], self.grid_s[-1]))
        lg = np.log(self.grid_s)
        d = np.clip(dx, self.grid_dx[0], self.grid_dx[-1])
        qq = np.clip(qshare, self.grid_q[0], self.grid_q[-1])

        def interp3(tab: np.ndarray) -> np.ndarray:
            i = np.clip(np.searchsorted(lg, ls) - 1, 0, lg.size - 2)
            j = np.clip(np.searchsorted(self.grid_dx, d) - 1, 0, self.grid_dx.size - 2)
            k = np.clip(np.searchsorted(self.grid_q, qq) - 1, 0, self.grid_q.size - 2)
            a = (ls - lg[i]) / (lg[i + 1] - lg[i])
            b = (d - self.grid_dx[j]) / (self.grid_dx[j + 1] - self.grid_dx[j])
            c = (qq - self.grid_q[k]) / (self.grid_q[k + 1] - self.grid_q[k])
            out = 0.0
            for di, wa in ((0, 1 - a), (1, a)):
                for dj, wb in ((0, 1 - b), (1, b)):
                    for dk, wc in ((0, 1 - c), (1, c)):
                        out = out + wa * wb * wc * tab[i + di, j + dj, k + dk]
            return np.asarray(out)
        f = np.clip(susp, 0.0, 1.0)
        return (1 - f) * interp3(self.table[0]) + f * interp3(self.table[1])


def recoverable_direct(ins: list[Instrument], qty: np.ndarray, var_mult: np.ndarray, x0: np.ndarray,
                       susp0: np.ndarray, grace: int, settle: int, g_dist: np.ndarray, alpha: float, m_in: int,
                       horizon: int, impact_k: float, rng: np.random.Generator, lam: float,
                       process: dict[str, Any] | None = None, susp_remaining: np.ndarray | None = None,
                       carry0: np.ndarray | None = None, growth_from: int = 0) -> float:
    """Direct nested calculation at one state: share of current value recoverable at alpha ES.
    ``susp_remaining`` (default: the mean suspension length), ``carry0`` (outstanding limit
    carry) and ``growth_from`` (sessions of debt growth already elapsed) describe a mid-path
    state exactly, for validating the surface."""
    rem = np.where(susp0, np.array([max(1.0, i.susp_mean) for i in ins]), 0.0) if susp_remaining is None \
        else susp_remaining
    sc = simulate(ins, m_in, grace + horizon + 1, rng, var_mult=var_mult, x0=x0, susp0=susp0,
                  susp_remaining=rem, lam=lam, carry0=carry0, **(process or {}))
    ex = execute(sc, ins, qty, np.full(m_in, grace + 1), impact_k, None, horizon)
    v = float(qty @ np.array([i.price for i in ins]))
    g0 = g_dist[min(growth_from, g_dist.size - 1)]
    cover = ex.proceeds / (growth_factor(g_dist, growth_from + ex.last_sale + settle) / g0) / max(v, 1e-12)
    k = max(1, math.ceil((1 - alpha) * cover.size))
    return float(np.sort(cover)[:k].mean())


def build_surface(ins: list[Instrument], qty: np.ndarray, grace: int, settle: int, g_dist: np.ndarray, alpha: float,
                  impact_k: float, seed: int, lam: float, m_in: int = 256, horizon: int = 120,
                  process: dict[str, Any] | None = None) -> RecoverySurface:
    t0 = time.perf_counter()
    rng = np.random.default_rng(seed)
    gs = np.array([0.6, 0.85, 1.2, 1.7, 2.4, 3.4])
    sd_x = [float(np.std(i.vol.eta_pool)) / math.sqrt(max(1e-6, 1 - i.vol.rho ** 2)) for i in ins]
    gdx = np.array([-2.0, -1.0, -0.4, 0.2, 0.8])
    gq = np.array([0.25, 0.5, 1.0])
    tab = np.empty((2, gs.size, gdx.size, gq.size))
    mu = np.array([i.vol.mu for i in ins])
    for si, sus in enumerate((False, True)):
        for a, s in enumerate(gs):
            for b, dxs in enumerate(gdx):
                x0 = mu + dxs * np.array(sd_x)
                susp0 = np.full(len(ins), sus)
                for c, qs in enumerate(gq):
                    sub = np.random.default_rng(rng.integers(2**62))
                    tab[si, a, b, c] = recoverable_direct(ins, qty * qs, np.full(len(ins), s), x0, susp0, grace,
                                                          settle, g_dist, alpha, m_in, horizon, impact_k, sub, lam,
                                                          process)
    raw = tab.copy()
    # Shape constraints implied by the economics (Monte Carlo noise in a 99% ES can violate
    # them): recoverability never rises with volatility, never falls with more volume,
    # never falls for a smaller remaining quantity, and suspension never helps. Imposed by
    # isotonic regression along each axis (alternating projections), which, unlike running
    # maxima, is not biased upward by noise.
    for _ in range(4):
        tab = np.apply_along_axis(lambda y: -pav(-y), 1, tab)           # non-increasing in s
        tab = np.apply_along_axis(pav, 2, tab)                          # non-decreasing in dx
        tab = np.apply_along_axis(lambda y: -pav(-y), 3, tab)           # non-increasing in remaining share
        tab[1] = np.minimum(tab[1], tab[0])
    return RecoverySurface(gs, gdx, gq, tab, grace, alpha, m_in, time.perf_counter() - t0,
                           {"sd_x": sd_x, "horizon": horizon, "process": dict(process or {}),
                            "shape_adjustment_max": float(np.abs(tab - raw).max())})


def pav(y: np.ndarray) -> np.ndarray:
    """Least-squares non-decreasing fit (pool adjacent violators)."""
    vals: list[float] = []
    wts: list[int] = []
    for v in np.asarray(y, dtype=float):
        vals.append(float(v))
        wts.append(1)
        while len(vals) > 1 and vals[-2] > vals[-1]:
            w = wts[-2] + wts[-1]
            vals[-2] = (vals[-2] * wts[-2] + vals[-1] * wts[-1]) / w
            wts[-2] = w
            vals.pop()
            wts.pop()
    return np.repeat(vals, wts)


def rc1_approximation(h0: float, s: np.ndarray, nu: np.ndarray) -> np.ndarray:
    """RC1's state rescaling of the stressed haircut (for comparison only)."""
    return 1.0 - np.clip(h0 * s * np.sqrt(1.0 / np.maximum(nu, 0.05)), 0.0, 0.99)


def validate(surface: RecoverySurface, ins: list[Instrument], qty: np.ndarray, states: list[dict[str, Any]],
             settle: int, g_dist: np.ndarray, impact_k: float, h0: float, seed: int, lam: float,
             m_direct: int = 1000) -> dict[str, Any]:
    """Direct nested recovery at actual simulated states vs the surface and RC1's formula."""
    rng = np.random.default_rng(seed)
    rows = []
    t0 = time.perf_counter()
    for st in states:
        d = recoverable_direct(ins, qty * st["qshare"], st["var_mult"], st["x0"], st["susp0"], surface.grace, settle,
                               g_dist, surface.alpha, m_direct, surface.meta["horizon"], impact_k,
                               np.random.default_rng(rng.integers(2**62)), lam)
        su = float(surface(np.array([st["s"]]), np.array([st["dx"]]), np.array([st["qshare"]]),
                           np.array([st["susp_frac"]]))[0])
        rc = float(rc1_approximation(h0, np.array([st["s"]]), np.array([st["nu"]]))[0])
        rows.append({"direct": d, "surface": su, "rc1_formula": rc, "stressed": bool(st.get("stressed")),
                     **{k: st[k] for k in ("s", "dx", "qshare", "susp_frac", "nu")}})
    secs = time.perf_counter() - t0
    err_s = np.array([r["surface"] - r["direct"] for r in rows])
    err_r = np.array([r["rc1_formula"] - r["direct"] for r in rows])
    def errs(sel: list[dict[str, Any]], key: str) -> dict[str, float]:
        e = np.array([r[key] - r["direct"] for r in sel]) if sel else np.zeros(1)
        return {"mean": float(e.mean()), "mean_abs": float(np.abs(e).mean()), "max_abs": float(np.abs(e).max())}
    stressed = [r for r in rows if r["stressed"]]
    calm = [r for r in rows if not r["stressed"]]
    return {"states": len(rows), "direct_seconds_per_state": secs / max(1, len(rows)),
            "by_state": {"stressed": {"n": len(stressed), "surface": errs(stressed, "surface"),
                                      "rc1_formula": errs(stressed, "rc1_formula")},
                         "calm": {"n": len(calm), "surface": errs(calm, "surface"),
                                  "rc1_formula": errs(calm, "rc1_formula")}},
            "surface_build_seconds": surface.seconds,
            "surface_error": {"mean": float(err_s.mean()), "mean_abs": float(np.abs(err_s).mean()),
                              "max_abs": float(np.abs(err_s).max())},
            "rc1_formula_error": {"mean": float(err_r.mean()), "mean_abs": float(np.abs(err_r).mean()),
                                  "max_abs": float(np.abs(err_r).max())},
            "rows": rows}
