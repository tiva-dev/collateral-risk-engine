# Sandbox release candidate 1 (SRC-1): acceptance criteria

**Recorded:** 29 November 2026, before implementation. Criteria may be tightened later, but never relaxed. A segment or feature that cannot meet its criterion is **excluded from the supported scope** and listed in `docs/product/SUPPORTED_SCOPE.md`. The criterion itself is never weakened.

**Release:** CRI SRC-1, an advisory institutional sandbox.
- **Engine:** `rc2-v0.3.2`. This is RC2 v0.3.1 with defect corrections only; no methodological redesign.
- **Not in scope:** production lending, institutional data access and autonomous liquidation, each of which needs separate approval. RC1 stays frozen.
- **Risk appetite:** the 10 bp lifetime expected-loss budget and the 5% five-session first-call limit stay research references. They are not institutional approvals.

Evidence for each criterion is recorded in `docs/governance/SRC1_EVIDENCE.md`. A criterion is met only when it has working software, an automated test and, where it is financial, real-data evidence.

## F. Financial qualification

| ID | Criterion | Measure | Source |
|---|---|---|---|
| F1.1 | Replanning never delays an order that is already executable | Deterministic test: an order executable at t keeps filling at t+1 when it is topped up or escalated to full recovery. A new incremental quantity becomes eligible at t+1+L. No fill uses information from after its timestamp | #71 review A |
| F1.2 | No executable session is lost to replanning | An instrumented counter of executable sessions lost to replanning equals 0 in every validation case | #71 review A |
| F1.3 | The GTCO adverse path is reproduced, with its counterfactual | GTCO NGN 100m, 25 Nov 2026, path 829: replayed with the v0.3.1 and v0.3.2 schedulers; proceeds and loss reported for each | #71 review A |
| F1.4 | Cumulative sale window and settlement | The window runs from the first recovery order. Pending (unsettled) proceeds count in every residual test. Deterministic tests | #71 review A |
| F1.5 | Restoration is verified after settlement | Counter of "restored without verification" equals 0. Existing deterministic tests still pass | ADR-007/008 |
| F2.1 | Accuracy of the recoverable value used for decisions | On ≥ 24 validation states per case (random, stressed, heterogeneous residuals, outstanding carry, suspensions, out-of-domain), for both call and urgent surfaces:<br>• max overestimate ≤ 5 pp<br>• max underestimate ≤ 10 pp<br>• mean absolute error ≤ 2 pp<br>Measured against direct nested recovery on an **independent inner seed**. "Used for decisions" means the surface inside its domain and the direct computation outside it | #71 review B |
| F2.2 | Action classification near the threshold | For debts within ±5% of the direct recoverable amount, the disagreement rate between the decision estimate and direct (seed A) is ≤ the disagreement between direct seed B and direct seed A, plus 3 pp | #71 review B |
| F2.3 | Out-of-domain states are detected | States outside the surface grid (volatility, volume state, carry, suspension, heterogeneous residuals) are flagged. Advisory monitoring uses the direct computation for them. Test | #71 review B |
| F3.1 | Urgent action uses the remaining enforceable grace | Recoverability is evaluated at the exact delays L+k, for every remaining grace k = 0…g. No interpolation. Test | #71 review B |
| F3.2 | Safe waiting is never extrapolated | Safe waiting is the largest delay on the reported grid for which **every** smaller grid delay is also safe. It is never beyond the grid. Test | #71 review B |
| F3.3 | Advisory and lifecycle agree | For identical states (open call age, cancellation, urgent, remaining grace, pending settlement), `monitor()` and the lifecycle give the same stage and action. Test | #71 review B |
| F3.4 | Warning capacity | Stage 1 uses an origination capacity recomputed by the origination search at the current state when one is available (with its timestamp). Otherwise it is labelled as the R-scaled approximation | #71 review B |
| F4.1 | Borrower and execution stress at the same exposure | Reported for every case at the recommended amount:<br>• no cure;<br>• no cure, no repayment and no refinancing at maturity;<br>• execution restriction (participation × 0.5 and two extra sessions of latency).<br>No threshold is applied, because risk appetite is the institution's | Founder, 29 Nov |
| F4.2 | Lifecycle integrity | Reconciliation ≤ 1e-9 of principal; 0 unresolved paths | — |
| F4.3 | Honest historical replay | Incidence is reported only for observed horizons; censoring is explicit. Test | #71 review C |
| F4.4 | Separated event profiles | Profiles separate:<br>• actual sale;<br>• complete liquidation of the collateral;<br>• full-recovery order;<br>• settled full repayment;<br>• maturity sale vs in-term sale;<br>• loss;<br>• time-to-event with censoring | #71 review D |
| F5.1 | Decision reproducibility | Across 3 independent builds (fresh outer paths **and** fresh surface inner seeds), the final LTVs lie within 5 pp of each other, or all are at the ceiling | — |
| F5.2 | Verification is enforced | Independent-path verification passes. When it fails, precision escalation is applied **by default** in every interface, and the returned amount is the confirmed one. Otherwise the decision is returned as `UNCONFIRMED` with no positive recommendation | #71 review C |
| F5.3 | Segment qualification | A segment (market × instrument class × size class × tenor) is supported only if every case in it meets F2.1, F2.2, F5.1, F5.2 and the eligibility gate. Otherwise it is excluded and listed | Founder, 29 Nov |
| F5.4 | Contract coverage | Tenors of 91, 182 and 365 days; capitalised and serviced interest; both refinancing settings | Founder, 29 Nov |
| F6 | Regression preservation | The financial regression, RC2 v3, eligibility, breakpoint and financial-correctness suites all pass. Staging reproduces RC1 GTCO at 1.0947% | — |
| F7 | Gate #69 | No numerical capacity for unsupported data on any decision surface. Legacy decision surfaces (v0.2 Lab, research diagnostics) are quarantined behind admin and labelled. Admissible denominators are published as **successful paired outcomes**, not eligibility counts | #69; #71 review C |

## P. Institutional product

| ID | Criterion | Measure |
|---|---|---|
| P1 | Lending-policy configuration | Tenant API to create, version and approve a policy holding the v0.3.2 parameters: appetite, contract defaults, monitoring options (with `restore_to` as an enum), ceilings and partial collateral. Domains are validated (enums, integers, ranges). Research and legacy switches are rejected. Tests |
| P2 | Portfolio registration | Tenant API to register and update portfolios (holdings and cash). Per-holding eligibility is visible |
| P3 | Loan evaluation | Asynchronous evaluation job (`POST` → id; `GET` → status and result). The result contains:<br>• decision or `UNSUPPORTED_DATA` / `UNCONFIRMED`;<br>• comparison with the institutional ceiling;<br>• binding constraint and explanation;<br>• profiles at the recommended, requested and ceiling amounts;<br>• verification;<br>• reproducibility (engine version, seed, data snapshot) |
| P4 | Simulated loans | A loan is created from an evaluation. The ledger records drawdown, accrual, repayments, recovery proceeds and settlement, and reconciles |
| P5 | Continuous monitoring | Recurring advisory monitoring of every open loan under the approved CRI policy, behind kill switch `rc2_advisory_monitoring`. Each run records:<br>• stage and action;<br>• safe waiting;<br>• recoverable value by delay;<br>• current obligation, including pending settlement;<br>• data outage handling (restrict and review, never a sale).<br>History is persisted; stage changes emit events |
| P6 | Recovery recommendations | Stage 3/4 loans get a unified-planner recommendation: per-leg quantities, expected net proceeds, schedule and post-sale verification. Approval is required from an actor other than the requester. In the sandbox, an approved recommendation runs as a simulated execution: fills limited by participation × reported volume, settlement on the point-in-time cycle, then ledger reconciliation |
| P7 | Webhooks | Documented, signed event types for evaluation, loan, stage, recommendation, execution and settlement, delivered to the sandbox receiver |
| P8 | Control Centre | Tenant views of policies, portfolios, evaluations, loans and monitoring, recommendations and approvals, and executions and settlement. Browser check |
| P9 | Documentation | API reference (OpenAPI), integration guide, supported scope, data requirements, contract structures and known limitations |

## S. Sandbox qualification

| ID | Criterion | Measure |
|---|---|---|
| S1 | Tenant isolation | Every new endpoint is tested cross-tenant: 404 and no data leak |
| S2 | Permissions | Read-only keys cannot write. Client keys cannot use admin routes. Approval follows four-eyes (approver ≠ requester). Tests |
| S3 | Auditability | Every create, approve and execute action is in the hash-chained audit log; verification passes in staging |
| S4 | Reliability | Idempotency keys on POSTs; jobs resume after a restart; kill switches stop monitoring and recommendations. Tests |
| S5 | Performance (staging, 2 vCPU) | • evaluation job at 2,000 paths with full output: ≤ 20 minutes<br>• one monitoring pass of 10 loans with cached surfaces: ≤ 180 s<br>• read endpoints: p95 ≤ 1 s<br>No path-count reduction to meet these |
| S6 | End-to-end workflow in staging | A scripted run covers: tenant and key → policy → approval → portfolio → evaluation → simulated loan → monitoring → sandbox market shock → stage transitions → recommendation → four-eyes approval → simulated execution → settlement → reconciliation → webhook receipt → audit verification. All steps pass |
| S7 | Sandbox market overlay | Price shocks exist only for sandbox tenants and only through a labelled overlay. They are never applied to real market data, and never available to production tenants. Test |

## R. Release

- **R1.** Every criterion has an evidence entry (software, tests and run IDs) in `SRC1_EVIDENCE.md`.
- **R2.** Unqualified segments and features are listed as excluded in `SUPPORTED_SCOPE.md`.
- **R3.** Open findings stay open in the register; release acceptance does not close them.
