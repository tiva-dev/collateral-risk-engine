# Recoverable-value representation (engine rc2-v0.5.3, in progress)

## Diagnosis (campaign 46668720586, engine rc2-v0.5.0)

The qualification measures the recoverable value used in decisions against a direct nested
simulation at the exact state (`engine.recovery_validation`, F2.1/F2.2). 35 of 108 cases fail
(NGX 23 of 64, US 12 of 44). The failures have two causes:

1. **The summary state cannot represent multi-instrument portfolios.** The recovery surface
   is indexed by value-weighted summaries of volatility, volume state, carry, suspension and the
   largest remaining share. Under stress the instruments' own states disperse around these summaries,
   and the surface misstates recovery. Examples: the `mixed` NGX portfolio was overestimated by
   up to 30 pp, and one state showed a recoverable share of 1.06. The error also affects states the
   domain test calls in-domain (17.6 pp).
2. **The monotone bracket is not a valid bound.** Beyond the grid, the clamped edge value was
   taken as a bound and decisions it "decided" were not computed. The edge value carries the
   surface's own approximation error. AIRTELAFRI's direct values fell below it in 32 of 32
   beyond-grid states, with errors up to 14 pp.

Per-state direct computation is not a feasible remedy for portfolios. On a synthetic 3-stock
portfolio, a summary-fidelity test (dispersion of the instruments' states around their
summaries) flags 50,000–94,000 of 125,000 lifecycle states per evaluation. 4,000 direct states
cost 400–500 s per evaluation, and a decision needs dozens of evaluations. For single-instrument
positions none of these states arise and the remedy is cheap.

## Design

Represent each instrument separately; aggregate with a dependence model; compute directly
only what the representation still cannot cover.

* **Per-instrument recovery distributions.** For each instrument `i` (holding `qty_i` alone),
  build a surface over its own state (volatility multiplier, standardised volume state,
  remaining share, carry, suspended or not). Each surface stores the distribution of the
  instrument's recovery proceeds per unit of current value, as quantiles at fixed probability
  levels, rather than one expected shortfall. Proceeds of different instruments are additive.
  Each instrument is sold in its own market, with its own impact, limits and suspensions, so
  the expected proceeds of the portfolio are exactly the sum.
* **Aggregation.** The portfolio's alpha expected shortfall is computed from a Gaussian copula
  over the instruments' proceeds. Its correlation is calibrated on a joint inner simulation of
  the portfolio at build time (rank correlation of the instruments' proceeds). The copula draws
  are fixed per model (common random numbers), so the estimator is smooth in the amount.
* **Direct computation** is kept for an instrument's state beyond its grid, as a single
  instrument, which is cheap. No bracket shortcut is used.
* **Validation** is unchanged in principle. The decision estimator is compared with the direct
  nested simulation at the exact portfolio state. Reference noise is reported separately.

The thresholds used (`SUMMARY_DISPERSION`, fallback precision) are computational settings, not
financial policy.

## Status (engine rc2-v0.5.3)

* Implemented: `app/rc2/v3/portfolio_recovery.py`. The lifecycle (`shares`) and
  `engine.recovery_validation` use it for two or more instruments. Single instruments keep the
  summary surface; states it cannot represent are computed directly, with no bracket shortcut.
  Independent verification rebuilds the representation too (`resample(fresh_surfaces=True)`).
* Copula aggregation uses importance sampling (256 draws tilted toward the joint lower tail,
  exact likelihood-ratio weights).
* Synthetic 3-instrument check (`recovery_validation`, k=48, m_direct=2000) for the call and
  urgent delays:

  | Estimator | Max over | Max under | Mean abs | Misclassification (noise) |
  |---|---|---|---|---|
  | Summary surface | 9.8 pp | 2.4 pp | 2.1 pp | 15.6% (6.2%) |
  | Per-instrument, 2,048 plain draws | 3.4 pp | 0.4 pp | 0.8 pp | 6.4% (6.2%) |
  | Per-instrument, 256 tilted draws | 1.3 pp | 2.2 pp | 0.5 pp | 5.0% (6.2%) |

* Cost: one lifecycle evaluation of a 3-instrument model at 500 paths takes 9–12 s (of which
  the aggregation is about 7.6 s), against about 2.7 s for the lifecycle alone.
* Tests: `app/tests/test_portfolio_recovery.py`.
* Next: qualification (`src1q`) on the real data, where single-instrument in-domain accuracy
  (DANGCEM, MSFT, SEPLAT, AIRTELAFRI) is measured again.

## v0.5.3 qualification on the real data (partial, 55 of 108 cases) and v0.5.5 changes

48 of 55 cases passed, with no F2.2, F5.1 or F5.2 failure. Every multi-instrument portfolio
that finished passed. The failures were single instruments on F2.1 only:

* **MSFT and NVDA.** Overestimates of 5.3–6.1 pp against one direct reference, whose own
  noise (two independent references) reached 8.3 pp. The criterion was measuring the
  reference. From v0.5.5, F2.1 is measured against the mean of the two independent references
  (twice the inner paths). The thresholds are unchanged, and the noise of each reference and
  of their mean is reported (`direct_noise`, `reference_noise`).
* **DANGCEM.** Underestimates of up to 22.1 pp at locked limit-up states, where 2.0–2.9 log
  units of carry are still outstanding. The surface is tabulated there only on the coarse
  extension of the carry grid (steps of one log unit). From v0.5.5, a single-instrument state
  with carry outside the base carry grid is computed directly, in the lifecycle and in the
  validation alike.
* **mixed 2bn (2026-07-07).** UNSUPPORTED_DATA: SEPLAT has insufficient and stale volume
  evidence at that date. This is a data outcome, not a numerical one.

## v0.5.5 qualification (partial) and v0.5.6 change

`/home/claude/work/v055_tally.txt` lists the partial v0.5.5 results. 38 of the first 41 cases
passed. Two numerical failures remained, both F2.1 maximum overestimate, both at the
volatility cap (5× normal):

* **DANGCEM 100m.** The failing states were the directly computed ones. At 1,000 inner paths the
  expected-shortfall estimate deviated by up to 13 pp from the 8,000-path reference.
* **MSFT 25m.** A surface grid point at the cap with a very high volume state: 5.3 pp,
  against reference noise of up to 4.2 pp.

**v0.5.6 adds adaptive precision.** Inner paths scale with the square of the volatility
multiplier (`recovery.precision_multiplier`: ×1, ×2, ×4). This applies to surface grid points,
to the lifecycle's direct estimates and to the validation's emulation of them. The surface
version is `surfaces-5`.

## v0.5.6 qualification (95 of 108 cases; 13 cases lost to the job time limit) and v0.5.7

75 of the 95 cases that ran passed. 6 failed as data outcomes (UNSUPPORTED_DATA: SEPLAT and
the mixed portfolio at dates with insufficient volume evidence). 14 failed numerically:

* **diversified (US, 4 cases).** The per-instrument representation overstated recovery under
  stress, by +2 pp on average, and misclassification was 19% against 7% noise.
* **AIRTELAFRI, SEPLAT, DANGCEM.** F2.1 errors of 5.0–7.6 pp. Two independent 4,000-path
  references of the same state differed by up to 13 pp, so the reference could not resolve a
  5 pp criterion.

v0.5.7 changes:

1. **Stress-dependent copula.** Correlation is calibrated on joint simulations at volatility
   multipliers 1, 2 and 3.5. A state uses the first level at or above its own.
2. **Normal-score interpolation of each instrument's quantile function**, with linear
   extrapolation below the lowest level, instead of clamping tilted draws to the 0.2% quantile.
3. **Discount alignment.** The ratio of whole-recovery to per-instrument discounting, measured
   on the joint simulation at each stress level, aligns the per-instrument proceeds with the
   recoverable-value definition used by the direct estimate.
4. **Validation references at adaptive precision** (`precision_multiplier`, as for the
   engine's own estimates).

Synthetic 3-instrument check at 1,000 surface paths (k=48):

| Delay | Mean error | Max over | Max under | Misclassification (noise) |
|---|---|---|---|---|
| call | +0.05 pp | 2.0 pp | 2.8 pp | 8.6% (5.1%) |
| urgent | +0.06 pp | 1.6 pp | 2.4 pp | 7.9% (5.3%) |

Before the changes the mean error was +0.8 pp. Call misclassification remains marginal on the
synthetic sample (limit: noise + 3 pp = 8.1%).

## v0.5.7 qualification (interim, 44 of 108 cases at 17:40 UTC, 3 Dec)

41 cases passed. 2 were data outcomes (UNSUPPORTED_DATA: SEPLAT and the mixed portfolio,
5m, 2026-07-07). One failed numerically: **AIRTELAFRI 5m 2026-07-07**, on F2.1 and F5.1.

* The surface overestimates by 7.0 pp at the urgent delay, at an in-domain state (s 2.16,
  dx 0.48, q 0.254, no carry). Both references agree (0.392 and 0.382), so this is a real
  surface error, not reference noise.
* Build-to-build LTVs were 3.6%, 10% and 8.9%: the capacity is tiny and sensitive.

Diagnosis is running as part `rvdiag-NGX` (run 47165536376). It rebuilds the case three
ways (default, ×4 surface paths, refined s/dx grid) and measures each against the direct
estimate, to separate grid-point error from interpolation error.

## v0.5.7 qualification (final) and v0.5.8

95 of 108 cases ran; 13 were cancelled at the 350-minute job limit (NGX sub-shards 1, 6 and
9 in each sixth, and US sub-shard 2 once). Of the 95, 73 passed. Full tally:
`docs/research/qualification_v057_tally.txt`.

| Failure | Cases | Cause |
|---|---|---|
| UNSUPPORTED_DATA | SEPLAT ×3, mixed ×3 (2026-07-07) | insufficient or stale volume evidence (data outcome) |
| F2.2 (and F2.1 mean) | banks 100m, diversified ×3, etf ×2 | Gaussian copula: no tail dependence, so a US/NGX portfolio's diversification is overstated in the joint tail (+1.3 to +2.0 pp mean) |
| F2.1 / F2.2 / F5.1 | AIRTELAFRI ×6, SEPLAT ×3, DANGCEM 2bn | surface grid-point noise for illiquid, volatile single names |

**Diagnosis (`rvdiag-NGX`, run 47165536376, AIRTELAFRI 5m 2026-07-07), urgent delay.** The
call delay passed in every variant.

| Variant | Mean | Max over | Max under | Passes |
|---|---|---|---|---|
| default | +1.07 | 7.0 | 2.5 | no |
| ×4 surface paths | +0.32 | 3.0 | 2.6 | yes |
| refined s/dx grid | +0.62 | 3.3 | 2.5 | yes |

Grid-point precision, not interpolation, is the cause.

**v0.5.8 changes:**

1. **Empirical copula.** The joint inner simulation's own ranks, as normal scores, at each
   stress level. Draws are importance-resampled with probabilities tilted toward a low sum
   of scores and weighted by the exact (1/M)/p ratio. The calibration sample is raised to
   4,000 paths. Synthetic check: misclassification 6.2%/5.6% against noise 5.1%/5.3%, mean
   error −0.2 to −0.4 pp.
2. **Adaptive surface precision by measured noise** (`SURFACE_SE_TARGET` = 1 pp). Each grid
   row's tail-mean standard error is measured; rows above target are recomputed on ×4, then
   ×16, the paths. Surface version `surfaces-6`.
3. **`positions` request field** to re-qualify a subset of cases.

## v0.5.8 cost, and v0.5.9

The v0.5.8 qualification and CI did not complete. CI's test job reached GitHub's 6-hour limit,
and heavy cases were cancelled at the 350-minute job limit in every eighth. 41 of the 42 cases
that finished passed; the other was a data outcome. None of the hard cases finished.

* At a 1 pp target, noise-adaptive refinement made a single-instrument surface build 5.2×
  slower on the synthetic model (565 s against 109 s).
* Independent verification rebuilt every surface (for portfolios, every instrument's) for
  each verification seed.

v0.5.9 changes:

* **One independent verification surface set per model.** It uses inner seed
  m.seed + 7,777 and is shared by all verification seeds through the cache. It is still never
  the in-sample surfaces (`test_verification_resamples_share_one_independent_surface_set`).
* **Refinement capped at ×4.** The AIRTELAFRI diagnosis showed ×4 was sufficient.

## v0.5.9 qualification (partial) and v0.5.10

The v0.5.9 qualification had no job timeouts in its first 168 of 304 jobs (longest 241 min).
Of the hard cases that finished:

| Case | Result |
|---|---|
| etf 250k | passed |
| AIRTELAFRI 5m, 2026-07-07 | passed F2.1 and F2.2; F5.1 failed (build-to-build LTV 3.6–10%) |
| AIRTELAFRI 5m, 2026-11-25 | F2.1/F2.2 failed: directly computed extreme states (s 4.0, dx 6.0, carry 0.61) at 4,000 paths were 5.5 pp above 16,000-path references |
| diversified 250k | F2.2 failed: per-instrument estimate ±3–4 pp at stressed states, misclassification 16.8% against 4.4% noise |

CI failed on 16 API tests: `opentelemetry-api` 1.46.0, a transitive dependency, broke
FastAPI 0.165's telemetry. It is pinned below 1.46.

v0.5.10 changes:

* **Direct state estimates in the lifecycle and the validation are noise-adaptive**
  (recomputed up to ×4 where the tail standard error exceeds 1 pp).
* **Per-instrument quantile tables are noise-adaptive** in the same way.
* **The copula calibration sample is raised to 8,000 joint paths.**

## Portfolio bias diagnosis and v0.5.11

**Diagnosis (run 47447157630).** Rows are the call / urgent delays: mean error, then
misclassification against reference noise.

| Variant | diversified 250k (2026-11-25) | diversified 25m (2026-07-07) |
|---|---|---|
| default (v0.5.10) | −1.5 / −0.36 pp; 20.0% / 9.0% against 4.2% / 3.9% | −0.26 / +0.52 pp; 9.3% / 7.6% against 4.5% / 4.2% |
| no tilt, 2,048 draws | −1.14 / −0.25 pp; urgent passes | −1.0 / −0.23 pp |
| no discount alignment | −2.24 / −0.95 pp | −0.09 / +0.63 pp; **passes** |
| ×4 surface paths | −2.25 / −0.98 pp | unchanged |

* Surface precision is not the cause.
* The discount alignment, measured once at the first delay, helps one size and hurts the
  other.
* The bias is largest at the longer call delay, while the copula was calibrated only at the
  first (shortest) delay.

**v0.5.11 changes:**

* **Copula and discount alignment calibrated per delay** at each stress level (4,000 joint
  paths), with 512 draws and tilt 1.0. Synthetic check: misclassification 5.1% / 5.6% against
  noise 5.1% / 5.3%; mean −0.23 / −0.25 pp.
* **Summary surface refinement for single instruments only.** For portfolios the
  per-instrument representation carries the decisions.
* **Origination recoverable from the per-instrument representation** for portfolios.
* **Short sale window (30 sessions) first in the surface estimators**, with a full-window
  fallback if any path has not sold out. No gain on the synthetic model (large holdings);
  may help liquid ones.
* **Qualification cases split into components** (decision, two reproducibility builds,
  recovery validation), each with the same construction and seeds, merged by
  `research/methodology_lab/analysis/src1q_tally.py` with the runner's F5.1 rule (it
  reproduces the v0.5.9 tally exactly). Heavy NGX cases took 240–284 minutes whole, near the
  350-minute limit.

## v0.5.12: discounting from each sale's own settlement; interpolated stress regimes

**Qualification v0.5.11** (runs 47500407839, 47500444445, 47500480705, 47500515880; 78 complete
cases at the interim read): the single-instrument cases pass; four portfolio cases fail.

| Case | Failing criterion | Worst states |
|---|---|---|
| diversified 25m (2026-11-25) | F2.1 maximum overestimate 5.2 pp (call) | s 2.0–2.7 |
| diversified 250k (2026-07-07) | F2.2 misclassification 7.0% against 3.5% + 3 pp (urgent) | s 1.8–3.3 |
| etf 25m (2026-11-25) | F2.2 7.9% against 4.3% + 3 pp (urgent) | s 2.2–3.7 |
| mixed 100m (2026-11-25) | F2.1 maximum underestimate 27–41 pp; F2.2 18% | s 1.6–3.6 |

The mixed case is decisive. At its worst state (s 3.6) both independent references give a
recoverable share of 0.88 and the portfolio representation 0.48. The mixed portfolio holds an
illiquid instrument beside liquid ones. The recoverable value discounted **all** proceeds to
the last sale of the whole recovery, so when the illiquid instrument takes long to sell, the
liquid instruments' proceeds were discounted as if received at the end. The per-instrument
surfaces discount each instrument's proceeds to its own last sale, and a single alignment ratio
per stress level and delay, measured on paths from the starting state, cannot reproduce that
coupling at other states.

That convention was also not the lifecycle's. The lifecycle applies each fill's proceeds to the
debt when they settle (session + settlement lag), and interest then accrues only on the
remainder. Discounting to the last sale overstated the carry cost of early proceeds.

**v0.5.12 changes:**

* **Each session's proceeds are discounted from their own settlement**, by the distress
  obligation's growth to that settlement, in every estimator: the direct references, the summary
  surfaces, the per-instrument quantile surfaces and the copula calibration. This is the
  lifecycle's own accounting. Because the executor sells each instrument independently when no
  target caps the sale, the instruments' discounted proceeds now add up exactly to the
  portfolio's, and the discount alignment is no longer needed (recorded as 1).
* **Stress regimes interpolated.** A state's copula tail mean is interpolated in log s between
  the two bracketing calibrated stress levels (1, 2, 3.5), instead of taking the first level at
  or above s.
* Engine rc2-v0.5.12, surfaces-7. Both the references and the engine use the new discounting, so
  the qualification is re-run in full on the same cases, data and seeds.
