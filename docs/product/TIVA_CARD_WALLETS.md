# Tiva card wallets

The founder set this direction on 24 December 2026. Card wallets are a separate product from Lombard vaults, with their own contracts. A card wallet has no loans and no collateral. It takes in any asset on any network, and when a card payment is authorised it gets USDC to an external wallet in under one second.

## How a payment works

A bridge can't be relied on to finish inside a card authorisation, so no payment waits for one. One network, the card network, holds the USDC and makes every payment. Each payment is one transfer there, in one of two ways:

| Where the customer's money is | What happens at authorisation | What happens afterwards |
|---|---|---|
| On the card network | `CardWallet.pay` sends USDC to the external wallet. If USDC is short, it sells just enough of another asset in the same transaction. | Nothing |
| On another network | `CardFloat.advance` sends the whole amount from Tiva's USDC float. | `CardWallet.collect` sells the customer's asset on its own network, into Tiva's float there. `CardFloat.rebalance` sends that USDC back to the card network. |

The external wallet (`payTo`) is an address the customer signs for:

- **Tiva's own card programme:** Tiva's settlement wallet.
- **Visa Tier 1 programme:** the USDC wallet that belongs to that cardholder.

The contracts and the timing are the same for both.

## The card network: Base

- **Speed.** Base makes a full block every 200 ms since its November 2026 upgrade.
- **Something to sell into.** ETH, BTC and other assets have deep USDC pools there, so a sale fits in the same transaction. That is why Base comes ahead of Arc, which also confirms in under a second and charges its fees in USDC, but is only three months old.
- **Settlement.** Visa lists Base among the networks it settles USDC on.

A Base confirmation is the network operator's confirmation. Final settlement on Ethereum comes later. Tiva carries that small risk between the two.

## Which asset is spent first

`app/onchain/cards.py` decides, from balances already in memory:

1. USDC on the card network
2. USDC on other networks
3. Other dollar stablecoins, card network first
4. Crypto such as ETH and BTC, card network first
5. Stocks

More rules:

- **One asset where possible.** Within a group, if one asset covers what is missing, only that one is sold. Otherwise they are used in order, four at most.
- **Cheapest first.** Within a group, the asset that costs least to sell goes first.
- **The customer's choice.** A customer can move an asset up the order or exclude it. USDC on the card network is always used first, because the contract refuses to sell anything while USDC covers the payment.
- **Safety margin.** A balance isn't counted in full: its price can move and its sale has a cost. The margin is 0.5% for stablecoins, 2% for crypto and 5% for stocks, and larger on other networks.
- **Not counted at all:** money already promised to another payment, a withdrawal the customer has requested, an asset with no fresh price, and stocks while their market is closed.

**Example.** A customer with 40 USDC and 1 ETH on Base pays $100. The payment uses the 40 USDC and sells about $60.60 of ETH. The external wallet gets 100 USDC, and the change of about $0.60 stays in the customer's wallet as USDC.

## What protects the customer

- **The customer signs the terms:** the external wallet's address and the most per day. One signature works on every network. Tiva can't change either alone.
- **Sales have a floor.** Each sale must bring at least the oracle price less the asset's limit (1% as deployed for tests; 10% is the most the contract allows). Chainlink's free feeds give the price where they exist. An asset with no price source can be held and withdrawn, but not spent.
- **No more is sold than needed.** What is left over after a sale can be at most a tenth of the payment plus one dollar.
- **Tiva can't block a withdrawal.** The customer can take anything out after 10 minutes, or at once if Tiva countersigns that no payment is waiting. A request lapses after a day, so it can't be kept ready to empty the wallet after a card is approved.
- **The customer can stop the card** without Tiva, after the same 10 minutes.

## What protects Tiva

- A payment is made once per authorisation id.
- The float pays only a real card wallet's signed address, with a cap per payment and per day.
- The float's risk is the time between paying and collecting. The safety margin above covers price moves in that time.
- If an operator key is stolen, it can send money only to addresses customers signed for or to Tiva's own float, within the daily limits.

## What the contracts are

| Contract | Purpose |
|---|---|
| `CardProgram` | One per network. Creates wallets; holds the operators, the assets that can be sold and how. |
| `CardWallet` | One per customer, at the same address on every EVM network. |
| `CardFloat` | Tiva's USDC, on the card network and wherever customers' assets are collected. |
| `ChainlinkPrice` | Reads a free Chainlink feed as the price floor. |

Money from Bitcoin, Solana and Tron arrives through the same deposit route as Lombard vaults (`app/onchain/deposits.py`), converted on the way in. A card wallet can't exist on those networks.

## Speed measured

To be filled from the test-network run (`cards-testnet` in `markets-deploy.yml`, `infra/markets/card_latency.py`): the time from sending a payment to its confirmation, on Base Sepolia and Arc testnet.

## Still to build and decide

- **The authorisation service.** The contracts, the spending order and the calls are built. The service that receives the card processor's request, reserves the balance, sends the transaction and answers is not: it needs the processor's message format.
- **Refunds and changes after authorisation.** A refund is a plain USDC transfer to the card wallet. A final amount above the authorised one (tips, fuel) needs a second payment under its own id.
- **If the network is slow.** The service needs a cut-off, after which it declines or Tiva takes the risk of approving.
- **The size of the float.** It should cover what customers spend from other networks between two rebalances.
- **An external audit** (see `docs/governance/AUDIT_SCOPE.md`).
