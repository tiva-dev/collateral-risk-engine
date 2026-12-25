// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {Initializable} from "@openzeppelin/contracts/proxy/utils/Initializable.sol";
import {MarketParams, IMorphoBlue, IAavePool} from "../liquidity/DeFi.sol";

/// What the vault asks the market before it lets its owner move a token.
interface IVaultMarket {
    function pledged(address vault, address token) external view returns (bool);
    function busy(address vault) external view returns (bool);
    function pledge(address vault) external view returns (address[] memory assets, uint256[] memory held);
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
    function defiVenueKnown(address venue) external view returns (bool);
    function bridgeAdapter(address adapter) external view returns (bool);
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
///     a token pledged to an open loan or a pending request. Whatever the owner calls, and whatever a
///     bridge, venue or token does in the middle of it, the call fails if at its end the vault holds
///     less of anything pledged than before (``keepsPledge``).
///   - "The vault's own address" on another network belongs to the vault's first owner. After a
///     transfer of ownership the vault no longer sends there.
///   - The market moves tokens out only under LombardMarketV2's rules (a withdrawal Lombard's risk
///     check approved, a liquidation sale). It has no other power over the vault.
/// No card and no other Lombard or Tiva product can spend from this vault.
/// Not audited. Not for real funds.
contract LombardVault is Initializable {
    using SafeERC20 for IERC20;

    address public owner;
    address public pendingOwner;
    IVaultMarket public market;
    IVaultFactoryLists public factory;
    /// The owner this vault's address comes from: on every other network the address is theirs.
    address public firstOwner;
    /// Saved withdrawal addresses, per owner: a new owner starts with only their own.
    uint256 internal _era;
    mapping(uint256 => mapping(address => bool)) internal _saved;

    event WithdrawalAddressSet(address indexed to, bool allowed);
    event Withdrawn(address indexed token, address indexed to, uint256 amount);
    event Released(address indexed token, address indexed to, uint256 amount);
    event NativeWrapped(uint256 amount);
    event Bridged(address indexed adapter, address indexed token, uint256 amount, address recipient);
    event OwnershipTransferStarted(address indexed from, address indexed to);
    event OwnershipTransferred(address indexed from, address indexed to);

    error NotOwner();
    error NotMarket();
    error NotAWithdrawalAddress();
    error Pledged();
    error NotAVenue();
    error NotABridge();
    error NotFlashing();
    error Refinancing();

    constructor() { _disableInitializers(); }

    /// Called by the factory that creates the vault.
    function initialize(address owner_, address market_) external initializer {
        owner = owner_;
        market = IVaultMarket(market_);
        factory = IVaultFactoryLists(msg.sender);
        firstOwner = owner_;
        _saved[0][owner_] = true;
        emit OwnershipTransferred(address(0), owner_);
        emit WithdrawalAddressSet(owner_, true);
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        if (_flash != 0) revert Refinancing();               // nothing else in the middle of a refinancing
        _;
    }

    /// The last word on the owner's calls: everything pledged is still here, and nothing was newly pledged
    /// in the middle of the call against tokens that were on their way out.
    modifier keepsPledge() {
        (address[] memory a, uint256[] memory h) = _pledgeNow();
        _;
        (address[] memory a2, uint256[] memory h2) = market.pledge(address(this));
        if (a2.length != a.length) revert Pledged();
        for (uint256 i; i < a.length; ++i) if (a2[i] != a[i] || h2[i] < h[i]) revert Pledged();
    }

    /// Where the owner may send tokens.
    function withdrawalAddress(address to) public view returns (bool) {
        return _saved[_era][to];
    }

    /// The market opens no loan and adds no collateral meanwhile, unless this vault itself asks.
    function refinancing() external view returns (bool) {
        return _flash != 0;
    }

    // ------------------------------------------------------------------ the owner's own moves

    /// Where the owner may send tokens: their own account, an exchange deposit address...
    function setWithdrawalAddress(address to, bool allowed) external onlyOwner {
        _saved[_era][to] = allowed;
        emit WithdrawalAddressSet(to, allowed);
    }

    function withdraw(address token, uint256 amount, address to) external onlyOwner keepsPledge {
        if (!withdrawalAddress(to)) revert NotAWithdrawalAddress();
        _wrapIf(token);
        _free(token);
        IERC20(token).safeTransfer(to, amount);
        emit Withdrawn(token, to, amount);
    }

    /// The native coin, as the coin: from what the vault holds natively, then by unwrapping.
    function withdrawNative(uint256 amount, address payable to) external onlyOwner keepsPledge {
        if (!withdrawalAddress(to)) revert NotAWithdrawalAddress();
        address w = factory.wrappedNative();
        if (w != address(0)) {
            _free(w);
            uint256 bare = address(this).balance;
            if (bare < amount) IWrappedNative(w).withdraw(amount - bare);
        } else if (market.busy(address(this))) {
            // no wrapped token here: the gas coin can itself be a token the loan counts (USDC on Arc)
            revert Pledged();
        }
        (bool ok,) = to.call{value: amount}("");
        require(ok, "native transfer failed");
        emit Withdrawn(address(0), to, amount);
    }

    /// To another network: the vault's own address there (only while the vault is still its first owner's: the
    /// address there is theirs unless they handed that vault over too, which Lombard's app checks), or one of
    /// its saved withdrawal addresses, through a bridge adapter on the factory's list. Any fee the route
    /// charges in the native coin is sent with the call.
    function bridge(address adapter, address token, uint256 amount, address recipient, bytes calldata data)
        external payable onlyOwner keepsPledge
    {
        if (!factory.bridgeAdapter(adapter)) revert NotABridge();
        if (recipient == address(this) ? owner != firstOwner : !withdrawalAddress(recipient)) revert NotAWithdrawalAddress();
        _free(token);
        // the route's fee came with this call: it is not the vault's coin to wrap
        if (token == factory.wrappedNative()) _wrap(token, address(this).balance - msg.value);
        IERC20(token).forceApprove(adapter, amount);
        IBridgeAdapter(adapter).bridge{value: msg.value}(token, amount, recipient, data);
        IERC20(token).forceApprove(adapter, 0);
        emit Bridged(adapter, token, amount, recipient);
    }

    /// Native coin into the wrapped token. Anyone: it changes only the form the vault holds it in.
    function wrapNative() external keepsPledge returns (uint256) {
        return _wrapAll();
    }

    function _wrapAll() internal returns (uint256 amount) {
        amount = address(this).balance;
        address w = factory.wrappedNative();
        if (w == address(0)) return 0;
        _wrap(w, amount);
    }

    // ------------------------------------------------------------------ the market's power

    /// The market's only power: move a token as its rules allow (see LombardMarketV2).
    function release(address token, uint256 amount, address to) external {
        if (msg.sender != address(market)) revert NotMarket();
        _wrapIf(token);
        IERC20(token).safeTransfer(to, amount);
        emit Released(token, to, amount);
    }

    // ------------------------------------------------------------------ internals

    function _venue(address v) internal view {
        if (!factory.defiVenue(v)) revert NotAVenue();
    }

    /// Repaying and taking back stay open at a venue taken off the list: money in it must be able to leave.
    function _venueToLeave(address v) internal view {
        if (!factory.defiVenueKnown(v)) revert NotAVenue();
    }

    /// What the vault holds for its loan, without the native coin sent with this call (a bridge's fee).
    function _pledgeNow() internal view returns (address[] memory a, uint256[] memory h) {
        (a, h) = market.pledge(address(this));
        uint256 sent = msg.value;
        if (sent == 0) return (a, h);
        address w = factory.wrappedNative();
        for (uint256 i; i < a.length; ++i) if (a[i] == w) h[i] -= sent;      // each asset is there once
    }

    function _free(address token) internal view {
        if (market.pledged(address(this), token)) revert Pledged();
    }

    /// Before the wrapped native token leaves, the native coin joins it.
    function _wrapIf(address token) internal {
        if (address(this).balance > 0 && token == factory.wrappedNative()) _wrapAll();
    }

    function _wrap(address w, uint256 amount) internal {
        if (amount == 0) return;
        IWrappedNative(w).deposit{value: amount}();
        emit NativeWrapped(amount);
    }

    // ------------------------------------------------------------------ DeFi from the vault (owner only)
    //
    // The owner may borrow on Morpho Blue or Aave with the vault's own tokens, through protocols on
    // the factory's list. Collateral sits in the protocol in the vault's name; a token pledged to a
    // Lombard loan can't be used, not even to repay; what is borrowed goes only to a saved withdrawal address.

    uint256 private _flash;          // 1: Morpho to Lombard, 2: Lombard to Morpho (set only during a refinancing)
    address private _flashFrom;      // the Morpho the vault itself called (only it may call back)
    bytes32 private _flashData;      // what it was given to call back with, once

    function morphoSupplyCollateral(address morpho, MarketParams calldata p, uint256 assets) external onlyOwner keepsPledge {
        _venue(morpho);
        _wrapIf(p.collateralToken);
        _free(p.collateralToken);
        IERC20(p.collateralToken).forceApprove(morpho, assets);
        IMorphoBlue(morpho).supplyCollateral(p, assets, address(this), "");
        IERC20(p.collateralToken).forceApprove(morpho, 0);
    }

    function morphoBorrow(address morpho, MarketParams calldata p, uint256 assets, address receiver) external onlyOwner keepsPledge {
        _venue(morpho);
        if (!withdrawalAddress(receiver)) revert NotAWithdrawalAddress();
        IMorphoBlue(morpho).borrow(p, assets, 0, address(this), receiver);
    }

    /// Repays from what the vault holds (send the loan token to the vault first): ``assets``, or all of
    /// ``shares`` for at most ``assets``. The venue is allowed to take no more.
    function morphoRepay(address morpho, MarketParams calldata p, uint256 assets, uint256 shares) external onlyOwner keepsPledge {
        _venueToLeave(morpho);
        _wrapIf(p.loanToken);
        _free(p.loanToken);
        IERC20(p.loanToken).forceApprove(morpho, assets);
        IMorphoBlue(morpho).repay(p, shares == 0 ? assets : 0, shares, address(this), "");
        IERC20(p.loanToken).forceApprove(morpho, 0);
    }

    function morphoWithdrawCollateral(address morpho, MarketParams calldata p, uint256 assets) external onlyOwner keepsPledge {
        _venueToLeave(morpho);
        IMorphoBlue(morpho).withdrawCollateral(p, assets, address(this), address(this));    // back into the vault
    }

    function aaveSupply(address pool, address asset, uint256 amount) external onlyOwner keepsPledge {
        _venue(pool);
        _wrapIf(asset);
        _free(asset);
        IERC20(asset).forceApprove(pool, amount);
        IAavePool(pool).supply(asset, amount, address(this), 0);
        IERC20(asset).forceApprove(pool, 0);
    }

    function aaveBorrow(address pool, address asset, uint256 amount, address receiver) external onlyOwner keepsPledge {
        _venue(pool);
        if (!withdrawalAddress(receiver)) revert NotAWithdrawalAddress();
        uint256 before = IERC20(asset).balanceOf(address(this));
        IAavePool(pool).borrow(asset, amount, 2, 0, address(this));
        // only what the pool paid goes on, never what the vault already held
        IERC20(asset).safeTransfer(receiver, IERC20(asset).balanceOf(address(this)) - before);
    }

    function aaveRepay(address pool, address asset, uint256 amount) external onlyOwner keepsPledge {
        _venueToLeave(pool);
        _wrapIf(asset);
        _free(asset);
        IERC20(asset).forceApprove(pool, amount);
        IAavePool(pool).repay(asset, amount, 2, address(this));
        IERC20(asset).forceApprove(pool, 0);
    }

    function aaveWithdraw(address pool, address asset, uint256 amount) external onlyOwner keepsPledge {
        _venueToLeave(pool);
        IAavePool(pool).withdraw(asset, amount, address(this));                              // back into the vault
    }

    // ------------------------------------------------------------------ refinancing (one transaction, Morpho's free flash loan)

    /// Morpho to Lombard: borrow ``debt`` of the loan token for a moment, repay the Morpho loan, take
    /// the collateral back into the vault, open the Lombard loan with Lombard's signed terms (paid
    /// to the vault), and repay the flash loan. Anything left over stays in the vault.
    function refinanceMorphoToLombard(address morpho, MarketParams calldata p, uint256 debt, uint256 collateral,
                                      LoanTermsLite calldata t, bytes calldata sig, address[] calldata assets,
                                      uint256[] calldata amounts) external onlyOwner {
        _venue(morpho);
        _flashLoan(1, morpho, p, debt, abi.encode(p, collateral, t, sig, assets, amounts));
        // with the flash loan returned, the new loan's vault still holds everything Lombard priced
        (address[] memory a, uint256[] memory h) = market.pledge(address(this));
        for (uint256 i; i < a.length; ++i) if (a[i] != assets[i] || h[i] < amounts[i]) revert Pledged();
    }

    function _flashLoan(uint256 kind, address morpho, MarketParams calldata p, uint256 debt, bytes memory data) internal {
        (_flash, _flashFrom, _flashData) = (kind, morpho, keccak256(data));
        IMorphoBlue(morpho).flashLoan(p.loanToken, debt, data);
        if (_flashData != bytes32(0)) revert NotFlashing();                  // it never called back
        IERC20(p.loanToken).forceApprove(morpho, 0);
        IERC20(p.collateralToken).forceApprove(morpho, 0);
        (_flash, _flashFrom) = (0, address(0));
    }

    /// Lombard to Morpho: borrow the Lombard debt for a moment, repay the Lombard loan (the
    /// collateral is free again), supply it to the Morpho market, borrow there, repay the flash loan.
    function refinanceLombardToMorpho(address morpho, MarketParams calldata p, uint256 loanId, uint256 debt,
                                      uint256 collateral, uint256 borrowAssets) external onlyOwner {
        _venue(morpho);
        _flashLoan(2, morpho, p, debt, abi.encode(p, loanId, collateral, borrowAssets));
    }

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        address morpho = msg.sender;                         // the only spender it may name is itself
        if (morpho != _flashFrom || morpho == address(0) || keccak256(data) != _flashData) revert NotFlashing();
        _flashData = bytes32(0);
        if (_flash == 1) {
            (MarketParams memory p, uint256 collateral, LoanTermsLite memory t, bytes memory sig,
             address[] memory xs, uint256[] memory qs) =
                abi.decode(data, (MarketParams, uint256, LoanTermsLite, bytes, address[], uint256[]));
            IERC20(p.loanToken).forceApprove(morpho, type(uint256).max);
            (, uint128 shares,) = IMorphoBlue(morpho).position(_id(p), address(this));
            IMorphoBlue(morpho).repay(p, 0, shares, address(this), "");
            IMorphoBlue(morpho).withdrawCollateral(p, collateral, address(this), address(this));
            IMarketCalls(address(market)).borrow(t, sig, address(this), xs, qs, address(this));
            // Morpho takes the flash loan back (approved above): never out of the new loan's collateral
            _free(p.loanToken);
        } else {
            (MarketParams memory p, uint256 loanId, uint256 collateral, uint256 borrowAssets) =
                abi.decode(data, (MarketParams, uint256, uint256, uint256));
            IERC20(p.loanToken).forceApprove(address(market), assets);
            IMarketCalls(address(market)).repay(loanId, assets);
            IERC20(p.loanToken).forceApprove(address(market), 0);
            _free(p.collateralToken);
            _free(p.loanToken);
            IERC20(p.collateralToken).forceApprove(morpho, collateral);
            IMorphoBlue(morpho).supplyCollateral(p, collateral, address(this), "");
            IMorphoBlue(morpho).borrow(p, borrowAssets, 0, address(this), address(this));
            // last, after every outside call: the Lombard loan is gone, and no token's hook opened another
            // one against the flash-loaned money in between
            if (market.busy(address(this))) revert Pledged();
            IERC20(p.loanToken).forceApprove(morpho, assets);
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
        ++_era;                                               // the old owner's saved addresses end with them
        _saved[_era][msg.sender] = true;
        emit WithdrawalAddressSet(msg.sender, true);
    }

    /// Native coin from anyone (an exchange withdrawal, a wrapped token being unwrapped, a refund).
    receive() external payable {}
}
