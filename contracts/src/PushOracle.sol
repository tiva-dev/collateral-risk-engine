// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {IPriceOracle} from "./Interfaces.sol";

/// @title A price Lombard's watcher pushes (test networks only)
/// @notice Price of one base unit of the asset, scaled as LombardMarket expects: loan-token units
/// per asset unit, times 1e36. The updater is Lombard's keeper; the owner can replace it. The
/// market refuses a price older than the asset's maxOracleAge, so a stopped watcher halts new
/// loans and liquidations instead of letting them run on a stale price.
contract PushOracle is IPriceOracle, Ownable2Step {
    string public symbol;
    address public updater;
    uint256 internal _price;
    uint256 internal _updatedAt;

    event PriceSet(uint256 price, uint256 updatedAt);
    event UpdaterSet(address updater);

    error NotUpdater();

    constructor(address owner_, address updater_, string memory symbol_) Ownable(owner_) {
        updater = updater_;
        symbol = symbol_;
    }

    function setUpdater(address u) external onlyOwner {
        updater = u;
        emit UpdaterSet(u);
    }

    function set(uint256 price) external {
        if (msg.sender != updater && msg.sender != owner()) revert NotUpdater();
        _price = price;
        _updatedAt = block.timestamp;
        emit PriceSet(price, block.timestamp);
    }

    function latest() external view returns (uint256, uint256) { return (_price, _updatedAt); }
}
