// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {MarketParams} from "../liquidity/DeFi.sol";

/// Morpho Blue's Market struct (morpho-org/morpho-blue IMorpho).
struct MorphoMarket {
    uint128 totalSupplyAssets;
    uint128 totalSupplyShares;
    uint128 totalBorrowAssets;
    uint128 totalBorrowShares;
    uint128 lastUpdate;
    uint128 fee;
}

/// @title A fixed borrow rate for Lombard's own Morpho Blue instance on test networks
/// @notice Morpho Blue's IIrm. On main networks Lombard's stock markets use Morpho's Adaptive Curve
/// IRM, which Morpho's governance enabled; a test network instance has none, so this stands in.
contract FixedRateIrm {
    uint256 public immutable ratePerSecond;

    constructor(uint256 aprWad) {
        ratePerSecond = aprWad / 365 days;
    }

    function borrowRate(MarketParams memory, MorphoMarket memory) external view returns (uint256) {
        return ratePerSecond;
    }

    function borrowRateView(MarketParams memory, MorphoMarket memory) external view returns (uint256) {
        return ratePerSecond;
    }
}
