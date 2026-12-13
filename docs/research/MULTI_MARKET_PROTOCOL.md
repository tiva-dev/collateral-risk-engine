# Multi-market collateral, step 1 (one currency): protocol

*Pre-registered 9 December 2026, before any result. Scope: US equities and ETFs together with crypto
in one USD loan (`US+CRYPTO`). Cross-currency collateral is step 2 and stays unsupported until it is
separately validated and approved.*

## Method under test

1. **One time grid: the exchange's sessions.** Crypto's daily bars are aggregated onto the NYSE
   session calendar:
   - close: the last close on or before the session;
   - high and low: the extremes since the previous session;
   - volume: the sum since the previous session, so weekend and holiday volume counts at the next
     session.

   Crypto's moves over a weekend are therefore one step of risk, not dropped. Crypto that could be
   sold over a weekend is assumed sold at the next session (conservative by up to two days).
2. **Per-instrument execution, as today.** Each holding keeps its own market profile (participation
   cap, spread floor, price limit, settlement). The loan's settlement is the longest of its holdings.
3. **Joint risk.** Returns are bootstrapped jointly by session date, as for any multi-instrument
   collateral.
4. **Bad case.** When crypto is part of the collateral, crypto's calibrated bad-case setting
   (volatility feedback, simulated level 0.3%) applies to the whole collateral. This is
   conservative for the US part.
5. **Weekend monitoring.** Between sessions, crypto is valued at its live quote on the latest
   session's history, as crypto-only loans are today.

## Tests (examined data before the RC1 locked period; dates from 2021)

- **A. Bad-case calibration (task `mixcal`).** On each test date, for baskets of one or two US
  instruments with one or two crypto assets at 50/50, 70/30 and 30/70 by value: the simulated
  1-in-100 fall over 5 sessions against the basket's realised lowest point over the next 5 sessions,
  weekend moves included.
- **B. Replay of the product's own monitoring (task `mixreplay`).** For the same baskets, one loan
  every 10 sessions:
  - each loan is decided by `ttc_decision` and monitored by `v3_monitor` on every calendar day;
  - weekend observations value crypto at that day's close, as a live quote;
  - $250k, 30-day term, the contract's 1-session grace;
  - stress: the borrower never tops up and the collateral is sold within the allowed share of
    volume.

## Decision rule

`US+CRYPTO` is qualified when all three hold:

1. **Calibration:** at 5 sessions the stated 1-in-100 fall is exceeded on at most 2.0% of decisions,
   pooled. This is within the range accepted for the single markets: US 1.4% to 1.7%, crypto 0.9%
   after calibration.
2. **Replay losses:** at most 0.5% of loans lose money, and no single loss exceeds 10% of the loan.
3. **Consistency:** each basket's starting LTV lies between the starting LTVs of its parts decided
   alone (lower bound: the lower part's minus 5 percentage points; upper bound: the higher part's
   plus 5 percentage points). This catches a diversification credit or penalty out of line with
   the parts.

If any test fails, the composite market stays **provisional**. It is then shown in the sandbox
with the failure stated in every decision, and no tuning is done to make it pass. If all pass, it
goes to the founder for approval as **qualified**. No automated step promotes it.
