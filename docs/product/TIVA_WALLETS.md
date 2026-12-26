# Tiva wallet infrastructure

Wallets for individuals, for partners and for Tiva itself, on every EVM network, through one API. It is a separate product from Lombard vaults: no loans, no collateral, its own contracts (`wallets/`) and its own audit.

**Status, 25 December 2026.** The contracts and the API are built, tested and reviewed by AI agents. They are not deployed on any network, not audited by an outside firm, and must not hold real money. What is missing is listed at the end.

## The wallets

| Wallet | Owner | Used for |
|---|---|---|
| User | A person or company | Holding and spending any asset. Cards can be connected. |
| Treasury | A partner | The partner's central balance. |
| Child | Its parent's owner | A partner's customer or deposit address. It either sweeps what it receives into its parent, or holds its own balance. Tiva's debits and the owner's signed transfers work on both. |
| Master | Tiva | Where debits land. It can have children of its own. |
| Connected | The user | A wallet the user already has. The money stays there until the tap. |

The first four are the same small contract, `TivaWallet`. A wallet has one address on every EVM network. The address exists as soon as the API returns it and can receive money at once. The contract is deployed on a network when the first deposit arrives there.

## How money leaves a wallet

1. **Tiva's debit.** At any time, for any amount, in USDC, and only to the Master wallet or another wallet Tiva has listed. If USDC is short, other assets are sold for the shortfall in the same transaction, and the change stays with the user as USDC.
2. **The owner's transfer.** The owner signs and Tiva submits, paying the network fee. Tiva doesn't submit while a payment is completing, and can switch transfers off for a wallet. The owner can void a transfer they signed and Tiva hasn't submitted.

There is no other way out. The founder decided on 25 December 2026 that owners can't withdraw without Tiva, so customers depend on Tiva to release their money. Lawyers should confirm what that makes Tiva in each market.

## Spending any asset

An asset other than USDC is treated as collateral for the seconds a sale takes. Its spendable value is what a sale would surely bring, worked out again at every request:

    spendable = what the market can absorb × (1 − price impact − a four-sigma move in two minutes − fees)

| Holding | Spendable |
|---|---|
| $4,000 of ether | about 99% |
| $2,000 of a memecoin with $40,000 of depth | about 97% |
| $2 million of a token with $3,000 of depth | about $1,400 in all |

An asset with no fresh price, depth or volatility counts as zero.

On-chain, a sale can't bring less than the price minus a limit (5% unless set lower or higher for that asset). The price is Chainlink's where there is a feed. Otherwise it is one Tiva's price key signed in the last two minutes. The price key can never be the key that debits, and only money that came through the sale counts as its proceeds, so no single stolen key can sell an asset for less than that limit.

**If a key is stolen:**

| Key | What a thief could do | What stops it |
|---|---|---|
| Operator (Tiva's service) | Debit any wallet, but only to the Master wallet or a listed one. Burn part of customers' other assets through bad sales: at most the limit on each sale, and at most $10,000 a day over all wallets, connected ones included (twice that around midnight UTC). The owner halves the figure at once; any other change waits two days. The limit is shared by all customers: once it is used up, sales stop until midnight UTC and payments from USDC go on. | The guardian removes it at once. |
| Price signer | Nothing alone. Together with the operator key: sell any asset that has no feed for next to nothing, and the day's limit wouldn't notice. The two keys must live in two services. | The guardian removes it at once. |
| Hub owner (a multisig) | Queue changes: a new destination, operator, price signer, sale route or price source, a lower loss limit, or taking anything of Tiva's off a list (two days each, and at most ten additions a day); a new owner (four days); a new guardian (seven days). | The guardian cancels each at once, except a new guardian. |
| Guardian | Take things off the lists, so payments stop until the owner puts them back. It can't add anything or move money. | Whatever was there when the hub opened, or has worked for 30 days, the owner puts back at once (within three days). While a new guardian waits, the old one can't take it off again. So: propose a new guardian first, then put everything back. For 30 days after a new operator is listed this doesn't cover it, unless an older second operator is listed too. |
| Owner and guardian together | Everything, after two days. | Nothing on the network. They are two multisigs, held by different people. |

**The guardian** is a second multisig held by other people. Without it a stolen owner key would win after the delays, because nobody else could undo its changes. If the owner's key is stolen, the thief needs seven days to bring in a guardian of its own and two more to list an operator. In that time Tiva's own operator goes on working, sales included. Whoever still holds the same key can start the seven days again, so someone has to watch for `GuardianProposed` at all times.

After the guardian took off a stolen key, the owner clears it for good with `setOperator(key, false)`. The operator key must be used by nothing but the wallet service, on any network: its transactions are numbered here.

Owner, guardian, operator and price signer are four different keys. The contract refuses anything else.

Because a new operator or price signer also waits two days, a spare of each must be listed from the start. No wallet can be created on a network until its lists, operator and guardian are in place.

USDC is spent first, then the user's chosen order, then the cheapest to sell. One payment uses one network, and the money lands in the Master wallet's address there.

## Paying with any coin

The payment goes out in USDC, and in the same transaction just enough of the coin is sold to cover it. If the sale brings too little, nothing happens at all. What a coin can pay for is worked out ahead by the worker, every 20 seconds where someone holds coins (`app/wallets/prices.py`):

- **Price:** from an exchange, for coins that have one. Otherwise from the network's own pools.
- **What the pools really pay** for 100, 1,000, 10,000 and 50,000 dollars' worth, and by which route. The best route is looked for again every hour.
- **How much it moves:** the wilder of the last day and the last hour. A coin that no exchange lists has to be watched for a day before it can pay in full.

A price older than a minute counts as none, and so does one where the exchange and the pools are more than 3% apart. If a sale is refused before it is sent, the payment is made from the owner's other coins, there or on another network. Coins sold into the same market share its depth, and so do all payments on their way.

**When a payment is certain.** The answer to every payment has `guaranteed`. It is true at once when a Tiva wallet pays in USDC that is there in settled blocks, because only Tiva can move that money. (What could still stop it is Tiva itself: the guardian taking the operator or the Master wallet off the list in those seconds.) It is false until the payment is in a settled block when it sells a coin, comes from a connected wallet, or uses money that has only just arrived. In those seconds the market can move or the user can take the money away. If the market turns a payment back, the worker makes it again under the same reference, up to three times within ten minutes. If that fails too, the payment ends as `failed`. So for a payment that isn't guaranteed, either wait for the block or decide how much per user Tiva is ready to lose.

`spendable_usd` of a wallet is the sum of the largest payment on each network. One payment uses one network and sells at most four coins.

If others are selling the same coin at that moment and its market can't take more, the answer is `market_busy`, not `insufficient_funds`. All wallets together can sell at most half of what a market takes within 2% of its price, and no more than 250,000 dollars of one coin on one network at a time.

Each price is signed with a key of its own, `CRI_WALLETS_PRICE_KEY`, and the contract refuses a sale that brings more than 5% less than a signed price. A coin whose price just jumped gets no signature. A coin that no exchange lists gets none until it was watched for a day, nor while it is more than a quarter under its high of the last day (`falls` in its record), so that nobody gains much by pushing its pool down slowly. The always-on watcher holds this key, with its own database login, the only one that may write prices. The services that take or send payments never hold it. Where money is real, prices aren't signed at all in a service that also holds the operator's key.

Before a coin is listed, sell some of it on a copy of the network: some tokens charge for a transfer or block it, and the pools' quotes don't show that. A coin's own loss limit on the hub must not be below 5%, because sales are planned up to 4.5%. In a public waiting line, others can see a sale and take part of the margin it leaves, at most those few per cent; on Ethereum it should be sent through a private one.

A network's record says how to sell there: `sell` with the adapter, the router, the quoter and the tokens a route may pass through. A coin's `price` is its name on the exchanges.

On copies of the main networks, with their real pools, a wallet holding only the network's own coin paid 25 dollars on Ethereum, Arbitrum, Optimism, Base, Polygon, Avalanche, BNB Chain, Unichain and Monad (`app/tests/test_wallets_fork.py`, 26 December 2026). Of 200 dollars in the coin, 195 to 196 could be spent at once. On X Layer and Ink the pools paid far under the price, so there the coin counts as nothing and is not sold. Those two need a route through other exchanges first.

## Connected wallets

The user approves `ConnectedWallets` for the tokens they want to spend and signs once per network with a daily limit. The limit covers the payments and whatever sales lose to their price, by UTC date. Nobody can lock money in someone else's wallet, so if it has moved by the time of the tap, the payment is declined.

- An address alone is worth nothing. A payment needs the user's signature on the network, made for that very wallet record. If two partners register the same address, only the one the user signed for last can spend.
- `POST /wallets/{id}/disconnect` stops payments at once on every network, at no cost to the user. To end it on the network too, the user sends the transaction the API gives.
- Tiva pays the network fee for connecting, so a wallet can be connected at most ten times a day.
- The user's own receipts are not recorded, and Tiva can't start a transfer from such a wallet.

## API

Partners use their existing Tiva API key. Every POST needs an `Idempotency-Key`.

| Call | What it does |
|---|---|
| `POST /wallets/v1/wallets` | Create a user wallet, a treasury or a child, or add a connected wallet. |
| `GET /wallets/v1/wallets` | List all wallets, by kind or parent. |
| `GET /wallets/v1/wallets/{id}` | One wallet: balances on every network and what it can pay for now. |
| `POST /wallets/v1/wallets/{id}/transfers` | Start a transfer out. Returns what the owner signs. |
| `POST /wallets/v1/transfers/{tx}/signature` | Submit the owner's signature. |
| `GET /wallets/v1/transactions` | Every debit, transfer, deposit and sweep, newest first. |
| `POST /wallets/v1/wallets/{id}/connections` | A wallet of kind `connected`: returns what the user signs and the approvals to send. |
| `POST /wallets/v1/connections/{tx}/signature` | Submit that signature. |
| `POST /wallets/v1/wallets/{id}/disconnect` | Stop payments from it at once. |
| `GET /wallets/v1/networks` | Networks and tokens. |

Only Tiva can call `POST /admin/wallets/{id}/debits`, to create a Master wallet, and to switch a wallet's transfers on or off.

Webhooks use the existing signed delivery: `wallet.deposit.confirmed`, `wallet.debit.submitted`, `.confirmed`, `.failed`, `.declined`, and the same for transfers and sweeps. Also `wallet.connection.confirmed` and `.failed`.

## What keeps payments right

- Every decision about a wallet is made one at a time, against its balance less everything already promised.
- A payment's reference gives it a fixed id, and the contract accepts an id once, so a retry can't pay twice.
- A transaction is saved in the database before it is sent. If the answer is lost, the money stays reserved until the network shows what happened, a few seconds' worth of blocks deep, and the wallet itself is asked whether it paid.
- A payment is never called failed until ten minutes have passed with no trace of it, so an owner isn't led to pay twice.
- If a transaction waits more than five minutes, it is sent again with the same number and a higher fee.
- **After restoring the database from a backup,** set `CRI_WALLETS_AFTER_RESTORE=true` until everything is reconciled. Payments are then refused unless every network has confirmed it hasn't already made them and that none is still on its way.
- A balance is read at a block that includes everything already settled. A node that doesn't have that block yet gives no answer rather than an old balance.
- A payment is declined for lack of money only when every network could be read.
- Blocks are read for deposits a second time, much later, in case a node was behind the first time or the network took a block back. A deposit that is gone then is reported as `wallet.deposit.failed`.
- Money that a child sends on to its treasury is announced once, when it reached the child.
- Nothing is sent to a wallet that isn't deployed yet, because such a call would look successful and move nothing.

## Not done yet

1. Deploy to the test networks, with the operator's and price keys as new secrets. The script is ready (`wallets/script/DeployWallets.s.sol`). The prices run in the watcher, which needs its key and its own database login (`markets_split_keys`). On a private chain the script sets up a network, and the service then takes a deposit, a payment, an owner's transfer and a sweep through the real contracts; a removed operator key can pay nothing (`app/tests/test_wallets_chain.py`).
2. Done on 26 December 2026: live prices, depth and sale routes, so that any coin can pay (see "Paying with any coin"). Still to come: routes on pools other than Uniswap v3's kind, and tokenized stocks.
3. Done on 26 December 2026: the API for connected wallets.
4. Done on 26 December 2026: fast payments. The balance last read is kept, and only Tiva's transactions take money out of a Tiva wallet, so it can only be too low. A payment that its USDC covers is decided from it, and the network only checks it. With 150 ms for every answer a payment takes about 0.35 s, the first one included. When the network's fee and our transaction number have to be looked up as well, it is up to 0.8 s. A payment from a connected wallet, or one that sells a coin, still reads the network first and takes about 0.8 s.
5. Done on 26 December 2026: deposits of a network's own coin, and money sent to an address before its wallet was created with us. They leave no log, so they are seen in the balance: each look is remembered with its block, and a rise that our own transactions don't explain is a deposit (`app/wallets/coins.py`). It has no sender and no transaction hash. If the coin was also sold for a payment between two looks, the balance is right but a deposit in that minute gets no entry. One pass looks at 300 wallets a network, the longest unseen first, so with many wallets such a deposit takes longer to show. More than that needs one question for many balances.
6. Known limits: an NFT sent to a wallet can't be taken out. Deposits under a dollar, and of tokens without a minimum (`least`) in the network's record, are recorded, but don't set up a contract or get swept. A network added later starts with the hub's first owner, so that key must stay safe even after it is replaced.
7. A signature of more than a few hundred bytes (large multisigs) can make a transfer fail for want of gas; it is then `failed` and nothing leaves.
8. Done on 26 December 2026: every change to the hub is read each minute and goes out as an alarm, `GuardianProposed` and a proposed owner marked URGENT. The email starts with the next infrastructure update on staging.
9. Done on 26 December 2026: two fresh AI agents reviewed everything built since the audit of 25 December, in two rounds, and a third one checked the fixes. What they found is fixed or named here as a limit. In stress tests on PostgreSQL, with two services, lost messages, slow nodes, blocks taken back and up to 60% of sales refused, no payment was made twice and no guaranteed payment failed.
10. Card payments on top, an outside firm's audit, and legal review.
