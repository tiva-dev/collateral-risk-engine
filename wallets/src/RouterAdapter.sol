// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {ISaleAdapter} from "./Interfaces.sol";

/// @title Sells any token through a swap router (Uniswap, an aggregator) with a route found off-chain
/// @notice ``data`` is abi.encode(router, callData), with this contract as the route's recipient. The
/// routers are fixed when it is deployed; another router means another adapter, which the hub lists with
/// its delay. It holds nothing between calls, so a bad route can only lose the sale in hand, and the
/// wallet refuses a sale under its floor. Not audited.
contract RouterAdapter is ISaleAdapter, ReentrancyGuard {
    using SafeERC20 for IERC20;

    mapping(address => bool) public router;

    error NotListed();
    error RouteFailed(bytes reason);

    constructor(address[] memory routers) {
        for (uint256 i; i < routers.length; ++i) router[routers[i]] = true;
    }

    function sell(address token, uint256 amountIn, address usdc, bytes calldata data) external nonReentrant returns (uint256 out) {
        (address r, bytes memory callData) = abi.decode(data, (address, bytes));
        if (!router[r] || token == usdc) revert NotListed();
        IERC20(token).safeTransferFrom(msg.sender, address(this), amountIn);
        uint256 have = IERC20(token).balanceOf(address(this));                // less, if the token taxes transfers
        IERC20(token).forceApprove(r, have);
        uint256 before = IERC20(usdc).balanceOf(address(this));              // someone's gift is not what the sale brought
        (bool ok, bytes memory why) = r.call(callData);
        if (!ok) revert RouteFailed(why);
        IERC20(token).forceApprove(r, 0);
        out = IERC20(usdc).balanceOf(address(this)) - before;
        IERC20(usdc).forceApprove(msg.sender, out);                          // the caller takes it
        uint256 left = IERC20(token).balanceOf(address(this));
        if (left != 0) IERC20(token).safeTransfer(msg.sender, left);
    }
}
