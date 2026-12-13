# Multi-market collateral, step 1: result (9 December 2026)

*Protocol: `MULTI_MARKET_PROTOCOL.md`, fixed before this run. Run 48294648984 (commit a78d54d):
US equities and crypto in one USD loan, examined data before the RC1 locked period. Summary:
`multi_market_summary_20261209.json`.*

## Verdict: two of the three pre-registered tests pass. By the rule, US + Crypto stayed provisional.

**Decision (9 December 2026): the founder approved US + Crypto as qualified on this evidence** (option 1
below). The one consistency exception, a 6-point diversification credit against the 5-point band, was
accepted at approval. Every decision states the market's qualification and this result.

| Test | Rule | Result |
|---|---|---|
| Bad-case calibration (5 sessions, weekend moves included) | stated 1-in-100 exceeded at most 2.0% | **Passes:** 0.8% (3 of 374), the same at 50/50, 70/30 and 30/70 |
| Replay of the product's own monitoring | at most 0.5% of loans lose money, no loss above 10% | **Passes:** 0 of 374 loans lost money; 17% were called or sold, 23 with crypto sold over a weekend; advance notice came before every call and sale (62 of 62) |
| Consistency with the parts decided alone | starting LTV within the parts' range ±5 pp | **Fails, narrowly:** 373 of 374 within. One loan (TSLA with BCH, 30 April 2024) was 6 pp above both parts (62% against 56% and 52%) |

The single failure is a diversification credit. Two holdings that moved independently made the
pair's bad case smaller than either one's alone. That is the expected direction, but it is one
percentage point beyond the band fixed in advance. Per the protocol, nothing was retuned.

## What the numbers say

- **Starting LTVs:** 72% on average (77% at 70/30, 72% at 50/50, 66% at 30/70). The median basket
  sits 14 pp above its lower part and 11 pp below its higher part, so the mix behaves as a blend.
- **Weekends are handled:** crypto that fell over a weekend was valued at its live price and sold
  where needed, before the US market reopened.
- **Not covered:** 76 of 450 planned decisions had no result. 72 of them fell in early 2021,
  where the instruments lacked two years of history (`UNSUPPORTED_DATA`), as for single-market
  loans. 4 found no common session for the basket on that date, most likely because one holding had
  no prices yet. That is reported as an error instead of as unsupported data, and will be checked.

## What it means for the product

US + Crypto is deployed to the sandbox as **provisional**: every decision says so and states these
results. Turning it into a qualified market is the founder's decision. No automated step promotes
it. The options are:

1. **Approve as qualified on this evidence.** The failure is one loan, one point outside the band,
   in the expected direction.
2. **Keep it provisional and pre-register a new consistency test.** For example, a band set by the
   measured correlation of the parts. This needs fresh dates.
