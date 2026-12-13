# Lombard Markets: plan

Status: draft for the founder, 10 Dec 2026. Test networks only until a security audit and a legal view are done (see section 8).

## 1. What Lombard Markets is

An open on-chain lending market. Borrowers lock collateral (crypto, stablecoins, tokenized stocks) in a Lombard vault and borrow against it. Institutions publish lending offers and supply the money. Lombard's risk engine sets what can be lent and watches every loan. For crypto, Lombard can liquidate through the vault contract.

It has two parts:

* **Vault.** This is where collateral sits, where lenders' pre-funded money sits, and where Lombard's rights over the collateral are written into code.
* **Trade Zone.** This is where borrow requests meet lending offers.

## 2. Vault

**Recommendation: build the non-custodial smart-contract vault first (path 2).** We can build it ourselves. It is the escrow vault design from the 9 Dec discussion.

The contract has these rules:

* Each borrower has their own vault contract (one per wallet).
* The borrower can always add collateral.
* The borrower can withdraw collateral or swap it only if the Lombard risk check approves the new position. This is the same check as "Change the collateral" in Lombard today, signed by Lombard's key.
* Lombard's key can liquidate only when the loan is past its liquidation level. It can sell only enough to repay the loan and costs. Whatever is left goes back to the borrower.
* Lombard's key can do nothing else. It cannot withdraw collateral to itself or move funds anywhere except the lender's repayment address.

**Partner custodial wallets (path 1: BitGo, Fireblocks, others).** We keep this possible through a "custody adapter": the same lien and liquidation instructions are sent to a custodian's policy engine instead of a contract. We build it only when an institution requires it, because it needs a commercial contract with that custodian.

## 3. Trade Zone

### Lenders (institutions, from Lombard → Markets)

A lender deploys an offer. An offer is:

* one of the lender's existing lending policies;
* the market it applies to;
* the most it will lend in total;
* the loan currency;
* the rate.

It runs in one of two modes:

* **Automatic.** The lender pre-funds the offer in stablecoin, held in a lender liquidity vault. When a borrower opts in and passes the risk check, the contract pays out at once. Money that hasn't been lent can be withdrawn at any time.
* **Approval.** The borrower's request goes to the lender. When the lender approves, the lender's wallet sends the money and the loan opens.

The lender sees the borrow requests that match their offers, with the amount, the collateral and Lombard's assessment.

### Borrowers (markets.\<domain\>)

1. Get a Lombard vault: an address of their own, the same on every EVM chain.
2. Send assets to it from wherever they are held. That includes an exchange that doesn't lend and isn't a Lombard client (a plain withdrawal to the vault address) as well as a self-custody wallet.
3. See the vault's value and Lombard's LTV for it, updated live.
4. See the offers they qualify for, with the rate, the maximum loan, and the margin-call and liquidation levels.
5. Opt in.

The loan is paid to an address the borrower chooses, which can be their exchange deposit address. A borrower never needs a wallet of their own.

**Founder decision, 11 Dec 2026:** borrowers' assets may sit on exchanges that don't lend, so the vault, not the wallet, is where borrowing starts.

**Design consequences** (they replace the pooled collateral of contract v1):

* **One vault contract per borrower.** Its address is deterministic (CREATE2) and identical on every EVM chain. Collateral is never commingled. Rebases and dividends paid in tokens land in the borrower's own vault.
* **Deposits are plain transfers,** so an exchange withdrawal works with no approval step. Only listed assets count toward the vault's value. Anything else can be sent back but is never lent against.
* **Withdrawals and swaps** need the vault owner plus, while a loan is open, Lombard's risk check. They go only to the owner's saved withdrawal addresses.
* **Liquidation** follows the same rules as v1: only past the liquidation level, after an unanswered margin call, or at maturity, and only enough to restore the target. The market contract instructs the vault; Lombard's keys cannot take the assets.
* **Vault owner (founder decision, 11 Dec 2026: both).** By default a passkey smart account owns the vault: the borrower signs in with a passkey, there is no seed phrase, and it is non-custodial. A borrower who has a wallet can use that instead. To the contract both are just an owner address. Lombard never holds the borrower's key.
* **One vault, two addresses (founder, 11 Dec 2026).** Each borrower's vault has an EVM address, the same on every EVM chain, and a Solana address. Wrapped bitcoin (cbBTC, WBTC) is supported. It is a token on those chains, so it goes to one of the same two addresses and needs no third address. Native BTC on the Bitcoin network would need a third address and a different custody model (a multisig script or a custody partner). It is out of scope until there is demand. Wrapped bitcoin carries its custodian's risk (Coinbase for cbBTC, BitGo for WBTC), which qualification counts, as it does an issuer's for tokenized stocks.
* **Chain matching:** a vault holds tokens on one chain, so the screen shows which networks each token can be sent on, warning against sending on the wrong network. Exchanges may ask for travel-rule details for a withdrawal to a contract address.

### Proposed defaults (change any)

* One lender per loan at first. Several lenders funding one request comes later.
* Collateral is locked when the borrower opts in. If an approval-mode lender declines, or doesn't answer within 24 hours, the collateral is released.
* An offer's LTV can be stricter than Lombard's qualified level but never looser. Instruments that are only provisional are shown as provisional.

## 4. Front end

* **Lombard sign-in page.** An "Access Markets" button leads to markets.\<domain\>.
* **Institution menu.** A new "Markets" item, showing the lender's offers, liquidity and the borrow requests that match.
* **Logo inside Markets.** The Lombard logo with a superscript "MARKETS" in the blue accent colour.
* **The public preview** gets a Markets demo with sample offers and requests.

## 5. Tokenized stocks: what to qualify, and the data it needs

A tokenized stock's price follows the stock, because the issuer creates and redeems tokens against real shares. Its liquidity is not the stock's, which matters most when Lombard has to sell:

1. **Where Lombard can sell.** A liquidation sells the token on-chain or on a crypto exchange, not on Nasdaq. Token order books are much thinner than the stock's. Redeeming with the issuer is usually only open to approved participants.
2. **Weekends and nights.** Tokens trade 24/7 but the stock doesn't. Outside US market hours, nothing ties the token's price to a live stock price. The token can move away from the stock, and gaps appear at the Monday open.
3. **What the holder legally owns.** This differs by issuer: a tracker certificate backed 1:1 by shares (xStocks), a total-return claim (Ondo Global Markets), or a debt security with no rights in the share (Robinhood Stock Tokens). The issuer itself becomes a risk.
4. **Whether a contract vault may hold it.** Some tokens restrict who can hold or transfer them. Each issuer has to be checked.

**What the qualification study measures:**

* The token's premium or discount to the stock, during market hours and outside them.
* How much can be sold within an hour without moving the price more than a set amount. This uses on-chain pools and exchange order books.
* The stock's own risk, which Lombard already models for US shares.

**Data**

* **The stock.** Alpaca SIP, which we already have.
* **The token.**
  * Exchange data (Kraken, Bybit).
  * On-chain supply and DEX pools on each issuer's chains.
  * Issuer pages for the legal terms and who may redeem.
* **A paid feed** (Kaiko, Amberdata or Coin Metrics) only if the free data proves too thin. The cost will be escalated first.

**Which issuers first.** By value held on 10 Dec 2026, the largest issuers were:

* bStocks;
* xStocks;
* Ondo Global Markets;
* Robinhood Stock Tokens, which launched worldwide in July 2026 on Robinhood Chain.

**Recommended start: xStocks and Ondo Global Markets.** xStocks trade on Kraken, whose public data Lombard already reads, and Ondo is the largest asset-backed catalogue. bStocks and Robinhood follow once their transfer rules have been checked.

## 6. Build order

1. **Front-end shell.** Markets navigation, the logo, the Access Markets button, a preview demo with sample data.
2. **Vault and offer contracts on a test network**:
   * the borrower vault;
   * the lender liquidity vault;
   * the offer book;
   * the risk-check signature;
   * contract-driven liquidation;
   * full tests, including attempts to misuse Lombard's key.
3. **Lombard back end.**
   * Offers and requests in the API.
   * The risk check signs approved positions.
   * Monitoring watches vault positions and triggers liquidation in the test environment.
4. **Tokenized-stock data study** (section 5). It runs alongside steps 1–3. The result decides which tokens are qualified, provisional or excluded.
5. **Before any real money.** An external security audit of the contracts (cost escalated before committing) and a legal view.

## 7. Founder decisions (10 Dec 2026)

1. **First blockchain:** chosen after the tokenized-stock study shows where the selected tokens trade most.
2. **Who can borrow:** anyone with a wallet, after KYC. Lombard records a verification for the wallet before its first borrow request. Which KYC provider is a later decision.
3. **Loan currencies:** USDC, USDT and cNGN (naira stablecoin). A cNGN loan against dollar-priced collateral is a naira loan on crypto or US-share collateral, which is already approved. The cNGN/USD rate and cNGN's own liquidity become data inputs.
4. **Domain:** the founder buys it (Go54 or Namecheap). Lombard then provides the DNS records for Lombard and markets.\<domain\>.

## 7a. Chain study result (11 Dec 2026)

Data-sources run 48779014367, top 60 tokens by 24h volume across every CoinGecko tokenized-stock category. Rootstock-ecosystem tokens (LINK, USDT0, RIF) are excluded because they are not stocks.

| Venue | On-chain 24h volume | Tokens over $0.1M | Issuer |
|---|---|---|---|
| Base | $160.1M | 13 | Coinbase Tokenized Stocks (B20, 1:1 shares at Alpaca) |
| Robinhood Chain | $73.8M | 6 | Robinhood Stock Tokens (ERC-20 debt securities) |
| Solana | $36.7M | 11 | xStocks, Backpack |
| BNB Chain | $34.3M | 13 | bStocks (BEP-20, 1:1 shares) |
| Ethereum, Arbitrum | ≈ $0 | 0 | |
| Centralised exchanges | $579.7M | 43 | mostly bStocks and Remora |

Recommended order (all EVM chains run the same LombardMarket contract):

1. **Base.** Most on-chain liquidity. Holding and secondary trading are permissionless, with only a blocklist policy (a blocked sender or receiver reverts). Chainlink NAV feeds exist for some stocks; they follow US hours and hold their last value off-hours, so Lombard's watcher prices outside those hours.
2. **Robinhood Chain.** Plain ERC-20, a Chainlink feed per token, permissionless L2. These are economic exposure only (no shareholder rights). That counts against them in qualification.
3. **BNB Chain.** Large exchange volume but thin on-chain volume. The tokens carry embedded transfer restrictions and a freeze capability.
4. **Solana.** A separate program, later.

Before deployment, check on test networks that each issuer's transfer policy lets the vault contract receive tokens.

## 7b. Can the contract hold real tokens? (fork custody, 11 Dec 2026)

`contracts/test/ForkCustody.t.sol` runs on copies (forks) of the live chains, using a real holder's tokens. The workflow is "Lombard Markets fork custody". For each token it tests three things: deposit into the market contract, return when the loan is repaid, and a liquidation sale through the adapter.

| Issuer | Chain | Tokens tested | Result |
|---|---|---|---|
| Coinbase Tokenized Stocks | Base | NVDAc, AAPLc | Pass |
| bStocks | BNB Chain | NVDAb, TSLAb | Pass |
| Ondo Global Markets | BNB Chain, Ethereum | GOOGLon, NVDAon | Pass |
| xStocks | Ethereum, BNB Chain | NVDAx | Pass after a contract fix |
| Robinhood Stock Tokens | Robinhood Chain | NVDA, SPY | Not run: the public RPCs refuse GitHub's servers (HTTP 403). The docs describe them as plain ERC-20. |

The contract fix: xStocks deliver one unit less than the amount sent, and their balances follow a multiplier. The contract now credits each loan with what actually arrived and holds collateral as shares of its balance. Dividends paid in tokens therefore go to the borrower. Pre-funded offer money is never counted as collateral.

Founder decision, 11 Dec 2026: **support Solana and Ondo.**

* **Ondo** runs on Ethereum, BNB Chain and Solana. The EVM contract already holds it (see above).
* **Solana** needs its own program, which ports the same rules. xStocks on Solana use Token-2022 with a permanent delegate (the issuer can move or burn any balance) and a pause switch. Qualification must count that issuer power.

## 7c. How collateral is sold in a liquidation (11 Dec 2026)

**Built.** The contract decides when a sale is allowed and how much may be sold: only past the liquidation level, after an unanswered call, or at maturity, and only enough to restore the target. Every sale goes through an allow-listed **swap adapter** and must return at least the oracle value less the asset's slippage limit, or it reverts. Proceeds go to the lender up to the debt, and the rest goes back to the borrower. Tested with stand-in adapters, and on forks with the real tokens sent to an adapter.

**Not built yet: the adapters that actually sell.** One route per asset, chosen by where it can be sold:

1. **On-chain pools.** Where on-chain liquidity is deep enough: Coinbase tokens on Base (Aerodrome, Uniswap), Robinhood tokens on Robinhood Chain, xStocks on Solana, crypto and stablecoins everywhere. The contract sells directly; no exchange account is involved.
2. **Professional buyers (request for quote).** Where most trading is on exchanges (bStocks on Binance; Ondo and xStocks on Kraken and Bybit):
   * market makers quote a price for the tokens being sold;
   * the adapter takes the best signed quote and settles on-chain in one transaction, tokens against stablecoins;
   * the contract's minimum price still applies;
   * the buyer hedges or sells on its exchange.
   This is how DeFi protocols sell collateral that trades mostly off-chain, and Lombard never needs an exchange account or custody.
3. **Issuer redemption.** Where the issuer redeems tokens for cash for approved participants (Ondo, Coinbase, Robinhood under their own conditions), once Lombard or a partner is onboarded with the issuer.

The custodial route (BitGo and similar, path 1 in section 2) remains possible for institutions that need it.

Each asset's time-to-cash and liquidation level already depend on how much can be sold within an hour. The routes above make that real, and qualification will use each asset's actual route.

## 7d. What is built (11 Dec 2026, evening)

Everything below runs on Robinhood Chain testnet with test tokens. Nothing moves real money. The external security audit and legal view still come first.

| Part | State | Where |
|---|---|---|
| Borrower vault (one per borrower; the address is known before the vault exists) | Deployed; tests pass | `contracts/src/v2/`, factory `0x0B07…2c45`, market `0x4CB5…70c4` |
| Lombard-signed terms, priced from what the vault actually holds | Live in the API | `/markets/v1/terms` (risk signer key in Secret Manager) |
| Partial withdrawal while a loan is open (to saved addresses, after Lombard's check) | Contract and API built | `withdrawCollateral`, `/markets/v1/withdrawals` |
| Keeper in the live watcher: pushes prices on-chain (0.5% move or 6 hours), margin calls, sales | Live. Its RPC calls were refused until 21:45 UTC (the test network's RPC refuses Python's default user agent); fixed. Prices are pushed while US stocks trade; on-chain prices stay valid 4 days | `app/onchain/keeper.py` |
| First on-chain loan | Done: 200 tUSD against 2 TSLA + 2 AMZN, tx `0xf7a3…df37`; terms signed up to 74.4% LTV, call 89.7%, sale 92.55% | v1 market |
| First vault loan (collateral stays in the borrower's vault) | Done: 100 tUSD against the vault's 2 PLTR + 2 NFLX ($483.44 read on-chain), tx `0x67f8…bdb3`; LTV 21.05%, call 89.21%, sale 91.13% | v2 market |
| Sales through public pools (Uniswap; Aerodrome Slipstream uses the same router shape) | Built; proven on a fork of Base (1 WETH sold for about 1,440 USDC through the real router) | `PoolAdapter` |
| Sales to market makers at a firm, signed price (RFQ) | Built; deployed on the test network with the keeper as test market maker | `QuoteAdapter` `0x2f05…1ff5` |
| Best route chosen automatically; the contract refuses any sale below its price floor | Built | `keeper.routes` |
| Institution liquidity vault (only the institution withdraws; Lombard allocates within the institution's caps, max LTV, max term and approved collateral/oracle pairs) | Deployed with 1M tUSD; offer 1 lends 600k | `LiquidityVault` `0xfEF2…6fb1` |
| Liquidity vault lending through Morpho Blue | Proven on a fork of Base: 10,000 USDC supplied in the vault's name to the live cbBTC/USDC market (86% LLTV), 10,001.05 back a day later | `supplyMorpho`, `ForkLiquidity.t.sol` |
| Liquidity vault lending to DeFi borrowers on Morpho Midnight | Contract built and unit-tested against a stand-in; **not yet run against the live Midnight contract** (needs a takeable offer with its ratifier proof from Morpho's API) | `lendMidnight` |
| Allocator: keeps each liquidity vault's Lombard offer funded from its idle money | Live (keeper) | `keeper.allocate` |
| Borrower page: real wallet, vault, live offers, borrow, the loan and its levels, repay | Built; deploying | `markets.html` |
| Aave and Morpho offers next to Lombard's lenders; DeFi borrowers' requests for institutions | Live feed built; deploying. Lombard's view: not assessed yet | `/markets/v1/defi/*` |
| Issuer redemption (third sale route) | Not built | needs each issuer's terms |
| Solana vault (the borrower's Solana address; SPL and Token-2022; owner withdrawals to saved addresses; the market can only pledge and release) | Built; native tests pass | `solana/lombard-vault` |
| Solana loans: funded offers, borrow with Lombard's Ed25519-signed terms (bound to the vault's holdings; nonce used once), vault pledged while open, repay to the lender | Built; native tests pass | `solana/lombard-market` |
| Solana on devnet | Deployed and set up: vault program `HVGMqb…jVD`, loan program `2MLx4m…E1X`; the vault program trusts only the loan program, the loan program trusts Lombard's Ed25519 signer `H11UB3…1czH` | `infra/markets/testnet.json` |
| Solana test setup | tUSD, test TSLA and NVDA on Token-2022, the deployer's Solana vault holding 2 of each, a 500k tUSD offer | `solana/scripts/devnet_tokens.py` |
| The API prices a Solana vault and Lombard's Ed25519 signer signs the terms (bytes checked against the program in Rust) | Live | `app/onchain/solana.py` |
| First Solana loan | Done on devnet: the vault's 2 TSLA + 2 NVDA (Token-2022) valued $953.40, terms up to $636.20 (call 85.8%, sale 88.7%); 100 tUSD borrowed (tx `3dKe9Q…AUw`), the vault pledged; repaid (tx `4nFdaG…CHL9`), the vault released and the loan closed | `solana/scripts/devnet_loan.py` |
| The vault's Solana address and holdings on the borrower page (Solana wallet) | Live | `markets-app.js` |
| Solana prices, margin calls and sales: keeper-pushed prices (stale after 4 days), margin calls with the offer's cure window, sales to a co-signing market maker (floor: Lombard's price less the token's slippage; ceiling: back to target) | Built, 11 tests; on devnet; drilled: prices lowered to 55% on purpose, the keeper code margin-called and sold 2 TSLA for 382.17 tUSD, debt 500 to 117.83 | `solana/lombard-market`, `app/onchain/solana_keeper.py` |
| Solana keeper in the live watcher | Deployed with its own key; pushes prices while US stocks trade | watcher |
| Solana borrowing from the page | Live: the API builds the whole transaction (1,125 of 1,232 bytes), the wallet signs; Lombard signs the terms' SHA-256 inline, so wallets may add their own instructions. Proven with the same transactions from a script | `markets-app.js`, `/markets/v1/solana/*` |
| Aave V4 Equities Hub source | Not built | the v3 API does not include it |

### Added 12 Dec 2026

| Part | State | Where |
|---|---|---|
| Withdrawals while a loan is open: Solana (Lombard-signed withdrawal, LTV re-checked by the program) and EVM, from the API and the page, to saved addresses only | Built; Rust and Solidity tests; encodings cross-checked against Python | `WithdrawCollateral`, `/markets/v1/withdrawals` |
| Solana setup instructions accept only the program's upgrade authority | Built; devnet programs upgraded | `check_upgrade_authority` |
| Institution side through the API: liquidity vault per institution (same address known before creation), deposit, rules, offers funded from the vault or the wallet, approving or refusing requests | Done on the test network: vault `0xB594…47eb` created, 10k funded, rules set, 5k lent from it; request 0 approved and paid; loan 1 opened and repaid | `LiquidityVaultFactory` `0x737b…bb5b`, `app/onchain/lender.py` |
| Institution page: borrow requests, offers, liquidity vault, DeFi borrowers, Solana | Built; deploying | `views/markets.js` |
| Market-maker quotes (RFQ): the keeper asks makers for firm, signed prices and picks the best route | Built; specification for makers written | `keeper.maker_quotes`, `LOMBARD_MARKETS_RFQ.md` |
| One-click conversion inside a liquidity vault (no worst-price setting asked of the user: the floor comes from Lombard's price) | Built; proven on a fork of Ethereum: 10,000 USDC to 10,003.31 USDT through Uniswap | `Swapper`, `LiquidityVault.convert` |
| Borrower's vault borrowing on Morpho and Aave (only protocols on Lombard's list; not collateral pledged to Lombard; money only to saved addresses) | Built; proven on forks: 20,000 USDC borrowed on Morpho (Base); Aave supply, borrow 500, repay, withdraw (Aave keeps 1–2 wei on the round trip) | `LombardVault`, `ForkVaultDefi.t.sol` |
| Refinancing in one transaction with a Morpho flash loan, both ways | Proven on a fork of Base: Morpho to Lombard (Lombard debt 20,001), then Lombard to Morpho (Lombard debt 20,006.48 repaid) | `refinanceMorphoToLombard`, `refinanceLombardToMorpho` |
| Refinancing from the API and page: terms count the vault's collateral in Morpho (read on-chain), debt read from Morpho with a 0.1% margin | Built; deploying | `/markets/v1/vaults/{network}/{owner}/defi`, `/morpho-position` |
| Allocator puts a liquidity vault's idle money into the Morpho market the institution allowed (above the reserve, within its cap) and brings it back when the Lombard offer runs low | Built; tests | `keeper.allocate_defi` |
| Lombard-curated Morpho vault (Lombard creates it, is curator, caps markets whose collateral it assesses) | Proven on a fork of Ethereum with Morpho's own vault factory: a 100,000 USDC deposit went into the capped cbBTC/USDC market, 100,051.08 redeemed a week later | `ForkCurated.t.sol` |
| Lombard's view next to Aave and Morpho markets (its own limit beside theirs where it covers the collateral) | Live (13 Dec): BTC, ETH, SOL and AAVE assessed, e.g. "Lombard would lend up to 53% (margin call at 77%); this market liquidates at 86%". Tokenized funds the engine doesn't cover show "not assessed". Fixed on the way: the job now carries each collateral's recent prices and its own market's date | `markets_view` job, `/defi/views` |
| Pool depth where tokenized stocks trade | Measured: Base NVDA (Aerodrome) $4.48M; Solana xStocks (Raydium CLMM) $1.9–2.4M; Robinhood NVDA/USDG $1.56M; bStocks/USDT $1.1–1.6M; Ondo and EVM xStocks thin | `research/markets/pool_routes.py` |
| Solana conversion route (Jupiter) | Not built: Jupiter's current API needs version-0 transactions with lookup tables, and devnet has no stock liquidity to test it | — |
| Solana withdrawal while a loan is open, and the Solana lender flow, through the deployed API | Done on devnet (13 Dec): Lombard re-priced what would remain ($778.82, LTV 12.8%) and signed; 0.5 TSLA released with the loan open; repaid and restored. A 1,000 tUSD offer posted, listed and emptied. Fixed on the way: the API now creates the owner's token account first | `solana/scripts/devnet_loan.py` |
| Passkey owners | Proven on a fork of Base: a Coinbase Smart Wallet owned only by a passkey owns a vault, borrows with Lombard's terms, repays and withdraws. The page connects browser wallets; a passkey wallet connects only where Coinbase's Smart Wallet supports the chain (not Robinhood Chain testnet) | `ForkPasskey.t.sol` |
| Fork custody, vault version: each real tokenized stock goes into the holder's own vault, backs a loan, comes back partly while it is open, then fully after repayment; or is sold from the vault | Pass for every token found: Coinbase AAPL and NVDA (Base), Ondo GOOGL (BNB, Ethereum) and NVDA (Ethereum), bStocks NVDA and TSLA (BNB), xStocks NVDA (BNB, Ethereum). Robinhood Chain mainnet skipped: its public RPCs refuse requests | `ForkCustodyV2.t.sol` |
| Same vault address on every chain | Proven on forks: the factory through the standard CREATE2 deployer is `0x2292…0EB8` and the test owner's vault `0xdBe9…3740` on Base, Ethereum and Robinhood Chain testnet alike; the v2 deploy script now uses it | `ForkSameAddress.t.sol` |
| Wrapped BTC as collateral | Listed on the test vault market: tWBTC (8 decimals) `0x66B9…9210`, oracle `0x337C…9940`, priced at BTC by the keeper (live crypto quotes or Coinbase's ticker); 0.05 in the demo vault | `DeployAssetTestnet.s.sol` |
| Per-institution sanctions screening | Live: each lending address turns it on or off with a signed message (no gas); when on, Lombard checks the borrower against the Chainalysis sanctions oracle before signing terms and signs nothing if the check can't be made. Solana borrowers can't be screened on-chain yet | `screening.py`, migration 25 |
| Dollars between chains with the issuers' routes (no bridge of our own) | Built; proven on a fork of Ethereum exactly as the API encodes the calls: CCTP burned 1,000 USDC for Base; USDT0 sent 1,000 USDT to Arbitrum one for one (LayerZero fee 0.0000157 ETH, paid as quoted). The API routes stay closed until launch | `bridges.py`, `ForkBridges.t.sol` |
| Risk signers in Cloud KMS | Code path built and tested (secp256k1 brought to low-s with its recovery id; Ed25519 for Solana); not switched on (a founder decision on cost; switching means telling each market contract the new signer) | `kms_signer.py` |
| Real Solana stock tokens in the Solana vault | Checked on mainnet: xStocks (TSLAx, NVDAx, SPYx, AAPLx) and Ondo (TSLAon, NVDAon, SPYon) can be held (their transfer hook is unset and new accounts are not frozen). Risks to disclose: xStocks has a permanent delegate (the issuer can move tokens out of any vault); both issuers can freeze and pause. Both use a scaled UI amount (e.g. NVDAx 1.0017 shares per unit): valuations and pushed prices now apply it | `research/markets/solana_mints.py` |

## 8. Limits that still apply

* Test networks only until the security audit and legal view.
* No AI agent or pipeline authorises model promotion. Instruments stay provisional until their evidence passes.
* Cross-currency lending rules remain as already approved.
