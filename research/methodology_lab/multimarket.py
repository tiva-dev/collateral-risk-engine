"""Multi-market collateral, step 1 (protocol: docs/research/MULTI_MARKET_PROTOCOL.md).

US equities and crypto in one USD loan (``US+CRYPTO``), on examined data before the RC1 locked
period:

* ``mixcal``: the simulated 1-in-100 fall of the basket over 5 sessions (the calibrated level the
  decision uses) against the basket's realised lowest point over the next 5 exchange sessions,
  weekend crypto moves included;
* ``mixreplay``: each loan decided by ``ttc_decision`` and monitored by ``v3_monitor`` on every
  calendar day (weekend observations value crypto at that day's close as a live quote; only
  crypto can be sold then); a sale brings the loan back to the restoration level within the
  allowed share of each day's volume; the borrower never tops up. With each loan, its parts
  decided alone (the consistency test).
"""

from __future__ import annotations

import math
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np

MARKET = "US+CRYPTO"
SIZE = 250_000.0
TENOR_DAYS = 30
RATE = 0.10
GRACE = 1
PARTICIPATION = 0.10
H = 5
WEIGHTS = ((0.5, 0.5), (0.7, 0.3), (0.3, 0.7))       # (US share, crypto share) by value


def setup_lab(us_dir: str, crypto_dir: str) -> Any:
    """The Lab reading both datasets (as <tmp>/US and <tmp>/CRYPTO), at research speed."""
    import app.lab.data as labdata
    from research.methodology_lab import replay as RP
    root = Path(tempfile.mkdtemp(prefix="mix_ds_"))
    (root / "US").symlink_to(Path(us_dir).resolve(), target_is_directory=True)
    (root / "CRYPTO").symlink_to(Path(crypto_dir).resolve(), target_is_directory=True)
    os.environ["CRI_LAB_DATASET_DIR"] = str(root)
    labdata._CACHE.clear()
    return RP._lab_with_dataset("US", None)


def baskets(k: int, us: list[str], cr: list[str]) -> list[dict[str, Any]]:
    """Three baskets per decision date, rotating through the instruments: one US with one crypto
    at each weight, and the third with two US holdings sharing the US weight."""
    out = []
    for j, (wu, wc) in enumerate(WEIGHTS):
        u = [us[(k + 3 * j) % len(us)]] + ([us[(k + 3 * j + 1) % len(us)]] if j == 2 else [])
        c = cr[(k + 5 * j) % len(cr)]
        legs = [{"symbol": s, "market": "US", "w": wu / len(u)} for s in u] + [{"symbol": c, "market": "CRYPTO",
                                                                                "w": wc}]
        out.append({"weights": [wu, wc], "legs": legs})
    return out


def _closes(market: str, sym: str) -> dict[date, float]:
    import app.lab.data as labdata
    rows = labdata.dataset(market)["bars"].get(sym) or []
    return {r["date"]: float(r["close"] or r["adj_close"]) for r in rows if (r["close"] or r["adj_close"])}


def _volumes(market: str, sym: str) -> dict[date, float]:
    import app.lab.data as labdata
    return {r["date"]: float(r["volume"] or 0.0) for r in labdata.dataset(market)["bars"].get(sym) or []}


def _positions(b: dict[str, Any], d0: date) -> list[dict[str, Any]]:
    return [{"symbol": x["symbol"], "market": x["market"], "market_value": SIZE * x["w"]} for x in b["legs"]]


# --------------------------------------------------------------------------- calibration

def mixcal(dates: list[date], us: list[str], cr: list[str], k0: int) -> list[dict[str, Any]]:
    from app.lab.data import build_position, grid_sessions
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as E
    from app.rc2.v3 import ttc as T
    rows = []
    for i, d in enumerate(dates):
        for b in baskets(k0 + i, us, cr):
            try:
                pos = build_position(MARKET, _positions(b, d), d)
                if pos.decision_date != d:
                    continue
                m = E.build(pos, ContractTerms(annual_rate=RATE), LenderPolicy(), paths=200, build_surfaces=False)
                prep = T.prepare(m)
                cum = T._paths(prep, 20000, H, np.random.default_rng(11))     # (paths, H, holdings)
                vals = np.array([h.quantity * pos.prices[h.asset_id] for h in pos.holdings])
                w = vals / vals.sum()
                basket = np.log(np.exp(cum) @ w)                           # (paths, H)
                low = np.minimum.accumulate(basket, axis=1)[:, H - 1]
                level = T._level(prep, 0.01)
                q = float(np.quantile(low, level))
                fut = grid_sessions("US", d + timedelta(days=1), d + timedelta(days=12))[:H]
                if len(fut) < H:
                    continue
                cl = {h.asset_id: _closes("CRYPTO" if h.exchange == "CRYPTO" else "US", h.asset_id)
                      for h in pos.holdings}
                path = []
                for s in fut:
                    v = 0.0
                    for h, wj in zip(pos.holdings, w, strict=True):
                        c = cl[h.asset_id]
                        p_t = c.get(s) or c[max(x for x in c if x <= s)]
                        p_0 = c.get(d) or c[max(x for x in c if x <= d)]
                        v += wj * p_t / p_0
                    path.append(math.log(v))
                real = min(path)
                rows.append({"date": d.isoformat(), "legs": [x["symbol"] for x in b["legs"]], "weights": b["weights"],
                             "sim_low_q": q, "level": level, "real_low": real, "exceeded": real < q})
            except Exception as exc:  # noqa: BLE001 - recorded
                rows.append({"date": d.isoformat(), "legs": [x["symbol"] for x in b["legs"]],
                             "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    return rows


# --------------------------------------------------------------------------- replay

def _decide(lab: Any, market: str, positions: list[dict[str, Any]], d: date) -> dict[str, Any]:
    ceil = {"listed_equity_ltv": 0.95, "etf_ltv": 0.95, "crypto_ltv": 0.95}
    return lab.ttc_decision({"market": market, "positions": positions, "as_of": d.isoformat(),
                             "contract": {"tenor_days": TENOR_DAYS, "margin_call_grace_sessions": GRACE,
                                          "annual_rate": RATE}, "policy": ceil, "n_paths": 200})


def replay_basket(lab: Any, b: dict[str, Any], d0: date) -> dict[str, Any]:
    from app.lab.data import grid_sessions
    pos0 = _positions(b, d0)
    dec = _decide(lab, MARKET, pos0, d0)
    if "approved_amount" not in dec:
        return {"date": d0.isoformat(), "error": str(dec.get("status") or dec.get("reason") or "unsupported")[:160]}
    parts = []
    for x in b["legs"]:
        a = _decide(lab, x["market"], [{"symbol": x["symbol"], "market_value": SIZE * x["w"]}], d0)
        parts.append(a.get("approved_amount", 0.0) / (SIZE * x["w"]) if "approved_amount" in a else None)
    mk = {x["symbol"]: x["market"] for x in b["legs"]}
    closes = {s: _closes(m, s) for s, m in mk.items()}
    vols = {s: _volumes(m, s) for s, m in mk.items()}

    def px(s: str, t: date) -> float:
        c = closes[s]
        return c.get(t) or c[max(x for x in c if x <= t)]
    qty = {s: SIZE * x["w"] / px(s, d0) for s, x in zip(mk, b["legs"], strict=True)}
    debt = debt0 = float(dec["approved_amount"])
    tt = dec["time_to_cash"]
    call_ltv = float(tt["call_ltv"])
    cost = {}
    for h in tt.get("holdings") or []:
        parts_ = str(h.get("holding", "")).split(":")
        if len(parts_) > 1:
            cost[parts_[1].upper()] = float(h.get("selling_cost") or 0.002)
    out: dict[str, Any] = {"date": d0.isoformat(), "legs": list(mk), "weights": b["weights"], "size": SIZE,
                           "ltv0": debt / SIZE, "parts_ltv0": parts, "call_ltv": call_ltv, "events": []}
    sessions = set(grid_sessions("US", d0, d0 + timedelta(days=TENOR_DAYS + 7)))
    open_call, age, selling_to, notice_on, prev_ok = False, 0, None, None, True
    weekend_sale = False
    days = [d0 + timedelta(days=i) for i in range(1, TENOR_DAYS + 1)]
    for k, t in enumerate(days):
        debt *= 1 + RATE / 365
        if debt <= 0 or sum(qty.values()) <= 1e-12:
            break
        is_session = t in sessions
        price = {s: px(s, t) for s in mk}
        value = sum(qty[s] * price[s] for s in mk)
        gap = prev_ok and value * 0.995 < debt
        if selling_to is None:
            req: dict[str, Any] = {"market": MARKET, "as_of": t.isoformat(), "debt": debt,
                                   "positions": [{"symbol": s, "market": mk[s], "quantity": q} for s, q in qty.items()
                                                 if q > 1e-12],
                                   "contract": {"tenor_days": TENOR_DAYS, "margin_call_grace_sessions": GRACE,
                                                "annual_rate": RATE},
                                   "policy": {"listed_equity_ltv": 0.95, "etf_ltv": 0.95, "crypto_ltv": 0.95},
                                   "remaining_days": max(1, TENOR_DAYS - k - 1), "open_call": open_call,
                                   "call_age_sessions": age, "conditional": False, "recovery_target": "notice",
                                   "n_paths": 200}
            if not is_session:
                req["quotes"] = {s: {"bid": price[s] * 0.999, "ask": price[s] * 1.001,
                                     "quoted_at": f"{t.isoformat()}T23:59:00+00:00", "source": "replay daily close"}
                                 for s in mk if mk[s] == "CRYPTO"}
            mon = lab.v3_monitor(req)
            st = int(mon.get("stage", 0))
            w = mon.get("margin_call_warning") or {}
            if notice_on is None and w.get("active"):
                notice_on = t.isoformat()
                out["events"].append({"on": t.isoformat(), "event": "advance notice"})
            if st == 4 or (open_call and age >= GRACE and st >= 3):
                selling_to = float(mon["restoration_level"]) / max(1e-12, value)
                out["events"].append({"on": t.isoformat(), "event": "sale ordered", "stage": st,
                                      "ltv": debt / value, "gap": gap, "session": is_session})
            elif st >= 3 and not open_call:
                open_call, age = True, 0
                out["events"].append({"on": t.isoformat(), "event": "margin call", "ltv": debt / value})
            elif open_call and st < 3:
                open_call, age = False, 0
            if open_call and is_session:
                age += 1
        if selling_to is not None:
            # Sell pro rata by value among what can trade today (only crypto off-session), each
            # within the allowed share of today's volume, until the restoration level.
            need_value = max(0.0, (debt - selling_to * value) / (1 - selling_to - 0.002))
            can = [s for s in mk if (is_session or mk[s] == "CRYPTO") and qty[s] > 1e-12]
            tot = sum(qty[s] * price[s] for s in can)
            for s in can:
                share = qty[s] * price[s] / tot if tot > 0 else 0.0
                c = cost.get(s, 0.002)
                q = min(qty[s], need_value * share / price[s], PARTICIPATION * vols[s].get(t, 0.0))
                debt -= q * price[s] * (1 - c)
                qty[s] -= q
                weekend_sale = weekend_sale or not is_session
            value = sum(qty[s] * price[s] for s in mk)
            if debt <= selling_to * value + 1e-6 or debt <= 0:
                selling_to, open_call, age = None, False, 0
                out["events"].append({"on": t.isoformat(), "event": "restored", "ltv": debt / max(1e-12, value)})
        prev_ok = debt <= call_ltv * value
    last = days[-1]
    left = sum(qty[s] * px(s, last) * 0.995 for s in mk)
    out.update({"notice_on": notice_on, "loss": max(0.0, debt - left) / debt0 if sum(qty.values()) <= 1e-9 else 0.0,
                "loss_default_at_maturity": max(0.0, debt - left) / debt0, "weekend_sale": weekend_sale,
                "gap_loss": any(e.get("gap") for e in out["events"] if e["event"] == "sale ordered")})
    return out


def mixreplay(lab: Any, dates: list[date], us: list[str], cr: list[str], k0: int) -> list[dict[str, Any]]:
    rows = []
    for i, d in enumerate(dates):
        for b in baskets(k0 + i, us, cr):
            try:
                rows.append(replay_basket(lab, b, d))
            except Exception as exc:  # noqa: BLE001 - recorded
                rows.append({"date": d.isoformat(), "legs": [x["symbol"] for x in b["legs"]],
                             "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    return rows


# --------------------------------------------------------------------------- verdict

def verdict(cal: list[dict[str, Any]], rep: list[dict[str, Any]]) -> dict[str, Any]:
    c = [r for r in cal if "exceeded" in r]
    r = [x for x in rep if "loss" in x]
    exc = sum(1 for x in c if x["exceeded"]) / len(c) if c else None
    losses = [x["loss"] for x in r if x["loss"] > 0]
    cons = []
    for x in r:
        parts = [p for p in x.get("parts_ltv0") or [] if p is not None]
        if parts:
            cons.append(min(parts) - 0.05 <= x["ltv0"] <= max(parts) + 0.05)
    out = {"calibration": {"decisions": len(c), "exceedance_5_sessions": exc, "errors": len(cal) - len(c),
                           "pass": exc is not None and exc <= 0.02},
           "replay": {"loans": len(r), "errors": len(rep) - len(r), "loans_losing": len(losses),
                      "loss_share": len(losses) / len(r) if r else None, "max_loss": max(losses) if losses else 0.0,
                      "mean_ltv0": float(np.mean([x["ltv0"] for x in r])) if r else None,
                      "called_or_sold": sum(1 for x in r if any(e["event"] in ("margin call", "sale ordered")
                                                                 for e in x["events"])) / len(r) if r else None,
                      "weekend_sales": sum(1 for x in r if x.get("weekend_sale")),
                      "pass": bool(r) and len(losses) / len(r) <= 0.005 and (max(losses) if losses else 0) <= 0.10},
           "consistency": {"checked": len(cons), "within": sum(cons),
                           "pass": bool(cons) and all(cons)}}
    out["qualified"] = all(out[k]["pass"] for k in ("calibration", "replay", "consistency"))
    return out
