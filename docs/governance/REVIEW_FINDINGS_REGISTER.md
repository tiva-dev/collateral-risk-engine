# Register of independent-review findings

A finding is **closed** only with all three of:

- the code correction;
- a test;
- financial evidence from a successful run.

Partial corrections stay **open**. This register is updated with every report.

| ID | Source | Finding | Correction | Test | Evidence | Status |
|---|---|---|---|---|---|---|
| R18-1 | Report 18 review §1 | Compare selective recovery with constrained stochastic optimisation and MPC | — | — | — | **Open** |
| R18-4 | §4 | Tail framework: EVT, reverse stress, structural tail validation | Framework document only | — | — | **Open** |
| R18-3 | §3 | Challenger forecasts as inputs to scenario simulations | — | — | — | **Open** |
| R18-6 | §6 | Federated cure, slippage and duration linked to the lifecycle | v0.3 lifecycle has the inputs (`Borrower`) | — | — | **Open** |
| R19-1 | Report 19 review §1 | GTCO 1.09%: the first-passage mechanism | #68 trace; v0.3 removes the haircut rescaling from origination | `test_rc2_origination`, `test_rc2_v3` | Run 46254459440: GTCO 53.6–60.3% (selected policy), 12.9–23.1% under CRI recoverability monitoring, all verified | **Closed** |
| R19-5 | §5 | NGX exchange-calendar and volume-data defects | v0.3 session classes (calendar, zero vs missing, suspected suspension, limit events, off-calendar rows) | `test_session_classes_keep_zero_volume_apart_from_missing` | Per-instrument session audit in every v0.3 result | **Open**: the rule calendar lacks announced closures; RC1's estimator still counts zero-volume sessions as missing in `volume_share` (v0.3 does not use it) |
| R19-4 | §4 | Lending Lab in the Control Centre | Deployed (#68) | Route and browser tests | Deploy 46213803952 | Closed for v0.2; v0.3 integration in this change |
| R20-2 | Report 20 review §2; reopened by #71 §3 | Very low capacity (DANGCEM and others), incl. DANGCEM 13 Jan 2020 | v0.3 direct recovery; v0.3.1: limit-event denominators, empirical limit-down volume, upper limits unrestricted, process variants (carry, variance ratio, residual mode, volatility dynamics) | `test_limit_events_have_denominators`, `test_upper_limit_does_not_restrict_sales` | Held-out process calibration and path traces pending (parts `procdiag`, `rc2v31`) | **Reopened** |
| R20-3 | §3 | Non-monotone expected loss; 126 loss-budget violations | v0.2: exact breakpoint search plus profile re-verification with step-down; v0.3: discontinuity-aware search verified at the final rounded amount | `test_rc2_v3_breakpoints` (constructed higher-exposure-lower-loss example), `test_final_amount_is_verified_and_feasible` | Run 46250810305: 0 violations (v0.2, 3,263 results). Runs 46250810305 and 46254459440: 68/68 v0.3 decisions satisfied at the final amount; dense-check gaps ≤ 2.3% of value | **Closed** |
| R20-4 | §4 | Risk-appetite frontier | v0.3 frontier (8 appetites; credit, cash, EL lifetime and annualised, ES, income, costs, capital, return on capital, borrower outcomes) | `test_frontier_and_comparison_on_common_paths` | Pending run | **Open**: needs an institutional appetite decision |
| R20-5 | §5; reopened by #71 §2, §5 | Complete lifecycle | v0.3.1: unified-planner restoration on the residual, verification after settlement, full recovery without chasing, refinancing_allowed, point-in-time settlement, censoring | `test_financial_regressions.py` (17 deterministic cases) | Real-data rerun pending | **Reopened** |
| R20-6 | §6 | Market-data model | v0.3 session classes, estimated volume dynamics, partial execution, scenarios independent of size; return model on confirmed-trading sessions (A-35) | `test_positive_low_volume_is_partial_execution_not_zero`, `test_return_model_basis_and_decomposition_are_reported` | Run 46254459440 evidence per instrument | **Open**: announced NGX closures not in the calendar; confirmed suspension source; jump/limit-lock return process (R21-3) |
| R20-7 | §7; #71 §1 | Intervention from financial consequences | v0.3.1: the approved five-stage CRI policy with dynamic safe waiting (recoverability at feasible action delays); comparators labelled; the joint policy search is removed | Founder-decision tests in `test_financial_regressions.py` | Real-data rerun pending | **Open** |
| R20-8 | §8; #71 §6 | Controlled comparisons with 50 / 64.6 / 78.8 / 80% references | v0.3.1 `compare`: references above the ceiling are evaluated at the ceiling and labelled `capped_at_ceiling` (never relabelled as 80%); profiles at recommended / requested / ceiling amounts on common paths | `test_frontier_and_comparison_on_common_paths`, `test_profiles_and_incidence` | Pending run | **Reopened** (capped-amount labelling) |
| R20-9 | §9 | Assumption inventory; instrument-level tests | Inventory A-01…A-37; real-data instrument cases | Synthetic permanent tests; real-data cases in validation part `rc2v3` | Run 46254459440 | **Closed** |
| R19-RC1 | Report 19 | RC1 data-quality gate refuses MTNN, DANGCEM, AIRTELAFRI on observed volume | Not changed in RC1 (frozen); v0.3 does not gate on it | — | — | Open for RC1 (by design) |
| R21-1 | Report 21 (internal) | The v0.3 engine selected conventional maintenance because it lent more | Withdrawn: substitution is removed (#71 §1); conventional policies are comparators only | `test_decision_never_substitutes_a_comparator_policy` | — | **Closed (superseded by #71)** |
| R21-2 | Report 21 (internal) | Capacity under the selected policy depends strongly on borrower cure behaviour (weak-borrower scenario: e.g. TSLA 60% → 11–29%, GTCO 60% → 16–39%) | Borrower scenarios reported per case | Borrower tests | Run 46254459440 | **Open**: no borrower data; conditional |
| R21-3 | Report 21 (internal) | DANGCEM's return process (long unchanged stretches, clustered limit moves) is approximated by a bootstrapped diffusion with price limits | Decomposition reported (A-35) | — | Run 46254459440 | **Open** |
| R19-REC | Report 19 recovery semantics; reopened by #71 §2 | Collateral-funded restoration used the external-cure amount as the sale target (regression of ADR-007/008, PR #59) | v0.3.1 `lifecycle.plan()` solves on the post-sale, post-settlement residual and verifies | `test_collateral_funded_restoration_sells_for_the_residual_not_the_external_cure` and six more | Real-data rerun pending | **Reopened** |
| R71-DATA | #69, #71 §4 | Admissible assessments used assumed or overridden volume; 2020 DANGCEM cases used later volume | `app/rc2/eligibility.py`; `mode` in v0.3.1; v0.2 Lab admission labels; `rc2adm` cohort with exclusion counts | `test_eligibility.py`; Lab tests | Exclusion counts pending (part `rc2adm`) | **Open** |
| R71-SET | #71 §4 | NGX settlement fixed at T+2 in v0.3 | Point-in-time cycle from `app/rc2/settlement.py` | `test_point_in_time_settlement_is_not_the_static_profile` | — | **Closed** (code and test; no evidence needed) |
| R71-STAT | #71 §5 | In-sample point estimates only; 30/68 within 2 SE of the budget | Independent-path verification over 3 seeds; common seeds; dense check under the same policy | `test_independent_verification` | Pending run | **Open** |
| R71-SURF | #71 §5 | Surface validated only at proportional holdings | Heterogeneous mid-path states (carry, suspension, debt growth), call and urgent surfaces, maximum error, near-threshold misclassification | — | Pending run | **Open** |

Every approved requirement and its permanent guard: `REQUIREMENTS_TRACEABILITY.md`.