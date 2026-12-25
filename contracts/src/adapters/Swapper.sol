// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {IRouter02} from "./PoolAdapter.sol";

/// @title Swapper
/// @notice One-click conversion (e.g. USDC to USDT) through public pools: takes the caller's own
///         tokens (it approves this first), swaps through the router, and pays the caller. It never
///         holds anything between calls and can't touch anyone else's tokens, so anyone may use it.
/// @dev ``path`` is the router path (token, fee, token, ...), from ``tokenIn`` to ``tokenOut``.
contract Swapper is ReentrancyGuard {
    using SafeERC20 for IERC20;

    address public immutable router;

    event Swapped(address indexed caller, address tokenIn, address tokenOut, uint256 amountIn, uint256 amountOut);

    error BadPath();

    constructor(address router_) {
        router = router_;
    }

    function swap(address tokenIn, address tokenOut, uint256 amountIn, uint256 minOut, bytes calldata path)
        external nonReentrant returns (uint256 amountOut)
    {
        if (path.length < 43 || (path.length - 20) % 23 != 0 || address(bytes20(path[:20])) != tokenIn
            || address(bytes20(path[path.length - 20:])) != tokenOut) revert BadPath();
        uint256 before = IERC20(tokenIn).balanceOf(address(this));
        IERC20(tokenIn).safeTransferFrom(msg.sender, address(this), amountIn);
        amountIn = IERC20(tokenIn).balanceOf(address(this)) - before;      // what arrived
        IERC20(tokenIn).forceApprove(router, amountIn);
        amountOut = IRouter02(router).exactInput(IRouter02.ExactInputParams(path, msg.sender, amountIn, minOut));
        IERC20(tokenIn).forceApprove(router, 0);
        uint256 left = IERC20(tokenIn).balanceOf(address(this)) - before;      // what a shallow pool did not take
        if (left > 0) IERC20(tokenIn).safeTransfer(msg.sender, left);
        emit Swapped(msg.sender, tokenIn, tokenOut, amountIn, amountOut);
    }
}
