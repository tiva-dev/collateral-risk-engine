// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {StreamsStockFeed, IVerifierProxy, ReportV8} from "../src/stocks/StreamsStockFeed.sol";

/// Stands in for Chainlink's verifier: returns the report when "signed" by the DON key, else reverts.
contract MockVerifier is IVerifierProxy {
    function verify(bytes calldata payload, bytes calldata) external payable returns (bytes memory) {
        (bytes32[3] memory ctx, bytes memory report) = abi.decode(payload, (bytes32[3], bytes));
        require(ctx[0] == keccak256("chainlink DON"), "bad signature");
        return report;
    }
}

contract StreamsStockFeedTest is Test {
    bytes32 constant NVDA_STREAM = bytes32(uint256(0x0008) << 240 | 0xabc);
    MockVerifier verifier = new MockVerifier();
    StreamsStockFeed feed;

    function setUp() public {
        feed = new StreamsStockFeed(verifier, NVDA_STREAM, 18, 6, 18);     // 18-dp stream, USDC loans, 18-dp token
    }

    function _signed(bytes32 stream, uint32 at, int192 mid, bool genuine) internal pure returns (bytes memory) {
        ReportV8 memory r = ReportV8(stream, at, at, 0, 0, at + 3600, uint64(at) * 1e9, mid, 2);
        bytes32[3] memory ctx;
        ctx[0] = genuine ? keccak256("chainlink DON") : bytes32(0);
        return abi.encode(ctx, abi.encode(r));
    }

    function test_a_verified_chainlink_price_becomes_the_morpho_price() public {
        feed.update(_signed(NVDA_STREAM, 1_800_000_000, 180e18, true));     // NVDA $180
        assertEq(feed.price(), 180e6 * 1e36 / 1e18);                          // USDC units per token unit, x1e36
        (uint256 p, uint256 at) = feed.latest();
        assertEq(p, feed.price());
        assertEq(at, 1_800_000_000);
        assertEq(feed.marketStatus(), 2);
    }

    function test_unsigned_other_streams_and_old_reports_are_refused() public {
        vm.expectRevert(bytes("bad signature"));
        feed.update(_signed(NVDA_STREAM, 1_800_000_000, 1, false));          // Lombard can't make up a price
        vm.expectRevert(abi.encodeWithSelector(StreamsStockFeed.WrongStream.selector, bytes32(uint256(7))));
        feed.update(_signed(bytes32(uint256(7)), 1_800_000_000, 180e18, true));
        feed.update(_signed(NVDA_STREAM, 1_800_000_100, 181e18, true));
        vm.expectRevert(abi.encodeWithSelector(StreamsStockFeed.Stale.selector, uint32(1_800_000_050)));
        feed.update(_signed(NVDA_STREAM, 1_800_000_050, 100e18, true));      // a replay of an older price
        vm.expectRevert(StreamsStockFeed.BadPrice.selector);
        feed.update(_signed(NVDA_STREAM, 1_800_000_200, -1, true));
    }
}
