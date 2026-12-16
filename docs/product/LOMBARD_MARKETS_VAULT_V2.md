# Lombard Markets: vault v2

Approved by the founder on 16 December 2026. This covers native coins as collateral, one vault address for good, sending from the vault to other networks, card payments, and deposits from Bitcoin, Solana and Tron.

It runs on test networks only. The contracts are not audited, and all of this joins the audit's scope.

## One address, for good

Each owner's vault has the same address on every EVM network. The address depends only on two things: the factory's address and the owner's address. It is created with CREATE3: the factory deploys a fixed 16-byte proxy with CREATE2, and the proxy creates the vault with its first nonce.

The factory is deployed through the standard CREATE2 deployer, with the same admin and salt (`lombard-vault-factory-v2`) everywhere. Its constructor takes only the admin, so the factory's code never changes when the vault's code changes.

As a result, the address stays the same in three cases:

- on networks added later;
- after a vault upgrade;
- before the vault exists. Tokens sent early wait at the address, and only the factory can create a contract there.

Each vault is an immutable clone of the implementation that was active when it was created. Implementations work like this:

- The first implementation on a network is active at once, to bootstrap it.
- Every later one becomes active only 7 days after it is proposed, so owners see what new vaults will run before they run it.
- A newer implementation never changes an existing vault.

The implementation itself is also deployed with CREATE2 (salt `lombard-vault-impl-v2`), so it has one address for the same code everywhere.

## Native coins count

Coins such as ETH, AVAX, BNB and POL count as the network's wrapped native token, which the factory records once per network.

- The market values the unwrapped coin together with the wrapped token.
- The coin is wrapped when it moves: a withdrawal, a release, a liquidation sale, a card payment, or a DeFi supply. Anyone can call `wrapNative()`, because it only changes the form the vault holds the coin in.
- `withdrawNative` refuses while the wrapped token is pledged to a loan or a pending request. It unwraps when the vault doesn't hold enough of the bare coin.

On Arc and Stable the gas token is already a dollar token, so this doesn't apply there.

## Sending to other networks

`bridge(adapter, token, amount, recipient, data)` sends from the vault to another network. Only the owner can call it, and three checks apply:

- the adapter must be on the factory's list;
- the recipient must be the vault's own address, which belongs to the same owner on the destination, or one of its saved withdrawal addresses;
- the token must not be pledged.

Three adapters exist:

| Adapter | Carries | Route data | Notes |
| --- | --- | --- | --- |
| `CctpAdapter` | USDC, through Circle's CCTP V2 | domain, max fee, finality | Nobody is named to finish the transfer on arrival, so anyone can submit Circle's signed message there. |
| `Usdt0Adapter` | USDT, through USDT0 / LayerZero | – | LayerZero's fee is sent with the call. Any excess is refunded to the vault. |
| `AcrossAdapter` | Any token Across carries | Across's quote | Refunds go to the vault. **Not yet run against live Across:** Across now recommends taking the deposit target from each quote, so this adapter needs a fork test before any main-network listing. |

The back end builds the CCTP send and returns the receive transaction once Circle has signed off on the burn. On test networks it uses Circle's sandbox service for that.

## Cards (Tiva)

The owner turns a card program on with `setCard`. The program must be on the factory's list. The owner sets a period and a hold of 3 minutes to 7 days. Per token, the owner then sets how much the card may take in each period.

The program's `cardPull` has limits:

- it takes at most the token's limit for the period;
- it never takes a pledged token;
- it pays only to the program itself.

While a card is on, the following wait the hold:

- every outflow: withdrawals, cross-network sends, DeFi supplies and refinancing;
- every change to the card: turning it off, or lowering a limit.

The owner queues `keccak256` of the exact call, and it can run once, after the hold. Raising a limit takes effect at once.

The hold is what protects a payment the card issuer has already approved. Without it, the owner could empty the vault before the program pulled the funds.

`CardSettlement` is the reference card program:

- Tiva's operator charges the vault when a payment is authorised, once per authorisation ID.
- Any token that isn't USDC is sold for USDC through a listed swap adapter, for no less than the operator's minimum.
- Reversals go back to the vault, up to the amount charged.
- USDC settles to Tiva's wallet on this network, or through a listed bridge adapter to Tiva's settlement wallet on another network.

Still to decide outside the code:

- the price buffer Tiva applies to volatile collateral at authorisation;
- the issuer integration;
- the legal and compliance view on whether a capped spending right keeps the vault non-custodial.

## Deposits from Bitcoin, Solana, Tron and others

`POST /markets/v1/deposits/{owner}` returns a deposit address on the origin network from NEAR Intents' 1Click API:

- Market makers convert whatever arrives there and deliver it to the owner's vault, on the network and as the token the owner chose.
- If they can't do it before the quote's deadline, 1Click refunds the deposit to the refund address on the origin network.
- Routes that would need a memo are refused, because exchange withdrawals often can't carry one.

This works on main networks only, because 1Click has no test networks, and it sits behind the main-network switch.

It also needs Tiva's 1Click API key, stored as `ONECLICK_API_KEY` in Secret Manager. Getting the key is a founder step and means accepting 1Click's terms.

Each quote gives a single deposit address. Persistent per-user deposit addresses are a separate product, Aurora's Intents Deposits, and are available only to organisations Aurora approves.
