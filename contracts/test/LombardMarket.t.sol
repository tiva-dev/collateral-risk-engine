// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarket} from "../src/LombardMarket.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";
import {MockToken, MockOracle, MockAdapter, ThiefAdapter, RoundingToken, RebasingToken} from "./Mocks.sol";

contract LombardMarketTest is Test {
    LombardMarket mkt;
    MockToken usdc;
    MockToken tsla;     // tokenized stock, 18 decimals, $350
    MockToken wbtc;     // 8 decimals, $90,000
    MockToken weth;     // 18 decimals, $3,000
    MockOracle oTsla;
    MockOracle oBtc;
    MockOracle oEth;
    MockAdapter aTsla;
    MockAdapter aBtc;
    MockAdapter aEth;

    uint256 riskKey = 0xA11CE;
    address risk;
    address keeper = address(0x4EE9);
    address owner = address(0x0B);
    address lender = address(0x1E);
    address borrower = address(0xB0);
    address wallet = address(0xCA5);
    uint64 nonce = 1;

    uint256 constant P_TSLA = 350e24;
    uint256 constant P_BTC = 9e38;
    uint256 constant P_ETH = 3000e24;

    function setUp() public {
        vm.warp(1_800_000_000);
        risk = vm.addr(riskKey);
        mkt = new LombardMarket(owner, risk, keeper);
        usdc = new MockToken("USDC", 6);
        tsla = new MockToken("TSLAx", 18);
        wbtc = new MockToken("WBTC", 8);
        weth = new MockToken("WETH", 18);
        (oTsla, oBtc, oEth) = (new MockOracle(), new MockOracle(), new MockOracle());
        _prices(10_000);
        (aTsla, aBtc, aEth) = (new MockAdapter(oTsla), new MockAdapter(oBtc), new MockAdapter(oEth));
        vm.startPrank(owner);
        mkt.listAsset(address(tsla), address(usdc), IPriceOracle(address(oTsla)), 3600, 300, true);
        mkt.listAsset(address(wbtc), address(usdc), IPriceOracle(address(oBtc)), 3600, 200, true);
        mkt.listAsset(address(weth), address(usdc), IPriceOracle(address(oEth)), 3600, 200, true);
        mkt.setAdapter(address(aTsla), true);
        mkt.setAdapter(address(aBtc), true);
        mkt.setAdapter(address(aEth), true);
        vm.stopPrank();
        usdc.mint(lender, 1_000_000e6);
        tsla.mint(borrower, 1_000e18);
        wbtc.mint(borrower, 10e8);
        weth.mint(borrower, 100e18);
        vm.prank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        vm.startPrank(borrower);
        tsla.approve(address(mkt), type(uint256).max);
        wbtc.approve(address(mkt), type(uint256).max);
        weth.approve(address(mkt), type(uint256).max);
        vm.stopPrank();
    }

    // ---------------------------------------------------------------- helpers

    /// every price at ``bps`` of its starting level
    function _prices(uint256 bps) internal {
        oTsla.set(P_TSLA * bps / 10_000);
        oBtc.set(P_BTC * bps / 10_000);
        oEth.set(P_ETH * bps / 10_000);
    }

    function _portfolio() internal view returns (address[] memory a, uint256[] memory q) {
        a = new address[](3);
        q = new uint256[](3);
        (a[0], a[1], a[2]) = (address(tsla), address(wbtc), address(weth));
        (q[0], q[1], q[2]) = (10e18, 1e7, 2e18);           // $3,500 + $9,000 + $6,000 = $18,500
    }

    function _lv(uint16 c, uint16 l, uint16 t) internal pure returns (LombardMarket.Levels memory) {
        return LombardMarket.Levels(c, l, t);
    }

    function _levelsHash(LombardMarket.Levels memory lv) internal view returns (bytes32) {
        return keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
    }

    function _sign(uint256 key, bytes32 structHash) internal view returns (bytes memory) {
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), structHash));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(key, d);
        return abi.encodePacked(r, s, v);
    }

    function _terms(uint64 offerId, address[] memory a, uint256[] memory q, uint256 amount, uint16 maxLtv,
                    LombardMarket.Levels memory lv) internal returns (LombardMarket.LoanTerms memory t, bytes memory sig) {
        t = LombardMarket.LoanTerms(borrower, offerId, keccak256(abi.encode(a, q)), amount, maxLtv, lv, nonce++,
                                    uint64(block.timestamp + 600));
        sig = _sign(riskKey, keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount,
                                                  t.maxLtvBps, _levelsHash(lv), t.nonce, t.deadline)));
    }

    function _allOffer(uint16 lenderLtv, bool automatic) internal returns (uint64 id) {
        vm.prank(lender);
        id = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), lenderLtv, 1200, 90 days, 1 days, automatic,
                           100_000e6);
    }

    /// $18,500 portfolio, $9,000 loan (48.6%); call 65%, liquidation 75%, target 55%.
    function _open() internal returns (uint256 id, uint64 offerId) {
        offerId = _allOffer(0, true);
        (address[] memory a, uint256[] memory q) = _portfolio();
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 9_000e6, 6000, _lv(6500, 7500, 5500));
        vm.prank(borrower);
        (id,) = mkt.borrow(t, sig, a, q, wallet);
    }

    function _update(uint256 id, LombardMarket.Levels memory lv) internal {
        uint64 n = nonce++;
        uint64 dl = uint64(block.timestamp + 600);
        bytes memory sig = _sign(riskKey, keccak256(abi.encode(mkt.LEVEL_UPDATE_TYPEHASH(), id, _levelsHash(lv), n, dl)));
        mkt.updateLevels(id, lv, n, dl, sig);
    }

    // ---------------------------------------------------------------- portfolios and offers

    function test_a_mixed_portfolio_borrows_from_an_all_markets_offer() public {
        (uint256 id,) = _open();
        assertEq(usdc.balanceOf(wallet), 9_000e6);
        assertEq(mkt.ltvBps(id), 4864);                                  // 9,000 / 18,500
        assertEq(mkt.loan(id).assets.length, 3);
    }

    function test_an_offer_limited_to_crypto_refuses_a_tokenized_stock() public {
        address[] memory only = new address[](2);
        (only[0], only[1]) = (address(wbtc), address(weth));
        vm.prank(lender);
        uint64 offerId = mkt.postOffer(IERC20(address(usdc)), false, only, 0, 1000, 30 days, 1 days, true, 50_000e6);
        (address[] memory a, uint256[] memory q) = _portfolio();
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 9_000e6, 6000, _lv(6500, 7500, 5500));
        vm.prank(borrower);
        vm.expectRevert(abi.encodeWithSelector(LombardMarket.NotAccepted.selector, address(tsla)));
        mkt.borrow(t, sig, a, q, wallet);
        // the crypto part alone is accepted
        address[] memory a2 = new address[](2);
        uint256[] memory q2 = new uint256[](2);
        (a2[0], a2[1], q2[0], q2[1]) = (address(wbtc), address(weth), 1e7, 2e18);
        (t, sig) = _terms(offerId, a2, q2, 7_000e6, 6000, _lv(6500, 7500, 5500));
        vm.prank(borrower);
        (, bool opened) = mkt.borrow(t, sig, a2, q2, wallet);
        assertTrue(opened);
    }

    function test_the_lenders_own_ltv_or_lombards_when_left_blank() public {
        uint64 strict = _allOffer(4000, true);                           // lender: 40% at most
        (address[] memory a, uint256[] memory q) = _portfolio();
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(strict, a, q, 9_000e6, 6000, _lv(6500, 7500, 5500));
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.OverLtv.selector);
        mkt.borrow(t, sig, a, q, wallet);
        uint64 blank = _allOffer(0, true);                               // whatever Lombard allows (60%)
        (t, sig) = _terms(blank, a, q, 11_000e6, 6000, _lv(6500, 7500, 5500));
        vm.prank(borrower);
        mkt.borrow(t, sig, a, q, wallet);                                // 59.5%: allowed
        (t, sig) = _terms(blank, a, q, 11_200e6, 6000, _lv(6500, 7500, 5500));
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.OverLtv.selector);
        mkt.borrow(t, sig, a, q, wallet);                                // 60.5%: refused
    }

    function test_terms_are_bound_to_the_exact_portfolio() public {
        uint64 offerId = _allOffer(0, true);
        (address[] memory a, uint256[] memory q) = _portfolio();
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 9_000e6, 6000, _lv(6500, 7500, 5500));
        q[1] = 5e6;                                                      // less BTC than Lombard assessed
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.borrow(t, sig, a, q, wallet);
    }

    function test_forged_terms_are_refused() public {
        uint64 offerId = _allOffer(0, true);
        (address[] memory a, uint256[] memory q) = _portfolio();
        LombardMarket.Levels memory lv = _lv(6500, 7500, 5500);
        LombardMarket.LoanTerms memory t = LombardMarket.LoanTerms(borrower, offerId, keccak256(abi.encode(a, q)), 9_000e6,
                                                                   6000, lv, 99, uint64(block.timestamp + 600));
        bytes memory forged = _sign(0xBAD, keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId,
                                                                t.portfolio, t.amount, t.maxLtvBps, _levelsHash(lv),
                                                                t.nonce, t.deadline)));
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.BadSignature.selector);
        mkt.borrow(t, forged, a, q, wallet);
    }

    function test_approval_offer_releases_the_portfolio_after_24_hours() public {
        uint64 offerId = _allOffer(0, false);
        (address[] memory a, uint256[] memory q) = _portfolio();
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 9_000e6, 6000, _lv(6500, 7500, 5500));
        vm.prank(borrower);
        (uint256 req, bool opened) = mkt.borrow(t, sig, a, q, wallet);
        assertFalse(opened);
        vm.warp(block.timestamp + 24 hours + 1);
        vm.prank(lender);
        vm.expectRevert(LombardMarket.Expired.selector);
        mkt.approveRequest(req);
        mkt.cancelRequest(req);
        assertEq(wbtc.balanceOf(borrower), 10e8);
        assertEq(tsla.balanceOf(borrower), 1_000e18);
    }

    function test_approval_offer_pays_from_the_lenders_wallet() public {
        uint64 offerId = _allOffer(0, false);
        (address[] memory a, uint256[] memory q) = _portfolio();
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 9_000e6, 6000, _lv(6500, 7500, 5500));
        vm.prank(borrower);
        (uint256 req,) = mkt.borrow(t, sig, a, q, wallet);
        vm.prank(lender);
        uint256 id = mkt.approveRequest(req);
        assertEq(usdc.balanceOf(wallet), 9_000e6);
        assertEq(mkt.loan(id).debt, 9_000e6);
    }

    // ---------------------------------------------------------------- moving levels

    function test_looser_levels_apply_at_once_and_tighter_ones_after_the_cure_window() public {
        (uint256 id,) = _open();
        _update(id, _lv(7000, 8000, 6000));                              // volatility fell: looser
        assertEq(mkt.levelsNow(id).liquidationBps, 8000);
        _update(id, _lv(6000, 7000, 5000));                              // volatility rose: tighter
        assertEq(mkt.levelsNow(id).liquidationBps, 8000);                // not yet
        vm.warp(block.timestamp + 1 days);
        assertEq(mkt.levelsNow(id).liquidationBps, 7000);                // after the cure window
    }

    function test_a_misused_key_cannot_tighten_levels_into_an_instant_liquidation() public {
        (uint256 id,) = _open();
        _update(id, _lv(3000, 4000, 2500));                              // signed by Lombard's key
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotLiquidatable.selector);
        mkt.liquidate(id, address(wbtc), 5e6, aBtc, "");                 // 48.6% is under the old 75%
        // the borrower has the cure window: repaying brings the loan under the new levels
        usdc.mint(borrower, 6_000e6);
        vm.startPrank(borrower);
        usdc.approve(address(mkt), 6_000e6);
        mkt.repay(id, 6_000e6);
        vm.stopPrank();
        vm.warp(block.timestamp + 1 days);
        _prices(10_000);
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotLiquidatable.selector);
        mkt.liquidate(id, address(wbtc), 1e6, aBtc, "");                 // ~16%: nothing to liquidate
    }

    function test_margin_call_then_liquidation_back_to_the_target() public {
        (uint256 id,) = _open();
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotLiquidatable.selector);
        mkt.marginCall(id);                                              // 48.6%: no call
        _prices(7_000);                                                  // value 12,950: LTV 69.5%
        vm.prank(keeper);
        mkt.marginCall(id);
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotLiquidatable.selector);
        mkt.liquidate(id, address(wbtc), 1e6, aBtc, "");                 // within the cure window
        vm.warp(block.timestamp + 1 days);
        _prices(7_000);
        LombardMarket.Loan memory l = mkt.loan(id);
        uint256 v = 12_950e6;
        uint256 maxRaise = (l.debt - v * 5500 / 10_000) * 10_000 / 4500;
        uint256 btcPx = 63_000e6;                                        // 1 BTC at 70%
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.TooMuch.selector);
        mkt.liquidate(id, address(wbtc), (maxRaise * 2) * 1e8 / btcPx, aBtc, "");
        vm.prank(keeper);
        mkt.liquidate(id, address(wbtc), maxRaise * 1e8 / btcPx, aBtc, "");
        assertLe(mkt.ltvBps(id), 5600);                                  // back to about the target
        assertTrue(mkt.loan(id).open);
        assertEq(mkt.loan(id).callDeadline, 0);                          // the call is cleared
    }

    function test_adding_collateral_answers_a_margin_call() public {
        (uint256 id,) = _open();
        _prices(7_000);
        vm.prank(keeper);
        mkt.marginCall(id);
        vm.prank(borrower);
        mkt.addCollateral(id, address(weth), 3e18);                      // +6,300 at 70%
        assertEq(mkt.loan(id).callDeadline, 0);
        vm.warp(block.timestamp + 1 days);
        _prices(7_000);
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotLiquidatable.selector);
        mkt.liquidate(id, address(weth), 1e18, aEth, "");
    }

    function test_past_the_liquidation_level_no_call_is_needed() public {
        (uint256 id,) = _open();
        _prices(6_000);                                                  // value 11,100: LTV 81%
        vm.prank(keeper);
        mkt.liquidate(id, address(weth), 1e18, aEth, "");                // $1,800 sold
        assertLt(mkt.ltvBps(id), 8100);
    }

    function test_after_maturity_the_whole_debt_can_be_recovered() public {
        (uint256 id,) = _open();
        vm.warp(block.timestamp + 91 days);
        _prices(10_000);
        vm.prank(keeper);
        mkt.liquidate(id, address(wbtc), 1e7, aBtc, "");                 // $9,000 of ~$9,266 owed
        vm.prank(keeper);
        mkt.liquidate(id, address(weth), 9e16, aEth, "");                // $270 more
        assertFalse(mkt.loan(id).open);
        assertEq(tsla.balanceOf(borrower), 1_000e18);                    // untouched assets returned
    }

    function test_lombards_keys_and_the_owner_cannot_take_assets() public {
        (uint256 id, uint64 offerId) = _open();
        _prices(6_000);
        ThiefAdapter thief = new ThiefAdapter();
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.liquidate(id, address(weth), 1e18, ISwapAdapter(address(thief)), "");
        vm.prank(owner);
        mkt.setAdapter(address(thief), true);
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.TooMuch.selector);
        mkt.liquidate(id, address(weth), 1e18, ISwapAdapter(address(thief)), "");
        vm.prank(risk);
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.liquidate(id, address(weth), 1e18, aEth, "");
        vm.prank(owner);
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.withdrawOffer(offerId, 1);
        assertEq(weth.balanceOf(address(mkt)), 2e18);
    }

    function test_a_sale_below_the_assets_floor_reverts() public {
        (uint256 id,) = _open();
        _prices(6_000);
        aEth.setHaircut(500);                                            // 5% below the oracle; ETH allows 2%
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.TooMuch.selector);
        mkt.liquidate(id, address(weth), 1e18, aEth, "");
    }

    // ---------------------------------------------------------------- tokens that round or rebase

    /// One asset at $100, listed against USDC; returns a fresh all-markets offer.
    function _listOdd(address token) internal returns (uint64 offerId, MockOracle o) {
        o = new MockOracle();
        o.set(100e6 * 1e36 / 1e18);
        vm.prank(owner);
        mkt.listAsset(token, address(usdc), IPriceOracle(address(o)), 3600, 300, true);
        offerId = _allOffer(0, true);
    }

    function _openOne(uint64 offerId, address token, address who, uint256 q, uint256 loanAmt) internal returns (uint256 id) {
        address[] memory a = new address[](1);
        uint256[] memory qs = new uint256[](1);
        (a[0], qs[0]) = (token, q);
        LombardMarket.Levels memory lv = _lv(6500, 7500, 5500);
        LombardMarket.LoanTerms memory t = LombardMarket.LoanTerms(who, offerId, keccak256(abi.encode(a, qs)), loanAmt,
            6000, lv, nonce++, uint64(block.timestamp + 600));
        bytes memory sig = _sign(riskKey, keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId,
            t.portfolio, t.amount, t.maxLtvBps, _levelsHash(lv), t.nonce, t.deadline)));
        vm.prank(who);
        (id,) = mkt.borrow(t, sig, a, qs, wallet);
    }

    function test_a_token_that_rounds_on_transfer_is_valued_by_what_arrived_and_fully_returned() public {
        RoundingToken r = new RoundingToken();
        (uint64 offerId,) = _listOdd(address(r));
        address b2 = address(0xB2);
        r.mint(borrower, 100e18);
        r.mint(b2, 100e18);
        vm.prank(borrower);
        r.approve(address(mkt), type(uint256).max);
        vm.prank(b2);
        r.approve(address(mkt), type(uint256).max);
        uint256 id1 = _openOne(offerId, address(r), borrower, 10e18, 300e6);
        uint256 id2 = _openOne(offerId, address(r), b2, 10e18, 300e6);
        (, uint256[] memory q1) = mkt.collateral(id1);
        assertEq(q1[0], 10e18 - 1, "valued by what arrived");
        usdc.mint(borrower, 1_000e6);
        usdc.mint(b2, 1_000e6);
        vm.startPrank(borrower);
        usdc.approve(address(mkt), type(uint256).max);
        mkt.repay(id1, type(uint256).max);
        vm.stopPrank();
        vm.startPrank(b2);
        usdc.approve(address(mkt), type(uint256).max);
        mkt.repay(id2, type(uint256).max);                              // the last borrower is not short
        vm.stopPrank();
        assertEq(r.balanceOf(address(mkt)), 0);
        assertEq(mkt.totalShares(address(r)), 0);
    }

    function test_a_rebase_is_credited_to_the_borrowers_collateral() public {
        RebasingToken r = new RebasingToken();
        (uint64 offerId,) = _listOdd(address(r));
        r.mint(borrower, 100e18);
        vm.prank(borrower);
        r.approve(address(mkt), type(uint256).max);
        uint256 id = _openOne(offerId, address(r), borrower, 10e18, 300e6);
        r.setMultiplier(1.1e18);                                         // a dividend paid in tokens
        (, uint256[] memory q) = mkt.collateral(id);
        assertApproxEqAbs(q[0], 11e18, 2);
        usdc.mint(borrower, 1_000e6);
        vm.startPrank(borrower);
        usdc.approve(address(mkt), type(uint256).max);
        mkt.repay(id, type(uint256).max);
        vm.stopPrank();
        assertApproxEqAbs(r.balanceOf(borrower), 110e18, 2);
        assertLe(r.balanceOf(address(mkt)), 1);
    }

    function test_offer_liquidity_is_never_counted_as_collateral() public {
        // USDT lent by one offer and pledged as collateral for a USDC loan in another
        MockToken usdt = new MockToken("USDT", 6);
        MockOracle o = new MockOracle();
        o.set(1e36);                                                     // 1 USDT = 1 USDC, both 6 decimals
        vm.prank(owner);
        mkt.listAsset(address(usdt), address(usdc), IPriceOracle(address(o)), 3600, 100, true);
        usdt.mint(lender, 50_000e6);
        vm.startPrank(lender);
        usdt.approve(address(mkt), type(uint256).max);
        mkt.postOffer(IERC20(address(usdt)), true, new address[](0), 0, 1200, 90 days, 1 days, true, 50_000e6);
        vm.stopPrank();
        uint64 offerId = _allOffer(0, true);
        usdt.mint(borrower, 1_000e6);
        vm.prank(borrower);
        usdt.approve(address(mkt), type(uint256).max);
        address[] memory a = new address[](1);
        uint256[] memory qs = new uint256[](1);
        (a[0], qs[0]) = (address(usdt), 1_000e6);
        LombardMarket.Levels memory lv = _lv(6500, 7500, 5500);
        LombardMarket.LoanTerms memory t = LombardMarket.LoanTerms(borrower, offerId, keccak256(abi.encode(a, qs)),
            500e6, 6000, lv, nonce++, uint64(block.timestamp + 600));
        bytes memory sig = _sign(riskKey, keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId,
            t.portfolio, t.amount, t.maxLtvBps, _levelsHash(lv), t.nonce, t.deadline)));
        vm.prank(borrower);
        (uint256 id,) = mkt.borrow(t, sig, a, qs, wallet);
        (, uint256[] memory q) = mkt.collateral(id);
        assertEq(q[0], 1_000e6, "the 50,000 USDT of offer money is not this loan's collateral");
        assertEq(mkt.ltvBps(id), 5000);
    }

    /// Whatever the fall and the sale, the lender never gets more than the debt.
    function testFuzz_lender_never_paid_more_than_the_debt(uint256 fallBps, uint256 sell) public {
        (uint256 id,) = _open();
        fallBps = bound(fallBps, 2_000, 9_000);
        _prices(10_000 - fallBps);
        uint256 debt = mkt.loan(id).debt;
        sell = bound(sell, 1e15, 2e18);
        uint256 before = usdc.balanceOf(lender);
        vm.prank(keeper);
        try mkt.liquidate(id, address(weth), sell, aEth, "") {
            uint256 paid = usdc.balanceOf(lender) - before;
            assertLe(paid, debt);
            assertEq(paid + mkt.loan(id).debt, debt);
        } catch {}
    }
}
