# Tiva wallet infrastructure

Wallets for individuals, for partners and for Tiva itself, on every EVM network, through one API. It is a separate product from Lombard vaults: no loans, no collateral, its own contracts (`wallets/`) and its own audit.

**Status, 24 December 2026.** The contracts and the API are built and tested. They are not deployed on any network, not audited, and must not hold real money. What is missing is listed at the end.

## The wallets

| Wallet | Owner | Used for |
|---|---|---|
| User | A person or company | Holding and spending any asset. Cards can be connected. |
| Treasury | A partner | The partner's central balance. |
| Child | Its parent's owner | A partner's customer or deposit address. It either sweeps everything into its parent or holds its own balance. |
| Master | Tiva | Where debits land. It can have children of its own. |
| Connected | The user | A wallet the user already has. The money stays there until the tap. |

The first four are the same small contract, `TivaWallet`. A wallet has one address on every EVM network. The address exists as soon as the API returns it and can receive money at once. The contract is deployed on a network when the first deposit arrives there.

## How money leaves a wallet

1. **Tiva's debit.** At any time, for any amount, in USDC, and only to the Master wallet or another wallet Tiva has listed. If USDC is short, other assets are sold for the shortfall in the same transaction, and the change stays with the user as USDC.
2. **The owner's transfer.** The owner signs and Tiva submits, paying the network fee. Tiva doesn't submit while a payment is completing, and can switch transfers off for a wallet.
3. **The owner's exit.** The owner can always ask to take money out without Tiva and take it 24 hours later. Any payment already approved lands long before that. The money asked for stops being spendable at once.

The third way is a design choice for the founder to confirm. Without it, Tiva could hold customers' money for good, which would make Tiva a custodian in most countries' eyes. Lawyers should confirm where each market draws that line.

## Spending any asset

An asset other than USDC is treated as collateral for the seconds a sale takes. Its spendable value is what a sale would surely bring, worked out again at every request:

    spendable = what the market can absorb × (1 − price impact − a four-sigma move in two minutes − fees)

| Holding | Spendable |
|---|---|
| $4,000 of ether | about 99% |
| $2,000 of a memecoin with $40,000 of depth | about 97% |
| $2 million of a token with $3,000 of depth | about $1,400 in all |

An asset with no fresh price, depth or volatility counts as zero.

On-chain, a sale can't bring less than the price minus a limit (5% unless set lower or higher for that asset). The price is Chainlink's where there is a feed. Otherwise it is one Tiva's price key signed in the last two minutes. The price key can never be the key that debits, so no single stolen key can sell an asset cheaply.

USDC is spent first, then the user's chosen order, then the cheapest to sell. One payment uses one network, and the money lands in the Master wallet's address there.

## Connected wallets

The user approves `ConnectedWallets` for the tokens they want to spend and signs once with a daily limit. Nobody can lock money in someone else's wallet, so if it has moved by the time of the tap, the payment is declined. The contract is built. The API for it is not.

## API

Partners use their existing Tiva API key. Every POST needs an `Idempotency-Key`.

| Call | What it does |
|---|---|
| `POST /wallets/v1/wallets` | Create a user wallet, a treasury or a child. |
| `GET /wallets/v1/wallets` | List all wallets, by kind or parent. |
| `GET /wallets/v1/wallets/{id}` | One wallet: balances on every network and what it can pay for now. |
| `POST /wallets/v1/wallets/{id}/transfers` | Start a transfer out. Returns what the owner signs. |
| `POST /wallets/v1/transfers/{tx}/signature` | Submit the owner's signature. |
| `GET /wallets/v1/transactions` | Every debit, transfer, deposit and sweep, newest first. |
| `GET /wallets/v1/networks` | Networks and tokens. |

Only Tiva can call `POST /admin/wallets/{id}/debits`, to create a Master wallet, and to switch a wallet's transfers on or off.

Webhooks use the existing signed delivery: `wallet.deposit.confirmed`, `wallet.debit.submitted`, `.confirmed`, `.failed`, `.declined`, and the same for transfers and sweeps.

## What keeps payments right

- Every decision about a wallet is made one at a time, against its balance less everything already promised.
- A payment's reference gives it a fixed id, and the contract accepts an id once, so a retry can't pay twice.
- A transaction is recorded before it is sent. If the answer is lost, the money stays reserved until the network shows what happened.
- Nothing is sent to a wallet that isn't deployed yet, because such a call would look successful and move nothing.

## Not done yet

1. Deploy to the test networks, with the operator's and price keys as new secrets.
2. Live prices, depth and sale routes for assets other than USDC. Until then the API counts only USDC as spendable.
3. The API for connected wallets.
4. Balances kept in memory. Today a debit reads each network first, which is too slow for a card's one-second limit.
5. Deposits of a network's own coin show in the balance but aren't recorded as transactions, and aren't swept automatically.
6. Card payments on top, an external audit, and legal review.
