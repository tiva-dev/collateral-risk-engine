// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Base} from "./Wallets.t.sol";
import {WalletHub} from "../src/WalletHub.sol";
import {TivaWallet} from "../src/TivaWallet.sol";
import {ConnectedWallets} from "../src/ConnectedWallets.sol";
import {RouterAdapter} from "../src/RouterAdapter.sol";
import {IPriceOracle, Sale} from "../src/Interfaces.sol";

/// Rules that no other test would miss (the agents' third review, 25 Dec 2026).
contract RulesTest is Base {
    address constant NEW = address(0x4E3);

    function _until(address who) internal view returns (uint64 u) { (, u,) = hub.operators(who); }
    function _fromOf(address who) internal view returns (uint64 f) { (f,,) = hub.operators(who); }

    function test_a_loss_limit_waits_and_the_guardian_can_drop_it() public {
        uint256 was = hub.dailyLossLimit();
        vm.prank(ADMIN);
        hub.setDailyLossLimit(1e30);
        vm.warp(vm.getBlockTimestamp() + 1 days);
        vm.prank(address(wallet));
        vm.expectRevert(WalletHub.LossLimit.selector);
        hub.countLoss(was + 1, 0);
        vm.prank(GUARD);
        hub.dropDailyLossLimit();
        vm.warp(vm.getBlockTimestamp() + 5 days);
        vm.prank(address(wallet));
        vm.expectRevert(WalletHub.LossLimit.selector);
        hub.countLoss(was + 1, 0);
        vm.prank(ADMIN);
        hub.setDailyLossLimit(2 * was);
        vm.warp(vm.getBlockTimestamp() + 2 days);
        vm.prank(address(wallet));
        hub.countLoss(was + 1, 0);
        vm.prank(GUARD);
        hub.dropDailyLossLimit();                          // in effect already: it stays
        assertEq(hub.dailyLossLimit(), 2 * was);
    }

    function test_the_dates_of_the_lists() public {
        uint256 t = vm.getBlockTimestamp();
        vm.startPrank(ADMIN);
        hub.setOperator(NEW, true);
        vm.warp(t + 1 days);
        hub.setOperator(NEW, true);                        // again: the first date stands
        assertEq(_fromOf(NEW), t + 2 days);
        hub.setOperator(NEW, false);                       // it never worked: gone at once
        assertEq(_fromOf(NEW), 0);
        hub.setOperator(OP, false);
        vm.warp(t + 2 days);
        hub.setOperator(OP, false);
        assertEq(_until(OP), t + 3 days);                  // a second removal doesn't put off the first
        hub.setAdapter(address(new RouterAdapter(new address[](1))), true);
        vm.stopPrank();
        vm.startPrank(GUARD);
        hub.removeDestination(master);
        assertFalse(hub.destination(master));
        vm.expectRevert(WalletHub.NotListed.selector);
        hub.keepDestination(master);
        vm.stopPrank();
    }

    function test_a_new_sale_route_waits() public {
        address a = address(new RouterAdapter(new address[](1)));
        vm.prank(ADMIN);
        hub.setAdapter(a, true);
        assertFalse(hub.adapter(a));
        vm.warp(vm.getBlockTimestamp() + 2 days);
        assertTrue(hub.adapter(a));
        vm.prank(ADMIN);
        vm.expectRevert(WalletHub.BadValue.selector);
        hub.setAdapter(NEW, true);                         // no code there
    }

    function test_who_drops_new_code_and_what_an_asset_may_say() public {
        vm.prank(user);
        vm.expectRevert(WalletHub.NotAllowed.selector);
        hub.dropImplementation();
        vm.startPrank(ADMIN);
        vm.expectRevert(WalletHub.BadValue.selector);
        hub.setAsset(address(wiki), IPriceOracle(address(0)), 0, 3_001);
        vm.expectRevert(WalletHub.BadValue.selector);
        hub.setAsset(address(wiki), ethFeed, 0, 100);
        vm.expectRevert(WalletHub.BadValue.selector);
        hub.setAsset(address(usdc), ethFeed, 1 hours, 100);
        vm.stopPrank();
    }

    function test_prices_that_cannot_be() public {
        weth.mint(address(wallet), 1e18);
        wiki.mint(address(wallet), 1_000_000e18);
        ethFeed.set(ETH, block.timestamp + 1);
        vm.startPrank(OP);
        Sale[] memory s = _sale(weth, 0.01e18, ETH, address(via));
        vm.expectRevert(WalletHub.BadPrice.selector);      // from the future
        wallet.debit("a", master, 30e6, s);
        s = _sale(wiki, 5_000e18, 0, address(via));
        vm.expectRevert(WalletHub.BadPrice.selector);
        wallet.debit("a", master, 9e6, s);
        s = _sale(wiki, 5_000e18, WIKI, address(via));
        s[0].minOut = 11e6;                                // the operator's own minimum, above the floor
        vm.expectRevert(TivaWallet.SoldTooLittle.selector);
        wallet.debit("a", master, 9e6, s);
        vm.stopPrank();
    }

    function test_a_debit_to_the_wallet_itself_is_refused_even_if_listed() public {
        usdc.mint(address(wallet), 10e6);
        vm.prank(ADMIN);
        hub.setDestination(address(wallet), true);
        vm.warp(vm.getBlockTimestamp() + 2 days);
        vm.prank(OP);
        vm.expectRevert(TivaWallet.BadDestination.selector);
        wallet.debit("a", address(wallet), 1e6, _none());
    }

    function test_a_connection_signed_long_ago_is_no_good() public {
        vm.expectRevert(ConnectedWallets.Expired.selector);
        con.connect(user, 1e6, 1, block.timestamp - 1, "");
    }

    /// Nothing the wallet or the connected-wallets contract used stays approved.
    function test_no_allowance_is_left_behind() public {
        wiki.mint(address(wallet), 10_000e18);
        router.set(0, 9_800);
        Sale[] memory s = _sale(wiki, 10_000e18, WIKI, address(via));
        vm.prank(OP);
        wallet.debit("tap", master, 19e6, s);
        assertEq(wiki.allowance(address(wallet), address(via)), 0);
        assertEq(wiki.allowance(address(via), address(router)), 0);
    }
}
