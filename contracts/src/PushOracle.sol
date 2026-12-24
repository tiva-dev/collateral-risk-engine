// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {IPriceOracle} from "./Interfaces.sol";
import {RollingLimit} from "./RollingLimit.sol";

/// @title A price Lombard's watcher pushes (test networks, and assets no independent feed covers)
/// @notice Price of one base unit of the asset, scaled as LombardMarketV2 expects: loan-token units
/// per asset unit, times 1e36. The owner sets the first price. After that the updater may move it at
/// most ``maxStepBps`` within any ten minutes; the owner is not limited (a split) and can replace the
/// updater. LombardMarketV2 refuses a sale whose keeper is also this oracle's updater, so one stolen
/// key can't both set a price and sell at it. The market refuses a price older than the asset's
/// maxOracleAge. Use ChainlinkOracle wherever Chainlink has a feed.
contract PushOracle is IPriceOracle, Ownable2Step {
    using RollingLimit for RollingLimit.Range;

    string public symbol;
    address public updater;
    uint16 public maxStepBps = 1500;
    uint256 internal _price;
    uint256 internal _updatedAt;
    RollingLimit.Range internal _range;

    event PriceSet(uint256 price, uint256 updatedAt);
    event UpdaterSet(address updater);
    event MaxStepSet(uint16 bps);

    error NotUpdater();
    error BadPrice();
    error BadStep();

    constructor(address owner_, address updater_, string memory symbol_) Ownable(owner_) {
        updater = updater_;
        symbol = symbol_;
    }

    function setUpdater(address u) external onlyOwner {
        updater = u;
        emit UpdaterSet(u);
    }

    function setMaxStep(uint16 bps) external onlyOwner {
        if (bps == 0 || bps > 2500) revert BadStep();
        maxStepBps = bps;
        emit MaxStepSet(bps);
    }

    /// The least and most the updater may set now.
    function bounds() public view returns (uint256 low, uint256 high) {
        return _range.bounds(_price, maxStepBps);
    }

    function set(uint256 price) external {
        bool isOwner = msg.sender == owner();
        if (msg.sender != updater && !isOwner) revert NotUpdater();
        if (price == 0) revert BadPrice();
        if (isOwner) {
            _range.reset(price);
        } else {
            (uint256 low, uint256 high) = bounds();
            if (_price == 0 || price < low || price > high) revert BadPrice();
            _range.record(_price, price);
        }
        _price = price;
        _updatedAt = block.timestamp;
        emit PriceSet(price, block.timestamp);
    }

    function latest() external view returns (uint256, uint256) { return (_price, _updatedAt); }
}
