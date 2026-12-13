"""Institution-wide (loan-book) risk on the successor engine (F30, directive section 9).

Loan-level assessments each assume access to a share of an instrument's executable volume.
A book of loans pledging the same instruments competes for that volume, its loans come
under pressure on the same market paths (correlated distress, simultaneous calls), and
connected borrowers concentrate exposure. This module measures those effects; it does not
impose concentration caps (institution-set limits stay separate and are reported as such).

Method (stated, labelled): one JOINT scenario set for every instrument in the book (the
engine's own return, volatility, volume, suspension and price-limit model with cross-asset
dependence). On each path the book is stressed by a simultaneous full recovery of every
loan whose obligation exceeds the current collateral value times its stressed recoverable
share, starting after the contractual delay; recoveries share each instrument's executable
volume (aggregate quantities sold under one participation limit), proceeds allocated to
loans pro rata by quantity sold. The same recoveries are also executed loan by loan as if
each had the market to itself. The difference is the shared-liquidity effect. Losses are
also aggregated into the book loss distribution (expected loss, ES99), and the incremental
risk of a proposed loan is the change in the book's ES99 when it is added.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from app.rc2.v3.recovery import execute


@dataclass(frozen=True)
class BookLoan:
    loan_id: str
    borrower: str                       # economic borrower (connected parties share one id)
    holdings: dict[str, float]          # instrument key -> quantity pledged
    debt: float
    cash: float = 0.0
    trigger_share: float = 0.85         # recoverable share of value below which recovery starts (stated)
    meta: dict[str, Any] = field(default_factory=dict)
    annual_rate: float = 0.0            # contractual rate: the obligation grows while the loan is open


def _loss_by_loan(loans: list[BookLoan], keys: list[str], sc: Any, ins: list[Any], impact_k: float, t0: int,
                  delay: int, shared: bool, horizon: int) -> tuple[np.ndarray, np.ndarray]:
    """(paths, loans) loss and recovery flags under a simultaneous recovery starting at t0."""
    m = sc.level.shape[0]
    n = len(keys)
    price = np.array([i.price for i in ins])
    q = np.array([[lo.holdings.get(k, 0.0) for k in keys] for lo in loans])            # (L, n)
    debt = np.array([lo.debt for lo in loans])
    cash = np.array([lo.cash for lo in loans])
    trig = np.array([lo.trigger_share for lo in loans])
    val_t = (q[None, :, :] * price[None, None, :] * sc.level[:, t0, None, :]).sum(axis=2)  # (m, L)
    breach = debt[None, :] > cash[None, :] + trig[None, :] * val_t
    loss = np.zeros((m, len(loans)))
    start = np.full(m, t0 + delay + 1)
    if shared:
        agg = breach.astype(float) @ q                                                    # (m, n)
        ex = execute(sc, ins, agg, start, impact_k, None, horizon)
        sold = ex.sold
        pb = ex.proceeds_by if ex.proceeds_by is not None else np.zeros((m, n))
        with np.errstate(invalid="ignore", divide="ignore"):
            share = np.where(agg[:, None, :] > 0, breach[:, :, None] * q[None, :, :] / np.maximum(agg[:, None, :], 1e-12),
                             0.0)
        proceeds = (share * pb[:, None, :]).sum(axis=2)
        del sold
    else:
        proceeds = np.zeros((m, len(loans)))
        for j in range(len(loans)):
            if not breach[:, j].any():
                continue
            qj = np.where(breach[:, j:j + 1], q[j][None, :], 0.0)
            ex = execute(sc, ins, qj, start, impact_k, None, horizon)
            proceeds[:, j] = ex.proceeds
    loss = np.where(breach, np.maximum(debt[None, :] - cash[None, :] - proceeds, 0.0), 0.0)
    return loss, breach


def book_risk(loans: list[BookLoan], model: Any, keys: list[str], stress_session: int | None = None,
              delay: int = 2, horizon: int = 120, alpha: float = 0.99,
              proposed: BookLoan | None = None) -> dict[str, Any]:
    """Book-level risk measures on a joint scenario model (``model``: an engine Model built
    on the union of the book's instruments; ``keys``: its instrument keys in order)."""
    sc, ins = model.sc, model.ins
    t0 = stress_session if stress_session is not None else min(20, sc.horizon - delay - 2)

    def measures(book: list[BookLoan]) -> dict[str, Any]:
        if not book:
            return {"expected_loss": 0.0, "es": 0.0, "expected_loss_standalone": 0.0, "es_standalone": 0.0,
                    "shared_liquidity_expected_loss": 0.0, "p_any_recovery": 0.0, "simultaneous_recoveries_mean": 0.0,
                    "simultaneous_recoveries_p99": 0.0, "by_loan": {}}
        sh, br = _loss_by_loan(book, keys, sc, ins, model.impact_k, t0, delay, True, horizon)
        alone, _ = _loss_by_loan(book, keys, sc, ins, model.impact_k, t0, delay, False, horizon)
        tot, tot_alone = sh.sum(axis=1), alone.sum(axis=1)
        k = max(1, int(np.ceil((1 - alpha) * tot.size)))
        return {"expected_loss": float(tot.mean()), "es": float(np.sort(tot)[-k:].mean()),
                "expected_loss_standalone": float(tot_alone.mean()),
                "es_standalone": float(np.sort(tot_alone)[-k:].mean()),
                "shared_liquidity_expected_loss": float(tot.mean() - tot_alone.mean()),
                "p_any_recovery": float(br.any(axis=1).mean()),
                "simultaneous_recoveries_mean": float(br.sum(axis=1).mean()),
                "simultaneous_recoveries_p99": float(np.quantile(br.sum(axis=1), 0.99)),
                "by_loan": {lo.loan_id: {"expected_loss": float(sh[:, j].mean()),
                                         "expected_loss_standalone": float(alone[:, j].mean()),
                                         "p_recovery": float(br[:, j].mean())} for j, lo in enumerate(book)}}
    out = measures(loans)
    price = np.array([i.price for i in ins])
    med = np.array([i.vol.median_volume for i in ins])
    part = np.array([i.participation for i in ins])
    agg_q = np.array([sum(lo.holdings.get(k, 0.0) for lo in loans) for k in keys])
    out["concentration"] = {
        "by_instrument": {k: {"pledged_quantity": float(agg_q[i]), "pledged_value": float(agg_q[i] * price[i]),
                              "sessions_to_liquidate_all_at_participation":
                                  (float(agg_q[i] / (part[i] * med[i])) if part[i] * med[i] > 0 else None),
                              "loans": sum(1 for lo in loans if lo.holdings.get(k, 0.0) > 0)}
                          for i, k in enumerate(keys)},
        "by_economic_borrower": {b: {"debt": float(sum(lo.debt for lo in loans if lo.borrower == b)),
                                     "loans": sum(1 for lo in loans if lo.borrower == b)}
                                 for b in sorted({lo.borrower for lo in loans})}}
    out["alpha"] = alpha
    out["method"] = ("joint scenarios; simultaneous full recovery of every loan in breach at session "
                     f"{t0} after {delay} sessions' delay, sharing executable volume (aggregate participation), "
                     "versus each loan alone; book loss distribution; stated trigger share per loan")
    if proposed is not None:
        with_p = measures([*loans, proposed])
        out["incremental"] = {"loan_id": proposed.loan_id, "es_book": out["es"], "es_with_proposed": with_p["es"],
                              "incremental_es": with_p["es"] - out["es"],
                              "incremental_expected_loss": with_p["expected_loss"] - out["expected_loss"],
                              "proposed_standalone_expected_loss": with_p["by_loan"][proposed.loan_id][
                                  "expected_loss_standalone"],
                              "proposed_in_book_expected_loss": with_p["by_loan"][proposed.loan_id]["expected_loss"]}
    return out


def _shared_sales(sc: Any, ins: list[Any], q: np.ndarray, start: np.ndarray, impact_k: float, t_end: int,
                  shared: bool) -> np.ndarray:
    """Proceeds (paths, loans) of full recoveries starting at per-path, per-loan sessions
    ``start`` (paths, loans; a value beyond ``t_end`` means never). With ``shared``, loans in
    recovery on the same session sell each instrument together: one participation limit on
    that session's volume, impact from the combined quantity, filled quantity allocated pro
    rata to the loans' remaining holdings. Otherwise each loan sells as if alone."""
    m, nl = start.shape
    price = np.array([i.price for i in ins])
    extra = np.array([i.extra_cost for i in ins])
    part = np.array([i.participation for i in ins])
    rem = np.where((start <= t_end)[:, :, None], q[None, :, :], 0.0)                     # (m, L, n)
    got = np.zeros((m, nl))
    t0 = int(start.min()) if start.size else t_end + 1
    for t in range(t0, t_end + 1):
        act = (start <= t)[:, :, None] & (rem > 1e-12)                                      # (m, L, n)
        if not act.any():
            continue
        vol = sc.volume[:, t][:, None, :]                                                   # (m, 1, n)
        px = (price * sc.level[:, t])[:, None, :]
        sig = sc.sigma[:, t][:, None, :]
        r_act = np.where(act, rem, 0.0)
        if shared:
            tot = r_act.sum(axis=1, keepdims=True)                                          # (m, 1, n)
            cap_tot = np.minimum(tot, part * vol)
            frac = np.where(vol > 0, cap_tot / np.maximum(vol, 1e-12), 0.0)
            cap = np.where(tot > 0, r_act * cap_tot / np.maximum(tot, 1e-300), 0.0)
        else:
            cap = np.minimum(r_act, part * vol)
            frac = np.where(vol > 0, cap / np.maximum(vol, 1e-12), 0.0)
        net = px * np.maximum(0.0, 1 - extra - impact_k * sig * np.sqrt(frac))
        got += (cap * net).sum(axis=2)
        rem -= cap
    return got


def book_lifecycle(loans: list[BookLoan], model: Any, keys: list[str], horizon: int | None = None,
                   delay: int = 2, sale_sessions: int = 120, alpha: float = 0.99,
                   proposed: BookLoan | None = None) -> dict[str, Any]:
    """Dynamic book lifecycle (F30): on one joint scenario set, every loan's obligation grows at
    its contractual rate and its collateral is revalued each session; a loan enters recovery at
    the first session its obligation exceeds its cash plus the trigger share of its collateral
    value, after the contractual delay. Loans therefore come under pressure at different times
    on the same market paths, and those in recovery together share each instrument's executable
    volume session by session. Book loss distribution, the shared-liquidity effect against the
    same recoveries executed loan by loan, the timeline of simultaneous recoveries, and the
    incremental risk of a proposed loan."""
    sc, ins = model.sc, model.ins
    m = sc.level.shape[0]
    T = min(sc.horizon - 1, int(horizon) if horizon else sc.horizon - 1)

    def run(book: list[BookLoan]) -> dict[str, Any]:
        if not book:
            return {"expected_loss": 0.0, "es": 0.0, "expected_loss_standalone": 0.0, "es_standalone": 0.0,
                    "shared_liquidity_expected_loss": 0.0, "p_any_recovery": 0.0, "peak_simultaneous_mean": 0.0,
                    "peak_simultaneous_p99": 0.0, "by_loan": {}, "loss": np.zeros(m)}
        price = np.array([i.price for i in ins])
        q = np.array([[lo.holdings.get(k, 0.0) for k in keys] for lo in book])               # (L, n)
        debt0 = np.array([lo.debt for lo in book])
        cash = np.array([lo.cash for lo in book])
        trig = np.array([lo.trigger_share for lo in book])
        rate = np.array([lo.annual_rate for lo in book])
        tt = np.arange(T + 1)
        debt_t = debt0[None, :] * (1.0 + rate[None, :]) ** (tt[:, None] / 252.0)             # (T+1, L)
        val = np.einsum("ln,mtn->mtl", q * price[None, :], sc.level[:, :T + 1, :])           # (m, T+1, L)
        breach = debt_t[None, :, :] > cash[None, None, :] + trig[None, None, :] * val
        breach[:, 0, :] = False
        first = np.where(breach.any(axis=1), breach.argmax(axis=1), T + 10**6)               # (m, L)
        start = np.where(first <= T, first + delay + 1, T + 10**6)
        t_end = min(sc.horizon - 1, T + delay + 1 + sale_sessions)
        rec = start <= t_end
        shared = _shared_sales(sc, ins, q, start, model.impact_k, t_end, True)
        alone = _shared_sales(sc, ins, q, start, model.impact_k, t_end, False)
        # The obligation at the end of the recovery window (conservative: interest runs to the
        # last session of the sale window).
        end_idx = np.minimum(np.where(rec, start + sale_sessions, 0), T)
        debt_end = np.where(rec, debt0[None, :] * (1.0 + rate[None, :]) ** (end_idx / 252.0), 0.0)
        loss = np.where(rec, np.maximum(debt_end - cash[None, :] - shared, 0.0), 0.0)
        loss_alone = np.where(rec, np.maximum(debt_end - cash[None, :] - alone, 0.0), 0.0)
        tot, tot_alone = loss.sum(axis=1), loss_alone.sum(axis=1)
        k = max(1, int(np.ceil((1 - alpha) * m)))
        ts = np.arange(t_end + 1)
        in_rec = ((start[:, :, None] <= ts) & (ts < start[:, :, None] + sale_sessions)).sum(axis=1)   # (m, t)
        peak = in_rec.max(axis=1)
        return {"expected_loss": float(tot.mean()), "es": float(np.sort(tot)[-k:].mean()),
                "expected_loss_standalone": float(tot_alone.mean()),
                "es_standalone": float(np.sort(tot_alone)[-k:].mean()),
                "shared_liquidity_expected_loss": float(tot.mean() - tot_alone.mean()),
                "p_any_recovery": float(rec.any(axis=1).mean()),
                "peak_simultaneous_mean": float(peak.mean()),
                "peak_simultaneous_p99": float(np.quantile(peak, 0.99)),
                "by_loan": {lo.loan_id: {"expected_loss": float(loss[:, j].mean()),
                                         "expected_loss_standalone": float(loss_alone[:, j].mean()),
                                         "p_recovery": float(rec[:, j].mean()),
                                         "median_trigger_session": (float(np.median(first[rec[:, j], j]))
                                                                    if rec[:, j].any() else None)}
                            for j, lo in enumerate(book)},
                "loss": tot}
    out = run(loans)
    out.pop("loss")
    out.update({"alpha": alpha, "horizon_sessions": T, "delay": delay,
                "method": ("dynamic book lifecycle on joint scenarios: obligations accrue at contractual rates, "
                           "collateral revalued each session, recovery from the first breach after the delay, "
                           "recoveries in progress share each instrument's session volume; versus each loan alone")})
    if proposed is not None:
        w = run([*loans, proposed])
        out["incremental"] = {"loan_id": proposed.loan_id, "es_book": out["es"], "es_with_proposed": w["es"],
                              "incremental_es": w["es"] - out["es"],
                              "incremental_expected_loss": w["expected_loss"] - out["expected_loss"],
                              "proposed_in_book_expected_loss": w["by_loan"][proposed.loan_id]["expected_loss"],
                              "proposed_standalone_expected_loss": w["by_loan"][proposed.loan_id][
                                  "expected_loss_standalone"]}
    return out
