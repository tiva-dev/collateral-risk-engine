# Time-to-cash: CRI's LTV and margin-call method

*Adopted 6 December 2026 (engine rc2-v0.6.0). The comparison and backtest behind it are in
`docs/research/LTV_METHODOLOGY_COMPARISON_20261206.md`.*

## The question

If the borrower stops responding at a margin call, how far could the collateral fall before the
lender has the cash, and what does selling cost? The LTV is what remains.

## The calculation (`app/rc2/v3/ttc.py`)

For each holding:

1. **Days to sell.** The holding is sold at the allowed share of a typical (median) session's
   traded volume. Only what can be sold within 120 sessions backs the loan.
2. **Time at risk.** The action delay of a formal call (observation, call and cure) plus the
   average wait of a share in the sale.
3. **Bad-case value.** The holdings' own historical shocks, resampled on common historical dates
   so that they move together as they did. The shocks are scaled to the volatility expected
   over the time at risk: it starts at today's level and reverts to the long-run level. Each
   session is capped at the daily price limit, and a quarter of any excess is carried to the
   next session, which matches NGX history.
4. **Selling cost.** Spread and market impact at the participation rate.
5. **Interest** until the last sale settles.

Then:

- **Margin-call amount** = the 1-in-100 bad case (99% confidence) of the sum over holdings of
  value × sellable share × price move over its time at risk × (1 − cost), divided by
  (1 + interest), plus cash.
- **Starting amount** = margin-call amount × (1 − the first month's 1-in-10 portfolio fall),
  less a month's interest. This keeps first-month margin calls to about one borrower in ten.
- **Approved** = the lower of the starting amount and the institution's maximum.

The calculation is repeated on an independent resampling (another seed), and the decision is
the average of the two runs. The decision is **CONFIRMED** when they agree within 1 point of
LTV; sampling noise at 50,000 paths is about 0.3 points.

## Inputs (the RC2 central estimates, `app/rc2/v3/estimation.py`)

- **One volatility estimate.** It starts at the current (EWMA) level and reverts to the
  long-run level. There is no "larger of the two", no upward-only stale-price multiplier and
  no credible-bound uplift.
- **Sessions without price information are skipped.** These are sessions with no trades, and,
  on the NGX, sessions with an unchanged close on volume below the exchange's price-movement
  minimum. Returns across skipped sessions are scaled to one session. A rarely priced stock is
  measured on its last 500 informative sessions.
- **Stale-price correction.** A two-sided variance ratio, shrunk toward 1 by its sampling
  noise.
- **No historical drift** carried into the future.
- **Trading on full −10% days.** A stock with no reported trading on such a day of its own uses
  the market's record of trading on them.

## Where it is used

| Use | Behaviour |
|---|---|
| Origination (`compute.evaluate`) | The starting amount, margin-call amount and the five components are shown in the console panel "Why this LTV (time-to-cash)". |
| Monitoring (`lab.v3_monitor`) | The recoverable obligation after each action delay comes from the same calculation, so the stage logic (warning, escalation, formal call, urgent recovery) uses it. New draws are restricted above the starting amount recomputed in each pass. |
| Transactions (`compute.assess_transaction`) | A risk-increasing transaction is authorised when the resulting obligation is within the starting amount of the resulting collateral, the independent resampling confirms it, and the resulting state is performing (stage 0). |

## Monitoring (6 Dec)

- **Real-time checks.** A loan's LTV is compared with its levels on every price update; the
  comparison takes about 0.1 microseconds. The levels are recomputed in every monitoring pass
  (0.1 to 0.4 seconds per loan). Real time in practice needs an intraday price feed; the
  ingestion path exists, but no live provider is connected yet.
- **Advance notice.** "Margin call possible within 5 trading days" is a notice, not a call. It
  is active when a bad week (the 1-in-100 fall over 5 sessions, the method's own confidence) would take the
  obligation, with its interest, past the formal-call level. It is sent once (event
  `loan.margin_call_warning`) and cleared when the risk passes.
- **Stress test add-on.** The full simulation from the loan's current state is paid in credits
  (`app/product/credits.py`):

  > credits = ceil((1 + 0.5 × (holdings − 1)) × ceil(remaining sessions / 63))

  The policy's `stress_test` setting schedules it: `loans_in_trouble` runs it daily at
  warning stage or above, and `rotation_sessions` runs it every N sessions (1 = daily). It can
  also be requested at any time. Runs that cannot be paid for are skipped, with the event
  `credits.insufficient`, and failed runs are refunded. Administrators add credits as a grant,
  as a recorded purchase with its payment reference, or as an adjustment. No payment is
  processed by CRI.
- **When the stress test is lower.** If the simulation's recoverable obligation at the
  formal-call delay is more than 5% below time-to-cash's call amount:
  - new money (draws, limit increases) is held to the lower figure;
  - the institution is warned with the reason (`loan.stress_test_disagreement`);
  - existing borrowers are not called on the disagreement alone;
  - three consecutive disagreements on a loan recommend a human model review.
- **Nightly method check.** Across the institution's monitoring records, the check counts how
  often the collateral actually fell further over its time at risk than the 99% bad case;
  about 1% is expected. A statistically clear excess raises `model.review_recommended`.
  Records under simulated sandbox prices are excluded, and nothing changes the method
  automatically.

## Policy settings

| Setting | Default |
|---|---|
| `decision_method` | `time_to_cash` (`simulation` keeps the earlier lifecycle search as a research reference) |
| `time_to_cash.confidence` | 0.99 (allowed 0.9 to 0.999) |
| `time_to_cash.first_month_call_share` | 0.10 (allowed 0.01 to 0.5) |
| `stress_test.loans_in_trouble` | off (true runs the paid stress test daily at warning stage or above) |
| `stress_test.rotation_sessions` | off (1 to 63: every N sessions) |

The borrower's cure period is the contract's `margin_call_grace_sessions`.

## Limits

- Loans in one currency backed by shares in another remain unsupported.
- The NGX backtest covers only the period with recorded volume, from August 2025.
- The simulation engine remains available as a cross-check. It over-forecasts falls longer than
  about three weeks, which is one reason it no longer sets the LTV.
