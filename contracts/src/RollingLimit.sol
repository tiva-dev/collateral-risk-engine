// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

/// @title How far a pushed price may move in any WINDOW, whatever the number and timing of the pushes
/// @notice Keeps the lowest and highest price in force in the current and the previous ten-minute bucket.
/// Two prices less than WINDOW apart always fall in the same or in neighbouring buckets, so a price
/// within ``stepBps`` of both extremes is within it of every price of the last WINDOW. (It can hold a
/// price back for up to two windows; the price's owner is not limited.)
library RollingLimit {
    uint256 internal constant WINDOW = 10 minutes;
    uint256 internal constant BPS = 10_000;

    struct Range {
        uint256 low;
        uint256 high;
        uint256 prevLow;
        uint256 prevHigh;
        uint256 bucket;
    }

    /// The least and most the next price may be. ``last`` is the price in force.
    function bounds(Range storage r, uint256 last, uint256 stepBps) internal view returns (uint256, uint256) {
        (uint256 low, uint256 high, uint256 prevLow, uint256 prevHigh) = _roll(r, last);
        if (prevLow < low) low = prevLow;
        if (prevHigh > high) high = prevHigh;
        return (high - high * stepBps / BPS, low + low * stepBps / BPS);
    }

    /// A price accepted: it joins the current bucket.
    function record(Range storage r, uint256 last, uint256 price) internal {
        (uint256 low, uint256 high, uint256 prevLow, uint256 prevHigh) = _roll(r, last);
        (r.low, r.high) = (price < low ? price : low, price > high ? price : high);
        (r.prevLow, r.prevHigh, r.bucket) = (prevLow, prevHigh, block.timestamp / WINDOW);
    }

    /// The owner's price (a split, a correction): everything is measured from it.
    function reset(Range storage r, uint256 price) internal {
        (r.low, r.high, r.prevLow, r.prevHigh, r.bucket) = (price, price, price, price, block.timestamp / WINDOW);
    }

    function _roll(Range storage r, uint256 last) private view
        returns (uint256 low, uint256 high, uint256 prevLow, uint256 prevHigh)
    {
        uint256 now_ = block.timestamp / WINDOW;
        if (r.high != 0 && now_ == r.bucket) return (r.low, r.high, r.prevLow, r.prevHigh);
        if (r.high != 0 && now_ == r.bucket + 1) return (last, last, r.low, r.high);
        return (last, last, last, last);
    }
}
