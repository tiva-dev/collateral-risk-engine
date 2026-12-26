# Chainlink's free price feeds on the main networks

Checked on 26 December 2026 with `research/markets/chainlink_feeds.py`. Each feed was asked on its own network for its name, decimals and last answer, and had to agree with Chainlink's directory. The addresses are in `infra/markets/chainlink_main.json`. Nothing here is paid for: reading these feeds is free.

| Network | BTC | ETH | Coins | Stocks and funds | Uptime feed in the directory |
|---|---|---|---|---|---|
| ethereum | yes | yes | 10 | 3 | – |
| arbitrum | yes | yes | 14 | 9 | found |
| base | several, to decide | several, to decide | 9 | 6 | found |
| optimism | yes | yes | 11 | 1 | – |
| polygon | yes | yes | 10 | 5 | – |
| avalanche | yes | yes | 10 | 0 | – |
| bnb | yes | yes | 10 | 16 | – |
| unichain | yes | yes | 4 | 0 | – |
| ink | yes | yes | 6 | 0 | – |
| monad | yes | yes | 15 | 0 | – |
| plasma | yes | yes | 8 | 0 | – |
| xlayer | yes | yes | 9 | 0 | – |
| robinhood | yes | yes | 10 | 33 | – |
| tempo | no | no | 3 | 0 | – |
| arc | listed, not checked | listed, not checked | 9 | 0 | – |

## What this means

- **Bitcoin and ether** can be priced by Chainlink on nearly every main network. Tempo has cbBTC but neither BTC nor ETH.
- **Tokenized stocks** have the most feeds on Robinhood Chain, for the Robinhood tokens themselves. Base has a few for Coinbase's tokens. The stock feeds elsewhere are for the share, not for a token, so they can't be used for one.
- **Stable** is not in Chainlink's directory.

## Before a main network uses one

1. **Stock feeds stand still while US markets are closed.** On 26 December their last answers were 26 to 42 hours old, and their heartbeat is 24 hours. The oldest age we accept has to cover a long weekend, or loans in those tokens would count as unpriced every weekend. That means lending on Friday's price until Monday, so stocks need a lower limit than coins.
2. **Slow feeds.** On several networks a coin's feed moves only at 0.5%, or once a day. The age limit is the heartbeat plus a margin, and the lending limit must allow for the 0.5%.
3. **Several feeds for one pair.** On Base the directory shows only auction variants (SVR) for BTC, ETH and SOL. The standard one has to be confirmed with Chainlink.
4. **Layer 2 networks.** `ChainlinkOracle` wants the network's uptime feed, or an explicit statement that there is none. Only Arbitrum's and Base's are in the directory data. The others must be looked up one by one.
5. **Done for coins (26 December 2026):** `ChainlinkOracle` was deployed with every coin feed on a copy of 14 main networks (`contracts/test/ForkFeeds.t.sol`, `research/markets/feeds_fork.py`). Each gave the feed's own price, against one dollar and against USDC's feed, and counted as old once the feed stopped. Across networks each coin's price agrees within 1.5%. Arc has no public address yet. The stock feeds are to be tested when US markets are open.
