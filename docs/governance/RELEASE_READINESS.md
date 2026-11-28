# CRI release-readiness matrix

Status as of 28 Nov 2026. This file holds the release scope; it is not allowed to grow by default. Items move between columns only with evidence. "Evidence to close" names the artefact that closes each item.

**Status legend:** done · in progress · open · blocked (founder or external).

## A. Essential financial methodology (for an RC2 release candidate)

| # | Item | Status | Evidence to close |
|---|---|---|---|
| A1 | Selective maturity workouts as the recovery candidate | in progress | Stress-extended validation (adverse markets, correlated deterioration, suspensions, settlement failure, limited liquidity, institutional sizes) against sell-all and the unified planner, with matched seeds and no degradation in lender loss or censoring. Benchmarked against a constrained-optimisation / MPC baseline. |
| A2 | Lendable-value attribution and asset/portfolio-specific capacity | in progress | Attribution run (lvattr) with documented sample, sizes and missing-volume rule, followed by a capacity estimate per characteristic class that is justified by evidence and not by relaxing parameters. |
| A3 | Liquidity and executable-volume estimation where it binds | open | Out-of-sample improvement in the binding component, demonstrated in lifecycle simulation rather than forecast metrics alone. |
| A4 | Structural tail-loss validation framework | open | A framework document plus implementation that separates empirical estimates, structural assumptions and policy buffers. It must include reverse stress tests and execution/settlement failure and non-cooperation scenarios, with model-uncertainty sensitivity. |
| A5 | External benchmark suite | open | Transparent reference implementations of the public methodologies listed in `docs/research/BENCHMARK_SUITE.md`, compared on matched scenarios and exposures. |
| A6 | NGX T+1 point-in-time settlement in RC2 | done | `app/rc2/settlement.py`; used in frontier v2 and workout runs |
| A7 | RC2 versioning separate from RC1 | done | RC1 frozen (`CRI-1.0.0-rc1`, fingerprint 17534330c290); RC2 work lives under `app/rc2`, the optimizer and research only |

## B. Financial acceptance criteria (to be fixed before any RC2 evaluation is read)

| # | Criterion | Status |
|---|---|---|
| B1 | RC1 prospective: 60 genuine exchange sessions per market with no errors and calibration within pre-registered bounds | in progress: US 4 sessions, NGX 5 sessions (28 Nov) |
| B2 | RC2 recovery: lender loss and censoring not worse than RC1 in every stress class; borrower cost lower with a CI excluding zero | pre-registered in A1 |
| B3 | RC2 capacity: any increase must hold under the A4 framework at the stated research appetite; no universal multiplier | open |
| B4 | Challenger forecaster: pre-registered prospective read after at least 60 genuine US sessions | registered (`docs/research/RC2_CHALLENGER_PROTOCOL.md`) |

## C. Institutional operational and security requirements

| # | Item | Status | Evidence to close |
|---|---|---|---|
| C1 | Signed approval and rollback (no self-declared identity) | done | Ed25519 role tokens (PR #44) |
| C2 | Durable shared model registry, audit and privacy budgets | in progress | Registry and federation ledgers are hash-chained and generation-guarded in GCS. A database-backed store, plus a restore test, is needed for production. |
| C3 | Audit chain verification at scale | done | constant-memory verification (PR #48) |
| C4 | Credential rotation with zero downtime | open | dual-credential scheme and drill. The current procedure has a documented outage window. |
| C5 | Production environment (separate project, IAM, backups, DR, monitoring and alerting) | blocked | needs authorisation for production provisioning |
| C6 | Penetration test and independent security review | open | external engagement (significant expenditure, so escalate first) |
| C7 | Data licensing for institutional use of market data | open | licence review for the feeds used in production (SIP/IEX, NGX) |
| C8 | Exchange-calendar correctness across services | in progress | challenger fixed (#60). Every session counter must use the repository calendars. |

## D. Advisory pilot readiness (no lending decisions, outputs reviewed by a human)

| # | Item | Status |
|---|---|---|
| D1 | Analyst distinguishes approved credit, experimental capacity, recovery-conditional and lifetime figures, and verification enforces the distinction | done (#56) |
| D2 | Control Centre shows the same distinctions | open (modest) |
| D3 | Pilot runbook, data agreement, and outputs labelled as advisory | open |
| D4 | No confidential data sent to external LLMs without contractual and privacy arrangements | enforced by design. Contracts are open. |

## E. Controlled live deployment (only after A, B, C and the founder's authorisation)

Production provisioning, actual lending, autonomous liquidation and access to institutional training data all **remain unauthorised**.

Requirements:

- A1–A5 closed;
- B1–B3 met;
- C2, C4–C7 closed;
- documented human-in-the-loop for every liquidation.

## F. Post-release research (explicitly outside the initial release scope)

- Constrained offline reinforcement learning for sequential recovery: only if it beats MPC in the simulator.
- Federated learning with real institutions.
- Further volatility-forecast refinements that do not change decisions.
- Portfolio credit-risk models beyond the benchmark suite.

## Critical path

1. A2 lendable-value attribution → A3 binding-component estimation.
2. A4 tail-validation framework, which is needed for B3.
3. A1 stress-extended recovery validation → B2.
4. B1: elapsed time only, about 60 genuine sessions (late Feb 2027 for US).

C4–C7 depend on authorisation and expenditure decisions, which will be escalated when they become the critical path.
