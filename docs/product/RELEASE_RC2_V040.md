# RC2 v0.4.0: the integrated institutional sandbox platform

RC2 v0.4.0 succeeds SRC-1 (RC2 v0.3.2), which the founder did not accept as the completed deliverable. It is a versioned RC2 methodology change. RC1 is frozen and unchanged, and its evidence is preserved. RC1 appears only as a labelled comparator.

Everything in this release runs in the sandbox. Loans, ledger and execution are simulated, and every output is advisory. Nothing here authorises production lending, autonomous liquidation, institutional data access or new paid services.

## Methodology changes

| Change | v0.3.2 (SRC-1) | v0.4.0 |
|---|---|---|
| Origination | Risk-capacity search bounded by the institutional ceiling, then 92.5% utilisation | The independent CRI amount is searched on (0, market value]. **Approved = MIN(CRI, institutional maximum)**, with no utilisation and no discretionary haircut. The approved exposure is evaluated and verified (the constraints are not assumed monotone) |
| Valuation | LTV on executable value (bid), so a 50% ceiling showed as 50.125% | Every LTV is on market value. Executable value (bid, spread, fees) and recoverable proceeds are used only inside the risk calculation |
| Reporting | Recommended amount, ceiling, risk capacity | The CRI amount and LTV, the institutional maximum and LTV, and the approved amount and LTV, reported separately with the binding rule. Profiles are given at the CRI, requested, maximum and approved exposures. Hypothetical profiles are labelled and never capped |
| `recovery_validation` | Measured a surface-or-direct mix | Measures the estimator the lifecycle uses (the clamped surface). A third of the states are drawn out of domain, and accuracy is reported in and out of domain |
| Formal call | `Ob > R(next observation)` | Due exactly when waiting to the next observation is unsafe: the safe-wait chain at every grid wait up to the monitoring interval |
| Stage 1 | Origination capacity scaled by recoverability unless the operator refreshed it (21 sessions) | A capacity at most 5 sessions old. A stale capacity queues an automatic refresh, and the pass reports its freshness and basis |
| Forward conditional risk | Not in the product pass | An asynchronous cached job with freshness and provenance |
| Data integrity (#69) | Eligibility at the earlier common session when one leg was stale | Eligibility at the requested decision date |

Assumptions A-48 to A-52 are in `docs/research/RC2_ASSUMPTION_INVENTORY.md`.

## Product and platform

- **CRI Analyst.** The Analyst now runs on the successor engine and the product (`POST /product/analyst/ask`). Its tools are read-only and tenant-scoped. It enforces numerical grounding, contains prompt injection, persists a hash-chained audit and shares budgets across instances. Read-only keys may ask it.
- **Intelligence governance (migration 11).** See `docs/governance/INTELLIGENCE_GOVERNANCE.md`. It covers:
  - the registry and immutable artifacts;
  - experiment tracking;
  - signed federation transcripts;
  - a privacy ledger that survives restarts;
  - the scheduled learning workflow;
  - the daily prospective challenger record (`cri-challenger` job);
  - human-only signed approval.
- **Control Centre.** The loan view shows the CRI amount, the institutional maximum and the approved amount, with the four profiles, capacity freshness and the cached conditional risk. New views: Analyst, and Intelligence governance (operators only).
- **Webhooks.** `loan.evaluated` carries `cri_amount`, `institutional_maximum` and `approved_amount`. A new event, `loan.conditional_risk_ready`, is added.

## Evidence

See `docs/governance/FINAL_ACCEPTANCE.md` for the consolidated acceptance matrix, the requalification, the studies and the staging demonstration.
