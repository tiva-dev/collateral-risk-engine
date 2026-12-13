# Database credential rotation

## Current mechanism (dev and staging)

Set `db_credential_rotation` in the environment's `main.tf` to a new label (for example the date), then apply through the Terraform workflow. Terraform:
- regenerates the `cri_owner` and `cri_app` passwords;
- updates both Cloud SQL users;
- replaces the `cri-database-url-owner` and `cri-database-url-app` secret versions.

Then **immediately** run *GCP Deploy* for the same environment. New revisions and job executions read the new secret versions.

**Earlier limitation (single login).** Between the apply and the redeploy, the serving revisions hold the old password. New database connections fail until traffic moves; on staging, 27 Nov 2026, this window was about 6 minutes. This is acceptable for dev and staging only.

**Never remove or blank the label** once it is set. Blanking it removes the keepers, which replaces the passwords again.

## Zero-downtime rotation of the application credential (F49)

Two application logins hold identical privileges: `cri_app` (login **a**) and `cri_app_b` (login **b**). Migration 16 grants both, and every later migration grants both. The `cri-database-url-app` secret points at the active login (`active_app_user`).

To rotate without interrupting service:
1. Rotate the **inactive** login: change its label (`db_app_b_rotation` for b; for a, `db_credential_rotation`, which also rotates the owner login used only by the migration job between runs). Apply through the Terraform workflow. Serving revisions are unaffected because they use the other login.
2. Make the rotated login active (`active_app_user`) and apply. Running instances keep the login they started with, which is still valid; new instances and the next deploy use the newly active login.
3. Verify (health, staging report) and record the rotation below.

Both logins stay valid throughout, so there is no window in which serving instances hold a revoked password.

## Staging record

| Rotation | Date | Apply run | Redeploy run | Verified |
|---|---|---|---|---|
| 1 | 2026-11-27 | 46067312421 | 46067709767 | Migration connects as owner; API ready on schema 8 as the app user; health check OK; no authentication errors in worker logs |
| 2 (zero-downtime drill) | 2026-12-01 | 46746436983 (plan 46745444164) | none needed | Login b (`cri_app_b`, granted by migration 16) rotated and made active; api and worker rolled to new revisions reading the new secret version; the old secret version was destroyed. Database-backed readiness (`/ready`) probed every 2 s from just before the apply until 3 minutes after: 88 probes, 0 non-200. |
