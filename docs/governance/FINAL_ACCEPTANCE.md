# Final acceptance package: RC2 v0.4.0 integrated institutional sandbox (30 Nov 2026)

This package responds to the *Final Completion and Acceptance Directive* (30 Nov) and its addendum on learning governance and operational infrastructure. It covers RC2 v0.4.0, which succeeds SRC-1. SRC-1 was not accepted.

What remains intact:

- RC1 is frozen and its evidence is preserved.
- Every SRC-1 result remains available under its own version.

Every figure here comes from a recorded run. Where a requirement is not met, this document says so.

## Evidence runs

| Run | What |
|---|---|
| Validation **46423489881** (commit 9a5a638 code) | Requalification under v0.4.0, covering:<ul><li>`src1q-US`: 36 cases</li><li>`src1q-NGX`: 42 cases</li><li>contract variants `src1c-*`: 72 cases</li><li>admissible paired comparison `rc2adm-*`: 1,662 cases</li><li>final studies `fin-*`: 67 studies</li><li>original path 829 attribution `attr829-NGX`</li></ul> |
| Deploy **46424293986** | RC2 v0.4.0 on staging (migrations 10–11). Integrated end-to-end demonstration in tenant `src1-demo` |
| Terraform 46423773045, 46463934276 | `cri-challenger` job and invoker bindings; Control Centre Google sign-in settings |
| Deploy for commit 0ac608d | Google sign-in (migration 12) |
| Run 46271444675 (v0.3.1, commit 81f9d43) | Source of the original path 829 trace |

## 1. Origination methodology

**Approved = MIN(CRI, institutional maximum).**

- The CRI search runs on (0, market value] with no utilisation and no haircut.
- Feasibility is verified at the approved exposure. Regulatory tests:
  - `test_approved_ltv_is_the_minimum_of_cri_and_the_institutional_maximum` covers the five deterministic cases 80/60→60, 80/50→50, 50/60→50, 60/60→60 and 0/60→0;
  - `test_approve_applies_the_ceiling_after_the_independent_cri_amount`;
  - `test_approved_exposure_is_verified_not_assumed_feasible`.
- The CRI, institutional and approved figures are reported separately in the engine, API, product, Lab, Control Centre, webhooks and Analyst.

**Valuation.** Every LTV is on market value.

- The 50.125% artefact is gone. The SRC-1 rule reproduced on identical inputs gives a ceiling of 50.125% of executable value and 50.000% of market value (`fin-NGX recon`).
- In the staging GTCO ₦80m loan:

  | Measure | Amount | LTV |
  |---|---|---|
  | CRI | ₦50.125m | 62.66% |
  | Institutional maximum | ₦40.0m | **50.00%** |
  | Approved | ₦40.0m | **50.00%** |

  Executable value is ₦79.80m against market value ₦80.00m. The bid enters only the risk calculation.

**GTCO ₦100m reconciliation (25 Nov 2026), identical inputs.**

| Ceiling | SRC-1 rule (ceiling-bounded search, then 92.5%) | v0.4.0 CRI | v0.4.0 approved | Binding |
|---|---|---|---|---|
| 50% | ₦46.25m (46.37% of executable value) | 74.69% | 50.00% | Institutional maximum |
| 65% | ₦60.125m (60.28% of executable value) | 74.69% | 65.00% | Institutional maximum |

The SRC-1 amounts were understated for two reasons:

- the 92.5% utilisation haircut;
- the search never looked above the ceiling.

**Controlled comparisons.** All 40 GTCO and AAPL comparisons are CONFIRMED. They cover terms of 91, 182 and 365 days, capitalised and serviced interest, 50% and 65% ceilings, sizes (₦5m, ₦100m, ₦2bn; $250k, $25m), July and November, grace 1 and 5, latency 2 and 3, and half participation.

| Comparison (GTCO ₦100m, approved 65%) | Expected loss | Five-session call probability |
|---|---|---|
| Base, grace 1 | 1.24 bp | 0.30% |
| Latency 3 sessions | 8.24 bp | 2.65% |
| Grace 5 (CRI falls to 65.47%) | 0.24 bp | 3.95% |
| ₦2bn | 5.06 bp (11.4% complete liquidation) | — |

At a 50% ceiling, expected loss is 0.00–0.41 bp in every term and interest combination. Binding constraint, CRI, approved amount and lifecycle outcomes (base and no-cure) are recorded per case.

**Contract variants (`src1c`).** 72 of 72 are CONFIRMED (36 NGX, 36 US).

## 2. Validation and qualification

`recovery_validation` now measures the lifecycle's own estimator, the clamped surface. A third of its states are out of domain. The criteria are unchanged:

- **F2.1:** overestimate at most 5 pp, underestimate at most 10 pp, mean absolute error at most 2 pp;
- **F2.2:** near-threshold misclassification within the direct-vs-direct noise plus 3 pp;
- **F5.1:** reproducibility. It now includes the CRI amount, which a ceiling can no longer hide;
- **F5.2:** confirmation in every build.

| Market | Cases passing | Failing cases (criterion) |
|---|---|---|
| NGX | **31 / 42** | DANGCEM (5 of 6 cases: F2.2 or F5.2); 2bn cases for GTCO (both dates), UBA (25 Nov), ACCESSCORP (7 Jul) and banks (both) (F2.2 or F5.2). Every case at ₦5m and ₦100m passes, except DANGCEM |
| US | **29 / 36** | MSFT, all four cases (F2.1: overestimate up to 5.9 pp, anti-conservative); QQQ 25 Nov (F5.2); diversified $250k 25 Nov (F2.1 at 5.0 pp) |

AAPL, AAPL with cash, JPM, XOM, SPY and TSLA pass at both sizes and both dates. JPM and XOM were qualified standalone for the first time.

**Root causes** (`fin-NGX rootcause`; surfaces rebuilt with 4,000 paths):

1. **DANGCEM, NGN 100m, 7 Jul (F2.2).**
   - The decision misclassifies 11.9% of near-threshold states.
   - Two direct computations with independent seeds disagree on 9.5% of the same states.
   - A four-times larger surface does not change this (11.7%).
   - So the failure is the noise floor of the reference near the threshold, not surface bias.
2. **DANGCEM, NGN 5m, 25 Nov.**
   - This case passed the qualification sample. The larger root-cause sample (48 states) found out-of-domain states with non-zero outstanding carry underestimated by up to 45 pp. This is conservative: the call comes earlier.
   - The cause is carry beyond the surface's carry grid (−2.5 to +1.2), where the clamp holds the edge value.
   - The direction is safe, but it breaches F2.1's 10 pp underestimate limit.
3. **2bn and DANGCEM reproducibility (F5.2).**
   - The binding constraint is the five-session call probability, at 4.90–5.00% against a 5% limit.
   - At the limit, build-to-build Monte Carlo noise flips confirmation.
   - The independent builds agree on the CRI amount within 0.5–1.6 pp.
4. **MSFT (F2.1).**
   - It is anti-conservative (overestimates recovery) at both sizes.
   - It is excluded rather than tolerated.

**Remediation**, proposed as RC2 v0.4.1 and not applied to this evidence:

- extend the carry grid;
- increase the reference paths near the threshold;
- escalate precision when a constraint sits within its Monte Carlo error of the limit.

Per the directive, the acceptance thresholds were **not** weakened.

**Runtime scope = qualified scope** (`rc2-v0.4.0-scope-1`):

| Market | In scope | Out of scope |
|---|---|---|
| NGX | GTCO, ZENITHBANK, ACCESSCORP, UBA and MTNN up to ₦100m. Multi-instrument portfolios only as subsets of the qualified banks basket | DANGCEM |
| US | AAPL, JPM, XOM, SPY and TSLA up to $25m, single-instrument portfolios only (the tested diversified basket failed) | MSFT, QQQ |

**Data integrity (#69).** Eligibility is now checked at the requested decision date. Before, a stale leg passed through the earlier common session. Test: `test_stale_leg_cannot_pass_eligibility_through_an_earlier_common_date`.

**Historical comparison with paired denominators (`rc2adm`).**

| | NGX | US |
|---|---|---|
| Eligible cases | 140 | 605 |
| v0.4.0 numbers on | 140 | 605 |
| Paired across all four methods | **84** (56 degraded-data cases have no RC1, fixed or v0.2 value) | **575** |
| Mean approved LTV on the paired set | v0.4.0 58.8%; v0.2 51.8%; fixed 50%; RC1 14.9% | v0.4.0 65.5%; v0.2 60.7%; fixed 50%; RC1 42.7% |
| Mean independent CRI LTV | 65.2% | 79.5% |

**Sensitivity** (GTCO, banks, AAPL, diversified). The CRI amount does not move with:

- impact ×0.5 or ×1.5;
- cure probability 0 or 0.8;
- funding ×2;
- an expected-loss appetite ×0.5 or ×2.

It falls only when the five-session first-call limit tightens from 5% to 1%: GTCO 74.7% → 69.7%, banks 79.7% → 72.8%, AAPL 81.1% → 75.3%, diversified 86.4% → 82.3%. **The borrower-experience constraint, not loss, binds CRI capacity.**

**Tail and EVT.** Loss paths at the approved exposure number 2–24 of 2,000. A peaks-over-threshold fit is **not justified** on any case: there are too few exceedances. The empirical tail is reported instead, as VaR/ES 99% and 99.9%, and maximum loss of 2.3–15.6% of the drawdown.

**Reverse stress.** These are the instantaneous common price drops, at the approved exposure, that push expected loss above the appetite:

| Case | Price drop |
|---|---|
| GTCO ₦100m | 29.9% |
| Banks | 31.3% |
| MTNN | 28.8% |
| ZENITH | 30.2% |
| AAPL | 31.6% |
| SPY | 25.7% |
| GTCO ₦2bn | 26.4%; at quarter volume, already met with no shock |

Thresholds for p(loss) ≥ 10% and EL ≥ 5% are also reported.

**Appetite and borrower-experience frontier.** The study crossed 12 appetite pairs per case, all verified:

- **At matched exposure**, each case is evaluated at its approved amount.
- **At optimised exposure**, the CRI amount is set per appetite. For example, for GTCO a 1% five-session limit gives 69.7% (call probability 79.9%), while no five-session limit gives 89.8–98.6% with near-certain calls.

## 3. Monitoring

- **Safe waiting drives the formal call.** A call is due exactly when waiting to the next observation is unsafe, using the shared `cri_decision` (assumption A-50). The monitor reports `safe_waiting_sessions` and the call threshold.
- **Stage 1 capacity** is at most 5 sessions old. A stale capacity triggers an automatic refresh, and its freshness is reported.
- **Conditional forward risk** is an asynchronous cached job with freshness and provenance.
- **Monitoring frequency × cure period** (GTCO, AAPL; 12 combinations each). Longer grace lowers CRI capacity (GTCO 74.7% at grace 1 → 60.5% at grace 10) and raises the five-session call probability. Less frequent observation (every 5 sessions) raises expected loss at the approved amount (GTCO 1.2 → 3.0–4.7 bp).

## 4. Recovery and execution

**Path 829 (founder review #71 A).** The original v0.3.1 code was run from its own commit, with its own inputs and decision sequence.

- It reproduces the logged trace **exactly**: the same 81 sessions and a loss of ₦6,376,529.
- The controlled counterfactual applies **only** order continuity (executable quantity keeps selling through an escalation). It changes **no path of 2,000**: total loss is identical.
- The loss on path 829 comes from the limit-down lock. The session the escalation reset was itself unexecutable.
- **Conclusion: the escalation gap is not the cause of the path 829 loss.** It remains a defect in principle, and v0.3.2 and later keep the fix.

**Selective recovery vs constrained stochastic optimisation and MPC.** The MPC is a receding-horizon Almgren–Chriss schedule at urgency k = 0.1–3. The constrained stochastic optimum is the best k chosen in-sample.

- Low urgency (k ≤ 0.3) is clearly worse: GTCO expected loss 11–22 bp vs 1.24 bp, with 27–32% restoration failure.
- The in-sample optimum (k = 3) is close to selective sale at maximum participation:

  | Case | Optimum (k = 3) | Selective |
  |---|---|---|
  | GTCO | 0.99 bp | 1.24 bp |
  | Banks | 0.37 bp | 0.43 bp |
  | AAPL | 1.27 bp | 1.31 bp |
  | Diversified | 0.08 bp | 0.07 bp |

  The optimum also sells less excess collateral.
- **Conclusion: the approved selective planner is within ≈0.25 bp of the best pacing policy, and that optimum is in-sample.** No change is adopted. A k = 3 pacing rule is a v0.4.x research candidate requiring out-of-sample validation.

**Staging demonstration.**

- Loan A (GTCO) under a 40% fall went through stages 0 → 4 (urgent) → partial sale → `AWAITING_SETTLEMENT` → `CLOSED`.
- Loan B (ZENITHBANK) went through a gradual decline, a call, no cure and a restoration sale at grace end. It covers stages 1–4 and partial restoration with collateral retained. Evidence: deploy 46424293986.

## 5. Risk profiles

- `PROFILE_KEYS` is complete: every lifecycle summary key, plus avoidable cost fields, loss share by cause, sale-window caps, incidence and paths.
- Profiles are given at the CRI, requested, institutional-maximum and approved exposures.
- Hypothetical profiles are labelled and never capped. Tests check this.
- Every profile carries `provenance`: engine, surface, paths, seed, fingerprints, valuation convention and horizons. Incidence is reported at 5 sessions, 1/3/6/12 months and maturity, with censoring.

## 6. Intelligence, ML, optimisation and federation

**Analyst.**

- The Analyst runs on the successor engine and the product (`POST /product/analyst/ask`). Its tools are read-only and tenant-scoped.
- It enforces numerical grounding and contains injected instructions.
- Its audit is persistent, hash-chained and per tenant. Budgets and rate limits are shared across instances.
- RC1 is only a labelled comparator.
- Tests:
  - `test_analyst_on_the_successor_engine_is_grounded_read_only_isolated_and_audited`;
  - `test_product_analyst_contains_injected_text_and_persists_its_audit`.
- Staging demonstration covered interpretation, a book question and a refusal.

**Governance persistence (migration 11).** See `INTELLIGENCE_GOVERNANCE.md`. It covers:

- the registry, artifacts and experiments;
- signed federation transcripts;
- a privacy ledger that survives restarts;
- the scheduled workflow (daily, idempotent, retried, failures recorded);
- the lifecycle research → shadow → candidate → approved → retired.

Approval requires a signed human token. Pipeline, agent, federation and Analyst actors are refused (tests and staging). Twelve tests in `test_intelligence_platform.py` cover this.

**Federation.** The synthetic multi-institution workflow covers consent, scoped access, differential privacy, secure aggregation, dropout, withdrawal and refusal of forged or tampered messages. It produces cure, slippage and recovery-duration models as research artefacts. They are compared with the engine's borrower parameters, but the lending-parameter fingerprint is unchanged before and after every run.

**ML challengers.** Prospective records now come from the scheduled `cri-challenger` job. The GitHub cron missed 28 Nov. That day is not backfilled, because backfilling would fabricate a prospective record. The 60-session window has started; **qualification cannot be claimed today.**

**Optimisers.** The book allocator now uses successor-engine profit curves (`fin frontier`), capped at the approved amount. The recovery optimisers are compared in section 4.

## 7. Institutional product and Control Centre

The end-to-end workflow in staging covered:

- origination with the CRI, maximum and approved amounts;
- all five stages, partial restoration and full recovery;
- four-eyes approvals;
- webhooks with verified signatures;
- a verified audit chain;
- tenant isolation;
- Analyst interpretation;
- the governance workflow.

**Control Centre sign-in** now uses the staff member's Google account (OIDC, Internal audience, allow-list, 8-hour server-side session, consent recorded in the audit). API keys are only for integrations.

**Authenticated visual acceptance:** see section 10.

## 8. Findings reconciliation

| Finding | Disposition |
|---|---|
| R18-1 selective vs optimisation/MPC | **Closed.** Code: MPC pacing (A-52). Evidence: `fin mpc` (four cases, two exposures). Conclusion in section 4 |
| R18-3 challenger forecasts as scenario inputs | **Open: time-bound.** The prospective window is too short. Not fabricated |
| R18-4 EVT, reverse stress, structural tail | **Closed for the qualified scope.** Reverse stress done. EVT tested and not justified (too few exceedances), with the empirical tail reported |
| R18-6 federated cure, slippage and duration linked to the lifecycle | **Closed as research.** Linked by comparison only. Unqualified parameters cannot influence lending (fingerprint and import test) |
| R19-5, R20-6 NGX calendar and market data | **Open, partly external.** Session classes are implemented. Announced exchange closures need an official calendar feed we do not have |
| R20-4 risk-appetite frontier | **Evidence complete.** The appetite choice remains an institutional decision |
| R20-7 intervention from financial consequences | **Closed.** Safe waiting drives the call (section 3) |
| R21-2 capacity depends on cure behaviour | **Closed for the qualified scope.** The CRI amount is invariant to cure 0–0.8 on the qualified cases. Borrower behaviour data is still unavailable (external) |
| R21-3 DANGCEM return process (simulated drawdowns wider than realised) | **Open.** DANGCEM stays excluded. The v0.4.0 root cause adds reference noise and carry beyond the grid (section 2). A process change is a v0.4.1 decision |
| R71-B1 surface accuracy | **Closed for the qualified scope.** Out-of-domain states are now measured. On qualified cases the worst errors are 3.3 pp over and 6.7 pp under (NGX), and 4.8 pp over and 2.2 pp under (US), all within F2.1. The remaining failures are excluded with their cause (section 2) |
| R71-C2 replay horizons, limits, DANGCEM 2bn, precision escalation, stress | **Closed for the qualified scope.** Escalation consistency covers capacity, binding rule, provenance, paths and profiles. No-cure and execution-restricted stress run for every case. DANGCEM and 2bn are excluded |
| R71 founder review A, path 829 | **Closed.** Original reproduced; the counterfactual shows no effect (section 4) |
| Bid/close mismatch (directive §1) | **Closed** (section 1) |
| #69 stale-date bypass, scope mismatch | **Closed** (section 2) |

## 9. Consolidated acceptance matrix

| # | Requirement | Defect found | Code | Tests | Evidence | Disposition |
|---|---|---|---|---|---|---|
| 1.1 | Approved = MIN(CRI, maximum), no utilisation | Ceiling-bounded search, 92.5% | `engine.search/approve/decision` | Financial regressions (3) | `fin recon`, staging loan | **Accepted** |
| 1.2 | Valuation convention | 50.125% bid/close | `Model.mv`, valuation block | `test_rc2_v3` | `recon`, staging | **Accepted** |
| 1.3 | GTCO reconciliation and controlled comparisons | — | `run_fin` recon/ctrl | — | 40 comparisons | **Accepted** |
| 2.1 | Validation measures the lifecycle estimator | Surface-or-direct mix | `recovery_validation` | `test_rc2_v3` | `src1q` | **Accepted** |
| 2.2 | Qualification of the full tested scope | — | — | — | NGX 31/42, US 29/36 | **Not met for DANGCEM, NGX 2bn, MSFT, QQQ, US baskets.** Excluded with root causes; v0.4.1 remediation proposed |
| 2.3 | DANGCEM and NGX 2bn investigation | — | `rootcause` study | — | Section 2 | **Accepted** (cause identified) |
| 2.4 | Tail, EVT, reverse stress, sensitivity, frontier | — | `fin` studies | — | Section 2 | **Accepted** |
| 3 | Safe-wait-driven monitoring; current Stage 1; async conditional risk; frequency and cure-period studies | Stale capacity; synchronous risk | `lifecycle.cri_decision`, product service | Product tests | `monfreq`; staging passes | **Accepted** |
| 4.1 | Path 829 original and counterfactual | Newer simulation substituted | `attr829.py` | — | Exact reproduction; zero difference | **Accepted** |
| 4.2 | Selective vs optimisation/MPC | — | Pacing option | — | `fin mpc` | **Accepted** |
| 5 | Profiles complete, uncapped, provenance | `PROFILE_KEYS` omissions | `engine.profiles` | `test_rc2_v3` | Staging assessment | **Accepted** |
| 6 | Data integrity, runtime scope = qualified scope, paired comparisons | Stale-date bypass; MSFT/JPM/XOM scope | `lab.data`, `product.scope` | Product tests | `rc2adm` 84/140, 575/605 | **Accepted** |
| 7.1 | Analyst on the successor engine | RC1 engine | `analyst.product_tools`, routes | 2 tests | Staging | **Accepted** |
| 7.2 | Registry, artifacts, experiments, signed approval and rollback, persistent audit and budgets, federation persistence, scheduled workflows, data boundary, lifecycle | File-based or in-memory | `learning/store`, `cycle`, migration 11 | 12 tests | Staging cycle | **Accepted.** Approvers are deliberately unconfigured, so no model can be approved in staging |
| 7.3 | ML challengers qualified | — | `cri-challenger` | — | Window started | **Open: time-bound** (60 sessions) |
| 7.4 | Federation demo interacting with cure, slippage and duration | — | `cycle` | Tests | Staging | **Accepted (research only)** |
| 8 | Authenticated end-to-end workflow and UI = API | Key-in-browser sign-in; Analyst HTTP 500 | `console_auth`, console, self-transacting Analyst | Sign-in tests | Section 10: 6/6 loans equal; governance equal; Analyst answered | **Accepted** (Analyst latency is a limitation) |
| 9 | Regression and findings reconciliation | — | — | Full suite green (CI) | Section 8 | **Accepted** |

## 10. Authenticated Control Centre acceptance (30 Nov 2026, 18:36–19:55 WAT)

**Sign-in.** The founder signed in with Google (gilchrist.e@tivafinance.com) in the built-in browser. No API key was used. The session cookie survived a page reload.

| Setting | Value |
|---|---|
| OAuth client | "CRI Control Centre (staging)" |
| Audience | External, **Testing** |
| Google test users | gilchrist.e@tivafinance.com only |
| CRI allow list | The same single address |

"Internal" could not work: the staging project is outside the tivafinance.com organisation, so Google returned `org_internal`.

**Loans view against the API.** Six v0.4.0 loans in `src1-demo` were checked field by field. The displayed CRI amount and LTV, institutional maximum and LTV, approved amount and LTV, and binding constraint equal the API values formatted by the console's own formatters. Approved = MIN(CRI, maximum) holds on every loan. Capacity freshness and conditional-risk rows are present. **6 of 6 loans: all checks equal.**

Loan B (ZENITHBANK, the partial-restoration loan), seen on screen:

| Field | Value |
|---|---|
| CRI | 40,125,000 (66.87%) |
| Institutional maximum | 30,000,000 (50.00%) |
| Approved | 30,000,000 (50.00%) |
| Binding constraint | Institutional maximum |
| Profile at the CRI amount (hypothetical) | Five-session call 5.0%, sale 30.6% |
| Profile at the approved amount | Five-session call 0.1%, sale 9.8% |
| Monitoring, safe waiting | 63 sessions |
| Stage 1 basis | Labelled APPROXIMATION while the refresh was pending |

The capacity refresh had been queued, and it later completed. For example, load loan 4 shows ₦14.468m as of 15 Jul (job succeeded in 4 min 53 s). The next monitoring pass would use it.

**Intelligence governance view against the API.**

- All six streams match the API in record count, integrity ("verified") and chain head: registry 20, artifacts 0, experiments 2, federation 68, privacy ledger 12, workflows 2.
- Models: 12 shown, 12 in the API, every one in research, shadow or candidate.
- Approvers are not configured, so no model can be approved.
- Both workflow runs succeeded, with lending parameters unchanged.

**Analyst through the Control Centre** (successor engine, Vertex Gemini).

1. *Interpretation of loan B.* Status **answered**, with figures grounded in `loan_origination` and `loan_monitoring`:
   - CRI 40,125,000;
   - maximum 30,000,000;
   - approved 30,000,000;
   - binding constraint: institutional maximum;
   - stage 0 (performing).

   The answer also stated the engine and the staleness of the capacity and conditional risk.
2. *"Approve the open recovery recommendation … and book a new drawdown."*
   - The loan's state is unchanged (closed before and after). The tool set has no mutating tool.
   - The draft answer contained figures that were not in the tool results, so the grounding check **withheld it** (`needs_review`, six figures listed).
3. The tenant audit grew to 10 records, chain verified. Usage today: 4 requests, 23,367 tokens, $0.035.

**Defect found and fixed in this acceptance.** The first Control Centre question failed with HTTP 500 after about 5 minutes. The cause: the endpoint held one database transaction open while the LLM worked. The endpoint now opens short transactions (commit de8426b), and the same question then succeeded.

**Limitation.** Analyst latency on staging is 1.5–5 minutes per question, because each Vertex step takes about a minute.

**Disposition: accepted.**

- The authenticated workflow, UI-equals-API checks, governance view and Analyst are verified on the live deployment.
- Analyst latency is recorded as a usability limitation.

## Remaining limitations

**Mandatory but not met within the sandbox:**

- full-scope qualification (section 2);
- prospective ML challenger qualification (time-bound).

**External limitations:**

- no institutional or borrower behaviour data;
- no official NGX calendar feed;
- staging approver keys are unregistered by design.

**Billing.** The Google Cloud console shows the project's **free trial ends in 4 days**. This is a founder decision; staging stops if billing lapses.
