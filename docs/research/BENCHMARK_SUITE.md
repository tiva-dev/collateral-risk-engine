# CRI external benchmark suite

**Status:** research (Report 18 review, section 5). CRI is compared with transparent reference implementations of publicly documented methods, not only with earlier CRI versions.

**What this is not:**

- Proprietary lender, broker and CCP implementations are not available to us.
- No result here claims superiority over any firm's actual methodology.
- Each benchmark implements a public rule, with every mapping assumption stated.

## Implemented (lifecycle simulator, matched cohorts, paths and seeds)

| Benchmark | Public source | Origination LTV | Margin call (absolute LTV) | Mapping assumptions |
|---|---|---|---|---|
| `bench_regT_finra4210` | Regulation T initial margin 50%; FINRA Rule 4210(c) maintenance, generally 25% of market value for long equity | 0.50 | 0.75 | Strategy-based account. Restoration target is the origination LTV. No house add-ons. |
| `bench_tims_pm15` | FINRA portfolio margin: OCC TIMS ±15% stress range for eligible equities | 0.80 (a 5 pp house buffer, which is **our assumption**) | 0.85 | Single-scenario ±15% on long equity only; no other TIMS components. |
| `bench_basel_cre22_main_index` | Basel CRE22.44: 15% main-index-equity haircut (10-day); CRE22.61: 20-business-day minimum holding period for secured lending; square-root-of-time scaling | 1 − 0.15·√2 = 0.788 | 0.85 (the unscaled 10-day level) | Basel haircuts are capital-recognition rules, not a lending policy. Using them as origination and maintenance levels is our mapping. NGX large caps are treated as main-index equities. |
| `bench_basel_cre22_other_listed` | CRE22.44: 25% for other listed equities | 1 − 0.25·√2 = 0.646 | 0.75 | As above; a sensitivity for non-index names. |

**Comparisons (runner part `bench-{US,NGX}`):**

- Two cases: base (refinance at maturity, cure probability 0.5) and adverse (default at maturity, zero voluntary cure).
- Positions: retail and institutional; CRI portfolios and concentrated single names.
- Point-in-time settlement.
- Two exposure modes:
  - **policy:** each method lends its own rule LTV, which measures financial efficiency, meaning credit extended per unit of collateral;
  - **matched:** every method lends RC1's approved credit, which isolates downside protection and borrower disruption at equal exposure.

**Reported per method:**

- credit extended;
- lender loss and censoring;
- margin calls;
- liquidations;
- borrower execution cost;
- realised interest;
- for each of the above, matched differences against RC1 with quarter-clustered intervals.

Paired differences are computed from the per-cohort records (COHORTS lines) by `research/methodology_lab/analysis/bench_an.py`, using the same cohort keys and common seeds. The runner's own RESULT/POOLED lines are marginal summaries pooled by mode and case.

## Planned reference implementations (not yet implemented)

| Area | Public method | Use |
|---|---|---|
| Liquidity-adjusted ES | Bangia–Diebold–Schuermann–Stroughair (exogenous spread); FRTB liquidity-horizon scaling | haircut benchmark that adds liquidity to volatility, and a cross-check on CRI's liquidity component |
| Stressed liquidation value and optimal execution | Almgren–Chriss mean-variance execution with stressed volatility and volume | benchmark for selective and MPC recovery schedules |
| Portfolio credit risk | Vasicek asymptotic single-risk-factor model | portfolio loss distribution and capital for a book of margin loans |
| Capital allocation | Euler allocation of expected shortfall | per-loan capital contributions against CRI's lifecycle capital proxy |
| CCP-style margin | historical-simulation VaR/ES margin with a lookback including stress | collateral-assessment benchmark |

## Data

All benchmarks use the same examined public historical data as CRI: US SIP via the provider, and NGX. Institutional use of market data needs licence review (release matrix item C7).
