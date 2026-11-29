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
| A-17 | Restoration ratio after a call | Obligation restored to 90% of recoverable value | I | Size of cure and selective sale | Medium | Institution selects; frontier sensitivity | Experimental default |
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
| A-34 | Selective recovery at maturity default | Sell the obligation plus 1% (accrual to settlement), top up if short; `sell_all` liquidates | C / I | Borrower cost, residual returned | Low | Contract | New (Report 21); previously the whole holding was sold |
| A-35 | Return-model sample | Sessions with confirmed trading when there are ≥ 250 of them; otherwise all stored sessions. Both estimators reported | E | Volatility | High for NGX | Compare both on every instrument | New (Report 21): carried-forward closes entered as zero returns, inflating the variance ratio and shrinking the effective sample |
| A-36 | Monitoring policy | Searched jointly with the amount: CRI recoverability; conventional maintenance 65 / 75 / 85% restoring to the origination LTV; all selective recovery. Largest verified amount chosen | I (institution chooses) | Capacity vs interventions | High | Institutional intervention appetite | New (Report 21) |
| A-37 | Recovery cost | 0.5% of proceeds applied to the lender's claim | X | Net income | Low | Servicing cost data | Changed (Report 21): was charged on gross sales, including surplus returned to the borrower |

**Removed from origination in v0.3** (still in RC1, which is frozen):

- RC1's haircut rescaling 1 − H0 × σ_t/σ_0 × √(1/ν_t);
- the 0.05 volume floor and the 0.99 haircut ceiling;
- no-fill probability = 0.5 × unchanged-close share;
- the 5-session, 95% first-passage origination constraint (it remains available as a diagnostic);
- hypothetical volume derived from the collateral size;
- RC1's volume-coverage data-quality gate. Market-data quality is reported, never converted into risk.
