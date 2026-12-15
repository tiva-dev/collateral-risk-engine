// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {PushOracle} from "../src/PushOracle.sol";
import {TestUSD} from "../src/testnet/TestUSD.sol";
import {TestToken} from "../src/testnet/TestToken.sol";
import {QuoteAdapter} from "../src/adapters/QuoteAdapter.sol";
import {LiquidityVaultFactory} from "../src/liquidity/LiquidityVaultFactory.sol";

/// Lombard Markets on one more EVM test network in a single run (15 Dec 2026): test dollars, a test
/// token and a pushed price for each asset (ASSETS "SYM:decimals:price_e6,..."), the vault factory
/// through the standard CREATE2 deployer (so every vault has the same address as on the other
/// networks), the vault market, an all-assets automatic offer from the deployer as test lender, and
/// the deployer's demo vault holding a little of each asset (DEMO "SYM:amount_in_base_units,..."),
/// the market-maker quote adapter for sales (the keeper as test market maker) and the liquidity
/// vault factory (the keeper as Lombard's default allocator).
contract DeployNetworkTestnet is Script {
    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address deployer = vm.addr(pk);
        address keeper = vm.envAddress("KEEPER");
        string[] memory assets = vm.split(vm.envString("ASSETS"), ",");
        string[] memory demo = vm.split(vm.envString("DEMO"), ",");

        vm.startBroadcast(pk);
        TestUSD usd = new TestUSD(deployer);
        VaultFactory factory = new VaultFactory{salt: keccak256("lombard-vault-factory-v1")}(deployer);
        LombardMarketV2 mkt = new LombardMarketV2(deployer, vm.envAddress("RISK_SIGNER"), keeper, factory);
        factory.setMarket(address(mkt));
        console2.log("MARKETSDEPLOY tusd", address(usd));
        console2.log("MARKETSDEPLOY factory", address(factory));
        console2.log("MARKETSDEPLOY market", address(mkt));
        address vault = factory.vaultOf(deployer);
        for (uint256 i; i < assets.length; ++i) {
            string[] memory a = vm.split(assets[i], ":");
            uint8 dec = uint8(vm.parseUint(a[1]));
            TestToken t = new TestToken(deployer, string.concat("Lombard Test ", a[0]), a[0], dec);
            PushOracle o = new PushOracle(deployer, keeper, a[0]);
            o.set(vm.parseUint(a[2]) * 10 ** (36 - uint256(dec)));   // tUSD units per token unit, x1e36
            mkt.listAsset(address(t), address(usd), IPriceOracle(address(o)), 4 days, 500, true);
            t.mint(deployer, 1_000 * 10 ** uint256(dec));
            for (uint256 j; j < demo.length; ++j) {
                string[] memory dm = vm.split(demo[j], ":");
                if (keccak256(bytes(dm[0])) == keccak256(bytes(a[0]))) t.transfer(vault, vm.parseUint(dm[1]));
            }
            console2.log(string.concat("MARKETSDEPLOY asset ", a[0], " ", a[1]), address(t));
            console2.log(string.concat("MARKETSDEPLOY oracle ", a[0]), address(o));
        }
        usd.mint(deployer, 1_000_000e6);
        usd.approve(address(mkt), type(uint256).max);
        uint64 offerId = mkt.postOffer(IERC20(address(usd)), true, new address[](0), 0, 1200, 90 days, 1 days, true, 500_000e6);
        console2.log("MARKETSDEPLOY offer", uint256(offerId));
        factory.create(deployer);
        console2.log("MARKETSDEPLOY vault", vault);
        QuoteAdapter quotes = new QuoteAdapter(deployer);
        quotes.setCaller(address(mkt), true);
        mkt.setAdapter(address(quotes), true);
        quotes.setMaker(keeper, true);
        usd.mint(keeper, 200_000e6);
        console2.log("MARKETSDEPLOY quote_adapter", address(quotes));
        LiquidityVaultFactory lf = new LiquidityVaultFactory(keeper);
        console2.log("MARKETSDEPLOY liquidity_factory", address(lf));
        vm.stopBroadcast();
    }
}
