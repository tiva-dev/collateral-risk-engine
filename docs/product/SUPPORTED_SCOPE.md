# Supported scope of the SRC-1 sandbox (scope version `src1-scope-2`)

A request outside this scope returns `OUT_OF_SCOPE` with its reasons, before any number is computed (`app/product/scope.py`).

**Qualification rule (criterion F5.3).** A segment (market × instrument × size class × tenor) is supported only if every qualification case in it meets all of:
- F2.1, recovery accuracy;
- F2.2, near-threshold classification;
- F5.1, reproducibility across three independent builds;
- F5.2, confirmed verification;
- the eligibility gate.

A segment that fails is excluded. The criteria are never relaxed.

Evidence:
- validation run 46312847743 (US);
- validation run 46315321697 (NGX, after the two-sided carry correction);
- [SRC1_EVIDENCE.md](../governance/SRC1_EVIDENCE.md).

## Supported

| | NGX | US |
|---|---|---|
| Currency | NGN (loan and collateral) | USD (loan and collateral) |
| Instruments | GTCO, ZENITHBANK, ACCESSCORP, UBA, MTNN, singly or as a portfolio | AAPL, TSLA, SPY, QQQ singly; MSFT, JPM, XOM within a diversified portfolio with AAPL and SPY |
| Collateral value | up to NGN 100m | up to USD 25m |
| Data | Observed data that passes `rc2-eligibility-1.0` (NGX volume evidence from 1 Aug 2025) | Observed data that passes `rc2-eligibility-1.0` |
| Tenor | 91, 182 or 365 days | 91, 182 or 365 days |
| Interest | capitalised or serviced | capitalised or serviced |
| Repayment | bullet | bullet |
| Refinancing at maturity | allowed or not allowed | allowed or not allowed |
| Grace, latency, settlement | contractual grace and liquidation delay; point-in-time settlement up to T+3 | as NGX |
| Monitoring policy | the approved five-stage CRI policy | as NGX |

**Qualification results.** Every supported case was confirmed by independent paths.

- **Reproducibility.** Three independent builds agreed: NGX final-LTV range 0.0 pp; US range at most 1.2 pp.
- **Recovery accuracy (F2.1).**

  | Market | Max overestimate | Max underestimate | Mean absolute error |
  |---|---|---|---|
  | NGX | ≤ 3.3 pp | ≤ 4.7 pp | ≤ 0.8 pp |
  | US | ≤ 4.4 pp | ≤ 2.9 pp | ≤ 1.5 pp |

- **Near-threshold classification (F2.2)** was within the Monte Carlo noise baseline plus 3 pp.
- **Lifecycle integrity.** Zero executable sessions were lost to replanning, reconciliation error was ≤ 1.5e-15, and no path was unresolved.
- **Contract coverage (F5.4).** All 72 contract combinations were confirmed:

  | Market | Cases |
  |---|---|
  | NGX | GTCO 100m, banks 100m, MTNN 5m |
  | US | AAPL 25m, diversified 25m, SPY 250k |

  Each case was run at every combination of tenor (91, 182, 365 days), interest (capitalised, serviced) and refinancing (allowed, not allowed).

## Excluded (not qualified in SRC-1)

| Segment | Reason (failed criterion) |
|---|---|
| NGX collateral above NGN 100m (the 2bn size class) | UBA NGN 2bn (7 Jul 2026) overestimates recovery by 5.2 pp, against the 5 pp limit of F2.1. The other 2bn cases pass, but a segment needs every case to pass |
| DANGCEM, at any size | F2.2 fails at NGN 5m (25 Nov), 100m (both dates) and 2bn (both dates); NGN 2bn in July also overestimates recovery by 5.1 pp (F2.1). Its return process is conservative and still under study (finding R21-3) |
| Other NGX instruments (AIRTELAFRI, SEPLAT, …) and other US instruments (NVDA, TLT, HYG, …) | Not in the qualification case set |
| US collateral above USD 25m | Not tested |
| Tenors other than 91, 182 and 365 days | Not tested (F5.4) |
| Prepaid or accrued-simple interest, and linear amortisation | Not supported by the sandbox ledger; the engine evaluates them in the research Lab only |
| Cross-currency lending | Not validated |
| Data that fails the eligibility contract | `UNSUPPORTED_DATA`, never a number |
| Monitoring policies other than the approved CRI policy | Comparators are research references only |

## Known limitations

**Advisory only:**
- no lending, no order placement and no movement of money;
- loans, sales, settlements and borrower payments are simulated ledger entries for sandbox tenants;
- production lending, institutional data access and autonomous liquidation need separate approval.

**Market data.** The sandbox uses Tiva's recorded research datasets through a simulated clock. A live licensed feed is outside SRC-1.

**Risk appetite.** The appetite is the institution's choice. The 10 bp lifetime expected loss and the 5% five-session first-call limit are research references, not approvals.

**Borrower behaviour** is a stated scenario, not an estimate. No borrower data is used. At the recommended amount the qualification reports two stresses: no cure at all, and no cure with no repayment or refinancing at maturity. Expected loss stayed below the 10 bp reference in every supported case (NGX at most 1.7 bp, US at most 5.8 bp; base case NGX at most 1.5 bp, US at most 5.3 bp).

**Execution stress.** With participation halved and two extra sessions of latency, expected loss at the recommended amount rose to at most 9.0 bp (NGX) and 8.2 bp (US). No threshold is applied, because the appetite is the institution's.

**Recovery surfaces.** They are an approximation used inside the lifecycle simulation:
- advisory monitoring always computes recoverability directly at the loan's exact state;
- states outside the surface grid are flagged (NGX 0.5–7.9%, US 0.3–2.5% of lifecycle evaluations in supported cases).

**Warning stage.** Stage 1 uses a refreshed origination capacity when one is requested within 21 sessions. Otherwise it uses a labelled approximation.

**Sandbox execution** fills within participation × the session's reported volume, at the bid net of cost and impact. It does not model intraday prices or order-book depth.

**Simulated clock.** It can only move forward while loans are active. Market overlays are hypothetical and are labelled as such.
