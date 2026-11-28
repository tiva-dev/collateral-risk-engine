# CRI tail-risk validation framework (RC2)

**Status:** framework adopted for RC2 research (Report 18 review, section 4). Components are labelled as implemented, partial or planned.

## 0. Correction to Report 18

Report 18 called "rare-loss EL bound" the product of two quantities:

- the exact one-sided 95% bound on the probability that an origination quarter contains a loss;
- the 95th-percentile loan-level loss severity in adverse scenarios.

**That product is not a confidence bound on loan-level expected loss.** The reasons:

- It mixes a quarter-level event probability with a loan-level severity.
- The two inputs come from different evidence (historical cohorts against synthetic adverse scenarios).
- Their dependence is unmodelled.
- No joint coverage probability follows from multiplying two marginal bounds.

From Report 19 onward it is reported only as a **conservative sensitivity indicator**. It is never described as a confidence bound, and no capacity decision rests on it alone.

## 1. Classes of quantity (always labelled)

| Class | Examples | How it is stated |
|---|---|---|
| **E: empirically estimated** | historical lifecycle loss frequency, liquidation frequency, borrower cost, cure rates | point estimate with a dependence-aware interval (quarter-clustered or block bootstrap; exact binomial on independent clusters) |
| **S: structural / model-based** | coverage ES from the engine's simulator, adverse-scenario severities, EVT tail fits | stated with its assumptions and a sensitivity range; never presented as observed frequency |
| **P: policy buffer** | coverage confidence (99%), uncertainty_z, capacity utilisation (0.925), contractual ceilings | stated as a choice, with its measured cost in lendable value (from the lvattr attribution) |

Acceptance criteria name which class each criterion uses. A P-class buffer is never relaxed to make an E- or S-class result pass, and no research appetite is tuned after results are seen.

## 2. Components

| # | Component | Purpose | Status |
|---|---|---|---|
| 1 | **Historical lifecycle evidence** | E-class loss, liquidation and cost on matched cohorts with common random numbers; unique cohorts reported separately from scale replicates | implemented (frontier v2, workout runs) |
| 2 | **Explicit statistical uncertainty** | Exact (Clopper–Pearson) bounds on the **probability that an independent cluster has a loss**, where clusters are origination quarters. Expected loss is reported only as an interval when loss events exist. With zero events, only the event-probability bound and the cluster count are reported. | partial: the cluster bound is implemented; relabelling starts in Report 19 |
| 3 | **Structural tail-loss model** | Loss given a stress scenario, computed path-wise by the engine's simulator under joint price, liquidity, suspension and settlement shocks; maps scenario severity to loan loss | partial (fstress scenarios) |
| 4 | **Extreme-value methods** | Peaks-over-threshold GPD fits to multi-session portfolio drawdowns per market, with shape-parameter uncertainty, used **only** to weight the structural scenarios (scenario probabilities), never to extrapolate loan losses directly | planned |
| 5 | **Correlated market stress** | Joint drawdown across holdings and markets (the correlated_drawdown and liquidity_collapse scenarios), extended to portfolio-level book losses | partial |
| 6 | **Reverse stress testing** | For each position class at RC1 credit, the smallest joint shock that produces a lender loss (gap size × liquidity collapse × delay × non-cooperation), compared against the historical and EVT frequency of such shocks | planned (next) |
| 7 | **Execution and settlement failure** | Failed and partial fills, settlement delays and failures, suspensions of 5 to 60 sessions | partial (suspension, settlement-delay and execution-failure scenarios exist) |
| 8 | **Borrower non-cooperation** | Zero voluntary cure, no top-up, default at maturity, contested liquidation delays | partial (zero-cure adverse maturity) |
| 9 | **Model uncertainty and assumption sensitivity** | One-at-a-time and joint ablations (lvattr), alternative volatility and liquidity models, missing-volume assumptions | implemented for lendable value; extend to loss |

## 3. How a capacity statement is made

A capacity statement for a position class is admissible only if all of the following hold:

1. E-class: no worse loss, liquidation or censoring than RC1 on matched historical cohorts, with intervals.
2. S-class: structural losses in every named stress scenario within the stated research appetite, with sensitivity to key assumptions.
3. Reverse stress: the loss-inducing shock is rarer than the appetite, judged by E-class history **and** the EVT-weighted frequency. The evidence for each is shown separately.
4. P-class buffers are stated, together with their measured cost.

The two failure modes this avoids:

- **Unjustified confidence from zero observed losses.** Zero events never give a zero bound, and E-class evidence alone never admits a capacity increase.
- **Unattainable standards.** No criterion asks history to certify a probability smaller than its number of independent clusters can resolve. Below that resolution, S-class and reverse-stress evidence carry the argument, and are labelled as such.

## 4. Next implementation steps

1. Reverse stress per position class on the lifecycle simulator, using parametrised gap, liquidity and delay shocks.
2. POT/GPD fits of 10- and 20-session drawdowns per market, to weight the scenarios.
3. Reporting changes: E/S/P labels on every figure, and the cluster-probability bound reported in place of the old "EL bound".
