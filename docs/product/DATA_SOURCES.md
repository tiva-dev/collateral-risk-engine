# Data sources

*9 December 2026. Implemented: `app/product/datasources.py` (migration 22), `app/historical_data/crypto_venues.py`,
`app/historical_data/fx_sources.py`. Study: `docs/research/DATA_SOURCE_STUDY_20261209.md`.*

## Principle

Lombard has a **default source** for each market and data type, shared by every institution. Any
institution can replace it for its own account with:

- **its own data** (`client`), pushed through the API and used only for that institution; or
- **one venue's data** that Lombard collects (`venue:<name>`, for example `venue:coinbase`).

Each choice has a **fallback** setting. With fallback on, Lombard's data fills anything the chosen
source lacks. With fallback off, a missing value stays missing, and the engine says it is missing
instead of substituting.

Every value read carries its source (`client:<feed>`, the venue's name, or Lombard's provider). Changes
of source are append-only and audited, so the source behind any past assessment can be reconstructed.
An institution's own data is stored per institution under row-level security.

## Where loan valuations come from (10 Dec 2026)

Lombard values loans from its own price store. Every scheduled ingestion run writes into it the
daily prices of every eligible instrument (14 NGX, 11 US, 13 crypto) and of every instrument held
in a loan: US bars every 15 minutes during the day (today's bar is revised as the session goes on),
NGX bars after each close plus today's prices from NGNMarket's stream during the session, crypto
bars daily. Lombard's current session (a live institution's date) is the latest session that at
least half of a market's eligible instruments have. Before 10 December, scheduled prices reached
only the platform's own table, so loans were valued as of 25 November 2026, the examined
dataset's last session.

### Every NGX-listed company (10 Dec 2026)

Founder's decision: the method tested on a subset of stocks is applied to every stock with data.
There is no separate study for each stock.

* **The NGX dataset** (ngx-753361f5cbc2bb22) holds 151 of the 152 companies on NGNMarket's list.
  * The 15 instruments already in it are kept unchanged byte for byte, so their results do not change.
  * The other 136 were added with the history that NGNMarket's Hobby plan returns: about two years, cut at 25 Nov 2026.
  * DANGREF has no price history yet.
* **Every valuation runs the automatic data checks** (rc2-eligibility):
  * enough sessions;
  * recent prices;
  * reported volume.

  A stock that fails a check is not lent against on that day. Thinly traded stocks get small limits, because the method sizes a loan by how much can be sold in time.
* **A decision on an added stock says "method applied"**, not "tested". It names the stocks concerned.
* **NGX prices for every listed company** come from NGNMarket's company list. One call returns 50 companies. The list is read:
  * every 30 minutes during the session;
  * twice after the close.

  That is about 45 calls a day, within the Hobby plan's 10,000 a month. The REST history call runs once after the close, for the 14 original stocks and any stock held in a loan. The price stream covers held stocks, up to 30 of them.
* **Lombard's current session** is a session that at least half the instruments the feed actually prices have reached. Many small NGX stocks don't trade every day.

### US: every listed stock and ETF (10 Dec 2026)

* **The US dataset** (us-86aebc0b05a096b7) is stored one file per instrument and read only when an instrument is valued.
  * 13,225 tradable stocks and ETFs are listed on NASDAQ, NYSE, NYSE Arca, Cboe BZX and NYSE American. The original 11 are unchanged, 13,141 were added, and 73 had no bars before the boundary.
  * The added history comes from Alpaca's SIP daily bars since 2018: traded prices for valuation, adjusted prices for returns.
  * An instrument counts as an ETF when Alpaca's name says ETF or ETN.
* **Live prices are not stored for every stock.** The founder decided this on 10 Dec. When a portfolio brings a stock that has no recent bar, Lombard fetches that stock's recent bars at that moment. Pledged stocks are priced by the scheduled feeds and by the live watcher.
* **Ticker collisions.** Some added tickers repeat a symbol from another market. For example, US "BTC" and "ETH" are Grayscale's trusts. In multi-market collateral, the holding's given market decides. Without one, the symbol goes to the market whose original instrument it is.

### Live watcher (built 10 Dec 2026; not yet switched on)

`app.platform.watcher` follows every pledged asset on the markets' live streams:

* Coinbase's ticker and order book;
* Alpaca's trades and quotes. IEX covers 30 symbols on the free plan; the SIP feed needs Algo Trader Plus.
* NGNMarket's prices.

It re-checks a loan at once in two cases:

* the collateral's value has fallen 1% since the loan's last check;
* a pledged coin's order book has thinned to under 40% of its recent depth within 2% of the price.

It is an always-on service, costing about USD 50 a month on staging. It waits for the founder's approval.

## Lombard's defaults

| Market / data | Default | Cost | Notes |
|---|---|---|---|
| US prices, quotes | Alpaca | free (IEX); $99/month for every US exchange (optional) | The upgrade adds consolidated real-time quotes. History does not need it |
| NGX prices | NGNMarket: daily history (REST) after each close; **today's prices from its stream** (WebSocket prices channel) during the session (from 10 Dec) | existing subscription | NGNMarket refreshes NGX prices about every 20 minutes. It carries no bid/ask or order book: those need NGX's real-time feed through a licensed vendor |
| Crypto prices and volume | **Coinbase Exchange** public candles (from 9 Dec) | free, no account | Identical to the Alpha Vantage series it replaces, without the 25-a-day limit |
| Stablecoins | USDT: **Coinbase Exchange** daily candles from May 2021. USDC (from 2021, through its March 2023 de-peg) and USDG (from August 2025): **Bitstamp**. OUSD (Open USD, from 30 September 2026): **Kraken** | free, no account | All provisional (docs/research/STABLECOIN_DEPEG_RESULT_20261210.md). OUSD has too little history for the data contract yet |
| Crypto live quotes | Alpaca (Coinbase quotes stored as `venue:coinbase`) | free | Alpaca's key also reaches Kraken's feed (locations `us-1`, `eu-1`) |
| Exchange rates | **CBN NFEM** (official USD/NGN), CBN central rates, ECB reference rates | free, no account | Alpha Vantage FX_DAILY is a cross-check (existing key) |

The source preference for exchange rates is CBN NFEM, then CBN central, then ECB, then Alpha Vantage.
A rate is used only within 7 days of the date asked. A pair that nobody publishes is crossed through
one pivot currency (EUR, NGN or USD), and the answer says so.

## API

| Call | Who | What |
|---|---|---|
| `GET /product/data-sources` | any member | The institution's choice per market and data type, with Lombard's default |
| `PUT /product/data-sources` | approver | Choose `lombard`, `client` or `venue:<name>`, with fallback on or off. Loans in that market are reassessed at the next tick |
| `POST /product/data-sources/bars`, `/quotes`, `/fx` | operator | The institution's own prices, live quotes or exchange rates (its account only) |
| `GET /product/fx?base=&quote=&on=` | any member | A rate from the institution's chosen source, with its source and date |
| `POST /admin/product/market-data/fx` | operations | Lombard's rates (the ingestion job writes these three times a day) |

## New markets (London, Johannesburg and others): designed, not yet built

Connecting a data source for a market Lombard already supports takes effect immediately. A new
market is different, because lending against it needs more than prices:

1. **Market profile:** trading calendar, settlement cycle, currency, price limits, and the
   execution assumptions (participation, fees).
2. **History:** at least two years of daily prices and volume for the instruments to be accepted,
   from the institution's source.
3. **Automated qualification:** data-quality checks, then the same calibration and backtest gates
   the existing markets passed (volatility and time-to-cash calibration on that market's history).
4. **Human approval:** enabling lending on a new market is a model promotion. It needs a person's
   approval (the institution's risk officer and Tiva). No automated step may promote it alone.

Until then, the market is available for that institution in **monitoring-only** mode: valuation and
alerts, with no new loans. Steps 1 to 3 can be automated as an onboarding job running on the
institution's own data, so a well-supplied market qualifies in about a day.

## Terms of use

Coinbase and Kraken public market data, and the CBN and ECB rates, are free to use. Each has terms:

- Coinbase: Market Data Terms of Use.
- Kraken: its API terms.
- CBN: reuse with attribution.
- ECB: free reuse with attribution.

Lombard uses this data in its own risk calculations and shows derived values. It does not resell or
redistribute raw feeds. **Someone should review the commercial-use clauses before general
availability.**
