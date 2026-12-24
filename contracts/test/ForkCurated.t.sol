// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {MarketParams, IMorphoBlue} from "../src/liquidity/DeFi.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

interface IMetaMorphoFactory {
    function createMetaMorpho(address initialOwner, uint256 initialTimelock, address asset, string memory name, string memory symbol,
                              bytes32 salt) external returns (address);
}

interface IMetaMorpho {
    function setCurator(address newCurator) external;
    function submitCap(MarketParams memory marketParams, uint256 newSupplyCap) external;
    function acceptCap(MarketParams memory marketParams) external;
    function setSupplyQueue(bytes32[] calldata newSupplyQueue) external;
    function deposit(uint256 assets, address receiver) external returns (uint256 shares);
    function redeem(uint256 shares, address receiver, address owner) external returns (uint256 assets);
    function totalAssets() external view returns (uint256);
    function timelock() external view returns (uint256);
}

/// A Lombard-curated Morpho vault on a fork of Ethereum (FORK_CURATED=true; the market from Morpho's
/// API, MB_*): Lombard creates the vault, is its curator, caps one market whose collateral Lombard
/// assesses, and a lender's deposit flows into that market; then the lender redeems.
contract ForkCuratedTest is Test {
    address constant FACTORY = 0x1897A8997241C1cD4bD0698647e4EB7213535c24;   // MetaMorphoV1_1Factory on Ethereum
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
        if (!vm.envOr("FORK_CURATED", false)) vm.skip(true);
    }

    function test_fork_lombard_curated_morpho_vault() public {
        MarketParams memory p = MarketParams(vm.envAddress("MB_LOAN"), vm.envAddress("MB_COLL"), vm.envAddress("MB_ORACLE"),
                                             vm.envAddress("MB_IRM"), vm.envUint("MB_LLTV"));
        address lombard = address(0x10BA);
        IMetaMorpho mm = IMetaMorpho(IMetaMorphoFactory(FACTORY).createMetaMorpho(lombard, 1 days, p.loanToken,
            "Lombard USDC", "lbUSDC", keccak256("lombard-curated-test")));
        vm.startPrank(lombard);
        mm.setCurator(lombard);
        mm.submitCap(p, 5_000_000e6);                          // Lombard's cap for this market
        vm.warp(block.timestamp + mm.timelock() + 1);
        mm.acceptCap(p);
        bytes32[] memory q = new bytes32[](1);
        q[0] = keccak256(abi.encode(p));
        mm.setSupplyQueue(q);
        vm.stopPrank();

        address lender = address(0x1E);
        deal(p.loanToken, lender, 100_000e6);
        vm.startPrank(lender);
        IERC20(p.loanToken).approve(address(mm), 100_000e6);
        uint256 shares = mm.deposit(100_000e6, lender);
        vm.stopPrank();
        (uint256 supplied,,) = IMorphoBlue(MORPHO).position(q[0], address(mm));
        assertGt(supplied, 0);                                  // the deposit went into the market Lombard allowed
        assertApproxEqAbs(mm.totalAssets(), 100_000e6, 2);
        emit log_named_uint("FORKCURATED lender deposit in the Lombard-curated vault (6dp)", mm.totalAssets());
        vm.warp(block.timestamp + 7 days);
        vm.prank(lender);
        uint256 back = mm.redeem(shares, lender, lender);
        assertGe(back, 100_000e6 - 2);
        emit log_named_uint("FORKCURATED redeemed after a week (6dp)", back);
    }
}
