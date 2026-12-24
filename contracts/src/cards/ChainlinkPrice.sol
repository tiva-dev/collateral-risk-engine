// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20Metadata} from "@openzeppelin/contracts/token/ERC20/extensions/IERC20Metadata.sol";
import {IPriceOracle} from "../Interfaces.sol";

interface IAggregatorV3 {
    function decimals() external view returns (uint8);
    function latestRoundData() external view returns (uint80, int256 answer, uint256, uint256 updatedAt, uint80);
}

/// @title A free Chainlink price feed (token/USD) as the card wallet's oracle: USDC units per token unit, x1e36.
/// USDC is taken at $1. A price of zero or less reads as zero, which the wallet refuses. Not audited.
contract ChainlinkPrice is IPriceOracle {
    IAggregatorV3 public immutable feed;
    uint256 public immutable scale;

    constructor(IAggregatorV3 feed_, address token, address usdc) {
        feed = feed_;
        scale = 10 ** (36 + IERC20Metadata(usdc).decimals() - IERC20Metadata(token).decimals() - feed_.decimals());
    }

    function latest() external view returns (uint256 price, uint256 updatedAt) {
        (, int256 answer,, uint256 at,) = feed.latestRoundData();
        return (answer > 0 ? uint256(answer) * scale : 0, at);
    }
}
