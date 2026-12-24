// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable2Step, Ownable} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ISwapAdapter} from "../Interfaces.sol";

/// Uniswap SwapRouter02 (Base, Ethereum, Arbitrum, Robinhood Chain): no deadline in the params.
interface IRouter02 {
    struct ExactInputParams {
        bytes path;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
    }
    function exactInput(ExactInputParams calldata params) external payable returns (uint256 amountOut);
}

/// The first Uniswap v3 router shape, which Aerodrome Slipstream also uses (tick spacing in the
/// path in place of the fee): a deadline in the params.
interface IRouterV1 {
    struct ExactInputParams {
        bytes path;
        address recipient;
        uint256 deadline;
        uint256 amountIn;
        uint256 amountOutMinimum;
    }
    function exactInput(ExactInputParams calldata params) external payable returns (uint256 amountOut);
}

/// @title PoolAdapter
/// @notice Sells collateral through on-chain pools (concentrated-liquidity routers) for the
///         market's liquidations, and for one-click conversions. No exchange account: the router
///         swaps against public pools in the same transaction.
/// @dev `data` is the router path (token, fee or tick spacing, token, ...). It must start at the
///      collateral and end at the loan token. Only allow-listed callers (the markets) can sell; the
///      caller sends the tokens in first, in the same transaction, and enforces its own floor too.
contract PoolAdapter is ISwapAdapter, Ownable2Step {
    using SafeERC20 for IERC20;

    address public immutable router;
    bool public immutable legacy;           // true: IRouterV1 (deadline), false: IRouter02
    mapping(address => bool) public callers;

    event CallerSet(address caller, bool allowed);
    event Sold(address indexed collateralToken, address indexed loanToken, uint256 amountIn, uint256 amountOut, address to);

    error NotCaller();
    error BadPath();
    error TooLittle(uint256 out, uint256 minOut);

    constructor(address owner_, address router_, bool legacy_) Ownable(owner_) {
        router = router_;
        legacy = legacy_;
    }

    function setCaller(address caller, bool allowed) external onlyOwner {
        callers[caller] = allowed;
        emit CallerSet(caller, allowed);
    }

    function sell(address collateralToken, address loanToken, uint256 amountIn, uint256 minOut, address to,
                  bytes calldata data) external returns (uint256 amountOut) {
        if (!callers[msg.sender]) revert NotCaller();
        if (data.length < 43 || (data.length - 20) % 23 != 0 || address(bytes20(data[:20])) != collateralToken
            || address(bytes20(data[data.length - 20:])) != loanToken) revert BadPath();
        IERC20(collateralToken).forceApprove(router, amountIn);
        if (legacy) {
            amountOut = IRouterV1(router).exactInput(IRouterV1.ExactInputParams(data, to, block.timestamp, amountIn, minOut));
        } else {
            amountOut = IRouter02(router).exactInput(IRouter02.ExactInputParams(data, to, amountIn, minOut));
        }
        IERC20(collateralToken).forceApprove(router, 0);
        // a pool that ran out of depth takes only part: the rest goes back to the caller
        uint256 left = IERC20(collateralToken).balanceOf(address(this));
        if (left > 0) IERC20(collateralToken).safeTransfer(msg.sender, left < amountIn ? left : amountIn);
        if (amountOut < minOut) revert TooLittle(amountOut, minOut);
        emit Sold(collateralToken, loanToken, amountIn, amountOut, to);
    }

    /// Anything left here by mistake goes back to the owner (the adapter holds nothing between calls).
    function sweep(address token, address to) external onlyOwner {
        IERC20(token).safeTransfer(to, IERC20(token).balanceOf(address(this)));
    }
}
