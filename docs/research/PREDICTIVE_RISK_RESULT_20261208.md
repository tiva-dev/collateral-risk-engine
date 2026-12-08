# Predictive risk intelligence, phase 1: result (8 December 2026)

*Protocol: `PREDICTIVE_RISK_PROTOCOL.md`, fixed before this run. Run 48066467787 (commit
fc9d725), examined data on or before 25 November 2026. Full results:
`predictive_risk_summary_20261208.json`.*

## Verdict: no target passes. Nothing changes in the product.

Pooled over the test years. Log loss is lower-is-better; the challenger is gradient-boosted trees.

| Market | Target | Events | Log loss: today's assumption / simple / challenger | Challenger AUC | Rule |
|---|---|---|---|---|---|
| US | Extreme move | 25 | 0.066 / 0.067 / 0.090 | 0.45 | fails (worse; too few events) |
| US | Volatility regime change | 154 | 0.272 / 0.274 / 0.299 | 0.55 | fails (worse) |
| NGX | Extreme move | 96 | 0.127 / 0.124 / 0.129 | 0.73 | fails (no better, miscalibrated) |
| NGX | Volatility regime change | 626 | 0.482 / 0.472 / 0.478 | 0.71 | fails (no better) |
| Crypto | Extreme move | 90 | 0.111 / 0.112 / 0.130 | 0.54 | fails (worse) |
| Crypto | Liquidity deterioration | 243 | 0.241 / **0.155** / 0.175 | 0.84 | fails (beats today's assumption, not the simple model) |
| Crypto | Volatility regime change | 452 | 0.358 / 0.350 / 0.407 | 0.64 | fails (worse, miscalibrated) |
| NGX from US | Extreme move, regime change | | | | fails: US-trained models are worse on NGX than NGX's own history |

**Not evaluable:**
- Liquidity deterioration in US and NGX: too few events, and NGX volume exists only from August 2025.
- Correlation breakdown in every market: too few common sessions (42 to 289) to train on.

## What this means

1. **The binding constraint is data breadth, not method.** The research universe is 11 US
   instruments, 15 NGX and 12 crypto. US history is short enough that the first test
   year with enough training data is 2023. Tree models need hundreds of instruments and several crises to learn regime
   changes; on this sample they overfit and lose to simple baselines. In the synthetic check, where
   the signal was planted, the same code detected it easily (AUC 0.93).
2. **CRI's current assumptions are hard to beat here.** Today's volatility already carries most of
   the information about the next month (the targets are scaled by it). That supports the existing
   models.
3. **One lead, not a result:** for crypto liquidity, the three-signal model was much better than
   today's assumption (log loss 0.155 against 0.241, AUC 0.85). The pre-registered rule tested the
   challenger, so this is not a pass. It would need its own pre-registered test on fresh data.

## Recommendation

Widen the research universe before any further learned-risk work: the full US large-cap and ETF
history from the existing market-data provider (no new accounts), and all NGX equities with
reported volume. Then re-run this protocol unchanged, plus a pre-registered test of the
crypto-liquidity lead. Until then, predictive risk stays research only, and the product's what-if
scenarios use measured betas and historical replays rather than learned forecasts.
