# Cross-currency collateral, step 2a: result (9 December 2026)

*Protocol: `CROSS_CURRENCY_PROTOCOL.md`, fixed before this run. Run 48348600835 (commit f85a617):
naira loans on US, crypto and US + crypto collateral. CBN official USD/NGN history, 6,109 dates from
December 2001; examined market data before the RC1 locked period. Summary:
`cross_currency_summary_20261209.json`.*

## Verdict: all three pre-registered tests pass. Awaiting the founder's approval.

| Test | Rule | Result |
|---|---|---|
| Bad-case calibration in naira (5 sessions) | exceeded at most 2.0% | **Passes:** 1.5% (6 of 395): US 3 of 135, crypto 2 of 137, US + crypto 1 of 123 |
| Replay of the product's own monitoring, in naira | at most 0.5% lose; none above 10%; none through the 2024 appreciation | **Passes:** 1 of 395 lost money (XRP, January 2026, 1.1% of the loan). The 14 loans outstanding during the February–March 2024 appreciation lost nothing. 15% were called or sold |
| Currency effect (naira amount against the dollar amount for the same collateral) | above by more than 1 point on at most 5% | **Passes:** 15 of 395 (3.8%), at most 4.8 points |

## What the numbers say

- **Naira loans lend less against the same collateral than dollar loans.** Average starting LTV:
  - US: 75% (dollar loans 83%);
  - crypto: 52% (55%);
  - US + crypto: 66% (72%).

  The difference comes from the exchange-rate moves the history carries, the 1% conversion cost,
  the extra settlement day and naira interest.
- **Large exchange-rate moves were handled.** 44 loans saw the naira rate move more than 10% during
  their term, including the official appreciation of December 2023 (about 13%) and the January 2024
  devaluation (about 70%). None of them lost money.
- **Not covered:** 55 of 450 planned decisions had no result. Most fell in early 2021, where
  instruments lacked two years of history, as for dollar loans. 17 were dates where a holding had no
  price yet.

## Limits to keep in mind

- **The official rate was managed before June 2023,** so for those years the history shows less
  exchange-rate movement than the market had.
- **Conversion direction:** the test converts sale proceeds from dollars into naira, which is the
  easy direction. Naira collateral against dollar loans (step 2b) needs the reverse conversion and
  NGX volume history through the devaluations, and stays unsupported.

## Status

The markets `US@NGN`, `CRYPTO@NGN` and `US+CRYPTO@NGN` are deployed as **provisional**, stating this
result, until the founder approves them as qualified.
