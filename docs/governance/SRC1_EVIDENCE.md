# SRC-1 evidence record

This record maps every acceptance criterion in [SANDBOX_RELEASE_ACCEPTANCE.md](SANDBOX_RELEASE_ACCEPTANCE.md) to the software that implements it, the automated tests that check it and, where the criterion is financial, the real-data run that evidences it.

**Engine:** `rc2-v0.3.2`. **Product:** `src-1`. **Branch:** `src1/sandbox-release`.

Run identifiers are filled in as the runs complete. A criterion marked **met** has its software, its tests and its evidence. A criterion that is not met is listed with its consequence for the supported scope.

## Financial qualification

| ID | Software | Tests | Real-data evidence | Status |
|---|---|---|---|---|
| F1.1 | `lifecycle.run`: orders as live and scheduled tranches (`set_target`, `open_qty`); escalation raises the target and never cancels executable quantity | `test_escalation_keeps_executable_orders_filling`, `test_new_quantity_waits_for_latency_and_no_fill_uses_a_later_close` | — (deterministic) | met |
| F1.2 | Counter `executable_sessions_lost_to_replanning` | `test_v031_scheduler_reproduces_the_gap_and_its_counterfactual_cost` (legacy > 0, v0.3.2 = 0) | src1q: `lost_executable_sessions_at_final` in every case | RUN |
| F1.3 | `Policy.legacy_v031_scheduler` (attribution only, rejected in admissible mode) | as F1.2, plus the declining-path counterfactual (loss 12.879 vs 16.791) | src1q GTCO NGN 100m, 25 Nov 2026: `scheduler_counterfactual` (path 829 and all paths) | RUN |
| F1.4 | Cumulative window from the first recovery order; pending proceeds in every residual test | `test_sale_window_is_cumulative_and_pending_proceeds_count` | — | met |
| F1.5 | Verification after settlement (v0.3.1, preserved) | existing regression suite | — | met |
| F2.1 | `recovery.build_surfaces` (shared-path multi-delay build, carry dimension, grid to the simulator's volatility cap, ±3 sd volume state); `engine.recovery_validation` (decision estimate = surface in domain, direct outside it, against direct on an independent seed) | `test_vectorised_surface_interpolation_equals_the_nested_reference` | src1q: `recovery_validation.{call,urgent}.criteria` | RUN |
| F2.2 | Near-threshold disagreement, decision vs direct seed B | — | src1q: `near_threshold_misclassification` | RUN |
| F2.3 | `RecoverySurface.in_domain`; the monitor uses `recoverable_direct_multi` at the exact state; the lifecycle reports `surface_out_of_domain_share` (paths still holding collateral) | `test_product` (the monitor's direct values) | src1q: `at_final.surface_out_of_domain_share` | RUN |
| F3.1 | `Policy.delays` (`grace_k` = L+k); `cri_decision` takes R at L+g_rem exactly | `test_urgent_rule_uses_the_exact_remaining_grace_delay_not_an_interpolation` | — | met |
| F3.2 | `safe_wait` (prefix rule on `wait_grid`, never beyond it) | `test_safe_wait_is_a_prefix_and_never_beyond_the_grid` | — | met |
| F3.3 | One decision function, `lifecycle.cri_decision`, used by both the lifecycle and `engine.monitor` | `test_lifecycle_and_decision_function_agree_on_the_same_state`, `test_monitoring_an_open_call_models_its_remaining_grace` | — | met |
| F3.4 | `monitor(current_capacity=…)`; product `refresh-capacity` job; otherwise labelled `APPROXIMATION` | `test_product` | — | met |
| F4.1 | src1q `stress_at_recommended` | — | src1q every case | RUN |
| F4.2 | Reconciliation and unresolved counters (v0.3.1) | `test_lifecycle_cash_flows_reconcile` | src1q: `reconciliation_max_error`, `unresolved_paths` | RUN |
| F4.3 | `LifecycleResult.incidence`: horizons beyond the observed history are None; censored and closed counted apart; replay `observed_so_far` | `test_replay_suppresses_horizons_beyond_the_observed_history` | — | met |
| F4.4 | Events `in_term_sale`, `maturity_sale`, `complete_liquidation`, `settled_repayment`; `full_recovery` reported as `full_recovery_order` | `test_order_sale_liquidation_repayment_and_loss_are_separate_events` | — | met |
| F5.1 | src1q: three independent builds (fresh outer seed, so fresh surface inner seeds) | — | src1q `reproducibility.passes` | RUN |
| F5.2 | `decision(escalate=True)` by default in the engine, the Lab and the product; `decision_status` `CONFIRMED` / `CONFIRMED_AFTER_ESCALATION` / `UNCONFIRMED`; the product recommends only a confirmed amount | `test_product` (only a confirmed decision can be booked) | src1q `decision.decision_status` | RUN |
| F5.3 | `app/product/scope.py`: out-of-scope requests return `OUT_OF_SCOPE` before any computation | `test_product` | segment table below | RUN |
| F5.4 | src1c: tenors 91/182/365 × capitalised/serviced × refinancing on/off | — | src1c | RUN |
| F6 | — | financial regression (32), RC2 v3, breakpoints, origination, Lab, eligibility suites | staging RC1 GTCO 1.0947% | RUN |
| F7 | Lab v0.2 surfaces behind `/admin` (internal operator keys only); rc2adm `paired_success` | — | rc2adm successful paired denominators | RUN |

## Institutional product

| ID | Software | Tests | Status |
|---|---|---|---|
| P1 | `POST/GET /product/policies`, `/approve`; `app/rc2/v3/schema.py` domains (`restore_to` enum, whole numbers, ranges; attribution switches rejected) | `test_policy_validation_rejects_out_of_domain_inputs`, `test_product_api_roles_isolation_and_sandbox_only` | met |
| P2 | `POST/PUT/GET /product/portfolios`, per-holding eligibility | `test_portfolio_eligibility_update_and_overlay_isolation` | met |
| P3 | `POST /product/loans` → job; `GET /product/jobs/{id}`; `compute.summarise` | `test_end_to_end_sandbox_workflow` | met |
| P4 | Simulated ledger: drawdown, interest, payments, sales, settlement, write-off, release | `test_end_to_end_sandbox_workflow` | met |
| P5 | `monitor_loan` / `monitor_all`; recurring pass from the 5-minute tick (`product-pass` job); kill switch `rc2_advisory_monitoring` | `test_end_to_end_sandbox_workflow`, `test_kill_switch_stops_recurring_monitoring` | met |
| P6 | Recommendations; unified-planner plan job (`engine.recovery_plan`); four-eyes; simulated execution within participation × volume; settlement; post-sale verification | `test_end_to_end_sandbox_workflow` | met |
| P7 | `product.emit` → `webhook_deliveries` (signed at delivery); [WEBHOOKS.md](../product/WEBHOOKS.md) | `test_end_to_end_sandbox_workflow` (one delivery per event) | met |
| P8 | Control Centre tabs Loans (RC2), Recommendations, Sandbox | browser check in staging | RUN |
| P9 | `/docs` (OpenAPI), [INTEGRATION_GUIDE.md](../product/INTEGRATION_GUIDE.md), [SUPPORTED_SCOPE.md](../product/SUPPORTED_SCOPE.md), [DATA_REQUIREMENTS.md](../product/DATA_REQUIREMENTS.md) | — | met |

## Sandbox qualification

| ID | Software | Tests | Status |
|---|---|---|---|
| S1 | Tenant-scoped queries; row-level security on all `product_*` tables (migration 9) | `test_permissions_and_isolation`, `test_product_api_roles_isolation_and_sandbox_only`; staging isolation probe | RUN |
| S2 | Product roles (viewer, operator, approver by grant); `/admin` limited to internal operator keys; admin keys issued to the internal tenant only | as S1 | met |
| S3 | `append_audit` on every create, approve, execute, clock and overlay action | `test_end_to_end_sandbox_workflow` (chain verifies) | RUN (staging) |
| S4 | Idempotency keys; job lease and resume (`pending_jobs`, `run_job` is safe to repeat); one execution per session; kill switches | `test_end_to_end_sandbox_workflow`, `test_kill_switch_stops_recurring_monitoring`, API idempotency test | met |
| S5 | — | — | RUN (staging) |
| S6 | `infra/scripts/src1_e2e.py` | — | RUN (staging) |
| S7 | Overlays for sandbox tenants only; overlaid results in hypothetical-stress mode, labelled `simulated_prices` | `test_portfolio_eligibility_update_and_overlay_isolation` | met |

## Segment qualification (F5.3)

Filled from the src1q and src1c runs.

## Runs

| Run | What | ID |
|---|---|---|
| CI | Lint, types, all suites | — |
| Validation | src1q, src1c, rc2adm | — |
| Staging deploy and demonstration | migration 9, S5, S6 | — |
