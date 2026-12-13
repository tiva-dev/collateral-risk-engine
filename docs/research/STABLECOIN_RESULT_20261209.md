# Stablecoins as collateral: result (9 December 2026)

*Protocol: `STABLECOIN_PROTOCOL.md`, fixed before this run. Run 48415322570: USDT only, crypto
research dataset `crypto-650b764776a76b6c` (the 12 existing instruments unchanged, 31,678 rows,
plus USDT from Coinbase, 2,032 rows from May 2021).*

## Verdict: one of two tests fails. USDT stays provisional.

| Test | Rule | Result |
|---|---|---|
| Bad-case check (5 sessions, crypto's sampling) | real low below the model's 1-in-100 on at most 2% of dates | **Fails:** 11 of 344 dates (3.2%). Also 4.1% at 1 session and 2.9% at 10 |
| Replay of the product's monitoring | at most 0.5% lose; none above 10%; none through the May 2022 de-peg | **Passes, with a caveat:** 169 loans, none lost money, none was called; the loans open on 29 April and 9 May 2022 lost nothing. The replay used daily closes only (no 15-minute prices were available for USDT), and daily closes miss intraday de-pegs |

## What the numbers say

- **The model lends close to the full value of USDT:** a starting LTV of 94.8% on every
  date, with the margin call at 99.6%. A fall of about 5% would trigger a call.
- **The model understates USDT's falls.** A stablecoin barely moves most days, then occasionally
  drops sharply (May 2022: a daily low of $0.941). The model's bad case comes from the quiet days,
  so the real falls beat it more often than the 1% it is built for.
- **In practice the lender's cap binds.** Each policy's crypto LTV (for example 40%) applies to
  USDT as it does to other crypto, far below 94.8%.

## Status

USDT is accepted as collateral and every decision that holds it says **provisional**, stating
this result. Nothing was tuned. Qualifying it needs a bad case that allows for de-pegs, tested
before use, and a replay on 15-minute prices. USDC remains unsupported (no free history through
its March 2023 de-peg).
