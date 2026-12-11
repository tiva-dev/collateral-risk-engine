// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {PoolAdapter} from "../src/adapters/PoolAdapter.sol";

/// The pool adapter against Uniswap's real router and pools on a fork of Base (FORK_POOLS=true,
/// from the fork workflow). Sells 1 WETH for USDC through the 0.05% pool; no keys, nothing sent.
contract ForkPoolsTest is Test {
    address constant ROUTER = 0x2626664c2603336E57B271c5C0b26F421741e481;   // SwapRouter02 on Base
    address constant WETH = 0x4200000000000000000000000000000000000006;
    address constant USDC = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    PoolAdapter pools;

    function setUp() public {
        if (!vm.envOr("FORK_POOLS", false)) {
            vm.skip(true);
            return;
        }
        pools = new PoolAdapter(address(this), ROUTER, false);
        pools.setCaller(address(this), true);
    }

    function test_fork_sells_weth_for_usdc_through_uniswap_on_base() public {
        deal(WETH, address(pools), 1e18);                  // the market sends the collateral first
        uint256 before = IERC20(USDC).balanceOf(address(this));   // the default test address holds dust on Base
        uint256 out = pools.sell(WETH, USDC, 1e18, 500e6, address(this), abi.encodePacked(WETH, uint24(500), USDC));
        assertEq(IERC20(USDC).balanceOf(address(this)) - before, out);
        assertGt(out, 500e6);
        assertEq(IERC20(WETH).balanceOf(address(pools)), 0);
        assertEq(IERC20(WETH).allowance(address(pools), ROUTER), 0);
        emit log_named_uint("FORKPOOLS base WETH->USDC out (6dp)", out);
    }

    function test_fork_a_floor_above_the_pool_price_reverts() public {
        deal(WETH, address(pools), 1e18);
        vm.expectRevert();
        pools.sell(WETH, USDC, 1e18, 1_000_000e6, address(this), abi.encodePacked(WETH, uint24(500), USDC));
    }
}
