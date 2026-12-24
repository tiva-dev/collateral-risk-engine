// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {TestToken} from "../src/testnet/TestToken.sol";
import {PushOracle} from "../src/PushOracle.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";

/// Lists a new collateral on the vault market of a test network: a test token standing in for the
/// real one (same decimals), a price oracle the keeper pushes to, and a little sent to a vault.
/// Env: MARKET, TUSD, KEEPER, NAME, SYMBOL, DECIMALS, PRICE_SYMBOL, SEND_TO, SEND_AMOUNT.
contract DeployAssetTestnet is Script {
    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address deployer = vm.addr(pk);
        LombardMarketV2 mkt = LombardMarketV2(vm.envAddress("MARKET"));
        vm.startBroadcast(pk);
        TestToken t = new TestToken(deployer, vm.envString("NAME"), vm.envString("SYMBOL"), uint8(vm.envUint("DECIMALS")));
        PushOracle o = new PushOracle(deployer, vm.envAddress("PRICE_UPDATER"), vm.envString("PRICE_SYMBOL"));
        mkt.listAsset(address(t), vm.envAddress("TUSD"), IPriceOracle(address(o)), 4 days, 100, true);  // 1% sale slippage
        t.mint(vm.envAddress("SEND_TO"), vm.envUint("SEND_AMOUNT"));
        vm.stopBroadcast();
        console2.log("MARKETSDEPLOY asset token", address(t));
        console2.log("MARKETSDEPLOY asset oracle", address(o));
    }
}
