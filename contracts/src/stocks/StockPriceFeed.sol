// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IPriceOracle} from "../Interfaces.sol";

interface IStockKeeper {
    function keeper() external view returns (address);
}

/// @title One tokenized stock's price, for Morpho Blue markets and Lombard's own market
/// @notice ``price()`` is Morpho's oracle interface: loan-token units per collateral-token unit, times
/// 1e36 (so it already accounts for both tokens' decimals). ``latest()`` is the same price with its
/// time, as LombardMarketV2 reads it. Only the StockMarkets contract that created it sets the price.
/// An old price doesn't make ``price()`` revert: Morpho would then block collateral withdrawals and
/// liquidations alike. A pause does (a split, a halt, a stolen key), on purpose, until the owner sets a price.
contract StockPriceFeed is IPriceOracle {
    address public immutable markets;
    address public immutable collateral;     // the tokenized stock
    address public immutable loanToken;      // USDC, USDT...
    string public symbol;                    // the underlying stock (NVDA)
    uint256 internal _price;
    uint256 internal _updatedAt;
    bool public paused;

    event PriceSet(uint256 price, uint256 updatedAt);
    event Paused(bool on);

    error NotMarkets();
    error OnPause();

    /// Only the stock and loan token, so the feed's address depends on nothing else (CREATE2).
    constructor(address collateral_, address loanToken_) {
        markets = msg.sender;
        collateral = collateral_;
        loanToken = loanToken_;
    }

    function init(string calldata symbol_, uint256 price_) external {
        if (msg.sender != markets || _updatedAt != 0) revert NotMarkets();
        symbol = symbol_;
        _price = price_;
        _updatedAt = block.timestamp;
        emit PriceSet(price_, block.timestamp);
    }

    /// ``at``: when the quote was made.
    function set(uint256 price_, uint256 at) external {
        if (msg.sender != markets) revert NotMarkets();
        (_price, _updatedAt) = (price_, at);
        emit PriceSet(price_, at);
    }

    function setPaused(bool on) external {
        if (msg.sender != markets) revert NotMarkets();
        paused = on;
        emit Paused(on);
    }

    /// Morpho Blue's IOracle.
    function price() external view returns (uint256) {
        if (paused) revert OnPause();
        return _price;
    }

    /// Who pushes this price. LombardMarketV2 refuses a sale by the same key.
    function updater() external view returns (address) {
        return IStockKeeper(markets).keeper();
    }

    function latest() external view returns (uint256, uint256) {
        return (_price, paused ? 0 : _updatedAt);
    }
}
