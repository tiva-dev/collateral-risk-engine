// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {LiquidityVaultFactory} from "../src/liquidity/LiquidityVaultFactory.sol";

/// Test networks: the liquidity vault factory, with the keeper as Lombard's default allocator.
contract DeployLiquidityFactoryTestnet is Script {
    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        vm.startBroadcast(pk);
        LiquidityVaultFactory f = new LiquidityVaultFactory(vm.envAddress("KEEPER"));
        vm.stopBroadcast();
        console2.log("MARKETSDEPLOY liquidity vault factory", address(f));
    }
}
