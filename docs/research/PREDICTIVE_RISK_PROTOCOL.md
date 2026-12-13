# Predictive risk intelligence, phase 1: protocol

*Pre-registered 8 December 2026, before any result. Research only: nothing here changes a lending
decision. A model that passes goes to prospective shadow (as `intelligence.us_ridge_ns`), and use
in the product needs the founder's approval.*

## 1. The question

Can learned models anticipate collateral trouble better than what CRI assumes today? CRI's current
models are statistical: volatility reverts from today's level towards its long-run level, volume is
its recent median, and holdings move together as they did on common past dates. They do not try to
anticipate a change in any of these. Phase 1 asks whether a model that does beats them, per
instrument and per market, out of time.

## 2. Targets (decided at session t, using nothing after t)

| Target | Event | Horizon |
|---|---|---|
| **Liquidity deterioration** | median daily volume over the next 10 sessions below half the trailing 60-session median | 10 sessions |
| **Extreme price move** | a 10-session fall worse than 2.33 x the instrument's EWMA volatility x sqrt(10) (a 1-in-100 fall if today's volatility held) | 10 sessions |
| **Volatility regime change** | realised volatility over the next 21 sessions above 1.5 x the trailing 66-session realised volatility | 21 sessions |
| **Correlation breakdown** (market level) | the average pairwise correlation of the market's instruments over the next 21 sessions above the trailing 126-session average by more than 0.20 | 21 sessions |

Emerging collateral distress (a loan-level score) is phase 2: it is built from these four if they
pass.

## 3. Models compared

- **Baseline (what CRI assumes today):** the event's trailing frequency for the instrument's market
  over the preceding 3 years (no anticipation beyond today's volatility, which the targets are
  already scaled by).
- **Simple model:** logistic regression on three standard signals (short/long volatility ratio,
  5/60-session volume ratio, 66-session drawdown).
- **Challenger:** gradient-boosted trees (scikit-learn `HistGradientBoostingClassifier`, fixed
  settings: 200 iterations, learning rate 0.05, depth 3, min 50 samples per leaf) on the CRI
  benchmark features (`app/intelligence/benchmark.row_features`) plus volume ratios, zero-volume
  share, market-wide volatility and volume ratios, and cross-sectional dispersion. Non-linear by
  construction.
- **Cross-market transfer (for NGX):** the challenger trained on US and crypto only, applied to NGX
  without NGX training data, against the challenger trained on NGX alone.

Settings are fixed here and not tuned on test years.

## 4. Data and testing

Examined datasets (NGX, US, crypto), dated on or before 25 November 2026; nothing from the RC1
locked period. NGX volume is used only from 1 August 2025 (as reported), so NGX liquidity targets
are short. **Walk-forward by calendar year:** for each test year Y (2022 to 2026), models are trained
on all sessions before Y with a 21-session purge and tested on Y. One decision every 5 sessions per
instrument.

## 5. Metrics

Log loss and Brier score (primary: log loss), area under the ROC curve, calibration (expected
calibration error over 10 bins), event counts. Uncertainty: paired differences in log loss with 95%
intervals from a moving-block bootstrap over calendar months.

## 6. Decision rule (per target and market)

The challenger passes when, pooled over test years:

1. its log loss is lower than the **baseline's** and the **simple model's**, with 95% intervals
   excluding zero;
2. its AUC is at least 0.60;
3. its calibration error is at most 0.02 (or at most the baseline's, if that is higher);
4. there are at least 50 events in the test years.

A target that passes goes to prospective shadow (60 sessions, frozen), then to the founder. A target
that fails is reported as it is. For NGX transfer: reported, with the same rule, against the
NGX-only challenger.
