"""Replay of the CRI's own monitoring on real history (7 Dec 2026).

Each historical loan is decided and then monitored with the product's code paths
(``app.lab.service.ttc_decision`` and ``v3_monitor``, the functions behind
/product/loans/{id}/evaluate and the monitoring pass), observation by observation:

* advance notice when the 1-in-100 bad week would breach the call level (stress: the borrower
  ignores it);
* formal call when waiting to the next observation is unsafe, with the contract's grace
  (default 1 session; stress: the borrower never tops up);
* immediate sale when even the remaining grace is unsafe (stage 4: the contract's immediate
  authority), or at grace end;
* partial sale, only enough to bring the loan back to the restoration level (the notice
  target), at the allowed share of each observation's volume, at that observation's price less
  costs; monitoring then continues on the smaller holding;
* at maturity the borrower repays; stress variant: the borrower defaults at maturity and the
  remaining collateral is sold.

What the replay cannot show with daily data: the price inside a session. A sale decided on a
daily close is executed at that close, while live monitoring would have acted earlier in a
falling session; so the replay is conservative for gaps. Losses are split into
``gap`` (the price moved from above the call level straight past the debt between two
observations, so no action at an observation could have avoided it) and ``other``.

Research speed setting: time-to-cash at 8,000 paths (the product uses 2 x 50,000); the
decision noise this adds is about one percentage point.
"""

from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

PATHS = 8000


def _lab_with_dataset(market: str, ds_dir: str | None) -> Any:
    """The Lab reading the given dataset directory as <tmp>/<market>."""
    import app.lab.data as labdata
    import app.lab.service as lab
    from app.rc2.v3 import ttc as T
    if ds_dir:
        root = Path(tempfile.mkdtemp(prefix="replay_ds_"))
        (root / market).symlink_to(Path(ds_dir).resolve(), target_is_directory=True)
        os.environ["CRI_LAB_DATASET_DIR"] = str(root)
        labdata._CACHE.clear()
    orig = lab._ttc_policy

    def fast(req: dict[str, Any]) -> Any:
        from dataclasses import replace
        return replace(orig(req), paths=PATHS)
    lab._ttc_policy = fast
    T.TTCPolicy  # noqa: B018 - imported for side effects only
    return lab


def replay_loan(lab: Any, market: str, sym: str, d0: date, sessions: list[date], closes: dict[date, float],
                volumes: dict[date, float], size: float, tenor_days: int = 30, grace: int = 1,
                participation: float = 0.10, rate: float = 0.10, spy: int = 252,
                ratio: dict[date, float] | None = None,
                intraday: dict[date, list[tuple[Any, float]]] | None = None) -> dict[str, Any]:
    ceil = {"listed_equity_ltv": 0.95, "etf_ltv": 0.95, "crypto_ltv": 0.95}
    contract = {"tenor_days": tenor_days, "margin_call_grace_sessions": grace, "annual_rate": rate}
    pos = [{"symbol": sym, "market_value": size}]
    dec = lab.ttc_decision({"market": market, "positions": pos, "as_of": d0.isoformat(), "contract": contract,
                            "policy": ceil, "n_paths": 200})
    if "approved_amount" not in dec:
        return {"date": d0.isoformat(), "error": str(dec.get("status") or dec.get("reason") or "unsupported")[:120]}
    p0 = closes[d0]
    qty = size / p0
    debt = float(dec["approved_amount"])
    out: dict[str, Any] = {"date": d0.isoformat(), "symbol": sym, "size": size, "ltv0": debt / size,
                           "call_ltv": dec["time_to_cash"]["call_ltv"], "events": []}
    if debt <= 0:
        return {**out, "loss": 0.0, "loss_default_at_maturity": 0.0}
    debt0 = debt
    cost = float(dec["time_to_cash"]["holdings"][0].get("selling_cost", 0.002)) if dec["time_to_cash"].get(
        "holdings") else 0.002
    n = round(tenor_days * spy / 365)
    future = [s for s in sessions if s > d0][:n]
    open_call, age, selling_to = False, 0, None
    notice_on: str | None = None
    prev_ok = True
    prev_t = d0
    spread_q = 2 * cost if cost > 0 else 0.002
    call_ltv = float(dec["time_to_cash"]["call_ltv"])
    for k, t in enumerate(future):
        debt *= 1 + rate / spy
        if ratio and ratio.get(t) and ratio.get(prev_t):
            qty *= ratio[t] / ratio[prev_t]     # splits (and reinvested dividends) on unadjusted prices
        prev_day = prev_t
        prev_t = t
        if qty <= 1e-12:
            break
        # Observations: the daily close; with intraday prices, every intraday price on a day when
        # the loan comes within 90% of its call level (live monitoring), valued with a quote at
        # that price on top of the history to the previous session (no look-ahead).
        obs: list[tuple[Any, float, str | None]] = [(t, closes[t], None)]
        day = (intraday or {}).get(t) or []
        if day and max(debt / max(1e-12, qty * px) for _, px in day) >= 0.9 * call_ltv:
            obs = [(ts, px, ts.isoformat()) for ts, px in day] + [(t, closes[t], None)]
        n_obs = len(obs)
        for ts, p, qt in obs:
            if qty <= 1e-12 or debt <= 0:
                break
            res = _observe(lab, market, sym, t, prev_day, p, qt, qty, debt, contract, ceil, tenor_days, k, spy,
                           open_call, age, grace, selling_to, notice_on, out, prev_ok, cost, spread_q)
            open_call, age, selling_to, notice_on = res
            if selling_to is not None:
                # Sell only what brings the loan back to the restoration level, within this
                # observation's share of the session's volume.
                need = max(0.0, (debt - selling_to * qty * p) / (p * ((1 - cost) - selling_to)))
                q = min(qty, need, participation * float(volumes.get(t) or 0.0) / n_obs)
                debt -= q * p * (1 - cost)
                qty -= q
                if need - q <= 1e-9 or debt <= 0:
                    selling_to, open_call, age = None, False, 0
                    out["events"].append({"on": str(ts), "event": "restored", "ltv": debt / max(1e-12, qty * p)})
            prev_ok = debt <= call_ltv * qty * p
        if debt <= 0:
            break
    last = future[-1] if future else d0
    left = qty * closes[last] * (1 - cost)
    loss_now = max(0.0, debt - left) if qty <= 1e-12 else 0.0
    out.update({"notice_on": notice_on, "loss": loss_now / debt0,
                "loss_default_at_maturity": max(0.0, debt - left) / debt0,
                "gap_loss": any(e.get("gap") for e in out["events"] if e["event"] == "sale ordered"),
                "sold_share": 1 - qty / (size / p0)})
    return out


def _observe(lab: Any, market: str, sym: str, t: date, prev_day: date, p: float, qt: str | None, qty: float,
             debt: float, contract: dict[str, Any], ceil: dict[str, float], tenor_days: int, k: int, spy: int,
             open_call: bool, age: int, grace: int, selling_to: float | None, notice_on: str | None,
             out: dict[str, Any], prev_ok: bool, cost: float, spread_q: float) -> tuple[Any, ...]:
    """One monitoring observation with the product's v3_monitor."""
    if selling_to is not None:
        return open_call, age, selling_to, notice_on
    gap = prev_ok and qty * p * (1 - cost) < debt
    req: dict[str, Any] = {"market": market, "positions": [{"symbol": sym, "quantity": qty}],
                           "as_of": (prev_day if qt else t).isoformat(), "debt": debt, "contract": contract,
                           "policy": ceil, "remaining_days": max(1, tenor_days - round((k + 1) * 365 / spy)),
                           "open_call": open_call, "call_age_sessions": age, "conditional": False,
                           "recovery_target": "notice", "n_paths": 200}
    if qt:
        req["quotes"] = {sym: {"bid": p * (1 - spread_q / 2), "ask": p * (1 + spread_q / 2), "quoted_at": qt,
                               "source": "replay intraday"}}
    mon = lab.v3_monitor(req)
    st = int(mon.get("stage", 0))
    w = mon.get("margin_call_warning") or {}
    on = qt or t.isoformat()
    if notice_on is None and w.get("active"):
        notice_on = on
        out["events"].append({"on": on, "event": "advance notice"})
    if st == 4 or (open_call and age >= grace and st >= 3):
        selling_to = float(mon["restoration_level"]) / max(1e-12, qty * p)
        out["events"].append({"on": on, "event": "sale ordered", "stage": st, "ltv": debt / (qty * p), "gap": gap})
    elif st >= 3 and not open_call:
        open_call, age = True, 0
        out["events"].append({"on": on, "event": "margin call", "ltv": debt / (qty * p)})
    elif open_call and st < 3:
        open_call, age = False, 0
    if open_call and qt is None:
        age += 1               # grace counts sessions (daily closes)
    return open_call, age, selling_to, notice_on


def replay_symbol(market: str, sym: str, dates: list[date], size: float, ds_dir: str | None = None,
                  spy: int = 252, rate: float = 0.10,
                  intraday: list[tuple[Any, float]] | None = None) -> list[dict[str, Any]]:
    """Prices and volumes from the same dataset the Lab values the position with."""
    import app.lab.data as labdata
    lab = _lab_with_dataset(market, ds_dir)
    rows_ = labdata.dataset(market)["bars"].get(sym) or []
    closes = {r["date"]: float(r["close"] or r["adj_close"]) for r in rows_ if (r["close"] or r["adj_close"])}
    vols = {r["date"]: float(r["volume"] or 0.0) for r in rows_}
    ratio = {r["date"]: float(r["adj_close"]) / float(r["close"]) for r in rows_
             if r.get("adj_close") and r.get("close")}
    sessions = sorted(closes)
    by_day: dict[date, list[tuple[Any, float]]] = {}
    for ts, px in intraday or []:
        by_day.setdefault(ts.date(), []).append((ts, px))
    rows = []
    for d in dates:
        if d not in closes:
            continue
        try:
            rows.append(replay_loan(lab, market, sym, d, sessions, closes, vols, size, spy=spy, rate=rate,
                                    ratio=ratio or None, intraday=by_day or None))
        except Exception as exc:  # noqa: BLE001 - recorded per loan
            rows.append({"date": d.isoformat(), "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    return rows


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if "error" not in r]
    if not ok:
        return {"loans": 0}
    lost = [r for r in ok if r["loss"] > 0]
    lost_m = [r for r in ok if r["loss_default_at_maturity"] > 0]
    return {"loans": len(ok), "errors": len(rows) - len(ok),
            "mean_starting_ltv": sum(r["ltv0"] for r in ok) / len(ok),
            "called_or_sold": sum(any(e["event"] in ("margin call", "sale ordered") for e in r["events"]) for r in ok)
            / len(ok),
            "lost_money": len(lost) / len(ok), "lost_by_gap": sum(r["gap_loss"] for r in lost) / len(ok),
            "mean_loss": sum(r["loss"] for r in ok) / len(ok),
            "lost_if_default_at_maturity": len(lost_m) / len(ok),
            "mean_loss_if_default_at_maturity": sum(r["loss_default_at_maturity"] for r in ok) / len(ok),
            "worst_loss": max((r["loss"] for r in ok), default=0.0)}
