# Reverse stress for time-to-cash loans (13 December 2026)

Release item A4, component 6 of `TAIL_RISK_VALIDATION_FRAMEWORK.md`. Validation run 49065063745
(branch `research/a5-public-benchmarks`), the same 1,553 real-price loans as the public-benchmark
comparison (US Oct 2021 to Apr 2026; NGX Oct 2025 to Apr 2026; data before the lock date only).

**Question.** For each loan time-to-cash would have made: once a margin call is not cured, how far
must the price fall during the sale before the lender is short, and how much worse does that get if
the lender acts two days late, or volume falls to a half or a quarter? Then: how often did a fall
that large, over that many sessions, happen in the stock's own history before the loan?

By construction time-to-cash sets the margin-call level so that the proceeds cover the debt unless
the price falls more than its bad case (1 in 100 given current volatility) over the sale. The
thresholds below are therefore the method's own numbers under stress, not new assumptions.

## Results

| Market, size | Scenario | Median fall that causes a loss | Loans short with no fall at all | Past frequency of a fall that large |
|---|---|---|---|---|
| US, $250k | base | 7.7% | 0 | 2.5% |
| | 2 days late | 7.6% | 0 | 3.9% |
| | volume at a quarter | 7.7% | 0 | 2.5% |
| US, $25m | base | 8.6% | 0 | 2.4% |
| | 2 days late | 8.5% | 0 | 3.6% |
| | volume at a quarter | 8.2% | 0 | 5.2% |
| | 2 days late, volume at a quarter | 8.1% | 0 | 6.4% |
| NGX, ₦5m | base | 14.1% | 0 | 1.6% |
| | 2 days late | 13.9% | 0 | 2.2% |
| | volume at a half | 13.5% | 7.2% | 5.4% |
| | volume at a quarter | 13.4% | 7.2% | 8.8% |
| NGX, ₦500m | base | 21.9% | 0 | 1.2% |
| | 2 days late | 21.8% | 0 | 1.5% |
| | volume at a half | 16.9% | 12.4% | 10.3% |
| | volume at a quarter | 12.4% | 28.6% | 31.9% |

"Past frequency" counts every window of that length in the stock's history before the loan. It is
not conditional on the volatility at the time of the loan, which the method uses.

## What it shows

1. **Delay matters modestly.** Acting two days late raises the chance of a loss-sized fall by about
   half (US 2.5% to 3.9%), so the lender's speed after a missed call is worth keeping fast.
2. **The bad case is breached more often unconditionally than its 1-in-100 design** (US about 2.5%).
   That is expected when calm and volatile periods are mixed, since the method uses the volatility at
   the time; the conditional calibration (`ttccal`, 7 Dec) is the test of the design itself. It is
   disclosed here because a credit committee will ask.
3. **Liquidity is the NGX exposure, not price.** If volume falls to a quarter, 29% of ₦500m loans
   (7% of ₦5m loans) would leave the lender short with no price fall at all: the shares cannot be
   sold within the 120-session window. US sizes are barely affected.

## What follows (for decision, not changed here)

- An institution policy limit on position size relative to median volume for NGX (for example, no
  more than N sessions to sell) would remove most of the liquidity-collapse exposure. The level is a
  risk-appetite decision.
- Disclose the unconditional figure beside the 1-in-100 design in the decision explanation.

Nothing in the method was changed or tuned on these results.
