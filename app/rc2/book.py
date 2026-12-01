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
