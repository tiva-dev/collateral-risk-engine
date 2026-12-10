// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

/// @notice Price of one market's collateral in its loan token: `price` is scaled by 1e36 so that
/// `collateralAmount * price / 1e36` is the value in the loan token's smallest units (the
/// convention Morpho Blue uses). `updatedAt` is the time of the observation.
interface IPriceOracle {
    function latest() external view returns (uint256 price, uint256 updatedAt);
}

/// @notice Sells collateral for the loan token during a liquidation. The market sends
/// `amountIn` collateral to the adapter first; the adapter must send at least `minOut` loan
/// tokens to `to`, or revert. Only adapters the owner allow-lists can be used.
interface ISwapAdapter {
    function sell(address collateralToken, address loanToken, uint256 amountIn, uint256 minOut, address to,
                  bytes calldata data) external returns (uint256 amountOut);
}
