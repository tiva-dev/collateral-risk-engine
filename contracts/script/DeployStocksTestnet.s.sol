// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {StockMarkets, IMorphoCreate} from "../src/stocks/StockMarkets.sol";
import {FixedRateIrm} from "../src/testnet/FixedRateIrm.sol";
import {TestToken} from "../src/testnet/TestToken.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";

interface IMorphoAdmin {
    function enableIrm(address irm) external;
    function enableLltv(uint256 lltv) external;
    function isIrmEnabled(address irm) external view returns (bool);
    function isLltvEnabled(uint256 lltv) external view returns (bool);
    function supply(MarketParams memory p, uint256 assets, uint256 shares, address onBehalf, bytes memory data)
        external returns (uint256, uint256);
}

interface ILatest {
    function latest() external view returns (uint256, uint256);
}

interface IMintable {
    function mint(address to, uint256 amount) external;
}

/// @title Every tokenized stock on Morpho, on a test network (founder, 23 Dec 2026)
/// @notice Needs a Morpho Blue instance (MORPHO; on test networks Lombard deploys its own from
/// morpho-org/morpho-blue, the deployer as its owner). Enables a fixed-rate IRM and the 62.5% and 77%
/// LLTVs, deploys StockMarkets, and opens a market for each stock in STOCKS ("SYM:token:oracle",
/// priced from the network's existing oracle) and for issuer-style test tokens in XSTOCKS
/// ("TOKEN:SYM:price_e6": NVDAx, METAon...), lent in test dollars (TUSD). Lenders' money: the deployer
/// supplies LIQUIDITY (tUSD units) to each market. Then the deployer's vault borrows against the first
/// stock: supplies COLLATERAL units and borrows BORROW tUSD units, to show the whole path.
contract DeployStocksTestnet is Script {
    uint256 constant LLTV = 0.625e18;

    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address deployer = vm.addr(pk);
        address keeper = vm.envAddress("PRICE_UPDATER");      // pushes the prices; not the loan market's keeper
        IMorphoAdmin morpho = IMorphoAdmin(vm.envAddress("MORPHO"));
        address tusd = vm.envAddress("TUSD");
        VaultFactory factory = VaultFactory(vm.envAddress("FACTORY"));
        uint256 liquidity = vm.envUint("LIQUIDITY");
        string[] memory stocks = vm.split(vm.envString("STOCKS"), ",");
        string[] memory xs = vm.split(vm.envOr("XSTOCKS", string("")), ",");

        vm.startBroadcast(pk);
        FixedRateIrm irm = new FixedRateIrm(0.08e18);
        if (!morpho.isIrmEnabled(address(irm))) morpho.enableIrm(address(irm));
        if (!morpho.isLltvEnabled(LLTV)) morpho.enableLltv(LLTV);
        if (!morpho.isLltvEnabled(0.77e18)) morpho.enableLltv(0.77e18);
        StockMarkets sm = new StockMarkets(deployer, IMorphoCreate(address(morpho)), keeper, true);
        if (!factory.defiVenue(address(morpho))) factory.setDefiVenue(address(morpho), true);      // two days, once vaults exist
        console2.log("MARKETSDEPLOY morpho", address(morpho));
        console2.log("MARKETSDEPLOY morpho_irm", address(irm));
        console2.log("MARKETSDEPLOY stock_markets", address(sm));
        IMintable(tusd).mint(deployer, liquidity * (stocks.length + xs.length) + 1);
        IERC20(tusd).approve(address(morpho), type(uint256).max);

        MarketParams memory first;
        for (uint256 i; i < stocks.length; ++i) {
            string[] memory a = vm.split(stocks[i], ":");
            (uint256 px,) = ILatest(vm.parseAddress(a[2])).latest();
            MarketParams memory p = _open(sm, morpho, vm.parseAddress(a[1]), tusd, a[0], px, address(irm), liquidity);
            if (i == 0) first = p;
        }
        for (uint256 i; i < xs.length; ++i) {
            if (bytes(xs[i]).length == 0) continue;
            string[] memory a = vm.split(xs[i], ":");                 // TOKEN:SYM:price_e6
            TestToken t = new TestToken(deployer, string.concat("Lombard Test ", a[0]), a[0], 18);
            t.mint(deployer, 1_000e18);
            console2.log(string.concat("MARKETSDEPLOY xstock ", a[0], " ", a[1]), address(t));
            _open(sm, morpho, address(t), tusd, a[1], vm.parseUint(a[2]) * 1e18, address(irm), liquidity);
        }

        // the borrower's side, through the vault: the deployer's vault holds the first stock (demo)
        address vault = factory.vaultOf(deployer);
        uint256 coll = vm.envUint("COLLATERAL");
        if (coll > 0 && IERC20(first.collateralToken).balanceOf(vault) >= coll) {
            LombardVault(payable(vault)).morphoSupplyCollateral(address(morpho), first, coll);
            LombardVault(payable(vault)).morphoBorrow(address(morpho), first, vm.envUint("BORROW"), deployer);
            console2.log("MARKETSDEPLOY vault_borrowed", vm.envUint("BORROW"));
        }
        vm.stopBroadcast();
    }

    function _open(StockMarkets sm, IMorphoAdmin morpho, address token, address tusd, string memory sym, uint256 px,
                   address irm, uint256 liquidity) internal returns (MarketParams memory p) {
        (, address feed) = sm.open(token, tusd, sym, px, irm, LLTV);
        p = MarketParams(tusd, token, feed, irm, LLTV);
        if (liquidity > 0) morpho.supply(p, liquidity, 0, vm.addr(vm.envUint("PRIVATE_KEY")), "");
        console2.log(string.concat("MARKETSDEPLOY stock_market ", sym), token, feed);
    }
}
