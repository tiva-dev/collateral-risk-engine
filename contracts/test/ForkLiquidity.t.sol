// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LiquidityVault} from "../src/liquidity/LiquidityVault.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

interface IMorphoPosition {
    function position(bytes32 id, address user) external view returns (uint256 supplyShares, uint128 borrowShares, uint128 collateral);
}

/// The liquidity vault against the real Morpho Blue on a fork of Base (FORK_MORPHO=true and the
/// market from Morpho's API, MB_*): supply 10,000 USDC in the vault's name, then take it back.
contract ForkLiquidityTest is Test {
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    LiquidityVault lv;
    MarketParams p;
    address institution = address(0x1E);
    address allocator = address(0xA110);

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
        if (!vm.envOr("FORK_MORPHO", false)) {
            vm.skip(true);
            return;
        }
        p = MarketParams(vm.envAddress("MB_LOAN"), vm.envAddress("MB_COLL"), vm.envAddress("MB_ORACLE"),
                         vm.envAddress("MB_IRM"), vm.envUint("MB_LLTV"));
        assertEq(keccak256(abi.encode(p)), vm.envBytes32("MB_ID"));         // the API's market is these params
        lv = new LiquidityVault(institution, allocator);
        vm.startPrank(institution);
        lv.setVenue(MORPHO, true);
        lv.setDefiCap(p.loanToken, 50_000e6);
        lv.setLimits(1e18, 365 days);
        lv.setCollateral(p.collateralToken, p.oracle, true);
        vm.stopPrank();
        deal(p.loanToken, address(lv), 10_000e6);
    }

    function test_fork_the_vault_supplies_to_morpho_in_its_own_name_and_takes_it_back() public {
        vm.prank(allocator);
        lv.supplyMorpho(MORPHO, p, 10_000e6);
        (uint256 shares,,) = IMorphoPosition(MORPHO).position(keccak256(abi.encode(p)), address(lv));
        assertGt(shares, 0);
        assertEq(IERC20(p.loanToken).balanceOf(address(lv)), 0);
        vm.warp(block.timestamp + 1 days);
        vm.prank(allocator);
        lv.withdrawMorpho(MORPHO, p, 0, shares);
        uint256 back = IERC20(p.loanToken).balanceOf(address(lv));
        assertGe(back + 1, 10_000e6);                                        // with a day's interest
        emit log_named_uint("FORKMORPHO back after one day (6dp)", back);
        assertEq(lv.inDefi(p.loanToken), 0);
    }
}
