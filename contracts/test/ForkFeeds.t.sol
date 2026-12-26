// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test, console2} from "forge-std/Test.sol";
import {ChainlinkOracle, IAggregatorV3} from "../src/ChainlinkOracle.sol";

contract FeedToken {
    uint8 public immutable decimals;

    constructor(uint8 d) {
        decimals = d;
    }
}

/// ChainlinkOracle with Chainlink's real feeds, on a copy of each main network (no keys, no transactions). The feeds
/// come from infra/markets/chainlink_main.json through research/markets/feeds_fork.py, which also compares the networks.
/// FORK_FEEDS=true NET=.. FEEDS=<symbol,..> AGGREGATORS=<address,..> HEARTBEATS=<seconds,..> USDC_FEED=.. SEQUENCER=..
/// forge test --match-contract ForkFeedsTest --fork-url <rpc>
contract ForkFeedsTest is Test {
    uint32 constant MARGIN = 1 hours;
    uint256 constant ONE = 1e18;

    function _feed(address a, uint256 heartbeat) internal view returns (ChainlinkOracle.Feed memory) {
        (, int256 now_,,,) = IAggregatorV3(a).latestRoundData();
        return ChainlinkOracle.Feed(IAggregatorV3(a), uint32(heartbeat) + MARGIN, uint128(uint256(now_) / 10), uint128(uint256(now_) * 10));
    }

    function test_every_feed_prices_an_asset() public {
        if (!vm.envOr("FORK_FEEDS", false)) vm.skip(true);
        string[] memory names = vm.envString("FEEDS", ",");
        address[] memory aggregators = vm.envAddress("AGGREGATORS", ",");
        uint256[] memory beats = vm.envUint("HEARTBEATS", ",");
        address usdcFeed = vm.envOr("USDC_FEED", address(0));
        IAggregatorV3 up = IAggregatorV3(vm.envOr("SEQUENCER", address(1)));
        address token = address(new FeedToken(18));
        address usd = address(new FeedToken(6));
        ChainlinkOracle.Feed memory none;
        for (uint256 i; i < names.length; ++i) {
            ChainlinkOracle.Feed memory f = _feed(aggregators[i], beats[i]);
            ChainlinkOracle o = new ChainlinkOracle(token, usd, f, none, up);
            (uint256 price, uint256 at) = o.latest();
            assertEq(at, block.timestamp, names[i]);
            (, int256 answer,, uint256 updated,) = f.aggregator.latestRoundData();
            // dollars with six decimals for one whole token
            assertApproxEqAbs(price * ONE / 1e36, uint256(answer) * 1e6 / 10 ** f.aggregator.decimals(), 1, names[i]);
            assertEq(o.price(), price, names[i]);
            console2.log(string.concat("CLORACLE ", vm.envString("NET"), " ", names[i]), price * ONE / 1e36);
            if (usdcFeed != address(0)) {                       // against USDC's own price, not one dollar
                (uint256 q, uint256 t) = new ChainlinkOracle(token, usd, f, _feed(usdcFeed, 1 days), up).latest();
                assertEq(t, block.timestamp, names[i]);
                assertApproxEqRel(q, price, 0.01e18, names[i]);
            }
            uint256 here = vm.getBlockTimestamp();              // block.timestamp would be read again after the warp (via-ir)
            vm.warp(updated + f.maxAge + 1);                    // a feed that stopped: an old price, never a wrong one
            (price, at) = o.latest();
            assertEq(at, 0, names[i]);
            assertGt(price, 0, names[i]);
            vm.warp(here);
        }
    }
}
