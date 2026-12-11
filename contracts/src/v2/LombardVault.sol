// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {Initializable} from "@openzeppelin/contracts/proxy/utils/Initializable.sol";

/// What the vault asks the market before it lets its owner move a token.
interface IVaultMarket {
    function pledged(address vault, address token) external view returns (bool);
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
