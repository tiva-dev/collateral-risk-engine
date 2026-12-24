# Smart-contract audit scope: Lombard vaults and Lombard Markets

Prepared 24 December 2026 for an external security audit. Borrowers hold collateral in their own vault, borrow against it from Lombard, Aave or Morpho, and move it between networks.

**This replaces the package frozen earlier the same day at commit `2a13758`.** A security review of that package found one critical, two high, nine medium and nine low problems. It was not ready, and several statements in its scope document were wrong. All 21 findings are addressed here (section 5) and the wrong statements are corrected (section 6). This code has not been reviewed by anyone outside Lombard since those fixes.

This is the whole Lombard vault product. The Tiva wallet infrastructure (user wallets, partner treasuries, the master wallet, card spending) is a separate product with its own contracts and its own audit later. Nothing outside Lombard Markets can spend from a Lombard vault.

Repository: `tiva-dev/collateral-risk-engine` (public). The contracts live in `contracts/` (Foundry 1.5.1, Solidity 0.8.24, OpenZeppelin 5.1.0). The audit freeze is commit `d16b2c7d5b99022fe5b68e07149e23379f1e0d10` on `consolidated/institutional`, for everything in `contracts/`. No later change to `contracts/` is covered.

## 1. Contracts in scope

| Contract | File | Lines (code) |
|---|---|---|
| VaultFactory | `src/v2/VaultFactory.sol` | 125 |
| Create3 | `src/v2/Create3.sol` | 25 |
| LombardVault | `src/v2/LombardVault.sol` | 273 |
| LombardMarketV2 | `src/v2/LombardMarketV2.sol` | 586 |
| Usdt0Adapter | `src/bridges/Usdt0Adapter.sol` | 64 |
| AcrossAdapter | `src/bridges/AcrossAdapter.sol` | 50 |
| CctpAdapter | `src/bridges/CctpAdapter.sol` | 41 |
| QuoteAdapter | `src/adapters/QuoteAdapter.sol` | 66 |
| PoolAdapter | `src/adapters/PoolAdapter.sol` | 63 |
| Swapper | `src/adapters/Swapper.sol` | 26 |
| ChainlinkOracle (new) | `src/ChainlinkOracle.sol` | 76 |
| PushOracle | `src/PushOracle.sol` | 51 |
| RollingLimit (new) | `src/RollingLimit.sol` | 34 |
| StockMarkets | `src/stocks/StockMarkets.sol` | 134 |
| StockPriceFeed | `src/stocks/StockPriceFeed.sol` | 42 |
| DeFi (interfaces only) | `src/liquidity/DeFi.sol` | 74 |
| Interfaces (interfaces only) | `src/Interfaces.sol` | 8 |

In total 1,738 lines of code, not counting comments.

**Out of scope:**
- `src/LombardMarket.sol` (v1, superseded).
- The rest of `src/liquidity/` (lender vaults; a second phase, when lending opens).
- `src/stocks/StreamsStockFeed.sol` (Chainlink Data Streams is a paid product we don't use; the contract stays in the repository unused).
- `src/testnet/*` (test tokens, a test wrapped-native token and a test interest-rate model).
- Scripts and tests, except `script/DeployMain.s.sol` and `script/Stored.sol`, which fix the main-network addresses and should be read.
- The Solana programs in `solana/` (a separate scope, only needed if Solana vaults go live).

Production runs with lending and automatic collateral sales off. They are in scope anyway, so the sign-off covers them when they are turned on.

## 2. What the system does

**Vault.**
- **Addresses.** Each owner gets one vault, at the same address on every EVM network with standard contract addresses (not ZK Stack chains such as ZKsync Era). The address is CREATE3 from the factory and the owner only. The factory has one address on every network, through CREATE2 salt `lombard-vault-factory-v2`, its first admin and its code. The code carries no metadata hash.
- **Stored bytecode.** The compiled code of VaultFactory, LombardVault and LombardMarketV2 is stored in `contracts/deployments/*.hex`, and only that code is deployed. It matters: solc's output for the same LombardMarketV2 source changes with the other files compiled beside it (23,717 to 24,156 bytes of a 24,576 limit in the three cases we measured). CI rebuilds with `forge build --force --skip test script`, compares, and checks the size.
- **Implementations.** A vault is an EIP-1167 clone of the factory's implementation at the moment it is created. Later implementations don't change existing vaults. While a new implementation waits, only the owner can create their own vault. The admin can pause new vaults at once.
- **Deposits.** Anyone can send tokens or the native coin to the vault address, even before the vault is deployed. The native coin counts as the wrapped native token and is wrapped when it is pledged or moved.
- **Owner's withdrawals.** The owner moves tokens out only to saved withdrawal addresses, or to the vault's own address (or a saved address) on another network through a listed bridge adapter. After an ownership transfer, the vault no longer sends to its own address elsewhere, because that address belongs to the first owner, and the new owner starts with none of the old owner's saved addresses.
- **Pledged collateral.** Every owner call that can move value ends by comparing the vault's holdings of each pledged asset with what it held before. A call that lowers one reverts. During a refinancing the owner's other calls are refused, and the market opens no loan and adds no asset for that vault, except as the refinancing itself.
- **Market's power.** The market moves tokens only under LombardMarketV2's rules:
  - a collateral withdrawal Lombard's risk signer approved, which covers only the loan's own collateral and only goes to a saved address;
  - a liquidation sale through a listed adapter, with an oracle-based floor. What the adapter doesn't sell returns to the vault.
- **DeFi.** With tokens no Lombard loan counts on, the owner can supply the vault's collateral to listed Morpho or Aave venues, borrow there to a saved address, and refinance between Morpho and Lombard in one transaction using Morpho's flash loan.

**Loans.**
- Interest is simple interest on the principal. It is written down only when money moves, so refreshing a loan neither loses nor compounds any.
- A margin call or a sale goes ahead when one asset's price is old. That asset then counts at 150% of its last price, in the borrower's favour. A sale still needs a fresh price for the asset being sold. A price of zero stops both until the owner takes the asset off the list.
- Signed level updates stay within 20 percentage points of the levels the loan opened with.
- The key that sets a price can't sell at it.
- A lender can write off what is left of a loan, which closes it and frees the vault.

**Prices.**
- `ChainlinkOracle` reads Chainlink's free price feeds for the market and for Morpho: a maximum age and a sane range per feed, and on layer-2 networks the sequencer feed with a one-hour grace period after an outage.
- `PushOracle` holds prices Lombard's price key pushes. The owner sets the first price. After that the key can move the price at most 15% from any price of the last ten minutes, whatever the number and timing of pushes.

**StockMarkets.**
- Opens Morpho Blue markets for any tokenized stock. Only the owner opens or retires one. Morpho's governance must have enabled the IRM and LLTV.
- Prices come from Chainlink's free price feeds where one exists (`openWithOracle`). Otherwise they come from a Lombard StockPriceFeed that the updater pushes, under the same rolling limit. The step per market is the smaller of 25% and half of what the market's LLTV leaves. A price out of range is skipped, and the rest of the batch goes through. An owner's price, for a split, restarts the range.

## 3. Roles and what each can do

| Role | Holder (test networks) | Can | Cannot |
|---|---|---|---|
| Factory admin | deployer `0x85f2…861F` | Propose an implementation (active after 7 days; the first one at once). Set the market and wrapped native token once each. Add DeFi venues and bridge adapters (usable after 2 days once a vault exists) and remove them at once. Pause new vaults. Hand over to a new admin (two steps). | Change an existing vault's code or address. Move a vault's pledged tokens through a listed venue. |
| Vault owner | the borrower (EOA or passkey smart account) | Everything in §2 for their own vault. Add collateral to a loan. Transfer ownership (two steps). | Move pledged tokens. Send to an unsaved address. |
| Market owner | deployer | List assets with their oracle, staleness and slippage. Allow sale adapters. Set the risk signer and keeper. | Move vault tokens directly. |
| Risk signer | `0x99cf…8e4F` (back end) | Sign loan terms and collateral withdrawals, which need the owner's transaction. Sign level updates, which don't, within 20 points of the opening levels. | Move levels further than that. |
| Keeper | `0x7b86…323a` | Liquidate loans past their thresholds, through allowed adapters above the floor. | Sell where it set the price. Sell more than the target needs, valued at the oracle's price. |
| Price key | PRICE_KEY | Push prices to PushOracle and StockPriceFeed within the rolling limit. | Sell. Set a first price. |
| Bridge adapter owner | deployer | List destinations and routes, with Across's minimum rate. | Touch money in transit, or lift the 0.5% cost ceiling on CCTP and USDT0. |

## 4. Trust assumptions the auditors should challenge

1. **The market owner's oracle and adapter lists.** A malicious or compromised market owner could list a bad oracle or adapter and then have collateral sold at bad prices. Before main networks, the owner and the factory admin must be a multisig behind a timelock.
2. **The first factory admin.** It is part of every address and controls every network not set up yet, for good. On main networks it must be the multisig from the start. `DeployMain.s.sol` refuses an admin with no code. The admin should set up every planned network before any address is published there.
3. **The risk signer.** It approves loans and collateral withdrawals. The contract re-checks the LTV after a withdrawal and limits it to the loan's own collateral.
4. **The factory's lists.** A listed bridge adapter receives approval only for the amount the owner sends, inside the owner's own transaction.
5. **The price key.** Only where Chainlink has no feed. The limit slows a stolen key but doesn't stop it: it can move a price window after window until someone replaces it. Monitoring has to catch that.
6. **External protocols.** Circle CCTP V2, USDT0 (LayerZero OFT), Across V3, Morpho Blue, Aave V3, Uniswap and Chainlink.

## 5. The review's findings and what changed

Each exploit is now a test that must fail, in `test/Review.t.sol` unless named. The review's own C-1 exploit, run unchanged against real Morpho Blue bytecode, also fails on this code.

| ID | Finding | Change |
|---|---|---|
| C-1 | A loan could be opened against flash-loaned collateral. | The market refuses a loan or an added asset while the vault is refinancing, unless the vault itself is calling. The vault refuses every owner call during it. A refinancing out ends by checking that no loan or request is left open. |
| H-1 | After an ownership transfer, the vault's address elsewhere belongs to the old owner. | A transferred vault can't bridge to its own address. Saved addresses don't carry over to the new owner. |
| H-2 | One keeper key could set the price and sell. | Two keys. The market refuses a sale by the key that updates that asset's price. |
| M-1 | One stopped price blocked calls and sales. | It counts at 150% of its last value instead. |
| M-2 | The stock price could move 44% in one second. | A true rolling limit (`RollingLimit`), with a smaller step for high-LTV markets. A fuzz test checks every ten-minute span. |
| M-3 | A split left the keeper on the old range. | The owner's price restarts the range. |
| M-4 | The keeper could register any oracle, for good. | Only the owner opens markets, and can retire one. |
| M-5 | Pledged Aave tokens could leave through `aaveWithdraw`. | The holdings check covers every owner call. Aave receipts can't be listed as collateral. |
| M-6 | `aaveBorrow` could send out a pledged token. | It sends only what the pool paid in, and the holdings check applies. New venues wait two days. |
| M-7 | The first admin controls every network not set up yet. | This can't be removed without changing the address design. The main-network script insists on a deployed multisig, and section 4 states the condition. |
| M-8 | A comment changed every vault's address. | No metadata in the bytecode, a fixed compiler, EVM version and Foundry version, and stored bytecode that CI checks and every deployment uses. |
| M-9 | The risk signer alone could make a loan liquidatable. | Level updates stay within 20 points of the opening levels. |
| L-1 | A margin call on a pending level could be wiped. | `refresh` compares with the lower of the two levels. |
| L-2 | Interest could vanish or compound. | Simple interest on the principal, exact however often the loan is touched. |
| L-3 | A blocked vault stopped a sale. | The surplus waits for the vault in `owed`. |
| L-4 | Unsold collateral stayed in the sale adapters. | It goes back to the vault. |
| L-5 | Anyone could fix a vault to outgoing code. | Only the owner can create their vault while an upgrade waits. Creation can be paused. |
| L-6 | One price out of range blocked the batch. | It is skipped, with an event. |
| L-7 | Bad debt couldn't be written off. | `writeOff`, for the lender only. |
| L-8 | Native coin could leave through its own ERC-20. | The holdings check counts the native coin with the wrapped token. |
| L-9 | Bridge routes had no limits. | Listed destinations. At most 0.5% cost for CCTP and USDT0, a minimum rate and a one-day limit for Across. |

The review's notes are dealt with too:
- A sale is now limited by the collateral's value at the oracle's price, not by its minimum price. After maturity it may sell enough to clear the debt even at the floor.
- `ChainlinkOracle` covers sequencer outages.
- CI now fails on a new High finding from Slither.
- The remaining notes are listed as limitations in section 10.

Findings we fixed ourselves before the review, such as fee-on-transfer amounts, approvals and OFT return types, keep their tests in `test/VaultPledge.t.sol`.

## 6. Corrections to the earlier scope document

| The earlier document said | In fact, on that code |
|---|---|
| The keeper may move a price at most 25% within any ten minutes. | It could move 44% down or 56% up in one second, either side of a window. |
| The factory admin can't touch any vault's tokens. | It could with a borrower's help, and on networks not set up yet. |
| The risk signer can't act without the owner's transaction. | Level updates needed only its signature. They still do, now within a range. |
| The keeper can't sell below the floor. | With PushOracle the keeper set the floor. |
| Findings 3, 4, 7 and 8 are fixed. | Each could still be reached another way. |
| The hostile-owner test covers both refinancings. | Every refinancing call in it reverted, so it tested neither. |

## 7. Static analysis (Slither 0.11.3, in CI)

Slither runs on every contracts change and fails the build on a High finding not listed here. It reports 142 findings: 1 High, 35 Medium and 106 Low.

- **High, arbitrary-send-erc20 in `QuoteAdapter.sell`: false positive.** The `from` is a maker on the owner's list, the maker signed the quote (EIP-712, any EIP-1271 wallet), and each nonce is used once.
- **Medium, reentrancy-no-eth (7).**
  - `LombardMarketV2.liquidate` and `repay` are `nonReentrant`, as is every other function that changes a loan.
  - The two refinancing functions set the vault's refinancing flag before the flash loan. That flag is what refuses other calls in the middle.
  - `StockMarkets.open` and `openWithOracle` are owner-only and call only Morpho Blue and a feed they just deployed.
- **Medium, locked-ether (CctpAdapter, AcrossAdapter): false positive.** Both revert on any value (`NoValue`, tested).
- **Medium, unused-return (16).** Return values of Morpho, Aave, OFT and Chainlink calls. The effects are checked separately, or the ignored part isn't needed.
- **Medium, incorrect-equality (7).** Deliberate zero checks and bucket comparisons.
- **Medium, divide-before-multiply (2).** `_value` divides by the oracle scale before applying the 150% factor. The loss is under two of the loan token's smallest units per asset.
- **Medium, uninitialized-local (1).** `value` in `borrow` is an accumulator that starts at zero.
- **Low.** Calls in loops (bounded by the loan's asset list), events after calls, timestamps used for deadlines, zero-address checks and one shadowed name.

## 8. Tests

- **Unit and fuzz tests.** 169 pass and none fail. The 10 skipped tests are the fork tests, which run in their own workflow.
- **Hostile owner.** `test/VaultHostileOwner.t.sol` runs random sequences of owner actions with a loan open, a token that calls back into the vault in the middle of a transfer, and refinancings that succeed in both directions. A separate test requires every action to have succeeded at least once, so a test in which everything reverts can't pass.
- **Would the tests catch the old bugs?** We put them back one at a time:
  - without the C-1 checks, the unit test and the random test both fail;
  - without the holdings check, seven tests fail, the random one included;
  - without the earlier check that flash-loaned money isn't collateral, only the unit test fails.
- **Main-network fork tests.** Workflow `contracts-fork.yml`; no keys, no transactions. The simulated chain runs current rules, and our contracts stay compiled for the EVM version they ship with:
  - the vault's own `bridge()` through CCTP V2, USDT0 and Across V3, each to the vault's own address on the other network, and USDT0 from every network it is on except Tempo;
  - the same vault address on Base, Ethereum and Robinhood Chain;
  - a passkey smart account owning a vault;
  - sale adapters against Uniswap;
  - custody of real tokenized stocks;
  - Morpho refinancing.
- **Coverage** of the contracts in scope:

| Contract | Lines | Branches |
|---|---|---|
| LombardMarketV2 | 99% | 95% |
| LombardVault | 99% | 60% |
| VaultFactory | 100% | 93% |
| ChainlinkOracle | 95% | 92% |
| PushOracle, RollingLimit, QuoteAdapter, CctpAdapter, Usdt0Adapter | 100% | 100% |
| AcrossAdapter | 100% | 60% |
| StockMarkets | 89% | 67% |
| StockPriceFeed | 90% | 50% |
| PoolAdapter | 90% | 67% |
| Swapper | 100% | 50% |
| Create3 | 92% | 0% (two branches) |

The branches left are mostly refusals no test triggers. LombardVault's 60% is the figure we would most like the auditors to look behind.

## 9. What we ask the auditors to focus on

1. Can anything but the owner's own saved addresses or the market's two rules move a vault's tokens or native coin?
2. Is the holdings check complete? Can pledged value leave without lowering a balance it measures, or during a call it doesn't cover?
3. Can anything useful happen between the start and the end of a refinancing, including through token callbacks or a listed venue?
4. Can the 150% rule for old prices, the rolling limit or the level range be used against a lender or a borrower?
5. Are the CREATE3 addresses, the stored bytecode and the main-network script sound, given that they can't be repaired later?
6. Are the bridge integrations right, including refunds to the vault when an Across fill expires?

## 10. Known limitations

- **Cross-currency lending** (a loan in one currency against collateral priced in another) is unsupported until independently validated. Naira loans against US-listed and crypto collateral are approved.
- **Admin keys.** The factory admin, market owner and bridge owner are single keys on test networks. See section 4 for main networks.
- **The factory's market is set once.** A faulty market would mean a new factory and new vault addresses.
- **StockPriceFeed has no age check for Morpho.** If pushes stop, Morpho keeps lending at the last price. `ChainlinkOracle` does refuse an old price.
- **An old price favours the borrower.** The 150% rule can delay a justified margin call while a feed is down.
- **A lender that is a contract** needs a way to call `writeOff`. LiquidityVault (out of scope) doesn't have one yet.
- **A native coin with an ERC-20 of its own.** The holdings check covers the case the review described. Each new network should still be checked before it is set up.
- **Tempo** has no native coin. Vaults and loans run there on the test network, but USDT0 leaves Tempo only with a LayerZero fee paid in a token, which `Usdt0Adapter` does not do. USDT can arrive there.
- **Across.** The adapter calls `depositV3` with the route parameters from Across's quote. Across now recommends taking the deposit target from each quote. If Across retires `depositV3`, the adapter must be replaced.
- **A stolen owner key.** The owner can add a withdrawal address and use it at once. Only collateral pledged to a loan is protected from the owner's own key.
- **The loan's token as collateral.** An honest refinancing whose new loan counts the flash-loaned token as collateral is refused. The owner repays the Morpho loan first in that case.

## 11. Test-network deployment

This version runs on 15 test networks, all from the stored bytecode. On all of them:

- Factory: `0xFCAc5095d1b8292E397559529A283de1FC4206f2`
- Vault implementation: `0x7D250429Af97303dC3eFA04296ADeD0890f63f0d`
- The test deployer's vault: `0x7385eEA9Ab3a4d1d31cA303627C03352fb287eED`

| Network | Chain id | Market | CCTP adapter |
|---|---|---|---|
| Arbitrum Sepolia | 421614 | `0x7a44c2bb9ACA03D2BCa7d90d318bFA79432d712b` | `0x73FfB01279738F8D2672DacDD21B912D9CF82cF8` |
| Arc testnet | 5042002 | `0x76dA1b0E0972Ab76aA9138546418483Ae734d5E1` | `0x49d705Bb2822D6cc44391bb10612e1d6c8d44264` |
| Avalanche Fuji | 43113 | `0x941AE4Bdcf657487C76b777Bcf5be52d453ca729` | `0x4791e7FCCc78F7CCE57c8A899b49e17Dd1c1D84d` |
| BNB Chain testnet | 97 | `0x6EC1fA93c589D4350Bf888C11B9ed702bFEB72a1` | – |
| Base Sepolia | 84532 | `0x941AE4Bdcf657487C76b777Bcf5be52d453ca729` | `0x4791e7FCCc78F7CCE57c8A899b49e17Dd1c1D84d` |
| Ink Sepolia | 763373 | `0xfB0D669708118b4655126c1d60C60a8CcF9bAa5C` | `0x577c5c309d258e2F7e3a84cD5fCb1B4963bd64da` |
| Monad testnet | 10143 | `0x97947ACE81a8f6e4d8dF80Aa66382DC51518C58D` | `0xE58EcfC93c70a2d708B21C4f333606385dF01e83` |
| OP Sepolia | 11155420 | `0xfB0D669708118b4655126c1d60C60a8CcF9bAa5C` | `0x577c5c309d258e2F7e3a84cD5fCb1B4963bd64da` |
| Plasma testnet | 9746 | `0x941AE4Bdcf657487C76b777Bcf5be52d453ca729` | `0x4791e7FCCc78F7CCE57c8A899b49e17Dd1c1D84d` |
| Polygon Amoy | 80002 | `0x0aeCb0a39430419A0715b1D98f032b72859f4852` | `0xFA0f0530df4e59A12650FFFfbCD3a280F024A0a8` |
| Robinhood Chain testnet | 46630 | `0x7F76a706E172D8b42507B9332d24D06E77eF28B4` | – |
| Stable testnet | 2201 | `0x1BF5D1F6E80009065836B102f919E12B35737B64` | – |
| Tempo testnet | 42431 | `0x97947ACE81a8f6e4d8dF80Aa66382DC51518C58D` | – |
| Unichain Sepolia | 1301 | `0x7a44c2bb9ACA03D2BCa7d90d318bFA79432d712b` | `0x73FfB01279738F8D2672DacDD21B912D9CF82cF8` |
| X Layer testnet | 1952 | `0x17c2Dc18A2794807936CB6F4F937Ed1915b6521B` | `0x6359521A7BbAB23BB664268C91023B74a86eAf08` |

On Arc testnet, StockMarkets is `0x6A9Cb774e6FcD9508d7c73771aa6994B4Fa965bF` with 11 markets, priced by the separate price key, and the test vault borrowed 50 test dollars against 1 TSLA there.

An end-to-end CCTP send moved 1 USDC from the vault on Arc to the same vault address on Avalanche Fuji (sent in `0x499d8d8fdd111932267f1705e2e319bc210efa8d15272d9c7895d50664ccf0a7`, received in `0x83c77fd3db4b177c79f39c3690f9779949527e3d6df1626ec617ac9fb047c7ca`).

Ethereum Sepolia is not finished: a gas price spike there stopped the deploy after the implementation and the factory, which are at the same addresses.

The factory's address comes from its first admin and its code. Main networks will therefore have a different address from these, again the same on every network.

**USDT.** We found no USDT0 test deployment to use, so its sends are proven on main-network forks: the vault sends USDT to its own address on Ethereum from Arbitrum, OP Mainnet, Polygon, Unichain, Ink, Monad, Plasma, X Layer and Stable, and from Ethereum to Arbitrum (`test/ForkUsdt0.t.sol`, `test/ForkVaultBridges.t.sol`). Each network's USDT0 contract is taken from Tether's own contract on Ethereum, and only where both name each other (`research/data_sources/usdt0_networks.py`). Base, BNB Chain, Avalanche and Robinhood Chain have no USDT0.

**Ethereum's contract size and gas.** Ethereum Sepolia now charges far more for creating contracts than Foundry assumes, so deploys there use the network's own estimate. LombardMarketV2 is close to the size limit and is the most expensive part.
