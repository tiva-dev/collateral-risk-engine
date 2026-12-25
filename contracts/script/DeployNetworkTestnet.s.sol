// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {console2} from "forge-std/Script.sol";
import {Stored} from "./Stored.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {PushOracle} from "../src/PushOracle.sol";
import {TestUSD} from "../src/testnet/TestUSD.sol";
import {TestToken} from "../src/testnet/TestToken.sol";
import {QuoteAdapter} from "../src/adapters/QuoteAdapter.sol";
import {LiquidityVaultFactory} from "../src/liquidity/LiquidityVaultFactory.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {CctpAdapter, ITokenMessengerV2} from "../src/bridges/CctpAdapter.sol";

/// Lombard Markets on one more EVM test network in a single run (15 Dec 2026): test dollars, a test
/// token and a pushed price for each asset (ASSETS "SYM:decimals:price_e6,..."), the vault factory
/// through the standard CREATE2 deployer (so every vault has the same address as on the other
/// networks), the vault market, an all-assets automatic offer from the deployer as test lender, and
/// the deployer's demo vault holding a little of each asset (DEMO "SYM:amount_in_base_units,..."),
/// the market-maker quote adapter for sales (the keeper as test market maker) and the liquidity
/// vault factory (the keeper as Lombard's default allocator).
///
/// v2 (16 Dec 2026): the vault implementation and the factory both through the CREATE2 deployer, and
/// vaults by CREATE3, so an owner's vault address depends only on the factory and the owner. Optional
/// environment: NATIVE_SYMBOL and NATIVE_PRICE_E6 (the chain's native coin counts as collateral through
/// its wrapped token: WRAPPED_NATIVE if the chain has a canonical one, else a test one is deployed),
/// DEMO_NATIVE (wei of native coin the demo vault receives), CCTP_MESSENGER and CCTP_USDC (the CCTP
/// bridge adapter for cross-network sends).
contract DeployNetworkTestnet is Stored {
    address updater;                                   // pushes prices; never the keeper (LombardMarketV2 refuses it)

    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address deployer = vm.addr(pk);
        address keeper = vm.envAddress("KEEPER");
        updater = vm.envAddress("PRICE_UPDATER");
        require(updater != keeper, "the key that sets prices must not be the key that sells");
        string[] memory assets = vm.split(vm.envString("ASSETS"), ",");
        string[] memory demo = vm.split(vm.envString("DEMO"), ",");

        vm.startBroadcast(pk);
        if (vm.envOr("FINISH", false)) {               // a run that ran out of gas after the market and its adapters
            _tail(VaultFactory(at(FACTORY_SALT, factoryCode(deployer))), deployer, keeper);
            vm.stopBroadcast();
            return;
        }
        (TestUSD usd, VaultFactory factory, LombardMarketV2 mkt) = _core(deployer, keeper);
        console2.log("MARKETSDEPLOY vault_impl", factory.implementation());
        console2.log("MARKETSDEPLOY price_updater", updater);
        // before the first vault exists the factory's lists take effect at once
        string[] memory venues = vm.split(vm.envOr("DEFI_VENUES", string("")), ",");
        for (uint256 i; i < venues.length; ++i) {
            if (bytes(venues[i]).length != 0) factory.setDefiVenue(vm.parseAddress(venues[i]), true);
        }
        console2.log("MARKETSDEPLOY tusd", address(usd));
        console2.log("MARKETSDEPLOY factory", address(factory));
        console2.log("MARKETSDEPLOY market", address(mkt));
        address vault = factory.vaultOf(deployer);
        for (uint256 i; i < assets.length; ++i) {
            string[] memory a = vm.split(assets[i], ":");
            uint8 dec = uint8(vm.parseUint(a[1]));
            TestToken t = new TestToken(deployer, string.concat("Lombard Test ", a[0]), a[0], dec);
            PushOracle o = new PushOracle(deployer, updater, a[0]);
            o.set(vm.parseUint(a[2]) * 10 ** (36 - uint256(dec)));   // tUSD units per token unit, x1e36
            mkt.listAsset(address(t), address(usd), IPriceOracle(address(o)), 4 days, 500, true);
            _ceiling(mkt, address(t), address(usd), a[0]);
            t.mint(deployer, 1_000 * 10 ** uint256(dec));
            for (uint256 j; j < demo.length; ++j) {
                string[] memory dm = vm.split(demo[j], ":");
                if (keccak256(bytes(dm[0])) == keccak256(bytes(a[0]))) t.transfer(vault, vm.parseUint(dm[1]));
            }
            console2.log(string.concat("MARKETSDEPLOY asset ", a[0], " ", a[1]), address(t));
            console2.log(string.concat("MARKETSDEPLOY oracle ", a[0]), address(o));
        }
        _native(factory, mkt, usd, deployer, keeper, vault);
        usd.mint(deployer, 1_000_000e6);
        usd.approve(address(mkt), type(uint256).max);
        uint64 offerId = mkt.postOffer(IERC20(address(usd)), true, new address[](0), 0, 1200, 90 days, 1 days, true, 500_000e6);
        console2.log("MARKETSDEPLOY offer", uint256(offerId));
        QuoteAdapter quotes = new QuoteAdapter(deployer);
        quotes.setCaller(address(mkt), true);
        mkt.setAdapter(address(quotes), true);
        quotes.setMaker(keeper, true);
        usd.mint(keeper, 200_000e6);
        console2.log("MARKETSDEPLOY quote_adapter", address(quotes));
        _tail(factory, deployer, keeper);
        vm.stopBroadcast();
    }

    function _tail(VaultFactory factory, address deployer, address keeper) internal {
        LiquidityVaultFactory lf = new LiquidityVaultFactory(keeper);
        console2.log("MARKETSDEPLOY liquidity_factory", address(lf));
        address cctpUsdc = vm.envOr("CCTP_USDC", address(0));
        if (cctpUsdc != address(0)) {
            CctpAdapter cctp = new CctpAdapter(deployer, ITokenMessengerV2(vm.envAddress("CCTP_MESSENGER")), cctpUsdc);
            string[] memory to = vm.split(vm.envOr("CCTP_DOMAINS", string("")), ",");
            for (uint256 i; i < to.length; ++i) {
                if (bytes(to[i]).length != 0) cctp.setDestination(uint32(vm.parseUint(to[i])), true);
            }
            factory.setBridgeAdapter(address(cctp), true);
            console2.log("MARKETSDEPLOY cctp_adapter", address(cctp));
        }
        factory.create(deployer);
        console2.log("MARKETSDEPLOY vault", factory.vaultOf(deployer));
    }

    /// The test dollars, factory and market. RESUME_TUSD (the test dollars of a run that stopped right after
    /// these) picks that run up: its factory and market are read back from the chain.
    function _core(address deployer, address keeper) internal returns (TestUSD usd, VaultFactory factory, LombardMarketV2 mkt) {
        address resume = vm.envOr("RESUME_TUSD", address(0));
        if (resume != address(0)) {
            factory = VaultFactory(at(FACTORY_SALT, factoryCode(deployer)));
            return (TestUSD(resume), factory, LombardMarketV2(factory.market()));
        }
        usd = new TestUSD(deployer);
        address impl = deploy2(IMPL_SALT, stored("LombardVault"));
        factory = VaultFactory(deploy2(FACTORY_SALT, factoryCode(deployer)));
        if (factory.implementation() != impl) factory.proposeImplementation(impl);     // a run that stopped here goes on
        mkt = LombardMarketV2(deploy(abi.encodePacked(stored("LombardMarketV2"),
            abi.encode(deployer, vm.envAddress("RISK_SIGNER"), keeper, factory))));
        factory.setMarket(address(mkt));
    }

    /// Bitcoin and ether may be lent against up to 85%; everything else stays at the market's own 75%.
    function _ceiling(LombardMarketV2 mkt, address asset, address usd, string memory sym) internal {
        bytes32 h = keccak256(bytes(sym));
        if (h == keccak256("BTC") || h == keccak256("ETH")) mkt.setMaxLtv(asset, usd, 8500);
    }

    /// The native coin as collateral: its wrapped token (the chain's own, or a test one), listed at the
    /// coin's price, and a little of the coin itself in the demo vault (it counts without being wrapped).
    function _native(VaultFactory factory, LombardMarketV2 mkt, TestUSD usd, address deployer, address keeper,
                     address vault) internal {
        string memory sym = vm.envOr("NATIVE_SYMBOL", string(""));
        if (bytes(sym).length == 0) return;
        address w = vm.envOr("WRAPPED_NATIVE", address(0));
        if (w == address(0)) {
            bytes32 salt = keccak256(abi.encode("lombard-wrapped-native", sym));
            (string memory name, string memory tick) = (string.concat("Wrapped ", sym), string.concat("W", sym));
            w = vm.computeCreate2Address(salt, keccak256(abi.encodePacked(type(WrappedNative).creationCode, abi.encode(name, tick))),
                                         CREATE2_FACTORY);
            if (w.code.length == 0) w = address(new WrappedNative{salt: salt}(name, tick));   // an earlier deploy's is reused
        }
        factory.setWrappedNative(w);
        PushOracle o = new PushOracle(deployer, updater, string.concat("W", sym));
        o.set(vm.envUint("NATIVE_PRICE_E6") * 1e18);         // tUSD (6 decimals) per wei, x1e36
        mkt.listAsset(w, address(usd), IPriceOracle(address(o)), 4 days, 500, true);
        _ceiling(mkt, w, address(usd), sym);
        console2.log(string.concat("MARKETSDEPLOY asset W", sym, " 18"), w);
        console2.log(string.concat("MARKETSDEPLOY oracle W", sym), address(o));
        uint256 demoNative = vm.envOr("DEMO_NATIVE", uint256(0));
        if (demoNative > 0) {
            (bool ok,) = vault.call{value: demoNative}("");
            require(ok, "demo native");
        }
    }
}
