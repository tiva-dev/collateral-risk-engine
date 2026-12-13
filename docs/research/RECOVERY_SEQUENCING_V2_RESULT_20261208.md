# Recovery sequencing, version 2: result (8 December 2026)

*Protocol: `RECOVERY_SEQUENCING_PROTOCOL.md`, addendum A and amendment A.1, fixed before this run.
Run 48063016774 (commit 223b1f6), examined data before the RC1 locked period. Paired summary:
`recovery_sequencing_v2_summary_20261208.json`.*

## Verdict: the rule is not met. The incumbent stays.

| Rule | Result |
|---|---|
| 1. No worse on safety, every model, every market (upper bound at most +0.1 pp) | **Fails.** At half volume, NGX failed restorations +0.55 pp (upper +1.5 pp) and shortfall +0.52 pp of the obligation (upper +1.1 pp); crypto failed restorations +0.15 pp (upper +0.47 pp) |
| 2. Clearly better (5% relative, interval excluding zero) pooled, under block and crash | **Fails.** The improvements are real but small: failed restorations −1.6% and −1.3% relative, full repayment +0.8% and +1.0% relative |
| 3. Not materially worse on any metric under any model | **Fails.** Time to cash in full recovery +22% (block, crash) and +29% (half volume) |
| 4. Secondary, historical replay | **Fails.** Crypto failed restorations 2.7% against 1.8% (+0.9 pp, upper +2.7 pp) |

## What version 2 does better and worse than version 1

At normal volume it is slightly **safer** than the incumbent in every market and model: fewer failed
restorations (US −0.02 pp, NGX −0.2 pp, crypto −0.1 pp) and a higher chance of repaying in full
(+0.3 to +1.3 pp). Independent verification and full pace fixed version 1's failure mode, which was
selling too little, too slowly.

Two things cost it the rule:

1. **Full recovery takes longer** (4.4 to 5.4 sessions pooled; NGX 14.6 to 22.0). Its objective is
   the least value given up, so it leans on the holdings that are cheapest to sell, and those are
   often the less liquid ones, which take longer to clear.
2. **At half volume it loses its edge** in NGX and crypto. The mix is chosen on paths at normal
   volume; when liquidity halves, the less liquid holdings it leaned on become the bottleneck.

## What would fix it (version 3, if pursued)

Put time to cash into the objective (or bound it at the incumbent's), and plan on scenarios that
include reduced volume. This would need a new pre-registration and fresh test data. On these
results, the expected gain is small: about 0.1 pp fewer failed restorations and +0.5 to 1 pp
full repayment. I don't recommend spending more on recovery sequencing now. The incumbent is close
to the frontier on these objectives.
