"""Integrated loan lifecycle on common scenario paths (RC2 v0.3).

One loan per path, session by session, vectorised across paths:

1. Interest (and periodic fees) accrue on principal plus capitalised amounts, by calendar
   days. Prepaid interest covers the term. After maturity interest continues at the
   contract rate (no default-rate uplift; inventory A-20).
2. At each period boundary within the term: capitalised contracts capitalise accrued
   interest; serviced contracts are paid, or missed with the borrower scenario's
   probability (a missed payment is capitalised as arrears); linear amortisation is paid
   or missed with the same draw.
3. Proceeds of recovery sales settle ``settle`` sessions after the sale and are applied
   through the waterfall (accrued, arrears, principal); any surplus goes to the borrower.
4. At maturity an open loan is repaid, refinanced, partly paid down and refinanced, or
   defaults (borrower scenario). Refinancing is granted only if the loan is not in breach.
   Default leads to recovery after grace, including loans that never had a margin call.
5. Monitoring (every ``monitor_every`` sessions within the term):
   * ``cri``: margin call when the obligation exceeds the recoverable obligation after
     grace at the current state (``RecoverySurface``); immediate recovery, without
     waiting for grace, when it exceeds the recoverable obligation without grace;
   * ``conventional``: margin call when obligation / market value exceeds the
     maintenance LTV; recovery after grace;
   * ``none``: no monitoring (the counterfactual used to classify interventions).
6. At the end of grace the borrower cures fully, partly, or not at all (scenario). A cure
   pays the obligation down to the restoration target. Without a full cure the lender
   recovers: ``selective`` sells only what is needed to restore the target and the loan
   continues; ``sell_all`` sells the collateral and closes the loan. Repeated breaches
   are new calls.
7. Losses are the obligation left when the collateral is exhausted, written off at
   closure. Everything is reconciled: principal = principal received + principal written
   off; interest accrued = interest received + interest written off (checked per path).

Borrower behaviour cannot be estimated from market data: it is a stated conditional
scenario (``Borrower``) and every result depends on it explicitly.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from app.liquidation.planning import calendar_days
from app.rc2.contract import ContractTerms
from app.rc2.v3.recovery import RecoverySurface
from app.rc2.v3.scenarios import Instrument, Scenarios


@dataclass(frozen=True)
class Borrower:
    """Conditional borrower scenario (not estimated: no borrower data is available)."""
    p_miss_payment: float = 0.02
    p_cure_full: float = 0.5
    p_cure_partial: float = 0.2
    partial_fraction: float = 0.5
    p_repay_maturity: float = 0.6
    p_refinance_maturity: float = 0.25
    p_paydown_refinance: float = 0.1
    paydown_fraction: float = 0.3
    label: str = "base scenario (unvalidated)"


@dataclass(frozen=True)
class Policy:
    monitoring: str = "cri"            # cri | conventional | none
    recovery: str = "selective"        # selective | sell_all
    maintenance_ltv: float = 0.75      # conventional monitoring
    restore_ltv: float | None = None   # conventional restoration target (default: origination LTV)
    restore_ratio: float = 0.9         # cri: restore obligation to this share of recoverable value
    monitor_every: int = 1
    immediate_threshold: bool = True   # cri: act without grace when recoverability without grace is breached


@dataclass(frozen=True)
class Economics:
    """Institution inputs for profitability (illustrative defaults, not approved)."""
    funding_rate: float = 0.0
    servicing_rate: float = 0.0025     # annual, on outstanding principal
    recovery_cost_rate: float = 0.005  # on recovery proceeds applied to the lender's claim
    label: str = "illustrative (not approved)"


@dataclass
class LifecycleResult:
    obligation: float
    collateral_value: float
    term_sessions: int
    paths: int
    loss: np.ndarray
    interest_received: np.ndarray
    principal_received: np.ndarray
    fees_received: np.ndarray
    funding_cost: np.ndarray
    servicing_cost: np.ndarray
    recovery_cost: np.ndarray
    calls: np.ndarray
    cures_full: np.ndarray
    cures_partial: np.ndarray
    recoveries: np.ndarray
    sold_gross: np.ndarray
    sold_net: np.ndarray
    excess_sold: np.ndarray
    restricted_sessions: np.ndarray
    retained_value: np.ndarray
    maturity_outcome: np.ndarray       # 0 repaid 1 refinanced 2 paydown+refi 3 default 4 closed before 9 open
    missed_payments: np.ndarray
    unresolved: np.ndarray
    reconciliation_error: float
    cash_disbursed: float
    details: dict[str, Any] = field(default_factory=dict)

    def summary(self, alpha: float = 0.99, baseline_loss: np.ndarray | None = None) -> dict[str, Any]:
        b = self.obligation
        ls = self.loss / max(b, 1e-12)
        k = max(1, int(np.ceil((1 - alpha) * ls.size)))
        es = float(np.sort(ls)[-k:].mean())
        years = self.term_sessions / 252.0
        income = self.interest_received + self.fees_received
        net = income + self.principal_received - b + 0.0      # receipts over principal, after losses
        profit = income - self.loss - self.funding_cost - self.servicing_cost - self.recovery_cost \
            + (self.principal_received + self.loss - b)          # identically zero for reconciled paths
        el = float(ls.mean())
        ec = max(es - el, 0.0) * b
        out = {
            "obligation": b, "cash_disbursed": self.cash_disbursed, "ltv": b / max(self.collateral_value, 1e-12),
            "expected_loss_lifetime": el, "expected_loss_annualised": el / max(years, 1e-9),
            "expected_loss_se": float(ls.std(ddof=1) / np.sqrt(max(1, ls.size))) if ls.size > 1 else None,
            "paths_with_loss": int((self.loss > 1e-9).sum()),
            "loss_es": es, "loss_es_alpha": alpha, "p_loss": float((self.loss > 1e-9).mean()),
            "unexpected_loss_capital": ec,
            "interest_income": float(self.interest_received.mean()), "fee_income": float(self.fees_received.mean()),
            "funding_cost": float(self.funding_cost.mean()), "servicing_cost": float(self.servicing_cost.mean()),
            "recovery_cost": float(self.recovery_cost.mean()), "expected_credit_loss": float(self.loss.mean()),
            "net_income": float(profit.mean()),
            "return_on_capital_annualised": (float(profit.mean()) / ec / max(years, 1e-9)) if ec > 0 else None,
            "p_margin_call": float((self.calls > 0).mean()), "mean_calls": float(self.calls.mean()),
            "p_repeated_call": float((self.calls > 1).mean()), "p_recovery": float((self.recoveries > 0).mean()),
            "borrower_execution_cost": float((self.sold_gross - self.sold_net).mean()),
            "excess_collateral_sold": float(self.excess_sold.mean()),
            "restricted_sessions_mean": float(self.restricted_sessions.mean()),
            "retained_collateral_value": float(self.retained_value.mean()),
            "missed_payments_mean": float(self.missed_payments.mean()),
            "maturity": {k: float((self.maturity_outcome == v).mean()) for k, v in
                         (("repaid", 0), ("refinanced", 1), ("paydown_refinanced", 2), ("default", 3),
                          ("closed_before_maturity", 4), ("open_at_horizon", 9))},
            "unresolved_paths": int(self.unresolved.sum()), "reconciliation_max_error": self.reconciliation_error,
            "paths": self.paths, "receipts_over_principal": float(net.mean())}
        lb = self.details.get("loss_by_cause")
        if lb is not None:
            tot = max(float(lb.sum()), 1e-12)
            out["loss_share_by_cause"] = {k: float(lb[:, i].sum()) / tot for i, k in
                                          ((1, "failed_cure_recovery"), (2, "immediate_action_recovery"),
                                           (3, "maturity_default"), (4, "unresolved_at_horizon"), (0, "other"))}
            out["p_sale_window_capped"] = float(self.details["sale_window_capped"].mean())
        if baseline_loss is not None:
            called = self.calls > 0
            avoid = called & (baseline_loss <= 1e-9)
            out["p_avoidable_intervention"] = float(avoid.mean())
            out["p_necessary_intervention"] = float((called & (baseline_loss > 1e-9)).mean())
            out["share_of_calls_avoidable"] = float(avoid.sum()) / max(1.0, float(called.sum()))
        return out


def run(sc: Scenarios, ins: list[Instrument], qty: np.ndarray, cash0: float, obligation: float, c: ContractTerms,
        borrower: Borrower, policy: Policy, econ: Economics, settle: int, impact_k: float,
        surf_mc: RecoverySurface | None, surf_now: RecoverySurface | None, sigma0: np.ndarray,
        draws: dict[str, np.ndarray], max_sale_sessions: int = 120) -> LifecycleResult:
    m, hp1, n = sc.level.shape
    H = hp1 - 1
    T = min(c.tenor_sessions, H)
    price0 = np.array([i.price for i in ins])
    extra = np.array([i.extra_cost for i in ins])
    part = np.array([i.participation for i in ins])
    mu = np.array([i.vol.mu for i in ins])
    sdx = np.array(surf_mc.meta["sd_x"]) if surf_mc is not None else np.ones(n)
    v0 = float(qty @ price0) + cash0
    B = float(obligation)
    fee = c.upfront_fee_rate * B
    prepaid = c.annual_rate * c.tenor_days / 365.0 * B if c.interest_treatment == "prepaid" else 0.0
    principal0 = B
    disbursed = B - (fee if c.fee_financed else 0.0) - prepaid
    P = np.full(m, principal0)
    A = np.zeros(m)
    C = np.zeros(m)
    q = np.broadcast_to(qty.astype(float), (m, n)).copy()
    cash = np.full(m, float(cash0))
    status = np.zeros(m, dtype=int)                 # 0 perf, 1 call, 2 selective order, 3 full recovery, 9 closed
    call_t = np.full(m, -1)
    order_target = np.zeros(m)
    order_start = np.zeros(m, dtype=int)
    order_got = np.zeros(m)
    order_full = np.zeros(m, dtype=bool)
    last_sale = np.full(m, -10**6)
    pend = np.zeros((m, H + settle + 3))
    interest_rcv = np.zeros(m)
    fees_rcv = np.full(m, 0.0 if c.fee_financed else fee) + prepaid
    principal_rcv = np.zeros(m)
    interest_accrued = np.zeros(m)
    interest_wo = np.zeros(m)
    principal_wo = np.zeros(m)
    loss = np.zeros(m)
    funding = np.zeros(m)
    servicing = np.zeros(m)
    rec_cost = np.zeros(m)
    calls = np.zeros(m, dtype=int)
    cures_f = np.zeros(m, dtype=int)
    cures_p = np.zeros(m, dtype=int)
    recoveries = np.zeros(m, dtype=int)
    sold_g = np.zeros(m)
    sold_n = np.zeros(m)
    excess = np.zeros(m)
    restricted = np.zeros(m, dtype=int)
    returned = np.zeros(m)
    mat = np.full(m, 9)
    missed = np.zeros(m, dtype=int)
    k_call = np.zeros(m, dtype=int)
    cause = np.zeros(m, dtype=int)                  # 1 failed cure, 2 immediate action, 3 maturity default
    loss_by = np.zeros((m, 5))                      # by cause; 4 = unresolved at the horizon
    capped = np.zeros(m, dtype=bool)
    u_pay, u_call, u_mat = draws["pay"], draws["call"], draws["mat"]
    period = float(c.accrual_period_days)
    n_periods = max(1, int(np.ceil(c.tenor_days / period)))
    amort = principal0 / n_periods if c.amortisation == "linear" else 0.0
    rate = c.annual_rate + c.periodic_fee_rate
    delay = int(c.liquidation_delay_sessions)
    if c.fee_financed:
        # The financed fee is part of principal; it is fee income only when it is repaid.
        fee_share = fee / max(principal0, 1e-12)
    else:
        fee_share = 0.0
    rows = np.arange(m)

    def debt() -> np.ndarray:
        return P + A + C

    def pay(amount: np.ndarray, mask: np.ndarray) -> np.ndarray:
        """Waterfall: accrued, arrears (both interest), then principal. Returns surplus."""
        amt = np.where(mask, np.maximum(amount, 0.0), 0.0)
        x = np.minimum(amt, A)
        A[:] -= x
        interest_rcv[:] += x
        amt = amt - x
        x = np.minimum(amt, C)
        C[:] -= x
        interest_rcv[:] += x
        amt = amt - x
        x = np.minimum(amt, P)
        P[:] -= x
        principal_rcv[:] += x * (1 - fee_share)
        fees_rcv[:] += x * fee_share
        return amt - x

    def state_value(t: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        px = price0 * sc.level[:, t]
        val = q * px
        V = val.sum(axis=1)
        w = val / np.maximum(V, 1e-12)[:, None]
        s = (w * sc.sigma[:, t] / np.maximum(np.asarray(sigma0, dtype=float), 1e-12)).sum(axis=1)
        dx = (w * (sc.x[:, t] - mu) / np.maximum(sdx, 1e-9)).sum(axis=1)
        sus = (w * sc.susp[:, t]).sum(axis=1)
        qs = (q / np.maximum(qty, 1e-12)).min(axis=1) if n else np.zeros(m)
        return V, s, dx, np.vstack([sus, qs])

    def recoverable(surf: RecoverySurface, V: np.ndarray, s: np.ndarray, dx: np.ndarray, extra_st: np.ndarray
                    ) -> np.ndarray:
        return cash + V * surf(s, dx, extra_st[1], extra_st[0])

    for t in range(1, H + 1):
        open_ = status != 9
        d0, d1 = calendar_days(t - 1), calendar_days(t)
        dt = d1 - d0
        in_term = t <= T
        covered = c.interest_treatment == "prepaid" and in_term
        r_eff = c.periodic_fee_rate if covered else rate
        base = P + C
        acc = np.where(open_, base * r_eff * dt / 365.0, 0.0)
        A += acc
        interest_accrued += acc
        funding += np.where(open_, P * econ.funding_rate * dt / 365.0, 0.0)
        servicing += np.where(open_ & in_term, P * econ.servicing_rate * dt / 365.0, 0.0)
        boundary = in_term and int(d1 // period) > int(d0 // period)
        if boundary:
            k = min(int(d1 // period) - 1, u_pay.shape[1] - 1)
            perf = open_ & (status <= 1)
            pays = perf & (u_pay[:, k] >= borrower.p_miss_payment)
            if c.interest_treatment == "capitalised":
                C += np.where(open_, A, 0.0)
                A[:] = np.where(open_, 0.0, A)
            elif c.interest_treatment == "serviced":
                due = np.where(pays, A, 0.0)
                pay(due, pays)
                miss_m = perf & ~pays
                C += np.where(miss_m, A, 0.0)
                A[:] = np.where(miss_m, 0.0, A)
                missed += miss_m
            if amort > 0:
                pay(np.where(pays, np.minimum(amort, P), 0.0), pays)
                if c.interest_treatment != "serviced":
                    missed += perf & ~pays
        # Settlement of recovery proceeds.
        arriving = pend[:, t]
        if arriving.any():
            surplus = pay(arriving, arriving > 0)
            returned += surplus
            excess += surplus                    # sold beyond what the obligation needed
            # The lender's recovery cost is on the amount it recovers against its claim, not on
            # surplus sold for (and returned to) the borrower.
            rec_cost += (arriving - surplus) * econ.recovery_cost_rate
        # Close loans fully repaid.
        repaid = open_ & (debt() <= 1e-9) & (status != 1)
        if repaid.any():
            val = (q * price0 * sc.level[:, t]).sum(axis=1)
            returned += np.where(repaid, val + cash, 0.0)
            q[repaid] = 0.0
            cash[repaid] = 0.0
            mat = np.where(repaid & (mat == 9) & (t < T), 4, mat)
            status = np.where(repaid, 9, status)
        open_ = status != 9
        V, s, dx, ext = state_value(t)
        Ob = debt()
        # Maturity.
        if t >= T:
            at = open_ & (status <= 1) & (mat == 9)
            um = u_mat
            breach_m = (Ob > (recoverable(surf_mc, V, s, dx, ext) if (policy.monitoring == "cri" and surf_mc)
                              else policy.maintenance_ltv * (V + cash)))
            rep = at & (um < borrower.p_repay_maturity)
            refi = at & ~rep & (um < borrower.p_repay_maturity + borrower.p_refinance_maturity) & ~breach_m
            pdr = at & ~rep & ~refi & (um < borrower.p_repay_maturity + borrower.p_refinance_maturity
                                       + borrower.p_paydown_refinance) & ~breach_m
            dflt = at & ~rep & ~refi & ~pdr
            for msk, code in ((rep, 0), (refi, 1), (pdr, 2)):
                if msk.any():
                    if code == 2:
                        pay(Ob * borrower.paydown_fraction, msk)
                    pay(debt(), msk)              # repaid, or repaid by the refinancing lender
                    returned += np.where(msk, V + cash, 0.0)
                    q[msk] = 0.0
                    cash[msk] = 0.0
                    mat = np.where(msk, code, mat)
                    status = np.where(msk, 9, status)
            if dflt.any():
                # Maturity default: recover the obligation. Selective recovery sells what the
                # obligation needs (plus the stressed execution allowance in the order loop);
                # sell_all liquidates the collateral.
                full_m = policy.recovery == "sell_all"
                mat = np.where(dflt, 3, mat)
                status = np.where(dflt, 3, status)       # closes when the order completes
                order_full[:] = np.where(dflt, full_m, order_full)
                order_target[:] = np.where(dflt, np.inf if full_m else np.maximum(0.0, Ob - cash) * MATURITY_SALE_BUFFER,
                                           order_target)
                order_got[:] = np.where(dflt, 0.0, order_got)
                order_start[:] = np.where(dflt, t + c.margin_call_grace_sessions + delay, order_start)
                recoveries += dflt
                cause[:] = np.where(dflt, 3, cause)
            open_ = status != 9
        # Monitoring and immediate action.
        if in_term and policy.monitoring != "none" and t % max(1, policy.monitor_every) == 0:
            if policy.monitoring == "cri" and surf_mc is not None:
                thr = recoverable(surf_mc, V, s, dx, ext)
                now_thr = recoverable(surf_now, V, s, dx, ext) if (surf_now is not None and policy.immediate_threshold) \
                    else np.full(m, -np.inf)
            else:
                thr = policy.maintenance_ltv * (V + cash)
                now_thr = np.full(m, -np.inf)
            new_call = open_ & (status == 0) & (Ob > thr)
            calls += new_call
            call_t = np.where(new_call, t, call_t)
            status = np.where(new_call, 1, status)
            urgent = open_ & (status == 1) & (Ob > now_thr) & (now_thr > -np.inf)
            if urgent.any():
                tgt = _restore_target(policy, Ob, V, cash, thr, B / v0)
                _start_order(urgent, tgt, t + 1 + delay, policy, order_target, order_start, order_got, order_full)
                status = np.where(urgent, 3 if policy.recovery == "sell_all" else 2, status)
                recoveries += urgent
                cause[:] = np.where(urgent, 2, cause)
        # End of grace: cure or recovery.
        due_c = open_ & (status == 1) & (t >= call_t + c.margin_call_grace_sessions)
        if due_c.any():
            kk = np.minimum(k_call, u_call.shape[1] - 1)
            uc = u_call[rows, kk]
            k_call += due_c
            if policy.monitoring == "cri" and surf_mc is not None:
                thr = recoverable(surf_mc, V, s, dx, ext)
            else:
                thr = policy.maintenance_ltv * (V + cash)
            tgt_debt = np.where(policy.monitoring == "cri", policy.restore_ratio * thr,
                                (policy.restore_ltv or B / v0) * (V + cash))
            need = np.maximum(0.0, Ob - tgt_debt)
            full = due_c & (uc < borrower.p_cure_full)
            partial = due_c & ~full & (uc < borrower.p_cure_full + borrower.p_cure_partial)
            pay(need, full)
            pay(need * borrower.partial_fraction, partial)
            cures_f += full
            cures_p += partial
            status = np.where(full, 0, status)
            Ob = debt()
            still = due_c & ~full & (Ob > tgt_debt + 1e-9)
            back = due_c & ~full & ~still
            status = np.where(back, 0, status)
            if still.any():
                tgt = np.maximum(0.0, Ob - tgt_debt)
                _start_order(still, tgt, t + 1 + delay, policy, order_target, order_start, order_got, order_full)
                status = np.where(still, 3 if policy.recovery == "sell_all" else 2, status)
                recoveries += still
                cause[:] = np.where(still, 1, cause)
        # Recovery sales.
        selling = (status >= 2) & (status != 9) & (t >= order_start) & (order_got < order_target - 1e-9) \
            & (q.sum(axis=1) > 1e-12)
        if selling.any():
            vol = sc.volume[:, t]
            capq = np.where(selling[:, None], np.minimum(q, part * vol), 0.0)
            frac = np.where(vol > 0, capq / np.maximum(vol, 1e-12), 0.0)
            px = price0 * sc.level[:, t]
            net = px * np.maximum(0.0, 1 - extra - impact_k * sc.sigma[:, t] * np.sqrt(frac))
            val = (capq * net).sum(axis=1)
            needv = order_target - order_got
            scale = np.ones_like(val)
            over = val > needv
            scale[over] = np.where(val[over] > 0, np.maximum(needv[over], 0.0) / np.maximum(val[over], 1e-300), 0.0)
            capq *= scale[:, None]
            netv = (capq * net).sum(axis=1)
            grossv = (capq * px).sum(axis=1)
            q -= capq
            order_got += netv
            sold_g += grossv
            sold_n += netv
            pend[:, min(t + settle, pend.shape[1] - 1)] += netv
            last_sale = np.where(netv > 0, t, last_sale)
        # Order completion after settlement.
        done_sel = (status >= 2) & (status != 9) & ((order_got >= order_target - 1e-9) | (q.sum(axis=1) <= 1e-12)
                                                    | (t >= order_start + max_sale_sessions)) & (t >= last_sale + settle)
        if done_sel.any():
            Ob = debt()
            exhausted = q.sum(axis=1) <= 1e-12
            # A selective maturity-default order whose proceeds fell short of the obligation
            # (interest accrued during the sale) is topped up while collateral and window remain.
            topup = done_sel & (status == 3) & ~order_full & ~exhausted & (Ob > cash + 1e-9) \
                & (t < order_start + max_sale_sessions)
            order_target[:] = np.where(topup, order_got + (Ob - cash) * MATURITY_SALE_BUFFER, order_target)
            done_sel = done_sel & ~topup
            close = done_sel & (order_full | exhausted | (status == 3) | (t >= order_start + max_sale_sessions))
            # Selective orders that completed return the loan to performing.
            resume = done_sel & ~close
            status = np.where(resume, 0, status)
            if close.any():
                # Remaining collateral after a full recovery covers any remaining debt in kind; the
                # rest is returned. A remaining obligation with no collateral is written off.
                # Pledged cash is applied to the obligation first. Collateral unsold within the
                # sale window has no recovery value (A-12): any obligation left is written off.
                used = np.where(close, np.minimum(cash, debt()), 0.0)
                pay(used, close)
                cash[:] = cash - used
                Ob = debt()
                wo = close & (Ob > 1e-9)
                interest_wo += np.where(wo, A + C, 0.0)
                principal_wo += np.where(wo, P, 0.0)
                loss += np.where(wo, Ob, 0.0)
                loss_by[np.arange(m), np.clip(cause, 0, 4)] += np.where(wo, Ob, 0.0)
                capped |= wo & ~exhausted
                A[:] = np.where(wo, 0.0, A)
                C[:] = np.where(wo, 0.0, C)
                P[:] = np.where(wo, 0.0, P)
                left = close & ~exhausted & ~wo
                Vl = (q * price0 * sc.level[:, t]).sum(axis=1)
                returned += np.where(close, np.where(left, Vl, 0.0) + cash, 0.0)
                q[close] = 0.0
                cash[close] = 0.0
                mat = np.where(close & (mat == 9), 4, mat)
                status = np.where(close, 9, status)
        restricted += (status >= 1) & (status != 9)
    # Horizon: anything still open is unresolved; value it conservatively (no recovery value
    # for collateral still held, pending proceeds applied) and flag it.
    unresolved = status != 9
    if unresolved.any():
        tail = pend[:, H + 1:].sum(axis=1)
        pay(tail, unresolved)
        used = np.where(unresolved, np.minimum(cash, debt()), 0.0)
        pay(used, unresolved)
        cash[:] = cash - used
        Ob = debt()
        interest_wo += np.where(unresolved, A + C, 0.0)
        principal_wo += np.where(unresolved, P, 0.0)
        loss += np.where(unresolved, Ob, 0.0)
        loss_by[:, 4] += np.where(unresolved, Ob, 0.0)
        Vh = (q * price0 * sc.level[:, H]).sum(axis=1)
        returned += np.where(unresolved, Vh, 0.0)
    rec_p = np.abs(principal0 * (1 - fee_share) - principal_rcv - principal_wo * (1 - fee_share))
    rec_i = np.abs(interest_accrued - interest_rcv - interest_wo - np.where(unresolved, 0.0, A + C))
    recon = float(max(rec_p.max(), rec_i.max()) / max(principal0, 1e-12)) if m else 0.0
    return LifecycleResult(B, v0, T, m, loss, interest_rcv, principal_rcv, fees_rcv, funding, servicing, rec_cost,
                           calls, cures_f, cures_p, recoveries, sold_g, sold_n, excess, restricted, returned, mat,
                           missed, unresolved, recon, disbursed,
                           {"policy": asdict(policy), "borrower": asdict(borrower), "economics": asdict(econ),
                            "loss_by_cause": loss_by, "sale_window_capped": capped})


def _restore_target(policy: Policy, Ob: np.ndarray, V: np.ndarray, cash: np.ndarray, thr: np.ndarray,
                    ltv0: float) -> np.ndarray:
    if policy.monitoring == "cri":
        return np.maximum(0.0, Ob - policy.restore_ratio * thr)
    return np.maximum(0.0, Ob - (policy.restore_ltv or ltv0) * (V + cash))


# Selective maturity-default sales aim 1% above the obligation so interest accruing until
# settlement is covered; any surplus is returned to the borrower (A-34).
MATURITY_SALE_BUFFER = 1.01


def _start_order(mask: np.ndarray, target: np.ndarray, start: int, policy: Policy, order_target: np.ndarray,
                 order_start: np.ndarray, order_got: np.ndarray, order_full: np.ndarray) -> None:
    full = policy.recovery == "sell_all"
    order_target[:] = np.where(mask, np.inf if full else target, order_target)
    order_start[:] = np.where(mask, start, order_start)
    order_got[:] = np.where(mask, 0.0, order_got)
    order_full[:] = np.where(mask, full, order_full)


def draws_for(m: int, seed: int, periods: int = 130, calls: int = 64) -> dict[str, np.ndarray]:
    """Common borrower draws (identical across exposures and policies)."""
    rng = np.random.default_rng(seed)
    return {"pay": rng.random((m, periods)), "call": rng.random((m, calls)), "mat": rng.random(m)}
