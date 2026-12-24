# Smart-contract audit scope: Lombard vaults, Lombard Markets and Tiva card settlement

Prepared 24 December 2026 for an external security audit and sign-off. The contracts are signed off for two uses:

1. **Lombard Markets.** Borrowers hold collateral in their own vault, borrow against it from Lombard, Aave or Morpho, and move it between networks.
2. **Tiva cards.** The same vault funds a card. The card program takes payments from it within a limit the owner sets, and settles them in USDC.

Repository: `tiva-dev/collateral-risk-engine` (public). The contracts live in `contracts/` (Foundry, Solidity 0.8.24, OpenZeppelin 5.1.0). The audit freeze is the tag `audit-2026-12-a` on `consolidated/institutional`. No later commit is covered.

## 1. Contracts in scope

| Contract | File | Lines (code) | Used by |
|---|---|---|---|
| VaultFactory | `src/v2/VaultFactory.sol` | 90 | Markets, cards |
| Create3 (library) | `src/v2/Create3.sol` | 25 | Markets, cards |
| LombardVault | `src/v2/LombardVault.sol` | ~325 | Markets, cards |
| LombardMarketV2 | `src/v2/LombardMarketV2.sol` | ~500 | Markets |
| CardSettlement | `src/cards/CardSettlement.sol` | ~100 | Cards |
| CctpAdapter | `src/bridges/CctpAdapter.sol` | 29 | Markets, cards (USDC settlement) |
| Usdt0Adapter | `src/bridges/Usdt0Adapter.sol` | ~60 | Markets |
| AcrossAdapter | `src/bridges/AcrossAdapter.sol` | 30 | Markets |
| QuoteAdapter | `src/adapters/QuoteAdapter.sol` | 66 | Markets (sales), cards (swaps) |
| PoolAdapter | `src/adapters/PoolAdapter.sol` | 61 | Markets (sales), cards (swaps) |
| Swapper | `src/adapters/Swapper.sol` | 24 | Markets |
| PushOracle | `src/PushOracle.sol` | 27 | Markets (prices) |
| StockMarkets | `src/stocks/StockMarkets.sol` | 105 | Markets (stock collateral on Morpho) |
| StockPriceFeed | `src/stocks/StockPriceFeed.sol` | 36 | Markets (stock prices where Chainlink has no feed) |
| Interfaces | `src/Interfaces.sol` | 8 | All |

That comes to about 1,490 lines of code, not counting comments.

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
- **Card.** The owner may turn on one listed card program, with a per-token allowance per period. While a card is on, every owner call that sends value out, and any change to the card, must be queued and wait the card's hold (3 minutes to 7 days). Raising the allowance takes effect at once; lowering it waits the hold.
- **DeFi.** The owner can supply the vault's collateral to listed Morpho or Aave venues, borrow there to a saved address, and refinance between Morpho and Lombard in one transaction using Morpho's flash loan.

**CardSettlement (Tiva).**
- **Charge.** Tiva's operator charges a vault once per authorisation id. The vault's `cardPull` sends the tokens, and only what actually arrived counts. A token other than USDC is sold for USDC through a listed adapter at no less than the operator's minimum.
- **Refund.** A refund goes back only to the vault that was charged, up to the amount charged.
- **Settlement.** `settle` pays Tiva's settlement wallet on this network. `settleElsewhere` pays Tiva's remote settlement wallet through a listed bridge adapter (CCTP for USDC).

**StockMarkets.**
- Opens Morpho Blue markets for any tokenized stock. Morpho's governance must have enabled the IRM and LLTV.
- Prices come from Chainlink's free price feeds where one exists (`openWithOracle`). Otherwise they come from a Lombard StockPriceFeed that the keeper pushes. One keeper update may move a price at most 25%; the owner is exempt from that limit.

## 3. Roles and what each can do

| Role | Holder (test networks) | Can | Cannot |
|---|---|---|---|
| Factory admin | deployer `0x85f2…861F` | Propose an implementation (active after 7 days; the first one at once). Set the market and wrapped native token once each. Add or remove DeFi venues, bridge adapters and card programs. | Touch any vault's tokens. Change an existing vault's code or address. |
| Vault owner | the borrower (EOA or passkey smart account) | Everything in §2 for their own vault. Transfer ownership (two steps). | Move pledged tokens. Skip a card hold. Send to an unsaved address. |
| Market owner | deployer | List assets with their oracle, staleness and slippage. Allow sale adapters. Set the risk signer and keeper. | Move vault tokens directly. |
| Risk signer | `0x99cf…8e4F` (back end) | Sign loan terms and collateral withdrawals. | Act without the owner's transaction. |
| Keeper | `0x7b86…323a` | Liquidate loans past their thresholds, through allowed adapters above the floor. Push stock prices. | Sell below the floor. Sell more than the target needs. |
| Card operator | Tiva | Charge within each vault's allowance. Refund. Settle to Tiva's wallets. | Pull beyond the allowance or pull pledged tokens. Pay anyone but Tiva's settlement wallets or the charged vault. |
| CardSettlement owner | Tiva | Set operators, adapters and the settlement wallets. | — |

## 4. Trust assumptions the auditors should challenge

1. **The market owner's oracle and adapter lists.** A malicious or compromised market owner could list a bad oracle or adapter and then liquidate at bad prices. Before main networks, the owner and the factory admin will be a multisig behind a timelock.
2. **The risk signer.** It approves loans and collateral withdrawals. The contract re-checks the LTV after a withdrawal and limits it to the loan's own collateral.
3. **The card operator.** It is trusted to charge only for authorisations the card issuer actually approved, and to set a fair `minUsdc` on swaps. Its reach is limited to what each vault owner allowed per period.
4. **The factory's lists.** A listed bridge adapter receives approval only for the amount the owner sends, inside the owner's own transaction.
5. **The keeper's stock prices.** Only where Chainlink has no feed. One update may move a price at most 25%.
6. **External protocols.** Circle CCTP V2, USDT0 (LayerZero OFT), Across V3, Morpho Blue, Aave V3 and Uniswap.

## 5. Findings fixed before the audit (this review)

| # | Severity (our view) | Finding | Fix |
|---|---|---|---|
| 1 | Medium | A withdrawal queued before a card was turned on (when there was no hold) could run the moment the card was on. That let the owner empty the vault right after a card payment was approved. | The hold counts from the moment of queuing, and only a queue made while the current card is on counts (`cardSince`, `runsFrom`). Test: `test_a_call_queued_before_the_card_cannot_skip_its_hold`. |
| 2 | Medium | Lombard's signed collateral withdrawal could move any token in the vault, not only the loan's collateral. That was a way around the card hold if the risk signer erred. | It moves only the loan's own collateral. Test: `test_a_signed_withdrawal_cannot_take_a_token_that_is_not_collateral`. |
| 3 | Medium | `CardSettlement.charge` booked the requested amount, not what arrived. A contract posing as a vault could book a charge and then a refund out of the USDC waiting for settlement. It also made outside calls before recording the charge. | The charge is recorded before any outside call, and only the amount that actually arrived counts. Test: `test_a_charge_counts_only_what_the_vault_actually_sent`. |
| 4 | Low | `cardAvailable` reverted when the allowance was lowered below what had been used. | Now returns 0. Test: `test_card_available_is_zero_after_the_limit_is_lowered_below_what_was_used`. |
| 5 | Low | Usdt0Adapter declared the wrong return types for OFT `send`. | Corrected to `(MessagingReceipt, OFTReceipt)`. Checked against the live contract on an Ethereum fork. |

Vaults already deployed on test networks use the earlier implementation. Main-network vaults will use the implementation at the audit tag.

## 6. Static analysis (Slither 0.11.3, in CI)

Slither runs on every contracts change (job `analysis` in `.github/workflows/contracts.yml`). On the contracts in scope it reports 116 findings: 2 High, 25 Medium and 89 Low. We triaged them as follows:

- **High, arbitrary-send-erc20 in `QuoteAdapter.sell`: false positive.** The `from` is a maker on the owner's list, the maker signed the quote (EIP-712, any EIP-1271 wallet), and each nonce is used once.
- **High, arbitrary-send-eth in `LombardVault.wrapNative`: false positive.** The ETH goes to the factory's wrapped native token, which the admin sets once.
- **Medium, reentrancy-no-eth.**
  - `CardSettlement.charge` is fixed (finding 3).
  - `LombardMarketV2.liquidate` is `nonReentrant` and keeper-only.
  - `StockMarkets.open` and `openWithOracle` call only Morpho Blue and a feed they just deployed.
- **Medium, locked-ether (CctpAdapter, AcrossAdapter): false positive.** `bridge` is payable because the shared interface is (USDT0 needs a fee), but both adapters revert on any value (`NoValue`, tested).
- **Medium, unused-return.** These are return values of Morpho and Aave calls whose effects are checked separately: balances measured before and after, positions read back.
- **Medium, incorrect-equality.** These are deliberate zero checks (`t == 0`, `amount == 0`). None compare balances an attacker can change.
- **Medium, uninitialized-local.** `value` in `borrow` is an accumulator that starts at zero.
- **Low and informational.** Calls in loops (bounded by the loan's asset list), events after calls, and timestamps used for deadlines and holds. These are by design.

## 7. Tests

- **Unit and fuzz tests.** `forge test`: 98 passed and 0 failed on the last run, plus the bridge-adapter unit tests added since. The 10 skipped tests are the fork tests, which run in their own workflow. Fuzz tests cover:
  - the card never taking more than the allowance per period, and nobody but the card program pulling;
  - the lender never being paid more than the debt;
  - sale floors.
- **Main-network fork tests.** Workflow `contracts-fork.yml`; no keys, no transactions:
  - the vault's own `bridge()` through CCTP V2 (burns USDC for Base), USDT0 (locks USDT for Arbitrum, fee quoted on chain) and Across V3 (WETH for Arbitrum), each to the vault's own address on the other network;
  - the same vault address on Base, Ethereum and Robinhood Chain;
  - a passkey smart account owning a vault;
  - sale adapters against Uniswap;
  - custody of real tokenized stocks;
  - Morpho refinancing.
- **On test networks.**
  - Vault v2 is deployed on 14 networks.
  - An end-to-end CCTP send moved 1 USDC from a vault on Arc to the same vault address on Sepolia.
  - On Arc, 11 stock markets were opened on Morpho and the vault borrowed against 1 TSLA.
- **Coverage.** `forge coverage` runs in the same CI job. On the last run, before the bridge-adapter unit tests were added, in-scope contracts had **87% line and 47% branch coverage**:

| Contract | Lines | Branches |
|---|---|---|
| VaultFactory | 100% | 57% |
| LombardVault | 83% | 71% |
| LombardMarketV2 | 88% | 32% |
| CardSettlement | 94% | 30% |
| StockMarkets | 85% | 64% |
| QuoteAdapter | 100% | 100% |
| CctpAdapter | 100% | 0% |

  Usdt0Adapter and AcrossAdapter were covered only by the fork tests until the unit tests in `test/BridgeAdapters.t.sol` were added. Branch coverage of LombardMarketV2 is the weakest: most of the uncovered branches are revert paths.

## 8. What we ask the auditors to focus on

1. Can anything but the owner's own saved addresses, the market's two rules or the card allowance move a vault's tokens or native coin?
2. Can a card hold be skipped, shortened or replayed? Consider queue, unqueue, card changes, ownership transfer, the native coin, and the DeFi and refinancing paths.
3. Is CardSettlement charged once per authorisation, refunded only to the charged vault, and settled only to Tiva's wallets?
4. Can liquidation, the oracle checks or the refinancing flash loan be abused (price staleness, rounding, rebasing or fee-on-transfer tokens)?
5. Are the CREATE3 vault addresses and the implementation delay sound on every EVM chain, including chains where native-coin semantics differ?
6. Are the adapters' integrations right: CCTP V2 `depositForBurn`, USDT0 `send` and Across `depositV3` (including refunds to the vault when a fill expires)?

## 9. Known limitations

- **Cross-currency lending** (a loan in one currency against collateral priced in another) is unsupported until independently validated. Naira loans against US-listed and crypto collateral are approved.
- **Across.** The adapter calls `depositV3` with the route parameters from Across's quote. Across now recommends taking the deposit target from each quote. If Across retires `depositV3`, the adapter must be replaced. The fork test shows it works today.
- **Admin keys.** The factory admin and market owner are single keys on test networks. They become a multisig with a timelock before main-network deployment.
