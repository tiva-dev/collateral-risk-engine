# Stablecoins as collateral: validation protocol (9 December 2026)

*Fixed before any result is seen. The founder approved accepting stablecoins as collateral on
9 December 2026, as part of letting borrowers convert pledged crypto (for example ETH into USDT)
after Lombard has checked the change.*

## Scope

- **USDT** (Tether) against the US dollar, as crypto collateral, alone or with other holdings.
- **USDC is not in scope yet.** The data-source study of 9 December 2026 found no free daily
  history that covers its March 2023 de-peg: Coinbase quotes no USDC-USD market (it treats USDC as
  dollars), Kraken's public candles start in December 2024, and Alpaca's series starts in
  August 2023 with bad prints. USDC needs a history source before it can be tested.

## Data

- USDT daily candles from Coinbase Exchange, May 2021 to the examined-through boundary
  (25 November 2026), published in the crypto research dataset next to the existing instruments.
  The series includes the May 2022 de-peg (a daily low of $0.941).
- Nothing from the RC1 locked evaluation period is used.
- The existing crypto instruments keep their data. The pooled volatility prior uses the same
  12 instruments as before, so adding USDT changes no other instrument's decision.

## Tests

1. **Bad-case check.** On USDT decision dates every 5 sessions, starting from the 300th session,
   compare the real lowest price over the next 5 sessions with the model's 1-in-100 low, using
   crypto's sampling (feedback). It passes when the real low is below the model's 1-in-100 low
   on **at most 2%** of dates.
2. **Replay of the product's monitoring.** The CRI's own monitoring is replayed on USDT-only
   loans, one every 10 sessions, with 15-minute prices where available. It passes when all three
   hold:
   - at most **0.5%** of loans lose money;
   - no loan loses more than **10%** of the loan;
   - **no loss** on any loan outstanding between 9 and 14 May 2022 (the de-peg).
3. **Reported, not a test:** the average starting LTV on USDT, and the share of loans called or
   sold.

## Decision rule

USDT is qualified when both tests pass and the founder approves. Until then, every decision that
holds USDT says "provisional" and states this protocol's status. If a test fails, USDT stays
provisional with the result stated, and nothing is tuned.
