# Smart-contract audit scope: Lombard vaults and Lombard Markets

Prepared 25 December 2026. Borrowers hold collateral in their own vault, borrow against it from Lombard, Aave or Morpho, and move it between networks.

**Who has reviewed this code.** AI agents only, in rounds, each round by agents who had no part in writing the code or the fixes (section 5). No outside firm has audited it. This document is written so that a firm can start from it. It replaces every earlier version, including the packages frozen on 24 December.

This is the whole Lombard vault product. The Tiva wallet infrastructure (user wallets, partner treasuries, the master wallet, card spending) is a separate product with its own contracts (`wallets/`), described in `docs/product/TIVA_WALLETS.md`. Nothing outside Lombard Markets can spend from a Lombard vault.

Repository: `tiva-dev/collateral-risk-engine` (public). The contracts live in `contracts/` (Foundry 1.5.1, Solidity 0.8.24, OpenZeppelin 5.1.0). The audit freeze is commit `d0d3758` on `consolidated/institutional`, for everything in `contracts/`. No later change to `contracts/` is covered.

## 1. Contracts in scope

| Contract | File | Lines (code) |
|---|---|---|
| VaultFactory | `src/v2/VaultFactory.sol` | 130 |
| Create3 | `src/v2/Create3.sol` | 25 |
| LombardVault | `src/v2/LombardVault.sol` | 294 |
| LombardMarketV2 | `src/v2/LombardMarketV2.sol` | 699 |
| Usdt0Adapter | `src/bridges/Usdt0Adapter.sol` | 64 |
| AcrossAdapter | `src/bridges/AcrossAdapter.sol` | 50 |
| CctpAdapter | `src/bridges/CctpAdapter.sol` | 41 |
| QuoteAdapter | `src/adapters/QuoteAdapter.sol` | 69 |
| PoolAdapter | `src/adapters/PoolAdapter.sol` | 68 |
| Swapper | `src/adapters/Swapper.sol` | 29 |
| ChainlinkOracle | `src/ChainlinkOracle.sol` | 72 |
| PushOracle | `src/PushOracle.sol` | 60 |
| RollingLimit | `src/RollingLimit.sol` | 34 |
| StockMarkets | `src/stocks/StockMarkets.sol` | 146 |
| StockPriceFeed | `src/stocks/StockPriceFeed.sol` | 50 |
| DeFi (interfaces only) | `src/liquidity/DeFi.sol` | 74 |
| Interfaces (interfaces only) | `src/Interfaces.sol` | 8 |

In total 1,913 lines of code, not counting comments.

**Out of scope:**
- `src/LombardMarket.sol` (v1, superseded).
- The rest of `src/liquidity/` (lender vaults; a second phase, when lending opens).
- `src/testnet/*` (test tokens, a test wrapped-native token and a test interest-rate model).
- Scripts and tests, except `script/DeployMain.s.sol` and `script/Stored.sol`, which fix the main-network addresses and should be read.
- The Solana programs in `solana/` (a separate scope, only needed if Solana vaults go live).

Production runs with lending and automatic collateral sales off. They are in scope anyway, so the sign-off covers them when they are turned on.

## 2. What the system does

**Vault.**
- **Addresses.** Each owner gets one vault, at the same address on every EVM network with standard contract addresses (not ZK Stack chains such as ZKsync Era). The address is CREATE3 from the factory and the owner only. The factory has one address on every network, through CREATE2 salt `lombard-vault-factory-v2`, its first admin and its code. The code carries no metadata hash.
- **Stored bytecode.** The compiled code of VaultFactory, LombardVault and LombardMarketV2 is stored in `contracts/deployments/*.hex`, and only that code is deployed. It matters: solc's output for the same LombardMarketV2 source changes with the other files compiled beside it (it is 24,298 bytes of a 24,576 limit as stored). CI rebuilds with `forge build --force --skip test script`, compares, and checks the size.
- **Implementations.** A vault is an EIP-1167 clone of the factory's implementation at the moment it is created. Later implementations don't change existing vaults. Only the owner can create their own vault, because its code can't change later. The admin can pause new vaults at once.
- **Deposits.** Anyone can send tokens or the native coin to the vault address, even before the vault is deployed. The native coin counts as the wrapped native token and is wrapped when it is pledged or moved.
- **Owner's withdrawals.** The owner moves tokens out only to saved withdrawal addresses, or to the vault's own address (or a saved address) on another network through a listed bridge adapter. After an ownership transfer, the vault no longer sends to its own address elsewhere, because that address belongs to the first owner, and the new owner starts with none of the old owner's saved addresses.
- **Pledged collateral.** Every owner call that can move value ends by comparing the vault's holdings of each pledged asset with what it held before. A call that lowers one reverts. During a refinancing the owner's other calls are refused, and the market opens no loan and adds no asset for that vault, except as the refinancing itself.
- **Market's power.** The market moves tokens only under LombardMarketV2's rules:
  - a collateral withdrawal Lombard's risk signer approved, which covers only the loan's own collateral and only goes to a saved address;
  - a liquidation sale through a listed adapter, with an oracle-based floor. What the adapter doesn't sell returns to the vault.
- **DeFi.** A venue is allowed to take only the amount of the call. Repaying and withdrawing stay possible at a venue taken off the list. With tokens no Lombard loan counts on, the owner can supply the vault's collateral to listed Morpho or Aave venues, borrow there to a saved address, and refinance between Morpho and Lombard in one transaction using Morpho's flash loan.

**Loans.**
- Interest is simple interest on the principal. It is written down only when money moves, so refreshing a loan neither loses nor compounds any.
- **Ceilings.** Whatever Lombard's risk signer signs, no loan opens, and no collateral leaves, past the asset's own ceiling (75% unless the owner set another, never over 90%) or the lender's. Every asset must be sellable at the loan's liquidation level: that level plus the asset's slippage limit stays under 100%.
- **Old prices.** A margin call or a sale goes ahead when one asset's price is old. That asset then counts at 150% of its price, or of the last one used if the feed gives none, in the borrower's favour. A sale still needs a fresh price for the asset being sold. Taking the asset off the list ends the benefit.
- **Margin calls.** An unanswered call allows sales for five days after its deadline. After that the borrower is called again.
- **Added collateral.** The owner can add a listed asset to an open loan only if the vault holds some, its price is fresh, the keeper doesn't set that price, and it is as good as the loan's other assets (sellable, and with a ceiling no lower).
- **Signatures** last at most an hour. Level updates apply in the order they were signed, stay within 20 percentage points of the levels the loan opened with, and wait for the loan's notice period if they are tighter. Tighter ones that still wait when the signer is replaced never take effect. An approval of a withdrawal names how many the loan has had, so two can't both be used on the same collateral.
- **Seller and prices.** The key that sets any price in the loan can't call or sell it.
- **The lender** can sell a loan's collateral itself seven days after maturity, under the same rules as the keeper, but only an asset whose own price comes from an outside feed. It can write off what is left, which closes the loan and frees the vault.

**Prices.**
- `ChainlinkOracle` reads Chainlink's free price feeds for the market and for Morpho: a maximum age and a sane range per feed, and on layer-2 networks the sequencer feed with a one-hour grace period after an outage.
- `PushOracle` holds prices Lombard's price key pushes, each with the time its quote was made. The owner sets the first price. After that the key can move the price at most 15% from any price of the last ten minutes, whatever the number and timing of pushes. The key or the owner can pause it; only the owner's next price ends the pause.

**StockMarkets.**
- Opens Morpho Blue markets for any tokenized stock. Only the owner opens or retires one. Morpho's governance must have enabled the IRM and LLTV.
- Prices come from a Chainlink feed of the token itself (`openWithOracle`). On test networks only, they can come from a `StockPriceFeed` that the updater pushes, under the same rolling limit: 10%, or half of what the market's LLTV leaves if that is less. A contract deployed for a main network has that option switched off for good, because anyone may liquidate on Morpho, so whoever stole the price key could profit from it.

**The keeper** (`app/onchain/keeper.py`, off chain) calls and sells only if the loan is also past its level by prices it reads itself. A price moved on chain, or moved and then paused, makes it do nothing. It never sells an asset whose price on chain is more than 2.5% from the live one. An asset without a live quote counts at the last quote the keeper saw, or the last stored close, and half as much again. Only an asset with none of these counts by its price on chain, ten times over, and it can then hold up a sale: list only assets with a live quote.

## 3. Roles and what each can do

| Role | Holder (test networks) | Can | Cannot |
|---|---|---|---|
| Factory admin | deployer `0x85f2…861F` | Propose an implementation (active after 7 days; the first one at once). Set the market and wrapped native token once each. Add DeFi venues and bridge adapters (usable after 2 days once a vault exists) and remove them at once. Pause new vaults. Hand over to a new admin (two steps). | Change an existing vault's code or address. Move a vault's pledged tokens through a listed venue. |
| Vault owner | the borrower (EOA or passkey smart account) | Everything in §2 for their own vault. Add collateral to a loan. Transfer ownership (two steps). | Move pledged tokens. Send to an unsaved address. |
| Market owner | deployer | List assets with their oracle, staleness, slippage and ceiling. Allow sale adapters. Set the risk signer and keeper. | Move vault tokens directly. |
| Risk signer | `0x99cf…8e4F` (job runner) | Sign loan terms and collateral withdrawals, which need the owner's transaction. Sign level updates, which don't, within 20 points of the opening levels. | Pass an asset's or a lender's ceiling. Sign for longer than an hour. |
| Keeper | `0x7b86…323a` | Call margins; sell collateral of loans past their thresholds, through allowed adapters above the floor. | Act on a loan it sets any price in. Sell more than the target needs, valued at the oracle's price. |
| Lender | anyone | After maturity and seven more days, sell under the keeper's rules. Write the loan off. | Sell an asset whose price is pushed. |
| Price key | PRICE_KEY | Push prices to PushOracle and StockPriceFeed within the rolling limit; pause them. | Call or sell. Set a first price, or end a pause. |
| Bridge adapter owner | deployer | List destinations and routes, with Across's minimum rate. | Touch money in transit, or lift the 0.5% cost ceiling on CCTP and USDT0. |

`docs/governance/MARKETS_KEYS.md` says where each key lives and what to do if one is stolen.

## 4. Trust assumptions the auditors should challenge

1. **The market owner's oracle and adapter lists.** A malicious or compromised market owner could list a bad oracle or adapter and then have collateral sold at bad prices. Before main networks, the owner and the factory admin must be a multisig behind a timelock.
2. **The first factory admin.** It is part of every address and controls every network not set up yet, for good. On main networks it must be the multisig from the start. `DeployMain.s.sol` refuses an admin with no code. The admin should set up every planned network before any address is published there.
3. **The risk signer.** It approves loans and collateral withdrawals. The contract holds both to the ceilings. Before it signs, the job runner reads the vault, the loan and the offer from the chain again, checks stored live quotes against its own, and signs nothing if its value of the collateral and the chain's are more than 10% apart.
4. **The factory's lists.** A listed bridge adapter receives approval only for the amount the owner sends, inside the owner's own transaction.
5. **The price key.** Only where Chainlink has no feed. The limit slows a stolen key but doesn't stop it. Alone it can't make money from Lombard's market: the keeper holds back, and a lender can't sell on a pushed price. It can stop calls and sales until someone replaces it, and the keeper reports that, also when a price kept too high hides a bad loan.
6. **External protocols.** Circle CCTP V2, USDT0 (LayerZero OFT), Across V3, Morpho Blue, Aave V3, Uniswap and Chainlink.

## 5. The reviews and what changed

Every finding below that is marked fixed has a test that fails if the problem comes back, unless the text says otherwise.

**Security review, 24 December 2026** (21 findings: 1 critical, 2 high, 9 medium, 9 low). All addressed. The tests are in `test/Review.t.sol`. The ones that shaped the design:

| Finding | Change |
|---|---|
| A loan could be opened against flash-loaned collateral. | The market refuses a loan or an added asset while the vault is refinancing, unless the vault itself is calling, and the vault refuses every owner call during it. |
| After an ownership transfer, the vault's address on other networks still belongs to the old owner. | A transferred vault can't bridge to its own address, and saved addresses don't carry over. |
| One keeper key could set the price and sell. | Separate keys, enforced by the market for every price in the loan. |
| Pledged value could leave through Aave or a bridge. | Every owner call ends by comparing the vault's holdings of each pledged asset with what it held before. |
| A comment changed every vault's address. | Stored bytecode with no metadata, which CI rebuilds and compares. |

**Agents' audit, first round, 25 December 2026** (six agents). The tests are in `test/AgentAudit.t.sol` and `test/VaultCollusion.t.sol`:

| Finding | Severity | Change |
|---|---|---|
| Nothing on chain limited the LTV Lombard's risk key could sign. | High | A ceiling per asset, and the lender's own, for loans, approvals and withdrawals. |
| The price key alone could profit, by walking a pushed price and liquidating on Morpho. | High | Pushed Morpho feeds are for test networks only. The keeper compares prices with live ones. |
| An answered margin call stayed live for good. | High | Calls lapse, and `refresh` clears one that was answered. |
| The seller could set the price of another asset in the loan. | High | The check covers every price in the loan. |
| One asset with no price, or a zero one, blocked every call and sale. | Medium | It counts at 150% of its last price. Taking it off the list ends that. |
| Level updates could be replayed out of order, or restart the notice period. | Medium | They apply in the order signed. |
| A venue taken off the list locked the money in it. | Medium | Repaying and withdrawing stay possible. |
| Prices pushed late looked new. | Medium | Each price carries the time of its quote. |
| Leftover allowances, unchecked flash-loan data, a bridge's fee counted as collateral, and others. | Low | Fixed. |

**Agents' audit, second round, 25 December 2026** (four new agents, told to break those fixes). They found serious gaps in them:

| Finding | Severity | Change |
|---|---|---|
| One unit of a listed stock, added by the borrower, stopped the keeper calling or selling a loan whenever that stock's market was closed. | High | The keeper judges a loan by value. An asset with no live price counts for a little more than its last price, and never stops the rest. |
| A stolen price key could move a price, then pause it, and the keeper would sell a healthy loan. | High | The keeper acts only if the loan is past its level by prices it reads itself. |
| The borrower could add an asset that made calls and sales impossible. | High | An added asset must be held, priced by someone else than the keeper, and as good as the rest. |
| The new rules never switched on for recorded networks, an empty network answer hid a loan, and a live quote could be refused as newer than the last block. | High | Fixed in the back end. |
| A thief with the price key and its own loan offer could take an overdue loan's collateral. | Medium | A lender can't sell on a pushed price. |
| An approval could open a loan past the LTV Lombard signed. | Low | The request keeps the signed limit. |
| A venue taken off the list could take the vault's whole balance of a token on a small repayment. | Low | It is allowed only the repayment. |
| A signature from a stolen risk key blocked honest level updates for a day. | Low | Signatures last an hour. |

**Agents' audit, third round, 25 December 2026** (three new agents, told to break the second round's fixes). None of the attacks works without a stolen key or login:

| Finding | Severity | Change |
|---|---|---|
| The price service's database login could put its own prices in a queued job, and the risk signer signed against them. | High | The signer builds the job again from the chain and its own prices. That login can't change jobs, closing prices or price sources. |
| The same login could rewrite a finished job, and so the transaction a Solana borrower is asked to sign. | High | It can't change jobs. Only Lombard's own instructions are handed to a wallet. |
| With a stolen price key and one missing quote, the keeper sold a healthy loan. | High | It asks for the last trade itself, keeps old quotes with their time, and never lets a pushed price alone make a loan look bad. |
| An oracle that fails stopped the keeper on the whole loan. | Medium | It counts as no price, as in the contract. |
| After a restart at a weekend, a bad loan with stock in it waited until Monday. | Medium | Same change as for the missing quote. |
| Tighter levels signed with a stolen key took effect after the key was replaced. | Medium | They end with the key, if they still waited. |
| A crumb of an asset with a pushed price ended the lender's right to sell. | Medium | Only the price of the asset being sold matters. |
| Two withdrawal approvals, each judged alone, could both be used. | Medium | An approval is for the next withdrawal only. |
| A price kept too high hid a bad loan; dust stopped a loan's daily level check; a very long pass held back the last loans. | Low | Reported; left out; quotes are renewed. |
| Any wallet can sign for itself, so fresh wallets could fill the queue kept for signed requests. | Low | Open. It needs a vault with collateral each, and today only invited wallets can ask. |

**Agents' audit, fourth round, 25 December 2026** (a new agent, told to break the third round's fixes; the same agent then checked what was changed for it):

| Finding | Severity | Change |
|---|---|---|
| A stored quote with a true middle and a made-up spread got a healthy loan's levels tightened. | High | Only a narrow quote that the signer sees itself is used. |
| Replacing the signer a second time brought a stolen signer's dead levels back. | High | Each update remembers which signer signed it. |
| Hours of walking a pushed price, then one failed quote request, still made the keeper sell a healthy loan. | High | The keeper remembers every quote it has seen, and falls back to the last stored close. |
| A small part of a loan in an asset with no quote stopped its sale. | Medium | Same change. What is left: an asset with no quote and no stored close. |
| Reports that missed some loans, dust the engine can't judge, finished jobs added to the queue, a pushed price whose key was set to zero, old prices of an asset taken off the list. | Low | Fixed. |

After these changes the same agent found nothing High or Medium left in the lending contracts, the keeper or the signer. It had no access to live networks, real price providers or the cloud settings.

## 6. Main networks: what must be true first

- An outside firm's audit of this code, or the owner's written decision to go without one.
- The factory admin, the market owner and the bridge owner are a Safe multisig, deployed on that network first. `DeployMain.s.sol` checks its owners, threshold, modules and guard, and prints its code's address for a person to check.
- `markets_split_keys` is on, so the price key, the keeper key and the risk signer live in separate services, and the risk signer is a Cloud KMS key. The KMS key is written in `infra/` and switched off (`markets_kms_signer`, then `markets_kms_signer_in_use` together with `setKeys` on each market).
- Every asset has a Chainlink feed of its own (what exists on each network: `docs/product/CHAINLINK_FEEDS.md`). Its age limit, slippage and ceiling are set for it, and never both a coin's own ERC-20 and its wrapped form are listed.
- The rehearsal passes: margin call, sale, outages and each stolen key (`docs/operations/MARKETS_REHEARSAL.md`). It passes on a private chain, with this version's stored contracts, the deploy script and the keeper's own loop, and CI repeats it. A live drill on OP Sepolia took the price key's right away and gave it back (26 December). Still to do: one margin call and sale on a public test network, and a new key put in place in the cloud.

## 7. Static analysis (Slither 0.11.3, in CI)

Slither runs on every contracts change and fails the build on a High finding not listed here. It reports 156 findings: 1 High, 39 Medium and 116 Low.

- **High, arbitrary-send-erc20 in `QuoteAdapter.sell`: false positive.** The `from` is a maker on the owner's list, the maker signed the quote (EIP-712, any EIP-1271 wallet), and each nonce is used once.
- **Medium, reentrancy-no-eth (5).**
  - `LombardMarketV2.liquidate` and `repay` are `nonReentrant`, as is every other function that changes a loan.
  - `StockMarkets.open` and `openWithOracle` are owner-only and call only Morpho Blue and a feed they just deployed.
- **Medium, locked-ether (CctpAdapter, AcrossAdapter): false positive.** Both revert on any value (`NoValue`, tested).
- **Medium, unused-return (16).** Return values of Morpho, Aave, OFT and Chainlink calls. The effects are checked separately, or the ignored part isn't needed.
- **Medium, incorrect-equality (13).** Deliberate zero checks and bucket comparisons.
- **Medium, divide-before-multiply (1).** `_values` divides by the oracle scale before applying the 150% factor. The loss is under two of the loan token's smallest units per asset.
- **Medium, uninitialized-local (2).** `value` and `room` in `_within` are accumulators that start at zero.
- **Low.** Calls in loops (bounded by the loan's asset list), events after calls, timestamps used for deadlines, zero-address checks, one shadowed name, and an answer of any size taken from an oracle the owner listed.

## 8. Tests

- **Unit and fuzz tests.** 213 pass and none fail. The 10 skipped tests are the fork tests, which run in their own workflow.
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
| LombardMarketV2 | 99% | 94% |
| LombardVault | 99% | 76% |
| VaultFactory | 100% | 87% |
| ChainlinkOracle | 94% | 100% |
| PushOracle, RollingLimit, CctpAdapter, Usdt0Adapter | 100% | 100% |
| QuoteAdapter | 100% | 88% |
| AcrossAdapter | 100% | 60% |
| StockMarkets | 92% | 68% |
| StockPriceFeed | 100% | 50% |
| PoolAdapter | 92% | 67% |
| Swapper | 100% | 50% |
| Create3 | 92% | 0% (two branches) |

The branches left are mostly refusals no test triggers. LombardVault's 76% is the figure we would most like the auditors to look behind.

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
- **An old price favours the borrower.** The 150% rule can delay a justified margin call while a feed is down, and can hide a loan that is already under water. The owner ends it by taking the asset off the list.
- **A lender's own sale** may bring as little as the asset's slippage limit allows, and the lender can be on the other side of it. Set tight slippage limits.
- **A lender that is a contract** needs a way to call `writeOff`, `approveRequest` and `liquidate`. LiquidityVault (out of scope) doesn't have them yet.
- **A native coin with an ERC-20 of its own.** The holdings check covers the case the review described. If both the coin's ERC-20 and its wrapped form are listed, the same coin counts twice, so never list both. Where the gas coin itself is pledged (USDC on Arc), a bridge that charges a fee in it is refused while a loan is open.
- **Plain transfers of the native coin.** Once a vault exists, a transfer that allows exactly 21,000 gas, or one made with Solidity's `transfer`, is refused and stays with the sender. Exchanges must be tested before they are named as supported.
- **Tokens whose balances change by themselves** must be wrapped before they are listed or supplied to Morpho.
- **Tempo** has no native coin. Vaults and loans run there on the test network, but USDT0 leaves Tempo only with a LayerZero fee paid in a token, which `Usdt0Adapter` does not do. USDT can arrive there.
- **Across.** The adapter calls `depositV3` with the route parameters from Across's quote. Across now recommends taking the deposit target from each quote. If Across retires `depositV3`, the adapter must be replaced.
- **A stolen owner key.** The owner can add a withdrawal address and use it at once. Only collateral pledged to a loan is protected from the owner's own key.
- **The loan's token as collateral.** An honest refinancing whose new loan counts the flash-loaned token as collateral is refused. The owner repays the Morpho loan first in that case.

## 11. Test-network deployment

This version runs on all 16 EVM test networks, from the stored bytecode. On all of them:

- Factory: `0xc41686f3af7E9F0caDaA4d366ACf70Ee43Bbf5F1`
- Vault implementation: `0x6c4C59e214Dcc9f69282c2Df2790E70101544360`
- The test deployer's vault: `0x35782DeF85081549d29acB22471a3348BAc51BFF`

| Network | Chain id | Market | CCTP adapter |
|---|---|---|---|
| Arc testnet | 5042002 | `0x189d70AFA3cD12A73aFc617a4705fcca416d6086` | `0x81612d1cE0D39dE598082976FfB076B3f39a9f96` |
| Arbitrum Sepolia | 421614 | `0xd6C4e8d34dae256c33d5DC85D8F42816358dEC76` | `0x73fE1a5CA32A8F52D8B0cb883e351d2518721A00` |
| Avalanche Fuji | 43113 | `0x365e8CA90F3C62dc9A67a3D73E06557B82B3A799` | `0x002A899D1ffEe4778c14D2D02efE31299aF55eCd` |
| BNB Chain testnet | 97 | `0xCF5A70D11498f5a93e222331Fe4d68933a7879b8` | – |
| Base Sepolia | 84532 | `0xF6E46A7e09b18F69DD14A80b95C8a217b73473bF` | `0x002A899D1ffEe4778c14D2D02efE31299aF55eCd` |
| Ethereum Sepolia | 11155111 | `0x3730a8660D1579A4e3558a935DAA2b08AeCf9d94` | `0x234BAa1b4b1701CC4bCCFDBDe67765B1c5c8A219` |
| Ink Sepolia | 763373 | `0x3Ff5D0c6EDEB9B43CC17e458F1DCB0368C8f728D` | `0x32D9917FF10C9F7E4D1De22Ed9A31485CFCC8af1` |
| Monad testnet | 10143 | `0x1d7B498c61D5B98E3946C51691bCdA82D4634411` | `0x7ef0fE882094e05588b7010608E382695882783D` |
| OP Sepolia | 11155420 | `0x3Ff5D0c6EDEB9B43CC17e458F1DCB0368C8f728D` | `0x32D9917FF10C9F7E4D1De22Ed9A31485CFCC8af1` |
| Plasma testnet | 9746 | `0xF6E46A7e09b18F69DD14A80b95C8a217b73473bF` | `0x32D9917FF10C9F7E4D1De22Ed9A31485CFCC8af1` |
| Polygon Amoy | 80002 | `0x3a5bAB21Ad2Dd80531b7957e9bC379BFA8A7d866` | `0x3cAd75FFcC9643fAB75f1ca1A0b9C261F65613a8` |
| Robinhood Chain testnet | 46630 | `0x4354b10cAB063a4a75D202039a3172605863F05D` | – |
| Stable testnet | 2201 | `0xE96AA642c4717B653F9CF3Dafd579660817535e4` | – |
| Tempo testnet | 42431 | `0xaF71148af54756D91fe7eAe0BB0ca030443734D3` | – |
| Unichain Sepolia | 1301 | `0xd6C4e8d34dae256c33d5DC85D8F42816358dEC76` | `0x73fE1a5CA32A8F52D8B0cb883e351d2518721A00` |
| X Layer testnet | 1952 | `0x5A2Ed386F8D85E5959C1cb4900F20692eD8Ec060` | `0x577c5c309d258e2F7e3a84cD5fCb1B4963bd64da` |

Ethereum Sepolia, Arbitrum Sepolia and Monad testnet were deployed last, in the evening of 25 December. The first run on Ethereum Sepolia stopped at a lagging public node, and a second one went on from its market, so that market also lists a few test tokens that nothing uses.

On Arc testnet, StockMarkets is `0xb1A7fcD6F8A10D913e628966fB6C78e48519b2d8` with 11 markets, priced by the separate price key, and the test vault borrowed 50 test dollars against 1 TSLA there.

An end-to-end CCTP send moved 1 USDC from the vault on Arc to the same vault address on Avalanche Fuji (sent in `0x5742af4f381d1ce3660e756b6b0e11821a0b37e5db3a7ecb47a0cd77dddeecc3`, received in `0x171fe33baccd3ed9eb8f2e64c5de1bdb3edb7bbc888fad4a74d214aaa79effa5`).

The factory's address comes from its first admin and its code. Main networks will therefore have a different address from these, again the same on every network.

**USDT.** We found no USDT0 test deployment to use, so its sends are proven on main-network forks: the vault sends USDT to its own address on Ethereum from Arbitrum, OP Mainnet, Polygon, Unichain, Ink, Monad, Plasma, X Layer and Stable, and from Ethereum to Arbitrum (`test/ForkUsdt0.t.sol`, `test/ForkVaultBridges.t.sol`). Each network's USDT0 contract is taken from Tether's own contract on Ethereum, and only where both name each other (`research/data_sources/usdt0_networks.py`). Base, BNB Chain, Avalanche and Robinhood Chain have no USDT0.

**Ethereum's contract size and gas.** Ethereum Sepolia now charges far more for creating contracts than Foundry assumes, so deploys there use the network's own estimate. LombardMarketV2 is close to the size limit and is the most expensive part.
