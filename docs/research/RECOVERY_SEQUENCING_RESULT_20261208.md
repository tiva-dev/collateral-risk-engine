# Recovery-optimized sequencing: result (8 December 2026)

*Protocol: `RECOVERY_SEQUENCING_PROTOCOL.md` (pre-registered before this run). Run 48039884043
(Candidate Lifecycle Validation, parts layers-US/NGX/CRYPTO, tasks seqreplay and seqsim),
examined data before the RC1 locked period. Summary: `research/methodology_lab/seqsummary.py`.*

## Verdict

**The pre-registered rule is not met. The incumbent stays.** Across all three markets the
challenger was no worse on losses and clearly cheaper to sell with, but it failed more
restorations on crypto, which the rule does not allow.

| Rule (test A, real history) | Pooled | US | NGX | Crypto |
|---|---|---|---|---|
| 1. No worse on losses | met | met | met | met |
| 2. Clearly better on at least one | selling cost (-9.3%) | selling cost (-10.0%) | none | selling cost (-16.4%) |
| 3. Not materially worse on any | **failed restoration +167%** | met | met | **failed restoration +100%** |
| **Rule met** | **no** | yes | no | **no** |

## Test A: multi-holding loans replayed on real history (primary)

2,725 loan pairs (US 1,512; NGX 199; crypto 1,068), 435 with at least one sale. The product's own
decision and monitoring; the borrower never tops up; only the planner differs.

| Metric | Incumbent | Challenger | Difference (95% interval) |
|---|---|---|---|
| Loans that lost money | 1 (crypto) | 0 | -0.04 pp (-0.07, 0.00) |
| Loss if the borrower defaults at maturity, mean | 0.0034% | 0.0030% | -0.0003 pp |
| Failed restoration (a new call within 5 sessions after the sale settles), loans with sales | 0.69% (3 of 435) | 1.84% (8 of 435) | +1.15 pp (0.00, +1.74) |
| Collateral sold, share of the collateral | 9.63% | 9.29% | -3.5% relative (CI excludes 0) |
| Selling cost, share of proceeds | 1.23% | 1.12% | -9.3% relative (CI excludes 0) |
| Sessions to cash | 3.14 | 3.09 | -1.4% (CI includes 0) |

Crypto: the incumbent failed 4 restorations of 223, the challenger 8 (6 loans differ). US: no
failed restorations either way. NGX: only 13 loans had a sale (volume is reported from August 2025
only, so earlier dates are unsupported); nothing distinguishes the planners there.

## Test B: simulated markets the planners did not see

3,822 cases (1,439 margin calls, 2,383 defaults) executed on 20,000 fresh block-sampled paths.

- **Restoration, normal volume:** fewer failures pooled (7.0% to 3.5%), less collateral sold (-3.0%),
  lower selling cost (-8.5%), faster to cash (-7.0%). But at **half volume on NGX** failures rose
  (2.0% to 5.8%), and on **US** they rose slightly at both volumes (+2% to +4% relative).
- **Full recovery:** a higher chance of repaying in full pooled (69.5% to 71.9%), lower selling cost,
  but more collateral sold (+1.0%) and slower to cash (+11.5%, +16% at half volume); the expected
  shortfall rose on US (+10%).

## What it means

- The challenger's one consistent gain is **selling cost**, about 9-17% lower. It comes mainly from
  selling some holdings at a slower pace (less market impact).
- The slower pace is also the likely cause of its **weakness**: the loan stays exposed for longer,
  which shows up as more failed restorations on crypto (fast-moving prices) and on thin NGX volume,
  and as slower full recoveries.
- Losses were essentially nil for both planners on real history (one crypto loss for the incumbent,
  none for the challenger), so the comparison cannot separate them on losses.

## Recommendation

Keep the incumbent. Do not adopt the challenger, and do not tune it on these results: the examined
history has now been used for this comparison, and the RC1 locked period is reserved, so a revised
challenger evaluated on the same history would be fitted to it.

The honest next step, if the founder wants to pursue it: run the challenger **in shadow** on live
monitoring (computed beside the incumbent's order, never shown as the order and never executed),
and compare the two on outcomes as they happen. A version that keeps the full pace whenever the
loan is still in a margin call (the likely fix) would be pre-registered before the shadow starts.
ML (forecasting liquidity and slippage) is not justified until the optimisation shows a gain that
holds on safety.
