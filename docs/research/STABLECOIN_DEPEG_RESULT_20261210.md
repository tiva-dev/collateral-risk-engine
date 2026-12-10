# Stablecoins: the de-peg method, result (10 December 2026)

*Protocol: `STABLECOIN_DEPEG_PROTOCOL.md`, committed (4a98fd2) before this run. Run 48499011879
(data-sources workflow, part `depeg`). Summary: `stablecoin_depeg_summary_20261210.json`.*

## Verdict

| Coin | 15-minute data | Bad-case check (≤ 2%) | Replay (≤ 0.5% lose, none > 10%, none through a de-peg) | Result |
|---|---|---|---|---|
| USDT | Coinbase, May 2021 to 25 Nov 2026 (195,067 bars) | **Pass:** 1 of 370 dates (0.3%) | **Pass:** 1,821 loans, none lost; 29 sold; 68 ran through a de-peg, none lost | Passes: put to the founder |
| USDG | Bitstamp, Aug 2025 to 25 Nov 2026 (43,930 bars) | **Pass:** 0 of 55 dates | **Pass:** 247 loans, none lost, none sold | Passes: put to the founder. Its history is short (15 months) and includes no de-peg; it is protected by the allowance learned from USDT and USDC |
| USDC | Bitstamp, Jan 2021 to 25 Nov 2026 (206,880 bars) | **Pass:** 5 of 394 dates (1.3%) | **Fail:** 1 of 1,944 loans lost money, 9.3% of the loan, during its own de-peg | Stays provisional |
| OUSD (Open USD) | Kraken daily only, 57 bars from 30 Sep 2026 | Not tested | Not tested | Stays provisional: too little history |

Nothing was tuned.

## What happened

- **The method lends about 82% of a stablecoin's value today.** One hour's worst fall seen in the
  two long histories (USDC on Bitstamp, March 2023: −13.5% within an hour) is the allowance
  between the sale trigger and the debt. The 1-in-100 five-day fall (about −4.6%) is the room
  between the start and the sale trigger. Before March 2023, with only USDT's May 2022 de-peg to
  learn from, the method lent about 90%.
- **The USDC loss is the method meeting a bigger de-peg than it had seen.** A loan opened at
  00:00 UTC on 11 March 2023 at 90.3%, with USDC already sliding, was sold at 05:45. USDC fell
  further within the hour, to $0.805 on Bitstamp, and the sale came up 9.3% short. The method had
  only USDT's −5.9% hour to go on. It also has no rule against lending while a coin is already off
  its peg. Both are findings, not fixes: a change needs its own protocol and test.
- **USDT passes.** Its own de-peg (May 2022) came after the method had learnt from a −4.6% hour.
  Every loan through it was sold or survived without loss.
- **The cross-check of USDC on OKX's prices produced no loans.** The window fetched (January to
  May 2023) was shorter than the 180 days of history the replay requires before the first loan.
  This was a design error in the protocol's cross-check, so OKX's view is not tested. OKX's low
  that day was $0.875, against Bitstamp's $0.805.

## Status

- **USDT and USDG** pass both tests. They are put to the founder for approval of this method for
  those coins. The engine's own stablecoin bad case (which failed on 9 December) is replaced only
  after the method is built into the engine and checked again in the product's replay.
- **USDC** stays provisional, with this result stated.
- **OUSD** stays provisional: about eight weeks of daily prices.
