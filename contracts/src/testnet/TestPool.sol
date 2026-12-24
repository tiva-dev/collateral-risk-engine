// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {IPriceOracle, ISwapAdapter} from "../Interfaces.sol";

/// Test networks only: sells at the oracle's price out of the test dollars it holds.
contract TestPool is ISwapAdapter {
    using SafeERC20 for IERC20;

    IPriceOracle public immutable oracle;

    constructor(IPriceOracle o) { oracle = o; }

    function sell(address, address loanToken, uint256 amountIn, uint256 minOut, address to, bytes calldata)
        external returns (uint256 out)
    {
        (uint256 price,) = oracle.latest();
        out = amountIn * price / 1e36;
        require(out >= minOut, "too little");
        IERC20(loanToken).safeTransfer(to, out);
    }
}
