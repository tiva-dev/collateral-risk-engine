// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {PoolAdapter} from "../src/adapters/PoolAdapter.sol";
import {Swapper} from "../src/adapters/Swapper.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

/// The pool adapter against Uniswap's real router and pools on a fork of Base (FORK_POOLS=true,
/// from the fork workflow). Sells 1 WETH for USDC through the 0.05% pool; no keys, nothing sent.
contract ForkPoolsTest is Test {
    address constant ROUTER = 0x2626664c2603336E57B271c5C0b26F421741e481;   // SwapRouter02 on Base
    address constant WETH = 0x4200000000000000000000000000000000000006;
    address constant USDC = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    PoolAdapter pools;

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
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
        uint256 out = pools.sell(WETH, USDC, 1e18, 500e6, address(this), abi.encodePacked(uint256(0), WETH, uint24(500), USDC));
        assertEq(IERC20(USDC).balanceOf(address(this)) - before, out);
        assertGt(out, 500e6);
        assertEq(IERC20(WETH).balanceOf(address(pools)), 0);
        assertEq(IERC20(WETH).allowance(address(pools), ROUTER), 0);
        emit log_named_uint("FORKPOOLS base WETH->USDC out (6dp)", out);
    }

    function test_fork_a_floor_above_the_pool_price_reverts() public {
        deal(WETH, address(pools), 1e18);
        vm.expectRevert();
        pools.sell(WETH, USDC, 1e18, 1_000_000e6, address(this), abi.encodePacked(uint256(0), WETH, uint24(500), USDC));
    }
}

/// One-click conversion against the real pools on a fork of Ethereum (FORK_SWAP=true): 10,000 USDC
/// to USDT through Uniswap's 0.01% pool.
contract ForkSwapTest is Test {
    address constant ROUTER = 0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45;   // SwapRouter02 on Ethereum
    address constant USDC = 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48;
    address constant USDT = 0xdAC17F958D2ee523a2206206994597C13D831ec7;

    function setUp() public {
        if (!vm.envOr("FORK_SWAP", false)) vm.skip(true);
    }

    function test_fork_usdc_to_usdt_through_uniswap() public {
        Swapper sw = new Swapper(ROUTER);
        deal(USDC, address(this), 10_000e6);
        IERC20(USDC).approve(address(sw), 10_000e6);
        uint256 before = IERC20(USDT).balanceOf(address(this));
        uint256 out = sw.swap(USDC, USDT, 10_000e6, 9_900e6, abi.encodePacked(USDC, uint24(100), USDT));
        assertEq(IERC20(USDT).balanceOf(address(this)) - before, out);
        assertGt(out, 9_900e6);
        emit log_named_uint("FORKSWAP 10,000 USDC -> USDT (6dp)", out);
    }
}
