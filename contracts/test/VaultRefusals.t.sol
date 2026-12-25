// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {Create3} from "../src/v2/Create3.sol";
import {PushOracle} from "../src/PushOracle.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {LombardMarketV2Test} from "./LombardMarketV2.t.sol";
import {ThiefAdapter, MockAdapter} from "./Mocks.sol";

contract NoCoin {}

/// Everything the vault, its market and the factory must refuse.
contract VaultRefusalsTest is LombardMarketV2Test {
    address bad = address(0xBAD);
    bytes4 immutable NO = LombardMarketV2.NotAllowed.selector;

    function _one(address x, uint256 y) internal pure returns (address[] memory a, uint256[] memory q) {
        a = new address[](1);
        q = new uint256[](1);
        (a[0], q[0]) = (x, y);
    }

    function _ready(bool automatic) internal returns (uint64 offerId, address[] memory a, uint256[] memory q) {
        vm.prank(exchange);
        tsla.transfer(vault, 10e18);
        vm.prank(borrower);
        factory.create(borrower);
        offerId = _offer(automatic);
        (a, q) = _one(address(tsla), 10e18);
    }

    function _levels(uint256 id, uint16 c, uint16 l, uint16 t, uint64 n, uint64 dl) internal view returns (bytes memory) {
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), c, l, t));
        return _sign(keccak256(abi.encode(mkt.LEVEL_UPDATE_TYPEHASH(), id, lh, n, dl)));
    }

    function _wsig(uint256 id, address asset, uint256 amount, uint16 max, uint64 n, uint64 dl) internal view returns (bytes memory) {
        return _sign(keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), id, asset, amount, max, mkt.loan(id).withdrawals, n, dl)));
    }

    function test_only_the_owner_configures_and_not_wrongly() public {
        vm.startPrank(bad);
        vm.expectRevert();
        mkt.setKeys(bad, bad);
        vm.expectRevert();
        mkt.setAdapter(bad, true);
        vm.expectRevert();
        mkt.listAsset(address(tsla), address(usdc), IPriceOracle(bad), 1, 1, true);
        vm.stopPrank();
        vm.startPrank(owner);
        vm.expectRevert(NO);
        mkt.setKeys(address(0), keeper);
        vm.expectRevert(NO);
        mkt.setKeys(risk, address(0));
        vm.expectRevert(NO);
        mkt.listAsset(address(tsla), address(usdc), IPriceOracle(address(oTsla)), 1, 10_000, true);
        vm.expectRevert(NO);
        mkt.listAsset(address(usdc), address(usdc), IPriceOracle(address(oTsla)), 1, 1, true);
        vm.expectRevert(NO);
        mkt.listAsset(address(tsla), address(usdc), IPriceOracle(address(0)), 1, 1, true);
        mkt.setKeys(risk, bad);
        assertEq(mkt.keeper(), bad);
        vm.stopPrank();
    }

    function test_offers_refuse_bad_terms_and_other_peoples_hands() public {
        address[] memory none = new address[](0);
        IERC20 u = IERC20(address(usdc));
        vm.startPrank(lender);
        vm.expectRevert(NO);
        mkt.postOffer(u, true, none, 10_000, 1, 1 days, 1 days, true, 0);
        vm.expectRevert(NO);
        mkt.postOffer(u, true, none, 0, 1, 0, 1 days, true, 0);
        vm.expectRevert(NO);
        mkt.postOffer(u, true, none, 0, 1, 1 days, 59 minutes, true, 0);
        vm.expectRevert(NO);
        mkt.postOffer(u, false, none, 0, 1, 1 days, 1 days, true, 0);
        uint64 id = mkt.postOffer(u, true, none, 0, 1, 1 days, 1 days, true, 100e6);
        vm.expectRevert(LombardMarketV2.TooMuch.selector);
        mkt.withdrawOffer(id, 101e6);
        mkt.withdrawOffer(id, 40e6);
        vm.stopPrank();
        vm.startPrank(bad);
        vm.expectRevert(NO);
        mkt.fundOffer(id, 1);
        vm.expectRevert(NO);
        mkt.withdrawOffer(id, 1);
        vm.expectRevert(NO);
        mkt.closeOffer(id);
        vm.stopPrank();
        uint256 before = usdc.balanceOf(lender);
        vm.startPrank(lender);
        mkt.closeOffer(id);
        vm.expectRevert(LombardMarketV2.Closed.selector);
        mkt.fundOffer(id, 1);
        vm.stopPrank();
        assertEq(usdc.balanceOf(lender), before + 60e6);
    }

    function test_borrow_refuses_everything_that_is_not_the_signed_loan() public {
        (uint64 off, address[] memory a, uint256[] memory q) = _ready(true);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(off, a, q, 1_500e6);
        vm.prank(bad);
        vm.expectRevert(NO);
        mkt.borrow(t, sig, vault, a, q, bad);                                     // not the vault's owner
        vm.startPrank(borrower);
        vm.expectRevert(LombardMarketV2.NotAVault.selector);
        mkt.borrow(t, sig, bad, a, q, exchange);
        vm.expectRevert(NO);
        mkt.borrow(t, sig, vault, a, q, address(0));
        (, uint256[] memory less) = _one(address(tsla), 9e18);
        vm.expectRevert(NO);
        mkt.borrow(t, sig, vault, a, less, exchange);                             // another portfolio
        vm.expectRevert(NO);
        mkt.borrow(t, sig, vault, new address[](0), new uint256[](0), exchange);
        t.amount += 1;
        vm.expectRevert(LombardMarketV2.BadSignature.selector);
        mkt.borrow(t, sig, vault, a, q, exchange);
        t.amount -= 1;
        vm.warp(t.deadline + 1);
        vm.expectRevert(LombardMarketV2.Expired.selector);
        mkt.borrow(t, sig, vault, a, q, exchange);
        vm.stopPrank();
    }

    function test_borrow_refuses_short_unlisted_repeated_or_oversized() public {
        (uint64 off, address[] memory a, uint256[] memory q) = _ready(true);
        (, uint256[] memory more) = _one(address(tsla), 11e18);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(off, a, more, 1_500e6);
        vm.prank(borrower);
        vm.expectRevert(abi.encodeWithSelector(LombardMarketV2.Short.selector, address(tsla)));
        mkt.borrow(t, sig, vault, a, more, exchange);
        (t, sig) = _terms(off, a, q, 2_101e6);                                     // over 60% of $3,500
        vm.prank(borrower);
        vm.expectRevert(LombardMarketV2.OverLtv.selector);
        mkt.borrow(t, sig, vault, a, q, exchange);
        (t, sig) = _terms(off, a, q, 100_001e6);
        vm.prank(borrower);
        vm.expectRevert(LombardMarketV2.TooMuch.selector);
        mkt.borrow(t, sig, vault, a, q, exchange);
        address[] memory two = new address[](2);
        uint256[] memory q2 = new uint256[](2);
        (two[0], two[1], q2[0], q2[1]) = (address(tsla), address(tsla), 10e18, 10e18);
        (t, sig) = _terms(off, two, q2, 1_500e6);
        vm.prank(borrower);
        vm.expectRevert(NO);
        mkt.borrow(t, sig, vault, two, q2, exchange);
        vm.prank(owner);
        mkt.listAsset(address(tsla), address(usdc), IPriceOracle(address(oTsla)), 3600, 300, false);
        (t, sig) = _terms(off, a, q, 1_500e6);
        vm.prank(borrower);
        vm.expectRevert(abi.encodeWithSelector(LombardMarketV2.NotAccepted.selector, address(tsla)));
        mkt.borrow(t, sig, vault, a, q, exchange);
        vm.prank(lender);
        mkt.closeOffer(off);
        vm.prank(borrower);
        vm.expectRevert(LombardMarketV2.Closed.selector);
        mkt.borrow(t, sig, vault, a, q, exchange);
    }

    function test_a_lender_that_named_its_assets_gets_only_those() public {
        _ready(true);
        (address[] memory only,) = _one(address(wbtc), 0);
        vm.prank(lender);
        uint64 off = mkt.postOffer(IERC20(address(usdc)), false, only, 0, 1200, 90 days, 1 days, true, 10_000e6);
        (address[] memory a, uint256[] memory q) = _one(address(tsla), 10e18);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(off, a, q, 1_000e6);
        vm.prank(borrower);
        vm.expectRevert(abi.encodeWithSelector(LombardMarketV2.NotAccepted.selector, address(tsla)));
        mkt.borrow(t, sig, vault, a, q, exchange);
    }

    function test_one_loan_per_vault_and_signed_terms_work_once() public {
        (uint64 off, address[] memory a, uint256[] memory q) = _ready(true);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(off, a, q, 1_000e6);
        vm.startPrank(borrower);
        mkt.borrow(t, sig, vault, a, q, borrower);
        vm.expectRevert(LombardMarketV2.VaultBusy.selector);
        mkt.borrow(t, sig, vault, a, q, borrower);
        usdc.approve(address(mkt), type(uint256).max);
        mkt.repay(0, type(uint256).max);
        vm.expectRevert(LombardMarketV2.NonceUsed.selector);
        mkt.borrow(t, sig, vault, a, q, borrower);
        vm.expectRevert(LombardMarketV2.Closed.selector);
        mkt.repay(0, 1);
        vm.expectRevert(LombardMarketV2.Closed.selector);
        mkt.refresh(0);
        vm.expectRevert(LombardMarketV2.Closed.selector);
        mkt.includeAsset(0, address(wbtc));
        vm.stopPrank();
    }

    function test_requests_are_approved_only_by_the_lender_in_time_and_in_range() public {
        (uint64 off, address[] memory a, uint256[] memory q) = _ready(false);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(off, a, q, 1_500e6);
        vm.prank(borrower);
        (uint256 r,) = mkt.borrow(t, sig, vault, a, q, exchange);
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        LombardVault(payable(vault)).withdraw(address(tsla), 1, borrower);         // held while it waits
        vm.prank(bad);
        vm.expectRevert(NO);
        mkt.approveRequest(r);
        vm.prank(bad);
        vm.expectRevert(LombardMarketV2.Pending.selector);
        mkt.cancelRequest(r);
        oTsla.set(200e24);                                                         // 75% now: past the call level
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.OverLtv.selector);
        mkt.approveRequest(r);
        oTsla.set(350e24);
        vm.prank(lender);
        mkt.withdrawOffer(off, 99_000e6);
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.TooMuch.selector);
        mkt.approveRequest(r);
        vm.warp(block.timestamp + 24 hours + 1);
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.Expired.selector);
        mkt.approveRequest(r);
        vm.prank(bad);
        mkt.cancelRequest(r);                                                      // anyone, once it has lapsed
        vm.expectRevert(LombardMarketV2.Closed.selector);
        mkt.cancelRequest(r);
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.Closed.selector);
        mkt.approveRequest(r);
        vm.prank(borrower);
        LombardVault(payable(vault)).withdraw(address(tsla), 1, borrower);
    }

    function test_collateral_withdrawals_refuse_every_wrong_hand_signature_and_level() public {
        uint256 id = _open();
        uint64 dl = uint64(block.timestamp + 600);
        bytes memory sig = _wsig(id, address(tsla), 1e18, 6000, 900, dl);
        vm.prank(bad);
        vm.expectRevert(NO);
        mkt.withdrawCollateral(id, address(tsla), 1e18, borrower, 6000, 900, dl, sig);
        vm.startPrank(borrower);
        vm.expectRevert(NO);
        mkt.withdrawCollateral(id, address(tsla), 1e18, bad, 6000, 900, dl, sig);  // not a saved address
        vm.expectRevert(LombardMarketV2.BadSignature.selector);
        mkt.withdrawCollateral(id, address(tsla), 2e18, borrower, 6000, 900, dl, sig);
        mkt.withdrawCollateral(id, address(tsla), 1e18, borrower, 6000, 900, dl, sig);
        vm.expectRevert(LombardMarketV2.NonceUsed.selector);
        mkt.withdrawCollateral(id, address(tsla), 1e18, borrower, 6000, 900, dl, sig);
        sig = _wsig(id, address(tsla), 5e18, 6000, 901, dl);                       // would leave $1,400 for $1,500
        vm.expectRevert(LombardMarketV2.OverLtv.selector);
        mkt.withdrawCollateral(id, address(tsla), 5e18, borrower, 6000, 901, dl, sig);
        sig = _wsig(id, address(tsla), 1, 6500, 902, dl);                          // a ceiling at the call level
        vm.expectRevert(LombardMarketV2.OverLtv.selector);
        mkt.withdrawCollateral(id, address(tsla), 1, borrower, 6500, 902, dl, sig);
        vm.warp(dl + 1);
        vm.expectRevert(LombardMarketV2.Expired.selector);
        mkt.withdrawCollateral(id, address(tsla), 1, borrower, 6500, 902, dl, sig);
        vm.stopPrank();
    }

    function test_level_updates_need_the_risk_signature_and_sane_levels() public {
        uint256 id = _open();
        uint64 dl = uint64(block.timestamp + 600);
        LombardMarketV2.Levels memory lv = _lv(6600, 7600, 5600);
        bytes memory sig = _levels(id, 6600, 7600, 5600, 800, dl);
        vm.expectRevert(LombardMarketV2.BadSignature.selector);
        mkt.updateLevels(id, _lv(6700, 7600, 5600), 800, dl, sig);
        mkt.updateLevels(id, lv, 800, dl, sig);
        assertEq(mkt.levelsNow(id).callBps, 6600);                                 // looser: at once
        vm.expectRevert(LombardMarketV2.NonceUsed.selector);
        mkt.updateLevels(id, lv, 800, dl, sig);
        ++dl;
        sig = _levels(id, 7600, 7600, 5600, 801, dl);
        vm.expectRevert(LombardMarketV2.BadLevels.selector);
        mkt.updateLevels(id, _lv(7600, 7600, 5600), 801, dl, sig);
        ++dl;
        sig = _levels(id, 6000, 7000, 5000, 802, dl);
        mkt.updateLevels(id, _lv(6000, 7000, 5000), 802, dl, sig);
        assertEq(mkt.levelsNow(id).liquidationBps, 7600);                          // tighter: after the cure window
        vm.warp(block.timestamp + 1 days);
        assertEq(mkt.levelsNow(id).liquidationBps, 7000);
        vm.expectRevert(LombardMarketV2.Expired.selector);
        mkt.updateLevels(id, lv, 803, dl, sig);
        vm.expectRevert();
        mkt.updateLevels(99, lv, 803, dl, sig);
    }

    function test_calls_and_sales_only_by_the_keeper_and_only_when_due() public {
        uint256 id = _open();
        vm.prank(bad);
        vm.expectRevert(NO);
        mkt.marginCall(id);
        vm.startPrank(keeper);
        vm.expectRevert(LombardMarketV2.NotLiquidatable.selector);
        mkt.marginCall(id);
        vm.expectRevert(LombardMarketV2.NotLiquidatable.selector);
        mkt.liquidate(id, address(tsla), 1e18, aTsla, "");
        vm.expectRevert(NO);
        mkt.liquidate(id, address(tsla), 0, aTsla, "");
        vm.expectRevert(NO);
        mkt.liquidate(id, address(wbtc), 1, aTsla, "");                            // not this loan's collateral
        vm.expectRevert(NO);
        mkt.liquidate(id, address(tsla), 1e18, ISwapAdapter(bad), "");             // not a listed route
        vm.expectRevert(LombardMarketV2.TooMuch.selector);
        mkt.liquidate(id, address(tsla), 11e18, aTsla, "");
        vm.stopPrank();
        vm.prank(bad);
        vm.expectRevert(NO);
        mkt.liquidate(id, address(tsla), 1e18, aTsla, "");
        oTsla.set(182e24);                                                         // 82%
        vm.prank(keeper);
        vm.expectRevert(LombardMarketV2.TooMuch.selector);
        mkt.liquidate(id, address(tsla), 10e18, aTsla, "");                        // more than the target needs
        ThiefAdapter thief = new ThiefAdapter();
        vm.prank(owner);
        mkt.setAdapter(address(thief), true);
        vm.prank(keeper);
        vm.expectRevert(LombardMarketV2.TooMuch.selector);
        mkt.liquidate(id, address(tsla), 1e18, thief, "");                         // pays under the floor
        vm.startPrank(keeper);
        mkt.marginCall(id);
        vm.expectRevert(NO);
        mkt.marginCall(id);                                                        // one call at a time
        oTsla.setAt(182e24, block.timestamp - 3601);
        vm.expectRevert(LombardMarketV2.NotLiquidatable.selector);                // an old price counts for half as much again
        mkt.liquidate(id, address(tsla), 1e18, aTsla, "");
        oTsla.setAt(100e24, block.timestamp - 3601);
        vm.expectRevert(LombardMarketV2.StaleOracle.selector);                    // and is never one to sell at
        mkt.liquidate(id, address(tsla), 1e18, aTsla, "");
        vm.stopPrank();
    }

    function test_nothing_waits_for_a_lender_that_is_owed_nothing() public {
        vm.expectRevert(LombardMarketV2.TooMuch.selector);
        mkt.claim(lender, IERC20(address(usdc)));
    }

    // ---------------------------------------------------------------- the vault and the factory

    function test_the_vault_refuses_strangers_and_unsaved_addresses() public {
        vm.prank(borrower);
        LombardVault v = LombardVault(payable(factory.create(borrower)));
        MarketParams memory p = MarketParams(address(usdc), address(tsla), address(1), address(1), 1);
        bytes4 no = LombardVault.NotOwner.selector;
        vm.startPrank(bad);
        vm.expectRevert(no);
        v.setWithdrawalAddress(bad, true);
        vm.expectRevert(no);
        v.withdraw(address(tsla), 1, bad);
        vm.expectRevert(no);
        v.withdrawNative(1, payable(bad));
        vm.expectRevert(no);
        v.bridge(bad, address(tsla), 1, bad, "");
        vm.expectRevert(no);
        v.transferOwnership(bad);
        vm.expectRevert(no);
        v.acceptOwnership();
        vm.expectRevert(LombardVault.NotMarket.selector);
        v.release(address(tsla), 1, bad);
        vm.expectRevert();
        v.initialize(bad, bad);
        vm.stopPrank();
        bytes4 venue = LombardVault.NotAVenue.selector;
        vm.startPrank(borrower);
        vm.expectRevert(LombardVault.NotAWithdrawalAddress.selector);
        v.withdraw(address(tsla), 1, bad);
        vm.expectRevert(LombardVault.NotAWithdrawalAddress.selector);
        v.withdrawNative(1, payable(bad));
        vm.expectRevert(LombardVault.NotABridge.selector);
        v.bridge(bad, address(tsla), 1, borrower, "");
        vm.expectRevert(venue);
        v.morphoBorrow(bad, p, 1, borrower);
        vm.expectRevert(venue);
        v.morphoRepay(bad, p, 1, 0);
        vm.expectRevert(venue);
        v.morphoWithdrawCollateral(bad, p, 1);
        vm.expectRevert(venue);
        v.aaveSupply(bad, address(tsla), 1);
        vm.expectRevert(venue);
        v.aaveBorrow(bad, address(tsla), 1, borrower);
        vm.expectRevert(venue);
        v.aaveRepay(bad, address(tsla), 1);
        vm.expectRevert(venue);
        v.aaveWithdraw(bad, address(tsla), 1);
        vm.stopPrank();
        vm.etch(bad, hex"00");
        vm.prank(owner);
        factory.setBridgeAdapter(bad, true);
        vm.warp(block.timestamp + 2 days);
        vm.prank(borrower);
        vm.expectRevert(LombardVault.NotAWithdrawalAddress.selector);
        v.bridge(bad, address(tsla), 1, address(0xDEAD), "");
        assertEq(v.wrapNative(), 0);
    }

    function test_native_coin_leaves_by_unwrapping_and_a_refusing_receiver_reverts() public {
        WrappedNative w = new WrappedNative("Wrapped Ether", "WETH");
        vm.prank(owner);
        factory.setWrappedNative(address(w));
        vm.prank(borrower);
        LombardVault v = LombardVault(payable(factory.create(borrower)));
        vm.deal(address(v), 2 ether);
        assertEq(v.wrapNative(), 2 ether);
        vm.deal(address(v), 1 ether);
        vm.startPrank(borrower);
        v.withdrawNative(2 ether, payable(borrower));                              // 1 as it is, 1 unwrapped
        assertEq(borrower.balance, 2 ether);
        address nope = address(new NoCoin());
        v.setWithdrawalAddress(nope, true);
        vm.expectRevert("native transfer failed");
        v.withdrawNative(1 ether, payable(nope));
        vm.stopPrank();
    }

    function test_the_factory_refuses_strangers_and_second_settings() public {
        bytes4 no = VaultFactory.AdminOnly.selector;
        vm.startPrank(bad);
        vm.expectRevert(no);
        factory.setMarket(bad);
        vm.expectRevert(no);
        factory.setWrappedNative(bad);
        vm.expectRevert(no);
        factory.proposeImplementation(bad);
        vm.expectRevert(no);
        factory.setBridgeAdapter(bad, true);
        vm.expectRevert(no);
        factory.transferAdmin(bad);
        vm.expectRevert(VaultFactory.NotReady.selector);
        factory.activateImplementation();
        vm.stopPrank();
        vm.startPrank(owner);
        vm.expectRevert(VaultFactory.AlreadySet.selector);
        factory.setMarket(bad);
        vm.expectRevert(VaultFactory.AlreadySet.selector);
        factory.setWrappedNative(address(0));
        vm.expectRevert(VaultFactory.NoImplementation.selector);
        factory.proposeImplementation(bad);
        VaultFactory empty = new VaultFactory(owner);
        vm.stopPrank();
        vm.prank(borrower);
        vm.expectRevert(VaultFactory.NotReady.selector);
        empty.create(borrower);
    }

    function test_the_pushed_price_is_set_only_by_its_updater_or_owner() public {
        PushOracle o = new PushOracle(owner, keeper, "X");
        vm.prank(bad);
        vm.expectRevert(PushOracle.NotUpdater.selector);
        o.set(1);
        vm.prank(keeper);
        vm.expectRevert(PushOracle.BadPrice.selector);
        o.set(2);                                                                  // the first price is the owner's
        vm.startPrank(owner);
        o.set(1000);
        vm.expectRevert(PushOracle.BadStep.selector);
        o.setMaxStep(2501);
        o.setMaxStep(1000);
        vm.stopPrank();
        vm.prank(keeper);
        o.set(1100);
        vm.prank(owner);
        o.setUpdater(bad);
        vm.prank(keeper);
        vm.expectRevert(PushOracle.NotUpdater.selector);
        o.set(3);
        (uint256 p,) = o.latest();
        assertEq(p, 1100);
    }
}
