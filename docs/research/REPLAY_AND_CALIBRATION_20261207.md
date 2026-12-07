# Replay of the CRI's own monitoring, and bad-case calibration (7 Dec 2026)

## Why

The earlier crypto backtest walked loans forward with a simplified rule (daily closes, no advance
notice, a fixed 5-day wait after a call). That is not how the CRI works and it overstated losses.
The replay below runs the product's own code instead.

## Replay (research/methodology_lab/replay.py; task `replay`)

Each historical loan is decided by `ttc_decision` and monitored by `v3_monitor` at every
observation: advance notice; margin call with the contract's 1-session grace; immediate sale when
even the grace is unsafe; a partial sale back to the restoration level at the allowed share of
volume; monitoring continues. Stress: the borrower never tops up. One loan every 10 sessions per
asset, 30-day term, $250k (US, crypto) or ₦5m (NGX).

Observations: daily closes; for crypto from January 2021, every 15 minutes (Alpaca prices) on days
the loan comes within 90% of its call level, valued as a live quote on top of the history to the
previous session (no look-ahead). A loss is debt left when the collateral is gone.

| Market | Loans | Mean starting LTV | Called or sold | Loans that lost money |
|---|---|---|---|---|
| US (daily) | 1,375 | 83% | 15% | 0 |
| NGX (daily; eligible dates only) | 286 | 70% | 12% | 1 (2.2% of the loan, Nov 2025, a fall between two closes) |
| Crypto, 2021-2026 (15-minute), calibrated bad case | 2,278 | 56% | 22% | 1 (3.9% of the loan: UNI, 10 June 2023, a fall within 15 minutes; warned 5 days earlier) |
| Crypto, 2018-2020 (daily only), calibrated bad case | 480 | 50% | 20% | 6, all in the 12 March 2020 crash |

The advance notice came before 91-98% of calls and sales. Runs: 47716137441 (US, NGX),
47719374865 (crypto, 15-minute, previous bad case: 5 losses 2021-2026), 47723233141 (crypto,
calibrated).

## Bad-case calibration (task `ttccal`)

For each past date the simulated 1-in-100 fall over 1, 5 and 10 sessions was set against what
followed (lowest point). Exceedance of the stated 1% at 5 sessions: US 1.4-1.7%, NGX 2.1-2.3%,
crypto 2.0-2.2%. Block sampling did not help; volatility feedback (EWMA response to each simulated
move) helped a little. For crypto, the simulated level that makes a stated 1-in-100 true (0.3%, with
volatility feedback), fitted on 2018-2023, gave 0.9% exceedance on 2024-2026 (out of sample), and is
now used for crypto (`ttc.TAIL_CALIBRATION`). US and NGX are unchanged pending a decision: in the
replay their thinner tail did not cause losses (monitoring caught the falls); it does mean margin
calls are somewhat more frequent than the outlook states.

## Live quotes

Migration 18 stores live bid/ask (`POST /product/market-data/quotes`). A fresh quote (crypto 5
minutes, exchanges 15) values the position at the mid and the engine sells at the bid with the
quoted spread; otherwise the close and an estimated spread are used and labelled. Alpaca's crypto
bid/ask is stored every 5 minutes for crypto held by product loans.
