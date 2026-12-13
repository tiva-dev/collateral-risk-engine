# Lombard Markets × Aave and Morpho

Status: plan, 11 Dec 2026 (founder request). Built through to production; opened to users only after legal and compliance approve, and real money only after the security audit.

**Scope (founder, 11 Dec 2026): every asset Aave or Morpho supports as collateral, not only tokenized stocks.** Lombard is market agnostic. That covers:

* crypto: ETH, wrapped and staked ETH (wstETH, weETH, cbETH...), wrapped bitcoin (cbBTC, WBTC), SOL where available;
* stablecoins and yield-bearing dollars;
* tokenized Treasuries and funds;
* fixed-yield tokens;
* tokenized stocks from every issuer;
* anything the protocols add later.

The asset list is discovered from the protocols on every chain, not kept by hand.

## 1. Why

Lombard Markets starts with no lenders and no borrowers: the cold start. Aave and Morpho already have both. Plugging into them does three things:

1. **Borrowers get offers from day one.** A Lombard vault can borrow from Aave or Morpho at their terms, next to offers from Lombard institutions.
2. **Lombard institutions get borrowers from day one.** People already borrowing against tokenized stocks on Aave and Morpho can move their loans to a Lombard institution with better terms (refinancing). Institutions can also lend into those markets through Lombard.
3. **Lombard watches every loan, whoever funds it.** This is the same live monitoring as Lombard's own loans. A borrower on Aave or Morpho gets Lombard's warnings and protection before the protocol liquidates them.

## 2. What exists today (December 2026)

**Aave.**
* Aave V4 runs on a hub-and-spoke design.
* On Base, its Equities Hub (since 25 Sep 2026) accepts seven Coinbase tokenized stocks as collateral for USDC loans: AAPLc, AMZNc, GOOGLc, METAc, MSFTc, NVDAc and TSLAc.
* Constraints:
  * Only users outside the US are eligible.
  * Borrowing is capped at $21M.
  * The stocks are collateral only, and borrowing against several stocks together is not enabled yet.
  * One risk factor per token sets both the borrowing limit and the liquidation threshold.
  * The stock price feed holds Friday's value until Sunday evening while borrowing and liquidation stay open.
* Aave Horizon is a separate permissioned market for qualified institutions. Its collateral is tokenized Treasuries and funds, with tokenized stocks planned. Only wallets the issuer has allow-listed may supply collateral there.

**Morpho.**
* Each market is isolated: one collateral, one loan token, a fixed liquidation LTV (LLTV), one oracle. The parameters cannot change once the market is created.
* Live markets with tokenized stocks as collateral:
  * **Base:** Coinbase AAPLc, NVDAc, METAc and SpaceX at a 62.5% LLTV, and GOOGLc at 77%, borrowing USDC at variable or fixed rates.
  * **Ethereum:** Ondo SPYon and QQQon (since Feb 2026), and xStocks SPYx.
  * **OKX X Layer:** xStocks (since Nov 2026).
* Morpho Midnight adds fixed-term, fixed-rate markets in which one loan can rest on several collaterals.
* Morpho vaults let a curator allocate lenders' money across markets. Lenders deposit into a vault; borrowers use the markets directly.

**Beyond tokenized stocks.** Most of Aave's and Morpho's borrowing is against crypto: ETH and its staked versions, wrapped bitcoin and stablecoins, plus tokenized Treasuries and funds. Every one of those assets is in scope (see the scope note at the top), on every chain where either protocol runs.

**What this means for Lombard.**
* Coinbase tokens on Base are the overlap: Lombard's first chain (section 7a of the plan) is also where Aave and Morpho lend against tokenized stocks.
* Ondo and xStocks on Ethereum come next, through Morpho.
* bStocks on BNB Chain have Venus and Lista DAO, a later integration of the same kind.

## 3. How it works for a borrower

The borrower's experience is unchanged: send assets to the Lombard vault, see offers, pick one. The offer list mixes three sources, each clearly labelled:

| Source | Who lends | Limits | Liquidation level |
|---|---|---|---|
| Lombard institution | an institution's offer | Lombard's, or a stricter one the lender sets | **moves with Lombard's risk view** (dynamic) |
| Morpho market | Morpho lenders | the market's LLTV, fixed for ever | **fixed** (the market's LLTV) |
| Aave market | Aave lenders | Aave's per-token factor, set by governance | **fixed** until governance changes it |

As you put it: with Aave and Morpho, the protocol's limits stand in for Lombard's, as when a lender sets a maximum LTV. The difference is that theirs are liquidation levels, not caps on the starting loan.

**What Lombard adds on an Aave or Morpho loan.**

1. **A recommended amount.**
   * Lombard prices the portfolio with the time-to-cash method, as for every loan.
   * If the protocol would lend more than Lombard thinks is safe, the borrower sees both figures: "Morpho allows up to $6,250 (62.5%); Lombard recommends $4,800." The borrower may still take the protocol's maximum.
   * Lombard's figure moves with the risk; the protocol's does not.
2. **Warnings before the protocol liquidates.**
   * Lombard's watcher follows the position live.
   * The protocol's liquidation level is fixed, so Lombard's job is to say how close the position is and how fast it is moving: "at the current volatility, 1 in 10 chance of reaching Morpho's 62.5% within a week".
   * Lombard tells the borrower in time to add collateral or repay.
3. **Optional protection (the borrower chooses it in advance).**
   * Morpho and Aave liquidators take a penalty of roughly 4–10% of the collateral sold.
   * A borrower can let Lombard sell just enough collateral, at market, to repay part of the loan before the protocol's level is reached. That costs a slippage limit instead of a penalty.
   * It is the same rule as a Lombard liquidation (only enough to restore a target, proceeds to the debt), run by the vault under limits the borrower set.
4. **Weekends.** Aave's stock feed holds Friday's price over the weekend. Lombard's watcher keeps pricing (the tokens trade 24/7) and warns when the frozen price hides a real fall, so that Monday's open does not surprise the borrower.

**Several assets in one vault.**
* Morpho's standard markets take one collateral each, and Aave's Equities Hub does not combine stocks yet.
* A vault holding NVDAc and AAPLc can hold one position per asset (two Morpho markets). Lombard shows them together as one loan.
* Morpho Midnight's multi-collateral markets remove this limit when the market exists.

## 4. Bringing Aave and Morpho borrowers to Lombard institutions

**Refinancing.**
1. Every Aave and Morpho position is public on-chain. Lombard can see, for example, "$54k borrowed against Coinbase stocks on Morpho at a 62.5% LLTV, paying x%".
2. A borrower who connects the wallet that holds such a position is offered a move to a Lombard institution, if one offers better terms (rate, LTV, or dynamic levels instead of a fixed LLTV).
3. The move happens in one transaction, using a flash loan (Morpho's are free):
   1. borrow to repay the protocol loan;
   2. move the collateral to the borrower's Lombard vault;
   3. open the Lombard loan;
   4. repay the flash loan.
4. The borrower is never left without the loan or without the collateral.

**What institutions see.**
* In Lombard → Markets, an institution sees the demand it could win: borrowing against each asset on Aave and Morpho, at what LTVs and rates.
* It sees totals and individual positions without names; positions are public data.
* It can post an offer aimed at that demand, for example "NVDAc, up to 55%, 9%, dynamic levels".

**Unfilled borrow requests (founder question, 11 Dec 2026).**
* **Morpho Midnight publishes them.** Midnight is Morpho's fixed-rate, fixed-term market. It is an order book: borrowers and lenders post offers, which are published on-chain and gathered into a public book per market.
* Morpho's public read API lists each market's book: borrowers' offers on one side and lenders' on the other, by price (implied fixed rate), size and maturity. Any app can read it without a key.
* Lombard will show those open borrow offers to Lombard institutions: collateral, amount, fixed rate, maturity and Lombard's own view of the collateral.
* An institution that wants one takes it. The loan is then made on Midnight, under Midnight's rules: collateral held by the market, liquidation if the debt passes its limit or is unpaid at maturity. Lombard monitors it like any other loan.
* Offers marked for direct sharing (peer-to-peer) are not in the public book, so Lombard cannot see them.
* **What is there today** (read-only study, 11 Dec 2026, data-sources run 48861886686):
  * Midnight has 2,552 order books: 1,737 on Ethereum, 521 on Base, 155 on Arbitrum and 139 on Robinhood Chain.
  * 169 books have resting offers. Only 9 of them hold borrowers' offers; the other 160 hold lenders' offers. Open borrow requests are few, because lenders currently outnumber borrowers.
  * The larger pool of borrowers is in existing loans: about $3.8bn borrowed across 769 listed Morpho Blue markets, plus Aave's markets. They are reached by refinancing.
* **How an institution lends to one (founder, 11 Dec 2026: from the money it already has with Lombard).**
  * **Automatic (founder, 11 Dec 2026).** The institution deposits stablecoins (USDC, USDT...) into its Lombard liquidity vault: a non-custodial smart contract, on-chain, which nobody holds.
    * The institution's own address is the only one that can withdraw money not yet lent. Lombard cannot.
    * When a loan that fits the institution's offer appears, Lombard facilitates it at once from that money. The loan can come from a Lombard borrower, or from a Morpho borrower Lombard has imported (a Midnight request, or a refinancing).
    * DeFi positions are opened in the vault's name. Repayments and interest come back to it.
  * **Manual.** The institution keeps its own cash. When it accepts a loan, it pays from its own wallet or custodian and the loan is booked. Lombard monitors it the same way.
    * This is the approval mode Lombard offers already have: the lender pays when it approves.
    * For a Morpho request, Lombard prepares the transaction and the institution signs it.
  * **Loan currency and chain (founder, 11 Dec 2026).**
    * Every request is shown, whatever it is lent in, marked "fundable now" or "needs conversion".
    * **Converting.**
      * For a request in another stablecoin, the institution sees exactly how much of its money funds it: "this 10,000 USDT loan needs 10,001.20 USDC".
      * One click converts and funds it. No price settings: the swap pays at least the quoted amount or does not happen.
      * The loan is then in that stablecoin (USDT, USDG...). Repayments, and the proceeds of any liquidation, come back to the liquidity vault in it.
      * Converting back is one click on Lombard, with the same kind of quote.
    * **How the conversion is done.** No exchange account is needed. Lombard's contract swaps on-chain through existing public pools (Uniswap, Curve, Aerodrome), through the same allow-listed swap adapters used for liquidations. Lombard does not run its own exchange, which would need its own liquidity.
    * **Another chain.** Lombard integrates the official routes and does not build a bridge:
      * Circle's CCTP for USDC (burned on one chain, minted on the other);
      * USDT0 for USDT;
      * each chain's canonical bridge otherwise.
      * Building a bridge means running and securing the infrastructure attackers target most, for no gain over the issuers' own routes.
  * **Labels, not filters (founder decision).** DeFi requests are labelled "DeFi borrower" (founder, 11 Dec 2026: no other wording). Lombard does not hide them; the institution decides. Sanctions screening of borrower wallets is a setting each institution turns on or off.
  * Lombard builds every transaction from Morpho's and Aave's open-source contracts, so no Morpho or Aave account is needed.
  * The loan follows the protocol's rules (Midnight: a fixed limit, and liquidation by its liquidators). Lombard's view informs the decision and the monitoring but cannot change those rules.
* **Aave has no borrow requests.** Its markets are pools, and a loan is taken instantly from the pool, so nothing waits to be filled. Aave's borrowers can only be reached through refinancing (above).
* **Morpho Blue (variable rate)** is also pool-based: no open requests, only existing positions.

**Lending into the protocols.**
* An institution that wants returns now, before Lombard borrowers arrive, can lend into Morpho through a vault that Lombard curates.
* Lombard would allocate the vault's money only to markets whose collateral passes Lombard's qualification, at LLTVs Lombard considers safe for that collateral.
* This is a Morpho vault with Lombard as curator: the institution's money reaches Morpho's borrowers under Lombard's risk rules.
* It needs Lombard to take on the curator role (a commercial and legal decision, see section 7).

## 5. How it is built (vault design v2)

**Where the tokens sit (founder question, 11 Dec 2026).**
* To lend, Aave and Morpho must be able to liquidate, so the collateral has to sit in their contract (Morpho's market contract, Aave's pool), not in a Lombard vault.
* What stays Lombard's is **who owns the position**: it is opened in the name of the borrower's Lombard vault. The protocol credits the collateral to the vault, and only the vault can repay, add or withdraw it.
* The borrower's balance sheet stays in one place, and Lombard can still watch, protect and refinance it. Repaying returns the tokens to the vault.
* "Morpho vaults" are not involved here: they are where lenders deposit. Borrowers use Morpho's markets directly.
* The same holds for Midnight, Aave V4 spokes and Aave Horizon.

* **The vault holds the position.**
  * On Aave or Morpho the borrower is the vault itself, not Lombard.
  * The vault deposits its collateral into the protocol, borrows, and pays the loan to the borrower's chosen address (an exchange deposit address works).
  * The collateral stays the borrower's, and Lombard's keys still cannot take it.
* **Protocol adapters.**
  * Small, separately tested contracts: an Aave V4 spoke adapter and a Morpho market adapter.
  * They translate the vault's "open, add, repay, withdraw" into the protocol's calls.
  * The vault owner chooses each action. Only adapters Lombard has listed can be used.
  * Each adapter is audited before real money.
* **The vault while a protocol loan is open.**
  * Tokens sitting in a protocol position are held by the protocol, so they cannot leave the vault.
  * Withdrawing from the position follows the protocol's own rules (Morpho and Aave refuse a withdrawal that would breach their limit).
  * Lombard's check applies only to Lombard-funded loans.
* **Protection.**
  * The borrower signs a standing instruction: "if the position reaches x%, sell up to y of asset z, at no worse than the oracle price less s%".
  * The vault enforces those limits. Lombard's keeper only triggers it.
* **Monitoring.**
  * The watcher reads protocol positions (Morpho `position()`, Aave V4 spoke accounts) as it reads Lombard loans.
  * Each protocol position counts in the vault's combined view.
* **Refinance contract.**
  * One transaction runs the flash loan, repays the protocol loan, moves the collateral and opens the Lombard loan.
  * It uses Lombard's signed terms like any borrow.

## 6. Order of work

1. **Read-only, every asset, including Midnight's open borrow offers.**
   * Lombard lists every Aave reserve and every Morpho market on each chain where either runs: Ethereum, Base, Arbitrum, BNB Chain and the rest. For each it records the collateral, loan token, LLTV, rate and available liquidity.
   * Each collateral is mapped to a Lombard instrument and price source:
     * crypto is already in Lombard's data;
     * staked and wrapped tokens are priced from their underlying asset plus their own on-chain market;
     * tokenized funds and fixed-yield tokens are priced from their issuer's or the protocol's oracle plus their own liquidity.
   * Assets Lombard has no data for yet are added by the method the founder approved for stocks: test the method on a subset, then apply it to all.
   * Until an asset is qualified, its protocol offer is still shown, with "Lombard's view: not assessed yet". The offer is never hidden.
   * The watcher reads protocol positions on all of them.
   * The Markets screens show the protocol offers (rate, LLTV, available liquidity) next to Lombard's view of each.
   * No contract changes and nothing to audit. This step alone fills the empty Markets screen.
2. **Demand view for institutions** (read-only): aggregated borrowing against every asset on Aave and Morpho, by chain.
3. **Adapters on forks.** Morpho first (simpler, immutable markets), then Aave V4. Tested on copies of Base with the real markets, as for the fork custody tests.
4. **Warnings and protection** for vault positions on the protocols.
5. **Refinancing** from Aave and Morpho to Lombard institutions.
6. **Lombard as a Morpho vault curator** (after the decision in section 7).

Steps 1 and 2 can start now in parallel with the vault work. Steps 3–5 sit on vault design v2.

## 7. Decisions and limits

**Founder mandate, 11 Dec 2026.** Engineering builds everything, through to production. Nothing is marketed or opened to users until legal and compliance approve. Legal review is not an engineering blocker. Real-money deployment still follows the security audit (founder's condition, 10 Dec), and its cost and gas are escalated first.


* **Curator role.** Curating a Morpho vault means Lombard chooses where other people's money is lent. Engineering builds it; whether it is offered is for legal and compliance at go-live.
* **Eligibility.** Aave's Equities Hub and the Coinbase, Ondo and xStocks tokens exclude US persons; Lombard's KYC must enforce the same restriction for those offers.
* **Lombard's revenue on protocol loans.** Neither protocol pays a referral fee today. Lombard can charge for monitoring and protection on protocol-funded loans; refinancing earns the institution's loan.
* **Responsibility.** On an Aave or Morpho loan the protocol's rules decide liquidation, not Lombard's. Lombard's warnings and optional protection reduce the risk but cannot override the protocol. The screens will say so plainly.
* **Real money** only after the security audit, which now includes the adapters and the lender vault. Go-live is decided by legal and compliance.
