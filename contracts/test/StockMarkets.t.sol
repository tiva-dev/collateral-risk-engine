// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {StockMarkets, IMorphoCreate} from "../src/stocks/StockMarkets.sol";
import {StockPriceFeed} from "../src/stocks/StockPriceFeed.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {MockToken} from "./Mocks.sol";

interface IPrice { function price() external view returns (uint256); }

/// Morpho Blue's rules that matter here: governance lists, one market per parameters, and a borrow
/// allowed while debt <= collateral x oracle price x LLTV.
contract MiniMorpho is IMorphoCreate {
    mapping(address => bool) public isIrmEnabled;
    mapping(uint256 => bool) public isLltvEnabled;
    mapping(bytes32 => uint128) public created;
    mapping(bytes32 => mapping(address => uint256)) public coll;
    mapping(bytes32 => mapping(address => uint256)) public debt;
    mapping(bytes32 => uint256) public liquidity;

    constructor(address irm) {
        isIrmEnabled[irm] = true;
        isLltvEnabled[0.625e18] = true;
        isLltvEnabled[0.77e18] = true;
    }

    function _id(MarketParams memory p) internal pure returns (bytes32) { return keccak256(abi.encode(p)); }

    function createMarket(MarketParams memory p) external {
        bytes32 id = _id(p);
        require(created[id] == 0, "market already created");
        require(isIrmEnabled[p.irm] && isLltvEnabled[p.lltv], "not enabled");
        created[id] = uint128(block.timestamp);
    }

    function market(bytes32 id) external view returns (uint128, uint128, uint128, uint128, uint128, uint128) {
        return (0, 0, 0, 0, created[id], 0);
    }

    function supply(MarketParams memory p, uint256 assets, uint256, address, bytes memory) external returns (uint256, uint256) {
        IERC20(p.loanToken).transferFrom(msg.sender, address(this), assets);
        liquidity[_id(p)] += assets;
        return (assets, assets);
    }

    function supplyCollateral(MarketParams memory p, uint256 assets, address onBehalf, bytes memory) external {
        require(created[_id(p)] != 0, "market not created");
        IERC20(p.collateralToken).transferFrom(msg.sender, address(this), assets);
        coll[_id(p)][onBehalf] += assets;
    }

    function borrow(MarketParams memory p, uint256 assets, uint256, address onBehalf, address receiver)
        external returns (uint256, uint256)
    {
        bytes32 id = _id(p);
        require(msg.sender == onBehalf, "unauthorized");
        debt[id][onBehalf] += assets;
        uint256 maxBorrow = coll[id][onBehalf] * IPrice(p.oracle).price() / 1e36 * p.lltv / 1e18;
        require(debt[id][onBehalf] <= maxBorrow, "insufficient collateral");
        liquidity[id] -= assets;
        IERC20(p.loanToken).transfer(receiver, assets);
        return (assets, assets);
    }
}

/// Every tokenized stock can be borrowed against on Morpho (founder, 23 Dec 2026): Lombard opens the
/// market with its own price feed; the borrower's vault supplies the stock and borrows there.
contract StockMarketsTest is Test {
    address owner = address(0xA11CE);
    address keeper = address(0x4EE9);
    address borrower = address(0xB0B);
    address lender = address(0x1E4D);
    address irm = address(0x1235);

    MiniMorpho morpho;
    StockMarkets sm;
    MockToken usdc;
    MockToken metax;          // an 18-decimal tokenized stock (METAx)
    VaultFactory factory;
    address vault;

    // $700 a share: USDC units (6 dp) per METAx unit (18 dp), x1e36
    uint256 constant META_700 = 700e6 * 1e36 / 1e18;

    function setUp() public {
        morpho = new MiniMorpho(irm);
        sm = new StockMarkets(owner, morpho, keeper, true);
        vm.prank(owner);
        sm.setMaxStep(2500);
        usdc = new MockToken("USDC", 6);
        metax = new MockToken("METAx", 18);
        factory = new VaultFactory(owner);
        address impl = address(new LombardVault());
        LombardMarketV2 mkt = new LombardMarketV2(owner, address(0x5157), keeper, factory);
        vm.startPrank(owner);
        factory.proposeImplementation(impl);
        factory.setMarket(address(mkt));
        factory.setDefiVenue(address(morpho), true);
        vm.stopPrank();
        vm.prank(borrower);
        vault = factory.create(borrower);
    }

    function _now() internal view returns (uint256[] memory ats) {
        ats = new uint256[](1);
        ats[0] = vm.getBlockTimestamp();
    }

    function _open() internal returns (bytes32 id, address feed) {
        vm.prank(owner);
        (id, feed) = sm.open(address(metax), address(usdc), "META", META_700, irm, 0.625e18);
    }

    function _params(address feed) internal view returns (MarketParams memory) {
        return MarketParams(address(usdc), address(metax), feed, irm, 0.625e18);
    }

    function test_lombard_opens_a_morpho_market_for_any_tokenized_stock() public {
        (bytes32 id, address feed) = _open();
        assertEq(feed, sm.feedAddress(address(metax), address(usdc)));
        assertEq(id, keccak256(abi.encode(_params(feed))));
        assertTrue(morpho.created(id) != 0);
        assertEq(StockPriceFeed(feed).price(), META_700);
        assertEq(StockPriceFeed(feed).symbol(), "META");
        vm.prank(owner);
        vm.expectRevert(StockMarkets.Exists.selector);
        sm.open(address(metax), address(usdc), "META", META_700, irm, 0.625e18);
    }

    function test_only_governance_enabled_models_and_ltvs_and_only_lombard() public {
        vm.prank(owner);
        vm.expectRevert(StockMarkets.NotEnabled.selector);
        sm.open(address(metax), address(usdc), "META", META_700, irm, 0.9e18);
        vm.prank(keeper);
        vm.expectRevert();
        sm.open(address(metax), address(usdc), "META", META_700, irm, 0.625e18);
    }

    function test_the_vault_borrows_from_morpho_against_the_stock() public {
        (, address feed) = _open();
        usdc.mint(lender, 100_000e6);
        vm.startPrank(lender);
        usdc.approve(address(morpho), type(uint256).max);
        morpho.supply(_params(feed), 100_000e6, 0, lender, "");
        vm.stopPrank();
        metax.mint(vault, 10e18);                               // 10 META at $700: $7,000
        vm.startPrank(borrower);
        LombardVault(payable(vault)).morphoSupplyCollateral(address(morpho), _params(feed), 10e18);
        LombardVault(payable(vault)).morphoBorrow(address(morpho), _params(feed), 4_000e6, borrower);
        vm.expectRevert(bytes("insufficient collateral"));      // 62.5% of $7,000 = $4,375
        LombardVault(payable(vault)).morphoBorrow(address(morpho), _params(feed), 500e6, borrower);
        vm.stopPrank();
        assertEq(usdc.balanceOf(borrower), 4_000e6);
    }

    function test_keeper_prices_move_within_the_step_and_the_owner_can_reset() public {
        (, address feed) = _open();
        address[] memory f = new address[](1);
        uint256[] memory p = new uint256[](1);
        (f[0], p[0]) = (feed, META_700 * 110 / 100);
        vm.prank(keeper);
        sm.push(f, p, _now());
        assertEq(StockPriceFeed(feed).price(), META_700 * 110 / 100);
        p[0] = META_700 * 85 / 100;                              // within 25% of where the window began
        vm.prank(keeper);
        sm.push(f, p, _now());
        p[0] = META_700 * 70 / 100;                              // small from the last push, 36% from the highest
        vm.prank(keeper);
        sm.push(f, p, _now());
        assertEq(StockPriceFeed(feed).price(), META_700 * 85 / 100);                // left out
        vm.warp(block.timestamp + 20 minutes);                   // the high has aged out
        vm.prank(keeper);
        sm.push(f, p, _now());
        p[0] = META_700 / 10;                                    // a 90% drop in one push: left out
        vm.prank(keeper);
        sm.push(f, p, _now());
        assertEq(StockPriceFeed(feed).price(), META_700 * 70 / 100);
        vm.prank(owner);                                         // a 10-for-1 split: the owner resets it
        sm.push(f, p, _now());
        assertEq(StockPriceFeed(feed).price(), META_700 / 10);
        vm.prank(owner);
        vm.expectRevert(StockMarkets.BadStep.selector);
        sm.setMaxStep(10_000);
        vm.expectRevert(StockPriceFeed.NotMarkets.selector);
        StockPriceFeed(feed).set(1, 1);
        vm.prank(borrower);
        vm.expectRevert(StockMarkets.NotKeeper.selector);
        sm.push(f, p, _now());
    }

    function test_an_older_quote_never_replaces_a_newer_one() public {
        (, address feed) = _open();
        (address[] memory f, uint256[] memory p, uint256[] memory at) = (new address[](1), new uint256[](1), new uint256[](1));
        vm.warp(vm.getBlockTimestamp() + 1 hours);
        (f[0], p[0], at[0]) = (feed, META_700 * 102 / 100, vm.getBlockTimestamp());
        vm.startPrank(keeper);
        sm.push(f, p, at);
        (p[0], at[0]) = (META_700, vm.getBlockTimestamp() - 60);
        sm.push(f, p, at);                                       // skipped, not refused: the rest of a batch goes on
        (uint256 now_, uint256 when) = StockPriceFeed(feed).latest();
        assertEq(now_, META_700 * 102 / 100);
        assertEq(when, vm.getBlockTimestamp());
        vm.stopPrank();
    }

    function test_a_market_on_an_independent_feed_lombard_never_prices() public {
        StockPriceFeed chainlinkLike = new StockPriceFeed(address(metax), address(usdc));   // any IOracle
        chainlinkLike.init("META", META_700);
        vm.prank(owner);
        bytes32 id = sm.openWithOracle(address(metax), address(usdc), "META", address(chainlinkLike), irm, 0.77e18);
        assertTrue(morpho.created(id) != 0);
        (address feed,, uint256 lltv) = sm.opened(address(metax), address(usdc));
        assertEq(feed, address(chainlinkLike));
        assertEq(lltv, 0.77e18);
        address[] memory f = new address[](1);
        uint256[] memory p = new uint256[](1);
        (f[0], p[0]) = (feed, META_700);
        vm.prank(keeper);
        vm.expectRevert(abi.encodeWithSelector(StockMarkets.BadPrice.selector, feed));
        sm.push(f, p, _now());                                           // not Lombard's to set
    }

    /// app/onchain/keeper.py push_stock_feeds, byte for byte.
    function test_python_push_calldata() public pure {
        address[] memory f = new address[](1);
        uint256[] memory p = new uint256[](1);
        (f[0], p[0]) = (0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa, 5);
        assertEq(abi.encodeCall(StockMarkets.push, (f, p, p)),
                 hex"ac3ea33c000000000000000000000000000000000000000000000000000000000000006000000000000000000000000000000000000000000000000000000000000000a000000000000000000000000000000000000000000000000000000000000000e00000000000000000000000000000000000000000000000000000000000000001000000000000000000000000aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa0000000000000000000000000000000000000000000000000000000000000001000000000000000000000000000000000000000000000000000000000000000500000000000000000000000000000000000000000000000000000000000000010000000000000000000000000000000000000000000000000000000000000005");
    }
}
