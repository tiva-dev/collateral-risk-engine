// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {IBridgeAdapter} from "../v2/LombardVault.sol";

interface IFloatProgram {
    function usdc() external view returns (address);
    function operator(address) external view returns (bool);
    function isWallet(address) external view returns (bool);
}

interface IPayTo {
    function payTo() external view returns (address);
}

/// @title Tiva's USDC float: pays a card payment now that a customer's asset on another network repays
/// @notice No bridge finishes inside a card authorisation. So when the customer's money is on another
/// network, this contract on the card network pays their ``payTo`` at once (``advance``), and their asset
/// is sold into the float on its own network (CardWallet.collect). ``rebalance`` brings that USDC back.
/// An operator can pay only a customer's own signed ``payTo``, within a cap per payment and per day, and
/// can move USDC only to the owner's named home float. It is Tiva's money, never a customer's. Not audited.
contract CardFloat is Ownable2Step {
    using SafeERC20 for IERC20;

    IFloatProgram public immutable program;
    uint128 public maxPayment;
    uint128 public maxPerDay;
    uint128 public advancedToday;
    uint64 public day;
    address public home;                               // the card network's float, for ``rebalance``
    mapping(address => bool) public bridgeAdapter;
    mapping(bytes32 => uint256) public advanced;       // authorisation id => USDC paid

    event LimitsSet(uint128 maxPayment, uint128 maxPerDay);
    event HomeSet(address home);
    event BridgeAdapterSet(address adapter, bool allowed);
    event Advanced(bytes32 indexed authId, address indexed wallet, address indexed to, uint256 usdc);
    event Rebalanced(address adapter, uint256 usdc);

    error NotOperator();
    error NotAllowed();
    error AlreadyPaid();
    error OverLimit();

    constructor(address owner_, IFloatProgram program_, uint128 maxPayment_, uint128 maxPerDay_) Ownable(owner_) {
        program = program_;
        (maxPayment, maxPerDay) = (maxPayment_, maxPerDay_);
        emit LimitsSet(maxPayment_, maxPerDay_);
    }

    modifier onlyOperator() {
        if (!program.operator(msg.sender)) revert NotOperator();
        _;
    }

    function setLimits(uint128 maxPayment_, uint128 maxPerDay_) external onlyOwner {
        (maxPayment, maxPerDay) = (maxPayment_, maxPerDay_);
        emit LimitsSet(maxPayment_, maxPerDay_);
    }

    function setHome(address home_) external onlyOwner {
        home = home_;
        emit HomeSet(home_);
    }

    function setBridgeAdapter(address a, bool allowed) external onlyOwner {
        bridgeAdapter[a] = allowed;
        emit BridgeAdapterSet(a, allowed);
    }

    function advance(bytes32 authId, address wallet, uint256 usdcOut) external onlyOperator {
        if (advanced[authId] != 0) revert AlreadyPaid();
        if (!program.isWallet(wallet)) revert NotAllowed();
        address to = IPayTo(wallet).payTo();
        if (to == address(0) || usdcOut == 0) revert NotAllowed();
        uint64 today = uint64(block.timestamp / 1 days);
        if (today != day) (day, advancedToday) = (today, 0);
        if (usdcOut > maxPayment || uint256(advancedToday) + usdcOut > maxPerDay) revert OverLimit();
        advancedToday += uint128(usdcOut);
        advanced[authId] = usdcOut;
        IERC20(program.usdc()).safeTransfer(to, usdcOut);
        emit Advanced(authId, wallet, to, usdcOut);
    }

    /// USDC collected on this network, home to the card network's float.
    function rebalance(IBridgeAdapter adapter, uint256 usdcAmount, bytes calldata data) external payable onlyOperator {
        if (!bridgeAdapter[address(adapter)] || home == address(0)) revert NotAllowed();
        IERC20 usdc = IERC20(program.usdc());
        usdc.forceApprove(address(adapter), usdcAmount);
        adapter.bridge{value: msg.value}(address(usdc), usdcAmount, home, data);
        usdc.forceApprove(address(adapter), 0);
        emit Rebalanced(address(adapter), usdcAmount);
    }

    function withdraw(IERC20 token, uint256 amount, address to) external onlyOwner {
        token.safeTransfer(to, amount);
    }

    receive() external payable {}
}
