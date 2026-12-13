// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {QuoteAdapter} from "../src/adapters/QuoteAdapter.sol";
import {TestUSD} from "../src/testnet/TestUSD.sol";

interface IAdapterOwner {
    function setAdapter(address adapter, bool allowed) external;
}

/// Test networks: the market-maker quote adapter for both markets (MARKETS "a,b"), with the keeper
/// as the test market maker, paid in test dollars (TEST_MAKER_TUSD). Test networks have no pools
/// for the test stocks, so the pool adapter is proven on a fork of Base instead.
contract DeployAdaptersTestnet is Script {
    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address deployer = vm.addr(pk);
        address maker = vm.envAddress("KEEPER");
        string[] memory markets = vm.split(vm.envString("MARKETS"), ",");

        vm.startBroadcast(pk);
        QuoteAdapter quotes = new QuoteAdapter(deployer);
        console2.log("MARKETSDEPLOY quote adapter", address(quotes));
        for (uint256 i; i < markets.length; ++i) {
            address m = vm.parseAddress(markets[i]);
            quotes.setCaller(m, true);
            IAdapterOwner(m).setAdapter(address(quotes), true);
        }
        quotes.setMaker(maker, true);
        TestUSD(vm.envAddress("TUSD")).mint(maker, vm.envUint("TEST_MAKER_TUSD"));
        console2.log("MARKETSDEPLOY test market maker", maker);
        vm.stopBroadcast();
    }
}
