# CRI LTV methodology: side-by-side comparison and recommendation

*6 December 2026. This is a diagnostic comparison: no production change has been made.*

## 1. Recommendation

**Set the LTV and the margin-call level with the time-to-cash method, using the corrected market estimates.** Keep the simulation engine as an independent cross-check and for monitoring, not as the thing that sets the LTV.

Why:

- **The two methods now agree.** After the fixes in section 5, they land within 5 percentage points of each other for 82% of stocks and dates, and within 10 points for 96%. The one large gap (AIRTEL in July, section 6) is explained.
- **Time-to-cash can be explained line by line.** Every LTV comes from five numbers a credit committee can read: days to sell, the bad-case fall over that time, selling costs, interest, and room before the first margin call. The simulation engine reaches a similar answer through thousands of simulated loan lives, which nobody can audit by eye.
- **It is cheap.** It takes seconds per loan. The simulation engine takes about 20 minutes per decision and most of the computing we have been spending.
- **It holds up on real prices** (section 4). It lends more than a fixed 50% lender everywhere. On US stocks it lends more than a fixed 70% lender, with the same tiny losses. On the NGX it lends a little less than a fixed 70% lender, with about a third of the margin calls.

## 2. The two methods in plain terms

**Corrected CRI engine (simulation).** It simulates thousands of possible futures for the stock and the loan: price moves, the borrower's behaviour, margin calls, forced sales. It then searches for the largest loan whose average loss over the loan's life stays below 0.1%, with no more than 5% of borrowers called in the first 5 trading days.

**Time-to-cash.** It asks one question: if the borrower stops answering at a margin call, how far could the shares fall before the lender has the cash, and what does selling cost?

1. **Days to sell.** The position is sold at the allowed share of a typical day's volume. Only what can be sold within 120 trading days counts towards the loan.
2. **Time at risk.** The 5-day top-up period plus the average wait while the shares are sold.
3. **Bad-case fall (1 in 100).** The stock's own historical shocks, scaled to the volatility expected over the time at risk: it starts at today's level and drifts back to the stock's long-run level. The fall can never exceed what the ±10% daily price limit allows.
4. **Selling cost.** The bid-ask spread plus the price impact of selling.
5. **Interest** that builds up until the cash arrives.

Then:

- **Margin-call level** = share of the position that can be sold × (1 − bad-case fall) × (1 − selling cost) ÷ (1 + interest).
- **Starting LTV** = margin-call level × (1 − the first month's 1-in-10 fall), less a month's interest. This keeps first-month margin calls to about one borrower in ten.

The loan term and rate enter through interest and through the chance of a margin call during the term, which is reported for every loan.

## 3. Side by side: every stock, two dates

30-day loans at 25% (NGX) or 10% (US), with a 5-day top-up period. Positions are ₦5m on the NGX and $250k in the US. No institutional ceiling is applied to either method.

| Market | Stock | Date | Corrected CRI engine | Time-to-cash | Days to sell | Bad-case fall (99%) | Volatility now / long-run (a year) |
|---|---|---|---|---|---|---|---|
| NGX | ACCESSCORP | 07-07 | 72% | 73% | under 1 | 12% | 35% / 42% |
| NGX | ACCESSCORP | 11-25 | 72% | 72% | under 1 | 12% | 39% / 42% |
| NGX | AIRTELAFRI | 07-07 | 62% | 44% | 63 | 39% | 57% / 64% |
| NGX | AIRTELAFRI | 11-25 | 77% | 71% | 11 | 14% | 26% / 58% |
| NGX | BUACEMENT | 07-07 | 65% | 63% | under 1 | 18% | 58% / 61% |
| NGX | BUACEMENT | 11-25 | 78% | 81% | under 1 | 8% | 16% / 45% |
| NGX | BUAFOODS | 07-07 | 70% | 75% | under 1 | 12% | 24% / 56% |
| NGX | BUAFOODS | 11-25 | 75% | 86% | under 1 | 5% | 7% / 32% |
| NGX | DANGCEM | 07-07 | 58% | 58% | under 1 | 20% | 79% / 54% |
| NGX | DANGCEM | 11-25 | 57% | 61% | under 1 | 20% | 77% / 50% |
| NGX | DANGSUGAR | 07-07 | 68% | 65% | under 1 | 16% | 52% / 56% |
| NGX | DANGSUGAR | 11-25 | 78% | 78% | under 1 | 9% | 24% / 47% |
| NGX | FIRSTHOLDCO | 07-07 | 56% | 54% | under 1 | 22% | 83% / 59% |
| NGX | FIRSTHOLDCO | 11-25 | 60% | 59% | under 1 | 19% | 68% / 82% |
| NGX | GTCO | 07-07 | 64% | 67% | under 1 | 16% | 48% / 35% |
| NGX | GTCO | 11-25 | 75% | 79% | under 1 | 9% | 22% / 32% |
| NGX | MTNN | 07-07 | 65% | 67% | under 1 | 15% | 48% / 41% |
| NGX | MTNN | 11-25 | 82% | 83% | under 1 | 7% | 16% / 36% |
| NGX | NESTLE | 07-07 | 75% | 75% | under 1 | 11% | 31% / 45% |
| NGX | NESTLE | 11-25 | 71% | 79% | under 1 | 10% | 20% / 40% |
| NGX | OANDO | 07-07 | 59% | 55% | under 1 | 22% | 73% / 64% |
| NGX | OANDO | 11-25 | 73% | 72% | under 1 | 12% | 39% / 40% |
| NGX | SEPLAT | 07-07 | not supported | not supported | – | – | insufficient_volume_evidence, stale_volu |
| NGX | SEPLAT | 11-25 | 85% | 81% | under 1 | 7% | 20% / 43% |
| NGX | UBA | 07-07 | 71% | 71% | under 1 | 13% | 38% / 42% |
| NGX | UBA | 11-25 | 75% | 75% | under 1 | 11% | 31% / 38% |
| NGX | ZENITHBANK | 07-07 | 66% | 69% | under 1 | 15% | 44% / 42% |
| NGX | ZENITHBANK | 11-25 | 76% | 77% | under 1 | 11% | 26% / 34% |
| US | AAPL | 07-07 | 71% | 74% | under 1 | 13% | 34% / 24% |
| US | AAPL | 11-25 | 78% | 81% | under 1 | 9% | 24% / 25% |
| US | HYG | 07-07 | 96% | 96% | under 1 | 1% | 3% / 3% |
| US | HYG | 11-25 | 96% | 96% | under 1 | 1% | 4% / 3% |
| US | IWM | 07-07 | 84% | 85% | under 1 | 6% | 17% / 19% |
| US | IWM | 11-25 | 78% | 79% | under 1 | 10% | 27% / 18% |
| US | JPM | 07-07 | 79% | 82% | under 1 | 8% | 22% / 22% |
| US | JPM | 11-25 | 76% | 78% | under 1 | 10% | 27% / 23% |
| US | MSFT | 07-07 | 66% | 72% | under 1 | 15% | 36% / 27% |
| US | MSFT | 11-25 | 72% | 76% | under 1 | 12% | 32% / 33% |
| US | NVDA | 07-07 | 73% | 75% | under 1 | 12% | 33% / 31% |
| US | NVDA | 11-25 | 38% | 42% | under 1 | 33% | 110% / 43% |
| US | QQQ | 07-07 | 76% | 79% | under 1 | 10% | 26% / 17% |
| US | QQQ | 11-25 | 65% | 71% | under 1 | 14% | 39% / 21% |
| US | SPY | 07-07 | 86% | 88% | under 1 | 5% | 13% / 12% |
| US | SPY | 11-25 | 74% | 80% | under 1 | 10% | 25% / 13% |
| US | TLT | 07-07 | 91% | 91% | under 1 | 4% | 10% / 9% |
| US | TLT | 11-25 | 90% | 90% | under 1 | 4% | 11% / 10% |
| US | TSLA | 07-07 | 60% | 62% | under 1 | 19% | 59% / 44% |
| US | TSLA | 11-25 | 53% | 58% | under 1 | 22% | 64% / 45% |
| US | XOM | 07-07 | 78% | 78% | under 1 | 10% | 28% / 25% |
| US | XOM | 11-25 | 76% | 77% | under 1 | 11% | 29% / 27% |

AIRTEL on 25 November: 77% (engine) and 71% (time-to-cash). Selling ₦5m takes about 11 trading days. Before the NGX price rule was taken into account (section 5, item 5), both methods gave a misleading 86–89%, because the stock's pinned price looked calm.

## 4. Backtest on real prices: what would have happened

At each past date, each method set an LTV and a margin-call level. The loan then followed the real prices that came next: a check every trading day, 30-day loans, and a borrower who never tops up after a margin call (the stress case). The shares were then sold at the allowed share of each day's real volume.

The fixed-LTV comparisons use two settings I chose for illustration: a 50% LTV with a margin call at 65%, and a 70% LTV with a margin call at 80%.

| Market (window) | Method | Average LTV | Loans margin-called | Loans with any loss | Loss as % of amount lent |
|---|---|---|---|---|---|
| NGX, ₦5m (Oct 2025 to Apr 2026, 266 loans) | Time-to-cash | 66% | 2.6% | 0 | 0% |
| | Fixed 50% / call 65% | 50% | 0.4% | 0 | 0% |
| | Fixed 70% / call 80% | 70% | 9.0% | 0 | 0% |
| NGX, ₦500m | Time-to-cash | 56% | 2.6% | 0 | 0% |
| US, $250k (Oct 2021 to Apr 2026, 1,263 loans) | Time-to-cash | 80% | 11.0% | 0.40% | 0.005% |
| | Fixed 50% / call 65% | 50% | 1.7% | 0 | 0% |
| | Fixed 70% / call 80% | 70% | 8.9% | 0.16% | 0.005% |
| US, $25m | Time-to-cash | 79% | 11.2% | 0.24% | 0.003% |

What this shows:

- **US.** Time-to-cash lent about 60% more than the fixed 50% lender and about 13% more than the fixed 70% lender. Its losses were as small as the fixed 70% lender's: the worst single loss was 1.9–2.5% of the collateral.
- **NGX.** Time-to-cash lent about a third more than the fixed 50% lender, and slightly less than the fixed 70% lender. It margin-called a quarter to a third as many borrowers as the fixed 70% lender, because it lends less on stocks that are volatile or slow to sell, and more on those that aren't.
- **Size.** On the NGX, ₦500m positions got lower LTVs than ₦5m (56% against 66% on average), because larger positions take longer to sell. A fixed lender gives both the same number.

The NGX window is only six months, because NGX volume data only exists from August 2025, and nothing in it lost money. It shows how much each method lends and how often it calls borrowers, but it can't yet prove how losses compare.

## 5. Problems found and fixed, across all stocks

| # | Problem | Stocks affected | Fix |
|---|---|---|---|
| 1 | Volatility was raised several times over: the higher of the current and long-run levels, an upward-only stale-price multiplier of up to 2.45×, and an extra uncertainty margin. | All | One best estimate: start at today's level and drift back to the long-run level. Checked against real price falls: the 1-in-100 forecast was beaten 0.9–1.5% of the time (the target is 1%), against 0–0.6% for the old method. |
| 2 | On a day a stock fell the full 10%, the rest of the simulated fall was pushed into the following days in full. That produced runs of full-10% falls lasting weeks. NGX history: the next day also fell the full 10% only 13% of the time, and no run ever lasted more than 3 days. | All NGX | A quarter of the excess is carried forward, which matches NGX history. |
| 3 | No shares could be sold on a full-10% day unless the stock had a recorded sale on such a day, but NGX volume only exists from August 2025. Where volume was recorded (31 such days), every one had trading, typically 1.6× a normal day. | NGX stocks without recent full-10% days, including AIRTEL | Such a stock uses the market's own record. |
| 4 | Days with no trades counted as days with no price movement, so an idle stock looked calm. | Thinly traded stocks | Days without trades are skipped. A price move spanning several skipped days is scaled to one day. |
| 5 | On the NGX, the published price only changes once enough shares trade: 100,000 units until 14 August 2026; from 17 August 2026, 10,000 for stocks at ₦1,000 or more. AIRTEL usually trades about 1,300 shares a day, so its NGX price sits still and looked "calm" (7% a year in November). | AIRTEL, NESTLE, BUAFOODS and other high-priced, thinly traded NGX stocks | Days where the price could not move are skipped. A rarely priced stock is measured on its last 500 days with real price information. |
| 6 | The stock's past rise was assumed to continue. | All | Removed. |
| 7 | All test loans were 1-year loans with a 1-day top-up period. | All | Tested at 30 to 365 days with a 5-day top-up period. |
| 8 | The simulation over-forecasts falls longer than about 3 weeks: a volatile spell feeds on itself. Over 21 trading days its NGX 1-in-100 forecast averaged a 49% fall, and no real fall came close. | Positions that take weeks to sell | Not fixed in the simulation engine. Time-to-cash does not have this problem, which is one more reason to use it. |
| 9 | SEPLAT on 7 July: not enough volume history. | SEPLAT | Both methods correctly decline. On 25 November there is enough data, and both give 81–85%. |

## 6. Where the two methods still differ

- **AIRTEL, 7 July: engine 62%, time-to-cash 44%.** Selling ₦5m takes about 63 trading days at a typical day's volume. Time-to-cash counts the typical (median) day. The engine simulates volume, including occasional large trades, so it sells faster. When a sale takes two months, relying on the typical day is the prudent choice.
- **BUAFOODS and NESTLE in November: time-to-cash 7–10 points higher.** Both stocks are calm now but volatile over the long run. The engine assumes the calm won't last over the loan. Time-to-cash's first-month room starts from today's level. For a 30-day loan that is reasonable. For long loans the chance of a margin call during the term, reported with every loan, shows the risk.

## 7. Settings that are business decisions (current defaults)

| Setting | Default |
|---|---|
| Confidence for the bad-case fall | 99% (1 in 100) |
| First-month margin calls allowed | about 1 borrower in 10 |
| Borrower's top-up period | 5 trading days |
| Longest sale counted | 120 trading days |
| Share of a day's volume the lender may sell | each market's existing limit |
| Institutional maximum LTV | not applied in this comparison; the product's existing ceiling still applies |

Each setting moves the LTV in a predictable way. For example, accepting 1 in 5 first-month margin calls instead of 1 in 10 raises the LTV.

## 8. Limits of this evidence

- The NGX backtest covers only six months with recorded volume. Losses there cannot yet tell the methods apart.
- The backtest assumes every margin-called borrower walks away, which overstates losses.
- These are single stocks only. Portfolios of several stocks need the time-to-cash calculation extended to combine positions. Until then, the engine can keep handling portfolios.
- Loans in one currency backed by shares in another remain unsupported.

## 9. Next steps

1. Make time-to-cash the LTV method in the product: the service, the console and the API. Each decision will show its five numbers.
2. Extend it to portfolios.
3. Deploy to staging, then move on to the other parts of the project.
