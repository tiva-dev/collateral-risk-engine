# Data-source study (9 December 2026)

*Run 48269279056 (commit a1705a0). Crypto window: the 90 days to 25 November 2026. Order books and
quotes taken on 9 December 2026. Research only.*

## 1. Alpha Vantage's crypto data is Coinbase's

For all 12 instruments, Alpha Vantage's daily crypto volume equals Coinbase Exchange's to the unit,
and the closes match exactly. Alpha Vantage relays Coinbase. So **moving to Coinbase directly changes
no number**. It removes the 25-requests-a-day limit and gives history from 2015 (BTC) and real-time
data.

## 2. Liquidity by source (median daily USD volume, and days to sell $2.5m at 10% of volume)

| | Coinbase (= Alpha Vantage) | Kraken | Both | Alpaca's venue | Days: Coinbase | Days: both | Days: Alpaca |
|---|---|---|---|---|---|---|---|
| BTC | $537m | $202m | $738m | $0.13m | 0.05 | 0.03 | 190 |
| ETH | $240m | $66m | $306m | $0.04m | 0.10 | 0.08 | 610 |
| SOL | $84m | $32m | $117m | $0.03m | 0.30 | 0.21 | 939 |
| XRP | $97m | $38m | $135m | $0.03m | 0.26 | 0.18 | 946 |
| DOGE | $9.5m | $4.7m | $14.2m | <$0.01m | 2.6 | 1.8 | 7,343 |
| LTC | $7.4m | $3.6m | $11.0m | <$0.01m | 3.4 | 2.3 | 10,034 |
| BCH | $2.7m | $1.0m | $3.7m | <$0.01m | 9.2 | 6.8 | 10,373 |
| LINK | $11.0m | $4.1m | $15.1m | $0.01m | 2.3 | 1.7 | 3,798 |
| AVAX | $5.7m | $2.9m | $8.6m | $0.01m | 4.4 | 2.9 | 4,840 |
| DOT | $2.6m | $1.1m | $3.7m | <$0.01m | 9.8 | 6.8 | 5,282 |
| UNI | $10.7m | $4.2m | $14.9m | $0.01m | 2.4 | 1.7 | 3,864 |
| AAVE | $4.1m | $1.9m | $6.0m | <$0.01m | 6.2 | 4.2 | 8,035 |

Adding Kraken to Coinbase raises measured liquidity by about 25% to 50% and shortens selling times
accordingly.

**Not adopted yet.** Combined venue volume would change the engine's time-to-cash estimates. That
needs the time-to-cash calibration re-run first, under the rule that no change ships until it is
shown to be better.

## 3. Order books: selling at once is expensive outside BTC and ETH

Cost of selling $1m at once against the visible bid side, in bps from the mid:

| | BTC | ETH | SOL | XRP | DOGE | LTC | LINK | UNI | AAVE | AVAX | BCH, DOT |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Coinbase | 4 | 10 | 17 | 23 | 879 | 1,179 | 196 | 375 | 1,055 | book too thin | book too thin |
| Kraken | 3 | 6 | 9 | 14 | 116 | 94 | 46 | book too thin | 1,556 | 552 | book too thin |

Bid depth within 0.5% of the mid: BTC $5m (Coinbase) and $11m (Kraken); most alts $0.1m to $0.6m.

This supports the engine's approach of selling over sessions within a participation cap rather than
at once. The books are a direct measurement of market impact. A next step is to check the engine's
impact model against them (research).

## 4. Exchange rates

- **CBN.** The CBN website's tables load from public JSON endpoints, which need no key:
  - `/api/GetAllNFEM_Rates`: the official NFEM rate (volume-weighted average), with the high, low, close, turnover and number of deals. On 8 December 2026 the rate was ₦1,389.96 per dollar.
  - `/api/GetAllExchangeRates`: buying, central and selling rates against about 12 currencies, with full history.
- **ECB:** reference rates per EUR (USD, GBP, ZAR and others) through its public data API. No naira.
- **Alpha Vantage FX_DAILY:** works on the free key (USD/NGN ₦1,360.00 on 25 November). It shares the
  key's 25 requests a day, and in this run one request was rate-limited.

**Adopted:** CBN NFEM as Lombard's official USD/NGN rate, CBN central rates for other naira pairs,
ECB for the major crosses, and Alpha Vantage as a cross-check.

## 5. Alpaca

Alpaca's key also returns Kraken's quotes, through the feed locations `us-1` and `eu-1`. No new
account is needed for either Coinbase or Kraken data.
