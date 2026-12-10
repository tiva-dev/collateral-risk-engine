# Stablecoins: a bad-case method that allows for losing the peg (protocol, 10 December 2026)

*Fixed before any result is seen. This follows the USDT result of 9 December 2026
(`STABLECOIN_RESULT_20261209.md`): the engine's own bad case understated how far USDT can fall
(3.2% of dates against a 2% limit), and the replay used daily closes, which miss intraday
de-pegs. The founder asked for a method that allows for losing the peg, fixed before testing
and tested on 15-minute prices, and for USDC, USDG and OUSD as well as USDT.*

## Coins and data (all before the examined-through boundary, 25 November 2026)

| Coin | 15-minute prices against USD | Notes |
|---|---|---|
| USDT | Coinbase Exchange, from May 2021 | May 2022 de-peg: 15-minute low $0.941 |
| USDC | Bitstamp, from 2021 | March 2023 de-peg: 15-minute low $0.805 on Bitstamp (OKX against USDT: $0.870, reported as a cross-check) |
| USDG (Paxos Global Dollar) | Bitstamp, from its first available bar | Launched November 2024; no de-peg in its history |
| OUSD (Open USD, Open Standard) | Kraken daily bars only | Launched 30 September 2026: no 15-minute history before the boundary. Reported, not tested |

The study of 10 December 2026 (data-sources run, part `stablecoins_15m`) found these sources.
Coinbase quotes no USDC, USDG or OUSD market against USD.

## The method

**Reference class.** USDT and USDC: the two dollar stablecoins with long histories, and with one
de-peg each. Newer coins inherit the class's experience. Every quantity is computed only from
data before the decision date (an expanding window, no look-ahead).

1. **De-peg allowance (D).** The largest fall within any one hour seen in the reference class: the
   lowest 15-minute low over the next four bars, relative to the price at the start of the hour.
   One hour is the time to sell after the sale trigger (crypto trades around the clock).
2. **Bad case (B).** The 1-in-100 lowest price over the next 5 days, relative to the start. It is
   the 1st percentile of the pooled reference-class history (windows starting at each 00:00 UTC,
   using 15-minute lows). The coin's own history is used instead when it is worse.
3. **Loan levels.** With a sale cost c = 0.5%:
   - the sale is triggered at LTV  S = (1 − D)(1 − c);
   - the most lent at the start is LTV0 = S × (1 + B), which leaves the 1-in-100 five-day fall
     between the start and the sale trigger.

## Tests (per coin; a coin with fewer than 50 test dates is reported, not tested)

1. **Bad-case check.** On dates every 5 days (from 180 days after the coin's first bar), the real
   lowest 15-minute price over the next 5 days falls below B on at most **2%** of dates.
2. **Replay at 15-minute prices.** One loan opened at LTV0 at 00:00 UTC each day, 30-day term:
   - The LTV is checked every 15 minutes.
   - When it reaches S, the collateral is sold at the lowest 15-minute low of the following hour,
     less c.
   - The borrower never tops up, which is conservative.

   It passes when all three hold:
   - at most **0.5%** of loans lose money;
   - no loan loses more than **10%** of the loan;
   - **no loss** on any loan outstanding during a de-peg (USDT 9-14 May 2022, USDC 10-13 March 2023).
3. **Reported, not tests:**
   - LTV0 and D over time;
   - the share of loans sold;
   - USDC's result with OKX's prices instead of Bitstamp's.

## Decision rule

- A coin passes when tests 1 and 2 pass on its own data. It is then put to the founder for approval.
- A coin without enough history (OUSD) stays provisional, with the method applied and the reason stated.
- If a test fails, the coin stays provisional with the result stated, and nothing is tuned.
- This is a research method. If it passes, it replaces the engine's stablecoin bad case only after
  it is built into the engine and checked again in the product's own replay.
