# CRI release-readiness matrix

Status as of **13 Dec 2026** (previous revision 28 Nov 2026). Items move between columns only with evidence; "Evidence" names the artefact. The engine is **rc2-v0.6.2**: since 6 Dec 2026 the LTV and the margin-call level come from the **time-to-cash** method (`docs/research/LTV_METHODOLOGY_COMPARISON_20261206.md`); the simulation engine is kept as an independent cross-check and for monitoring.

**Status legend:** done · in progress · open · waiting (elapsed time) · external (outside parties) · founder decision.

## A. Financial methodology

| # | Item | Status | Evidence / what remains |
|---|---|---|---|
| A1 | Selective workouts as the recovery candidate | done: evaluated, not adopted | Recovery sequencing v1 and v2 (8 Dec) under block, crash and half-volume stress against the incumbent: the pre-registered rule was not met, so the incumbent recovery stays (`RECOVERY_SEQUENCING_V2_RESULT_20261208.md`). A version 3 is possible but its expected gain is small (about 0.1 pp fewer failed restorations). |
| A2 | Lendable-value attribution and asset-specific capacity | done: superseded by time-to-cash | Capacity now comes from five readable numbers per asset and size (days to sell, bad-case fall, selling costs, interest, room before the call); compared side by side with the simulation engine (within 5 pp for 82% of stocks and dates) and backtested on real prices (LTV comparison §3–§4). |
| A3 | Liquidity and executable volume where it binds | done, with a data limit | Days to sell from observed volume and participation; bad-case calibration (`ttccal`) and replay of the product's own monitoring (`REPLAY_AND_CALIBRATION_20261207.md`; crypto 2021–2026: 1 of 2,278 loans lost money). **Limit:** NGX volume exists only from Aug 2025, so NGX losses cannot yet separate methods (waiting for data or a purchased history). Bad case calibrated for US and NGX on 13 Dec (founder approved; `US_NGX_BAD_CASE_CALIBRATION_20261213.md`): starting LTV -1.0 pp (US) and -1.4 pp (NGX) median. |
| A4 | Tail-loss validation framework | in progress | Framework written (`TAIL_RISK_VALIDATION_FRAMEWORK.md`). Component 6, reverse stress, done for time-to-cash on 13 Dec (`REVERSE_STRESS_RESULT_20261213.md`): a two-day delay raises the chance of a loss-sized fall by about half; the unconditional past frequency of a loss-sized fall (US about 2.5%, NGX 1.2–1.6%) is above the 1-in-100 design, which is conditional on current volatility; NGX large positions are the exposure, with 29% of ₦500m loans short with no price fall if volume drops to a quarter. Nothing was tuned; an NGX size-to-volume policy limit is a risk-appetite decision for the credit committee. Components 2–5 and 7 still need re-expressing for time-to-cash. Stablecoin de-peg and crypto replay evidence exist (10 Dec, 7 Dec). |
| A5 | External benchmark suite | done for the published rules (13 Dec) | Time-to-cash against Reg T/FINRA 4210, FINRA portfolio margin and Basel CRE22 on the same real-price loans (`PUBLIC_BENCHMARKS_RESULT_20261213.md`, run 49062932788): against rules lending as much (about 80% in the US) it margin-calls a third to a half as many borrowers and loses five to seven times less. The planned reference methods (liquidity-adjusted ES, Almgren–Chriss, Vasicek, Euler allocation, CCP margin) are research, not a launch condition. |
| A6 | NGX T+1 point-in-time settlement | done | `app/rc2/settlement.py` |
| A7 | RC2 versioning separate from RC1 | done | RC1 frozen (`CRI-1.0.0-rc1`) |
| A8 | Markets qualified for decisions | done (founder, 9 Dec) | US + Crypto in one USD loan; naira loans on US shares, crypto and both (`MARKET_QUALIFICATIONS.md`). Crypto alone stays provisional; naira collateral for dollar loans is unsupported. |

## B. Financial acceptance criteria

| # | Criterion | Status |
|---|---|---|
| B1 | 60 genuine exchange sessions per market, calibration within pre-registered bounds | waiting: elapsed time (late Feb 2027 for US) |
| B2 | Recovery no worse than the incumbent in every stress class | met by keeping the incumbent (A1) |
| B3 | Any capacity increase holds under the A4 framework | open (with A4) |
| B4 | Challenger forecaster read after 60 genuine US sessions | waiting: elapsed time (`RC2_CHALLENGER_PROTOCOL.md`) |

## C. Institutional operations and security

| # | Item | Status | Evidence / what remains |
|---|---|---|---|
| C1 | Signed approval and rollback | done | Ed25519 role tokens |
| C2 | Durable registry, audit and privacy budgets in the database, with a restore test | done | Migration 11 (registry, artifacts, experiments, federation transcripts, privacy ledger); the restore verifier covers these tables (`test_restore_drill_covers_successor_and_intelligence_tables`) |
| C3 | Audit-chain verification at scale | done | constant-memory verification |
| C4 | Zero-downtime credential rotation | done (1 Dec) | Two application logins; drill with 88 readiness probes during and after the rotation, 0 failures (`docs/operations/DB_CREDENTIAL_ROTATION.md`) |
| C5 | Production environment | done (16 Dec) | Separate project `tiva-cri-prd-cda9` with regional database, 30 backups and alerts; deploys 49565397671 and 49673695150; examined US, NGX and crypto datasets loaded; uselombard.io, www and markets moved to production (run 49679826000), with the sample-data demo kept on staging at demo. and demo-markets.; `lending_permitted = false`, `execution_permitted = false` until legal and compliance approve |
| C6 | Penetration test and independent security review | external | Also the smart-contract audit for Lombard Markets (founder condition, 10 Dec) |
| C7 | Data licensing for institutional use | done (founder-confirmed, 16 Dec) | The founder confirmed on 16 Dec 2026 that every market-data supplier (US, NGX and crypto sources) has approved the use. The signed approvals are company records, held outside this public repository; file their references with compliance before go-live |
| C8 | Exchange-calendar correctness | done | Sessions from the authoritative exchange calendars (register F13) |
| C9 | Restore drill on the current schema | done (13 Dec) | Staging drill run 49075437571: every live table fingerprinted at one instant (snapshot `drs_08edd731d0a243cc`, 06:13:29 UTC), a point-in-time clone restored to that instant in 527 s, and all 52 tables (885,377 rows) identical; financial integrity checks and every tenant's audit chain pass. Off-site export to the second region works (112 MB). Rollback drill: 16–18 s to take effect. The verifier compares fingerprints with the snapshot, so later writes to a busy database no longer show as differences (the earlier comparison did that). |

## D. Advisory pilot (no lending decisions; outputs reviewed by a person)

| # | Item | Status |
|---|---|---|
| D1 | Analyst keeps approved, experimental, recovery-conditional and lifetime figures apart | done |
| D2 | Control Centre shows the same distinctions | done (console label tests) |
| D3 | Pilot runbook, data agreement, advisory labelling | runbook and labelling: engineering; data agreement: external |
| D4 | No confidential data to external LLMs without arrangements | enforced by design; contracts external |

## E. Controlled live lending (after the above and the founder's authorisation)

Real lending, autonomous liquidation and institutional training data stay **unauthorised** until:
- legal and compliance approve (founder rule, 11 Dec);
- the external security review and smart-contract audit are done (C6);
- data licences are in place (C7: founder-confirmed 16 Dec; approvals filed with compliance);
- A4, A5 and B3 are closed and B1 has run its 60 sessions;
- every liquidation has a documented person in the loop.

## F. Lombard Markets (on-chain)

Built and tested on test networks and forks; the plan and evidence are in `docs/product/LOMBARD_MARKETS_PLAN.md` §7d. Screens rebuilt on 13 Dec after the founder's review: one vault with an EVM and a Solana address; Lombard's lenders, Aave and Morpho in one list with each source's mark and the total available; per-offer asset choice; a suggested set of offers covering the whole vault; a plan and a read-only demo without a wallet; moving assets from the connected wallet; a public lender desk. Accepting Aave and Morpho offers from the vault is shown and switched off on main networks until launch. A second EVM test network (Base Sepolia, with the deterministic vault factory and a redeploy on Robinhood Chain testnet) needs test ETH for the deployer. Main-network deployment waits for the audit and legal view. External items: Morpho Midnight's private endpoint, issuers' redemption terms.
