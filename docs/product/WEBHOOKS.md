# Product webhook events (SRC-1)

Each delivery is a JSON `POST`. The signing headers and verification are the platform's standard webhook signing (HMAC-SHA256 over the timestamp and body, with your endpoint's signing secret). Subscribe with `["*"]`, with `["loan.*"]` or with individual types.

## Payload

```json
{"id": "pev_…", "tenant_id": "…", "type": "loan.stage_changed", "created_at": "…",
 "as_of": "2026-07-08", "loan_id": "loan-1", "data": {…},
 "advisory_only": true, "simulated": true, "engine": "rc2-v0.3.2", "product": "src-1"}
```

Every delivery has `advisory_only: true`. `simulated` is `true` for sandbox tenants.

## Event types

| Type | When | `data` |
|---|---|---|
| `loan.evaluated` | An origination evaluation finished | `decision_status`, `recommended_amount` (= approved), `cri_amount`, `institutional_maximum`, `approved_amount`, `state`, `binding_constraint`, `requested_amount`, `job_id` (`institutional_ceiling` kept as an alias) |
| `loan.conditional_risk_ready` | The asynchronous forward-looking conditional risk finished | `as_of`, `job_id`, `expected_loss_from_now`, `error` |
| `loan.evaluation_failed` | The evaluation job failed | `job_id`, `error` |
| `loan.capacity_refreshed` | A capacity refresh finished | `value`, `as_of`, `decision_status` |
| `loan.booked` | Simulated drawdown | `amount`, `maturity_on` |
| `loan.stage_changed` | The monitoring stage changed | `from`, `to`, `label`, `recommended_action` |
| `loan.recommendation` | A recommendation was raised | `rec_id`, `kind`, `approvals_required`, `summary` |
| `loan.recovery_plan_ready` | A recovery order was sized | `rec_id`, `plan_status`, `order_quantity` |
| `loan.recommendation_rejected` | A recommendation was rejected | `rec_id`, `kind`, `reason` |
| `loan.call_issued` | A formal call was accepted | `rec_id`, `grace_sessions` |
| `loan.call_cancelled` / `loan.call_closed` / `loan.call_cured` | An open call ended | the reason or the amount |
| `loan.recovery_order_approved` | Four-eyes approval was complete; simulated execution starts | `rec_id`, `order` |
| `loan.recovery_verified` | Post-sale verification after settlement | `obligation`, `restoration_level`, `call_level`, `restored`, `within_call_level` |
| `loan.borrower_payment` | Simulated external repayment | `amount`, `debt` |
| `loan.data_review` | Ineligible data or a monitoring failure | `status` |
| `loan.closed` | Closed | `reason` (`repaid`, `repaid_at_maturity`, `repaid_from_recovery`, `collateral_exhausted`), `write_off` |
| `loan.transaction_assessed` | A proposed change (a drawdown, a conversion, a sale, a top-up, a withdrawal) was checked | `tx_id`, `kind`, `status` (`authorized` or `declined`), `reason` |
| `loan.trade_blocked` | A custodian or broker asked to move pledged units that Lombard had not authorised | `custody_account`, `pledged` (units by instrument), `source` |
