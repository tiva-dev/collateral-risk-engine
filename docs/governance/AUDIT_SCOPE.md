# Smart-contract audit scope: Lombard vaults and Lombard Markets

Prepared 24 December 2026 for an external security audit and sign-off. Borrowers hold collateral in their own vault, borrow against it from Lombard, Aave or Morpho, and move it between networks.

This is the whole Lombard vault product. The Tiva wallet infrastructure (user wallets, partner treasuries, the master wallet, card spending) is a separate product with its own contracts and its own audit later. Nothing outside Lombard Markets can spend from a Lombard vault.

Repository: `tiva-dev/collateral-risk-engine` (public). The contracts live in `contracts/` (Foundry, Solidity 0.8.24, OpenZeppelin 5.1.0). The audit freeze is commit `2a137580c4d6eec51160abc50dec0c1b925f3677` on `consolidated/institutional`, for everything in `contracts/`. No later change to `contracts/` is covered.

## 1. Contracts in scope

| Contract | File | Lines (code) |
|---|---|---|
| VaultFactory | `src/v2/VaultFactory.sol` | 96 |
| Create3 | `src/v2/Create3.sol` | 25 |
| LombardVault | `src/v2/LombardVault.sol` | 250 |
| LombardMarketV2 | `src/v2/LombardMarketV2.sol` | 534 |
| Usdt0Adapter | `src/bridges/Usdt0Adapter.sol` | 52 |
| AcrossAdapter | `src/bridges/AcrossAdapter.sol` | 30 |
| CctpAdapter | `src/bridges/CctpAdapter.sol` | 29 |
| QuoteAdapter | `src/adapters/QuoteAdapter.sol` | 66 |
| PoolAdapter | `src/adapters/PoolAdapter.sol` | 61 |
| Swapper | `src/adapters/Swapper.sol` | 24 |
| PushOracle | `src/PushOracle.sol` | 27 |
| StockMarkets | `src/stocks/StockMarkets.sol` | 124 |
| StockPriceFeed | `src/stocks/StockPriceFeed.sol` | 36 |
| DeFi (interfaces only) | `src/liquidity/DeFi.sol` | 74 |
| Interfaces (interfaces only) | `src/Interfaces.sol` | 8 |

In total 1,436 lines of code, not counting comments.

**Out of scope:**
- `src/LombardMarket.sol` (v1, superseded).
- The rest of `src/liquidity/` (lender vaults; a second phase, when lending opens).
- `src/stocks/StreamsStockFeed.sol` (Chainlink Data Streams is a paid product we don't use; the contract stays in the repository unused).
- `src/testnet/*` (test tokens, a test wrapped-native token and a test interest-rate model).
- Scripts and tests.
- The Solana programs in `solana/` (a separate scope, only needed if Solana vaults go live).

Production runs with lending and automatic collateral sales off. They are in scope anyway, so the sign-off covers them when they are turned on.

## 2. What the system does

**Vault.**
- **Addresses.** Each owner gets one vault, at the same address on every EVM network: CREATE3 from the factory and the owner only. The factory has one address on every network, through CREATE2 salt `lombard-vault-factory-v2` and its first admin (section 10). A vault is an EIP-1167 clone of the factory's implementation at the moment it is created. Later implementations don't change existing vaults.
- **Deposits.** Anyone can send tokens or the native coin to the vault address, even before the vault is deployed. The native coin counts as the wrapped native token and is wrapped when it is pledged or moved.
- **Owner's withdrawals.** The owner moves tokens out only to saved withdrawal addresses, or to the vault's own address (or a saved address) on another network through a listed bridge adapter. A token pledged to an open Lombard loan or a pending request never leaves this way.
- **Market's power.** The market moves tokens only under LombardMarketV2's rules:
  - a collateral withdrawal Lombard's risk signer approved, which covers only the loan's own collateral and only goes to a saved address;
  - a liquidation sale through a listed adapter, with an oracle-based floor.
- **DeFi.** With tokens no Lombard loan counts on, the owner can supply the vault's collateral to listed Morpho or Aave venues, borrow there to a saved address, and refinance between Morpho and Lombard in one transaction using Morpho's flash loan.

**StockMarkets.**
- Opens Morpho Blue markets for any tokenized stock. Morpho's governance must have enabled the IRM and LLTV.
- Prices come from Chainlink's free price feeds where one exists (`openWithOracle`). Otherwise they come from a Lombard StockPriceFeed that the keeper pushes. Within any ten minutes the keeper may move a price at most 25%, however many updates it sends. The owner is exempt, for splits and corporate actions.

## 3. Roles and what each can do

| Role | Holder (test networks) | Can | Cannot |
|---|---|---|---|
| Factory admin | deployer `0x85f2…861F` | Propose an implementation (active after 7 days; the first one at once). Set the market and wrapped native token once each. Add or remove DeFi venues and bridge adapters. Hand over to a new admin (two steps). | Touch any vault's tokens. Change an existing vault's code or address. |
| Vault owner | the borrower (EOA or passkey smart account) | Everything in §2 for their own vault. Add collateral to a loan. Transfer ownership (two steps). | Move pledged tokens. Send to an unsaved address. |
| Market owner | deployer | List assets with their oracle, staleness and slippage. Allow sale adapters. Set the risk signer and keeper. | Move vault tokens directly. |
| Risk signer | `0x99cf…8e4F` (back end) | Sign loan terms and collateral withdrawals. | Act without the owner's transaction. |
| Keeper | `0x7b86…323a` | Liquidate loans past their thresholds, through allowed adapters above the floor. Push stock prices. | Sell below the floor. Sell more than the target needs. |

## 4. Trust assumptions the auditors should challenge

1. **The market owner's oracle and adapter lists.** A malicious or compromised market owner could list a bad oracle or adapter and then liquidate at bad prices. Before main networks, the owner and the factory admin will be a multisig behind a timelock.
2. **The risk signer.** It approves loans and collateral withdrawals. The contract re-checks the LTV after a withdrawal and limits it to the loan's own collateral.
3. **The factory's lists.** A listed bridge adapter receives approval only for the amount the owner sends, inside the owner's own transaction.
4. **The keeper's stock prices.** Only where Chainlink has no feed. The price can move at most 25% in ten minutes.
5. **External protocols.** Circle CCTP V2, USDT0 (LayerZero OFT), Across V3, Morpho Blue, Aave V3 and Uniswap.

## 5. Findings fixed before the audit (this review)

Each finding has a test that failed on the code before the fix. All are in `test/VaultPledge.t.sol` unless named.

| # | Severity (our view) | Finding | Fix |
|---|---|---|---|
| 1 | High | An owner could repay a Morpho or Aave loan out of the vault with tokens pledged to a Lombard loan. | Repaying refuses pledged tokens. |
| 2 | High | On networks whose gas coin is also a token (USDC on Arc), pledged dollars could leave through `withdrawNative`. | No gas-coin withdrawal while the vault has a loan or request, where the network has no wrapped coin. |
| 3 | High | In a refinancing, flash-loaned money could be counted as the new loan's collateral and then leave to repay the flash loan. | The flash-loaned token can't be collateral of the new loan. |
| 4 | High | A refinancing out of Lombard could draw on pledged tokens to pay another vault's loan. | The same check on the way out. |
| 5 | Medium | A lender blocked by its token's issuer (USDC, USDT) could not be repaid, which trapped the borrower's collateral. | The repayment waits in the market for that lender (`owed`, `claim`), and the loan closes. |
| 6 | Medium | Anyone could add a vault's unpledged token to its loan, which locked it. | Only the vault's owner can. |
| 7 | Medium | One asset's old price stopped part repayments during a margin call, and the sale of the other collateral after maturity. | Neither depends on that price now. An asset can join a loan only with a fresh price. |
| 8 | Medium | The keeper's 25% price step applied per update, so many updates in one transaction could move a price anywhere. | The limit applies per ten minutes. Test: `StockMarkets.t.sol`. |
| 9 | Medium | Lombard's signed collateral withdrawal could move any token in the vault. | It moves only the loan's own collateral. Test: `LombardMarketV2.t.sol`. |
| 10 | Low | Offers and repayments booked the amount asked for, not what arrived, for tokens that take a transfer fee. | They count what arrived. |
| 11 | Low | Bridging wrapped ether with a fee in ether failed, because the fee was wrapped too. | The fee is left out of the wrapping. |
| 12 | Low | An unlimited approval to Morpho was left after a refinancing. | It is cleared. |
| 13 | Low | Usdt0Adapter declared the wrong return types for OFT `send`. | Corrected, and checked against the live contract on an Ethereum fork. |
| 14 | Design | The factory's admin was permanent, so it could not move to a multisig. | It hands over in two steps, and no address changes. |
| 15 | Design | The vault carried card allowances and holds. | Removed. |

## 6. Static analysis (Slither 0.11.3, in CI)

Slither runs on every contracts change (job `analysis` in `.github/workflows/contracts.yml`). On the contracts in scope it reports 116 findings: 1 High, 27 Medium and 88 Low. We triaged them as follows:

- **High, arbitrary-send-erc20 in `QuoteAdapter.sell`: false positive.** The `from` is a maker on the owner's list, the maker signed the quote (EIP-712, any EIP-1271 wallet), and each nonce is used once.
- **Medium, reentrancy-no-eth.**
  - `LombardMarketV2.liquidate` and `repay` are `nonReentrant`, as is every other function that changes a loan. `liquidate` is also keeper-only.
  - `StockMarkets.open` and `openWithOracle` call only Morpho Blue and a feed they just deployed. `push` calls only feeds this contract deployed.
- **Medium, locked-ether (CctpAdapter, AcrossAdapter): false positive.** `bridge` is payable because the shared interface is (USDT0 needs a fee), but both adapters revert on any value (`NoValue`, tested).
- **Medium, unused-return.** These are return values of Morpho and Aave calls whose effects are checked separately: balances measured before and after, positions read back.
- **Medium, incorrect-equality.** These are deliberate zero checks. None compare balances an attacker can change.
- **Medium, uninitialized-local.** `value` in `borrow` is an accumulator that starts at zero.
- **Low and informational.** Calls in loops (bounded by the loan's asset list), events after calls, and timestamps used for deadlines and holds. These are by design.

## 7. Tests

- **Unit and fuzz tests.** `forge test`: 137 passed and 0 failed at the audit commit (15 of them are the market's own tests, which run a second time inside the refusal suite). The 10 skipped tests are the fork tests, which run in their own workflow. `test/VaultRefusals.t.sol` checks what the vault, market and factory must refuse. Fuzz tests cover:
  - the lender never being paid more than the debt;
  - sale floors.
- **Randomised hostile owner.** `test/VaultInvariant.t.sol` makes 25,600 calls to 13 owner actions (withdrawals, bridging, Morpho, Aave repayment, both refinancings, adding collateral), in random order and amounts, with a loan open. The pledged collateral never leaves. With finding 1 put back, the test fails.
- **Main-network fork tests.** Workflow `contracts-fork.yml`; no keys, no transactions:
  - the vault's own `bridge()` through CCTP V2 (burns USDC for Base), USDT0 (locks USDT for Arbitrum, fee quoted on chain) and Across V3 (WETH for Arbitrum), each to the vault's own address on the other network;
  - the same vault address on Base, Ethereum and Robinhood Chain;
  - a passkey smart account owning a vault;
  - sale adapters against Uniswap;
  - custody of real tokenized stocks;
  - Morpho refinancing.
- **On test networks**, with the audit version:
  - It is deployed on 14 networks (section 10).
  - An end-to-end CCTP send moved 1 USDC from a vault on Arc to the same vault address on Ethereum Sepolia (sent in `0x538c722ff7e2743782028159dd77830d93cadf421bde9e77457e785f7e471e2c`, received in `0x73454d0378f30d08e84c3c3c8358faa35b3fcc70144ae3a3c8671f0f1f4d9c69`).
  - On Arc, 11 stock markets were opened on Morpho, and the vault borrowed against 1 TSLA.
- **Coverage** of the contracts in scope: **96% of lines and 85% of branches**. `forge coverage` also runs in CI over the whole folder.

| Contract | Lines | Branches |
|---|---|---|
| VaultFactory | 100% | 100% |
| LombardVault | 90% | 69% |
| LombardMarketV2 | 99% | 95% |
| StockMarkets | 89% | 69% |
| StockPriceFeed | 89% | 50% |
| PushOracle, QuoteAdapter, CctpAdapter, Usdt0Adapter, AcrossAdapter | 100% | 100% |
| PoolAdapter | 89% | 60% |
| Swapper | 100% | 0% (one branch) |
| Create3 | 92% | 0% (two branches) |

LombardVault's Aave paths are covered by the fork tests, which these figures leave out.

## 8. What we ask the auditors to focus on

1. Can anything but the owner's own saved addresses or the market's two rules move a vault's tokens or native coin?
2. Can the native coin, the DeFi paths or ownership transfer be used to move pledged collateral?
3. Can liquidation, the oracle checks or the refinancing flash loan be abused (price staleness, rounding, rebasing or fee-on-transfer tokens)?
4. Are the CREATE3 vault addresses and the implementation delay sound on every EVM chain, including chains where native-coin semantics differ?
5. Are the adapters' integrations right: CCTP V2 `depositForBurn`, USDT0 `send` and Across `depositV3` (including refunds to the vault when a fill expires)?

## 9. Known limitations

- **Cross-currency lending** (a loan in one currency against collateral priced in another) is unsupported until independently validated. Naira loans against US-listed and crypto collateral are approved.
- **Across.** The adapter calls `depositV3` with the route parameters from Across's quote. Across now recommends taking the deposit target from each quote. If Across retires `depositV3`, the adapter must be replaced. The fork test shows it works today.
- **Admin keys.** The factory admin and market owner are single keys on test networks. They become a multisig with a timelock before main-network deployment.
- **A stolen owner key.** The owner can add a withdrawal address and use it at once. Only collateral pledged to a loan is protected from the owner's own key.
- **The loan's token as collateral.** Finding 3's rule also refuses an honest refinancing whose new loan counts the flash-loaned token as collateral. The owner repays the Morpho loan first in that case.
- **An answered margin call** is cleared by anyone calling `refresh`. If nobody does and the price falls again, the old deadline still stands. Lombard's keeper calls it on every pass (it did not before this review).

## 10. Test-network deployment

The audit version runs on 14 test networks. On all of them:

- Factory: `0x29569497A114f0F6abACc191AbA6B0a49a291feF`
- Vault implementation: `0x13Ca3b08692FEAcEb429f96648ae435526709F21`
- The test deployer's vault: `0x43DB1A332B4965c21e1e9c459c0385ecEf2cA7D6`

| Network | Chain id | Market | CCTP adapter |
|---|---|---|---|
| Arbitrum Sepolia | 421614 | `0x0dBC9dA600E05ea5df3d890d1813FF336757F2b6` | `0xb4Ea9c4656B4E6D886f74a725F1239Dc02eE8106` |
| Arc testnet | 5042002 | `0xD706Eb379E2e1bcf830D71C507F01328Ec8a237b` | `0xf9ee160b92156ec6E003612787AC8E50281aEC7E` |
| Avalanche Fuji | 43113 | `0x0dBC9dA600E05ea5df3d890d1813FF336757F2b6` | `0xb4Ea9c4656B4E6D886f74a725F1239Dc02eE8106` |
| BNB Chain testnet | 97 | `0x17c2Dc18A2794807936CB6F4F937Ed1915b6521B` | – |
| Base Sepolia | 84532 | `0x7117DCC6a9812d3d9A3F3Cd0Db2191fADDFF0AF3` | `0xAbD2A99A21C03FE6A8323f4910d3D75C9C2bCDd2` |
| Ethereum Sepolia | 11155111 | `0x5933bDFF2fC15F82eBF6D1144824Eb1B6cda0Dd5` | `0xfB0D669708118b4655126c1d60C60a8CcF9bAa5C` |
| Ink Sepolia | 763373 | `0x7117DCC6a9812d3d9A3F3Cd0Db2191fADDFF0AF3` | `0xAbD2A99A21C03FE6A8323f4910d3D75C9C2bCDd2` |
| OP Sepolia | 11155420 | `0x7117DCC6a9812d3d9A3F3Cd0Db2191fADDFF0AF3` | `0xAbD2A99A21C03FE6A8323f4910d3D75C9C2bCDd2` |
| Plasma testnet | 9746 | `0x0dBC9dA600E05ea5df3d890d1813FF336757F2b6` | `0xb4Ea9c4656B4E6D886f74a725F1239Dc02eE8106` |
| Polygon Amoy | 80002 | `0x97947ACE81a8f6e4d8dF80Aa66382DC51518C58D` | `0x08D8155e7BD4809C60387BEFf29A654AA82Ef841` |
| Robinhood Chain testnet | 46630 | `0x7f1A6B99fDEC0C17b4DC94D332d51C4C90c04a3c` | – |
| Stable testnet | 2201 | `0x722c74c358C9e706b80D46d44460bCc3D1DC4dc7` | – |
| Unichain Sepolia | 1301 | `0x0dBC9dA600E05ea5df3d890d1813FF336757F2b6` | `0xb4Ea9c4656B4E6D886f74a725F1239Dc02eE8106` |
| X Layer testnet | 1952 | `0xf05c4271E7A3f1e34fdD110dF3A022Dfb4fc1a27` | `0xbE7763734923fA4E9B38e84aA534d8940cd79DB5` |

On Arc testnet, StockMarkets is `0x1d20214a7b29074d16A5dD6d770626ED58b43d1D` with 11 markets, and the test vault borrowed against 1 TSLA there.

The factory's address comes from its first admin and its code. Main networks will therefore have a different address from these, again the same on every network.
