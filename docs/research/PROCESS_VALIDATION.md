# Scenario-process validation: pre-declared protocol (review #71 §3)

Recorded on 29 November 2026, **before** any results are seen. The protocol may be amended only by a dated change made before a run, never after it.

## Question

Does the RC2 v0.3 scenario process reproduce realised price and volume behaviour? Each element of the process is tested separately, with common randomness:

- standardised, uncentred residual resampling;
- variance-ratio scaling of the volatility level;
- explicit limit carry;
- EWMA with reversion;
- the price-limit volume rule.

The aim is to establish what drives very low capacity for instruments such as DANGCEM:

- recovery mathematics;
- extreme path generation;
- data;
- or risk appetite.

## Data and design

- **Instruments.**
  - NGX: DANGCEM, GTCO, MTNN, ZENITHBANK, UBA, ACCESSCORP.
  - US: TSLA, AAPL, SPY, QQQ.
- **Decision dates.** Every 21 sessions in each instrument's admissible era (eligibility contract `rc2-eligibility-1.0`; dates failing it are excluded and counted), with at least 63 realised sessions after the date, and on or before 25 Nov 2026 (no locked data).
  - The NGX admissible era starts in autumn 2025, because volume is reported only from 1 Aug 2025.
  - US decision dates are taken every 63 sessions from 2019.
- **Estimation.** At each date, the process is estimated exactly as an admissible assessment would estimate it (`engine.build`, data on or before the date).
- **Simulation.** 500 paths over 63 sessions for each of the nine variants in `app/rc2/v3/diagnostics.py::VARIANTS`, with the same generator seed per date across variants.
- **Statistics.**
  - cumulative return;
  - maximum drawdown;
  - realised volatility;
  - longest run of consecutive limit-down closes;
  - share of limit-down closes;
  - mean log volume;
  - |return| vs log-volume correlation.

  Each is summarised as a PIT of the realised value within the simulated distribution.
- **Caveat.** Windows overlap, so outcomes are dependent. The data has been examined before (category A). The results are descriptive calibration evidence, not formal validation.

## Pre-declared decision rule

1. **Lower-tail calibration.** For maximum drawdown and cumulative return, the share of realised values below the simulated 5% quantile should be no more than 5% + 2·SE, where SE = √(0.05·0.95/n). Values well below 5% (process too extreme) are reported as conservatism. They are a reason to investigate, not by themselves a reason to change.
2. **The default process changes only if both of these hold:**
   - the base process fails rule 1 (under-predicts tails), or it is materially over-dispersed: the KS distance of the realised-volatility PIT is > 0.3 with mean PIT < 0.25 on at least 8 dates;
   - an alternative variant passes rule 1 on the same dates and has a smaller KS distance for realised volatility and drawdown.
3. **Not a criterion:** the resulting DANGCEM (or any instrument's) LTV.
4. **When no variant is adequate for an instrument:** if every variant fails rule 1, or shows extreme over-dispersion in the sense of rule 2, the instrument's assessment is marked unsupported pending evidence. A higher LTV is never substituted.
5. **The selected process applies to every instrument.** Instrument-specific process choices are not allowed (ADR-009: market-agnostic mathematics).
