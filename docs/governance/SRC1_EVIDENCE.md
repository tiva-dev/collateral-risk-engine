# SRC-1 evidence record

This record maps every acceptance criterion in [SANDBOX_RELEASE_ACCEPTANCE.md](SANDBOX_RELEASE_ACCEPTANCE.md) to the software that implements it, the automated tests that check it and, where the criterion is financial, the real-data run that evidences it.

**Engine:** `rc2-v0.3.2`. **Product:** `src-1`. **Branch:** `src1/sandbox-release`.

Run identifiers are filled in as the runs complete. A criterion marked **met** has its software, its tests and its evidence. A criterion that is not met is listed with its consequence for the supported scope.

## Financial qualification

| ID | Software | Tests | Real-data evidence | Status |
|---|---|---|---|---|
| F1.1 | `lifecycle.run`: orders as live and scheduled tranches (`set_target`, `open_qty`); escalation raises the target and never cancels executable quantity | `test_escalation_keeps_executable_orders_filling`, `test_new_quantity_waits_for_latency_and_no_fill_uses_a_later_close` | — (deterministic) | met |
| F1.2 | Counter `executable_sessions_lost_to_replanning` | `test_v031_scheduler_reproduces_the_gap_and_its_counterfactual_cost` (legacy > 0, v0.3.2 = 0) | 0 in all 66 cases (runs 46312847743 US, 46315321697 NGX) | met |
| F1.3 | `Policy.legacy_v031_scheduler` (attribution only, rejected in admissible mode) | as F1.2, plus the deterministic adverse-jump counterfactual (loss 12.879 under v0.3.2 vs 16.791 under v0.3.1) | GTCO NGN 100m, 25 Nov 2026 (46315321697), at 60.3% and 25% LTV: the v0.3.1 scheduler loses sessions on 1 of 2,000 paths, v0.3.2 on none. Under v0.3.2's decisions path 829 has no escalation gap (identical proceeds 59.95m and loss 2.07m under both schedulers) | met |
| F1.4 | Cumulative window from the first recovery order; pending proceeds in every residual test | `test_sale_window_is_cumulative_and_pending_proceeds_count` | — | met |
| F1.5 | Verification after settlement (v0.3.1, preserved) | existing regression suite | — | met |
| F2.1 | `recovery.build_surfaces` (shared-path multi-delay build, **two-sided** carry, grid to the simulator's volatility cap, ±3 sd volume state); `engine.recovery_validation` (decision estimate = surface in domain, direct outside it, against direct on an independent seed) | `test_vectorised_surface_interpolation_equals_the_nested_reference` | Supported scope: max overestimate NGX 3.3 / US 4.4 pp, max underestimate 4.7 / 2.9 pp, mean absolute 0.8 / 1.5 pp. Fails: DANGCEM 2bn July (5.1 pp) and UBA 2bn July (5.2 pp), both excluded. The first NGX run (46312847743) found underestimates up to 69 pp from clipped positive carry, corrected (A-46) and rerun | met for the supported scope |
| F2.2 | Near-threshold disagreement, decision vs direct seed B | — | Within noise + 3 pp in every supported case; DANGCEM fails at 5m (25 Nov), 100m and 2bn | met for the supported scope |
| F2.3 | `RecoverySurface.in_domain`; the monitor uses `recoverable_direct_multi` at the exact state; the lifecycle reports `surface_out_of_domain_share` (paths still holding collateral) | `test_product` (the monitor's direct values) | Out-of-domain share at the recommended amount: NGX 0.5–7.9%, US 0.3–2.5% | met |
| F3.1 | `Policy.delays` (`grace_k` = L+k); `cri_decision` takes R at L+g_rem exactly | `test_urgent_rule_uses_the_exact_remaining_grace_delay_not_an_interpolation` | — | met |
| F3.2 | `safe_wait` (prefix rule on `wait_grid`, never beyond it) | `test_safe_wait_is_a_prefix_and_never_beyond_the_grid` | — | met |
| F3.3 | One decision function, `lifecycle.cri_decision`, used by both the lifecycle and `engine.monitor` | `test_lifecycle_and_decision_function_agree_on_the_same_state`, `test_monitoring_an_open_call_models_its_remaining_grace` | — | met |
| F3.4 | `monitor(current_capacity=…)`; product `refresh-capacity` job; otherwise labelled `APPROXIMATION` | `test_product` | — | met |
| F4.1 | src1q `stress_at_recommended` | — | Every case reported. Supported scope, at the recommended amount: no cure ≤ 1.7 bp (NGX) / 5.8 bp (US); no cure and no repayment or refinancing ≤ 1.7 / 5.8 bp; execution restricted ≤ 9.0 / 8.2 bp | met |
| F4.2 | Reconciliation and unresolved counters (v0.3.1) | `test_lifecycle_cash_flows_reconcile` | Reconciliation ≤ 1.5e-15, 0 unresolved paths in all 66 cases | met |
| F4.3 | `LifecycleResult.incidence`: horizons beyond the observed history are None; censored and closed counted apart; replay `observed_so_far` | `test_replay_suppresses_horizons_beyond_the_observed_history` | — | met |
| F4.4 | Events `in_term_sale`, `maturity_sale`, `complete_liquidation`, `settled_repayment`; `full_recovery` reported as `full_recovery_order` | `test_order_sale_liquidation_repayment_and_loss_are_separate_events` | — | met |
| F5.1 | src1q: three independent builds (fresh outer seed, so fresh surface inner seeds) | — | All 66 cases pass (largest final-LTV range 2.2 pp, DANGCEM 2bn Nov; supported scope ≤ 1.2 pp) | met |
| F5.2 | `decision(escalate=True)` by default in the engine, the Lab and the product; `decision_status` `CONFIRMED` / `CONFIRMED_AFTER_ESCALATION` / `UNCONFIRMED`; the product recommends only a confirmed amount | `test_product` (only a confirmed decision can be booked) | All 198 builds (66 cases × 3) CONFIRMED | met |
| F5.3 | `app/product/scope.py` (`src1-scope-2`): out-of-scope requests return `OUT_OF_SCOPE` before any computation | `test_supported_scope_excludes_unqualified_segments` | Segment table below | met |
| F5.4 | src1c: tenors 91/182/365 × capitalised/serviced × refinancing on/off | — | 72 of 72 combinations CONFIRMED (NGX GTCO 100m, banks 100m, MTNN 5m; US AAPL 25m, diversified 25m, SPY 250k) | met |
| F6 | — | Financial regression (34), RC2 v3, breakpoints, origination, Lab, eligibility, product suites (CI) | Staging operational report: RC1 GTCO risk-supported LTV 1.0947% reproduced (0.010946805) | met |
| F7 | Lab v0.2 outputs labelled as a quarantined legacy surface, behind `/admin` (internal operator keys only); rc2adm `paired_success` | Lab tests | Run 46312217367: NGX 84 successful paired outcomes of 140 eligible (917 of 1,057 dates excluded by eligibility; 56 degraded for every method); US 575 of 605 | met |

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
| P8 | Control Centre tabs Loans (RC2), Recommendations, Sandbox (`app/platform/console/app.js`) | `node --check`; every view calls an API covered by the product and API tests | Staging serves the console (HTTP 200). A signed-in visual check was not performed: it needs an API key typed into the browser, which the agent does not do | met, except the signed-in visual check (optional founder check) |
| P9 | `/docs` (OpenAPI), [INTEGRATION_GUIDE.md](../product/INTEGRATION_GUIDE.md), [SUPPORTED_SCOPE.md](../product/SUPPORTED_SCOPE.md), [DATA_REQUIREMENTS.md](../product/DATA_REQUIREMENTS.md) | — | met |

## Sandbox qualification

| ID | Software | Tests | Status |
|---|---|---|---|
| S1 | Tenant-scoped queries; row-level security on all `product_*` tables (migration 9) | `test_permissions_and_isolation`, `test_product_api_roles_isolation_and_sandbox_only` | Staging: the standing sandbox tenant reading the demonstration loan gets 404 | met |
| S2 | Product roles (viewer, operator, approver by grant); `/admin` limited to internal operator keys; admin keys issued to the internal tenant only | as S1 | met |
| S3 | `append_audit` on every create, approve, execute, clock and overlay action | `test_end_to_end_sandbox_workflow` (chain verifies) | Staging: the src1-demo audit chain verifies (158 records after the final run) | met |
| S4 | Idempotency keys; job lease and resume (`pending_jobs`, `run_job` is safe to repeat); one execution per session; kill switches | `test_end_to_end_sandbox_workflow`, `test_kill_switch_stops_recurring_monitoring`, API idempotency test | met |
| S5 | Product evaluation jobs on the `cri-product` runner; monitoring with the direct estimator, no conditional lifecycle | — | Staging (46375172284): origination at 2,000 paths 116 s compute, 152 s wall (limit 20 min); 10-loan monitoring pass 2.9 s (limit 180 s; 5.8 s in 46368673896); loan read p50 0.16 s, p95 0.19 s (limit 1 s). A synchronous Lab v3 decision exceeds one 300 s request, so decisions run as jobs | met |
| S6 | `infra/scripts/src1_e2e.py` (gated deploy step) | — | Final staging run **46375172284**, all simulated: GTCO NGN 80m portfolio (eligible, in scope) → evaluation job on `cri-product` (2,000 paths; 116 s compute, 152 s wall) → CONFIRMED NGN 37.0m (46.4%), bound by the 50% institutional ceiling; requested 24.0m within it → booked → stage 0 → 40% price overlay → stage 4, urgent recovery recommended → plan job (91 s) → operator approval refused; same approver twice refused; second approver approves → 2 simulated sales at the bid, both settled → AWAITING_SETTLEMENT → closed `repaid_from_recovery`, surplus collateral released. 8 of 8 loan events received with valid signatures; audit chain valid (158 records); isolation probe 404 | met |
| S7 | Overlays for sandbox tenants only; overlaid results in hypothetical-stress mode, labelled `simulated_prices` | `test_portfolio_eligibility_update_and_overlay_isolation` | met |

## Segment qualification (F5.3)

| Market | Segment | Cases | Result |
|---|---|---|---|
| NGX | GTCO, ZENITHBANK, ACCESSCORP, UBA, MTNN, banks; ≤ NGN 100m (5m, 100m) | 24 | **Supported** |
| NGX | the same instruments at NGN 2bn | 12 | **Excluded**: UBA 2bn July F2.1 5.2 pp |
| NGX | DANGCEM, any size | 6 | **Excluded**: F2.2 fails in 5 of 6 cases; 2bn July F2.1 5.1 pp |
| US | AAPL, AAPL + cash, TSLA, SPY, QQQ, diversified; ≤ USD 25m (250k, 25m) | 24 | **Supported** |
| Both | tenors 91 / 182 / 365 days, capitalised / serviced, refinancing allowed / not | 72 | **Supported** |

## Runs

| Run | What | ID |
|---|---|---|
| CI | Lint, types, all suites (546 passed on the first full run) | 46311038632 and later |
| Validation | src1q-US, src1c-US | 46312847743 |
| Validation | src1q-NGX, src1c-NGX after the carry correction | 46315321697 |
| Validation | rc2adm (paired denominators) | 46312217367 |
| Staging deploy | migration 9, RC2 v0.3.2, product API | 46324264149 (revisions ab1b4d7) |
| Product runner | Terraform plan / apply: cri-product job and invoker roles | 46323573681 / 46323889957 |
| Staging demonstration | S5, S6 (first complete run; final run with clean webhook evidence) | 46368673896; **46375172284** |

## Defects found during qualification (all corrected in SRC-1)

| # | Found by | Defect | Correction |
|---|---|---|---|
| 1 | src1q NGX (46312847743) | Positive outstanding carry was clipped to 0 in the recovery surfaces, underestimating recovery by up to 69 pp (DANGCEM 2bn) and 24 pp (ACCESSCORP 2bn) | Two-sided carry grid (A-46); NGX rerun 46315321697 |
| 2 | First staging demonstration (46314304281) | The API started `cri-backtest` with argument overrides, which `run.invoker` does not permit, so the evaluation was never started (the job had no execution) | Dedicated `cri-product` runner with fixed arguments; invoker roles for the API and worker (Terraform 46323889957) |
| 3 | Operational report (46324264149) | A synchronous Lab v3 decision exceeds the 300 s request limit now that verification and escalation are on by default | Decisions run as product jobs; the report records the timeout. Paths were not reduced |
| 4 | Demonstration 46368673896 | The sandbox receiver checked one secret where several endpoints share its URL (9 of 26 receipts counted valid) | The receiver verifies against every active endpoint at its URL; the demonstration deactivates earlier endpoints |
| 5 | Codex review on #74 | Full-recovery plans converted to sell-all; simulated fills at the close, not the bid; overlays composed retroactively; borrower label typed as a number | Fixed with regression tests |
