# Smart-contract audit scope: Lombard vaults, Lombard Markets and Tiva card wallets

Prepared 24 December 2026 for an external security audit and sign-off. There are two separate scopes. They share no custody and can be signed off separately:

- **Scope A, Lombard vaults and Lombard Markets.** Borrowers hold collateral in their own vault, borrow against it from Lombard, Aave or Morpho, and move it between networks. No card can spend from a vault.
- **Scope B, Tiva card wallets.** A customer's wallet that takes any asset on any network and pays USDC to an external wallet at authorisation. Design: `docs/product/TIVA_CARD_WALLETS.md`.

Repository: `tiva-dev/collateral-risk-engine` (public). The contracts live in `contracts/` (Foundry, Solidity 0.8.24, OpenZeppelin 5.1.0). The audit freeze is the tag `audit-2026-12-a` on `consolidated/institutional`. No later commit is covered.

## 1. Contracts in scope

| Contract | File | Lines (code) | Scope |
|---|---|---|---|
| VaultFactory | `src/v2/VaultFactory.sol` | 84 | A |
| Create3 | `src/v2/Create3.sol` | 25 | A, B |
| LombardVault | `src/v2/LombardVault.sol` | 235 | A |
| LombardMarketV2 | `src/v2/LombardMarketV2.sol` | 496 | A |
| Usdt0Adapter | `src/bridges/Usdt0Adapter.sol` | 52 | A |
| AcrossAdapter | `src/bridges/AcrossAdapter.sol` | 30 | A |
| CctpAdapter | `src/bridges/CctpAdapter.sol` | 29 | A, B |
| QuoteAdapter | `src/adapters/QuoteAdapter.sol` | 66 | A, B |
| PoolAdapter | `src/adapters/PoolAdapter.sol` | 61 | A, B |
| Swapper | `src/adapters/Swapper.sol` | 24 | A |
| PushOracle | `src/PushOracle.sol` | 27 | A |
| StockMarkets | `src/stocks/StockMarkets.sol` | 105 | A |
| StockPriceFeed | `src/stocks/StockPriceFeed.sol` | 36 | A |
| Interfaces | `src/Interfaces.sol` | 8 | A, B |
| CardProgram | `src/cards/CardProgram.sol` | 76 | B |
| CardWallet | `src/cards/CardWallet.sol` | 209 | B |
| CardFloat | `src/cards/CardFloat.sol` | 79 | B |
| ChainlinkPrice | `src/cards/ChainlinkPrice.sol` | 19 | B |

Scope A is 1,278 lines, and scope B adds 383. The five shared files count once.

**Out of scope:**
- `src/LombardMarket.sol` (v1, superseded).
- `src/liquidity/*` (lender vaults; a second phase, when lending opens).
- `src/stocks/StreamsStockFeed.sol` (Chainlink Data Streams is a paid product we don't use; the contract stays in the repository unused).
- `src/testnet/*` (test tokens, a test wrapped-native token and a test interest-rate model).
- Scripts and tests.
- The Solana programs in `solana/` (a separate scope, only needed if Solana vaults go live).

Production runs with lending and automatic collateral sales off. They are in scope anyway, so the sign-off covers them when they are turned on.

## 2. What the system does

**Vault.**
- **Addresses.** Each owner gets one vault, at the same address on every EVM network: CREATE3 from the factory and the owner only. The factory is at `0x45A0Ce6DD70A585ff3017898e02331159d3901BA` everywhere, through CREATE2 salt `lombard-vault-factory-v2`. A vault is an EIP-1167 clone of the factory's implementation at the moment it is created. Later implementations don't change existing vaults.
- **Deposits.** Anyone can send tokens or the native coin to the vault address, even before the vault is deployed. The native coin counts as the wrapped native token and is wrapped when it is pledged or moved.
- **Owner's withdrawals.** The owner moves tokens out only to saved withdrawal addresses, or to the vault's own address (or a saved address) on another network through a listed bridge adapter. A token pledged to an open Lombard loan or a pending request never leaves this way.
- **Market's power.** The market moves tokens only under LombardMarketV2's rules:
  - a collateral withdrawal Lombard's risk signer approved, which covers only the loan's own collateral and only goes to a saved address;
  - a liquidation sale through a listed adapter, with an oracle-based floor.
- **DeFi.** The owner can supply the vault's collateral to listed Morpho or Aave venues, borrow there to a saved address, and refinance between Morpho and Lombard in one transaction using Morpho's flash loan.

**Card wallets (scope B).** `CardProgram` creates one `CardWallet` per customer, at one address on every EVM network.
- **Terms.** The customer signs `payTo` and a daily limit. The signed domain has no chain id on purpose, so one signature works on every network. An operator must submit it.
- **Payment.** On the card network, `pay` sends USDC to `payTo`. If USDC is short, it sells listed assets through listed adapters, each at no less than the oracle price less the asset's slippage limit. After a sale, at most a tenth of the payment plus $1 may be left as USDC.
- **Another network.** `CardFloat.advance` pays `payTo` from Tiva's float, and `CardWallet.collect` repays the float on the asset's own network, with the same rules as `pay`.
- **Withdrawal.** The customer can take anything out after 10 minutes, within a day of that, or at once with an operator's signature.

**StockMarkets.**
- Opens Morpho Blue markets for any tokenized stock. Morpho's governance must have enabled the IRM and LLTV.
- Prices come from Chainlink's free price feeds where one exists (`openWithOracle`). Otherwise they come from a Lombard StockPriceFeed that the keeper pushes. One keeper update may move a price at most 25%; the owner is exempt from that limit.

## 3. Roles and what each can do

| Role | Holder (test networks) | Can | Cannot |
|---|---|---|---|
| Factory admin | deployer `0x85f2…861F` | Propose an implementation (active after 7 days; the first one at once). Set the market and wrapped native token once each. Add or remove DeFi venues and bridge adapters. | Touch any vault's tokens. Change an existing vault's code or address. |
| Vault owner | the borrower (EOA or passkey smart account) | Everything in §2 for their own vault. Transfer ownership (two steps). | Move pledged tokens. Send to an unsaved address. |
| Market owner | deployer | List assets with their oracle, staleness and slippage. Allow sale adapters. Set the risk signer and keeper. | Move vault tokens directly. |
| Risk signer | `0x99cf…8e4F` (back end) | Sign loan terms and collateral withdrawals. | Act without the owner's transaction. |
| Keeper | `0x7b86…323a` | Liquidate loans past their thresholds, through allowed adapters above the floor. Push stock prices. | Sell below the floor. Sell more than the target needs. |
| Card operator (B) | Tiva | Pay within the customer's signed terms. Advance from the float within its caps. Send the float's USDC to its home address. Countersign withdrawals and new terms. | Change `payTo` or the limit without the customer's signature. Stop a delayed withdrawal. Sell below the floor. |
| Card programme owner (B) | Tiva | Set operators, assets with oracles, adapters, the float and its limits. | Move a customer's tokens directly. Change a wallet's code. |
| Card customer (B) | the cardholder | Sign terms, withdraw, stop the card, move the wallet to a new key. | Withdraw at once without an operator's signature. |

## 4. Trust assumptions the auditors should challenge

1. **The market owner's oracle and adapter lists.** A malicious or compromised market owner could list a bad oracle or adapter and then liquidate at bad prices. Before main networks, the owner and the factory admin will be a multisig behind a timelock.
2. **The risk signer.** It approves loans and collateral withdrawals. The contract re-checks the LTV after a withdrawal and limits it to the loan's own collateral.
3. **The card operator (B).** It is trusted to charge only what the issuer authorised. A stolen key can send USDC only to a customer's signed `payTo` or Tiva's float. The daily limit counts separately on each network, so the most that can be taken in a day is the limit times the number of networks.
4. **The factory's lists.** A listed bridge adapter receives approval only for the amount the owner sends, inside the owner's own transaction.
5. **The keeper's stock prices.** Only where Chainlink has no feed. One update may move a price at most 25%.
6. **The card programme owner's lists (B).** A malicious owner could list a bad oracle and a bad adapter together, and an operator could then sell a wallet's assets badly, up to the daily limit. The owner will be a multisig behind a timelock.
7. **A card network confirmation (B)** is the operator of Base confirming the block, before final settlement on Ethereum.
8. **External protocols.** Circle CCTP V2, USDT0 (LayerZero OFT), Across V3, Morpho Blue, Aave V3 and Uniswap.

## 5. Findings fixed before the audit (this review)

| # | Severity (our view) | Finding | Fix |
|---|---|---|---|
| 1 | Medium | Lombard's signed collateral withdrawal could move any token in the vault, not only the loan's collateral. | It moves only the loan's own collateral. Test: `test_a_signed_withdrawal_cannot_take_a_token_that_is_not_collateral`. |
| 2 | Low | Usdt0Adapter declared the wrong return types for OFT `send`. | Corrected, and checked against the live contract on an Ethereum fork. |
| 3 | Design | The vault carried card allowances, holds and a queue, and the review found three faults in that code and its settlement contract. | All of it was removed. Cards have their own wallet contract (scope B). |

Vaults already deployed on test networks use the earlier implementation, with the card code. Main-network vaults will use the implementation at the audit tag.

## 6. Static analysis (Slither 0.11.3, in CI)

Slither runs on every contracts change (job `analysis` in `.github/workflows/contracts.yml`). On the contracts in scope it reports 137 findings: 4 High, 24 Medium and 109 Low. We triaged them as follows:

- **High, arbitrary-send-erc20 in `QuoteAdapter.sell`: false positive.** The `from` is a maker on the owner's list, the maker signed the quote (EIP-712, any EIP-1271 wallet), and each nonce is used once.
- **High, arbitrary-send-eth: false positives.** `LombardVault.wrapNative` and `CardWallet._sell` send only to the wrapped native token the admin set once. `CardWallet._send` is the customer's own withdrawal.
- **Medium, divide-before-multiply in `CardWallet._sell`.** The floor loses less than one USDC unit to rounding.
- **Medium, reentrancy-no-eth.**
  - `LombardMarketV2.liquidate` is `nonReentrant` and keeper-only.
  - `StockMarkets.open` and `openWithOracle` call only Morpho Blue and a feed they just deployed.
- **Medium, locked-ether (CctpAdapter, AcrossAdapter): false positive.** `bridge` is payable because the shared interface is (USDT0 needs a fee), but both adapters revert on any value (`NoValue`, tested).
- **Medium, unused-return.** These are return values of Morpho and Aave calls whose effects are checked separately: balances measured before and after, positions read back.
- **Medium, incorrect-equality.** These are deliberate zero checks. None compare balances an attacker can change.
- **Medium, uninitialized-local.** `value` in `borrow` is an accumulator that starts at zero.
- **Low and informational.** Calls in loops (bounded by the loan's asset list), events after calls, and timestamps used for deadlines and holds. These are by design.

## 7. Tests

- **Unit and fuzz tests.** `forge test`: 115 passed and 0 failed at the audit commit. The 10 skipped tests are the fork tests, which run in their own workflow. Fuzz tests cover:
  - card spending never passing the signed daily limit;
  - the lender never being paid more than the debt;
  - sale floors.
- **Main-network fork tests.** Workflow `contracts-fork.yml`; no keys, no transactions:
  - the vault's own `bridge()` through CCTP V2 (burns USDC for Base), USDT0 (locks USDT for Arbitrum, fee quoted on chain) and Across V3 (WETH for Arbitrum), each to the vault's own address on the other network;
  - the same vault address on Base, Ethereum and Robinhood Chain;
  - a passkey smart account owning a vault;
  - sale adapters against Uniswap;
  - a $25 card payment from ETH on Base, through Uniswap with Chainlink's ETH/USD feed as the floor;
  - custody of real tokenized stocks;
  - Morpho refinancing.
- **On test networks.**
  - Vault v2 is deployed on 14 networks.
  - An end-to-end CCTP send moved 1 USDC from a vault on Arc to the same vault address on Sepolia.
  - On Arc, 11 stock markets were opened on Morpho and the vault borrowed against 1 TSLA.
- **Coverage.** `forge coverage` runs in the same CI job. At the audit commit, the contracts (including the out-of-scope ones, without test helpers) have **89% line and 53% branch coverage**:

| Contract | Lines | Branches |
|---|---|---|
| VaultFactory | 100% | 57% |
| LombardVault | 79% | 59% |
| LombardMarketV2 | 88% | 36% |
| CardWallet | 98% | 83% |
| CardProgram | 100% | 67% |
| CardFloat | 84% | 86% |
| StockMarkets | 85% | 64% |
| QuoteAdapter | 100% | 100% |
| CctpAdapter, Usdt0Adapter, AcrossAdapter | 100% | 100% |

  Branch coverage is weakest in LombardMarketV2, mostly in its revert paths.

## 8. What we ask the auditors to focus on

1. Can anything but the owner's own saved addresses or the market's two rules move a vault's tokens or native coin?
2. Can the native coin, the DeFi paths or ownership transfer be used to move pledged collateral?
3. Can a card wallet (B) pay anywhere but the signed `payTo` or the float, twice for one authorisation, past its limit, or below the price floor? Can the customer defeat a payment already approved, or Tiva block a withdrawal?
4. Can liquidation, the oracle checks or the refinancing flash loan be abused (price staleness, rounding, rebasing or fee-on-transfer tokens)?
5. Are the CREATE3 vault addresses and the implementation delay sound on every EVM chain, including chains where native-coin semantics differ?
6. Are the adapters' integrations right: CCTP V2 `depositForBurn`, USDT0 `send` and Across `depositV3` (including refunds to the vault when a fill expires)?

## 9. Known limitations

- **Cross-currency lending** (a loan in one currency against collateral priced in another) is unsupported until independently validated. Naira loans against US-listed and crypto collateral are approved.
- **Across.** The adapter calls `depositV3` with the route parameters from Across's quote. Across now recommends taking the deposit target from each quote. If Across retires `depositV3`, the adapter must be replaced. The fork test shows it works today.
- **Admin keys.** The factory admin and market owner are single keys on test networks. They become a multisig with a timelock before main-network deployment.
