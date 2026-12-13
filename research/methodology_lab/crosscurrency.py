"""Cross-currency collateral, step 2a (protocol: docs/research/CROSS_CURRENCY_PROTOCOL.md).

Naira loans secured by US equities, crypto, or both, on examined data before the RC1 locked
period, with the CBN's official USD/NGN rates (NFEM where published, else the central rate):

* ``fxcal``: the simulated 1-in-100 fall over 5 sessions in naira against the realised lowest
  point in naira;
* ``fxreplay``: each naira loan decided and monitored daily in naira; sales convert at that day's
  rate (the decision's selling cost already carries the 1% conversion cost); the borrower never
  tops up; with each loan, the same collateral decided as a dollar loan (the currency-effect test).
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

import numpy as np

from research.methodology_lab.multimarket import _closes, _volumes

MARKETS = ("US@NGN", "CRYPTO@NGN", "US+CRYPTO@NGN")
SIZE_NGN = 400e6
TENOR_DAYS = 30
RATE = 0.25
GRACE = 1
PARTICIPATION = 0.10
H = 5
APPRECIATION = (date(2024, 2, 15), date(2024, 3, 31))


def fetch_fx() -> dict[str, float]:
    """USD/NGN by ISO date: the CBN central rate, overridden by the NFEM rate where published."""
    from app.historical_data import fx_sources as F
    usd = {r["rate_date"]: r["rate"] for r in F.cbn_central() if r["base"] == "USD"}
    usd.update({r["rate_date"]: r["rate"] for r in F.cbn_nfem()})
    return dict(sorted(usd.items()))


def _fx_at(fx: dict[str, float]) -> Any:
    import bisect
    ks = sorted(fx)

    def at(d: date) -> float:
        k = bisect.bisect_right(ks, d.isoformat()) - 1
        if k < 0:
            raise ValueError(f"no rate before {d}")
        return fx[ks[k]]
    return at


def legs(market: str, k: int, us: list[str], cr: list[str]) -> list[dict[str, Any]]:
    if market == "US@NGN":
        return [{"symbol": us[k % len(us)], "market": "US", "w": 1.0}]
    if market == "CRYPTO@NGN":
        return [{"symbol": cr[k % len(cr)], "market": "CRYPTO", "w": 1.0}]
    return [{"symbol": us[(k + 2) % len(us)], "market": "US", "w": 0.5},
            {"symbol": cr[(k + 7) % len(cr)], "market": "CRYPTO", "w": 0.5}]


def _sessions(market: str, a: date, b: date) -> list[date]:
    from app.lab.data import grid_of, grid_sessions
    g = grid_of(market)
    return grid_sessions(g, a, b) if g else [a + timedelta(days=i) for i in range((b - a).days + 1)]


def fxcal(dates: list[date], us: list[str], cr: list[str], k0: int, fx: dict[str, float]) -> list[dict[str, Any]]:
    from app.lab.data import build_position
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as E
    from app.rc2.v3 import ttc as T
    at = _fx_at(fx)
    rows = []
    for i, d in enumerate(dates):
        for market in MARKETS:
            lg = legs(market, k0 + i, us, cr)
            try:
                pos = build_position(market, [{"symbol": x["symbol"], "market": x["market"],
                                               "market_value": SIZE_NGN * x["w"]} for x in lg], d, fx_history=fx)
                if pos.decision_date != d:
                    continue
                m = E.build(pos, ContractTerms(annual_rate=RATE), LenderPolicy(), paths=200, build_surfaces=False)
                prep = T.prepare(m)
                cum = T._paths(prep, 20000, H, np.random.default_rng(11))
                vals = np.array([h.quantity * pos.prices[h.asset_id] for h in pos.holdings])
                w = vals / vals.sum()
                low = np.minimum.accumulate(np.log(np.exp(cum) @ w), axis=1)[:, H - 1]
                q = float(np.quantile(low, T._level(prep, 0.01)))
                fut = [x for x in _sessions(market, d + timedelta(days=1), d + timedelta(days=14))][:H]
                if len(fut) < H:
                    continue
                path = []
                for t in fut:
                    v = 0.0
                    for x, wj in zip(lg, w, strict=True):
                        c = _closes(x["market"], x["symbol"])
                        p_t = c.get(t) or c[max(z for z in c if z <= t)]
                        p_0 = c.get(d) or c[max(z for z in c if z <= d)]
                        v += wj * p_t / p_0
                    path.append(math.log(v * at(t) / at(d)))
                rows.append({"date": d.isoformat(), "market": market, "legs": [x["symbol"] for x in lg],
                             "sim_low_q": q, "real_low": min(path), "exceeded": min(path) < q,
                             "fx_move": at(fut[-1]) / at(d) - 1})
            except Exception as exc:  # noqa: BLE001 - recorded
                rows.append({"date": d.isoformat(), "market": market, "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    return rows


def _decide(lab: Any, market: str, positions: list[dict[str, Any]], d: date, fx: dict[str, float] | None,
            rate: float) -> dict[str, Any]:
    req = {"market": market, "positions": positions, "as_of": d.isoformat(), "n_paths": 200,
           "contract": {"tenor_days": TENOR_DAYS, "margin_call_grace_sessions": GRACE, "annual_rate": rate},
           "policy": {"listed_equity_ltv": 0.95, "etf_ltv": 0.95, "crypto_ltv": 0.95}}
    if fx is not None:
        req["fx_history"] = fx
    return lab.ttc_decision(req)


def replay(lab: Any, market: str, lg: list[dict[str, Any]], d0: date, fx: dict[str, float]) -> dict[str, Any]:
    at = _fx_at(fx)
    mk = {x["symbol"]: x["market"] for x in lg}
    closes = {s: _closes(m, s) for s, m in mk.items()}
    vols = {s: _volumes(m, s) for s, m in mk.items()}

    def px_usd(s: str, t: date) -> float:
        c = closes[s]
        return c.get(t) or c[max(z for z in c if z <= t)]
    qty = {x["symbol"]: SIZE_NGN * x["w"] / (px_usd(x["symbol"], d0) * at(d0)) for x in lg}
    pos = [{"symbol": s, "market": mk[s], "quantity": q} for s, q in qty.items()]
    dec = _decide(lab, market, pos, d0, fx, RATE)
    if "approved_amount" not in dec:
        return {"date": d0.isoformat(), "market": market, "error": str(dec.get("status") or "unsupported")[:160]}
    usd = _decide(lab, market.split("@")[0], pos, d0, None, 0.10)
    debt = debt0 = float(dec["approved_amount"])
    tt = dec["time_to_cash"]
    cost = {}
    for h in tt.get("holdings") or []:
        p_ = str(h.get("holding", "")).split(":")
        if len(p_) > 1:
            cost[p_[1].upper()] = float(h.get("selling_cost") or 0.012)
    out: dict[str, Any] = {"date": d0.isoformat(), "market": market, "legs": list(mk), "ltv0": debt / SIZE_NGN,
                           "usd_loan_ltv0": (usd["approved_amount"] / (SIZE_NGN / at(d0))
                                             if "approved_amount" in usd else None),
                           "fx0": at(d0), "events": []}
    sessions = set(_sessions(market, d0, d0 + timedelta(days=TENOR_DAYS + 7)))
    open_call, age, selling_to = False, 0, None
    days = [d0 + timedelta(days=i) for i in range(1, TENOR_DAYS + 1)]
    for k, t in enumerate(days):
        debt *= 1 + RATE / 365
        if debt <= 0 or sum(qty.values()) <= 1e-12:
            break
        is_session = t in sessions
        price = {s: px_usd(s, t) * at(t) for s in mk}
        value = sum(qty[s] * price[s] for s in mk)
        if selling_to is None:
            req: dict[str, Any] = {"market": market, "as_of": t.isoformat(), "debt": debt, "fx_history": fx,
                                   "positions": [{"symbol": s, "market": mk[s], "quantity": q} for s, q in qty.items()
                                                 if q > 1e-12],
                                   "contract": {"tenor_days": TENOR_DAYS, "margin_call_grace_sessions": GRACE,
                                                "annual_rate": RATE},
                                   "policy": {"listed_equity_ltv": 0.95, "etf_ltv": 0.95, "crypto_ltv": 0.95},
                                   "remaining_days": max(1, TENOR_DAYS - k - 1), "open_call": open_call,
                                   "call_age_sessions": age, "conditional": False, "recovery_target": "notice",
                                   "n_paths": 200}
            if not is_session:
                req["quotes"] = {s: {"bid": px_usd(s, t) * 0.999, "ask": px_usd(s, t) * 1.001,
                                     "quoted_at": f"{t.isoformat()}T23:59:00+00:00", "source": "replay daily close"}
                                 for s in mk if mk[s] == "CRYPTO"}
            mon = lab.v3_monitor(req)
            st = int(mon.get("stage", 0))
            if st == 4 or (open_call and age >= GRACE and st >= 3):
                selling_to = float(mon["restoration_level"]) / max(1e-12, value)
                out["events"].append({"on": t.isoformat(), "event": "sale ordered", "ltv": debt / value})
            elif st >= 3 and not open_call:
                open_call, age = True, 0
                out["events"].append({"on": t.isoformat(), "event": "margin call", "ltv": debt / value})
            elif open_call and st < 3:
                open_call, age = False, 0
            if open_call and is_session:
                age += 1
        if selling_to is not None:
            need = max(0.0, (debt - selling_to * value) / (1 - selling_to - 0.012))
            can = [s for s in mk if (is_session or mk[s] == "CRYPTO") and qty[s] > 1e-12]
            tot = sum(qty[s] * price[s] for s in can)
            for s in can:
                share = qty[s] * price[s] / tot if tot > 0 else 0.0
                q = min(qty[s], need * share / price[s], PARTICIPATION * vols[s].get(t, 0.0))
                debt -= q * price[s] * (1 - cost.get(s, 0.012))
                qty[s] -= q
            value = sum(qty[s] * price[s] for s in mk)
            if debt <= selling_to * value + 1e-6 or debt <= 0:
                selling_to, open_call, age = None, False, 0
                out["events"].append({"on": t.isoformat(), "event": "restored"})
    last = days[-1]
    left = sum(qty[s] * px_usd(s, last) * at(last) * 0.988 for s in mk)
    out.update({"loss": max(0.0, debt - left) / debt0 if sum(qty.values()) <= 1e-9 else 0.0,
                "fx_move": at(last) / at(d0) - 1,
                "in_appreciation": d0 <= APPRECIATION[1] and last >= APPRECIATION[0]})
    return out


def fxreplay(lab: Any, dates: list[date], us: list[str], cr: list[str], k0: int,
             fx: dict[str, float]) -> list[dict[str, Any]]:
    rows = []
    for i, d in enumerate(dates):
        for market in MARKETS:
            try:
                rows.append(replay(lab, market, legs(market, k0 + i, us, cr), d, fx))
            except Exception as exc:  # noqa: BLE001 - recorded
                rows.append({"date": d.isoformat(), "market": market, "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    return rows


def verdict(cal: list[dict[str, Any]], rep: list[dict[str, Any]]) -> dict[str, Any]:
    c = [r for r in cal if "exceeded" in r]
    r = [x for x in rep if "loss" in x]
    exc = sum(1 for x in c if x["exceeded"]) / len(c) if c else None
    losses = [x["loss"] for x in r if x["loss"] > 0]
    appr = [x for x in r if x["in_appreciation"]]
    eff = [x for x in r if x.get("usd_loan_ltv0") is not None]
    above = sum(1 for x in eff if x["ltv0"] > x["usd_loan_ltv0"] + 0.01)
    by_market = {m: {"calibration": (sum(1 for x in c if x["market"] == m and x["exceeded"]),
                                     sum(1 for x in c if x["market"] == m)),
                     "loans": sum(1 for x in r if x["market"] == m),
                     "losing": sum(1 for x in r if x["market"] == m and x["loss"] > 0),
                     "mean_ltv0": float(np.mean([x["ltv0"] for x in r if x["market"] == m] or [np.nan])),
                     "mean_usd_ltv0": float(np.mean([x["usd_loan_ltv0"] for x in eff if x["market"] == m]
                                                    or [np.nan]))} for m in MARKETS}
    out = {"calibration": {"decisions": len(c), "exceedance_5_sessions": exc, "errors": len(cal) - len(c),
                           "pass": exc is not None and exc <= 0.02},
           "replay": {"loans": len(r), "errors": len(rep) - len(r), "loans_losing": len(losses),
                      "max_loss": max(losses) if losses else 0.0, "appreciation_loans": len(appr),
                      "appreciation_losing": sum(1 for x in appr if x["loss"] > 0),
                      "called_or_sold": sum(1 for x in r if x["events"]) / len(r) if r else None,
                      "pass": bool(r) and len(losses) / len(r) <= 0.005 and (max(losses) if losses else 0) <= 0.10
                      and not any(x["loss"] > 0 for x in appr)},
           "currency_effect": {"checked": len(eff), "naira_above_dollar_by_over_1pt": above,
                               "pass": bool(eff) and above / len(eff) <= 0.05},
           "by_market": by_market}
    out["qualified"] = all(out[k]["pass"] for k in ("calibration", "replay", "currency_effect"))
    return out
