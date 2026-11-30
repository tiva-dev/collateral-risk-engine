# RC2 v0.3: material financial assumption inventory

**Rule (Report 20 review, sections 1 and 9):** every material assumption must be one of the following, and nothing else:

| Class | Meaning |
|---|---|
| **D** | derived mathematically |
| **E** | estimated from evidence |
| **C** | specified by the lending contract |
| **I** | selected by the institution |
| **X** | an explicitly unvalidated scenario or experimental choice |

Inherited RC1 choices are listed too. An X item may not support a claim of financial superiority until its acceptance test passes.

| ID | Assumption | Value / form | Class | Role | Sensitivity | Acceptance test | Status |
|---|---|---|---|---|---|---|---|
| A-01 | Returns: residuals bootstrapped jointly by date across instruments | RC1 estimator; joint if ≥ 60 common dates | E | Price paths | High | Coverage backtests (RC1 validation); joint tail dependence vs history | Inherited, accepted for RC1 |
| A-02 | Credible daily volatility (posterior bound, pooled prior) | RC1 `sigma_used` | E | Scale of price risk | High | Coverage backtests | Inherited |
| A-03 | Student-t(4) mixing in the tail | RC1 `tail_weight` (estimated) | E | Tail paths | Medium | Tail coverage | Inherited |
| A-04 | EWMA variance decay | λ = 0.94 | X | Volatility clustering | Medium | Estimate λ per market; compare | Open |
| A-21 | Variance mean reversion over a loan term; cap | 1/63 per session towards σ²; cap 25σ² | X | Prevents explosive variance beyond RC1's 150-session horizon | High for long tenors | Long-horizon drawdown and volatility statistics vs history | **New, open** |
| A-05 | Volume dynamics: x = log(V / median) follows AR(1) plus the \|z\| response | ρ and β estimated per instrument (standard errors reported) | E | Executable volume paths | High | Out-of-sample volume forecast coverage | New |
| A-06 | Zero-volume sessions reproduced by date (else at the observed rate) | Estimated | E | Execution gaps | Medium | Observed zero frequency vs simulated | New |
| A-07 | Liquidity for instruments without evidence | Stated per instrument; dynamics pooled or none | X | Execution | High | None possible; always labelled "scenario" | Scenario |
| A-08 | Maximum participation | 10% of executable volume | I | Sale speed | High | Institution sets it | Inherited default |
| A-09 | Market impact | 0.7 σ √(participation) | X | Execution cost | Medium | Calibrate on trade data when available | Inherited, open |
| A-10 | Spread and its stress multiplier | Estimated spread × 1.5 | E / X | Execution cost | Low–medium | Quotes vs range estimate | Inherited |
| A-11 | Execution fee | 0.25% | X | Execution cost | Low | Broker schedule | Inherited |
| A-12 | Collateral unsold within 120 sessions of a recovery start has no recovery value | 120 sessions | X (conservative) | Bounds recovery horizon | High for large or illiquid positions | Sensitivity at 60 / 120 / 250 | **New, open** |
| A-13 | Settlement | NGX T+2, US T+1 | C / configured | Proceeds timing | Low | Confirm NGX/CSCS rule | Configured |
| A-14 | Price limit | NGX ±10% | E | Locked sessions | Medium | Limit events observed | Observed |
| A-15 | Suspensions | Suspected from runs of ≥ 3 missing calendar sessions | E (suspected) | Trading halts | Medium | Confirmed suspension source | Open (no confirmed source) |
| A-16 | Recoverability confidence (margin call and immediate action) | 99% expected shortfall | I (inherited) | Intervention thresholds | High | Institution selects | Inherited |
| A-17 | Restoration level after a call (CRI) | Escalation-clear: the obligation at which the escalated advisory clears, on the residual collateral (`Policy.restore_to`; `call_clear` and `warning_clear` alternatives). Never a new-origination LTV. The 90% ratio applies only to the `cri_fixed_grace` comparator | I | Size of cure and selective sale | Medium | Institution selects | Changed (v0.3.1, founder decision PR #70) |
| A-18 | Margin-call grace | Contract (default 1 session) | C | Cure window | High | Contract | Contract |
| A-19 | Monitoring frequency | Every session (configurable) | I | Intervention timing | Medium | Lab policy comparison | Institution |
| A-20 | Interest after maturity | Contract rate, no default uplift | C / X | Distress accrual | Low | Contract terms | Stated |
| A-22 | Borrower behaviour: missed payments, cure (full or partial), maturity repayment, refinancing, paydown | `Borrower` scenario | X | Lifecycle outcomes | High | No borrower data: always reported as conditional on the scenario, with weak and strong alternatives | Scenario |
| A-23 | Profitability inputs: funding, servicing, recovery costs | NGN 20% / USD 5% funding; 0.25% servicing; 0.5% recovery | X (illustrative) | Net income, return on capital | High for profitability | Institution supplies | Not approved |
| A-24 | Risk appetite | Lifetime expected loss ≤ 10 bp | X (provisional) | Lending decision | High | Institution selects from the frontier | **Not approved** |
| A-25 | Capacity utilisation | 0.925 × risk capacity | I (inherited) | Buffer below capacity | Medium | Institution | Inherited |
| A-26 | Institutional ceilings | Listed equity 65%, ETF 70%, cash 95%; portfolio cap 100% | I | Lender limits | n/a | Institution | Inherited defaults |
| A-27 | Recovery surface (grid, interpolation, isotonic shape constraints) | 6 × 5 × 2 × 3 grid, 1,000 inner paths | D (numerical) | Approximates direct nested recovery | Medium | Error vs direct nested at actual states, calm and stressed, reported per case | New |
| A-28 | Search grid and tolerance | 24 points over the ceiling; bisection to max(0.2% of value, rounding) | D (numerical) | Lending decision | Low | Dense-scan gap reported per case | New |
| A-29 | Common random numbers | Same market paths and borrower draws across exposures, contracts and policies | D | Comparisons | n/a | Tested | New |
| A-30 | Trading calendar | Rule calendar; rows that traded off-calendar are kept and flagged; other off-calendar rows dropped | E / X | Session classes | Low | Exchange-announced closures (not available) | Open |
| A-31 | Loans unresolved at the horizon | Remaining obligation written off | X (conservative) | Loss | Low (0 unresolved in tests) | Count reported | New |
| A-32 | Refinancing at maturity | Only if the loan is not in breach | I | Maturity outcome | Medium | Institution policy | Stated |
| A-33 | Monte Carlo size | 1,000 paths (Lab), up to 2,000 | D (numerical) | Precision | Medium | Seed-to-seed variation | Open |
| A-34 | Recovery at maturity default and after a failed restoration | Unified planner repaying the obligation in full (buffered expected proceeds, 10-session sellable cap, top-up while collateral and window remain); `sell_all` liquidates | C / I | Borrower cost, residual returned | Low | Contract | Changed (v0.3.1): the 1% sale buffer is replaced by the validated planner semantics |
| A-35 | Return-model sample | Sessions with confirmed trading when there are ≥ 250 of them; otherwise all stored sessions. Both estimators reported | E | Volatility | High for NGX | Compare both on every instrument | New (Report 21): carried-forward closes entered as zero returns, inflating the variance ratio and shrinking the effective sample |
| A-36 | Monitoring policy | The institution-selected policy (default: approved CRI five-stage). Conventional maintenance 65/75/85% and `cri_fixed_grace` are labelled comparators only, never substituted | I | Capacity vs interventions | High | Institution | **Changed (v0.3.1, review #71 §1)**: the v0.3 joint policy search is removed |
| A-37 | Recovery cost | 0.5% of proceeds applied to the lender's claim | X | Net income | Low | Servicing cost data | Changed (Report 21): was charged on gross sales, including surplus returned to the borrower |
| A-38 | Executable volume on a lower-limit close | Simulated volume × a ratio drawn from the instrument's observed limit-down sessions (reported volume / median); pooled across the position's instruments when fewer than 5; zero, labelled, without any evidence. An upper-limit close never restricts a sale | E | Recovery speed | High for NGX | Held-out calibration (`PROCESS_VALIDATION.md`) | New (v0.3.1). The v0.3 rule (zero volume at either limit) is kept as a comparator |
| A-39 | Limit carry | The latent excess beyond a limit is carried to the next session (v0.3); `carry=False` alternative | X | Multi-session moves | High for NGX | Held-out calibration, common randomness | Under test (§3); possible double counting with A-40 |
| A-40 | Variance-ratio scaling | RC1's stale-price variance ratio scales the volatility level | E (inherited) | Volatility | High for stale-priced instruments | Held-out calibration with and without | Under test |
| A-41 | Action-delay grid for recoverability | urgent L; call-and-grace g+L; next observation g+L+m; escalation g+L+5; warning horizon g+L+63 | D / I | Stage boundaries, safe waiting | Medium | Grid points; finer grids are possible | New (v0.3.1). The 5-session escalation lead is the approved first-week horizon |
| A-42 | Warning / restrict stage | Debt above the loan's origination capacity rescaled by current / initial recoverability; without a capacity, recoverability after 63 sessions | D | Advisory only, no cash flow | Low | Compare with a recomputed origination search | New (v0.3.1); approximation disclosed |
| A-43 | Data eligibility thresholds | ≥ 250 priced sessions in 300; no missing run > 60 in 252; ≥ 60 provider-reported volume sessions in 120; reported volume within 5 sessions; price on the latest session | D (estimator needs) | Admissibility | High | `app/rc2/eligibility.py` (version rc2-eligibility-1.0) | New (gate #69) |
| A-44 | Five-session first-formal-call limit | 5%, measured on the integrated lifecycle | I (provisional research setting) | Capacity for volatile collateral | High | Institution selects | Restored (founder decision PR #70; review #71 §1) |
| A-45 | Execution latency, observation and notification | Contract grace and liquidation delay; daily observation | C | Waiting and recovery timing | Medium | Contract and operations | Stated |
| A-46 | Outstanding carry in the recovery surfaces (v0.3.2) | Two-sided carry grid −2.5…+1.2 (weighted log move after a limit close or a suspension); v0.3.1 clipped positive carry to 0 | B | Recoverable value at mid-path states | High at limit-up or suspended states (SRC-1 qualification: up to 69 pp underestimate when clipped) | F2.1 on src1q (independent direct seed) | Corrected in v0.3.2 |
| A-47 | Surface domain and direct fallback (v0.3.2) | Volatility multiplier 0.6–5.0 (the simulator's cap), volume state ±3 sd, carry as A-46, proportional residuals within 1.5×; advisory monitoring always computes directly at the exact state | B | Decision recoverability | Medium | F2.1–F2.3 | Stated |
| A-48 | Origination rule (v0.4.0) | Approved = MIN(independent CRI amount, institutional maximum). The CRI search domain is (0, market value]; no utilisation haircut; the approved exposure is evaluated and verified | A (founder decision, PR #70 / final directive) | Every approved amount | High: replaces the ceiling-bounded search and the 92.5% utilisation of v0.3.2 | `test_approved_ltv_is_the_minimum_of_cri_and_the_institutional_maximum`, `test_approve_applies_the_ceiling_after_the_independent_cri_amount`, `test_approved_exposure_is_verified_not_assumed_feasible` | Implemented |
| A-49 | Valuation convention (v0.4.0) | LTVs and the institutional maximum on market value (closing prices plus cash); executable value (bid, spread, fee) and recoverable proceeds only inside the risk calculation | A | Reported LTVs | Removes the 50.125% bid/close artefact | fin-* recon | Implemented |
| A-50 | Safe waiting drives the call (v0.4.0) | A formal call is due exactly when waiting to the next observation is unsafe: calling now and after every grid wait up to the monitoring interval must leave recovery adequate | A | Call timing | Medium (equal to v0.3.2 when recoverability is monotone in delay) | `cri_decision` shared by lifecycle and monitor | Implemented |
| A-51 | Stage 1 capacity freshness (v0.4.0) | The warning stage uses a capacity re-computed at the current state, at most 5 sessions old; a stale capacity queues an automatic refresh and the pass states its basis | B | Warning stage | Low (advisory, no cash flow) | monitoring summary `capacity_freshness` | Implemented |
| A-52 | Execution pacing (research) | Selective planner sells at the participation cap; MPC comparator: receding-horizon Almgren-Chriss share over the remaining 10-session window (urgency k) | C | Recovery comparison (R18-1) | Research only | fin-* mpc | Comparator only |

**Removed from origination in v0.3** (still in RC1, which is frozen):

- RC1's haircut rescaling 1 − H0 × σ_t/σ_0 × √(1/ν_t);
- the 0.05 volume floor and the 0.99 haircut ceiling;
- no-fill probability = 0.5 × unchanged-close share;
- the 5-session, 95% first-passage origination constraint (it remains available as a diagnostic);
- hypothetical volume derived from the collateral size;
- RC1's volume-coverage data-quality gate. Market-data quality is reported, never converted into risk.
