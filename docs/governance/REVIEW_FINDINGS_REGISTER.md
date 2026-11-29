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
| R19-1 | Report 19 review §1 | GTCO 1.09%: the first-passage mechanism | #68 trace; v0.3 removes the haircut rescaling from origination | `test_rc2_origination`, `test_rc2_v3` | Run 46211512754 (v0.2); v0.3 run pending | **Open** until v0.3 evidence |
| R19-5 | §5 | NGX exchange-calendar and volume-data defects | v0.3 session classes (calendar, zero vs missing, suspected suspension, limit events, off-calendar rows) | `test_session_classes_keep_zero_volume_apart_from_missing` | Per-instrument session audit in every v0.3 result | **Open**: the rule calendar lacks announced closures; RC1's estimator still counts zero-volume sessions as missing in `volume_share` (v0.3 does not use it) |
| R19-4 | §4 | Lending Lab in the Control Centre | Deployed (#68) | Route and browser tests | Deploy 46213803952 | Closed for v0.2; v0.3 integration in this change |
| R20-2 | Report 20 review §2 | 1,356 RC2 assessments below 5%, incl. DANGCEM 13 Jan 2020 (0.882% / 0.8158%) | Reproduced exactly (run 46211512754 records). v0.3 replaces haircut rescaling with direct state-conditional recovery | Recovery validation in every case (surface and RC1 formula vs direct nested) | v0.3 run pending | **Open** |
| R20-3 | §3 | Non-monotone expected loss; 126 loss-budget violations | Exact breakpoint search (v0.2), discontinuity-aware search with final re-verification (v0.3) | `test_rc2_v3_breakpoints` (constructed example), `test_final_amount_is_verified_and_feasible` | Rerun of rc2orig and rc2matrix pending | **Open** until 0 violations shown |
| R20-4 | §4 | Risk-appetite frontier | v0.3 frontier (8 appetites; credit, cash, EL lifetime and annualised, ES, income, costs, capital, return on capital, borrower outcomes) | `test_frontier_and_comparison_on_common_paths` | Pending run | **Open**: needs an institutional appetite decision |
| R20-5 | §5 | Complete lifecycle | `app/rc2/v3/lifecycle.py` (payments, misses, repeated calls, partial cures, maturity default, refinancing, paydown, executed recovery, settlement, residuals, reconciled cash flows) | Reconciliation over 7 contract types; maturity default without a call | Pending run; approximation comparison pending | **Open** |
| R20-6 | §6 | Market-data model | v0.3 volume dynamics estimated from data; positive low volume gives partial execution; scenarios independent of collateral size; quality separated from risk | `test_positive_low_volume_is_partial_execution_not_zero` | Pending run | **Open** |
| R20-7 | §7 | Intervention from financial consequences | Recoverability-based calls; necessary vs avoidable classification against a no-monitoring counterfactual on the same paths; policy alternatives configurable | Comparison tests | Pending run; a systematic comparison of the alternatives (immediate, cure period, frequency, wait) is not yet run | **Open** |
| R20-8 | §8 | Controlled comparisons with 50 / 64.6 / 78.8 / 80% references | v0.3 `compare` (origination × monitoring × recovery, matched exposure and own amounts) | Tested | Pending run | **Open** |
| R20-9 | §9 | Assumption inventory; instrument-level tests | `docs/research/RC2_ASSUMPTION_INVENTORY.md`; real-data instrument cases in validation part `rc2v3` | Synthetic permanent tests; real-data cases run in CI validation | Pending run | **Open** |
| R19-RC1 | Report 19 | RC1 data-quality gate refuses MTNN, DANGCEM, AIRTELAFRI on observed volume | Not changed in RC1 (frozen); v0.3 does not gate on it | — | — | Open for RC1 (by design) |
