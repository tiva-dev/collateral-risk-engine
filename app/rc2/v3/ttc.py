"""Time-to-cash: CRI's LTV and margin-call method (adopted 6 Dec 2026).

The question: if the borrower stops responding at a margin call, how far could the collateral
fall before the lender has the cash, and what does selling cost? Inputs are the engine's own
estimates for the position (RC2 central volatility, volume model, execution costs, price
limits), read from a model built by ``engine.build``.

For each holding:

1. Sessions to sell: the holding at the allowed share of the typical (median) session's traded
   volume. Only what can be sold within the sale window (120 sessions) backs the loan.
2. Time at risk: the action delay (observation, call and cure) plus the average wait of a
   share in the sale.
3. Bad-case value: the holdings' own historical shocks, resampled on common historical dates so
   that the holdings move together as they did, scaled to the volatility expected over the
   time at risk (starting at today's level and reverting to the long-run level), each session
   capped at the daily price limit with a quarter of the excess carried to the next session.
4. Selling cost: spread and market impact at the participation rate.
5. Interest accrued until the cash arrives.

   recoverable(delay) = bad-case (1 - confidence) quantile over paths of
                        sum_j value_j x sellable_j x price move_j(time at risk_j) x (1 - cost_j)
                        / (1 + interest to the last sale) + cash
   call amount        = recoverable(action delay of a formal call)
   starting amount    = call amount x (1 - the first month's 1-in-10 portfolio fall), less a
                        month's interest, so that about one borrower in ten is called in the
                        first month.

The calculation is repeated on an independent resampling (another seed); the decision is
confirmed when the two agree within the stated tolerance.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

SALE_WINDOW = 120
REVERSION = 1.0 / 63.0
CARRY_FRACTION = 0.25
VERIFY_TOLERANCE = 0.01           # starting LTV, absolute (sampling noise at 50,000 paths: ~0.3 pp)
MIN_COMMON_DATES = 60
METHOD = "time_to_cash"


@dataclass(frozen=True)
class TTCPolicy:
    confidence: float = 0.99              # bad-case value at a margin call
    first_month_call_share: float = 0.10  # about one borrower in ten called in the first month
    month: int = 21
    paths: int = 50000
    seed: int = 7


DEFAULT = TTCPolicy()


@dataclass
class Holding:
    key: str
    value: float              # market value
    shares: float
    sigma_start: float        # daily
    sigma_anchor: float       # daily, long run
    residuals: np.ndarray     # standardised shocks
    dates: list[Any]
    per_session: float        # sellable shares per session
    sessions_to_sell: float
    sellable: float
    cost: float
    limit: float | None


@dataclass
class Prepared:
    holdings: list[Holding]
    cash: float
    rate: float
    settle: int
    tenor_sessions: int
    action_delay: int
    joint: str                # "common dates", "single holding" or "comonotonic (conservative)"
    common: np.ndarray | None  # (T, n) shocks on common dates
    spy: int = 252            # sessions per year (365 for crypto: every calendar day)
    tail_level: float | None = None   # simulated level used for a "1 in 100" bad case where the
                                      # market's calibration on real history requires it (else 0.01)
    sampling: str = "iid"     # "iid": shocks drawn independently, volatility on its forecast path;
                              # "block": runs of consecutive historical shocks; "feedback": volatility
                              # responds to each simulated move (EWMA, as the shocks were filtered),
                              # so a bad day raises the volatility of the next, as in real crashes


def _std(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    if x.size < 2:
        return np.zeros(1)
    return (x - x.mean()) / max(float(x.std()), 1e-9)


def prepare(m: Any, action_delay: int | None = None, sampling: str | None = None) -> Prepared:
    """The time-to-cash inputs for a model built by ``engine.build``."""
    c = m.contract
    rate = float(c.annual_rate)
    if action_delay is None:
        action_delay = int(c.margin_call_grace_sessions) + 1
    hs: list[Holding] = []
    for j, ins in enumerate(m.ins):
        est, vol = ins.est, ins.vol
        shares = float(m.qty[j])
        if shares <= 0:
            continue
        price = float(ins.price)
        per = float(ins.participation) * float(vol.median_volume) * max(0.0, 1.0 - float(vol.zero_share))
        n_sell = math.inf if per <= 0 else shares / per
        sellable = 1.0 if n_sell <= SALE_WINDOW else (SALE_WINDOW / n_sell if math.isfinite(n_sell) else 0.0)
        s0 = float(getattr(est, "sigma_start", None) or est.sigma_used)
        s1 = float(getattr(est, "sigma_anchor", None) or est.sigma_used)
        res = np.asarray(est.residuals, dtype=float)
        dts = list(est.dates)[-res.size:] if res.size else []
        sig_h = math.sqrt((s0 * s0 + s1 * s1) / 2)
        cost = float(ins.extra_cost) + float(m.impact_k) * sig_h * math.sqrt(min(1.0, float(ins.participation)))
        hs.append(Holding(str(ins.key), shares * price, shares, s0, s1, res, dts, per, n_sell, sellable,
                          min(cost, 0.99), ins.limit))
    common: np.ndarray | None = None
    if len(hs) <= 1:
        joint = "single holding"
    else:
        sets = [dict(zip(h.dates, h.residuals, strict=False)) for h in hs]
        cd = sorted(set.intersection(*[set(s) for s in sets]))
        if len(cd) >= MIN_COMMON_DATES:
            common = np.column_stack([_std(np.array([s[d] for d in cd])) for s in sets])
            joint = f"common dates ({len(cd)} sessions)"
        else:
            joint = "comonotonic (conservative: fewer than 60 common dates)"
    spy = market_sessions_per_year(m)
    tenor = max(1, round(int(c.tenor_days) * spy / 365))
    mk = _market_code(m)
    cal = TAIL_CALIBRATION.get(mk or "", {})
    return Prepared(hs, float(m.cash), rate, int(m.settle), tenor, int(action_delay), joint, common, spy,
                    cal.get("level") if sampling is None else None, sampling or cal.get("sampling", "iid"))


# Bad-case calibration on real history (7 Dec 2026; research ttccal, runs 47719543348 and
# 47720797511). For each past date the simulated fall over 1, 5 and 10 sessions was set against
# what followed. Crypto's simulated 1-in-100 was exceeded 2.0-2.8% of the time; with volatility
# feedback and the simulated 0.3% level, the level fitted on 2018-2023 gave 0.9% exceedance on
# 2024-2026 (out of sample).
# US and NGX (founder approved 13 Dec 2026, the effect on limits being slight): the same pre-2024
# split was tried first and failed for US (1.5% later exceedance) and was impossible for NGX (no
# dates before 2024), so each takes the most cautious calendar year's level (the level at which
# that year's real exceedance was 1%; every year is then at or below about 1.1%): US 0.55%
# (2025), NGX 0.52% (2025). Effect on the production engine (validation run 49088099986): US
# starting LTV -1.0 pp median (-3.0 pp at most), NGX -1.4 pp (-4.1 pp at most).
TAIL_CALIBRATION: dict[str, dict[str, Any]] = {
    "CRYPTO": {"sampling": "feedback", "level": 0.003,
               "basis": "fitted on 2018-2023, 0.9% real exceedance on 2024-2026 at 5 sessions"},
    "US": {"sampling": "feedback", "level": 0.0055,
           "basis": "most cautious calendar year 2021-2026 (2025); real exceedance at most 1.1% in any year at 5 sessions"},
    "NGX": {"sampling": "feedback", "level": 0.0052,
            "basis": "most cautious calendar year 2025-2026 (2025); 0.9% in 2026, 1.9% in 2025 (108 dates) at 5 sessions"},
}


def _market_code(m: Any) -> str | None:
    """The market whose bad-case calibration applies. Multi-market collateral containing crypto
    takes crypto's (conservative for the exchange part; MULTI_MARKET_PROTOCOL.md)."""
    from app.markets.rc2_profiles import profile_for_exchange
    if getattr(m, "grid_market", None):
        codes = {getattr(profile_for_exchange(str(i.key).split(":")[0]), "code", None) for i in getattr(m, "ins", [])}
        return "CRYPTO" if "CRYPTO" in codes else str(m.grid_market)
    for ins in getattr(m, "ins", []):
        prof = profile_for_exchange(str(ins.key).split(":")[0])
        if prof is not None:
            return prof.code
    return None


def _level(p: Prepared, q: float) -> float:
    """The simulated level for a stated probability: the calibrated level for a 1-in-100."""
    return p.tail_level if (p.tail_level and abs(q - 0.01) < 1e-12) else q


def market_sessions_per_year(m: Any) -> int:
    """Sessions per year of the model's market (365 for crypto, 252 for exchanges)."""
    from app.markets.rc2_profiles import profile_for_exchange, sessions_per_year
    if getattr(m, "grid_market", None):
        return sessions_per_year(str(m.grid_market))
    for ins in getattr(m, "ins", []):
        prof = profile_for_exchange(str(ins.key).split(":")[0])
        if prof is not None:
            return sessions_per_year(prof.code)
    return 252


def _vol_path(h: Holding, n: int) -> np.ndarray:
    t = np.arange(1, n + 1)
    var = h.sigma_anchor ** 2 + (h.sigma_start ** 2 - h.sigma_anchor ** 2) * (1 - REVERSION) ** t
    return np.sqrt(np.maximum(var, 1e-16))


def _idx(size: int, m: int, n: int, rng: np.random.Generator, sampling: str) -> np.ndarray:
    if sampling == "block":
        # Consecutive historical sessions (wrapping at the end), one run per path.
        return (rng.integers(0, size, size=m)[:, None] + np.arange(n)[None, :]) % size
    return rng.integers(0, size, size=(m, n))


def _shocks(p: Prepared, m: int, n: int, rng: np.random.Generator) -> np.ndarray:
    k = len(p.holdings)
    if p.common is not None:
        return p.common[_idx(p.common.shape[0], m, n, rng, p.sampling)]
    if k == 1:
        r = _std(p.holdings[0].residuals)
        return r[_idx(r.size, m, n, rng, p.sampling)][:, :, None]
    u = rng.random((m, n))
    return np.stack([np.quantile(_std(h.residuals), u) for h in p.holdings], axis=2)


EWMA_LAMBDA = 0.94   # as the residuals were standardised (estimation's EWMA)


def _feedback_returns(z: np.ndarray, h: Holding) -> np.ndarray:
    """Returns whose volatility responds to each move: s2' = lambda s2 + (1 - lambda) r^2, then
    reverting towards the long-run level at the same rate as the forecast path."""
    m, n = z.shape
    s2 = np.full(m, h.sigma_start ** 2)
    a2 = h.sigma_anchor ** 2
    r = np.empty_like(z)
    for t in range(n):
        r[:, t] = z[:, t] * np.sqrt(s2)
        s2 = EWMA_LAMBDA * s2 + (1 - EWMA_LAMBDA) * r[:, t] ** 2
        s2 = a2 + (s2 - a2) * (1 - REVERSION)
    return r


def _paths(p: Prepared, m: int, n: int, rng: np.random.Generator) -> np.ndarray:
    """Cumulative log price moves (m, n sessions, holdings)."""
    z = _shocks(p, m, n, rng)
    out = np.empty_like(z)
    for j, h in enumerate(p.holdings):
        r = (_feedback_returns(z[:, :, j], h) if p.sampling == "feedback"
             else z[:, :, j] * _vol_path(h, n)[None, :])
        if h.limit:
            lo, hi = math.log(1 - h.limit), math.log(1 + h.limit)
            carry = np.zeros(m)
            for t in range(n):
                x = r[:, t] + carry
                cl = np.clip(x, lo, hi)
                carry = CARRY_FRACTION * (x - cl)
                r[:, t] = cl
        out[:, :, j] = np.cumsum(r, axis=1)
    return out


def _risk_horizon(h: Holding, delay: int) -> int:
    return max(1, math.ceil(delay + (min(h.sessions_to_sell, SALE_WINDOW) + 1) / 2))


def recoverable(p: Prepared, delays: list[int], pol: TTCPolicy = DEFAULT, seed: int | None = None,
                cum: np.ndarray | None = None) -> dict[int, dict[str, float]]:
    """Bad-case recoverable obligation (currency) when recovery starts after each delay."""
    if not p.holdings:
        return {d: {"recoverable": p.cash, "bad_case_fall": 0.0, "interest": 0.0} for d in delays}
    hmax = max(_risk_horizon(h, max(delays)) for h in p.holdings)
    if cum is None or cum.shape[1] < hmax:
        cum = _paths(p, pol.paths, hmax, np.random.default_rng(pol.seed if seed is None else seed))
    v0 = sum(h.value for h in p.holdings)
    sell_max = max(min(h.sessions_to_sell, SALE_WINDOW) for h in p.holdings)
    out: dict[int, dict[str, float]] = {}
    for d in delays:
        val = np.zeros(cum.shape[0])
        for j, h in enumerate(p.holdings):
            hj = _risk_horizon(h, d)
            val += h.value * h.sellable * np.exp(cum[:, hj - 1, j]) * (1 - h.cost)
        q = float(np.quantile(val, _level(p, 1 - pol.confidence)))
        interest = p.rate * (d + math.ceil(sell_max) + p.settle) / p.spy
        out[d] = {"recoverable": q / (1 + interest) + p.cash, "bad_case_fall": 1 - q / max(
            sum(h.value * h.sellable * (1 - h.cost) for h in p.holdings), 1e-12), "interest": interest,
                  "bad_case_value_share": q / max(v0, 1e-12)}
    return out


def decide(p: Prepared, pol: TTCPolicy = DEFAULT, seed: int | None = None) -> dict[str, Any]:
    s = pol.seed if seed is None else seed
    rng = np.random.default_rng(s)
    v0 = sum(h.value for h in p.holdings) + p.cash
    if v0 <= 0:
        return {"starting_amount": 0.0, "call_amount": 0.0, "value": 0.0}
    rec = recoverable(p, [p.action_delay], pol, seed=s)[p.action_delay]
    call = rec["recoverable"]
    mo = min(round(pol.month * p.spy / 252), p.tenor_sessions)   # a calendar month of sessions
    if p.holdings:
        cm = _paths(p, pol.paths, mo, rng)
        port = np.asarray(sum(h.value * np.exp(cm[:, :, j]) for j, h in enumerate(p.holdings)) + p.cash)
        g = 1.0 - float(np.quantile(port.min(axis=1), pol.first_month_call_share)) / v0
    else:
        g = 0.0
    start = max(0.0, call * (1 - g) / (1 + p.rate * mo / p.spy))
    p_call = 0.0
    if p.holdings and call > 0:
        tn = min(p.tenor_sessions, p.spy)
        ct = _paths(p, 4000, tn, rng)
        port = np.asarray(sum(h.value * np.exp(ct[:, :, j]) for j, h in enumerate(p.holdings)) + p.cash)
        debt = start * (1 + p.rate * np.arange(1, tn + 1) / p.spy)
        p_call = float((debt[None, :] > (call / v0) * port).any(axis=1).mean())
    return {"value": v0, "starting_amount": start, "starting_ltv": start / v0, "call_amount": call,
            "call_ltv": call / v0, "first_month_cushion_fall": g, "p_call_during_term": p_call,
            "bad_case_fall": rec["bad_case_fall"], "interest_to_cash": rec["interest"],
            "action_delay_sessions": p.action_delay}


def bad_week_fall(p: Prepared, sessions: int = 5, quantile: float = 0.10, pol: TTCPolicy = DEFAULT,
                  seed: int | None = None) -> float:
    """The portfolio's plausible bad-week fall: its lowest value over the next ``sessions``
    sessions at the given quantile (1 in 10 by default), as a share of today's value."""
    if not p.holdings:
        return 0.0
    v0 = sum(h.value for h in p.holdings) + p.cash
    cm = _paths(p, pol.paths, sessions, np.random.default_rng((pol.seed if seed is None else seed) + 55))
    port = np.asarray(sum(h.value * np.exp(cm[:, :, j]) for j, h in enumerate(p.holdings)) + p.cash)
    return max(0.0, 1.0 - float(np.quantile(port.min(axis=1), _level(p, quantile))) / max(v0, 1e-12))


def advance_warning(p: Prepared, debt: float, call_threshold: float, stage: int, sessions: int = 5,
                    quantile: float = 0.01, pol: TTCPolicy = DEFAULT) -> dict[str, Any]:
    """'Margin call possible within ``sessions`` trading days': a notice, not a call. Active when
    a bad week (by default the 1-in-100 fall over the horizon, the method's own confidence)
    would take the obligation, with its interest, past the formal-call threshold. Only before a
    call (stages 0-2). A notice that is not followed by a call costs the borrower nothing, so
    the bad week is taken at the method's confidence rather than a typical bad week (staging,
    6 Dec: with a 1-in-10 week the notice came only 2 sessions ahead of a 4%-a-session fall)."""
    g = bad_week_fall(p, sessions, quantile, pol)
    owed = float(debt) * (1 + p.rate * sessions / p.spy)
    projected = float(call_threshold) * (1 - g)
    active = stage < 3 and owed > projected
    return {"active": bool(active), "horizon_sessions": sessions, "bad_week_quantile": quantile,
            "bad_week_fall": g, "obligation_with_interest": owed, "call_threshold_now": float(call_threshold),
            "call_threshold_after_bad_week": projected,
            "reading": (f"a margin call is possible within {sessions} trading days: a bad week "
                        f"(a {g:.1%} fall) would take the obligation past the margin-call level; this is a notice, "
                        "not a call" if active else
                        f"no margin call expected within {sessions} trading days even after a bad week "
                        f"(a {g:.1%} fall)")}


def notice_clear_level(p: Prepared, call_threshold: float, sessions: int = 5, quantile: float = 0.01,
                       pol: TTCPolicy = DEFAULT) -> float:
    """The obligation at which the advance notice clears: a bad week (the 1-in-100 fall over
    ``sessions``) would still leave the obligation, with its interest, within the formal-call
    threshold. Recovery restores a loan to this level (6 Dec, approved)."""
    g = bad_week_fall(p, sessions, quantile, pol)
    return float(call_threshold) * (1 - g) / (1 + p.rate * sessions / p.spy)


def call_outlook(p: Prepared, debt: float, call_ltv: float, sessions: int | None = None, paths: int = 8000,
                 seed: int = 101, ltv_grid: list[float] | None = None) -> dict[str, Any]:
    """The chance of a margin call during the rest of the loan for an obligation ``debt``, and
    when it is likely: the collateral's resampled paths (same model as the decision), the debt
    growing with interest, a call on the first session the debt exceeds ``call_ltv`` of the
    collateral's value. Optionally the same chance for other starting LTVs (``ltv_grid``)."""
    v0 = sum(h.value for h in p.holdings) + p.cash
    n = max(1, min(int(sessions or p.tenor_sessions), p.spy))
    out: dict[str, Any] = {"sessions": n, "debt": float(debt), "ltv_now": float(debt) / max(v0, 1e-12),
                           "call_ltv": float(call_ltv)}
    if not p.holdings or v0 <= 0:
        return {**out, "p_call_during_term": 0.0}
    cm = _paths(p, paths, n, np.random.default_rng(seed))
    port = np.asarray(sum(h.value * np.exp(cm[:, :, j]) for j, h in enumerate(p.holdings)) + p.cash)
    grow = 1 + p.rate * np.arange(1, n + 1) / p.spy

    def first_call(d: float) -> np.ndarray:
        hit = (d * grow)[None, :] > call_ltv * port
        any_ = hit.any(axis=1)
        return np.where(any_, hit.argmax(axis=1) + 1, 0)

    fc = first_call(float(debt))
    called = fc > 0
    # The fall in the collateral's value from today that would trigger a margin call now.
    out["fall_to_call"] = max(0.0, 1.0 - (float(debt) - p.cash) / max(call_ltv * v0 - p.cash, 1e-12)) \
        if call_ltv > 0 else 0.0
    out["p_call_during_term"] = float(called.mean())
    out["p_call_within"] = {str(k): float((called & (fc <= k)).mean()) for k in (5, 21, 63) if k <= n}
    if called.any():
        t = fc[called]
        out["when_called"] = {"earliest_likely_sessions": int(np.quantile(t, 0.10)),
                              "median_sessions": int(np.median(t)),
                              "reading": "among the paths where a call happens: 1 in 10 come by the first figure, "
                                         "half by the second"}
    if ltv_grid:
        out["by_starting_ltv"] = [{"ltv": float(x), "p_call_during_term": float((first_call(x * v0) > 0).mean())}
                                  for x in ltv_grid if 0 < x]
    out["plain"] = plain_outlook(out)
    return out


def plain_outlook(o: dict[str, Any]) -> list[str]:
    """The outlook in plain sentences (no quantiles)."""
    days = int(o.get("sessions") or 0)
    first = (f"At an LTV of {o['ltv_now']:.0%}, a margin call happens if the collateral falls "
             f"{o.get('fall_to_call', 0.0):.0%} from today's value.")
    lines = [first]
    w = o.get("p_call_within") or {}
    parts = [f"{w[k]:.0%} within {lbl}" for k, lbl in (("5", "a week"), ("21", "a month"), ("63", "three months"))
             if k in w]
    whole = f"{o['p_call_during_term']:.0%} over the {days} trading days of the loan"
    lines.append("Chance of a margin call: " + ", ".join([*parts, whole]) + ".")
    wc = o.get("when_called")
    if wc:
        lines.append(f"If a margin call comes, it is most likely around trading day {wc['median_sessions']}; it could come "
                     f"as early as day {wc['earliest_likely_sessions']}.")
    return lines


def assess(m: Any, pol: TTCPolicy = DEFAULT, action_delay: int | None = None) -> dict[str, Any]:
    """The time-to-cash decision for a model, with its components and an independent re-run."""
    p = prepare(m, action_delay)
    a = decide(p, pol)
    b = decide(p, pol, seed=pol.seed + 1000)
    diff = abs(a.get("starting_ltv", 0.0) - b.get("starting_ltv", 0.0))
    # The decision is the average of the two independent resamplings (halving the sampling
    # noise); each run is reported.
    runs = (a, b)
    a = {**a, **{k: (a[k] + b[k]) / 2 for k in ("starting_amount", "starting_ltv", "call_amount", "call_ltv",
                                                 "first_month_cushion_fall", "p_call_during_term", "bad_case_fall")
                 if k in a and k in b}}
    held = [{"holding": h.key, "market_value": h.value, "sessions_to_sell": (None if not math.isfinite(h.sessions_to_sell)
                                                                              else h.sessions_to_sell),
             "sellable_share": h.sellable, "time_at_risk_sessions": _risk_horizon(h, p.action_delay),
             "selling_cost": h.cost, "daily_volatility_now": h.sigma_start, "daily_volatility_long_run": h.sigma_anchor,
             "annual_volatility_now": h.sigma_start * math.sqrt(p.spy),
             "annual_volatility_long_run": h.sigma_anchor * math.sqrt(p.spy)} for h in p.holdings]
    return {**a, "method": METHOD, "confidence": pol.confidence, "first_month_call_share": pol.first_month_call_share,
            "joint_movement": p.joint, "cash": p.cash, "holdings": held,
            "bad_case_basis": ({"simulation": p.sampling, "simulated_level_for_1_in_100": p.tail_level,
                                "reason": "calibrated on real history so that a 1-in-100 fall happens about 1% "
                                          "of the time"} if p.tail_level else
                               {"simulation": p.sampling, "simulated_level_for_1_in_100": 0.01}),
            "independent_rerun": {"runs_starting_ltv": [r.get("starting_ltv") for r in runs], "difference": diff,
                                  "tolerance": VERIFY_TOLERANCE, "confirmed": diff <= VERIFY_TOLERANCE}}


def explain(t: dict[str, Any], currency: str = "") -> list[str]:
    """The five numbers behind a decision, in plain words."""
    cur = f"{currency} " if currency else ""
    head = (f"Starting LTV {t['starting_ltv']:.1%} ({cur}{t['starting_amount']:,.0f}); margin call at "
            f"{t['call_ltv']:.1%} ({cur}{t['call_amount']:,.0f}).")
    out = [head]
    for h in t["holdings"]:
        sell = h["sessions_to_sell"]
        sell_txt = "cannot be sold (no traded volume)" if sell is None else (
            "under 1 session" if sell < 1 else f"{sell:,.0f} sessions")
        part = (f"; only {h['sellable_share']:.0%} can be sold within {SALE_WINDOW} sessions"
                if h["sellable_share"] < 1 else "")
        out.append(f"{h['holding']}: sells in {sell_txt} at the allowed share of a typical session's volume{part}; "
                   f"at risk for {h['time_at_risk_sessions']} sessions; selling cost {h['selling_cost']:.2%}; "
                   f"volatility {h['annual_volatility_now']:.0%} a year now, {h['annual_volatility_long_run']:.0%} "
                   "long run.")
    out.append(f"Bad-case fall before the cash arrives ({t['confidence']:.0%} confidence): "
               f"{t['bad_case_fall']:.1%}; interest until then {t['interest_to_cash']:.2%}.")
    out.append(f"Room before a first-month margin call (about {t['first_month_call_share']:.0%} of borrowers): "
               f"a {t['first_month_cushion_fall']:.1%} fall; chance of a margin call during the term "
               f"{t['p_call_during_term']:.0%}.")
    return out
