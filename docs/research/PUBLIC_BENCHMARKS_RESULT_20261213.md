# Time-to-cash against published margin rules on real prices (13 December 2026)

Release item A5. The same loans as the LTV comparison of 6 Dec (§4): at each past date each method
sets a starting LTV and a margin-call level, the loan follows the real prices that came next (a
check every trading day, 30-day loans, a borrower who never tops up after a call, the stress case),
and the shares are sold at the allowed share of each day's real volume. Data before the lock date
only. Validation run 49062932788 (branch `research/a5-public-benchmarks`), summary job
`backtest-summary`.

The published rules are mapped as in `BENCHMARK_SUITE.md` (our mapping, stated there):
Regulation T initial 50% with FINRA 4210 maintenance (call at 75%); FINRA portfolio margin
(OCC TIMS ±15%, 80% with call at 85%); Basel CRE22 haircuts scaled to the 20-day secured-lending
period: main-index equities (78.8%, call at 85%) and other listed equities (64.6%, call at 75%).

## US ($250k positions, Oct 2021 to Apr 2026, 1,263 loans)

| Method | Average LTV | Loans margin-called | Loans with any loss | Loss as % of amount lent |
|---|---|---|---|---|
| **Time-to-cash** | **80.2%** | **11.0%** | **0.40%** | **0.0054%** |
| Reg T / FINRA 4210 | 50.0% | 0.3% | 0 | 0 |
| FINRA portfolio margin | 80.0% | 30.7% | 0.63% | 0.0264% |
| Basel CRE22, main index | 78.8% | 23.5% | 0.63% | 0.0387% |
| Basel CRE22, other listed | 64.6% | 6.8% | 0 | 0 |
| Fixed 50% / call 65% | 50.0% | 1.7% | 0 | 0 |
| Fixed 70% / call 80% | 70.0% | 8.9% | 0.16% | 0.0045% |

At $25m: time-to-cash 79.5% average LTV, 11.2% called, 0.24% with a loss, 0.0032% of the amount lent.

## NGX (₦5m positions, Oct 2025 to Apr 2026, 290 loans)

| Method | Average LTV | Loans margin-called | Loans with any loss | Loss as % of amount lent |
|---|---|---|---|---|
| **Time-to-cash** | **66.0%** | **2.8%** | **0** | **0** |
| Reg T / FINRA 4210 | 50.0% | 0 | 0 | 0 |
| FINRA portfolio margin | 80.0% | 29.7% | 2.07% | 0.0392% |
| Basel CRE22, main index | 78.8% | 24.5% | 0.34% | 0.0024% |
| Basel CRE22, other listed | 64.6% | 6.9% | 0 | 0 |
| Fixed 50% / call 65% | 50.0% | 0.3% | 0 | 0 |
| Fixed 70% / call 80% | 70.0% | 9.3% | 0 | 0 |

At ₦500m: time-to-cash 56.7% average LTV (larger positions take longer to sell); the fixed rules
lend the same at any size.

## What it shows

- **Against the rules that lend as much** (portfolio margin, Basel main index, about 80% in the
  US): time-to-cash margin-calls a third to a half as many borrowers and loses five to seven times
  less, because it lends less on assets that are volatile or slow to sell and more on the rest.
- **Against the conservative rules** (Reg T 50%, Basel other listed 64.6%): time-to-cash lends
  60% and 24% more in the US, with losses of 0.005% of the amount lent where they had none.
- **NGX:** time-to-cash lends a little more than Basel's other-listed rule with less than half the
  margin calls; neither lost money. The window is six months (NGX volume exists only from Aug 2025),
  so losses cannot yet separate the safer methods.

## Limits

- Borrowers are assumed to walk away after a call, which overstates losses for every method alike.
- Single stocks only; portfolios follow the same method and are covered by the multi-market tests.
- The mapping of each published rule to a starting LTV and a call level is ours (`BENCHMARK_SUITE.md`).
- The planned reference methods (liquidity-adjusted ES, Almgren–Chriss, Vasicek, Euler allocation,
  CCP historical-simulation margin) are not part of this comparison.
