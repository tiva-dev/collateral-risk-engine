# US and NGX bad-case calibration (13 December 2026)

**Decision.** Founder, 13 Dec 2026: calibrate US and NGX the way crypto was calibrated on 7 Dec,
provided the effect on lending limits is slight. It is (below), so it is adopted in
`app/rc2/v3/ttc.py` (`TAIL_CALIBRATION`).

**Why.** Time-to-cash states a 1-in-100 bad case. Checked against what actually followed on past
dates (task `ttccal`, run 47719543348), the real fall over 5 sessions passed the simulated 1-in-100
more often than 1%: US 1.1-2.2% depending on the year, NGX 1.8-3.7%. In the replay this did not cause
losses (monitoring caught the falls), but it means margin calls come more often than the outlook says.

**Method (rule fixed before looking at the result).** Simulation with volatility feedback, as for
crypto. First rule tried, the crypto one: fit the simulated level on dates before 2024, check on 2024
onwards (`research/methodology_lab/analysis/tc_fit.py`, run 49087798312).

| Market | Dates before 2024 | Level fitted | Real exceedance after 2024 at that level |
|---|---|---|---|
| Crypto (check) | 3,210 | 0.32% | 0.92% (reproduces the 7 Dec result) |
| US | 1,243 | 0.89% | 1.52% (fails: later years were rougher) |
| NGX | 0 | none | not possible (no dates before 2024) |

Because that rule failed for US and could not run for NGX, the adopted rule is the most cautious
calendar year: for each year, the level at which that year's real exceedance was exactly 1%; take the
lowest (run 49087798312, TCYEAR lines).

| Market | Level by year | Adopted | Real exceedance by year at the adopted level |
|---|---|---|---|
| US | 2021 1.53%, 2022 0.65%, 2023 1.17%, 2024 0.80%, 2025 0.55%, 2026 0.59% | **0.55%** | 0.0%, 1.09%, 0.36%, 0.54%, 1.09%, 0.86% |
| NGX | 2025 0.52% (108 dates), 2026 0.66% (547 dates) | **0.52%** | 1.85%, 0.91% |

This is not an out-of-sample result: it is a cautious rule chosen because the out-of-sample one
failed. NGX 2025 stays above 1% at its own level because two of its 108 dates fell past every simulated
path; no level fixes those, and NGX has only two years of data. Both are rechecked as live sessions
accrue (release item B1).

**Effect on limits** (production engine, same real dates, task `ttcltv`, validation run 49088099986):

| Market | Loans | Starting LTV now (median) | After | Change, median | Largest cut | Margin-call level, median change |
|---|---|---|---|---|---|---|
| US ($250k) | 572 | 81.7% | 80.6% | -1.0 pp | -3.0 pp | -1.3 pp |
| NGX (₦5m) | 138 | 68.1% | 66.6% | -1.4 pp | -4.1 pp | -2.4 pp |

Crypto is unchanged (0.3%, decided 7 Dec). The year-by-year view would put crypto lower (0.12%, from
2022); that is noted for review, not adopted.
