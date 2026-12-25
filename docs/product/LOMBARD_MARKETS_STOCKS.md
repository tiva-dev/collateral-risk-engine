# Lombard Markets: every tokenized stock

Founder decision, 23 December 2026: Lombard lends against any tokenized stock, from any issuer, on any network. The loans come from Aave and Morpho.

Test networks only so far. Reviewed by AI agents on 25 December 2026, not audited by an outside firm.

## Which tokens count

`app/onchain/stocks.py` keeps the list. It reads CoinGecko's tokenized-stock categories, which cover:

- the broad tokenized-stock category;
- xStocks;
- Robinhood Chain stocks;
- Ondo Global Markets;
- tokenized ETFs;
- bStocks;
- Dinari dShares.

It joins those with every coin's contract addresses, then maps each token to the US stock it tracks. Issuers name their tokens differently, so these all count as NVIDIA: NVDAx, NVDAon, XNVDA, Robinhood's NVDA and NVDA.d.

Every match is checked against Alpaca's list of active US stocks. That check is what stops a token like XRP from being read as a stock. A token whose stock can't be identified is listed but not lent against until someone maps it.

The list is served at `GET /markets/v1/stocks` and refreshed daily.

## Where the loan comes from

`GET /markets/v1/stocks/{symbol}/markets` lists, for one stock:

- the Aave and Morpho markets that already accept it, including Aave V4's Equities Hub;
- the Morpho markets Lombard has opened for it.

`POST /markets/v1/vaults/{network}/{owner}/borrow-stock` then builds the borrower's two vault transactions. The first puts the stock into the market; the second borrows. Both act in the vault's name, and the loan goes to a saved address. If no market is chosen, it picks the deepest dollar market that takes the token.

## Opening a market where none exists

Morpho Blue lets anyone open a market for any token with any price feed. The interest model and the liquidation LTV must be ones Morpho's governance has enabled.

`StockMarkets` opens one market per tokenized stock and loan token on each network. It uses the most independent price available, in this order:

1. **A Chainlink price feed for the token itself** (`openWithOracle`), wrapped by Morpho's Chainlink oracle. A feed for the share behind the token is not enough: a token is worth its share times a multiplier that changes with splits and dividends.
2. **Lombard's own feed** (`StockPriceFeed` through `open`), on test networks only. Anyone may liquidate on Morpho, so whoever stole the one key that sets this price could profit from it. On a main network `StockMarkets` is deployed without this option.

A stock token with no Chainlink feed of its own can still back a loan from Lombard's own market, where only Lombard's keeper calls and sells, and only when the price on chain agrees with the live one it reads itself.

**Tokens whose balances change by themselves** (xStocks, for a split or a dividend) must be wrapped before they go into Morpho. Morpho records the amount supplied, so whatever a rebase adds would belong to nobody. Lombard's price updater refuses a token that is marked as rebasing, and on a main network one where nobody has said how it follows its share.

**Before a split**, pause the feed (`pause`, by the price key or the owner). The owner's next price ends the pause. If nobody does, the updater refuses to push a price more than half away from the last one and reports it.

Chainlink Data Streams is not used: it needs a paid subscription. The contract written for it was removed on 25 December 2026, because it took a closed market's price for a fresh one.

Only the owner opens or retires a market.

Opening a market lends nothing. Lenders' money reaches it through Lombard's lender vaults (`LiquidityVault.supplyMorpho`) or Morpho vaults.

## What this can't create

- **Lenders' money.** A newly opened market lends only once money is in it.
- **A way to sell the token on its network.** Liquidations need one.
- **Aave listings.** Aave accepts only what its governance lists.
- **Lending to US persons.** Lombard checks each issuer's restrictions, which apply to the borrower. For example, xStocks are not offered in the US.

## Test network

The `stocks-testnet` workflow action sets up the whole path on one test network:

- deploys Lombard's own Morpho Blue instance (morpho-org/morpho-blue v1.0.0; its BUSL-1.1 licence allows non-production use) with a fixed-rate interest model;
- opens markets for the test stocks and for issuer-style tokens (NVDAx, METAon, SPYx);
- supplies lender liquidity;
- has the deployer's vault borrow against TSLA.

`record_stocks.py` writes the markets into the network record. The Markets page then shows them beside Aave's and Morpho's, marked as opened by Lombard.
