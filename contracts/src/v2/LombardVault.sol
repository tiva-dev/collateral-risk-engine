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

/// The market calls a vault makes for its owner (DeFi venues list, refinancing).
interface IMarketCalls {
    function factory() external view returns (IVenueList);
    function borrow(LoanTermsLite calldata t, bytes calldata sig, address vault, address[] calldata assets,
                    uint256[] calldata amounts, address receiver) external returns (uint256 id, bool opened);
    function repay(uint256 loanId, uint256 amount) external;
}

interface IVenueList {
    function defiVenue(address venue) external view returns (bool);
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

/// @title A borrower's Lombard vault (test networks only)
/// @notice One per borrower, at the same address on every EVM chain (VaultFactory). Anyone can
/// send tokens to it with a plain transfer, so an exchange withdrawal works; the address exists
/// before the vault is deployed, so deposits can arrive first. The owner is the borrower: a
/// passkey smart account or their own wallet (to the vault, just an address).
///   - The owner moves tokens out only to its saved withdrawal addresses, and not a token the
///     market holds pledged to an open loan or a pending request.
///   - The market moves tokens out only under LombardMarketV2's rules: a withdrawal Lombard's
///     risk check approved, a liquidation sale, or returning a cancelled request. It has no
///     other power over the vault.
/// Not audited. Not for real funds.
contract LombardVault is Initializable {
    using SafeERC20 for IERC20;

    address public owner;
    address public pendingOwner;
    IVaultMarket public market;
    mapping(address => bool) public withdrawalAddress;

    event WithdrawalAddressSet(address indexed to, bool allowed);
    event Withdrawn(address indexed token, address indexed to, uint256 amount);
    event Released(address indexed token, address indexed to, uint256 amount);
    event OwnershipTransferStarted(address indexed from, address indexed to);
    event OwnershipTransferred(address indexed from, address indexed to);

    error NotOwner();
    error NotMarket();
    error NotAWithdrawalAddress();
    error Pledged();
    error NotAVenue();
    error NotFlashing();

    constructor() { _disableInitializers(); }

    function initialize(address owner_, address market_) external initializer {
        owner = owner_;
        market = IVaultMarket(market_);
        withdrawalAddress[owner_] = true;
        emit OwnershipTransferred(address(0), owner_);
        emit WithdrawalAddressSet(owner_, true);
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    /// Where the owner may send tokens: their own account, an exchange deposit address...
    function setWithdrawalAddress(address to, bool allowed) external onlyOwner {
        withdrawalAddress[to] = allowed;
        emit WithdrawalAddressSet(to, allowed);
    }

    function withdraw(address token, uint256 amount, address to) external onlyOwner {
        if (!withdrawalAddress[to]) revert NotAWithdrawalAddress();
        if (market.pledged(address(this), token)) revert Pledged();
        IERC20(token).safeTransfer(to, amount);
        emit Withdrawn(token, to, amount);
    }

    /// Native coin sent by mistake (never collateral: wrapped tokens are).
    function withdrawNative(uint256 amount, address payable to) external onlyOwner {
        if (!withdrawalAddress[to]) revert NotAWithdrawalAddress();
        (bool ok,) = to.call{value: amount}("");
        require(ok, "native transfer failed");
    }

    /// The market's only power: move a token as its rules allow (see LombardMarketV2).
    function release(address token, uint256 amount, address to) external {
        if (msg.sender != address(market)) revert NotMarket();
        IERC20(token).safeTransfer(to, amount);
        emit Released(token, to, amount);
    }

    // ------------------------------------------------------------------ DeFi from the vault (owner only)
    //
    // The owner may borrow on Morpho Blue or Aave with the vault's own tokens, through protocols on
    // the factory's list. Collateral sits in the protocol in the vault's name; a token pledged to a
    // Lombard loan can't be used; what is borrowed goes only to a saved withdrawal address.

    uint256 private _flash;          // 1: Morpho to Lombard, 2: Lombard to Morpho (set only during a refinancing)
    address private _flashFrom;      // the Morpho the vault itself called (only it may call back)

    function _venue(address v) internal view {
        if (!IMarketCalls(address(market)).factory().defiVenue(v)) revert NotAVenue();
    }

    function _free(address token) internal view {
        if (market.pledged(address(this), token)) revert Pledged();
    }

    function morphoSupplyCollateral(address morpho, MarketParams calldata p, uint256 assets) external onlyOwner {
        _venue(morpho);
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

    function aaveSupply(address pool, address asset, uint256 amount) external onlyOwner {
        _venue(pool);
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
                                      uint256[] calldata amounts) external onlyOwner {
        _venue(morpho);
        (_flash, _flashFrom) = (1, morpho);
        IMorphoBlue(morpho).flashLoan(p.loanToken, debt, abi.encode(morpho, p, collateral, t, sig, assets, amounts));
        (_flash, _flashFrom) = (0, address(0));
    }

    /// Lombard to Morpho: borrow the Lombard debt for a moment, repay the Lombard loan (the
    /// collateral is free again), supply it to the Morpho market, borrow there, repay the flash loan.
    function refinanceLombardToMorpho(address morpho, MarketParams calldata p, uint256 loanId, uint256 debt,
                                      uint256 collateral, uint256 borrowAssets) external onlyOwner {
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

    receive() external payable {}
}
