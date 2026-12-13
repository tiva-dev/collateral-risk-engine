# Recovery-optimized sequencing: comparison protocol

*Pre-registered 8 December 2026, before any comparison result was produced. Research only: no
production change. A switch needs the founder's approval; no agent or pipeline can make it.*

## 1. The question

Does a recovery planner that chooses **what to sell, how much and how fast** by stochastic
optimisation recover loans better than the planner in production today?

- **Incumbent (production since 6 Dec 2026, `app/rc2/v3/ttc_recovery.py`).** Restoration: four
  fixed sale patterns are sized (pro rata, each holding alone, fastest-to-sell first, riskiest
  first); the one that brings the obligation back to the restoration level (where the 5-day
  margin-call notice clears, evaluated on the remaining holdings) with the least collateral sold
  is kept. Proceeds are the central path less one session's 1-in-20 price move. Full recovery:
  fastest-to-sell first until the central proceeds repay the obligation.
- **Challenger (`app/rc2/v3/recovery_opt.py`).** Sample-average stochastic optimisation on joint
  simulated paths of all holdings (the same return model the incumbent uses: each holding's own
  historical shocks, its volatility path, shocks drawn on common dates so holdings move
  together, price limits). Decision: the quantity of each holding and its selling pace (the
  participation cap or a slower pace that lowers market impact). Each candidate sale is
  simulated session by session: fills at each session's price, spread, fees and impact at the
  chosen pace, interest until the last sale settles, and then the remaining holdings over the
  following 5 sessions. Proposals come from the incumbent's four patterns, random mixes and a
  local search between holdings.
  - *Restoration:* the sale must leave the loan clear of a new formal margin call through the 5
    sessions after the last sale settles, on at least as large a share of the paths as the
    incumbent's own order achieves on the same paths (equal safety; never below 95%). Among
    the sales that do, the one that gives up the least value is chosen: market value sold
    plus expected selling costs.
  - *Full recovery:* the highest probability that the proceeds repay the obligation; among
    sales within 0.5 percentage points of that, the one that gives up the least value.

The founder's factor list maps to the challenger as follows: recovery probability (the
constraint and the full-recovery objective), liquidity (fills capped at the allowed share of
volume), market impact and slippage (cost at the chosen pace), volatility and
concentration/correlation (joint paths, the remaining holdings' own call level), time to
recovery (interest and the 5 sessions at risk after settlement). FX risk does not apply:
cross-currency lending is unsupported, so proceeds are always in the loan's currency;
settlement delay is modelled.

ML (forecasting liquidity, slippage and recovery) and RL are not part of this comparison. ML is
the next phase only if the optimisation itself proves worth having; RL needs recorded recovery
outcomes, which do not exist yet.

## 2. Data boundary

Examined research datasets only (NGX, US, crypto), dated on or before 25 November 2026
(`app/platform/governance/data_lock.py`). Nothing from the RC1 locked period (27 November 2026
onwards) is read. No tuning of either planner on evaluation results.

## 3. Test design

Collateral: two- to four-holding baskets within one market, drawn with a fixed seed from the
examined instruments that have reported volume, in sizes where liquidity binds and where it
does not. Dates: every 20th session in the examined history (every 40th day for crypto, which
trades every day, to fit the runners' time limit; set before any run).

**A. Historical replay (primary).** The product's own decision (`ttc_decision`) and monitoring
(`v3_monitor`) run observation by observation on real daily history, as in
`research/methodology_lab/replay.py`, with the borrower never topping up. When a sale is
ordered, the planner under test sizes it; the order executes on the following real sessions at
the allowed share of each session's real volume, at the close less the spread and the impact at
the planner's pace, and monitoring continues on the remaining holdings. Identical loans, dates
and monitoring for both planners; only the planner differs. At maturity the borrower defaults
(stress) and the remainder is sold.

**B. Simulated markets the planners did not see.** For each basket and date, the loan is put in
a margin call (obligation 2% and 8% beyond the call level: restoration) and in a default
(obligation above what restoration can cover: full recovery). Both orders are executed on
20,000 fresh paths drawn with block sampling (runs of consecutive historical shocks, which
keeps crash clustering; both planners plan on independently drawn shocks) and, as a stress, at
half the normal volume.

## 4. Metrics (per loan or episode; paired)

1. **Loss:** the share of loans that lose money, and the mean loss as a share of the loan.
2. **Failed restoration:** a new formal margin call within 5 sessions after the sale settles.
3. **Full repayment** (full recovery): the probability the proceeds repay the obligation.
4. **Collateral sold:** market value sold, as a share of the collateral.
5. **Selling cost:** spread, fees and impact, as a share of the proceeds.
6. **Time to cash:** sessions until the last sale settles.

Uncertainty: paired differences with 95% bootstrap intervals over loans (resampling baskets).

## 5. Decision rule

The challenger is recommended for adoption only if all three hold on the primary test (A),
and B does not contradict them:

1. **No worse on losses:** the upper 95% bound of the difference in loss frequency and in mean
   loss is at most +0.1 percentage points.
2. **Clearly better on at least one** of failed restoration, full repayment, collateral sold,
   selling cost or time to cash: at least 5% relative improvement with a 95% interval that
   excludes zero.
3. **Not materially worse on any other metric:** no more than 5% relative deterioration.

Plus: it plans within the product's time budget (under 30 seconds per order at production path
counts) and produces an explainable order (each holding's quantity and pace with the reason).

If the rule is not met, the incumbent stays and the result is reported as it is. If it is met,
the recommendation goes to the founder; adoption needs the founder's approval.

---

## Addendum A: version 2 (pre-registered 8 December 2026, before any version 2 result)

Version 1 did not meet the rule (`RECOVERY_SEQUENCING_RESULT_20261208.md`): it failed more
restorations on crypto, by selling a little less and more slowly, chosen against the same simulated
paths that judged it safe. Version 2 (`app/rc2/v3/recovery_lp.py`, research only, never wired into
the product without the founder's approval) changes the method, not its settings:

- **Linear programming on scenarios.** Each holding's sales per session are decision variables
  (within the allowed share of volume, at full pace); proceeds on every simulated path are linear in
  them. Safety is a limit on the **expected shortfall in the worst 1% of paths** (Rockafellar-Uryasev
  form) at two checkpoints, when the last sale settles and 5 sessions later: the obligation against
  the remaining holdings' own recoverable value (each holding at its own bad-case haircut, so no
  diversification is assumed). The objective is the least value given up (market value sold plus
  selling cost). Solved exactly by HiGHS.
- **Verification on paths it was not chosen on.** The order is checked on a separate, larger set of
  paths (seed and size independent of the search) and must restore the loan at least as often as the
  incumbent's order does on those same paths; if not, it is scaled up along its own direction until
  it does (as the incumbent verifies at full resampling).
- **Calibrated tails** where the product uses them (crypto: volatility feedback and the simulated
  0.3% level for a 1-in-100).
- **Full pace always.** No slower selling in recovery.
- **Full recovery:** the least expected shortfall in the worst 1% of paths, then the least value
  given up among orders within 0.5% of the obligation of that minimum.

**Primary test (independent of every result so far): simulated markets.** The baskets and dates of
test B; each order executed on 20,000 fresh paths under three market models the planners did not
plan on: block-sampled historical shocks; volatility feedback; and a **joint crash** model in which
all holdings take their shocks together (no diversification during the sale). Each at normal and
half volume.

**Secondary test (not independent): the historical replay of test A.** Version 2 was designed after
seeing where version 1 failed on this history, so a pass here is not evidence on its own; a failure
here is disqualifying.

**Decision rule for version 2.** Recommended for the founder's decision only if:

1. **No worse on safety, under every market model and in every market:** the upper 95% bound of
   the difference in failed restorations and in expected shortfall (share of the obligation) is at
   most +0.1 percentage points.
2. **Clearly better on at least one** of failed restorations, full repayment, collateral sold,
   selling cost or time to cash, pooled over markets: at least 5% relative, 95% interval excluding
   zero, under the block and the joint-crash models.
3. **Not materially worse on any metric** (more than 5% relative) under any market model.
4. **Secondary test:** rules 1 (losses, failed restoration) and 3 hold on the historical replay.

Otherwise the incumbent stays and the result is reported as it is.

### Amendment A.1 (8 December 2026, after synthetic development runs, before any evaluation run)

On synthetic data only (`app/tests` datasets, never the evaluation history), the CVaR limit at the
incumbent's failure rate oversold by up to 25% (CVaR is a conservative stand-in for a chance limit),
and the full-recovery programme oversold by aiming at a higher repayment chance than the incumbent's.
So, before any evaluation run:

- the programme sets the **mix** of the sale; its **size** is the smallest along that mix that
  matches the incumbent's restoration rate on the search paths, then verified (and stepped up if
  needed) on the independent verification paths;
- full recovery is held to **equal safety**: at least the incumbent's chance of repaying in full and
  no more expected shortfall, on the search paths and then on the verification paths;
- when the programme cannot match the incumbent's safety, **the incumbent's order stands**
  (version 2 is never less safe by construction on its own verification paths).

The tests, metrics and decision rule of addendum A are unchanged.
