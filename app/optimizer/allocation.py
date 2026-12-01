"""Loan-book capital allocation across competing opportunities (F31, F33).

Each opportunity offers a lending-amount curve of the institution's chosen economic
objective (for example risk-adjusted profit) on the amounts CRI has verified as feasible.
CRI's dynamic intervention economics do not make that curve concave, and feasibility need
not be monotone (an amount can be infeasible while a larger one is feasible). The earlier
increment LP assumed concavity: it could select a later increment without the earlier
ones (profits 0, -1, 10 at amounts 0, 1, 2 with capital 1 were reported as profit 11).

This allocator is a mixed-integer programme that chooses ONE amount per opportunity from
its evaluated grid (zero included), so increment precedence is structural, not assumed:

    maximise   sum_i sum_k y_ik * f_i(b_ik)
    subject to sum_k y_ik <= 1                                  (one amount per opportunity)
               sum_i sum_k y_ik * b_ik <= total capital
               sum_{i in borrower e} sum_k y_ik * b_ik <= borrower cap   (economic borrower)
               sum_{i in group g}    sum_k y_ik * b_ik <= group cap      (institution-set)
               y_ik in {0, 1};  y_ik = 0 where b_ik is not verified feasible

Concentration caps are institution-set constraints, kept separate from CRI's financial
estimates. Every selected allocation is re-evaluated independently by the opportunity's own
functions (and an optional ``verify`` callback); a mismatch is reported, never hidden.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp


@dataclass(frozen=True)
class Opportunity:
    ref: str
    group: str                         # sector / market for institution-set concentration limits
    max_balance: float                 # largest verified exposure, after institutional limits
    profit: Callable[[float], float]   # the institution's objective at amount B (any shape)
    borrower: str | None = None        # economic borrower (connected parties aggregate); default: ref
    feasible: Callable[[float], bool] | None = None   # verified feasibility at B (non-monotone allowed)
    amounts: tuple[float, ...] | None = None          # evaluated amounts (default: a uniform grid)


def allocate(opps: Sequence[Opportunity], total_capital: float, max_share_per_borrower: float = 1.0,
             max_share_per_group: dict[str, float] | None = None, steps: int = 40,
             verify: Callable[[Opportunity, float], dict[str, Any]] | None = None) -> dict[str, Any]:
    cols: list[tuple[int, float, float]] = []   # (opportunity, amount, objective)
    skipped: dict[str, int] = {}
    for i, o in enumerate(opps):
        if o.max_balance <= 0:
            continue
        grid = (np.array(sorted({float(a) for a in o.amounts if 0 < a <= o.max_balance + 1e-9}))
                if o.amounts else np.linspace(0.0, o.max_balance, steps + 1)[1:])
        for b in grid:
            if o.feasible is not None and not o.feasible(float(b)):
                skipped[o.ref] = skipped.get(o.ref, 0) + 1
                continue
            cols.append((i, float(b), float(o.profit(float(b)))))
    if not cols:
        return {"allocations": {o.ref: 0.0 for o in opps}, "total": 0.0, "profit": 0.0, "status": "no capacity",
                "method": "milp"}
    n = len(cols)
    amt = np.array([c[1] for c in cols])
    obj = np.array([c[2] for c in cols])
    rows, lo, hi = [], [], []
    for i in range(len(opps)):
        r = np.array([1.0 if c[0] == i else 0.0 for c in cols])
        if r.any():
            rows.append(r)
            lo.append(0.0)
            hi.append(1.0)
    rows.append(amt)
    lo.append(0.0)
    hi.append(float(total_capital))
    borrowers = sorted({(o.borrower or o.ref) for o in opps})
    for e in borrowers:
        r = np.array([a if (opps[c[0]].borrower or opps[c[0]].ref) == e else 0.0 for c, a in zip(cols, amt)])
        if r.any():
            rows.append(r)
            lo.append(0.0)
            hi.append(max_share_per_borrower * total_capital)
    for g, share in (max_share_per_group or {}).items():
        r = np.array([a if opps[c[0]].group == g else 0.0 for c, a in zip(cols, amt)])
        if r.any():
            rows.append(r)
            lo.append(0.0)
            hi.append(share * total_capital)
    res = milp(-obj, constraints=LinearConstraint(np.vstack(rows), np.array(lo), np.array(hi)),
               integrality=np.ones(n), bounds=Bounds(0, 1))
    if not res.success:
        return {"status": str(res.message), "allocations": {}, "total": 0.0, "profit": 0.0, "method": "milp"}
    x = np.round(res.x).astype(int)
    alloc = {o.ref: 0.0 for o in opps}
    for c, xi in zip(cols, x):
        if xi:
            alloc[opps[c[0]].ref] += c[1]
    # Independent re-evaluation of every selected allocation at its actual amount.
    checks: dict[str, Any] = {}
    reported = float(-res.fun)
    actual = 0.0
    for o in opps:
        b = alloc[o.ref]
        if b <= 0:
            continue
        p = float(o.profit(b))
        actual += p
        ck: dict[str, Any] = {"amount": b, "objective": p,
                              "feasible": (None if o.feasible is None else bool(o.feasible(b)))}
        if verify is not None:
            ck["verification"] = verify(o, b)
        checks[o.ref] = ck
    by_borrower: dict[str, float] = {}
    for o in opps:
        e = o.borrower or o.ref
        by_borrower[e] = by_borrower.get(e, 0.0) + alloc[o.ref]
    return {"status": "optimal", "method": "milp (one verified amount per opportunity; no concavity assumed)",
            "allocations": alloc, "total": float(sum(alloc.values())), "profit": actual,
            "profit_reported_by_solver": reported, "reevaluation_mismatch": abs(actual - reported),
            "unused_capital": float(total_capital - sum(alloc.values())), "by_economic_borrower": by_borrower,
            "independent_checks": checks, "infeasible_amounts_excluded": skipped}
