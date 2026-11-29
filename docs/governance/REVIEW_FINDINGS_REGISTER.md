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
| R20-2 | Report 20 review §2 | 1,356 RC2 assessments below 5%, incl. DANGCEM 13 Jan 2020 (0.882% / 0.8158%) | Reproduced exactly (run 46211512754). v0.3 uses direct state-conditional recovery; the RC1 formula is kept only as a comparator | Recovery validation in every case | Run 46254459440: RC1 formula mean absolute error in stressed states up to ~31 points (biased low), surface ≤ 5.2. Below 5% in v0.3: DANGCEM only (0.1–4.6%), explained by return dynamics (daily σ 5.2%, 43 limit sessions in 320, 77% unchanged closes on traded sessions), not liquidity. v0.2 still has 1,356 below 5% (v0.2 retained only as the approximation comparator) | **Closed for v0.3**; DANGCEM return-process modelling open as R21-3 |
| R20-3 | §3 | Non-monotone expected loss; 126 loss-budget violations | v0.2: exact breakpoint search plus profile re-verification with step-down; v0.3: discontinuity-aware search verified at the final rounded amount | `test_rc2_v3_breakpoints` (constructed higher-exposure-lower-loss example), `test_final_amount_is_verified_and_feasible` | Run 46250810305: 0 violations (v0.2, 3,263 results). Runs 46250810305 and 46254459440: 68/68 v0.3 decisions satisfied at the final amount; dense-check gaps ≤ 2.3% of value | **Closed** |
| R20-4 | §4 | Risk-appetite frontier | v0.3 frontier (8 appetites; credit, cash, EL lifetime and annualised, ES, income, costs, capital, return on capital, borrower outcomes) | `test_frontier_and_comparison_on_common_paths` | Pending run | **Open**: needs an institutional appetite decision |
| R20-5 | §5 | Complete lifecycle | `app/rc2/v3/lifecycle.py`; maturity default now selective (A-34) | Reconciliation over 7 contract types; maturity default; selective maturity recovery | Run 46254459440: reconciliation ≤ 1.4e-15, 0 unresolved paths in 68 cases; v0.2 approximation comparison in Report 21 | **Closed** |
| R20-6 | §6 | Market-data model | v0.3 session classes, estimated volume dynamics, partial execution, scenarios independent of size; return model on confirmed-trading sessions (A-35) | `test_positive_low_volume_is_partial_execution_not_zero`, `test_return_model_basis_and_decomposition_are_reported` | Run 46254459440 evidence per instrument | **Open**: announced NGX closures not in the calendar; confirmed suspension source; jump/limit-lock return process (R21-3) |
| R20-7 | §7 | Intervention from financial consequences | Monitoring policy searched jointly with the amount on identical paths (A-36); necessary vs avoidable classification | `test_frontier_and_comparison_on_common_paths` | Run 46254459440: conventional maintenance (65/75/85%) selected in 60/68 cases; it supports 2–4× the CRI-recoverability capacity at the same lifetime EL, with P(call) 17–85% vs 3–20% | **Open**: needs an institutional intervention appetite (R21-1); cure-period and frequency alternatives not yet swept |
| R20-8 | §8 | Controlled comparisons with 50 / 64.6 / 78.8 / 80% references | v0.3 `compare` | Tested | Runs 46247197707 and 46254459440 | **Closed** (tail and selective-recovery validation tracked under R18-1, R18-4) |
| R20-9 | §9 | Assumption inventory; instrument-level tests | Inventory A-01…A-37; real-data instrument cases | Synthetic permanent tests; real-data cases in validation part `rc2v3` | Run 46254459440 | **Closed** |
| R19-RC1 | Report 19 | RC1 data-quality gate refuses MTNN, DANGCEM, AIRTELAFRI on observed volume | Not changed in RC1 (frozen); v0.3 does not gate on it | — | — | Open for RC1 (by design) |
| R21-1 | Report 21 (internal) | Under an expected-loss-only appetite the engine selects frequent conventional maintenance calls: capacity reaches the ceiling but P(margin call) reaches 85%, most avoidable | Policy comparison exposed in every decision and the Lab; appetite accepts P(call) and P(avoidable) limits | `test_frontier_and_comparison_on_common_paths` | Run 46254459440 | **Open: institutional decision** |
| R21-2 | Report 21 (internal) | Capacity under the selected policy depends strongly on borrower cure behaviour (weak-borrower scenario: e.g. TSLA 60% → 11–29%, GTCO 60% → 16–39%) | Borrower scenarios reported per case | Borrower tests | Run 46254459440 | **Open**: no borrower data; conditional |
| R21-3 | Report 21 (internal) | DANGCEM's return process (long unchanged stretches, clustered limit moves) is approximated by a bootstrapped diffusion with price limits | Decomposition reported (A-35) | — | Run 46254459440 | **Open** |
