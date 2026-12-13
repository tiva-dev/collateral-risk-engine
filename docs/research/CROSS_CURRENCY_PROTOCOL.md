# Cross-currency collateral, step 2a (dollar collateral, naira loans): protocol

*Pre-registered 9 December 2026, before any result. Scope: naira loans secured by US equities,
crypto, or both (`US@NGN`, `CRYPTO@NGN`, `US+CRYPTO@NGN`). Naira collateral against dollar loans
(step 2b) waits for NGX volume history covering the 2023 and 2024 devaluations.*

## Method under test

1. **Collateral in the loan's currency.** Each holding's prices are converted into naira at the
   official USD/NGN rate of each date. The rate is the CBN NFEM rate where published, else the CBN
   central rate, carried forward over days without a rate. The model's returns therefore carry the
   exchange-rate moves, including their jumps, jointly with the asset moves. No separate FX model is
   added.
2. **Conversion cost and time.** Selling the collateral produces dollars that must be converted to
   naira. A conversion cost of 1.0% is added to every holding's selling cost, and one day is added
   to settlement. Both values are fixed here.
3. **Everything else as in step 1:** the session grid (NYSE when US shares are held, otherwise
   every day), per-holding execution, and crypto's calibrated bad case when crypto is held.
4. **Live valuation** converts live quotes at the latest official rate.

The official rate was managed before June 2023, so the history understates exchange-rate movement
before then. The test window includes the June 2023 and January 2024 devaluations, which raised
the naira value of dollar collateral, and the February–March 2024 appreciation (about 20%), which
lowered it.

## Tests (examined data before the RC1 locked period; dates from 2021; rates from the CBN)

For US alone, crypto alone, and US with crypto at 50/50, one naira loan every 10 sessions:

- **A. Calibration (`fxcal`):** the simulated 1-in-100 fall over 5 sessions in naira, against the
  realised lowest point in naira.
- **B. Replay (`fxreplay`):**
  - each loan decided by `ttc_decision` and monitored daily by `v3_monitor` in naira;
  - sales convert at that day's rate less 1.0%;
  - the borrower never tops up;
  - ₦400m, 30-day term, 1-session grace.
- **C. Currency effect:** the same collateral decided as a dollar loan on the same date.

## Decision rule

Naira loans on dollar collateral qualify when all hold:

1. **Calibration:** exceeded on at most 2.0% of decisions, pooled.
2. **Replay:** at most 0.5% of loans lose money, no loss above 10%, and no loss among loans
   outstanding during the February–March 2024 appreciation.
3. **Currency effect:** the naira loan's starting LTV is not above the dollar loan's by more than 1
   percentage point on more than 5% of decisions. Exchange-rate risk should not raise the amount
   lent.

If any test fails, the markets stay provisional and are stated as such, with no tuning. If all
pass, they go to the founder for approval. No automated step promotes them.
