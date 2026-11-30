# Intelligence governance in the integrated sandbox (RC2 v0.4.0)

This document covers how CRI's learning components are stored, run and controlled: the model registry, the Analyst, federation and the scheduled workflow.

They all share one persistent store in the platform database, added by migration 11:

| Table | Holds |
|---|---|
| `intel_events` | Append-only, hash-chained and tenant-scoped events |
| `intel_usage` | Analyst usage counters |

Postgres enforces the store's rules in three ways:

- A trigger rejects updates and deletes.
- The application role has no UPDATE or DELETE grant.
- Row-level security applies the tenant policy used by every other tenant table.

Each record carries `prev_hash` and `hash` over its canonical body. Reading a stream re-derives the chain, so a gap, an edit or a reordering is detected. Writers take a transaction-scoped advisory lock per stream, so concurrent service instances cannot fork a chain.

## Streams

| Stream | Tenant | Contents | Code |
|---|---|---|---|
| `registry` | `tiva` | Model registration, metrics, stage transitions, signed approvals, rollback | `app/learning/governance.py` (`ModelRegistry(stream=...)`) |
| `artifacts` | `tiva` | Immutable artifacts: key → SHA-256, size, location. A different hash for an existing key is refused | `app/learning/cycle.py::record_artifact` |
| `experiments` | `tiva` | Runs: configuration hash, dataset hashes, seed, data window, metrics | `cycle.track` |
| `federation` | `tiva` | Every coordinator record (enrolment, registration, round start, round, model version, release, rollback), each signed by the coordinator's Ed25519 key | `app/federation/coordinator.py` (`transcript=`) |
| `privacy:coordinator` | `tiva` | Differential-privacy ledger, replayed on start | `app/federation/privacy.py` (`PrivacyLedger(stream=...)`) |
| `workflows` | `tiva` | Scheduled workflow attempts: success or failure, config hash, deterministic digest, whether lending parameters were unchanged | `cycle.run_cycle` |
| `analyst` | Each tenant | Analyst tool calls (argument and result hashes, outcome, timing) and questions (hash, status, tools, usage) | `app/analyst/gateway.py` (`audit_stream=`), `app/product/routes.py` |

## Controls

**Promotion is human-only.**

- A model reaches `approved` only with an Ed25519-signed token from a registered human approver (`app/learning/approvals.py`).
- Approver public keys come from `CRI_MODEL_APPROVERS`. Private keys never reach the platform.
- The admin endpoint `POST /admin/intelligence/models/{key}/decision` verifies the signature. An operator API key alone carries no authority.
- Actors named `pipeline:*`, `agent:*`, `federation:*` and `analyst:*` are refused even with a token.
- With no approvers configured, which is the staging state, approval and rollback are disabled.

**Lifecycle.**

- Transitions are research → shadow → candidate → approved → retired. Federated and learned artifacts always enter at `research`.
- The scheduled workflow may move them to `shadow` and `candidate`. Every automated approval attempt is recorded as refused.

**Research-data boundary.**

- `assert_research_window` refuses any data after RC1's examined boundary (`EXAMINED_THROUGH`). RC1's locked evaluation period is never consumed.
- Registration enforces the same rule.

**No influence on lending.**

- The successor engine and the product's decision code import nothing from `app.learning`, `app.federation` or `app.intelligence`. This is enforced by `test_successor_engine_never_reads_learning_artifacts`.
- Each workflow run compares a fingerprint of every default lending parameter (engine and surface version, borrower scenario, policy, economics) before and after. If the fingerprint changed, the run fails.

**Restarts.**

- A restarted coordinator resumes its round numbering and model versions from the transcript.
- The privacy ledger is re-read under the stream lock before every charge, so no instance can reset or overspend the budget.

**Analyst budgets.**

- Requests per minute, daily tokens and daily cost are counted per tenant in `intel_usage`. Every API instance shares the same limits.

## Scheduled workflow (`intelligence-cycle`)

The workflow runs once a day from the existing `cri-shadow-models` scheduler tick. Operators can also start it with `POST /admin/intelligence/cycle`.

A run is idempotent per day, retried once, and every attempt is recorded. Each run does the following:

1. Checks the data boundary.
2. Runs federated rounds on the synthetic institutions. These cover cure (logistic), slippage (OLS) and recovery duration (OLS). Each round includes consent, scoped access, DP noise, secure aggregation with dropout recovery, refused forged registrations, refused tampered releases, and a withdrawal.
3. Persists the transcript, the privacy charges and the registry versions.
4. Moves the newest federated versions to `shadow` and one to `candidate`.
5. Attempts approval as four automated actors and records each refusal.
6. Verifies the lending-parameter fingerprint.

The federated estimates are compared with the engine's conditional borrower parameters as research only. The engine's parameters are not changed.

## Remaining limitations

- **Coordinator signing key.** The key is generated per process. Each transcript record carries the public key that signed it, so verification works across restarts. A persistent coordinator key (Secret Manager or KMS) is a production step.
- **No approvers in staging.** No human approver keys are registered there. Approval and rollback are exercised in tests with test keys only (`test_registry_persists_across_instances_and_needs_a_signed_human_approval`).
- **Synthetic federation data.** Federation runs on synthetic institutions only. No institutional training data is accessed or approved.
