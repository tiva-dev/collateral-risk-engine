# Requirements traceability: approved financial requirements and their permanent guards

The same problems kept coming back in successive methodologies. The collateral-funded cure is the clearest case: ADR-007/008 fixed it, and RC2 v0.3 broke it again. This record lists every approved or validated financial requirement, with:

- where it is implemented in the current successor (RC2 v0.3.1);
- the permanent test that guards it.

A new methodology may not remove or weaken a requirement here without a reviewed, approved decision. That decision is recorded in `DECISIONS.md`, and its row here is updated in the same change.

## Status values

| Status | Meaning |
|---|---|
| **guarded** | Implemented, with a permanent deterministic or invariant test |
| **evidence pending** | Implemented and tested; real-data evidence not yet produced or still being reviewed |
| **open** | Not yet met |

## 1. Recovery semantics

| Requirement | Source | Implementation | Permanent guard | Status |
|---|---|---|---|---|
| Collateral-funded restoration is sized on the post-sale, post-settlement residual. A sale also removes collateral, so the external-cure amount is never used as the sale target | ADR-007, ADR-008; PR #59 (joint sizing); #71 §2 | `lifecycle.run → plan()` | `test_collateral_funded_restoration_sells_for_the_residual_not_the_external_cure` (V=100, debt 80, 50% target: sale 62.5, never 30); `test_restoration_on_a_diversified_residual_and_pledged_cash` | guarded |
| Interest and costs to settlement enter the sizing; proceeds are applied only when they settle | ADR-011; ADR-008 | `plan()` (interest over L+1+exec+settle); settlement queue | `test_interest_and_costs_are_included_and_restoration_is_verified_after_settlement` | guarded |
| A filled target does not imply restoration: verify on the residual after the last fill settles | #71 §2 | completion check in `run()` | `test_market_recovery_during_an_order_does_not_imply_restoration_without_verification`; `test_partial_fills_keep_the_loan_in_recovery_until_the_last_fill_settles` | guarded |
| No chasing a shrinking capacity: a failed verification goes to full recovery | PR #59 | `run()` → `start_full` (cause 5) | `test_market_recovery_during_an_order_does_not_imply_restoration_without_verification` | guarded |
| Only what sells within 10 sessions at the participation cap counts towards the need; if that cannot cover it, sell what repays the debt in full, or everything | PR #65 | `SELECTIVE_TARGET_SESSIONS`; `plan()` caps; `start_full` | `test_insufficient_recovery_goes_to_full_recovery_and_reconciles_unsold_collateral` | guarded |
| Validated price-risk buffer: 1.645 σ √days, floor 2%, cap 50% | `app/candidate/lifecycle.py` selective orders | `plan().unit` | `test_collateral_funded_restoration_sells_for_the_residual_not_the_external_cure` (its exact sale of 62.5 depends on the 2% floor) | guarded |
| Execution latency postpones sales; orders are quantities; fills are limited by participation × executable volume | ADR-008; #71 §2 | execution block | `test_execution_delay_postpones_the_first_sale`; `test_partial_fills_…` | guarded |
| Unsold collateral and residual claims are reconciled explicitly when the execution window ends | #71 §2 | `close()` → `unsold_at_window_end` | `test_insufficient_recovery_…` | guarded |
| Re-planning on market changes: open orders are topped up on the residual after open orders and pending proceeds | #71 §2; `app/candidate/lifecycle.py` top-up | re-planning block | `test_open_restoration_order_is_topped_up_when_the_market_moves_against_it` | guarded |
| Missing data never triggers an automatic sale; it restricts borrowing and escalates for review | ADR-007 (C3) | operational: `app/liquidation/planning.py` (`data_review`). v3 monitoring path: see §4 | `app/tests/test_unified_liquidation_planning.py::test_data_review_plans_no_sale` | guarded (operational); v3 advisory path: §4 |

## 2. Intervention policy (founder decisions, PR #70 comments 7253783151 and 7253909143)

| Requirement | Implementation | Permanent guard | Status |
|---|---|---|---|
| The approved CRI policy is implemented and never silently replaced by a policy that lends more. Conventional 65/75/85% and v0.3 fixed grace are labelled comparators only | `engine.decision`; `comparator_policies` | `test_decision_never_substitutes_a_comparator_policy` | guarded |
| Five-stage model: warning/restrict, escalated advisory, formal call, recovery, reversible transitions, all derived from current conditional recoverability | `lifecycle.run` (CRI) | `test_debt_above_warning_but_below_maintenance_is_advisory_not_a_call`; `test_volatility_only_change_moves_stage_without_price_change` | guarded |
| Dynamic safe waiting: recoverability surfaces at feasible action delays extend the validated immediate-versus-grace comparison; no fixed timer as the sole trigger | `Policy.delays`; `Model.surfaces_for` | `test_open_call_is_cancelled_when_the_market_restores_the_loan_and_no_sale_on_timer_alone` | guarded |
| Enforceable notice and grace rights are respected; immediate action needs contractual authority | `ContractTerms.immediate_recovery_allowed` | `test_urgent_recovery_requires_contractual_authority` | guarded |
| No automatic restoration to a new-origination LTV | `Policy.restore_to` (escalation-clear) | `test_restoration_level_is_not_a_new_origination_ltv` | guarded |
| Five-session first-formal-call constraint (5% is a provisional research setting), measured on the integrated lifecycle. It cannot be passed on low expected loss alone | `Appetite.p_first_call_5_sessions` | `test_excessive_first_week_call_probability_fails_even_with_low_expected_loss` | guarded |
| Early actual-sale probability is reported separately | `p_first_sale_5_sessions`; incidence tables | `test_early_actual_sale_probability_is_reported_separately_from_calls` | guarded |
| Lender-facing profile at the recommended, requested and ceiling amounts on common paths: cumulative incidence (5 sessions, 1/3/6/12 months, maturity) of warning, escalation, call, order, sale, full recovery and loss; conditional timing; censoring; severity; tail; cost; retained collateral | `engine.profiles`; `LifecycleResult.incidence` | `test_rc2_v3.py::test_profiles_and_incidence` | guarded |
| Avoidable intervention is a retrospective counterfactual metric, never a decision-time target | `summary(baseline_loss)` docstring; not a default appetite field | — | guarded by design |

## 3. Contract and cash flows

| Requirement | Source | Permanent guard | Status |
|---|---|---|---|
| Point-in-time settlement (NGX T+3 → T+2 from 28 Nov 2025 → T+1 from 1 Jun 2026); never the static profile T+2 | `MARKET_ONBOARDING.md`; `app/rc2/settlement.py`; #71 §4 | `test_point_in_time_settlement_is_not_the_static_profile`; v3 `build` uses `settlement_days(market, decision_date)` | guarded |
| `refinancing_allowed` is respected at maturity | contract input; #71 §5 | `test_refinancing_not_allowed_means_no_refinancing_at_maturity` | guarded |
| Fee-financed and prepaid disbursement and receipts, checked against cash flows computed independently | #71 §5 | `test_independent_cash_flow_case_prepaid_fee_financed` | guarded |
| Interest accrues on calendar days and capitalises at contractual boundaries; monitoring frequency does not change balances | ADR-011 | `app/tests/test_financial_correctness_nov26.py`; v3 uses `calendar_days` | guarded |
| Cross-currency lending is unsupported | founder directive | `eligibility.check_instrument` → `cross_currency_unsupported`; `test_cross_currency_is_unsupported` | guarded |

## 4. Market data (gate #69)

| Requirement | Implementation | Permanent guard | Status |
|---|---|---|---|
| No volume derived from the position size or a liquidation horizon in admissible assessments | `eligibility` (`assumed_volume_inadmissible`); v3 `build(mode="admissible")` | `test_eligibility.py` | guarded |
| Explicit liquidity overrides only in a labelled hypothetical stress mode, never returned as lending decisions | `build(mode=…)`; `decision.status` | `test_eligibility.py::test_engine_refuses_liquidity_overrides_and_unsupported_dates` | guarded |
| Versioned point-in-time eligibility contract; `UNSUPPORTED_DATA` with reasons; missing vs observed zero volume; holidays and gaps; stale data; size independence; mixed portfolios | `app/rc2/eligibility.py` | `test_eligibility.py` | guarded |
| A close at a price limit is not evidence of zero executable quantity. Up-limit closes never restrict a sale | `scenarios.simulate(limit_volume="empirical")`; `market.limit_down_evidence` | `test_rc2_v3.py::test_upper_limit_does_not_restrict_sales` | guarded |
| Limit-event counts state their denominators (all rows vs confirmed-trading pairs) | `SessionAudit.limit_events_traded`, `traded_return_pairs` | `test_rc2_v3.py::test_limit_events_have_denominators` | guarded |

## 5. Search and statistical acceptance

| Requirement | Source | Permanent guard | Status |
|---|---|---|---|
| Exact v0.2 breakpoint search and final-amount verification | Report 20 §3 | `test_rc2_v3_breakpoints.py`; `test_final_amount_is_verified_and_feasible` | guarded |
| The chosen amount is validated on independent paths and several seeds, with estimation uncertainty reported and no imposed buffer | #71 §5 | `engine.verify_independent`; `test_rc2_v3.py::test_independent_verification` | guarded |
| Common seeds across sizes, liquidity assumptions and contract variants | #71 §5 | `engine.common_seed`; `test_borrower_and_contract_change_the_lifecycle_on_identical_paths` | guarded |
| Recovery-surface validation on heterogeneous mid-path states (carry, suspension, debt growth), both call and urgent surfaces, maximum errors and near-threshold misclassification | #71 §5 | `engine.recovery_validation` | evidence pending |

## Operational path and the candidate: disclosed difference

The v0.3.1 policy runs in the integrated lifecycle (origination and validation) and in the Lab's advisory monitoring endpoint (`POST /admin/lab/v3/monitor`), with the same surfaces and stage rules.

The operational monitoring service (`app/monitoring/service.py`) and the staging shadow still run frozen RC1, by design: RC1 may not be changed. Integrating v0.3.1 into operational monitoring is a production-path change and needs approval. Until then, v0.3.1 monitoring is advisory research only.

## Reopened findings

R20-2, R20-5 and the R19 recovery-semantic regression are reopened in `REVIEW_FINDINGS_REGISTER.md`. They close only with code, a test and real-data evidence.
