// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {Initializable} from "@openzeppelin/contracts/proxy/utils/Initializable.sol";
import {MarketParams, IMorphoBlue, IAavePool} from "../liquidity/DeFi.sol";

/// What the vault asks the market before it lets its owner move a token.
interface IVaultMarket {
    function pledged(address vault, address token) external view returns (bool);
}

/// The market calls a vault makes for its owner (refinancing).
interface IMarketCalls {
    function borrow(LoanTermsLite calldata t, bytes calldata sig, address vault, address[] calldata assets,
                    uint256[] calldata amounts, address receiver) external returns (uint256 id, bool opened);
    function repay(uint256 loanId, uint256 amount) external;
}

/// What the vault reads from the factory that created it.
interface IVaultFactoryLists {
    function defiVenue(address venue) external view returns (bool);
    function bridgeAdapter(address adapter) external view returns (bool);
    function cardProgram(address program) external view returns (bool);
    function wrappedNative() external view returns (address);
}

/// WETH9 and its kind (WAVAX, WBNB, WPOL...).
interface IWrappedNative {
    function deposit() external payable;
    function withdraw(uint256 amount) external;
}

/// Carries tokens to another network and delivers them only to ``recipient`` there (CCTP, USDT0,
/// Across). The adapter takes ``amount`` of ``token`` from the caller (approved first); ``data``
/// holds the route (destination, fees, limits) in the adapter's own encoding.
interface IBridgeAdapter {
    function bridge(address token, uint256 amount, address recipient, bytes calldata data) external payable;
}

/// LombardMarketV2.LoanTerms, field for field (ABI-identical).
struct LevelsLite {
    uint16 callBps;
    uint16 liquidationBps;
    uint16 targetBps;
}

struct LoanTermsLite {
    address borrower;
    uint64 offerId;
    bytes32 portfolio;
    uint256 amount;
    uint16 maxLtvBps;
    LevelsLite levels;
    uint64 nonce;
    uint64 deadline;
}

/// @title A borrower's Lombard vault (v2, 16 Dec 2026; test networks only)
/// @notice One per owner, at the same address on every EVM chain (VaultFactory, CREATE3). Anyone can
/// send tokens or the chain's native coin to it with a plain transfer, so an exchange withdrawal
/// works; the address exists before the vault is deployed, so deposits can arrive first.
///   - Everything the vault receives can count as collateral: tokens Lombard lists, and the native
///     coin, which counts as the chain's wrapped native token (ETH as WETH) and is wrapped when it
///     is pledged or moved (``wrapNative``, which anyone may call: it changes nothing but the form).
///   - The owner moves tokens out only to its saved withdrawal addresses, or to the vault's own
///     address (or a saved address) on another network through a listed bridge adapter, and never
///     a token pledged to an open loan or a pending request.
///   - The market moves tokens out only under LombardMarketV2's rules (a withdrawal Lombard's risk
///     check approved, a liquidation sale). It has no other power over the vault.
///   - The owner may give one listed card program a capped right to pull tokens for card payments.
///     While a card is on, everything the owner sends out (and any change to the card) waits the
///     card's hold, so a payment the program approved can't be emptied out from under it.
/// Not audited. Not for real funds.
contract LombardVault is Initializable {
    using SafeERC20 for IERC20;

    uint32 public constant MIN_CARD_HOLD = 3 minutes;
    uint32 public constant MAX_CARD_HOLD = 7 days;

    struct CardAllowance {
        uint128 perPeriod;       // the most the program may pull of the token in one period
        uint128 used;            // pulled in the current period
        uint64 periodStart;
    }

    address public owner;
    address public pendingOwner;
    IVaultMarket public market;
    IVaultFactoryLists public factory;
    mapping(address => bool) public withdrawalAddress;

    address public cardProgram;
    uint32 public cardPeriod;
    uint32 public cardHold;
    mapping(address => CardAllowance) public cardAllowance;
    /// keccak256 of an owner call's calldata => when it was queued (while a card is on).
    mapping(bytes32 => uint64) public queuedAt;

    event WithdrawalAddressSet(address indexed to, bool allowed);
    event Withdrawn(address indexed token, address indexed to, uint256 amount);
    event Released(address indexed token, address indexed to, uint256 amount);
    event NativeWrapped(uint256 amount);
    event Bridged(address indexed adapter, address indexed token, uint256 amount, address recipient);
    event CardSet(address indexed program, uint32 period, uint32 hold);
    event CardAllowanceSet(address indexed token, uint128 perPeriod);
    event CardPulled(address indexed program, address indexed token, uint256 amount);
    event Queued(bytes32 indexed callHash, uint64 runsFrom);
    event Unqueued(bytes32 indexed callHash);
    event OwnershipTransferStarted(address indexed from, address indexed to);
    event OwnershipTransferred(address indexed from, address indexed to);

    error NotOwner();
    error NotMarket();
    error NotAWithdrawalAddress();
    error Pledged();
    error NotAVenue();
    error NotABridge();
    error NotACard();
    error OverCardLimit();
    error OnHold(bytes32 callHash);
    error BadCard();
    error NotFlashing();

    constructor() { _disableInitializers(); }

    /// Called by the factory that creates the vault.
    function initialize(address owner_, address market_) external initializer {
        owner = owner_;
        market = IVaultMarket(market_);
        factory = IVaultFactoryLists(msg.sender);
        withdrawalAddress[owner_] = true;
        emit OwnershipTransferred(address(0), owner_);
        emit WithdrawalAddressSet(owner_, true);
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    /// While a card is on, an owner call that sends value out runs only after it was queued
    /// (``queue(keccak256(calldata))``) and the card's hold has passed; once, then it must be queued again.
    modifier held() {
        if (cardProgram != address(0)) _takeQueued(keccak256(msg.data));
        _;
    }

    /// A queued call may run once: queued while this card was on (not before it, when there was no
    /// hold) and at least the card's hold ago.
    function _takeQueued(bytes32 h) internal {
        uint64 t = queuedAt[h];
        if (t == 0 || t < cardSince || block.timestamp < uint256(t) + cardHold) revert OnHold(h);
        delete queuedAt[h];
    }

    /// When a queued call may run (0: not queued, or queued before the current card).
    function runsFrom(bytes32 callHash) external view returns (uint64) {
        uint64 t = queuedAt[callHash];
        if (t == 0 || t < cardSince) return 0;
        return t + cardHold;
    }

    function queue(bytes32 callHash) external onlyOwner {
        queuedAt[callHash] = uint64(block.timestamp);
        emit Queued(callHash, uint64(block.timestamp) + cardHold);
    }

    function unqueue(bytes32 callHash) external onlyOwner {
        delete queuedAt[callHash];
        emit Unqueued(callHash);
    }

    // ------------------------------------------------------------------ the owner's own moves

    /// Where the owner may send tokens: their own account, an exchange deposit address...
    function setWithdrawalAddress(address to, bool allowed) external onlyOwner {
        withdrawalAddress[to] = allowed;
        emit WithdrawalAddressSet(to, allowed);
    }

    function withdraw(address token, uint256 amount, address to) external onlyOwner held {
        if (!withdrawalAddress[to]) revert NotAWithdrawalAddress();
        _wrapIf(token);
        _free(token);
        IERC20(token).safeTransfer(to, amount);
        emit Withdrawn(token, to, amount);
    }

    /// The native coin, as the coin: from what the vault holds natively, then by unwrapping.
    function withdrawNative(uint256 amount, address payable to) external onlyOwner held {
        if (!withdrawalAddress[to]) revert NotAWithdrawalAddress();
        address w = factory.wrappedNative();
        if (w != address(0)) {
            _free(w);
            uint256 bare = address(this).balance;
            if (bare < amount) IWrappedNative(w).withdraw(amount - bare);
        }
        (bool ok,) = to.call{value: amount}("");
        require(ok, "native transfer failed");
        emit Withdrawn(address(0), to, amount);
    }

    /// To another network: the vault's own address there (the same address, the same owner), or one
    /// of its saved withdrawal addresses, through a bridge adapter on the factory's list. Any fee the
    /// route charges in the native coin is sent with the call.
    function bridge(address adapter, address token, uint256 amount, address recipient, bytes calldata data)
        external payable onlyOwner held
    {
        if (!factory.bridgeAdapter(adapter)) revert NotABridge();
        if (recipient != address(this) && !withdrawalAddress[recipient]) revert NotAWithdrawalAddress();
        _wrapIf(token);
        _free(token);
        IERC20(token).forceApprove(adapter, amount);
        IBridgeAdapter(adapter).bridge{value: msg.value}(token, amount, recipient, data);
        IERC20(token).forceApprove(adapter, 0);
        emit Bridged(adapter, token, amount, recipient);
    }

    /// Native coin into the wrapped token. Anyone: it changes only the form the vault holds it in.
    function wrapNative() public returns (uint256 amount) {
        amount = address(this).balance;
        address w = factory.wrappedNative();
        if (amount == 0 || w == address(0)) return 0;
        IWrappedNative(w).deposit{value: amount}();
        emit NativeWrapped(amount);
    }

    // ------------------------------------------------------------------ the market's power

    /// The market's only power: move a token as its rules allow (see LombardMarketV2).
    function release(address token, uint256 amount, address to) external {
        if (msg.sender != address(market)) revert NotMarket();
        _wrapIf(token);
        IERC20(token).safeTransfer(to, amount);
        emit Released(token, to, amount);
    }

    // ------------------------------------------------------------------ card payments

    /// Turn a card on (a program on the factory's list), change it, or turn it off (program 0). The
    /// first time it is at once; while a card is on, any change waits the card's hold.
    function setCard(address program, uint32 period, uint32 hold) external onlyOwner held {
        if (program != address(0)) {
            if (!factory.cardProgram(program)) revert NotACard();
            if (period == 0 || hold < MIN_CARD_HOLD || hold > MAX_CARD_HOLD) revert BadCard();
        }
        cardProgram = program;
        cardPeriod = period;
        cardHold = program == address(0) ? 0 : hold;
        cardSince = uint64(block.timestamp);
        emit CardSet(program, period, hold);
    }

    /// How much of ``token`` the card may take per period. Raising it is at once; lowering it, while a
    /// card is on, waits the hold like any other change.
    function setCardAllowance(address token, uint128 perPeriod) external onlyOwner {
        CardAllowance storage a = cardAllowance[token];
        if (perPeriod < a.perPeriod && cardProgram != address(0)) _takeQueued(keccak256(msg.data));
        a.perPeriod = perPeriod;
        emit CardAllowanceSet(token, perPeriod);
    }

    /// The card program takes a card payment's tokens: within the allowance, never a pledged token,
    /// and only to itself.
    function cardPull(address token, uint256 amount) external {
        address program = cardProgram;
        if (msg.sender != program || program == address(0) || !factory.cardProgram(program)) revert NotACard();
        CardAllowance storage a = cardAllowance[token];
        if (block.timestamp >= uint256(a.periodStart) + cardPeriod) {
            a.periodStart = uint64(block.timestamp);
            a.used = 0;
        }
        if (uint256(a.used) + amount > a.perPeriod) revert OverCardLimit();
        a.used += uint128(amount);
        _wrapIf(token);
        _free(token);
        IERC20(token).safeTransfer(program, amount);
        emit CardPulled(program, token, amount);
    }

    /// What the card may still take of ``token`` in the current period.
    function cardAvailable(address token) external view returns (uint256) {
        CardAllowance storage a = cardAllowance[token];
        if (cardProgram == address(0)) return 0;
        if (block.timestamp >= uint256(a.periodStart) + cardPeriod) return a.perPeriod;
        return a.used >= a.perPeriod ? 0 : a.perPeriod - a.used;       // the limit may have been lowered below what was used
    }

    // ------------------------------------------------------------------ internals

    function _venue(address v) internal view {
        if (!factory.defiVenue(v)) revert NotAVenue();
    }

    function _free(address token) internal view {
        if (market.pledged(address(this), token)) revert Pledged();
    }

    /// Before the wrapped native token leaves, the native coin joins it.
    function _wrapIf(address token) internal {
        if (address(this).balance > 0 && token == factory.wrappedNative()) wrapNative();
    }

    // ------------------------------------------------------------------ DeFi from the vault (owner only)
    //
    // The owner may borrow on Morpho Blue or Aave with the vault's own tokens, through protocols on
    // the factory's list. Collateral sits in the protocol in the vault's name; a token pledged to a
    // Lombard loan can't be used; what is borrowed goes only to a saved withdrawal address.

    uint256 private _flash;          // 1: Morpho to Lombard, 2: Lombard to Morpho (set only during a refinancing)
    address private _flashFrom;      // the Morpho the vault itself called (only it may call back)
    /// When the current card was turned on or last changed: a call queued before then can't run.
    uint64 public cardSince;

    function morphoSupplyCollateral(address morpho, MarketParams calldata p, uint256 assets) external onlyOwner held {
        _venue(morpho);
        _wrapIf(p.collateralToken);
        _free(p.collateralToken);
        IERC20(p.collateralToken).forceApprove(morpho, assets);
        IMorphoBlue(morpho).supplyCollateral(p, assets, address(this), "");
    }

    function morphoBorrow(address morpho, MarketParams calldata p, uint256 assets, address receiver) external onlyOwner {
        _venue(morpho);
        if (!withdrawalAddress[receiver]) revert NotAWithdrawalAddress();
        IMorphoBlue(morpho).borrow(p, assets, 0, address(this), receiver);
    }

    /// Repays from what the vault holds (send the loan token to the vault first). ``shares`` 0: by assets.
    function morphoRepay(address morpho, MarketParams calldata p, uint256 assets, uint256 shares) external onlyOwner {
        _venue(morpho);
        IERC20(p.loanToken).forceApprove(morpho, type(uint256).max);
        IMorphoBlue(morpho).repay(p, assets, shares, address(this), "");
        IERC20(p.loanToken).forceApprove(morpho, 0);
    }

    function morphoWithdrawCollateral(address morpho, MarketParams calldata p, uint256 assets) external onlyOwner {
        _venue(morpho);
        IMorphoBlue(morpho).withdrawCollateral(p, assets, address(this), address(this));    // back into the vault
    }

    function aaveSupply(address pool, address asset, uint256 amount) external onlyOwner held {
        _venue(pool);
        _wrapIf(asset);
        _free(asset);
        IERC20(asset).forceApprove(pool, amount);
        IAavePool(pool).supply(asset, amount, address(this), 0);
    }

    function aaveBorrow(address pool, address asset, uint256 amount, address receiver) external onlyOwner {
        _venue(pool);
        if (!withdrawalAddress[receiver]) revert NotAWithdrawalAddress();
        IAavePool(pool).borrow(asset, amount, 2, 0, address(this));
        IERC20(asset).safeTransfer(receiver, amount);
    }

    function aaveRepay(address pool, address asset, uint256 amount) external onlyOwner {
        _venue(pool);
        IERC20(asset).forceApprove(pool, amount);
        IAavePool(pool).repay(asset, amount, 2, address(this));
        IERC20(asset).forceApprove(pool, 0);
    }

    function aaveWithdraw(address pool, address asset, uint256 amount) external onlyOwner {
        _venue(pool);
        IAavePool(pool).withdraw(asset, amount, address(this));                              // back into the vault
    }

    // ------------------------------------------------------------------ refinancing (one transaction, Morpho's free flash loan)

    /// Morpho to Lombard: borrow ``debt`` of the loan token for a moment, repay the Morpho loan, take
    /// the collateral back into the vault, open the Lombard loan with Lombard's signed terms (paid
    /// to the vault), and repay the flash loan. Anything left over stays in the vault.
    function refinanceMorphoToLombard(address morpho, MarketParams calldata p, uint256 debt, uint256 collateral,
                                      LoanTermsLite calldata t, bytes calldata sig, address[] calldata assets,
                                      uint256[] calldata amounts) external onlyOwner held {
        _venue(morpho);
        (_flash, _flashFrom) = (1, morpho);
        IMorphoBlue(morpho).flashLoan(p.loanToken, debt, abi.encode(morpho, p, collateral, t, sig, assets, amounts));
        (_flash, _flashFrom) = (0, address(0));
    }

    /// Lombard to Morpho: borrow the Lombard debt for a moment, repay the Lombard loan (the
    /// collateral is free again), supply it to the Morpho market, borrow there, repay the flash loan.
    function refinanceLombardToMorpho(address morpho, MarketParams calldata p, uint256 loanId, uint256 debt,
                                      uint256 collateral, uint256 borrowAssets) external onlyOwner held {
        _venue(morpho);
        (_flash, _flashFrom) = (2, morpho);
        IMorphoBlue(morpho).flashLoan(p.loanToken, debt, abi.encode(morpho, p, loanId, collateral, borrowAssets));
        (_flash, _flashFrom) = (0, address(0));
    }

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (msg.sender != _flashFrom || _flashFrom == address(0)) revert NotFlashing();
        if (_flash == 1) {
            (address morpho, MarketParams memory p, uint256 collateral, LoanTermsLite memory t, bytes memory sig,
             address[] memory xs, uint256[] memory qs) =
                abi.decode(data, (address, MarketParams, uint256, LoanTermsLite, bytes, address[], uint256[]));
            IERC20(p.loanToken).forceApprove(morpho, type(uint256).max);
            (, uint128 shares,) = IMorphoBlue(morpho).position(_id(p), address(this));
            IMorphoBlue(morpho).repay(p, 0, shares, address(this), "");
            IMorphoBlue(morpho).withdrawCollateral(p, collateral, address(this), address(this));
            IMarketCalls(address(market)).borrow(t, sig, address(this), xs, qs, address(this));
            // Morpho takes the flash loan back (approved above)
        } else if (_flash == 2) {
            (address morpho, MarketParams memory p, uint256 loanId, uint256 collateral, uint256 borrowAssets) =
                abi.decode(data, (address, MarketParams, uint256, uint256, uint256));
            IERC20(p.loanToken).forceApprove(address(market), assets);
            IMarketCalls(address(market)).repay(loanId, assets);
            IERC20(p.loanToken).forceApprove(address(market), 0);
            _free(p.collateralToken);
            IERC20(p.collateralToken).forceApprove(morpho, collateral);
            IMorphoBlue(morpho).supplyCollateral(p, collateral, address(this), "");
            IMorphoBlue(morpho).borrow(p, borrowAssets, 0, address(this), address(this));
            IERC20(p.loanToken).forceApprove(morpho, assets);
        } else {
            revert NotFlashing();
        }
    }

    function _id(MarketParams memory p) internal pure returns (bytes32) {
        return keccak256(abi.encode(p));
    }

    // ------------------------------------------------------------------ ownership

    /// A new owner (a recovered passkey account, a new wallet) must accept.
    function transferOwnership(address to) external onlyOwner {
        pendingOwner = to;
        emit OwnershipTransferStarted(owner, to);
    }

    function acceptOwnership() external {
        if (msg.sender != pendingOwner) revert NotOwner();
        emit OwnershipTransferred(owner, msg.sender);
        owner = msg.sender;
        pendingOwner = address(0);
        withdrawalAddress[msg.sender] = true;
    }

    /// Native coin from anyone (an exchange withdrawal, a wrapped token being unwrapped, a refund).
    receive() external payable {}
}
