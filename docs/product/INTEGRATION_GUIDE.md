# CRI sandbox integration guide (SRC-1)

This guide is for institutions that integrate with the CRI sandbox. It covers the full workflow:

1. Configure and approve a lending policy.
2. Register collateral portfolios.
3. Evaluate proposed loans.
4. Book simulated loans.
5. Receive monitoring stages and recovery recommendations.
6. Approve recommendations.
7. Follow simulated execution and settlement.

**Advisory only.** The sandbox never lends, never places an order and never moves money:
- loans, sales, settlements and borrower payments are simulated ledger entries;
- production lending, institutional data access and autonomous liquidation need separate approval and are not enabled.

The API reference (OpenAPI) is served at `/docs` and `/openapi.json` on the API service. Supported markets, instruments, contracts and known limitations are in [SUPPORTED_SCOPE.md](SUPPORTED_SCOPE.md). Data requirements are in [DATA_REQUIREMENTS.md](DATA_REQUIREMENTS.md). Event types are in [WEBHOOKS.md](WEBHOOKS.md).

## 1. Access

Tiva creates a **sandbox tenant** for you and issues API keys. Send each key as `Authorization: Bearer <key>`. Keys are shown once, at issue, and stored only as hashes.

| Key or role | What it can do |
|---|---|
| `client` key | The **operator** role: create policies, register portfolios, propose and book loans, run monitoring, use the sandbox clock and market overlays, and accept non-recovery recommendations |
| `readonly` key | Read everything in your tenant. Cannot change anything |
| **approver** (a product role Tiva grants to a `client` key) | Approve lending policies and recovery orders |

Four-eyes rules:
- a policy version cannot be approved by its author;
- a recovery order needs two different approvers (or three, if your policy says so);
- the same key can never approve twice.

`GET /product/whoami` returns your tenant, its kind and your product roles.

Every `POST`, `PUT` and `DELETE` accepts an `Idempotency-Key` header:
- a retried request with the same key and body returns the original response, with `Idempotent-Replayed: true`, for 30 days (after that the key is forgotten; a wallet payment's `reference` is remembered for good);
- the same key with a different body is rejected with `422`.

## 2. Lending policy (`/product/policies`)

A policy fixes everything a decision depends on. Every field is validated against its declared domain; `GET /product/scope` returns the machine-readable domains. Unknown fields, out-of-range values, non-integer counts and attribution-only switches are rejected.

```json
{"policy_id": "margin-ngx", "body": {
  "label": "NGX margin lending",
  "market": "NGX",
  "contract": {"tenor_days": 91, "annual_rate": 0.25, "interest_treatment": "capitalised",
               "margin_call_grace_sessions": 2, "liquidation_delay_sessions": 0, "settlement_days": 2},
  "lender_policy": {"listed_equity_ltv": 0.5},
  "monitoring": {"monitoring": "cri", "restore_to": "escalation_clear"},
  "appetite": {"expected_loss_lifetime": 0.001, "p_first_call_5_sessions": 0.05},
  "simulation": {"paths": 2000, "surface_paths": 1000, "seed": 20261129},
  "recovery": {"approvals_required": 2, "borrower_cures_calls": false, "borrower_at_maturity": "repay"},
  "allow_partial_collateral": false}}
```

Field groups:
- **`lender_policy`** holds your ceilings: LTV by asset class, portfolio cap and participation limit. CRI never recommends an amount above the institutional ceiling.
- **`appetite`** is your risk appetite. CRI does not choose it: the defaults are research references, not approvals.
- **`monitoring`** must be the approved CRI five-stage policy. `restore_to` is one of `call_clear`, `escalation_clear` or `warning_clear`.
- **`recovery`** sets the number of approvers and the sandbox borrower behaviour: whether calls are cured, and what happens at maturity (`repay` or `default`).

To use a policy:
1. Create it with `POST /product/policies`. It starts as a `draft`, version 1, 2, …; versions are immutable.
2. An approver who did not author it approves it with `POST /product/policies/{id}/{version}/approve` and `{"reason": "..."}`. Approving a version retires the previous approved one.
3. Loans pin the approved version current when they are proposed.

## 3. Collateral portfolio (`/product/portfolios`)

`POST /product/portfolios` registers a portfolio:

```json
{"portfolio_id": "pf-001", "borrower_ref": "B-7781", "market": "NGX",
 "holdings": [{"symbol": "GTCO", "quantity": 1000000}], "cash": 0}
```

`GET /product/portfolios/{id}` returns:
- the valuation at your current date;
- per-holding eligibility under the data contract (`rc2-eligibility-1.0`);
- any out-of-scope reasons.

`PUT /product/portfolios/{id}` replaces the holdings, but only while no open loan uses the collateral. A portfolio backs at most one open loan.

## 4. Loan evaluation (`/product/loans`)

`POST /product/loans` with `{"loan_id", "portfolio_id", "policy_id", "requested_amount"}` returns `202` and an evaluation **job**. Poll `GET /product/jobs/{job_id}` until its status is `succeeded` or `failed`; the loan is then `evaluated` or `declined`.

`GET /product/loans/{id}` returns the assessment:

| Field | Meaning |
|---|---|
| `decision_status` | `CONFIRMED`, `CONFIRMED_AFTER_ESCALATION`, `UNCONFIRMED`, `UNSUPPORTED_DATA` or `OUT_OF_SCOPE`. Only a confirmed decision carries a positive recommendation |
| `cri_amount`, `cri_ltv` | CRI's independently determined amount: the largest exposure, searched up to the collateral's market value, at which the whole lifecycle meets your risk appetite. Your maximum is not an input to it |
| `institutional_maximum`, `institutional_maximum_ltv` | Your maximum LTV from the lending policy, applied to market value |
| `approved_amount`, `approved_ltv` | **Approved = MIN(CRI amount, institutional maximum)**. When the maximum binds, the approved exposure is evaluated again and verified (`approval_resolution`) |
| `recommended_amount`, `recommended_ltv` | The confirmed approved amount (equal to `approved_amount` when confirmed); booking may not exceed it |
| `valuation` | Market value (closing prices plus cash; every LTV is on it) and executable value (bid, spread and fees; used only inside the risk calculation) |
| `binding_constraint`, `explanation` | Why the amount is what it is, in plain language |
| `constraints_at_recommendation` | Each appetite constraint at the approved exposure: its value, its limit and whether it holds |
| `profile_at_cri_capacity`, `profile_at_requested`, `profile_at_institutional_maximum`, `profile_at_approved` | The lifecycle profile at each exposure. A profile above the approved amount is flagged `hypothetical` and is never capped. Each profile has expected loss, loss probability and severity, expected shortfall, the first call and first sale within 5 sessions, calls, sales, full recovery, complete liquidation, recovery duration, costs, income, incidence by horizon (5 sessions, 1/3/6/12 months, maturity) and provenance |
| `requested_within_recommendation` | Whether the requested amount fits |
| `reproducibility` | Engine version, seed, path counts and surface delays |

A decision is made only on eligible data. Ineligible data returns `UNSUPPORTED_DATA` with the reasons and no number.

`POST /product/loans/{id}/evaluate` re-evaluates at the current date.

## 5. Simulated booking

`POST /product/loans/{id}/book` with `{"amount", "reason"}` books a simulated drawdown (sandbox tenants only). The amount may not exceed the confirmed recommendation, and the evaluation must be for the current date. The ledger (`GET /product/loans/{id}/ledger`) records:
- the drawdown;
- interest, accrued by calendar day and capitalised at period ends (serviced contracts: scheduled interest is simulated as paid);
- borrower payments;
- sales and settlements;
- write-offs and collateral releases.

## 6. Monitoring

Each open loan is monitored under the CRI policy at every new session, behind the kill switch `rc2_advisory_monitoring`. You can also run it on demand:
- `POST /product/loans/{id}/monitor` for one loan;
- `POST /product/monitoring/run` for all of them.

Each run records:
- the stage: 0 performing, 1 warning, 2 escalated, 3 formal call, 4 urgent recovery;
- the recommended action;
- the recoverable obligation at every action delay, computed directly at the loan's exact state;
- the safe waiting time on the reported grid (never extrapolated);
- the obligation, net of sale proceeds not yet settled;
- the warning level and its basis;
- the restoration level.

Two special cases:
- **Data outage.** Data that fails the eligibility contract never triggers a sale: it raises a `data_review` recommendation (restrict new borrowing and review).
- **Warning stage.** Stage 1 compares the obligation with a capacity re-computed at the current state, at most 5 sessions old. When it is older, the monitoring pass queues a refresh automatically. Until the refresh lands, `capacity_freshness` says so and the stage-1 basis is labelled. You can also request a refresh with `POST /product/loans/{id}/refresh-capacity`.
- **Formal call timing.** A call is due exactly when waiting until the next observation is unsafe (`safe_waiting_sessions` below the monitoring interval).
- **Forward conditional risk.** Each pass queues an asynchronous job. Its result appears as `conditional_risk` in the next pass and in the loan view. That result covers expected loss from now and the probabilities of escalation, call, sale and loss, with `as_of`, its age in sessions, freshness and provenance.

## 6a. CRI Analyst

`POST /product/analyst/ask` with `{"question"}` (viewer role) returns a grounded investigation of your book. The Analyst uses only read-only tools: loans, origination assessments, monitoring, recovery state and events. Every figure in an answer must trace to a tool result. An answer that does not is withheld as `needs_review`. The Analyst cannot approve, book, call or sell.

`GET /product/analyst/audit` returns your tenant's persistent audit (hash chain verified on read) and today's usage.

## 7. Recommendations and approval

`GET /product/recommendations?status=open` lists the open recommendations.

| Kind | When | Approvals |
|---|---|---|
| `restrict_new_borrowing` | Warning or escalated stage | 1 (operator or approver) |
| `issue_formal_call` | Waiting to the next observation would leave the call-plus-grace recovery inadequate | 1 |
| `cancel_call` | The obligation is back within the restoration level | 1 |
| `urgent_recovery` | The remaining grace is unsafe and the contract grants immediate authority | Four-eyes approvers |
| `recovery_at_grace_end` | Grace ended with the obligation above the call level | Four-eyes approvers |
| `maturity_recovery` | Maturity without repayment or refinancing | Four-eyes approvers |
| `data_review` | Ineligible data or a monitoring failure | 1 |

A recovery recommendation carries the unified planner's order (quantity per holding) with:
- the expected central-path schedule;
- the expected net proceeds;
- the execution parameters.

The plan is computed by a job. Approval is possible only once `plan_status` is `ready`.

Decide with `POST /product/recommendations/{rec_id}/decision` and `{"approve": true|false, "reason": "..."}`.

## 8. Simulated execution and settlement

An approved recovery order executes against the recorded market data at each later session:
- fills are limited by your participation limit times the session's reported volume;
- the price is the session close, net of execution cost and market impact;
- proceeds settle on the market's settlement cycle;
- the order stops when the pending proceeds cover the obligation.

After settlement, the next monitoring run verifies the result against the restoration level (`loan.recovery_verified`). A loan closes when it is repaid in full, with the remaining collateral released. A remaining claim, if any, is written off.

## 8a. Changes to the collateral, and blocking unsafe ones

A borrower may want to sell pledged holdings, convert one into another (ETH into USDT, one share
into another), add collateral or withdraw some. Each change is checked before it happens:

- `POST /product/loans/{loan_id}/transactions` with a `kind` and `params`, and a reason:
  - a conversion: `{"kind": "portfolio_trade", "params": {"convert": {"from": "ETH", "quantity": 10, "to": "USDT"}}}`
    (the sale's proceeds, less your policy's spread cost, buy the other asset);
  - a sale for cash: `{"kind": "portfolio_trade", "params": {"sell": [{"symbol", "quantity"}]}}`;
  - a top-up: `collateral_addition` with `add`; a withdrawal: `collateral_withdrawal` with `remove`.
- The CRI re-checks the loan with the holdings after the change. The result is on the loan
  (`transactions`) and in `loan.transaction_assessed`:
  - `authorized` or `declined`, with the reason;
  - the collateral value, the LTV, the most the loan could be after the change (`capacity_after`), and the
    margin-call outlook (`call_outlook_after`).
- A change is allowed only while the loan is as it was when checked, on the same session. Any
  other change to the loan makes the authorisation out of date.

**Blocking at the custodian or broker.** Before it moves units out of a pledged account, the
custodian or broker asks `POST /product/integrations/{source}/pre-trade-check` with an
integration credential: `{"custody_account", "sell": [...], "withdraw": [...], "buy": [...]}`.
- `allowed: true`: the change touches only units no loan holds a lien on, or Lombard authorised
  it (`tx_id`) and the authorisation is still valid.
- `allowed: false`: the units are pledged and the change has not been authorised. The check is
  audited and `loan.trade_blocked` is sent to the lender.

The sandbox applies an authorised change with `POST /product/loans/{loan_id}/transactions/{tx_id}/execute`.
In production the custodian or broker executes it after the check passes.

## 9. Sandbox clock and market overlays

Sandbox tenants run on a simulated clock over the recorded market history:
- `PUT /product/sandbox/clock` with `{"market", "as_of"}` sets it;
- `POST /product/sandbox/clock/advance` with `{"market", "sessions"}` moves it forward;
- it cannot move backwards while loans are active.

`POST /product/sandbox/market-overlays` with `{"market", "symbol", "effective_on", "multiplier", "reason"}` applies a labelled hypothetical price move from a date, to test interventions. Rules for overlays:
- they exist only for sandbox tenants;
- they never change real market data;
- results computed under them are labelled as simulated prices, run in hypothetical-stress mode and are never evidence;
- remove one with `DELETE /product/sandbox/market-overlays/{id}`.

## 10. Webhooks

`POST /webhooks/endpoints` with `{"url", "event_types": ["loan.*"]}` registers an endpoint. Deliveries are HMAC-signed with retries. [WEBHOOKS.md](WEBHOOKS.md) lists the event types and the payload. In staging, the signature-verifying sandbox receiver at `/sandbox/webhook-receiver/{tenant_id}` records receipts; `GET /sandbox/webhook-receipts` lists them.

## 11. Audit

Every change is recorded in your tenant's hash-chained audit log:
- policies, portfolios, proposals and evaluations;
- bookings and payments;
- recommendations, approvals and executions;
- clock and overlay changes.

`GET /platform/audit/verify` recomputes the chain.

## 12. Reference walk-through

`infra/scripts/src1_e2e.py` runs the complete workflow against staging. Its JSON output is the evidence for acceptance item S6.
