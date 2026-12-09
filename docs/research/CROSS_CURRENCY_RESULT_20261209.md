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

## Re-run at no conversion cost or delay (9 December 2026)

*Run 48371745720 (commit 3cc358c). Same protocol, same dates and instruments; the only change is the
conversion terms, now 0% and 0 days, the default each institution can change in its policy.
Summary: `cross_currency_summary_00_20261209.json`.*

| Test | Rule | At 1% and 1 day | At 0% and 0 days |
|---|---|---|---|
| Bad-case calibration (5 sessions) | exceeded at most 2.0% | 1.5% | **Passes:** 1.5% (6 of 395) |
| Replay of the product's monitoring | at most 0.5% lose; none above 10%; none through the 2024 appreciation | 1 of 395 lost 1.1% | **Passes:** 1 of 395 lost 1.2% (crypto, January 2026); the 14 loans through the 2024 appreciation lost nothing |
| Currency effect | naira LTV above the dollar LTV by more than 1 point on at most 5% | 3.8% | **Fails:** 25 of 395 (6.3%); median 1.9 points, at most 5.4 |

- **Safety is unchanged.** Removing the conversion cost and delay did not add a single loss.
- **The failing test is a consistency check, not a loss.** Without the cost and the extra day, 25
  naira decisions lent slightly more than the same collateral would get as a dollar loan. All 25
  were made between December 2024 and July 2026, a period of a stable-to-firmer naira; none of the
  25 loans lost money. Average starting LTVs stay below the dollar figures (US 76% against 83%,
  crypto 52% against 55%, US + crypto 67% against 72%).
- Per the protocol, nothing was tuned.

## Status

Approved by the founder on 9 December 2026 on the run at 1% and 1 day, and confirmed the same
evening at the default of no conversion cost or delay, accepting the currency-effect exception: the
test assumed exchange-rate risk can only lower the amount lent, but for a naira lender holding dollar
collateral a weaker naira raises the collateral's value, so a naira amount above the dollar amount
is not wrong in itself, and the safety tests are unchanged. No cap on the naira amount is applied.
`US@NGN`, `CRYPTO@NGN` and `US+CRYPTO@NGN` are **qualified**.

**Limit of this replay:** it checks prices once a day. The one loss (XRP alone, February 2026) came
from a one-day fall of about 19% the day after the margin call. The product monitors crypto loans
every 1, 5 or 15 minutes (the policy's choice) on live venue quotes; a replay of naira crypto loans
on 15-minute prices has not been run.
