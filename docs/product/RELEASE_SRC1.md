# CRI SRC-1: sandbox release candidate

**Engine:** RC2 v0.3.2, which is RC2 v0.3.1 with defect corrections and no redesign. **Product:** `src-1`. **Scope:** `src1-scope-2`. **Environment:** staging sandbox. Advisory only.

## What an institution can do

1. **Configure a lending policy.** This covers the contract, the institutional ceilings, the monitoring policy, the risk appetite and the number of recovery approvers. Every field is validated, and a version is approved by someone other than its author.
2. **Register collateral portfolios.** Each holding gets a valuation and an eligibility check.
3. **Evaluate a proposed loan.** The result is a confirmed lending amount with its explanation:
   - the binding constraint;
   - a comparison with the institutional ceiling and with the risk capacity;
   - risk profiles at the recommended, requested and ceiling amounts.
4. **Book the loan** as a simulated drawdown.
5. **Monitor it** at every session under the five-stage CRI policy: performing, warning, escalated, formal call, urgent recovery.
6. **Act on recommendations.** These are:
   - restrict new borrowing;
   - issue or cancel a formal call;
   - urgent, grace-end or maturity recovery, with the order sized by the unified planner;
   - review the data.

   Recovery orders need two different approvers.
7. **Follow simulated execution and settlement.** Fills are limited by participation × reported volume and priced at the bid. Settlement follows the market's cycle, and the result is verified after settlement.

Every step is available through `/product/...` APIs, signed webhooks and the Control Centre (Loans, Recommendations and Sandbox views). Start with [INTEGRATION_GUIDE.md](INTEGRATION_GUIDE.md).

## Supported scope

| Market | Instruments | Size | Contracts |
|---|---|---|---|
| NGX | GTCO, ZENITHBANK, ACCESSCORP, UBA, MTNN | up to NGN 100m | 91, 182 or 365 days; capitalised or serviced; refinancing allowed or not |
| US | AAPL, TSLA, SPY, QQQ; MSFT, JPM, XOM in diversified portfolios | up to USD 25m | as NGX |

**Excluded:**
- NGX above NGN 100m;
- DANGCEM at any size;
- instruments and sizes that were not tested;
- other tenors and amortisation;
- cross-currency lending;
- ineligible data.

The reasons are in [SUPPORTED_SCOPE.md](SUPPORTED_SCOPE.md).

## Evidence

Every acceptance criterion in `docs/governance/SANDBOX_RELEASE_ACCEPTANCE.md` is mapped to its software, tests and evidence in `docs/governance/SRC1_EVIDENCE.md`.

**Qualification** covered 66 cases: three independent builds each, recovery accuracy against independent direct simulation, stress at the same amount (no cure, no repayment or refinancing, restricted execution) and a scheduler counterfactual. A further 72 contract combinations were also tested.

**Staging demonstration** ran the whole workflow on a dedicated sandbox tenant:

| Measure | Result | Limit |
|---|---|---|
| Origination at 2,000 paths | about 2 minutes | — |
| 10-loan monitoring pass | 6 s | 180 s |
| Loan read p95 | 0.2 s | 1 s |

## Not enabled

- Production lending.
- Institutional data access.
- Autonomous liquidation.
- Live market data.

All four need separate approval.
