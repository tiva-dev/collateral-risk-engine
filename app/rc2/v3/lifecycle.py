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
from app.rc2.accounting import drawdown
from app.rc2.contract import ContractTerms
from app.rc2.v3.recovery import DirectFallback, RecoverySurface, stack_eval
from app.rc2.v3.scenarios import Instrument, Scenarios

SELECTIVE_TARGET_SESSIONS = 10      # PR #65: only what sells within 10 sessions counts towards the need
PRICE_RISK_Z = 1.645                # validated selective buffer (app/candidate/lifecycle.py)
BUFFER_FLOOR, BUFFER_CAP = 0.02, 0.5
HORIZONS = {"5_sessions": 5, "1_month": 21, "3_months": 63, "6_months": 126, "12_months": 252}
EVENTS = ("warning", "escalation", "formal_call", "recovery_order", "first_sale", "full_recovery", "loss",
          "in_term_sale", "maturity_sale", "complete_liquidation", "settled_repayment")
# Event meanings (SRC-1 F4.4). ``full_recovery`` is the *order* to recover the whole
# obligation (kept under its historical name; ``full_recovery_order`` in reports), not a
# completed liquidation. ``first_sale``: first executed sale, of which ``in_term_sale``
# (before maturity) and ``maturity_sale`` (at or after maturity) are the split.
# ``complete_liquidation``: all collateral sold. ``settled_repayment``: the loan closed with
# its obligation fully settled (no write-off), by any means. ``loss``: closed with a write-off.
EVENT_LABELS = {"full_recovery": "full_recovery_order"}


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
    # ATTRIBUTION ONLY: reproduces the v0.3.1 scheduling defect (escalation cancels executable
    # quantity and restarts it at t+1+L; review #71 A). Never a decision setting.
    legacy_v031_scheduler: bool = False
    # Execution pacing (R18-1 comparison): ``max`` sells as fast as participation allows (the
    # approved selective planner); ``ac`` is a receding-horizon Almgren-Chriss schedule (MPC):
    # each session it re-solves for the remaining quantity over the remaining target window
    # and sells the first-step share 1 - sinh(k(T-1))/sinh(kT), within participation.
    # ``ac_urgency`` k: large = front-loaded (-> max), small = even (TWAP). Research only.
    pacing: str = "max"
    ac_urgency: float = 1.0

    wait_grid: tuple[int, ...] = (1, 2, 3, 5, 10, 21, 42, 63)   # sessions beyond call-and-grace

    def delays(self, c: ContractTerms) -> dict[str, int]:
        """Named action delays (sessions from now until a recovery could start): immediate
        (``urgent``, latency only), every remaining enforceable grace ``grace_k`` (L+k,
        k=1..g), call now (``call_and_grace``), and waiting w further sessions (``wait_w``)."""
        g, L, m = int(c.margin_call_grace_sessions), int(c.liquidation_delay_sessions), max(1, self.monitor_every)
        out = {"urgent": L, "call_and_grace": g + L, "next_observation": g + L + m,
               "escalation": g + L + self.escalation_lead, "warning": g + L + self.warning_horizon}
        for k in range(1, g + 1):
            out[f"grace_{k}"] = L + k
        for w in self.wait_grid:
            out[f"wait_{w}"] = g + L + w
        return out


@dataclass(frozen=True)
class Economics:
    """Institution inputs for profitability (illustrative defaults, not approved)."""
    funding_rate: float = 0.0
    servicing_rate: float = 0.0025     # annual, on outstanding principal
    recovery_cost_rate: float = 0.005  # on recovery proceeds applied to the lender's claim
    # Institution's internal capital charge (share of the funded amount held as capital),
    # when it supplies one. CRI does not compute regulatory capital (F32).
    capital_ratio: float | None = None
    label: str = "illustrative (not approved)"


def cri_decision(Ob: np.ndarray, Rd: dict[int, np.ndarray], d: dict[str, int], open_call: np.ndarray,
                 call_age: np.ndarray, g: int, immediate: bool, restore: np.ndarray, Rw: np.ndarray) -> dict[str, Any]:
    """The approved CRI stage decision, shared by the lifecycle and the advisory monitor.

    ``Rd[delay]``: recoverable obligation if a recovery started after ``delay`` sessions.
    A formal call is due when waiting to the next observation would leave the call-plus-grace
    recovery inadequate. With a call open for ``call_age`` sessions, urgent recovery is due
    (where the contract grants immediate authority) when even waiting the *remaining*
    enforceable grace is unsafe, evaluated at its exact delay L+g_rem. An open call is
    cancelled when the obligation is back at or below the restoration level."""
    L = d["urgent"]
    # Safe waiting drives the call: a call is due unless waiting until the next observation
    # is safe, i.e. unless calling now AND calling after every grid wait up to the next
    # observation all leave the recovery adequate (safe_wait >= monitoring interval).
    m_int = d["next_observation"] - d["call_and_grace"]
    chain = [d["call_and_grace"], *[d[k] for k in d if k.startswith("wait_") and int(k[5:]) < m_int],
             d["next_observation"]]
    chain = [x for x in chain if x in Rd]
    threshold = np.min(np.stack([np.broadcast_to(Rd[x], np.shape(Ob)) for x in chain]), axis=0)
    new_call = ~open_call & (Ob > threshold)
    called = open_call | new_call
    age = np.where(new_call, 0, call_age)
    g_rem = np.clip(g - age, 0, g)
    if g > 0:
        stack = np.stack([np.broadcast_to(Rd[L + k], np.shape(Ob)) for k in range(g + 1)])
        R_rem = np.take_along_axis(stack, np.clip(g_rem, 0, g)[None, :].astype(int), axis=0)[0]
    else:
        R_rem = Rd[L]
    urgent = called & immediate & (g_rem > 0) & (Ob > R_rem)
    cancel = open_call & ~new_call & (Ob <= restore)
    stage = np.where(urgent, 4, np.where(called & ~cancel, 3, np.where(Ob > Rd[d["escalation"]], 2,
                                                                       np.where(Ob > Rw, 1, 0))))
    return {"new_call": new_call, "urgent": urgent, "cancel": cancel, "stage": stage, "remaining_grace": g_rem,
            "call_threshold": threshold, "safe_to_wait_until_next_observation": Ob <= threshold}


def safe_wait(Ob: np.ndarray, Rd: dict[int, np.ndarray], d: dict[str, int], wait_grid: tuple[int, ...]) -> np.ndarray:
    """Largest further wait w (sessions beyond calling now) on the grid such that calling after
    w, and after every smaller grid wait, still leaves the recovery adequate. -1: calling now
    is already inadequate. Never extrapolated beyond the grid."""
    ok = Ob <= Rd[d["call_and_grace"]]
    out = np.where(ok, 0, -1)
    for w in sorted(wait_grid):
        ok = ok & (Ob <= Rd[d[f"wait_{w}"]])
        out = np.where(ok, w, out)
    return out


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
        """First-event incidence by horizon, with censoring made explicit. A path without the
        event is either *closed* (the event can no longer occur) or *open at the end*
        (censored: the event may still occur). With realised-history replay, horizons
        beyond the observed sessions are not reported (None), never counted as no event."""
        T = self.term_sessions
        hz = {k: h for k, h in HORIZONS.items() if h <= T}
        hz["maturity"] = T
        obs = self.details.get("observed_sessions")
        open_end = np.asarray(self.details.get("open_at_end", np.zeros(self.paths, dtype=bool)), dtype=bool)
        out: dict[str, Any] = {}
        for ev in EVENTS:
            t = self.first[ev]
            hit = t >= 0
            row: dict[str, Any] = {k: (None if (obs is not None and h > obs) else float((hit & (t <= h)).mean()))
                                   for k, h in hz.items()}
            row["ever"] = float(hit.mean()) if (obs is None or obs >= T) else None
            row["ever_observed"] = float(hit.mean())
            row["paths_with_event"] = int(hit.sum())
            row["paths_without_event_censored"] = int((~hit & open_end).sum())
            row["paths_without_event_closed"] = int((~hit & ~open_end).sum())
            row["report_name"] = EVENT_LABELS.get(ev, ev)
            if obs is not None:
                row["observed_sessions"] = int(obs)
            if hit.sum():
                q = np.quantile(t[hit], [0.1, 0.5, 0.9])
                row["conditional_session_quantiles"] = {"p10": float(q[0]), "p50": float(q[1]), "p90": float(q[2])}
            pe = row["ever_observed"]
            se = np.sqrt(np.maximum(pe * (1 - pe), 0.0) / max(1, t.size))
            row["ever_se"] = float(se)
            out[ev] = row
        return out

    def summary(self, alpha: float = 0.99, baseline_loss: np.ndarray | None = None) -> dict[str, Any]:
        b = self.obligation
        ls = self.loss / max(b, 1e-12)
        k = max(1, int(np.ceil((1 - alpha) * ls.size)))
        es = float(np.sort(ls)[-k:].mean())
        years = self.term_sessions / 252.0
        # Net economic cash flow (F16): every cash amount received (interest, fees, principal,
        # recoveries applied) less the cash actually advanced and the costs. Prepaid interest
        # was deducted from the advance, so it is not received a second time; a financed fee
        # is income only when the borrower repays it.
        prepaid = float((self.details.get("drawdown") or {}).get("prepaid_interest", 0.0))
        profit = (self.interest_received + self.fees_received - prepaid + self.principal_received
                  - self.cash_disbursed - self.funding_cost - self.servicing_cost - self.recovery_cost)
        el = float(ls.mean())
        ec = max(es - el, 0.0) * b
        econ = self.details.get("economics") or {}
        cap_ratio = econ.get("capital_ratio")
        years_ = max(years, 1e-9)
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
            "unexpected_loss_capital_definition": ("ES99 - EL of the lifetime loss share times the obligation: a "
                                                   "Monte Carlo risk measure, not regulatory or economic capital"),
            "interest_income": float(self.interest_received.mean()), "fee_income": float(self.fees_received.mean()),
            "funding_cost": float(self.funding_cost.mean()), "servicing_cost": float(self.servicing_cost.mean()),
            "recovery_cost": float(self.recovery_cost.mean()), "expected_credit_loss": float(self.loss.mean()),
            "net_income": float(profit.mean()),
            "net_economic_cash_flow": float(profit.mean()),
            "return_on_assets_annualised": float(profit.mean()) / max(self.cash_disbursed, 1e-12) / years_,
            # Return on capital only against a capital amount the institution defines (F32): a
            # near-zero tail-risk denominator produced returns above 600,000% in v0.4.0.
            "return_on_capital_annualised": (float(profit.mean()) / (cap_ratio * self.cash_disbursed) / years_
                                             if cap_ratio else None),
            "return_on_capital_basis": (f"institution capital ratio {cap_ratio} of the cash advanced" if cap_ratio
                                        else "not reported: no institutional capital ratio supplied"),
            "p_margin_call": inc["formal_call"]["ever"], "p_first_call_5_sessions": inc["formal_call"]["5_sessions"],
            "p_first_sale_5_sessions": inc["first_sale"]["5_sessions"],
            "p_warning": inc["warning"]["ever"], "p_escalation": inc["escalation"]["ever"],
            "mean_calls": float(self.calls.mean()), "p_repeated_call": float((self.calls > 1).mean()),
            "p_recovery": inc["recovery_order"]["ever"], "p_sale": inc["first_sale"]["ever"],
            "p_full_recovery": inc["full_recovery"]["ever"],
            "p_full_recovery_order": inc["full_recovery"]["ever"],
            "p_in_term_sale": inc["in_term_sale"]["ever"], "p_maturity_sale": inc["maturity_sale"]["ever"],
            "p_complete_liquidation": inc["complete_liquidation"]["ever"],
            "p_settled_repayment": inc["settled_repayment"]["ever"],
            "event_profile_note": ("p_full_recovery is the probability of an ORDER to recover the whole obligation; "
                                   "executed sales, complete liquidation, settled repayment and loss are separate "
                                   "events (see incidence, with censoring)"),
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
        le = self.details.get("lost_executable_sessions")
        if le is not None:
            out["executable_sessions_lost_to_replanning"] = int(np.asarray(le).sum())
            out["quantity_cancelled_as_not_needed_mean"] = float(np.asarray(self.details["cancelled_quantity"]).mean())
            out["surface_out_of_domain_share"] = self.details.get("surface_out_of_domain_share")
            out["surface_beyond_grid_share"] = self.details.get("surface_beyond_grid_share")
            out["direct_fallback"] = self.details.get("direct_fallback")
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
        held = q > 1e-12
        self.last_qmin = np.where(held, q / self.qty0, np.inf).min(axis=1)
        self.last_qmin = np.where(np.isfinite(self.last_qmin), self.last_qmin, qs)
        self.last_carry = ((w * sc.carry[rows, t]).sum(axis=1) if sc.carry is not None
                           else np.zeros(np.shape(V)))
        from app.rc2.v3.recovery import summary_faithful
        vm_i = sc.sigma[rows, t] / self.sigma0
        xs_i = (sc.x[rows, t] - self.mu) / self.sdx
        car_i = sc.carry[rows, t] if sc.carry is not None else None
        self.last_faithful = summary_faithful(w, vm_i, xs_i, car_i)
        # Per-instrument state, for the per-instrument representation (v0.5.3).
        self.last_instr = (w, vm_i, xs_i, np.broadcast_to(q / self.qty0, w.shape), sc.susp[rows, t], car_i)
        return V, s, dx, sus, qs


def run(sc: Scenarios, ins: list[Instrument], qty: np.ndarray, cash0: float, obligation: float, c: ContractTerms,
        borrower: Borrower, policy: Policy, econ: Economics, settle: int, impact_k: float,
        surfaces: dict[int, RecoverySurface] | None, sigma0: np.ndarray, draws: dict[str, np.ndarray],
        max_sale_sessions: int = 120, trace_paths: list[int] | None = None,
        censor_at_horizon: bool = False, open_call_age: int | None = None,
        fallback: DirectFallback | None = None, initial_state: dict[str, Any] | None = None,
        session_days: np.ndarray | None = None, portfolio: Any = None) -> LifecycleResult:
    """``censor_at_horizon``: loans still open when the paths end are censored (historical
    replay with history ending before the loan resolved) rather than written off.
    ``initial_state`` (F19): an existing loan's exact financial state, so a conditional
    assessment continues the contract rather than restarting it: ``principal``, ``accrued``
    (unpaid current-period interest) and ``arrears`` (capitalised or missed) replace the
    opening balance; ``days_elapsed`` keeps the contractual period boundaries (capitalisation
    and payment dates) where they are; ``pending`` lists unsettled sale proceeds as
    [sessions until settlement, amount]; ``open_order`` continues an outstanding recovery
    order ({"live": per-instrument quantity executable now, "scheduled": [[sessions ahead,
    per-instrument quantity], ...], "mode": 1 restore | 2 repay in full | 3 sell all}).
    Drawdown cash flows and upfront fees are history, not repeated: the economics are from
    now.
    ``session_days`` (F13): calendar days from the start to each exchange session (index 0 =
    start), from the market's authoritative calendar: interest accrues on actual calendar
    days and maturity falls on the first session on or after the contractual maturity date.
    Without it, the 5-sessions-per-7-days approximation is used.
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
    sdays = None if session_days is None else np.asarray(session_days, dtype=float)
    T_c = c.tenor_sessions
    if sdays is not None:
        hit = np.flatnonzero(sdays >= float(c.tenor_days) - 1e-9)
        T_c = int(hit[0]) if hit.size else c.tenor_sessions

    def cal_days(t: int) -> float:
        if sdays is None:
            return float(calendar_days(t))
        if t <= 0:
            return 0.0
        if t < sdays.size:
            return float(sdays[t])
        return float(sdays[-1]) + float(calendar_days(t - (sdays.size - 1)))
    T = T_c if censor_at_horizon else min(T_c, H)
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
    # One accounting model for the drawdown (app/rc2/accounting.py): the verified obligation
    # is the debt; financed fees are inside it, cash fees and prepaid interest are not funded.
    dd = drawdown(c, B)
    prepaid = float(dd.prepaid_interest)
    principal0 = B
    disbursed = float(dd.cash_disbursed)
    funded_share = dd.funded_share
    rate = c.annual_rate + c.periodic_fee_rate
    L = int(c.liquidation_delay_sessions)
    g = int(c.margin_call_grace_sessions)
    dl = policy.delays(c)
    ist = dict(initial_state or {})
    if ist:
        principal0 = float(ist.get("principal", B))
        disbursed = 0.0
    P = np.full(m, principal0)
    A = np.full(m, float(ist.get("accrued", 0.0)))
    C = np.full(m, float(ist.get("arrears", 0.0)))
    day0 = float(ist.get("days_elapsed", 0.0))
    q = np.broadcast_to(qty.astype(float), (m, n)).copy()
    cash = np.full(m, float(cash0))
    # status: 0 performing (advisory stages tracked separately), 3 call open, 4 restoration
    # order, 5 full recovery, 9 closed
    status = np.zeros(m, dtype=int)
    stage = np.zeros(m, dtype=int)
    call_t = np.full(m, -1)
    # Orders are quantity tranches. ``live``: executable in the current session (placed
    # earlier). ``sched[:, k]``: quantities that become executable at session k (decided at
    # the close of k-1-L). A decision taken at the close of t affects session t+1+L onward,
    # never a fill of session t; replanning never removes or delays live quantity except by
    # an explicit end-of-day cancellation of quantity no longer needed (effective next session).
    live = np.zeros((m, n))
    sched = np.zeros((m, H + L + 4, n))
    order_mode = np.zeros(m, dtype=int)              # 1 restore, 2 repay in full, 3 sell all
    lost_exec = np.zeros(m, dtype=int)               # executable sessions lost to replanning (must stay 0)
    cancelled_q = np.zeros(m)                        # quantity cancelled as no longer needed
    rec_start = np.full(m, -1)
    last_sale = np.full(m, -10**6)
    pend = np.zeros((m, H + settle + 3))
    interest_rcv = np.zeros(m)
    fees_rcv = np.zeros(m) if ist else np.full(m, float(dd.cash_fee)) + prepaid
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
    ood = [0, 0]                                     # out-of-domain surface evaluations / all (full-row)
    beyond = [0]                                     # of which beyond the tabulated grid (resolved directly)
    if fallback is not None:
        fallback.reset_run()
    u_pay, u_call, u_mat = draws["pay"], draws["call"], draws["mat"]
    period = float(c.accrual_period_days)
    n_periods = max(1, int(np.ceil(c.tenor_days / period)))
    amort = principal0 / n_periods if c.amortisation == "linear" else 0.0
    fee_share = dd.fee_share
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

    def shares(ds: list[int], t: int, qm: np.ndarray, cm: np.ndarray, rr: np.ndarray | slice,
               Ob: np.ndarray | list[np.ndarray] | None, count: bool) -> tuple[np.ndarray, np.ndarray]:
        """Recoverable shares of current value at delays ``ds`` (len(ds), rows) and the value.

        Where the surface's summary state represents the portfolio, the surface; every other
        live state (beyond the grid, heterogeneous residual legs, a partial suspension, or
        instruments' states dispersed around their summaries) is computed directly from its
        exact per-instrument state, within the fallback's budget (states left unresolved are
        counted). ``Ob`` is kept for the callers' interface; no comparison shortcut is taken."""
        V, s, dx, sus, qs = st(t, qm, rr)
        if portfolio is not None:
            # Several instruments: each keeps its own state (v0.5.3); no summary, no fallback.
            w_, vm_, xs_, q_, su_, c_i = st.last_instr
            live_ = V > 1e-12
            if count:
                ood[1] += int(live_.sum())
                # Instruments beyond their own grid are clamped here; the recovery validation
                # measures that error on beyond-grid states (reported, not hidden).
                nb = int((live_ & portfolio.beyond(vm_, xs_, c_i, w_)).sum())
                ood[0] += nb
                beyond[0] += nb
            return portfolio.shares(ds, w_, vm_, xs_, q_, np.asarray(su_, dtype=float), c_i), V
        car = st.last_carry
        qmin = st.last_qmin
        sfs = [surfaces[x] for x in ds]
        vals = stack_eval(sfs, s, dx, qs, sus, car)
        live = V > 1e-12
        sf0 = sfs[0]
        dom = sf0.in_domain(s, dx, qs, qmin, sus, car)
        if count:
            ood[0] += int((~dom & live).sum())
            ood[1] += int(live.sum())
        c_ = np.zeros_like(s) if car is None else car
        gc = sf0.grid_c
        up_open = (s < sf0.grid_s[0] - 1e-9) | (dx > sf0.grid_dx[-1] + 1e-9) | (
            (c_ > gc[-1] + 1e-9) if gc is not None else (c_ > 1e-9))
        dn_open = (s > sf0.grid_s[-1] + 1e-9) | (dx < sf0.grid_dx[0] - 1e-9) | (
            (c_ < gc[0] - 1e-9) if gc is not None else (c_ < -1e-9))
        # The surface is used only where its summary state represents the portfolio: inside
        # the grid, residual legs proportional, suspension all-or-nothing, and instruments'
        # own states close to their summaries. Every other live state is computed directly
        # from its exact per-instrument state (directive section 4.3). The monotone bracket
        # formerly used to skip such states is not a valid bound: the surface's clamped edge
        # value carries its own approximation error (campaign 46668720586: AIRTELAFRI's direct
        # values fell below the edge value in 32 of 32 beyond-grid states).
        faithful = st.last_faithful
        # Outstanding limit carry beyond the base carry grid is tabulated only coarsely (steps
        # of one log unit), where recovery changes fastest (campaign v0.5.3: DANGCEM locked
        # limit-up states underestimated by 22 pp): computed directly.
        from app.rc2.v3.recovery import CARRY_GRID
        coarse = (car > CARRY_GRID[-1] + 1e-9) | (car < CARRY_GRID[0] - 1e-9)
        need = live & (up_open | dn_open | ~dom | ~faithful | coarse)
        if count:
            beyond[0] += int((live & (up_open | dn_open)).sum())
        if fallback is None or not need.any():
            return vals, V
        fallback.stats["ambiguous"] += int(need.sum())
        ridx = np.arange(m)[rr]
        qq = np.broadcast_to(qm, (ridx.size, n))
        j = np.flatnonzero(need)
        dv, ok = fallback.shares(sc, ridx[j], t, np.asarray(qq[j]), ds, sigma0)
        jj = j[ok]
        vals[:, jj] = dv[ok].T
        return vals, V

    def R(delay: int, t: int, qm: np.ndarray, cm: np.ndarray, rr: np.ndarray | slice = slice(None)) -> np.ndarray:
        """Recoverable obligation if a full recovery of holdings ``qm`` started after ``delay``
        (an amount: states outside the surface domain are computed directly)."""
        vals, V = shares([delay], t, qm, cm, rr, None, False)
        return cm + V * vals[0]

    def Rmany(delays: list[int], t: int, qm: np.ndarray, cm: np.ndarray,
              Ob: np.ndarray | list[np.ndarray] | None = None) -> dict[int, np.ndarray]:
        """``R`` at several delays for all paths with one shared interpolation (the decision
        state); also records how often the state lies outside the surface domain."""
        ds = sorted(set(delays))
        vals, V = shares(ds, t, qm, cm, slice(None), Ob, True)
        return {x: cm + V * vals[i] for i, x in enumerate(ds)}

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

    def on(fn: Any, t: int, mask: np.ndarray) -> np.ndarray:
        """A level function evaluated only on the rows where it is used (+inf elsewhere):
        recoverable amounts outside the surface grid are computed directly, so they are not
        computed for rows that do not need them."""
        out = np.full(m, np.inf)
        idx = np.flatnonzero(mask)
        if idx.size:
            out[idx] = fn(t, q[idx], cash[idx], idx)
        return out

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

    def open_qty(idx: np.ndarray | slice = slice(None)) -> np.ndarray:
        return live[idx] + sched[idx].sum(axis=1)

    def set_target(idx: np.ndarray, target: np.ndarray, t: int) -> None:
        """Bring the total open quantity of paths ``idx`` to ``target`` (per leg): increments
        are scheduled from t+1+L; reductions cancel not-yet-executable tranches first, then live
        quantity, effective from the next session."""
        if idx.size == 0:
            return
        target = np.minimum(np.maximum(target, 0.0), q[idx])
        cur = open_qty(idx)
        inc = np.maximum(target - cur, 0.0)
        sched[idx, min(t + 1 + L, sched.shape[1] - 1)] += inc
        dec = np.maximum(cur - target, 0.0)
        if (dec > 1e-12).any():
            cancelled_q[idx] += dec.sum(axis=1)
            ks = np.flatnonzero(sched[idx, t + 1:].any(axis=(0, 2))) + t + 1
            for k in ks[::-1]:                                  # latest tranches first
                cut = np.minimum(dec, sched[idx, k])
                sched[idx, k] -= cut
                dec = dec - cut
            live[idx] = np.maximum(live[idx] - dec, 0.0)

    def cancel_all(mask: np.ndarray) -> None:
        live[mask] = 0.0
        sched[mask] = 0.0

    def start_full(mask: np.ndarray, t: int, why: int) -> None:
        """Full recovery: repay the obligation in full (selective) or sell everything. Quantity
        already executable keeps executing; only the increment waits for t+1+L."""
        if not mask.any():
            return
        idx = np.flatnonzero(mask)
        if policy.legacy_v031_scheduler:
            had_live = live[idx].sum(axis=1) > 1e-12
            lost_exec[idx] += had_live.astype(int) * (1 + L)
            cancel_all(mask)                                    # v0.3.1 defect (attribution only)
        if policy.recovery == "sell_all":
            set_target(idx, q[idx], t)
            order_mode[idx] = 3
        else:
            pending_now = pend[idx, t + 1:].sum(axis=1)
            qq, ok = plan(t, idx, q[idx], debt()[idx] - pending_now, cash[idx], repay_full=True)
            # Never below what is already open: escalation adds, it does not cancel.
            tgt = np.where(ok[:, None], np.maximum(qq, open_qty(idx)), q[idx])
            set_target(idx, tgt, t)
            order_mode[idx] = np.where(ok, 2, 3)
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
        set_target(good, qq[ok], t)
        order_mode[good] = 1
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
        mark("settled_repayment", mask & ~wo, t)
        Vl = (q * price0 * sc.level[:, t]).sum(axis=1)
        held = mask & wo & (Vl > 1e-9)
        capped[:] |= held
        unsold[:] += np.where(held, Vl, 0.0)                  # held by the lender, not counted as recovered
        returned[:] += np.where(mask & ~wo, Vl, 0.0) + np.where(mask, cash, 0.0)
        A[:] = np.where(wo, 0.0, A)
        C[:] = np.where(wo, 0.0, C)
        P[:] = np.where(wo, 0.0, P)
        q[mask] = 0.0
        cancel_all(mask)
        cash[:] = np.where(mask, 0.0, cash)
        rec_dur[:] = np.where(mask & (rec_start >= 0) & (rec_dur < 0), t - rec_start, rec_dur)
        mat[:] = np.where(mask & (mat == 9), 4, mat)
        status[:] = np.where(mask, 9, status)

    if open_call_age is not None:
        status[:] = 3
        call_t[:] = -int(open_call_age)
        calls[:] = 1
        first["formal_call"][:] = 0
    for k_, amt_ in ist.get("pending") or []:
        pend[:, min(max(1, int(k_)), pend.shape[1] - 1)] += float(amt_)
    oo = ist.get("open_order")
    if oo:
        lv = np.minimum(np.asarray(oo.get("live", np.zeros(n)), dtype=float), q)
        live[:] = lv
        for k_, qq_ in oo.get("scheduled") or []:
            sched[:, min(max(1, int(k_)), sched.shape[1] - 1)] += np.asarray(qq_, dtype=float)
        mode_ = int(oo.get("mode", 1))
        order_mode[:] = mode_
        status[:] = 5 if mode_ >= 2 else 4
        orders_n[:] = 1
        rec_start[:] = 0
    R0_next = float(R(dl["next_observation"], 0, q[:1], cash[:1])[0]) if (
        policy.monitoring == "cri" and policy.origination_capacity is not None) else 1.0
    for t in range(1, H + 1):
        open_ = status != 9
        d0, d1 = day0 + cal_days(t - 1), day0 + cal_days(t)
        dt = d1 - d0
        in_term = t <= T
        covered = c.interest_treatment == "prepaid" and in_term
        r_eff = c.periodic_fee_rate if covered else rate
        acc = np.where(open_, (P + C) * r_eff * dt / 365.0, 0.0)
        A += acc
        interest_accrued += acc
        # Funding cost on the balance the lender actually funded (not financed fees or prepaid interest).
        funding += np.where(open_, P * funded_share * econ.funding_rate * dt / 365.0, 0.0)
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
        # Session trading: tranches due today join the live orders; live orders fill within
        # participation of the session's executable volume at the session price. Decisions
        # below use today's close and affect t+1+L onward.
        live += sched[:, t]
        sched[:, t] = 0.0
        selling = (status >= 4) & (status != 9) & (live.sum(axis=1) > 1e-12)
        if selling.any():
            vol = sc.volume[:, t]
            capq = np.where(selling[:, None], np.minimum(np.minimum(live, q), part * vol), 0.0)
            if policy.pacing == "ac":
                elapsed = np.maximum(0, t - (rec_start + 1 + L))
                tw = np.maximum(1, SELECTIVE_TARGET_SESSIONS - elapsed).astype(float)
                k_ = min(max(float(policy.ac_urgency), 1e-6), 20.0)
                share = np.where(tw <= 1, 1.0, 1.0 - np.sinh(k_ * (tw - 1)) / np.sinh(k_ * tw))
                remaining = live + sched[:, t + 1:].sum(axis=1)
                capq = np.minimum(capq, share[:, None] * remaining)
            frac = np.where(vol > 0, capq / np.maximum(vol, 1e-12), 0.0)
            px = price0 * sc.level[:, t]
            net = px * np.maximum(0.0, 1 - extra - impact_k * sc.sigma[:, t] * np.sqrt(frac))
            netv = (capq * net).sum(axis=1)
            grossv = (capq * px).sum(axis=1)
            q -= capq
            live -= capq
            sold_g += grossv
            sold_n += netv
            pend[:, min(t + settle, pend.shape[1] - 1)] += netv
            filled = netv > 0
            last_sale[:] = np.where(filled, t, last_sale)
            mark("first_sale", filled, t)
            mark("in_term_sale", filled & (t < T), t)
            mark("maturity_sale", filled & (t >= T), t)
            mark("complete_liquidation", filled & (q.sum(axis=1) <= 1e-12), t)
        open_ = status != 9
        Ob = debt()
        # Maturity.
        if t >= T:
            at = open_ & (status == 0) & (mat == 9)
            if at.any():
                breach = Ob > (on(call_level, t, at) if policy.monitoring != "none"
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
                        mark("settled_repayment", msk, t)
                if dflt.any():
                    mat[:] = np.where(dflt, 3, mat)
                    start_full(dflt, t, 3)
                open_ = status != 9
                Ob = debt()
        observe = policy.monitoring != "none" and t % max(1, policy.monitor_every) == 0
        # Monitoring: advisory stages, formal calls, open calls (approved CRI policy and comparators).
        if in_term and observe and open_.any():
            perf = open_ & (status == 0)
            if policy.monitoring == "cri":
                Rd = Rmany([dl["urgent"], dl["call_and_grace"], dl["next_observation"], dl["escalation"], dl["warning"],
                            *[dl[f"wait_{w}"] for w in policy.wait_grid if w < max(1, policy.monitor_every)],
                            *[dl["urgent"] + k for k in range(g + 1)]], t, q, cash,
                           [Ob] if policy.origination_capacity is None else
                           [Ob, Ob * max(R0_next, 1e-12) / max(policy.origination_capacity, 1e-12)])
                if policy.origination_capacity is not None:
                    Rw = policy.origination_capacity * Rd[dl["next_observation"]] / max(R0_next, 1e-12)
                else:
                    Rw = Rd[dl["warning"]]
                Re = Rd[dl["escalation"]]
                new_stage = np.where(Ob > Re, 2, np.where(Ob > Rw, 1, 0))
                warns += perf & (new_stage >= 1) & (stage < 1)
                escs += perf & (new_stage >= 2) & (stage < 2)
                mark("warning", perf & (new_stage >= 1), t)
                mark("escalation", perf & (new_stage >= 2), t)
                stage[:] = np.where(perf, new_stage, stage)
            if policy.monitoring == "cri":
                # The shared CRI decision (identical to the advisory monitor).
                open_call = (status == 3)
                dec = cri_decision(Ob, Rd, dl, open_call, np.where(call_t >= 0, t - call_t, 0), g,
                                   bool(policy.immediate_threshold and c.immediate_recovery_allowed),
                                   on(restore_level, t, status == 3), Rw)
                new_call = perf & dec["new_call"]
                calls += new_call
                call_t[:] = np.where(new_call, t, call_t)
                status[:] = np.where(new_call, 3, status)
                mark("formal_call", new_call, t)
                status[:] = np.where(open_call & dec["cancel"], 0, status)
                start_restore((status == 3) & dec["urgent"], t, 2)
            else:
                new_call = perf & (Ob > on(call_level, t, perf))
                calls += new_call
                call_t[:] = np.where(new_call, t, call_t)
                status[:] = np.where(new_call, 3, status)
                mark("formal_call", new_call, t)
            open_call = status == 3
            if (policy.monitoring == "cri_fixed_grace" and open_call.any() and policy.immediate_threshold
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
            tgt = on(restore_level, t, due_c)
            need_ext = np.maximum(0.0, Ob - tgt)
            full = due_c & (uc < borrower.p_cure_full)
            partial = due_c & ~full & (uc < borrower.p_cure_full + borrower.p_cure_partial)
            pay(need_ext, full)
            pay(need_ext * borrower.partial_fraction, partial)
            cures_f += full
            cures_p += partial
            Ob = debt()
            still = due_c & (Ob > on(call_level, t, due_c) + 1e-9)
            status[:] = np.where(due_c & ~still, 0, status)
            start_restore(still, t, 1)
        # End-of-day re-planning of working restorations on the current residual, with pending
        # proceeds applied: the open quantity is brought to what the plan now requires (top-up
        # scheduled from t+1+L; quantity no longer needed cancelled from the next session).
        working = (status == 4) & (open_qty().sum(axis=1) > 1e-12)
        if working.any() and observe and not policy.legacy_v03_restoration:
            idx = np.flatnonzero(working)
            ob_now = debt()[idx] - pend[idx, t + 1:].sum(axis=1)
            req, ok = plan(t, idx, q[idx], ob_now, cash[idx], repay_full=False)
            if policy.legacy_v031_scheduler:
                req = np.maximum(req, open_qty(idx))            # v0.3.1: top-up only
            set_target(idx[ok], req[ok], t)
            if (~ok).any():
                bm = np.zeros(m, dtype=bool)
                bm[idx[~ok]] = True
                start_full(bm, t, 5)
                restore_failed[:] |= bm
        working5 = (status == 5) & (order_mode == 2) & (q.sum(axis=1) > 1e-12)
        if working5.any() and observe:
            idx = np.flatnonzero(working5)
            ob_now = debt()[idx] - pend[idx, t + 1:].sum(axis=1)
            req, ok = plan(t, idx, q[idx], ob_now, cash[idx], repay_full=True)
            tgt = np.where(ok[:, None], np.maximum(req, live[idx]), q[idx])
            set_target(idx, tgt, t)
            order_mode[idx] = np.where(ok, 2, 3)
        # Completion after the last fill has settled: verify, never assume. The sale window is
        # cumulative from the first recovery order.
        settled = t >= last_sale + settle
        window_over = (rec_start >= 0) & (t >= rec_start + 1 + L + max_sale_sessions)
        idle = (open_qty().sum(axis=1) <= 1e-12) | (q.sum(axis=1) <= 1e-12)
        done4 = (status == 4) & settled & (idle | window_over)
        if done4.any():
            ok = done4 & ((debt() <= on(restore_level, t, done4) + 1e-9) | policy.legacy_v03_restoration)
            status[:] = np.where(ok, 0, status)
            cancel_all(ok)
            rec_dur[:] = np.where(ok & (rec_dur < 0), t - rec_start, rec_dur)
            rec_start[:] = np.where(ok, -1, rec_start)          # a later recovery opens a new window
            fail = done4 & ~ok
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
                set_target(idx, np.where(okp[:, None], qq, q[idx]), t)
            close(done5 & ~topup, t)
        for i, rec in trace.items():
            pxi = price0 * sc.level[i, t]
            rec.append({"t": t, "price": pxi.tolist(), "sigma": sc.sigma[i, t].tolist(),
                        "volume": sc.volume[i, t].tolist(), "x": sc.x[i, t].tolist(),
                        "suspended": sc.susp[i, t].tolist(), "locked": sc.lock[i, t].tolist(),
                        "holdings": q[i].tolist(), "value": float(q[i] @ pxi), "cash": float(cash[i]),
                        "debt": float(debt()[i]), "pending_proceeds": float(pend[i, t + 1:].sum()),
                        "status": int(status[i]), "stage": int(stage[i]), "open_order": open_qty(np.array([i]))[0].tolist(),
                        "live_order": live[i].tolist(),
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
                            "drawdown": dd.as_dict(),
                            "delays": policy.delays(c), "loss_by_cause": loss_by, "sale_window_capped": capped,
                            "trace": trace, "censored": still if censor_at_horizon else np.zeros(m, dtype=bool),
                            "lost_executable_sessions": lost_exec, "cancelled_quantity": cancelled_q,
                            "surface_out_of_domain_share": ood[0] / max(1, ood[1]),
                            "surface_beyond_grid_share": beyond[0] / max(1, ood[1]),
                            "direct_fallback": (dict(fallback.stats) if fallback is not None else None),
                            "open_at_end": still.copy(),
                            "observed_sessions": (H if censor_at_horizon else None)})


def _cal_days(sessions: np.ndarray) -> np.ndarray:
    """Vectorised ``calendar_days`` (5 sessions = 7 days)."""
    s = np.maximum(np.asarray(sessions, dtype=float), 0.0)
    weeks, rest = np.floor(s / 5), np.mod(s, 5)
    return weeks * 7 + rest + np.where(rest > 0, 2.0, 0.0)


def draws_for(m: int, seed: int, periods: int = 130, calls: int = 64) -> dict[str, np.ndarray]:
    """Common borrower draws (identical across exposures and policies)."""
    rng = np.random.default_rng(seed)
    return {"pay": rng.random((m, periods)), "call": rng.random((m, calls)), "mat": rng.random(m)}
