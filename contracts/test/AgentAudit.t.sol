// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ReviewBase, Aggregator} from "./Review.t.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault, LoanTermsLite, LevelsLite} from "../src/v2/LombardVault.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {PushOracle} from "../src/PushOracle.sol";
import {ChainlinkOracle, IAggregatorV3} from "../src/ChainlinkOracle.sol";
import {StockMarkets, IMorphoCreate} from "../src/stocks/StockMarkets.sol";
import {StockPriceFeed} from "../src/stocks/StockPriceFeed.sol";
import {QuoteAdapter} from "../src/adapters/QuoteAdapter.sol";
import {AcrossAdapter, ISpokePool} from "../src/bridges/AcrossAdapter.sol";
import {Usdt0Adapter, IOFT} from "../src/bridges/Usdt0Adapter.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {MockToken, MockOracle, MockAdapter, RoundingToken} from "./Mocks.sol";
import {MiniMorpho} from "./StockMarkets.t.sol";
import {MockOft, MockSpoke} from "./BridgeAdapters.t.sol";
import {MockMorpho} from "./VaultDefi.t.sol";

/// A listed venue that turned hostile: it takes nothing, keeps whatever allowance it can, and calls back with its own data.
/// Takes whatever it was allowed to.
contract GreedyVenue {
    function repay(MarketParams memory p, uint256, uint256, address, bytes memory) external returns (uint256, uint256) {
        IERC20 t = IERC20(p.loanToken);
        t.transferFrom(msg.sender, address(this), t.allowance(msg.sender, address(this)));
        return (0, 0);
    }
}

contract HostileVenue {
    bytes data;
    uint256 calls;
    function arm(uint256 n, bytes calldata d) external { (calls, data) = (n, d); }
    function supplyCollateral(MarketParams memory, uint256, address, bytes memory) external {}
    function borrow(MarketParams memory, uint256, uint256, address, address) external returns (uint256, uint256) {}
    function supply(address, uint256, address, uint16) external {}
    function flashLoan(address, uint256 q, bytes calldata d) external {
        bytes memory mine = data;
        if (mine.length == 0) mine = d;
        for (uint256 i; i < calls; ++i) LombardVault(payable(msg.sender)).onMorphoFlashLoan(q, mine);
    }
}

/// The native coin's own ERC-20: one balance with address.balance.
contract CoinView {
    function balanceOf(address a) external view returns (uint256) { return a.balance; }
}

/// The same with transfers, for one test. Its flash loans arrive as native coin.
contract CoinErc20 is Test {
    mapping(address => mapping(address => uint256)) public allowance;
    function balanceOf(address a) external view returns (uint256) { return a.balance; }
    function approve(address s, uint256 q) external returns (bool) { allowance[msg.sender][s] = q; return true; }
    function mint(address to, uint256 q) external { vm.deal(to, to.balance + q); }
    function transfer(address to, uint256 q) external returns (bool) { return _move(msg.sender, to, q); }
    function transferFrom(address f, address to, uint256 q) external returns (bool) {
        require(allowance[f][msg.sender] >= q);
        return _move(f, to, q);
    }
    function _move(address f, address to, uint256 q) internal returns (bool) {
        vm.deal(f, f.balance - q);
        vm.deal(to, to.balance + q);
        return true;
    }
}

contract RevertingOracle is IPriceOracle {
    bool public dead;
    function kill() external { dead = true; }
    function latest() external view returns (uint256, uint256) { require(!dead); return (1500e36, block.timestamp); }
}

/// The agents' audit of 25 December 2026: each finding on the Lombard contracts, which must now be refused.
/// A feed whose contract was replaced by one that answers with nothing.
contract RetiredFeed {
    bool gone;
    function decimals() external pure returns (uint8) { return 8; }
    function retire() external { gone = true; }
    function latestRoundData() external view returns (uint80, int256, uint256, uint256, uint80) {
        if (gone) assembly { return(0, 0) }
        return (1, 1e8, block.timestamp, block.timestamp, 1);
    }
}

contract AgentAuditTest is ReviewBase {
    address bob = address(0xB0B);
    address thief = address(0x7EEF);
    MockAdapter sale;

    function setUp() public override {
        super.setUp();
        sale = new MockAdapter(oUsdc);
        vm.prank(admin);
        mkt.setAdapter(address(sale), true);
    }

    function _termsAt(uint64 off, address vault, address asset, uint256 held, uint256 amount, uint16 cap, uint16[3] memory lv)
        internal returns (LombardMarketV2.LoanTerms memory t, bytes memory sig)
    {
        (address[] memory xs, uint256[] memory qs) = _one(asset, held);
        t = LombardMarketV2.LoanTerms(bob, off, keccak256(abi.encode(vault, xs, qs)), amount, cap,
            LombardMarketV2.Levels(lv[0], lv[1], lv[2]), nonce++, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv[0], lv[1], lv[2]));
        sig = _sign(keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh,
            t.nonce, t.deadline)));
    }

    function _try(uint64 off, LombardVault v, uint256 held, uint256 amount, uint16 cap, uint16[3] memory lv, bytes4 err) internal {
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _termsAt(off, address(v), address(btc), held, amount, cap, lv);
        (address[] memory xs, uint256[] memory qs) = _one(address(btc), held);
        if (err != bytes4(0)) vm.expectRevert(err);
        vm.prank(bob);
        mkt.borrow(t, sig, address(v), xs, qs, bob);
    }

    function _withdraw(uint256 id, uint256 amount, uint16 cap, bytes4 err) internal {
        uint64 n = nonce++;
        uint64 dl = uint64(block.timestamp + 600);
        bytes memory sig = _sign(keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), id, address(btc), amount, cap, mkt.loan(id).withdrawals, n, dl)));
        if (err != bytes4(0)) vm.expectRevert(err);
        vm.prank(bob);
        mkt.withdrawCollateral(id, address(btc), amount, bob, cap, n, dl, sig);
    }

    // ---------------------------------------------------------------- limits no signature passes

    function test_the_risk_key_cannot_sign_past_the_assets_ceiling() public {
        LombardVault v = _vault(bob);
        btc.mint(address(v), 1e8);                                                          // $90,000
        _try(usdOffer, v, 1e8, 89_900e6, 9990, [uint16(9991), 9992, 9990], LombardMarketV2.OverLtv.selector);
        _try(usdOffer, v, 1e8, 60_000e6, 7000, [uint16(9500), 9700, 9000], LombardMarketV2.BadLevels.selector);   // 97% + 3% slippage
        _try(usdOffer, v, 1e8, 67_501e6, 7600, [uint16(8000), 8500, 7000], LombardMarketV2.OverLtv.selector);     // 75% unless set
        vm.expectRevert();
        mkt.setMaxLtv(address(btc), address(usdc), 8000);
        vm.prank(admin);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.setMaxLtv(address(btc), address(usdc), 9001);
        vm.prank(admin);
        mkt.setMaxLtv(address(btc), address(usdc), 4000);
        _try(usdOffer, v, 1e8, 36_001e6, 7000, [uint16(8000), 8500, 7000], LombardMarketV2.OverLtv.selector);
        _try(usdOffer, v, 1e8, 36_000e6, 7000, [uint16(8000), 8500, 7000], bytes4(0));
        assertEq(mkt.loanCount(), 1);
        uint64 dl = uint64(block.timestamp + 600);
        bytes memory sig = _sigLevels(0, [uint16(9500), 9700, 9000], 900, dl);
        vm.expectRevert(LombardMarketV2.BadLevels.selector);                                // nor later
        mkt.updateLevels(0, LombardMarketV2.Levels(9500, 9700, 9000), 900, dl, sig);
    }

    function test_the_lenders_ceiling_holds_for_withdrawals_and_approvals() public {
        vm.startPrank(lender);
        uint64 capped = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 5000, 0, 90 days, 1 days, true, 1_000_000e6);
        uint64 slow = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 4000, 0, 90 days, 1 days, false, 1_000_000e6);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        btc.mint(address(v), 2e8);
        _try(capped, v, 2e8, 90_000e6, 6500, [uint16(7000), 8000, 6000], bytes4(0));         // 50%
        _withdraw(0, 0.1e8, 6500, LombardMarketV2.OverLtv.selector);
        _withdraw(0, 0, 6500, bytes4(0));

        vm.startPrank(bob);
        usdc.mint(bob, 1e12);
        usdc.approve(address(mkt), type(uint256).max);
        mkt.repay(0, type(uint256).max);
        vm.stopPrank();
        _try(slow, v, 2e8, 70_000e6, 6500, [uint16(7000), 8000, 6000], bytes4(0));           // 38.9%, a request
        oBtcUsd.set(oBtcUsd.price() * 60 / 100);
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.OverLtv.selector);
        mkt.approveRequest(0);
    }

    /// The loan is measured on what Lombard priced, not on what passes through the vault while it opens.
    function test_only_the_signed_amounts_count_at_opening() public {
        LombardVault v = _vault(bob);
        btc.mint(address(v), 10e8);
        _try(usdOffer, v, 1e8, 80_000e6, 6500, [uint16(7000), 8000, 6000], LombardMarketV2.OverLtv.selector);
    }

    // ---------------------------------------------------------------- calls

    function _called() internal returns (LombardVault v, uint256 id) {
        v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);                // 60%
        oUsdc.set(uint256(1500e36) * 80 / 100);                                              // 75%
        vm.prank(keeper);
        mkt.marginCall(id);
    }

    function test_an_old_call_does_not_sell_without_a_new_one() public {
        (LombardVault v, uint256 id) = _called();
        usdc.mint(address(v), 2_000e6);                                                       // answered: 62.5%, nobody refreshes
        vm.warp(vm.getBlockTimestamp() + 60 days);
        oUsdc.set(uint256(1500e36) * 70 / 100);                                               // 72.6%
        vm.startPrank(keeper);
        vm.expectRevert(LombardMarketV2.NotLiquidatable.selector);
        mkt.liquidate(id, address(usdc), 100e6, sale, "");
        mkt.marginCall(id);                                                                    // a new call, a new wait
        vm.expectRevert(LombardMarketV2.NotLiquidatable.selector);
        mkt.liquidate(id, address(usdc), 100e6, sale, "");
        vm.warp(vm.getBlockTimestamp() + 1 days);
        oUsdc.set(oUsdc.price());
        mkt.liquidate(id, address(usdc), 100e6, sale, "");
        vm.stopPrank();
    }

    function test_a_delisted_asset_with_a_dead_feed_does_not_keep_a_call_open() public {
        (MockToken stock, MockOracle os) = _stock(18, 1e24);
        (LombardVault v, uint256 id) = _called();
        stock.mint(address(v), 1e18);
        vm.prank(bob);
        mkt.includeAsset(id, address(stock));
        os.setAt(0, 0);
        _list(stock, os, false);
        usdc.mint(address(v), 10_000e6);
        mkt.refresh(id);
        assertEq(mkt.loan(id).callDeadline, 0);
    }

    function _stock(uint8 d, uint256 p) internal returns (MockToken stock, MockOracle os) {
        (stock, os) = (new MockToken("STOCK", d), new MockOracle());
        os.set(p);
        _list(stock, os, true);
    }

    function _list(MockToken stock, MockOracle os, bool on) internal {
        vm.prank(admin);
        mkt.listAsset(address(stock), address(ngn), IPriceOracle(address(os)), 3600, 300, on);
    }

    function test_the_seller_may_set_none_of_the_loans_prices() public {
        PushOracle o = new PushOracle(admin, address(0xFEED), "GOLD");
        MockToken gold = new MockToken("GOLD", 18);
        vm.startPrank(admin);
        o.set(1e24);
        mkt.listAsset(address(gold), address(ngn), IPriceOracle(address(o)), 3600, 300, true);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        gold.mint(address(v), 1e18);
        vm.prank(bob);
        mkt.includeAsset(id, address(gold));
        vm.prank(admin);
        o.setUpdater(keeper);                                                                  // a mistake made later
        oUsdc.set(700e36);
        vm.startPrank(keeper);
        vm.expectRevert(LombardMarketV2.SameKey.selector);
        mkt.marginCall(id);
        vm.expectRevert(LombardMarketV2.SameKey.selector);
        mkt.liquidate(id, address(usdc), 100e6, sale, "");                                     // the other asset
        vm.stopPrank();
    }

    // ---------------------------------------------------------------- old and missing prices

    function test_a_dead_feed_counts_at_its_last_price_and_delisting_ends_the_benefit() public {
        (MockToken stock, MockOracle os) = _stock(6, 1500e36);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        stock.mint(address(v), 2_000e6);
        vm.prank(bob);
        mkt.includeAsset(id, address(stock));
        uint256 debt = 9_000_000 * 10_000;
        os.setAt(0, 0);                                                                        // the feed gives nothing
        oUsdc.set(1000e36);
        assertApproxEqAbs(mkt.callLtvBps(id), debt / 14_500_000, 1);                           // 2,000 at 1,500 and half again
        os.setAt(1500e36, 1);                                                                  // old, not zero
        assertApproxEqAbs(mkt.callLtvBps(id), debt / 14_500_000, 1);
        _list(stock, os, false);
        assertApproxEqAbs(mkt.callLtvBps(id), debt / 13_000_000, 1);                           // at its last price, no more
        assertEq(mkt.ltvBps(id), 9_000);                                                       // and for nothing when money leaves
        os.setAt(0, 0);
        vm.prank(keeper);
        mkt.liquidate(id, address(usdc), 1_000e6, sale, "");
    }

    function test_an_oracle_that_fails_does_not_stop_a_part_repayment() public {
        RevertingOracle o = new RevertingOracle();
        MockToken t = new MockToken("T", 6);
        vm.prank(admin);
        mkt.listAsset(address(t), address(ngn), o, 3600, 100, true);
        (LombardVault v, uint256 id) = _called();
        t.mint(address(v), 1e6);
        vm.prank(bob);
        mkt.includeAsset(id, address(t));
        o.kill();
        vm.startPrank(bob);
        ngn.approve(address(mkt), type(uint256).max);
        mkt.repay(id, 1_000e6);
        vm.stopPrank();
        assertGt(mkt.loan(id).callDeadline, 0);
    }

    // ---------------------------------------------------------------- levels

    function _sigLevels(uint256 id, uint16[3] memory lv, uint64 n, uint64 dl) internal view returns (bytes memory) {
        return _sign(keccak256(abi.encode(mkt.LEVEL_UPDATE_TYPEHASH(), id,
            keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv[0], lv[1], lv[2])), n, dl)));
    }

    function test_level_updates_keep_their_order_and_do_not_restart_the_wait() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        uint64 dl = uint64(vm.getBlockTimestamp() + 1 hours);
        bytes memory old = _sigLevels(id, [uint16(7000), 8000, 6000], 500, dl - 1);
        bytes memory s = _sigLevels(id, [uint16(6500), 7500, 5500], 501, dl);
        mkt.updateLevels(id, LombardMarketV2.Levels(6500, 7500, 5500), 501, dl, s);
        vm.expectRevert(LombardMarketV2.Expired.selector);                                    // signed before it
        mkt.updateLevels(id, LombardMarketV2.Levels(7000, 8000, 6000), 500, dl - 1, old);
        vm.warp(vm.getBlockTimestamp() + 11 hours);
        dl = uint64(vm.getBlockTimestamp() + 10 minutes);
        s = _sigLevels(id, [uint16(6600), 7600, 5600], 502, dl + 1);                           // between the two: no new wait
        mkt.updateLevels(id, LombardMarketV2.Levels(6600, 7600, 5600), 502, dl + 1, s);
        s = _sigLevels(id, [uint16(6400), 7400, 5400], 503, dl + 2);                           // tighter still: after this one
        vm.expectRevert(LombardMarketV2.Pending.selector);
        mkt.updateLevels(id, LombardMarketV2.Levels(6400, 7400, 5400), 503, dl + 2, s);
        assertEq(mkt.levelsNow(id).liquidationBps, 8000);
        vm.warp(vm.getBlockTimestamp() + 13 hours);
        assertEq(mkt.levelsNow(id).liquidationBps, 7600);
    }

    function test_a_signature_lasts_an_hour_at_most() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        uint64 dl = uint64(vm.getBlockTimestamp() + 1 hours + 1);
        bytes memory s = _sigLevels(id, [uint16(7100), 8100, 6100], 501, dl);
        vm.expectRevert(LombardMarketV2.Expired.selector);
        mkt.updateLevels(id, LombardMarketV2.Levels(7100, 8100, 6100), 501, dl, s);
    }

    // ---------------------------------------------------------------- after maturity

    function test_the_lender_can_sell_a_week_after_maturity_and_one_unit_always_sells() public {
        (MockToken note, MockOracle o) = _stock(0, uint256(20_000_000e6) * 1e36);              // one note: 20m naira
        LombardVault v = _vault(bob);
        note.mint(address(v), 1);
        uint256 id = _borrow(bob, ngnOffer, v, address(note), 1, 9_000_000e6);
        MockAdapter s = new MockAdapter(o);
        vm.prank(admin);
        mkt.setAdapter(address(s), true);
        vm.warp(vm.getBlockTimestamp() + 97 days);
        o.set(o.price());
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.liquidate(id, address(note), 1, s, "");
        vm.warp(vm.getBlockTimestamp() + 1);
        vm.prank(thief);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.liquidate(id, address(note), 1, s, "");
        vm.prank(lender);
        mkt.liquidate(id, address(note), 1, s, "");
        assertFalse(mkt.loan(id).open);
        assertGt(ngn.balanceOf(address(v)), 10_000_000e6);                                     // the rest is the borrower's
    }

    // ---------------------------------------------------------------- who

    function test_a_second_market_does_not_lend_to_a_vault_that_obeys_the_first() public {
        LombardVault v = _vault(bob);
        LombardMarketV2 other = new LombardMarketV2(admin, vm.addr(RISK), keeper, factory);
        btc.mint(address(v), 1e8);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) =
            _termsAt(0, address(v), address(btc), 1e8, 1e6, 6500, [uint16(7000), 8000, 6000]);
        (address[] memory xs, uint256[] memory qs) = _one(address(btc), 1e8);
        vm.prank(bob);
        vm.expectRevert(LombardMarketV2.NotAVault.selector);
        other.borrow(t, sig, address(v), xs, qs, bob);
    }

    function test_a_request_ends_with_the_ownership_that_made_it() public {
        vm.prank(lender);
        uint64 slow = mkt.postOffer(IERC20(address(ngn)), true, new address[](0), 0, 1000, 90 days, 1 days, false, 10_000_000e6);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        address carol = address(0xCA);
        vm.prank(bob);
        v.transferOwnership(carol);
        _borrow(bob, slow, v, address(usdc), 10_000e6, 9_000_000e6);
        vm.prank(carol);
        v.acceptOwnership();
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.Expired.selector);
        mkt.approveRequest(0);
    }

    function test_listing_wrapped_ether_costs_no_more_than_it_should() public {
        WrappedNative w = new WrappedNative("Wrapped Ether", "WETH");
        vm.prank(admin);
        uint256 g = gasleft();
        mkt.listAsset(address(w), address(ngn), IPriceOracle(address(oUsdc)), 3600, 100, true);
        assertLt(g - gasleft(), 400_000);
    }

    function test_one_key_cannot_be_both_signer_and_keeper() public {
        vm.prank(admin);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.setKeys(keeper, keeper);
    }

    function test_only_the_owner_deploys_a_vault() public {
        vm.prank(thief);
        vm.expectRevert(VaultFactory.OwnerOnly.selector);
        factory.create(bob);
    }

    // ---------------------------------------------------------------- the vault

    function test_a_hostile_venue_keeps_no_allowance_and_its_data_is_refused() public {
        HostileVenue hv = new HostileVenue();
        vm.prank(admin);
        factory.setDefiVenue(address(hv), true);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        btc.mint(address(v), 1e8);
        MarketParams memory p = MarketParams(address(ngn), address(usdc), address(1), address(1), 0.86e18);
        vm.startPrank(bob);
        v.morphoSupplyCollateral(address(hv), p, 10_000e6);
        assertEq(usdc.allowance(address(v), address(hv)), 0);
        v.aaveSupply(address(hv), address(usdc), 10_000e6);
        assertEq(usdc.allowance(address(v), address(hv)), 0);
        vm.stopPrank();

        address friend = address(0xF1);
        LombardVault fv = _vault(friend);
        btc.mint(address(fv), 1e8);
        uint256 fid = _borrow(friend, usdOffer, fv, address(btc), 1e8, 1_000e6);
        p = MarketParams(address(usdc), address(btc), address(1), address(1), 0.86e18);
        hv.arm(1, abi.encode(p, fid, uint256(1e8), uint256(0)));                              // its own data
        vm.prank(bob);
        vm.expectRevert(LombardVault.NotFlashing.selector);
        v.refinanceLombardToMorpho(address(hv), p, fid, 1, 0, 0);
        hv.arm(2, "");                                                                         // the vault's, twice
        vm.prank(bob);
        vm.expectRevert(LombardVault.NotFlashing.selector);
        v.refinanceLombardToMorpho(address(hv), p, fid, 1, 0, 0);
        hv.arm(0, "");                                                                         // no call at all
        vm.prank(bob);
        vm.expectRevert(LombardVault.NotFlashing.selector);
        v.refinanceLombardToMorpho(address(hv), p, fid, 1, 0, 0);
        assertEq(btc.allowance(address(v), address(hv)), 0);
    }

    function test_a_bridge_fee_is_not_counted_as_pledged_coin() public {
        WrappedNative weth = new WrappedNative("Wrapped Ether", "WETH");
        MockOracle o = new MockOracle();
        o.set(3_000 * 1500 * 1e6 * 1e18);
        MockToken usdt = new MockToken("USDT", 6);
        Usdt0Adapter ad = new Usdt0Adapter(admin, IOFT(address(new MockOft(IERC20(address(usdt))))), address(usdt));
        vm.startPrank(admin);
        factory.setWrappedNative(address(weth));
        factory.setBridgeAdapter(address(ad), true);
        ad.setDestination(30101, true);
        mkt.listAsset(address(weth), address(ngn), IPriceOracle(address(o)), 3600, 100, true);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        vm.deal(address(v), 1 ether);
        usdt.mint(address(v), 2_000e6);
        vm.deal(bob, 1 ether);
        _borrow(bob, ngnOffer, v, address(weth), 1 ether, 2_000_000e6);
        bytes memory data = abi.encode(uint32(30101), uint256(1_000e6), bytes(""));
        vm.prank(bob);
        v.bridge{value: 0.001 ether}(address(ad), address(usdt), 1_000e6, address(v), data);
        assertGe(address(v).balance + weth.balanceOf(address(v)), 1 ether);
    }

    function _coinVault() internal returns (LombardVault v, CoinView n) {
        WrappedNative w = new WrappedNative("Wrapped", "W");
        n = new CoinView();
        MockOracle o = new MockOracle();
        o.set(3000 * 1500 * 1e6 * 1e18);
        vm.startPrank(admin);
        factory.setWrappedNative(address(w));
        mkt.listAsset(address(n), address(ngn), IPriceOracle(address(o)), 3600, 100, true);
        mkt.listAsset(address(w), address(ngn), IPriceOracle(address(o)), 3600, 100, true);
        vm.stopPrank();
        v = _vault(bob);
    }

    function test_wrapping_cannot_move_pledged_coin_into_a_free_token() public {
        (LombardVault v, CoinView n) = _coinVault();
        vm.deal(address(v), 1 ether);
        _borrow(bob, ngnOffer, v, address(n), 1 ether, 2_000_000e6);
        vm.prank(thief);
        vm.expectRevert(LombardVault.Pledged.selector);
        v.wrapNative();
    }

    /// The coin lent for the refinancing sits in the vault as native coin, and native coin counts as the wrapped token.
    function test_flash_loaned_coin_cannot_stand_in_for_collateral() public {
        WrappedNative w = new WrappedNative("Wrapped", "W");
        CoinErc20 coin = new CoinErc20();
        vm.allowCheatcodes(address(coin));
        MockOracle o = new MockOracle();
        o.set(3000 * 1500 * 1e6 * 1e18);
        MockMorpho mo = new MockMorpho();
        vm.startPrank(admin);
        factory.setWrappedNative(address(w));
        factory.setDefiVenue(address(mo), true);
        mkt.listAsset(address(w), address(ngn), IPriceOracle(address(o)), 3600, 100, true);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        MarketParams memory p = MarketParams(address(coin), address(btc), address(1), address(1), 0.86e18);
        btc.mint(address(v), 1e8);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) =
            _termsAt(ngnOffer, address(v), address(w), 99 ether, 285_120_000e6, 6500, [uint16(7000), 8000, 6000]);
        LoanTermsLite memory tl = LoanTermsLite(t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps,
            LevelsLite(7000, 8000, 6000), t.nonce, t.deadline);
        (address[] memory xs, uint256[] memory qs) = _one(address(w), 99 ether);
        vm.startPrank(bob);
        v.morphoSupplyCollateral(address(mo), p, 1e8);
        v.morphoBorrow(address(mo), p, 1e6, bob);
        coin.transfer(address(v), 1e6);
        vm.expectRevert(LombardVault.Pledged.selector);
        v.refinanceMorphoToLombard(address(mo), p, 99 ether, 1e8, tl, sig, xs, qs);
        vm.stopPrank();
    }

    /// Announced and taken back within the delay: no vault ever could use it, so none may "leave" it.
    function test_a_venue_that_never_was_listed_is_not_known() public {
        _vault(bob);                                                                           // so that the lists wait
        GreedyVenue g = new GreedyVenue();
        vm.startPrank(admin);
        factory.setDefiVenue(address(g), true);
        factory.setDefiVenue(address(g), false);
        vm.stopPrank();
        assertFalse(factory.defiVenueKnown(address(g)));
        vm.prank(admin);
        factory.setDefiVenue(address(g), true);
        vm.warp(vm.getBlockTimestamp() + 2 days);
        assertTrue(factory.defiVenue(address(g)));
        vm.prank(admin);
        factory.setDefiVenue(address(g), false);
        assertTrue(factory.defiVenueKnown(address(g)));
    }

    /// Taken off the list because it turned hostile: a repayment gives it that much and no more.
    function test_a_repayment_lets_the_venue_take_only_that() public {
        GreedyVenue g = new GreedyVenue();
        vm.startPrank(admin);
        factory.setDefiVenue(address(g), true);
        factory.setDefiVenue(address(g), false);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 50_000e6);
        MarketParams memory p = MarketParams(address(usdc), address(btc), address(1), address(1), 1);
        vm.startPrank(bob);
        v.morphoRepay(address(g), p, 1e6, 0);
        assertEq(usdc.balanceOf(address(g)), 1e6);
        v.morphoRepay(address(g), p, 2e6, 777);                                                // all the shares, for at most 2
        assertEq(usdc.balanceOf(address(g)), 3e6);
        vm.stopPrank();
    }

    function test_a_venue_off_the_list_still_gives_back_what_it_holds() public {
        MockMorpho mo = new MockMorpho();
        vm.prank(admin);
        factory.setDefiVenue(address(mo), true);
        LombardVault v = _vault(bob);
        btc.mint(address(v), 1e8);
        usdc.mint(address(mo), 100_000e6);
        MarketParams memory p = MarketParams(address(usdc), address(btc), address(1), address(1), 0.86e18);
        vm.startPrank(bob);
        v.morphoSupplyCollateral(address(mo), p, 1e8);
        v.morphoBorrow(address(mo), p, 1_000e6, bob);
        usdc.transfer(address(v), 1_000e6);
        vm.stopPrank();
        vm.prank(admin);
        factory.setDefiVenue(address(mo), false);
        vm.startPrank(bob);
        v.morphoRepay(address(mo), p, 1_000e6, 0);
        v.morphoWithdrawCollateral(address(mo), p, 1e8);
        vm.expectRevert(LombardVault.NotAVenue.selector);
        v.morphoSupplyCollateral(address(mo), p, 1e8);
        vm.expectRevert(LombardVault.NotAVenue.selector);
        v.morphoWithdrawCollateral(address(0x1234), p, 1);                                     // never listed
        vm.stopPrank();
        assertEq(btc.balanceOf(address(v)), 1e8);
    }

    // ---------------------------------------------------------------- bridges and sales

    function test_across_can_hold_a_route_from_6_to_18_decimals_to_its_rate() public {
        MockSpoke sp = new MockSpoke();
        AcrossAdapter ad = new AcrossAdapter(address(this), ISpokePool(address(sp)));
        ad.setRoute(address(usdc), 56, address(0xB5C), 0.99e30);
        usdc.mint(address(this), 100_000e6);
        usdc.approve(address(ad), type(uint256).max);
        uint32 t = uint32(block.timestamp);
        vm.expectRevert(AcrossAdapter.TooCostly.selector);
        ad.bridge(address(usdc), 100_000e6, bob, abi.encode(address(0xB5C), uint256(98_999e18), uint256(56), address(0), t, t + 600, uint32(0)));
        ad.bridge(address(usdc), 100_000e6, bob, abi.encode(address(0xB5C), uint256(99_000e18), uint256(56), address(0), t, t + 600, uint32(0)));
    }

    function test_a_token_that_delivers_a_unit_less_can_be_sold_through_quotes() public {
        RoundingToken r = new RoundingToken();
        QuoteAdapter qa = new QuoteAdapter(address(this));
        address maker = vm.addr(77);
        qa.setCaller(address(this), true);
        qa.setMaker(maker, true);
        usdc.mint(maker, 100e6);
        vm.prank(maker);
        usdc.approve(address(qa), type(uint256).max);
        r.mint(address(this), 10e18);
        r.transfer(address(qa), 10e18);
        QuoteAdapter.Quote memory q = QuoteAdapter.Quote(maker, address(r), address(usdc), 10e18, 100e6, block.timestamp + 60, 1);
        (uint8 vv, bytes32 a, bytes32 b) = vm.sign(77, qa.quoteDigest(q));
        assertEq(qa.sell(address(r), address(usdc), 10e18, 100e6, bob, abi.encode(q, abi.encodePacked(a, b, vv))), 100e6);
        assertEq(usdc.balanceOf(bob), 100e6);
    }

    // ---------------------------------------------------------------- the second round (25 Dec 2026)

    /// Nothing joins a loan that would weaken it, or stop its calls and sales.
    function test_an_added_asset_must_be_there_and_as_good_as_the_rest() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        (MockToken x, MockOracle ox) = _stock(18, 1e30);
        vm.prank(bob);
        vm.expectRevert(abi.encodeWithSelector(LombardMarketV2.NotAccepted.selector, address(x)));          // holds none of it
        mkt.includeAsset(id, address(x));
        x.mint(address(v), 10e18);
        vm.prank(admin);
        mkt.setMaxLtv(address(x), address(ngn), 2000);
        vm.prank(bob);
        vm.expectRevert(abi.encodeWithSelector(LombardMarketV2.NotAccepted.selector, address(x)));          // a lower ceiling
        mkt.includeAsset(id, address(x));
        vm.startPrank(admin);
        mkt.setMaxLtv(address(x), address(ngn), 0);
        mkt.listAsset(address(x), address(ngn), IPriceOracle(address(ox)), 3600, 3000, true);
        vm.stopPrank();
        vm.prank(bob);
        vm.expectRevert(LombardMarketV2.BadLevels.selector);                                                // 80% + 30% to sell it
        mkt.includeAsset(id, address(x));
        PushOracle o = new PushOracle(admin, keeper, "X");
        vm.startPrank(admin);
        o.set(1e30);
        mkt.listAsset(address(x), address(ngn), IPriceOracle(address(o)), 3600, 300, true);
        vm.stopPrank();
        vm.prank(bob);
        vm.expectRevert(LombardMarketV2.SameKey.selector);                                                  // the keeper sets its price
        mkt.includeAsset(id, address(x));
        vm.prank(admin);
        o.setUpdater(address(0xFEED));
        vm.prank(bob);
        mkt.includeAsset(id, address(x));
        assertEq(mkt.loan(id).assets.length, 2);
    }

    /// Anyone can be a lender, so whoever holds the price key could be one.
    function test_a_lender_never_sells_at_a_pushed_price() public {
        PushOracle o = new PushOracle(admin, address(0xFEED), "GOLD");
        MockToken gold = new MockToken("GOLD", 18);
        vm.startPrank(admin);
        o.set(1e30);
        mkt.listAsset(address(gold), address(ngn), IPriceOracle(address(o)), 30 days, 300, true);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        gold.mint(address(v), 10e18);
        uint256 id = _borrow(bob, ngnOffer, v, address(gold), 10e18, 6_000_000e6);
        vm.warp(vm.getBlockTimestamp() + 97 days + 1);
        vm.prank(admin);
        o.set(1e30);
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.SameKey.selector);
        mkt.liquidate(id, address(gold), 1e18, sale, "");
    }

    /// Lombard signed 65%: an approval a day later keeps to it.
    function test_an_approval_keeps_to_the_ltv_lombard_signed() public {
        vm.prank(lender);
        uint64 slow = mkt.postOffer(IERC20(address(ngn)), true, new address[](0), 0, 0, 90 days, 1 days, false, 1e13);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        _borrow(bob, slow, v, address(usdc), 10_000e6, 9_700_000e6);
        oUsdc.set(uint256(1500e36) * 9241 / 10_000);
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.OverLtv.selector);
        mkt.approveRequest(0);
        oUsdc.set(1500e36);
        vm.prank(lender);
        mkt.approveRequest(0);
    }

    function test_no_asset_joins_with_an_amount_of_zero() public {
        LombardVault v = _vault(bob);
        vm.expectRevert(abi.encodeWithSelector(LombardMarketV2.Short.selector, address(usdc)));
        this.borrowNothing(v);
    }
    function borrowNothing(LombardVault v) external { _borrow(bob, ngnOffer, v, address(usdc), 0, 1); }

    /// What an asset last cost is what it cost at the last look, not months ago when it joined.
    function test_the_last_price_is_kept_up_by_anyone_who_looks() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        oUsdc.set(1000e36);
        mkt.refresh(id);
        assertEq(mkt.assetConfig(address(usdc), address(ngn)).lastPrice, 1000e36);
        oUsdc.set(900e36);
        vm.prank(keeper);
        mkt.marginCall(id);
        assertEq(mkt.assetConfig(address(usdc), address(ngn)).lastPrice, 900e36);
        oUsdc.setAt(0, 0);
        assertEq(mkt.callLtvBps(id), uint256(9_000_000) * 10_000 / 13_500_000);
    }

    // ---------------------------------------------------------------- third round

    /// Tighter levels that a stolen key had signed end with the key, unless they were in effect already.
    function test_levels_that_wait_end_with_the_key_that_signed_them() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_300_000e6);           // 62%
        uint256 s = vm.snapshotState();
        _levels(id, 5100, 6100, 4100);
        assertGt(mkt.loan(id).pendingFrom, 0);
        vm.prank(admin);
        mkt.setKeys(address(0x9999), keeper);
        assertEq(mkt.loan(id).pendingFrom, 0);
        vm.prank(keeper);
        vm.expectRevert(LombardMarketV2.NotLiquidatable.selector);
        mkt.marginCall(id);                                                                     // nor called on them
        vm.warp(vm.getBlockTimestamp() + 1 days);
        oUsdc.set(1500e36);
        assertEq(mkt.levelsNow(id).liquidationBps, 8000);
        vm.prank(keeper);
        vm.expectRevert(LombardMarketV2.NotLiquidatable.selector);
        mkt.liquidate(id, address(usdc), 3_000e6, sale, "");
        vm.revertToState(s);
        _levels(id, 6500, 7500, 5500);
        address signer = mkt.riskSigner();
        vm.prank(admin);
        mkt.setKeys(signer, address(0x8888));                                         // the keeper's key only
        vm.warp(vm.getBlockTimestamp() + 1 days);
        assertEq(mkt.levelsNow(id).liquidationBps, 7500);
        vm.prank(admin);
        mkt.setKeys(address(0x9999), address(0x8888));                                          // in effect by now
        assertEq(mkt.levelsNow(id).liquidationBps, 7500);
    }

    /// Nor do they come back when the key is replaced once more, after their date.
    function test_a_second_replacement_brings_no_dead_levels_back() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_300_000e6);
        _levels(id, 5100, 6100, 4100);
        vm.startPrank(admin);
        mkt.setKeys(address(0x9999), keeper);
        vm.warp(vm.getBlockTimestamp() + 2 days);
        mkt.setKeys(address(0x9998), keeper);
        vm.stopPrank();
        assertEq(mkt.loan(id).pendingFrom, 0);
        assertEq(mkt.levelsNow(id).liquidationBps, 8000);
    }

    /// Two approvals, each for what is left if the other isn't used.
    function test_a_withdrawal_is_approved_for_what_the_last_one_left() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        btc.mint(address(v), 1e8);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 5_000_000e6);
        vm.prank(bob);
        mkt.includeAsset(id, address(btc));
        uint64 dl = uint64(vm.getBlockTimestamp() + 600);
        bytes[2] memory sigs;
        for (uint64 i; i < 2; ++i) {
            sigs[i] = _sign(keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), id, address(usdc), uint256(5_000e6), uint16(6500),
                uint64(0), 700 + i, dl)));
        }
        vm.startPrank(bob);
        mkt.withdrawCollateral(id, address(usdc), 5_000e6, bob, 6500, 700, dl, sigs[0]);
        vm.expectRevert(LombardMarketV2.BadSignature.selector);
        mkt.withdrawCollateral(id, address(usdc), 5_000e6, bob, 6500, 701, dl, sigs[1]);
        vm.stopPrank();
        assertEq(mkt.loan(id).withdrawals, 1);
    }

    /// A crumb whose price is pushed can't end the lender's right to sell the rest after maturity.
    function test_a_crumb_of_a_pushed_asset_does_not_stop_the_lenders_sale() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_300_000e6);
        PushOracle o = new PushOracle(admin, address(0xFEED), "GOLD");
        MockToken gold = new MockToken("GOLD", 18);
        vm.startPrank(admin);
        o.set(1e30);
        mkt.listAsset(address(gold), address(ngn), IPriceOracle(address(o)), 4 days, 300, true);
        vm.stopPrank();
        gold.mint(address(v), 1e6);
        vm.prank(bob);
        mkt.includeAsset(id, address(gold));
        vm.warp(vm.getBlockTimestamp() + 97 days + 1);
        oUsdc.set(1500e36);
        vm.prank(admin);
        o.set(1e30);
        vm.startPrank(lender);
        vm.expectRevert(LombardMarketV2.SameKey.selector);
        mkt.liquidate(id, address(gold), 1e6, sale, "");                                        // the crumb itself: no
        vm.stopPrank();
        vm.prank(admin);
        o.setUpdater(address(0));                                                               // nor while only the owner sets it
        vm.startPrank(lender);
        vm.expectRevert(LombardMarketV2.SameKey.selector);
        mkt.liquidate(id, address(gold), 1e6, sale, "");
        mkt.liquidate(id, address(usdc), 100e6, sale, "");
        vm.stopPrank();
    }

    function test_a_feed_that_answers_with_nothing_is_no_price() public {
        RetiredFeed g = new RetiredFeed();
        ChainlinkOracle c = new ChainlinkOracle(address(usdc), address(ngn),
            ChainlinkOracle.Feed(IAggregatorV3(address(g)), 1 days, 1, 1e12),
            ChainlinkOracle.Feed(IAggregatorV3(address(0)), 0, 0, 0), IAggregatorV3(address(1)));
        (uint256 p, uint256 at) = c.latest();
        assertTrue(p != 0 && at != 0);
        g.retire();
        (p, at) = c.latest();
        assertEq(p + at, 0);
    }

    /// Off the list, an asset backs no withdrawal, whatever its feed still says.
    function test_a_delisted_asset_backs_no_withdrawal() public {
        (MockToken x, MockOracle ox) = _stock(18, 1e30);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 6_000_000e6);           // 40%
        x.mint(address(v), 100e18);                                                             // 100m more
        vm.prank(bob);
        mkt.includeAsset(id, address(x));
        _list(x, ox, false);
        uint64 dl = uint64(vm.getBlockTimestamp() + 600);
        bytes32 h = keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), id, address(usdc), uint256(5_000e6), uint16(6500), uint64(0), uint64(9911), dl));
        bytes memory sig = _sign(h);
        vm.prank(bob);
        vm.expectRevert(LombardMarketV2.OverLtv.selector);
        mkt.withdrawCollateral(id, address(usdc), 5_000e6, bob, 6500, 9911, dl, sig);
    }

    /// Friday's call, a holiday on Monday, prices again on Tuesday: the keeper can still sell.
    function test_a_call_outlives_a_long_weekend() public {
        (, uint256 id) = _called();
        vm.warp(vm.getBlockTimestamp() + 1 days + 90 hours);
        oUsdc.set(900e36);
        uint256 callable = mkt.callLtvBps(id);
        assertGt(callable, 7000);
        vm.prank(keeper);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);                    // the first call still stands
        mkt.marginCall(id);
    }
}

/// Prices: one key can't use Morpho's open liquidations, and a stopped source shows.
contract AgentAuditPricesTest is ReviewBase {
    address priceKey = address(0x9817CE);

    function _arr(uint256 x) internal pure returns (uint256[] memory a) { a = new uint256[](1); a[0] = x; }

    function test_where_money_is_real_stock_markets_take_only_outside_oracles() public {
        MiniMorpho mo = new MiniMorpho(address(0x1235));
        StockMarkets sm = new StockMarkets(admin, IMorphoCreate(address(mo)), priceKey, false);
        vm.prank(admin);
        vm.expectRevert(StockMarkets.OutsideOraclesOnly.selector);
        sm.open(address(btc), address(usdc), "X", 1e24, address(0x1235), 0.625e18);
    }

    function test_a_pushed_price_carries_its_quotes_time_and_can_be_paused_at_once() public {
        PushOracle o = new PushOracle(admin, priceKey, "X");
        vm.prank(admin);
        o.set(100);
        uint256 t = vm.getBlockTimestamp();
        vm.warp(t + 1 hours);
        vm.startPrank(priceKey);
        o.setAt(101, t + 10 minutes);
        (, uint256 at) = o.latest();
        assertEq(at, t + 10 minutes);
        vm.expectRevert(PushOracle.BadPrice.selector);
        o.setAt(101, t + 9 minutes);                                                           // older than the last
        vm.expectRevert(PushOracle.BadPrice.selector);
        o.setAt(101, t + 1 hours + 1);                                                         // from the future
        o.pause();
        (, at) = o.latest();
        assertEq(at, 0);
        vm.expectRevert(PushOracle.BadPrice.selector);
        o.set(101);
        vm.stopPrank();
        vm.expectRevert(PushOracle.NotUpdater.selector);
        o.pause();
        vm.prank(admin);
        o.set(10);                                                                             // a split: the owner's price ends it
        (, at) = o.latest();
        assertEq(at, t + 1 hours);
    }

    function test_a_paused_stock_feed_stops_morpho_until_the_owner_sets_a_price() public {
        MiniMorpho mo = new MiniMorpho(address(0x1235));
        StockMarkets sm = new StockMarkets(admin, IMorphoCreate(address(mo)), priceKey, true);
        vm.prank(admin);
        (, address feed) = sm.open(address(btc), address(usdc), "X", 1e24, address(0x1235), 0.625e18);
        address[] memory f = new address[](1);
        f[0] = feed;
        vm.expectRevert(StockMarkets.NotKeeper.selector);
        sm.pause(feed);
        vm.startPrank(priceKey);
        sm.push(f, _arr(1.2e24), _arr(block.timestamp));                                       // 20%: more than a step
        assertEq(StockPriceFeed(feed).price(), 1e24);
        sm.pause(feed);
        sm.push(f, _arr(1e24), _arr(block.timestamp));                                         // the keeper can't end it
        vm.stopPrank();
        vm.expectRevert(StockPriceFeed.OnPause.selector);
        StockPriceFeed(feed).price();
        vm.prank(admin);
        sm.push(f, _arr(1e23), _arr(block.timestamp));
        assertEq(StockPriceFeed(feed).price(), 1e23);
    }

    function test_chainlink_ages_overflow_and_the_missing_uptime_feed() public {
        Aggregator a = new Aggregator(18, 200_000e18);
        MockToken loan = new MockToken("L", 18);
        ChainlinkOracle.Feed memory none;
        ChainlinkOracle.Feed memory fa = ChainlinkOracle.Feed(a, 1 hours, 1e18, 1e24);
        vm.expectRevert(ChainlinkOracle.BadFeed.selector);                                    // it has to be said
        new ChainlinkOracle(address(btc), address(loan), fa, none, IAggregatorV3(address(0)));
        ChainlinkOracle o = new ChainlinkOracle(address(btc), address(loan), fa, none, IAggregatorV3(address(1)));
        assertEq(o.price(), uint256(200_000e18) * 1e36 / 1e8);
        a.set(11e23, 1, block.timestamp);
        (uint256 p, uint256 at) = o.latest();                                                  // outside its range: no price
        assertEq(p + at, 0);
        a.set(200_000e18, 1, block.timestamp - 2 hours);
        (p, at) = o.latest();                                                                  // old: the price, and no time
        assertGt(p, 0);
        assertEq(at, 0);
    }
}
