# Data requirements (SRC-1)

CRI makes a decision only on data that passes the eligibility contract `rc2-eligibility-1.0` (`app/rc2/eligibility.py`, issue #69). Data that fails it returns `UNSUPPORTED_DATA`, with reasons and no number. During monitoring, a failure raises a `data_review` recommendation: restrict new borrowing and review. A data failure never triggers a sale.

## Per instrument

| Requirement | Rule |
|---|---|
| Price history | Daily closes on the exchange calendar, with enough traded-return history for the return model (250 traded sessions for the estimate) |
| Freshness | The last bar is at most 1 session old, measured on the exchange calendar |
| Volume evidence | Reported daily volume over the recent window. A zero-volume session counts as observed no-trade, and is kept apart from a missing session. NGX volume evidence is available from 1 August 2025 |
| Currency | The instrument's currency equals the loan currency. Cross-currency lending is not supported |
| Corporate actions | Adjusted closes are used for returns |
| Price limits | Daily limits (NGX) are modelled, and the limit-down executable volume is taken from evidence |

## Per portfolio

- 1 to 12 listed securities, with positive quantities and optional cash in the loan currency.
- Quantities are pledged to one open loan at a time.

## Sandbox market data

The sandbox runs on Tiva's recorded research datasets (NGX and US examined datasets) through a simulated clock. These datasets are licensed and stay in private storage; they are never exported through the API. Production use needs a live licensed market-data feed, which is not part of SRC-1.

## What CRI does not need

The sandbox needs no borrower identity, credit file or institutional data. Borrower behaviour after a call or at maturity is a stated scenario in the policy (`recovery.borrower_cures_calls`, `recovery.borrower_at_maturity`). It is not estimated from data: no institutional training-data access is approved.
