// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {LiquidityVault} from "../src/liquidity/LiquidityVault.sol";
import {TestUSD} from "../src/testnet/TestUSD.sol";

/// Test networks: an institution's liquidity vault (the deployer as test institution, the keeper as
/// Lombard's allocator), pre-funded with test dollars, lending through its own automatic offer on
/// the vault market (MARKET). No DeFi venues on the test network.
contract DeployLiquidityTestnet is Script {
    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address deployer = vm.addr(pk);
        address market = vm.envAddress("MARKET");
        TestUSD usd = TestUSD(vm.envAddress("TUSD"));
        uint256 funding = vm.envUint("FUNDING");
        uint256 offered = vm.envUint("OFFERED");

        vm.startBroadcast(pk);
        LiquidityVault lv = new LiquidityVault(deployer, vm.envAddress("KEEPER"));
        lv.setVenue(market, true);
        usd.mint(address(lv), funding);
        uint64 id = lv.postLombardOffer(market, address(usd), true, new address[](0), 0, 1100, 90 days, 1 days, offered);
        vm.stopBroadcast();
        console2.log("MARKETSDEPLOY liquidity vault", address(lv));
        console2.log("MARKETSDEPLOY liquidity vault offer", uint256(id));
    }
}
