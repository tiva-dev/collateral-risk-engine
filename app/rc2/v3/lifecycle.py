"""Integrated loan lifecycle on common scenario paths (RC2 v0.3.1).

One loan per path, session by session, vectorised across paths.

**Approved CRI policy (founder decisions, PR #70 comments 7253783151 and 7253909143).**
Monitoring uses recoverability surfaces ``R_d``: the obligation recoverable (expected
shortfall at the institution's confidence, net of costs and of debt growth to settlement)
if a recovery of the whole collateral started ``d`` sessions after now. These extend the
validated immediate-versus-grace comparison to alternative feasible action times. With
``g`` the contractual grace, ``L`` the execution latency and ``m`` the monitoring interval:

====================  ==================================================  ======================
Stage                 Condition (obligation ``Ob``, current state)        Effect
====================  ==================================================  ======================
0 performing          ``Ob <= R_{g+L+H_w}``                               none
1 warning / restrict  ``Ob`` above the origination capacity recalculated   new draws restricted,
                      at the current state (capacity x R_now / R_origin);  advisory warning
                      without a capacity, ``Ob > R_{g+L+H_w}``
2 escalated advisory  ``Ob > R_{g+L+lead}``: a formal call becomes          advisory with time
                      necessary within ``lead`` sessions (the approved     to call / recovery
                      first-week horizon) if conditions persist
3 formal call         ``Ob > R_{g+L+m}``: waiting until the next          external repayment or
                      observation would leave the call-plus-grace          collateral requested
                      recovery inadequate
4 recovery            at grace end without sufficient cure and still in    collateral-funded
                      breach, or urgently (``Ob > R_{g_rem+L}``) when the  restoration or full
                      contract grants immediate authority                  recovery
====================  ==================================================  ======================

Transitions are reversible and re-evaluated at every observation. An open call is
cancelled when the obligation is back at or below the restoration level; it escalates to
urgent recovery when waiting the rest of the grace is unsafe. A call never forces a sale
merely because its timer expired: at grace end the lender sells only if the obligation is
still above the call level. The safe waiting duration (largest delay on the surface grid
whose recovery still covers the obligation) is reported. Nothing restores a loan to a new
origination LTV: the restoration level is the obligation at which the escalated advisory
clears (``restore_to``), evaluated on the residual collateral.

**Recovery semantics (unified planner, ADR-007/008; selective workout, PR #59 and #65).**
A collateral-funded restoration is sized on the *post-sale, post-settlement* state: the
sale fraction ``f`` (pro rata, each instrument capped at what sells within
``SELECTIVE_TARGET_SESSIONS`` at the participation cap) is the smallest for which

    Ob + I(f) - N(f) <= cash + V(1-f) * S_restore(state of the residual holdings)

with ``N`` the buffered expected net proceeds (half-spread, stressed cost, impact, and the
validated price-risk buffer 1.645 sigma sqrt(days), floor 2%, cap 50%) and ``I`` the interest
to settlement. If even the capped sale cannot restore the loan, it moves to full recovery.
Orders are quantities per instrument; fills are limited by participation in simulated
executable volume; proceeds settle on the point-in-time cycle. Orders are topped up when
the market moves against them (re-planning on the residual after open orders and pending
proceeds). Filling an order never implies restoration: after the last fill settles the
residual state is verified; if it is not restored the loan moves to full recovery (no
chasing a shrinking capacity). Full recovery sells what repays the obligation in full
(``selective``) or everything (``sell_all``). Collateral unsold when the execution window
ends is reported, the residual claim is written off (inventory A-12) and the unsold
collateral is reconciled separately (held by the lender, not counted as recovered).

**Comparators (labelled, never substituted for the selected policy).** ``cri_fixed_grace``:
the v0.3 rule (call when ``Ob > R_{g+L}``, recovery at grace end) with the corrected
planner. ``conventional``: call at a maintenance LTV, restoration to ``restore_ltv``, with
the corrected planner. ``none``: no monitoring (the retrospective counterfactual used to
classify interventions as avoidable; never a decision-time quantity).

Cash flows: interest accrues on calendar days and capitalises or is serviced at
contractual period boundaries; a missed payment is capitalised as arrears; maturity
outcomes respect ``refinancing_allowed``. Everything reconciles per path. Borrower
behaviour is a stated conditional scenario (``Borrower``), never estimated.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from app.liquidation.planning import calendar_days
from app.rc2.contract import ContractTerms
from app.rc2.v3.recovery import RecoverySurface
from app.rc2.v3.scenarios import Instrument, Scenarios

SELECTIVE_TARGET_SESSIONS = 10      # PR #65: only what sells within 10 sessions counts towards the need
PRICE_RISK_Z = 1.645                # validated selective buffer (app/candidate/lifecycle.py)
BUFFER_FLOOR, BUFFER_CAP = 0.02, 0.5
HORIZONS = {"5_sessions": 5, "1_month": 21, "3_months": 63, "6_months": 126, "12_months": 252}
EVENTS = ("warning", "escalation", "formal_call", "recovery_order", "first_sale", "full_recovery", "loss")


@dataclass(frozen=True)
class Borrower:
    """Conditional borrower scenario (not estimated: no borrower data is available).

    Per formal call reaching grace end: full cure with ``p_cure_full``, a partial cure of
    ``partial_fraction`` of the requested amount with ``p_cure_partial``. At maturity:
    repayment, refinancing and partial paydown with refinancing (the latter two only where
    the contract allows refinancing and the loan is not in breach)."""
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
    monitoring: str = "cri"             # cri | cri_fixed_grace | conventional | none
    recovery: str = "selective"         # selective | sell_all
    maintenance_ltv: float = 0.75       # conventional comparator only
    restore_ltv: float | None = None    # conventional comparator restoration (default origination LTV)
    restore_ratio: float = 0.9          # cri_fixed_grace comparator restoration (v0.3 rule)
    restore_to: str = "escalation_clear"  # cri: call_clear | escalation_clear | warning_clear
    monitor_every: int = 1
    escalation_lead: int = 5            # approved first-week horizon
    warning_horizon: int = 63
    immediate_threshold: bool = True    # urgent recovery where the contract grants immediate authority
    # Origination risk capacity of this loan (amount). When given, stage 1 (warning / restrict
    # new draws) is debt above the origination capacity recalculated at the current state,
    # i.e. scaled by current over initial recoverability. Advisory only: it changes no cash
    # flow, so it is set after the origination search. Without it, stage 1 uses the
    # recoverability after the warning horizon (stated fallback).
    origination_capacity: float | None = None
    # ATTRIBUTION ONLY (never a decision setting): reproduces the v0.3 defect, where the
    # external-cure amount was the collateral-sale target and a filled order returned the loan
    # to performing without verification. Used to measure how much of v0.3's low capacity it
    # caused (review #71 §2).
    legacy_v03_restoration: bool = False

    def delays(self, c: ContractTerms) -> dict[str, int]:
        g, L, m = int(c.margin_call_grace_sessions), int(c.liquidation_delay_sessions), max(1, self.monitor_every)
        return {"urgent": L, "call_and_grace": g + L, "next_observation": g + L + m,
                "escalation": g + L + self.escalation_lead, "warning": g + L + self.warning_horizon}


@dataclass(frozen=True)
class Economics:
    """Institution inputs for profitability (illustrative defaults, not approved)."""
    funding_rate: float = 0.0
    servicing_rate: float = 0.0025     # annual, on outstanding principal
    recovery_cost_rate: float = 0.005  # on recovery proceeds applied to the lender's claim
    label: str = "illustrative (not approved)"


def required_delays(policy: Policy, c: ContractTerms) -> list[int]:
    if policy.monitoring in ("conventional", "none"):
        return []
    d = policy.delays(c)
    if policy.monitoring == "cri_fixed_grace":
        return sorted({d["urgent"], d["call_and_grace"]})
    return sorted(set(d.values()))


@dataclass
class LifecycleResult:
    obligation: float
    collateral_value: float
    term_sessions: int
    paths: int
    loss: np.ndarray
    principal_loss: np.ndarray
    interest_fee_loss: np.ndarray
    interest_received: np.ndarray
    principal_received: np.ndarray
    fees_received: np.ndarray
    funding_cost: np.ndarray
    servicing_cost: np.ndarray
    recovery_cost: np.ndarray
    calls: np.ndarray
    warnings: np.ndarray
    escalations: np.ndarray
    cures_full: np.ndarray
    cures_partial: np.ndarray
    orders: np.ndarray
    sold_gross: np.ndarray
    sold_net: np.ndarray
    excess_sold: np.ndarray
    restricted_sessions: np.ndarray
    retained_value: np.ndarray
    unsold_at_window_end: np.ndarray
    maturity_outcome: np.ndarray       # 0 repaid 1 refinanced 2 paydown+refi 3 default 4 closed before 9 open
    missed_payments: np.ndarray
    unresolved: np.ndarray
    first: dict[str, np.ndarray]
    recovery_duration: np.ndarray
    restoration_failed: np.ndarray
    reconciliation_error: float
    cash_disbursed: float
    details: dict[str, Any] = field(default_factory=dict)

    def incidence(self) -> dict[str, Any]:
        T = self.term_sessions
        hz = {k: h for k, h in HORIZONS.items() if h <= T}
        hz["maturity"] = T
        out: dict[str, Any] = {}
        for ev in EVENTS:
            t = self.first[ev]
            hit = t >= 0
            row: dict[str, Any] = {k: float((hit & (t <= h)).mean()) for k, h in hz.items()}
            row["ever"] = float(hit.mean())
            row["paths_with_event"] = int(hit.sum())
            row["paths_without_event_censored"] = int((~hit).sum())
            if hit.sum():
                q = np.quantile(t[hit], [0.1, 0.5, 0.9])
                row["conditional_session_quantiles"] = {"p10": float(q[0]), "p50": float(q[1]), "p90": float(q[2])}
            se = np.sqrt(np.maximum(row["ever"] * (1 - row["ever"]), 0.0) / max(1, t.size))
            row["ever_se"] = float(se)
            out[ev] = row
        return out

    def summary(self, alpha: float = 0.99, baseline_loss: np.ndarray | None = None) -> dict[str, Any]:
        b = self.obligation
        ls = self.loss / max(b, 1e-12)
        k = max(1, int(np.ceil((1 - alpha) * ls.size)))
        es = float(np.sort(ls)[-k:].mean())
        years = self.term_sessions / 252.0
        income = self.interest_received + self.fees_received
        profit = income - self.loss - self.funding_cost - self.servicing_cost - self.recovery_cost \
            + (self.principal_received + self.loss - b)
        el = float(ls.mean())
        ec = max(es - el, 0.0) * b
        lossy = self.loss > 1e-9
        inc = self.incidence()
        out = {
            "obligation": b, "cash_disbursed": self.cash_disbursed, "ltv": b / max(self.collateral_value, 1e-12),
            "expected_loss_lifetime": el, "expected_loss_annualised": el / max(years, 1e-9),
            "expected_loss_se": float(ls.std(ddof=1) / np.sqrt(max(1, ls.size))) if ls.size > 1 else None,
            "expected_loss_currency": float(self.loss.mean()),
            "principal_loss_mean": float(self.principal_loss.mean()),
            "interest_fee_loss_mean": float(self.interest_fee_loss.mean()),
            "paths_with_loss": int(lossy.sum()),
            "loss_severity_given_loss": float(ls[lossy].mean()) if lossy.any() else None,
            "loss_es": es, "loss_es_alpha": alpha, "p_loss": float(lossy.mean()),
            "unexpected_loss_capital": ec,
            "interest_income": float(self.interest_received.mean()), "fee_income": float(self.fees_received.mean()),
            "funding_cost": float(self.funding_cost.mean()), "servicing_cost": float(self.servicing_cost.mean()),
            "recovery_cost": float(self.recovery_cost.mean()), "expected_credit_loss": float(self.loss.mean()),
            "net_income": float(profit.mean()),
            "return_on_capital_annualised": (float(profit.mean()) / ec / max(years, 1e-9)) if ec > 0 else None,
            "p_margin_call": inc["formal_call"]["ever"], "p_first_call_5_sessions": inc["formal_call"]["5_sessions"],
            "p_first_sale_5_sessions": inc["first_sale"]["5_sessions"],
            "p_warning": inc["warning"]["ever"], "p_escalation": inc["escalation"]["ever"],
            "mean_calls": float(self.calls.mean()), "p_repeated_call": float((self.calls > 1).mean()),
            "p_recovery": inc["recovery_order"]["ever"], "p_sale": inc["first_sale"]["ever"],
            "p_full_recovery": inc["full_recovery"]["ever"],
            "p_restoration_failed": float(self.restoration_failed.mean()),
            "mean_recovery_duration_sessions": (float(self.recovery_duration[self.recovery_duration >= 0].mean())
                                                if (self.recovery_duration >= 0).any() else None),
            "expected_sale_gross": float(self.sold_gross.mean()),
            "borrower_execution_cost": float((self.sold_gross - self.sold_net).mean()),
            "excess_collateral_sold": float(self.excess_sold.mean()),
            "restricted_sessions_mean": float(self.restricted_sessions.mean()),
            "retained_collateral_value": float(self.retained_value.mean()),
            "unsold_collateral_at_window_end": float(self.unsold_at_window_end.mean()),
            "missed_payments_mean": float(self.missed_payments.mean()),
            "maturity": {k: float((self.maturity_outcome == v).mean()) for k, v in
                         (("repaid", 0), ("refinanced", 1), ("paydown_refinanced", 2), ("default", 3),
                          ("closed_before_maturity", 4), ("open_at_horizon", 9))},
            "incidence": inc,
            "unresolved_paths": int(self.unresolved.sum()), "reconciliation_max_error": self.reconciliation_error,
            "paths": self.paths}
        lb = self.details.get("loss_by_cause")
        if lb is not None:
            tot = max(float(lb.sum()), 1e-12)
            out["loss_share_by_cause"] = {k: float(lb[:, i].sum()) / tot for i, k in
                                          ((1, "recovery_after_call"), (2, "urgent_recovery"),
                                           (3, "maturity_default"), (4, "unresolved_at_horizon"),
                                           (5, "restoration_failed_full_recovery"), (0, "other"))}
            out["p_sale_window_capped"] = float(self.details["sale_window_capped"].mean())
        if baseline_loss is not None:
            # Retrospective counterfactual (same path, no monitoring): never known at decision time.
            called = self.calls > 0
            avoid = called & (baseline_loss <= 1e-9)
            out["p_avoidable_intervention"] = float(avoid.mean())
            out["p_necessary_intervention"] = float((called & (baseline_loss > 1e-9)).mean())
            out["share_of_calls_avoidable"] = float(avoid.sum()) / max(1.0, float(called.sum()))
        return out


class _State:
    """Valuation of arbitrary holdings at session t (vectorised)."""

    def __init__(self, sc: Scenarios, ins: list[Instrument], qty0: np.ndarray, sigma0: np.ndarray,
                 sdx: np.ndarray) -> None:
        self.sc, self.qty0 = sc, np.maximum(qty0.astype(float), 1e-12)
        self.price0 = np.array([i.price for i in ins])
        self.sigma0 = np.maximum(np.asarray(sigma0, dtype=float), 1e-12)
        self.mu = np.array([i.vol.mu for i in ins])
        self.sdx = np.maximum(sdx, 1e-9)

    def __call__(self, t: int, q: np.ndarray, rows: np.ndarray | slice = slice(None)
                 ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        sc = self.sc
        px = self.price0 * sc.level[rows, t]
        val = q * px
        V = val.sum(axis=1)
        w = val / np.maximum(V, 1e-12)[:, None]
        s = (w * sc.sigma[rows, t] / self.sigma0).sum(axis=1)
        dx = (w * (sc.x[rows, t] - self.mu) / self.sdx).sum(axis=1)
        sus = (w * sc.susp[rows, t]).sum(axis=1)
        # Remaining liquidation burden: the largest remaining share of any instrument
        # (conservative for heterogeneous residuals; exact for pro-rata residuals).
        qs = (q / self.qty0).max(axis=1)
        return V, s, dx, sus, qs


def run(sc: Scenarios, ins: list[Instrument], qty: np.ndarray, cash0: float, obligation: float, c: ContractTerms,
        borrower: Borrower, policy: Policy, econ: Economics, settle: int, impact_k: float,
        surfaces: dict[int, RecoverySurface] | None, sigma0: np.ndarray, draws: dict[str, np.ndarray],
        max_sale_sessions: int = 120, trace_paths: list[int] | None = None,
        censor_at_horizon: bool = False, open_call_age: int | None = None) -> LifecycleResult:
    """``censor_at_horizon``: loans still open when the paths end are censored (historical
    replay with history ending before the loan resolved) rather than written off.
    ``open_call_age``: the loan starts with a formal call already open for this many sessions
    (monitoring of an existing call: its remaining grace and the borrower's response are
    modelled from now)."""
    surfaces = surfaces or {}
    need = required_delays(policy, c)
    missing = [d for d in need if d not in surfaces]
    if missing:
        raise ValueError(f"recovery surfaces missing for delays {missing}")
    m, hp1, n = sc.level.shape
    H = hp1 - 1
    # A replayed history shorter than the term must not bring maturity forward: loans still
    # open when it ends are censored.
    T = c.tenor_sessions if censor_at_horizon else min(c.tenor_sessions, H)
    price0 = np.array([i.price for i in ins])
    extra = np.array([i.extra_cost for i in ins])
    part = np.array([i.participation for i in ins])
    med = np.array([i.vol.median_volume for i in ins])
    rho = np.array([i.vol.rho for i in ins])
    mu = np.array([i.vol.mu for i in ins])
    any_s = next(iter(surfaces.values())) if surfaces else None
    sdx = np.array(any_s.meta["sd_x"]) if any_s is not None else np.ones(n)
    st = _State(sc, ins, qty, sigma0, sdx)
    v0 = float(qty @ price0) + cash0
    B = float(obligation)
    fee = c.upfront_fee_rate * B
    prepaid = c.annual_rate * c.tenor_days / 365.0 * B if c.interest_treatment == "prepaid" else 0.0
    principal0 = B
    disbursed = B - (fee if c.fee_financed else 0.0) - prepaid
    rate = c.annual_rate + c.periodic_fee_rate
    L = int(c.liquidation_delay_sessions)
    g = int(c.margin_call_grace_sessions)
    dl = policy.delays(c)
    P = np.full(m, principal0)
    A = np.zeros(m)
    C = np.zeros(m)
    q = np.broadcast_to(qty.astype(float), (m, n)).copy()
    cash = np.full(m, float(cash0))
    # status: 0 performing (advisory stages tracked separately), 3 call open, 4 restoration
    # order, 5 full recovery, 9 closed
    status = np.zeros(m, dtype=int)
    stage = np.zeros(m, dtype=int)
    call_t = np.full(m, -1)
    order = np.zeros((m, n))                         # open order quantities
    order_start = np.zeros(m, dtype=int)
    order_mode = np.zeros(m, dtype=int)              # 1 restore, 2 repay in full, 3 sell all
    rec_start = np.full(m, -1)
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
    warns = np.zeros(m, dtype=int)
    escs = np.zeros(m, dtype=int)
    cures_f = np.zeros(m, dtype=int)
    cures_p = np.zeros(m, dtype=int)
    orders_n = np.zeros(m, dtype=int)
    sold_g = np.zeros(m)
    sold_n = np.zeros(m)
    excess = np.zeros(m)
    restricted = np.zeros(m, dtype=int)
    returned = np.zeros(m)
    unsold = np.zeros(m)
    mat = np.full(m, 9)
    missed = np.zeros(m, dtype=int)
    k_call = np.zeros(m, dtype=int)
    cause = np.zeros(m, dtype=int)                   # 1 after call, 2 urgent, 3 maturity default, 5 restoration failed
    loss_by = np.zeros((m, 6))
    capped = np.zeros(m, dtype=bool)
    restore_failed = np.zeros(m, dtype=bool)
    rec_dur = np.full(m, -1)
    first = {e: np.full(m, -1) for e in EVENTS}
    u_pay, u_call, u_mat = draws["pay"], draws["call"], draws["mat"]
    period = float(c.accrual_period_days)
    n_periods = max(1, int(np.ceil(c.tenor_days / period)))
    amort = principal0 / n_periods if c.amortisation == "linear" else 0.0
    fee_share = fee / max(principal0, 1e-12) if c.fee_financed else 0.0
    rows = np.arange(m)
    trace: dict[int, list[dict[str, Any]]] = {int(i): [] for i in (trace_paths or [])}

    def mark(ev: str, mask: np.ndarray, t: int) -> None:
        f = first[ev]
        f[:] = np.where(mask & (f < 0), t, f)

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

    def R(delay: int, t: int, qm: np.ndarray, cm: np.ndarray, rr: np.ndarray | slice = slice(None)) -> np.ndarray:
        """Recoverable obligation if a full recovery of holdings ``qm`` started after ``delay``."""
        V, s, dx, sus, qs = st(t, qm, rr)
        return cm + V * surfaces[delay](s, dx, qs, sus)

    def restore_level(t: int, qm: np.ndarray, cm: np.ndarray, rr: np.ndarray | slice = slice(None)) -> np.ndarray:
        if policy.monitoring == "conventional":
            V = (qm * price0 * sc.level[rr, t]).sum(axis=1)
            return (policy.restore_ltv or B / v0) * (V + cm)
        if policy.monitoring == "cri_fixed_grace":
            return policy.restore_ratio * R(dl["call_and_grace"], t, qm, cm, rr)
        key = {"call_clear": "next_observation", "escalation_clear": "escalation",
               "warning_clear": "warning"}[policy.restore_to]
        return R(dl[key], t, qm, cm, rr)

    def call_level(t: int, qm: np.ndarray, cm: np.ndarray, rr: np.ndarray | slice = slice(None)) -> np.ndarray:
        if policy.monitoring == "conventional":
            V = (qm * price0 * sc.level[rr, t]).sum(axis=1)
            return policy.maintenance_ltv * (V + cm)
        if policy.monitoring == "cri_fixed_grace":
            return R(dl["call_and_grace"], t, qm, cm, rr)
        return R(dl["next_observation"], t, qm, cm, rr)

    def expected_volume(t: int, rr: np.ndarray) -> np.ndarray:
        """Mean executable volume over the next SELECTIVE_TARGET_SESSIONS sessions from the
        current volume state (mean reversion of the estimated log-volume process); zero for
        instruments currently suspended."""
        x = sc.x[rr, t]
        k = np.arange(1, SELECTIVE_TARGET_SESSIONS + 1)
        path = mu[None, None, :] + (rho[None, None, :] ** k[None, :, None]) * (x - mu)[:, None, :]
        ev = med[None, :] * np.exp(path).mean(axis=1)
        return np.where(sc.susp[rr, t], 0.0, ev)

    def plan(t: int, rr: np.ndarray, qm: np.ndarray, ob: np.ndarray, cm: np.ndarray, repay_full: bool
             ) -> tuple[np.ndarray, np.ndarray]:
        """Unified-planner sizing on the residual (vectorised over paths ``rr``). Returns the
        order quantities and a feasibility flag; infeasible paths get no order."""
        if rr.size == 0:
            return np.zeros((0, n)), np.zeros(0, dtype=bool)
        px = price0 * sc.level[rr, t]
        sig = sc.sigma[rr, t]
        evol = expected_volume(t, rr)
        daily = part * evol
        cap = np.minimum(qm, daily * SELECTIVE_TARGET_SESSIONS)

        def outcome(f: np.ndarray, sub: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
            """f: candidate fractions for rows ``sub`` (indices into rr)."""
            qmr, capr, dr = qm[sub], cap[sub], daily[sub]
            qq = np.minimum(capr, f[:, None] * qmr)
            pxr, sigr = px[sub], sig[sub]
            days = np.where(dr > 0, qq / np.maximum(dr, 1e-12), 60.0) + settle
            buf = np.clip(PRICE_RISK_Z * sigr * np.sqrt(np.maximum(1.0, days)), BUFFER_FLOOR, BUFFER_CAP)
            net = (qq * pxr * np.maximum(0.0, 1 - extra - impact_k * sigr * np.sqrt(part)) * (1 - buf)).sum(axis=1)
            ex = np.where(dr > 0, np.ceil(qq / np.maximum(dr, 1e-12) - 1e-12), 0.0).max(axis=1)
            interest = ob[sub] * rate * _cal_days(L + 1 + ex + settle) / 365.0
            resid = ob[sub] + interest - net
            if repay_full:
                ok = resid <= cm[sub] + 1e-9
            else:
                ok = resid <= restore_level(t, qmr - qq, cm[sub], rr[sub]) + 1e-9
            return ok, qq

        # Batched search for the smallest restoring fraction: a coarse grid, then two
        # refinements inside the first feasible bracket (resolution 1/65^3 of the holding;
        # the verdict is re-checked at the returned fraction).
        k = rr.size
        idx = np.arange(k)
        lo, hi = np.zeros(k), np.ones(k)
        found = np.zeros(k, dtype=bool)
        for level in range(3):
            G = 65 if level == 0 else 33
            fr = lo[:, None] + (hi - lo)[:, None] * np.linspace(0.0, 1.0, G)[None, :]
            sub = np.repeat(idx, G)
            ok, _ = outcome(fr.ravel(), sub)
            ok = ok.reshape(k, G)
            anyok = ok.any(axis=1)
            if level == 0:
                found = np.asarray(anyok, dtype=bool)
            first = np.where(anyok, ok.argmax(axis=1), G - 1)
            new_hi = fr[idx, first]
            new_lo = fr[idx, np.maximum(first - 1, 0)]
            lo, hi = np.where(anyok, new_lo, lo), np.where(anyok, new_hi, hi)
        okf, qq = outcome(hi, idx)
        feasible = found & okf
        qq = np.where(feasible[:, None], qq, 0.0)
        return qq, feasible

    def start_full(mask: np.ndarray, t: int, why: int) -> None:
        """Full recovery: repay the obligation in full (selective) or sell everything."""
        if not mask.any():
            return
        idx = np.flatnonzero(mask)
        if policy.recovery == "sell_all":
            order[idx] = q[idx]
            order_mode[idx] = 3
        else:
            pending_now = pend[idx, t + 1:].sum(axis=1)
            qq, ok = plan(t, idx, q[idx], debt()[idx] - pending_now, cash[idx], repay_full=True)
            order[idx] = np.where(ok[:, None], qq, q[idx])
            order_mode[idx] = np.where(ok, 2, 3)
        order_start[idx] = t + 1 + L
        status[idx] = 5
        orders_n[idx] += 1
        cause[idx] = np.where(cause[idx] == 0, why, cause[idx])
        rec_start[idx] = np.where(rec_start[idx] < 0, t, rec_start[idx])
        mark("recovery_order", mask, t)
        mark("full_recovery", mask, t)

    def start_restore(mask: np.ndarray, t: int, why: int) -> None:
        if not mask.any():
            return
        if policy.recovery == "sell_all":
            start_full(mask, t, why)
            return
        idx = np.flatnonzero(mask)
        if policy.legacy_v03_restoration:
            px = price0 * sc.level[idx, t]
            unit = px * np.maximum(0.0, 1 - extra - impact_k * sc.sigma[idx, t] * np.sqrt(part))
            ext = np.maximum(0.0, debt()[idx] - restore_level(t, q[idx], cash[idx], idx))
            val = (q[idx] * unit).sum(axis=1)
            frac = np.clip(ext / np.maximum(val, 1e-12), 0.0, 1.0)
            qq, ok = q[idx] * frac[:, None], np.ones(idx.size, dtype=bool)
        else:
            qq, ok = plan(t, idx, q[idx], debt()[idx], cash[idx], repay_full=False)
        good, bad = idx[ok], idx[~ok]
        order[good] = qq[ok]
        order_mode[good] = 1
        order_start[good] = t + 1 + L
        status[good] = 4
        orders_n[good] += 1
        cause[good] = np.where(cause[good] == 0, why, cause[good])
        rec_start[good] = np.where(rec_start[good] < 0, t, rec_start[good])
        gm = np.zeros(m, dtype=bool)
        gm[good] = True
        mark("recovery_order", gm, t)
        if bad.size:
            bm = np.zeros(m, dtype=bool)
            bm[bad] = True
            start_full(bm, t, why)

    def close(mask: np.ndarray, t: int) -> None:
        """Close: apply pledged cash, write off any remaining claim, reconcile collateral."""
        if not mask.any():
            return
        used = np.where(mask, np.minimum(cash, debt()), 0.0)
        pay(used, mask)
        cash[:] = cash - used
        Ob = debt()
        wo = mask & (Ob > 1e-9)
        interest_wo[:] += np.where(wo, A + C, 0.0)
        principal_wo[:] += np.where(wo, P, 0.0)
        loss[:] += np.where(wo, Ob, 0.0)
        loss_by[rows, np.clip(cause, 0, 5)] += np.where(wo, Ob, 0.0)
        mark("loss", wo, t)
        Vl = (q * price0 * sc.level[:, t]).sum(axis=1)
        held = mask & wo & (Vl > 1e-9)
        capped[:] |= held
        unsold[:] += np.where(held, Vl, 0.0)                  # held by the lender, not counted as recovered
        returned[:] += np.where(mask & ~wo, Vl, 0.0) + np.where(mask, cash, 0.0)
        A[:] = np.where(wo, 0.0, A)
        C[:] = np.where(wo, 0.0, C)
        P[:] = np.where(wo, 0.0, P)
        q[mask] = 0.0
        order[mask] = 0.0
        cash[:] = np.where(mask, 0.0, cash)
        rec_dur[:] = np.where(mask & (rec_start >= 0) & (rec_dur < 0), t - rec_start, rec_dur)
        mat[:] = np.where(mask & (mat == 9), 4, mat)
        status[:] = np.where(mask, 9, status)

    if open_call_age is not None:
        status[:] = 3
        call_t[:] = -int(open_call_age)
        calls[:] = 1
        first["formal_call"][:] = 0
    R0_next = float(R(dl["next_observation"], 0, q[:1], cash[:1])[0]) if (
        policy.monitoring == "cri" and policy.origination_capacity is not None) else 1.0
    for t in range(1, H + 1):
        open_ = status != 9
        d0, d1 = calendar_days(t - 1), calendar_days(t)
        dt = d1 - d0
        in_term = t <= T
        covered = c.interest_treatment == "prepaid" and in_term
        r_eff = c.periodic_fee_rate if covered else rate
        acc = np.where(open_, (P + C) * r_eff * dt / 365.0, 0.0)
        A += acc
        interest_accrued += acc
        funding += np.where(open_, P * econ.funding_rate * dt / 365.0, 0.0)
        servicing += np.where(open_ & in_term, P * econ.servicing_rate * dt / 365.0, 0.0)
        if in_term and int(d1 // period) > int(d0 // period):
            k = min(int(d1 // period) - 1, u_pay.shape[1] - 1)
            perf = open_ & (status == 0)
            pays = perf & (u_pay[:, k] >= borrower.p_miss_payment)
            if c.interest_treatment == "capitalised":
                C += np.where(open_, A, 0.0)
                A[:] = np.where(open_, 0.0, A)
            elif c.interest_treatment == "serviced":
                pay(np.where(pays, A, 0.0), pays)
                miss_m = perf & ~pays
                C += np.where(miss_m, A, 0.0)
                A[:] = np.where(miss_m, 0.0, A)
                missed += miss_m
            if amort > 0:
                pay(np.where(pays, np.minimum(amort, P), 0.0), pays)
                if c.interest_treatment != "serviced":
                    missed += perf & ~pays
        # Settlement of sale proceeds (point-in-time cycle).
        arriving = pend[:, t]
        if arriving.any():
            surplus = pay(arriving, arriving > 0)
            returned += surplus
            excess += surplus
            rec_cost += (arriving - surplus) * econ.recovery_cost_rate
        # Loans fully repaid by settled proceeds or payments.
        unsettled = pend[:, t + 1:].sum(axis=1)
        repaid = open_ & (debt() <= 1e-9) & (unsettled <= 1e-9) & (status != 3)
        close(repaid, t)
        open_ = status != 9
        Ob = debt()
        # Maturity.
        if t >= T:
            at = open_ & (status == 0) & (mat == 9)
            if at.any():
                breach = Ob > (call_level(t, q, cash) if policy.monitoring != "none"
                               else np.full(m, np.inf))
                refi_ok = bool(c.refinancing_allowed)
                um = u_mat
                rep = at & (um < borrower.p_repay_maturity)
                refi = at & ~rep & refi_ok & ~breach & (um < borrower.p_repay_maturity + borrower.p_refinance_maturity)
                pdr = at & ~rep & ~refi & refi_ok & ~breach & (
                    um < borrower.p_repay_maturity + borrower.p_refinance_maturity + borrower.p_paydown_refinance)
                dflt = at & ~rep & ~refi & ~pdr
                V_t = (q * price0 * sc.level[:, t]).sum(axis=1)
                for msk, code in ((rep, 0), (refi, 1), (pdr, 2)):
                    if msk.any():
                        if code == 2:
                            pay(Ob * borrower.paydown_fraction, msk)
                        pay(debt(), msk)              # repaid, or repaid by the refinancing lender
                        returned[:] += np.where(msk, V_t + cash, 0.0)
                        q[msk] = 0.0
                        cash[:] = np.where(msk, 0.0, cash)
                        mat[:] = np.where(msk, code, mat)
                        status[:] = np.where(msk, 9, status)
                if dflt.any():
                    mat[:] = np.where(dflt, 3, mat)
                    start_full(dflt, t, 3)
                open_ = status != 9
                Ob = debt()
        observe = policy.monitoring != "none" and t % max(1, policy.monitor_every) == 0
        # Monitoring: advisory stages, formal calls, open calls (approved CRI policy and comparators).
        if in_term and observe and open_.any():
            perf = open_ & (status == 0)
            callv = call_level(t, q, cash)
            if policy.monitoring == "cri":
                if policy.origination_capacity is not None:
                    Rw = policy.origination_capacity * R(dl["next_observation"], t, q, cash) / max(R0_next, 1e-12)
                else:
                    Rw = R(dl["warning"], t, q, cash)
                Re = R(dl["escalation"], t, q, cash)
                new_stage = np.where(Ob > Re, 2, np.where(Ob > Rw, 1, 0))
                warns += perf & (new_stage >= 1) & (stage < 1)
                escs += perf & (new_stage >= 2) & (stage < 2)
                mark("warning", perf & (new_stage >= 1), t)
                mark("escalation", perf & (new_stage >= 2), t)
                stage[:] = np.where(perf, new_stage, stage)
            new_call = perf & (Ob > callv)
            calls += new_call
            call_t[:] = np.where(new_call, t, call_t)
            status[:] = np.where(new_call, 3, status)
            mark("formal_call", new_call, t)
            open_call = status == 3
            if policy.monitoring == "cri" and open_call.any():
                # Re-evaluate open calls: cancel when restored by the market; urgent recovery
                # when waiting for the rest of the grace is unsafe.
                rest = restore_level(t, q, cash)
                cancel = open_call & ~new_call & (Ob <= rest)
                status[:] = np.where(cancel, 0, status)
                if policy.immediate_threshold and c.immediate_recovery_allowed:
                    g_rem = np.clip(call_t + g - t, 0, g)
                    Ru = R(dl["urgent"], t, q, cash)
                    Rg = R(dl["call_and_grace"], t, q, cash)
                    wgt = g_rem / max(g, 1)
                    R_rest = Ru + (Rg - Ru) * wgt
                    urgent = (status == 3) & (Ob > R_rest) & (g_rem > 0)
                    start_restore(urgent, t, 2)
            elif (policy.monitoring == "cri_fixed_grace" and open_call.any() and policy.immediate_threshold
                  and c.immediate_recovery_allowed):
                urgent = (status == 3) & (Ob > R(dl["urgent"], t, q, cash))
                start_restore(urgent, t, 2)
        restricted += open_ & ((stage >= 1) | (status >= 3))
        # End of grace: borrower response, then sale only if still in breach.
        due_c = (status == 3) & (t >= call_t + g)
        if due_c.any():
            kk = np.minimum(k_call, u_call.shape[1] - 1)
            uc = u_call[rows, kk]
            k_call += due_c
            tgt = restore_level(t, q, cash)
            need_ext = np.maximum(0.0, Ob - tgt)
            full = due_c & (uc < borrower.p_cure_full)
            partial = due_c & ~full & (uc < borrower.p_cure_full + borrower.p_cure_partial)
            pay(need_ext, full)
            pay(need_ext * borrower.partial_fraction, partial)
            cures_f += full
            cures_p += partial
            Ob = debt()
            still = due_c & (Ob > call_level(t, q, cash) + 1e-9)
            status[:] = np.where(due_c & ~still, 0, status)
            start_restore(still, t, 1)
        # Re-planning of open restoration orders on the residual after open orders and pending
        # proceeds: top up when the market moved against the plan.
        working = (status == 4) & (order.sum(axis=1) > 1e-12)
        if working.any() and observe and not policy.legacy_v03_restoration:
            idx = np.flatnonzero(working)
            px = price0 * sc.level[idx, t]
            sig = sc.sigma[idx, t]
            exp_unit = px * np.maximum(0.0, 1 - extra - impact_k * sig * np.sqrt(part))
            ob_after = debt()[idx] - pend[idx, t + 1:].sum(axis=1) - (order[idx] * exp_unit).sum(axis=1)
            q_after = q[idx] - order[idx]
            short = ob_after > restore_level(t, q_after, cash[idx], idx) + 1e-9
            if short.any():
                j = idx[short]
                add, ok = plan(t, j, q_after[short], ob_after[short], cash[j], repay_full=False)
                order[j[ok]] += add[ok]
                if (~ok).any():
                    bm = np.zeros(m, dtype=bool)
                    bm[j[~ok]] = True
                    order[bm] = 0.0
                    start_full(bm, t, 5)
                    restore_failed[:] |= bm
        # Execution: quantity orders filled within participation in executable volume.
        selling = (status >= 4) & (status != 9) & (t >= order_start) & (order.sum(axis=1) > 1e-12)
        if selling.any():
            vol = sc.volume[:, t]
            capq = np.where(selling[:, None], np.minimum(np.minimum(order, q), part * vol), 0.0)
            frac = np.where(vol > 0, capq / np.maximum(vol, 1e-12), 0.0)
            px = price0 * sc.level[:, t]
            net = px * np.maximum(0.0, 1 - extra - impact_k * sc.sigma[:, t] * np.sqrt(frac))
            netv = (capq * net).sum(axis=1)
            grossv = (capq * px).sum(axis=1)
            q -= capq
            order -= capq
            sold_g += grossv
            sold_n += netv
            pend[:, min(t + settle, pend.shape[1] - 1)] += netv
            filled = netv > 0
            last_sale[:] = np.where(filled, t, last_sale)
            mark("first_sale", filled, t)
        # Completion after the last fill has settled: verify, never assume.
        settled = t >= last_sale + settle
        window_over = t >= order_start + max_sale_sessions
        idle = (order.sum(axis=1) <= 1e-12) | (q.sum(axis=1) <= 1e-12)
        done4 = (status == 4) & settled & (idle | window_over)
        if done4.any():
            ok = done4 & ((debt() <= restore_level(t, q, cash) + 1e-9) | policy.legacy_v03_restoration)
            status[:] = np.where(ok, 0, status)
            order[ok] = 0.0
            rec_dur[:] = np.where(ok & (rec_dur < 0), t - rec_start, rec_dur)
            fail = done4 & ~ok
            order[fail] = 0.0
            restore_failed[:] |= fail
            start_full(fail, t, 5)
        done5 = (status == 5) & settled & (idle | window_over)
        if done5.any():
            exhausted = q.sum(axis=1) <= 1e-12
            residual_claim = debt() - cash
            # A selective full recovery whose fills fell short (prices moved): top up while
            # collateral and the window remain; otherwise close.
            topup = done5 & ~exhausted & ~window_over & (residual_claim > 1e-9)
            if topup.any():
                idx = np.flatnonzero(topup)
                qq, okp = plan(t, idx, q[idx], debt()[idx], cash[idx], repay_full=True)
                order[idx] = np.where(okp[:, None], qq, q[idx])
            close(done5 & ~topup, t)
        for i, rec in trace.items():
            pxi = price0 * sc.level[i, t]
            rec.append({"t": t, "price": pxi.tolist(), "sigma": sc.sigma[i, t].tolist(),
                        "volume": sc.volume[i, t].tolist(), "x": sc.x[i, t].tolist(),
                        "suspended": sc.susp[i, t].tolist(), "locked": sc.lock[i, t].tolist(),
                        "holdings": q[i].tolist(), "value": float(q[i] @ pxi), "cash": float(cash[i]),
                        "debt": float(debt()[i]), "pending_proceeds": float(pend[i, t + 1:].sum()),
                        "status": int(status[i]), "stage": int(stage[i]), "open_order": order[i].tolist(),
                        "order_mode": int(order_mode[i]), "sold_net_cum": float(sold_n[i]),
                        "loss": float(loss[i]), "cause": int(cause[i])})
    # Horizon: anything still open is unresolved; pending proceeds applied, collateral still
    # held is reported, the remaining claim written off and flagged.
    unresolved = status != 9
    if unresolved.any() and not censor_at_horizon:
        tail = pend[:, H + 1:].sum(axis=1)
        pay(tail, unresolved)
        cause[:] = np.where(unresolved, 4, cause)
        close(unresolved, H)
    still = status != 9
    rec_p = np.abs(principal0 * (1 - fee_share) - principal_rcv - principal_wo * (1 - fee_share)
                   - np.where(still, P * (1 - fee_share), 0.0))
    rec_i = np.abs(interest_accrued - interest_rcv - interest_wo - np.where(still, A + C, 0.0))
    recon = float(max(rec_p.max(), rec_i.max()) / max(principal0, 1e-12)) if m else 0.0
    return LifecycleResult(B, v0, T, m, loss, principal_wo, interest_wo, interest_rcv, principal_rcv, fees_rcv,
                           funding, servicing, rec_cost, calls, warns, escs, cures_f, cures_p, orders_n, sold_g,
                           sold_n, excess, restricted, returned, unsold, mat, missed, unresolved, first, rec_dur,
                           restore_failed, recon, disbursed,
                           {"policy": asdict(policy), "borrower": asdict(borrower), "economics": asdict(econ),
                            "delays": policy.delays(c), "loss_by_cause": loss_by, "sale_window_capped": capped,
                            "trace": trace, "censored": still if censor_at_horizon else np.zeros(m, dtype=bool)})


def _cal_days(sessions: np.ndarray) -> np.ndarray:
    """Vectorised ``calendar_days`` (5 sessions = 7 days)."""
    s = np.maximum(np.asarray(sessions, dtype=float), 0.0)
    weeks, rest = np.floor(s / 5), np.mod(s, 5)
    return weeks * 7 + rest + np.where(rest > 0, 2.0, 0.0)


def draws_for(m: int, seed: int, periods: int = 130, calls: int = 64) -> dict[str, np.ndarray]:
    """Common borrower draws (identical across exposures and policies)."""
    rng = np.random.default_rng(seed)
    return {"pay": rng.random((m, periods)), "call": rng.random((m, calls)), "mat": rng.random(m)}
