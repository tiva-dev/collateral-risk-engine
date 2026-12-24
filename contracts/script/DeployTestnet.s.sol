// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarket} from "../src/LombardMarket.sol";
import {PushOracle} from "../src/PushOracle.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {TestUSD} from "../src/testnet/TestUSD.sol";

/// Deploys Lombard Markets on a test network: the market (owner = deployer), a test dollar,
/// one pushed price per listed asset, and an all-markets automatic offer funded by the deployer
/// acting as a test lender. Assets come from ASSETS ("SYM:0xaddr,SYM:0xaddr"); first prices from
/// PRICES_E6 ("SYM:dollars x 1e6,...") for 18-decimal tokens.
contract DeployTestnet is Script {
    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address deployer = vm.addr(pk);
        address risk = vm.envAddress("RISK_SIGNER");
        address keeper = vm.envAddress("KEEPER");
        string[] memory assets = vm.split(vm.envString("ASSETS"), ",");
        string[] memory prices = vm.split(vm.envString("PRICES_E6"), ",");

        vm.startBroadcast(pk);
        LombardMarket mkt = new LombardMarket(deployer, risk, keeper);
        TestUSD usd = new TestUSD(deployer);
        console2.log("MARKETSDEPLOY market", address(mkt));
        console2.log("MARKETSDEPLOY tUSD", address(usd));
        for (uint256 i; i < assets.length; ++i) {
            string[] memory a = vm.split(assets[i], ":");
            string[] memory p = vm.split(prices[i], ":");
            require(keccak256(bytes(a[0])) == keccak256(bytes(p[0])), "ASSETS and PRICES_E6 out of order");
            PushOracle o = new PushOracle(deployer, vm.envAddress("PRICE_UPDATER"), a[0]);
            o.set(vm.parseUint(p[1]) * 1e18);          // $ x 1e6 tUSD units per 1e18 token units, x 1e36
            mkt.listAsset(vm.parseAddress(a[1]), address(usd), IPriceOracle(address(o)), 4 days, 500, true);
            console2.log(string.concat("MARKETSDEPLOY oracle ", a[0]), address(o));
        }
        usd.mint(deployer, 1_000_000e6);
        usd.approve(address(mkt), type(uint256).max);
        uint64 offerId = mkt.postOffer(IERC20(address(usd)), true, new address[](0), 0, 1200, 90 days, 1 days, true,
                                       500_000e6);
        console2.log("MARKETSDEPLOY offer", uint256(offerId));
        vm.stopBroadcast();
    }
}
