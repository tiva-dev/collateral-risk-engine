# Lombard Markets: vault v2

Approved by the founder on 16 December 2026. This covers native coins as collateral, one vault address for good, sending from the vault to other networks, and deposits from Bitcoin, Solana and Tron.

It runs on test networks only. AI agents reviewed the contracts on 25 December 2026; no outside firm has audited them.

## One address, for good

Each owner's vault has the same address on every EVM network, except ZK Stack chains such as ZKsync Era, which compute addresses differently. The address depends only on two things: the factory's address and the owner's address. It is created with CREATE3: the factory deploys a fixed 16-byte proxy with CREATE2, and the proxy creates the vault with its first nonce.

The factory is deployed through the standard CREATE2 deployer, with the same admin and salt (`lombard-vault-factory-v2`) everywhere. Its constructor takes only the admin, so the factory's code never changes when the vault's code changes.

As a result, the address stays the same in three cases:

- on networks added later;
- after a vault upgrade;
- before the vault exists. Tokens sent early wait at the address, and only the factory can create a contract there.

Each vault is an immutable clone of the implementation that was active when it was created. Implementations work like this:

- The first implementation on a network is active at once, to bootstrap it.
- Every later one becomes active only 7 days after it is proposed, so owners see what new vaults will run before they run it.
- Only the owner can create their own vault, because its code can't be changed later. The admin can pause new vaults at once.
- A newer implementation never changes an existing vault.

The factory's compiled code is stored in `contracts/deployments/VaultFactory.hex`, because every address depends on it. On main networks the first admin must be a multisig already deployed on that network.

The implementation itself is also deployed with CREATE2 (salt `lombard-vault-impl-v2`), so it has one address for the same code everywhere.

## Native coins count

Coins such as ETH, AVAX, BNB and POL count as the network's wrapped native token, which the factory records once per network.

- The market values the unwrapped coin together with the wrapped token.
- The coin is wrapped when it moves: a withdrawal, a release, a liquidation sale, or a DeFi supply. Anyone can call `wrapNative()`, because it only changes the form the vault holds the coin in.
- Once the vault exists, receiving the coin costs a little more than a plain transfer. A sender that allows exactly 21,000 gas, or a contract that pays with Solidity's `transfer`, is refused and keeps its coins. Test each exchange before naming it as supported.
- `withdrawNative` refuses while the wrapped token is pledged to a loan or a pending request. It unwraps when the vault doesn't hold enough of the bare coin.

On Arc and Stable the gas token is already a dollar token, so this doesn't apply there.

## Sending to other networks

`bridge(adapter, token, amount, recipient, data)` sends from the vault to another network. Only the owner can call it, and three checks apply:

- the adapter must be on the factory's list;
- the recipient must be the vault's own address or one of its saved withdrawal addresses. A vault that has changed hands can't send to its own address, because on other networks that address still belongs to the first owner;
- the token must not be pledged.

Each adapter sends only to destinations its owner has listed, and refuses a route that costs too much: more than 0.5% for CCTP and USDT0, or less than the listed minimum rate for Across. New adapters and lending venues can be used two days after they are listed.

Three adapters exist:

| Adapter | Carries | Route data | Notes |
| --- | --- | --- | --- |
| `CctpAdapter` | USDC, through Circle's CCTP V2 | domain, max fee, finality | Nobody is named to finish the transfer on arrival, so anyone can submit Circle's signed message there. |
| `Usdt0Adapter` | USDT, through USDT0 / LayerZero | – | LayerZero's fee is sent with the call. Any excess is refunded to the vault. |
| `AcrossAdapter` | Any token Across carries | Across's quote | Refunds go to the vault. Tested against live Across on a fork of Ethereum. Across now recommends taking the deposit target from each quote, so this adapter needs replacing if Across retires `depositV3`. |

The back end builds the CCTP send and returns the receive transaction once Circle has signed off on the burn. On test networks it uses Circle's sandbox service for that.

## Cards

Cards and wallet infrastructure are a separate product with their own contracts. Nothing outside Lombard Markets can spend from a Lombard vault.

## Deposits from Bitcoin, Solana, Tron and others

`POST /markets/v1/deposits/{owner}` returns a deposit address on the origin network from NEAR Intents' 1Click API:

- Market makers convert whatever arrives there and deliver it to the owner's vault, on the network and as the token the owner chose.
- If they can't do it before the quote's deadline, 1Click refunds the deposit to the refund address on the origin network.
- Routes that would need a memo are refused, because exchange withdrawals often can't carry one.

This works on main networks only, because 1Click has no test networks, and it sits behind the main-network switch.

It also needs Tiva's 1Click API key, stored as `ONECLICK_API_KEY` in Secret Manager. Getting the key is a founder step and means accepting 1Click's terms.

Each quote gives a single deposit address. Persistent per-user deposit addresses are a separate product, Aurora's Intents Deposits, and are available only to organisations Aurora approves.
