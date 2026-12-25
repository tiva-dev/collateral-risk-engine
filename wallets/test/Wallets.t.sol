// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {WalletHub} from "../src/WalletHub.sol";
import {TivaWallet} from "../src/TivaWallet.sol";
import {ConnectedWallets} from "../src/ConnectedWallets.sol";
import {RouterAdapter} from "../src/RouterAdapter.sol";
import {Sale, SignedPrice, IWalletHub} from "../src/Interfaces.sol";
import {Token, Wrapped, Feed, Router, BadAdapter} from "./Mocks.sol";

contract Base is Test {
    address constant ADMIN = address(0xAD);
    address constant OP = address(0x09);
    address constant GUARD = address(0x6A);
    uint256 constant PRICE_KEY = 0x9911;
    uint256 constant USER_KEY = 0xB0B;
    address user = vm.addr(USER_KEY);
    uint256 constant PARTNER_KEY = 0xCAFE;
    address partner = vm.addr(PARTNER_KEY);

    WalletHub hub;
    Token usdc;
    Token wiki;                    // a memecoin with no price feed: $0.002
    Wrapped weth;
    Feed ethFeed;
    Router router;
    RouterAdapter via;
    address master;
    TivaWallet wallet;
    ConnectedWallets con;
    uint256 constant WIKI = 0.002e6 * 1e36 / 1e18;
    uint256 constant ETH = 4_000e6 * 1e36 / 1e18;

    function setUp() public virtual {
        vm.warp(1_800_000_000);
        usdc = new Token("USDC", 6);
        wiki = new Token("WIKICAT", 18);
        weth = new Wrapped();
        ethFeed = new Feed();
        ethFeed.set(ETH, block.timestamp);
        router = new Router(usdc);
        address[] memory rs = new address[](1);
        rs[0] = address(router);
        via = new RouterAdapter(rs);
        hub = new WalletHub(ADMIN);
        vm.startPrank(ADMIN);
        hub.setUp(address(usdc), address(weth), address(new TivaWallet()));
        hub.setOperator(OP, true);
        hub.setPriceSigner(vm.addr(PRICE_KEY), true);
        hub.setAdapter(address(via), true);
        hub.setAsset(address(weth), ethFeed, 1 hours, 100);
        master = hub.walletOf(ADMIN, "master");
        hub.setDestination(master, true);                  // before it opens, so at once
        con = new ConnectedWallets(IWalletHub(address(hub)));
        hub.setSeller(address(con), true);
        hub.open(GUARD, OP, master);
        hub.create(ADMIN, "master");
        vm.stopPrank();
        vm.prank(OP);
        wallet = TivaWallet(payable(hub.create(user, "main")));
    }

    function _quote(address token, uint256 price, uint256 at, uint256 key) internal view returns (SignedPrice memory q) {
        (, string memory n, string memory v, uint256 c, address a,,) = hub.eip712Domain();
        bytes32 d = keccak256(abi.encode(keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                                         keccak256(bytes(n)), keccak256(bytes(v)), c, a));
        bytes32 h = keccak256(abi.encode(hub.PRICE_TYPEHASH(), token, price, uint64(at)));
        (uint8 sv, bytes32 r, bytes32 s) = vm.sign(key, keccak256(abi.encodePacked(hex"1901", d, h)));
        q = SignedPrice(price, uint64(at), abi.encodePacked(r, s, sv));
    }

    function _sale(Token t, uint256 amount, uint256 price, address adapter) internal view returns (Sale[] memory s) {
        s = new Sale[](1);
        s[0] = Sale(address(t), amount, 0, adapter,
                    abi.encode(address(router), abi.encodeCall(Router.swap, (t, amount, price, adapter))),
                    _quote(address(t), price, block.timestamp, PRICE_KEY));
    }

    function _none() internal pure returns (Sale[] memory s) {}

    function _transferSig(TivaWallet w, uint256 key, address token, uint256 amount, address to, uint256 nonce, uint256 deadline)
        internal view returns (bytes memory)
    {
        bytes32 h = keccak256(abi.encode(w.TRANSFER_TYPEHASH(), token, amount, to, nonce, deadline));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(key, keccak256(abi.encodePacked(hex"1901", w.domainSeparator(), h)));
        return abi.encodePacked(r, s, v);
    }
}

contract WalletsTest is Base {
    // ---------------------------------------------------------------- debits

    function test_a_debit_takes_usdc_to_the_master_once() public {
        usdc.mint(address(wallet), 100e6);
        vm.startPrank(OP);
        wallet.debit("tap1", master, 60e6, _none());
        vm.expectRevert(TivaWallet.AlreadyDone.selector);
        wallet.debit("tap1", master, 1e6, _none());
        wallet.debit("tap2", master, 40e6, _none());       // all of it, with no limit
        vm.stopPrank();
        assertEq(usdc.balanceOf(master), 100e6);
    }

    function test_a_memecoin_with_no_feed_pays_and_only_what_is_needed_is_sold() public {
        usdc.mint(address(wallet), 5e6);
        wiki.mint(address(wallet), 1_000_000e18);          // $2,000
        Sale[] memory s = _sale(wiki, 10_100e18, WIKI, address(via));
        vm.prank(OP);
        wallet.debit("tap", master, 25e6, s);
        assertEq(usdc.balanceOf(master), 25e6);
        assertEq(wiki.balanceOf(address(wallet)), 989_900e18);
        assertEq(usdc.balanceOf(address(wallet)), 0.2e6, "the change stays the user's");
    }

    function test_the_native_coin_is_wrapped_and_sold_at_the_feeds_price() public {
        vm.deal(address(wallet), 1 ether);
        Sale[] memory s = _sale(weth, 0.01 ether, ETH, address(via));
        vm.prank(OP);
        wallet.debit("tap", master, 40e6, s);
        assertEq(address(wallet).balance, 0.99 ether);
        assertEq(usdc.balanceOf(master), 40e6);
    }

    function test_unsold_tokens_come_back() public {
        wiki.mint(address(wallet), 10_000e18);
        router.set(0, 9_800);                              // the route takes 98%
        Sale[] memory s = _sale(wiki, 10_000e18, WIKI, address(via));
        vm.prank(OP);
        wallet.debit("tap", master, 19e6, s);
        assertEq(wiki.balanceOf(address(wallet)), 200e18);
        assertEq(wiki.balanceOf(address(via)), 0);
    }

    function test_only_the_operator_and_only_to_a_listed_destination() public {
        usdc.mint(address(wallet), 100e6);
        vm.expectRevert(TivaWallet.NotOperator.selector);
        vm.prank(user);
        wallet.debit("x", master, 1e6, _none());
        vm.expectRevert(TivaWallet.BadDestination.selector);
        vm.prank(OP);
        wallet.debit("x", OP, 1e6, _none());
        vm.expectRevert(TivaWallet.BadValue.selector);
        vm.prank(OP);
        wallet.debit("x", master, 0, _none());
    }

    function test_a_stolen_owner_key_cannot_redirect_money_the_same_day() public {
        usdc.mint(address(wallet), 100e6);
        vm.startPrank(ADMIN);
        hub.setDestination(address(0xBAD), true);
        hub.setOperator(address(0xBAD), true);
        vm.stopPrank();
        vm.startPrank(address(0xBAD));
        vm.expectRevert(TivaWallet.NotOperator.selector);
        wallet.debit("x", address(0xBAD), 100e6, _none());
        vm.stopPrank();
        vm.startPrank(OP);
        vm.expectRevert(TivaWallet.BadDestination.selector);
        wallet.debit("x", address(0xBAD), 100e6, _none());
        vm.stopPrank();
        vm.warp(block.timestamp + 2 days);
        vm.prank(OP);
        wallet.debit("x", address(0xBAD), 1e6, _none());   // the delay is what gives time to react
    }

    /// The whole of it: the thief has the owner key and does everything it can in the first minute.
    function test_a_stolen_owner_key_locks_nobody_out_and_the_guardian_takes_it_all_back() public {
        address bad = address(0xBAD);
        usdc.mint(address(wallet), 100e6);
        vm.startPrank(ADMIN);
        hub.setOperator(OP, false);
        hub.setDestination(master, false);
        hub.setOperator(bad, true);
        hub.setDestination(bad, true);
        hub.transferOwnership(address(0xBAD3));
        hub.proposeGuardian(address(0xBAD2));              // another of the thief's: no key has two roles
        hub.proposeImplementation(address(usdc));
        hub.setDailyLossLimit(1e30);
        vm.stopPrank();
        vm.startPrank(bad);
        vm.expectRevert(WalletHub.NotReady.selector);
        hub.acceptOwnership();
        vm.stopPrank();
        vm.prank(OP);
        wallet.debit("safe", master, 60e6, _none());       // Tiva goes on, and can bring money to safety
        vm.expectRevert(WalletHub.NotGuardian.selector);
        vm.prank(ADMIN);
        hub.removeOperator(OP);
        vm.startPrank(GUARD);
        hub.keepOperator(OP);
        hub.keepDestination(master);
        hub.removeOperator(bad);
        hub.removeDestination(bad);
        hub.dropNewOwner();
        hub.dropImplementation();
        hub.dropDailyLossLimit();
        vm.expectRevert(WalletHub.NotListed.selector);
        hub.keepOperator(bad);                             // it can't add anyone
        vm.stopPrank();
        vm.warp(block.timestamp + 6 days);
        vm.startPrank(bad);
        vm.expectRevert(WalletHub.NotReady.selector);
        hub.acceptOwnership();
        vm.expectRevert(WalletHub.NotReady.selector);
        hub.activateGuardian();
        vm.expectRevert(WalletHub.NotReady.selector);
        hub.activateImplementation();
        vm.expectRevert(TivaWallet.NotOperator.selector);
        wallet.debit("x", bad, 1, _none());
        vm.stopPrank();
        vm.prank(OP);
        wallet.debit("safe2", master, 40e6, _none());
        vm.warp(block.timestamp + 1 days);
        hub.activateGuardian();                            // the one thing the guardian can't stop, or a stolen guardian key would rule
        assertEq(hub.guardian(), address(0xBAD2));
    }

    function test_the_guardian_only_takes_away() public {
        vm.startPrank(GUARD);
        vm.expectRevert();
        hub.setOperator(GUARD, true);
        vm.expectRevert(TivaWallet.NotOperator.selector);
        wallet.debit("x", master, 1, _none());
        hub.removePriceSigner(vm.addr(PRICE_KEY));
        hub.removeAdapter(address(via));
        hub.stopAsset(address(weth));
        vm.stopPrank();
        assertFalse(hub.priceSigner(vm.addr(PRICE_KEY)) || hub.adapter(address(via)));
        vm.prank(ADMIN);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.proposeGuardian(ADMIN);
    }

    /// A stolen guardian key takes everything off. The owner puts it back, and it stays.
    function test_a_stolen_guardian_key_locks_nobody_out() public {
        address p = vm.addr(PRICE_KEY);
        wiki.mint(address(wallet), 1_000_000e18);
        usdc.mint(address(wallet), 100e6);
        vm.startPrank(GUARD);
        for (uint256 i; i < 2; ++i) {                      // twice, to wipe the trace
            hub.removeOperator(OP);
            hub.removeDestination(master);
            hub.removePriceSigner(p);
            hub.removeAdapter(address(via));
            hub.removeSeller(address(con));
        }
        hub.stopAsset(address(wiki));
        vm.stopPrank();
        vm.expectRevert(TivaWallet.NotOperator.selector);
        vm.prank(OP);
        wallet.debit("x", master, 1e6, _none());
        vm.startPrank(ADMIN);
        hub.proposeGuardian(address(0xBEEF));
        hub.setOperator(OP, true);
        hub.setDestination(master, true);
        hub.setPriceSigner(p, true);
        hub.setAdapter(address(via), true);
        hub.setSeller(address(con), true);
        hub.resumeAsset(address(wiki));
        vm.stopPrank();
        vm.startPrank(GUARD);
        vm.expectRevert(WalletHub.NotAllowed.selector);
        hub.removeOperator(OP);
        vm.expectRevert(WalletHub.NotAllowed.selector);
        hub.removeDestination(master);
        vm.expectRevert(WalletHub.NotAllowed.selector);
        hub.stopAsset(address(wiki));
        vm.stopPrank();
        Sale[] memory s = _sale(wiki, 5_100e18, WIKI, address(via));
        vm.prank(OP);
        wallet.debit("x", master, 110e6, s);
        vm.warp(vm.getBlockTimestamp() + 7 days);
        hub.activateGuardian();
        vm.prank(GUARD);
        vm.expectRevert(WalletHub.NotGuardian.selector);
        hub.removeOperator(OP);
    }

    /// After a false alarm the same guardian can still act at once when the key is really stolen.
    function test_a_false_alarm_does_not_disarm_the_guardian() public {
        vm.prank(GUARD);
        hub.removeOperator(OP);
        vm.prank(ADMIN);
        hub.setOperator(OP, true);
        assertTrue(hub.operator(OP));
        vm.warp(vm.getBlockTimestamp() + 1 days);
        vm.prank(GUARD);
        hub.removeOperator(OP);                            // no other guardian waits
        assertFalse(hub.operator(OP));
        vm.warp(vm.getBlockTimestamp() + 3 days);
        vm.prank(ADMIN);
        hub.setOperator(OP, true);                         // too late to come back at once
        assertFalse(hub.operator(OP));
    }

    /// The thief queues a dead feed for every asset. The guardian drops each, and sales go on.
    function test_a_waiting_asset_change_can_be_dropped_without_stopping_its_sales() public {
        weth.mint(address(wallet), 1e18);
        Feed dead = new Feed();
        vm.startPrank(ADMIN);
        hub.setAsset(address(weth), dead, 1 hours, 100);
        for (uint160 i = 1; i < 10; ++i) hub.setAsset(address(0x9000 + i), dead, 1 hours, 100);
        vm.expectRevert(WalletHub.TooMany.selector);
        hub.setAsset(address(wiki), dead, 1 hours, 100);
        vm.stopPrank();
        vm.prank(GUARD);
        hub.dropAsset(address(weth));
        vm.prank(ADMIN);
        vm.expectRevert(WalletHub.BadValue.selector);      // nothing to resume, and no shield to be had from it
        hub.resumeAsset(address(weth));
        vm.warp(vm.getBlockTimestamp() + 3 days);
        ethFeed.set(ETH, block.timestamp);
        Sale[] memory s = _sale(weth, 0.01e18, ETH, address(via));
        vm.prank(OP);
        wallet.debit("x", master, 39e6, s);
    }

    /// Only what had proved itself comes back at once: not what a thief with the owner's key added.
    function test_what_the_guardian_took_off_early_waits_again() public {
        address bad = address(0xBAD);
        vm.prank(ADMIN);
        hub.setOperator(bad, true);
        vm.warp(vm.getBlockTimestamp() + 3 days);
        assertTrue(hub.operator(bad));
        vm.prank(GUARD);
        hub.removeOperator(bad);
        vm.prank(ADMIN);
        hub.setOperator(bad, true);
        assertFalse(hub.operator(bad));
        vm.warp(vm.getBlockTimestamp() + 33 days);
        vm.prank(GUARD);
        hub.removeOperator(bad);
        vm.prank(ADMIN);
        hub.setOperator(bad, true);
        assertTrue(hub.operator(bad));
    }

    /// The owner's key alone stops no sales: every way to do that waits, and the guardian can end the wait.
    function test_a_stolen_owner_key_cannot_stop_sales() public {
        address p = vm.addr(PRICE_KEY);
        wiki.mint(address(wallet), 1_000_000e18);
        router.set(1, 10_000);                             // an honest route, a hundredth of a percent under the price
        vm.startPrank(ADMIN);
        hub.setDailyLossLimit(0);
        hub.setAdapter(address(via), false);
        hub.setPriceSigner(p, false);
        vm.expectRevert(WalletHub.NotGuardian.selector);
        hub.stopAsset(address(wiki));
        vm.stopPrank();
        Sale[] memory s = _sale(wiki, 10_100e18, WIKI, address(via));
        vm.prank(OP);
        wallet.debit("a", master, 20e6, s);
        vm.startPrank(GUARD);
        hub.dropDailyLossLimit();
        hub.keepAdapter(address(via));
        hub.keepPriceSigner(p);
        hub.keepSeller(address(con));
        vm.stopPrank();
        vm.warp(vm.getBlockTimestamp() + 3 days);
        s = _sale(wiki, 10_100e18, WIKI, address(via));
        vm.prank(OP);
        wallet.debit("b", master, 20e6, s);
    }

    /// Owner, guardian, operator and price signer are four keys, whatever the order in which they are set.
    function test_no_key_has_two_roles() public {
        address p = vm.addr(PRICE_KEY);
        vm.startPrank(ADMIN);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.setOperator(ADMIN, true);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.setPriceSigner(ADMIN, true);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.transferOwnership(OP);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.setOperator(GUARD, true);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.setPriceSigner(GUARD, true);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.proposeGuardian(OP);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.proposeGuardian(p);
        hub.transferOwnership(partner);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.proposeGuardian(partner);
        hub.proposeGuardian(address(0xBEEF));
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.transferOwnership(address(0xBEEF));
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.setOperator(address(0xBEEF), true);
        vm.stopPrank();
    }

    /// What a guardian must look at in a day is bounded.
    function test_only_so_many_additions_in_a_day() public {
        vm.startPrank(ADMIN);
        for (uint160 i = 1; i <= 10; ++i) {
            if (i % 2 == 0) hub.setOperator(address(0x1000 + i), true);
            else hub.setDestination(address(0x1000 + i), true);
        }
        vm.expectRevert(WalletHub.TooMany.selector);
        hub.setDestination(address(0x2000), true);
        hub.setOperator(OP, true);                         // on the list already
        vm.warp(vm.getBlockTimestamp() + 1 days);
        hub.setDestination(address(0x2000), true);
        vm.stopPrank();
    }

    function test_ownership_is_handed_over_before_opening_or_waits() public {
        WalletHub h = new WalletHub(ADMIN);
        address impl = address(new TivaWallet());
        vm.startPrank(ADMIN);
        h.setUp(address(usdc), address(weth), impl);
        h.setOperator(OP, true);
        h.setDestination(master, true);
        h.transferOwnership(partner);
        vm.expectRevert(WalletHub.NotReady.selector);
        h.open(GUARD, OP, master);
        vm.stopPrank();
        vm.startPrank(partner);
        h.acceptOwnership();
        vm.expectRevert(WalletHub.SameKey.selector);
        h.open(OP, OP, master);
        h.open(GUARD, OP, master);
        vm.stopPrank();
    }

    function test_a_removal_by_the_owner_waits_and_a_new_owner_waits_longer() public {
        vm.startPrank(ADMIN);
        hub.setOperator(OP, false);
        hub.transferOwnership(partner);
        vm.stopPrank();
        assertTrue(hub.operator(OP));
        vm.warp(vm.getBlockTimestamp() + 2 days);
        assertFalse(hub.operator(OP));
        vm.expectRevert(WalletHub.NotReady.selector);
        vm.prank(partner);
        hub.acceptOwnership();
        vm.warp(vm.getBlockTimestamp() + 2 days);
        vm.prank(partner);
        hub.acceptOwnership();
        assertEq(hub.owner(), partner);
        vm.prank(partner);
        hub.setOperator(OP, true);                         // back on the list only after the delay
        assertFalse(hub.operator(OP));
    }

    function test_nobody_makes_a_wallet_before_the_lists_are_in() public {
        WalletHub h = new WalletHub(ADMIN);
        address impl = address(new TivaWallet());
        vm.startPrank(ADMIN);
        h.setUp(address(usdc), address(weth), impl);
        vm.stopPrank();
        vm.prank(user);
        vm.expectRevert(WalletHub.NotReady.selector);
        h.create(user, "x");
        vm.startPrank(ADMIN);
        vm.expectRevert(WalletHub.BadValue.selector);
        h.open(GUARD, OP, master);
        h.setOperator(OP, true);
        h.setDestination(master, true);
        vm.expectRevert(WalletHub.BadValue.selector);
        h.open(ADMIN, OP, master);
        h.open(GUARD, OP, master);
        vm.expectRevert(WalletHub.NotReady.selector);
        h.open(GUARD, OP, master);
        vm.stopPrank();
        vm.prank(user);
        h.create(user, "x");
    }

    /// A stolen operator key sells customers' assets at the floor, again and again, through its own pool.
    function test_what_sales_may_lose_in_a_day_is_limited() public {
        vm.prank(ADMIN);
        hub.setDailyLossLimit(5_000e6);                    // half: at once
        assertEq(hub.dailyLossLimit(), 5_000e6);
        vm.prank(ADMIN);
        hub.setDailyLossLimit(2_500e6);                    // half of that: not
        assertEq(hub.dailyLossLimit(), 5_000e6);
        vm.prank(ADMIN);
        hub.setDailyLossLimit(1e6);
        assertEq(hub.dailyLossLimit(), 5_000e6);
        vm.warp(block.timestamp + 2 days);
        wiki.mint(address(wallet), 1_000_000e18);
        router.set(0, 9_600);
        uint256 n;
        for (uint256 i; i < 40; ++i) {
            Sale[] memory s = _sale(wiki, 5_000e18, WIKI, address(via));      // $10 of it, for $9.60
            vm.prank(OP);
            (bool ok,) = address(wallet).call(abi.encodeCall(wallet.debit, (bytes32(i + 1), master, 9e6, s)));
            if (ok) ++n;
        }
        assertLt(hub.lostToday(), 1e6 + 1);
        assertGt(n, 0);
        assertLt(n, 5);
        usdc.mint(address(wallet), 50e6);
        vm.prank(OP);
        wallet.debit("usdc", master, 50e6, _none());       // payments from USDC go on
        vm.warp(block.timestamp + 1 days);
        Sale[] memory s2 = _sale(wiki, 5_000e18, WIKI, address(via));
        uint256 have = usdc.balanceOf(address(wallet));
        vm.prank(OP);
        wallet.debit("tomorrow", master, have + 9e6, s2);
        vm.prank(ADMIN);
        hub.setDailyLossLimit(5e6);                        // also after the delay
        assertEq(hub.dailyLossLimit(), 1e6);
        vm.expectRevert(WalletHub.NotAllowed.selector);
        hub.countLoss(1, 0);
    }

    function test_a_gift_to_the_adapter_neither_counts_nor_blocks() public {
        wiki.mint(address(wallet), 1_000_000e18);
        usdc.mint(address(via), 1_000e6);
        Sale[] memory s = _sale(wiki, 12_600e18, WIKI, address(via));
        vm.prank(OP);
        wallet.debit("tap", master, 25e6, s);
        assertEq(usdc.balanceOf(master), 25e6);
        assertEq(usdc.balanceOf(address(via)), 1_000e6);
    }

    // ---------------------------------------------------------------- sales can't be cheap

    function test_a_sale_under_the_floor_is_refused() public {
        wiki.mint(address(wallet), 20_000e18);
        router.set(501, 10_000);                           // 5.01% worse than the price; 5% is the most
        Sale[] memory s = _sale(wiki, 15_000e18, WIKI, address(via));
        vm.expectRevert(TivaWallet.SoldTooLittle.selector);
        vm.prank(OP);
        wallet.debit("x", master, 27e6, s);
        router.set(500, 10_000);
        vm.prank(OP);
        wallet.debit("x", master, 27e6, s);
    }

    function test_selling_more_than_the_payment_needs_is_refused() public {
        wiki.mint(address(wallet), 1_000_000e18);
        Sale[] memory s = _sale(wiki, 20_000e18, WIKI, address(via));          // $40 for a $10 payment
        vm.expectRevert(TivaWallet.SoldTooMuch.selector);
        vm.prank(OP);
        wallet.debit("x", master, 10e6, s);
        usdc.mint(address(wallet), 10e6);                  // enough arrived in the meantime: nothing is sold
        vm.prank(OP);
        wallet.debit("x", master, 10e6, s);
        assertEq(wiki.balanceOf(address(wallet)), 1_000_000e18);
    }

    function test_a_signed_price_must_be_fresh_and_from_the_price_key() public {
        wiki.mint(address(wallet), 10_000e18);
        Sale[] memory s = _sale(wiki, 5_000e18, WIKI, address(via));
        vm.startPrank(OP);
        s[0].quote = _quote(address(wiki), WIKI, block.timestamp - 121, PRICE_KEY);
        vm.expectRevert(WalletHub.BadPrice.selector);
        wallet.debit("x", master, 10e6, s);
        s[0].quote = _quote(address(wiki), WIKI, block.timestamp + 16, PRICE_KEY);
        vm.expectRevert(WalletHub.BadPrice.selector);
        wallet.debit("x", master, 10e6, s);
        s[0].quote = _quote(address(wiki), WIKI, block.timestamp, USER_KEY);
        vm.expectRevert(WalletHub.BadPrice.selector);
        wallet.debit("x", master, 10e6, s);
        s[0].quote = _quote(address(weth), WIKI, block.timestamp, PRICE_KEY);  // another token's price
        vm.expectRevert(WalletHub.BadPrice.selector);
        wallet.debit("x", master, 10e6, s);
        s[0].quote = _quote(address(wiki), WIKI, block.timestamp, PRICE_KEY);
        s[0].quote.price = 1;                                                  // altered after signing
        vm.expectRevert(WalletHub.BadPrice.selector);
        wallet.debit("x", master, 10e6, s);
        vm.stopPrank();
    }

    function test_an_asset_with_a_feed_ignores_a_signed_price() public {
        weth.mint(address(wallet), 1 ether);
        Sale[] memory s = _sale(weth, 0.01 ether, ETH / 2, address(via));      // the price key says half
        vm.expectRevert(TivaWallet.SoldTooLittle.selector);
        vm.prank(OP);
        wallet.debit("x", master, 20e6, s);
        vm.warp(block.timestamp + 1 hours + 1);
        s = _sale(weth, 0.01 ether, ETH, address(via));
        vm.expectRevert(WalletHub.BadPrice.selector);                          // the feed is old
        vm.prank(OP);
        wallet.debit("x", master, 40e6, s);
    }

    function test_the_price_key_can_never_be_an_operator() public {
        vm.startPrank(ADMIN);
        address p = vm.addr(PRICE_KEY);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.setOperator(p, true);
        vm.expectRevert(WalletHub.SameKey.selector);
        hub.setPriceSigner(OP, true);
        vm.stopPrank();
    }

    function test_an_unlisted_adapter_or_router_is_refused_and_a_thieving_one_reverts() public {
        wiki.mint(address(wallet), 10_000e18);
        BadAdapter bad = new BadAdapter();
        Sale[] memory s = _sale(wiki, 5_000e18, WIKI, address(bad));
        vm.expectRevert(WalletHub.NotListed.selector);
        vm.prank(OP);
        wallet.debit("x", master, 10e6, s);
        vm.prank(ADMIN);
        hub.setAdapter(address(bad), true);
        vm.warp(block.timestamp + 2 days);
        s = _sale(wiki, 5_000e18, WIKI, address(bad));
        vm.expectRevert(TivaWallet.SoldTooLittle.selector);
        vm.prank(OP);
        wallet.debit("x", master, 10e6, s);
        s = _sale(wiki, 5_000e18, WIKI, address(via));
        s[0].data = abi.encode(address(wiki), abi.encodeCall(wiki.approve, (OP, type(uint256).max)));
        vm.expectRevert(RouterAdapter.NotListed.selector);
        vm.prank(OP);
        wallet.debit("x", master, 10e6, s);
    }

    function test_a_sale_cannot_call_back_into_the_wallet() public {
        BadAdapter bad = new BadAdapter();
        vm.prank(ADMIN);
        hub.setAdapter(address(bad), true);
        vm.warp(block.timestamp + 2 days);
        vm.prank(OP);
        TivaWallet child = TivaWallet(payable(hub.createChild(address(wallet), "c", true)));
        wiki.mint(address(child), 10_000e18);
        bad.aim(address(child), abi.encodeCall(TivaWallet.toParent, (address(wiki), 1e18)));
        vm.mockCall(address(hub), abi.encodeCall(hub.operator, (address(bad))), abi.encode(true));     // even an operator
        Sale[] memory s = _sale(wiki, 5_000e18, WIKI, address(bad));
        vm.mockCall(address(hub), abi.encodeWithSelector(WalletHub.floorFor.selector), abi.encode(uint256(0), uint256(0)));
        usdc.mint(address(child), 9e6);
        usdc.mint(address(bad), 1e6);                      // it pays, so the debit goes through
        vm.prank(OP);
        child.debit("x", master, 10e6, s);
        assertTrue(bad.called());
        assertEq(wiki.balanceOf(address(wallet)), 0);
        assertFalse(bad.callbackWorked());
    }

    function test_a_token_that_taxes_transfers_can_still_be_sold_within_its_limit() public {
        wiki.mint(address(wallet), 10_000e18);
        wiki.setTax(100);
        Sale[] memory s = _sale(wiki, 5_000e18, WIKI, address(via));
        s[0].data = abi.encode(address(router), abi.encodeCall(Router.swap, (wiki, 4_950e18, WIKI, address(via))));
        vm.prank(OP);
        wallet.debit("x", master, 9.6e6, s);
    }

    // ---------------------------------------------------------------- the owner's money out

    function test_the_owner_signs_and_tiva_submits() public {
        usdc.mint(address(wallet), 100e6);
        uint256 dl = 1_800_000_060;
        bytes memory sig = _transferSig(wallet, USER_KEY, address(usdc), 30e6, address(0xF), 7, dl);
        vm.expectRevert(TivaWallet.NotOperator.selector);  // not without Tiva: a debit may be on its way
        vm.prank(user);
        wallet.transferOut(address(usdc), 30e6, address(0xF), 7, dl, sig);
        vm.startPrank(OP);
        vm.expectRevert(TivaWallet.BadSignature.selector); // nor Tiva alone
        wallet.transferOut(address(usdc), 31e6, address(0xF), 7, dl, sig);
        wallet.transferOut(address(usdc), 30e6, address(0xF), 7, dl, sig);
        vm.expectRevert(TivaWallet.AlreadyDone.selector);
        wallet.transferOut(address(usdc), 30e6, address(0xF), 7, dl, sig);
        bytes memory all = _transferSig(wallet, USER_KEY, address(usdc), type(uint256).max, address(0xF), 8, dl);
        wallet.transferOut(address(usdc), type(uint256).max, address(0xF), 8, dl, all);
        bytes memory late = _transferSig(wallet, USER_KEY, address(usdc), 1, address(0xF), 9, dl);
        vm.warp(dl + 1);
        vm.expectRevert(TivaWallet.Expired.selector);
        wallet.transferOut(address(usdc), 1, address(0xF), 9, dl, late);
        vm.stopPrank();
        assertEq(usdc.balanceOf(address(0xF)), 100e6);
    }

    function test_a_signature_for_one_wallet_or_network_is_no_good_at_another() public {
        vm.prank(OP);
        TivaWallet other = TivaWallet(payable(hub.create(user, "second")));
        usdc.mint(address(other), 100e6);
        uint256 dl = block.timestamp + 60;
        bytes memory sig = _transferSig(wallet, USER_KEY, address(usdc), 30e6, address(0xF), 1, dl);
        vm.expectRevert(TivaWallet.BadSignature.selector);
        vm.prank(OP);
        other.transferOut(address(usdc), 30e6, address(0xF), 1, dl, sig);
        usdc.mint(address(wallet), 100e6);
        vm.chainId(999);
        vm.expectRevert(TivaWallet.BadSignature.selector);
        vm.prank(OP);
        wallet.transferOut(address(usdc), 30e6, address(0xF), 1, dl, sig);
    }

    // ---------------------------------------------------------------- treasuries and children

    function test_children_sweep_into_the_treasury_and_only_there() public {
        vm.startPrank(OP);
        TivaWallet treasury = TivaWallet(payable(hub.create(partner, "treasury")));
        address at = hub.childOf(address(treasury), "customer-1", true);
        usdc.mint(at, 50e6);                               // before it exists
        TivaWallet child = TivaWallet(payable(hub.createChild(address(treasury), "customer-1", true)));
        vm.stopPrank();
        assertEq(address(child), at);
        assertEq(child.owner(), partner);
        vm.deal(address(child), 1 ether);
        vm.expectRevert(TivaWallet.NotOperator.selector);  // nobody else: a payment may be on its way
        child.toParent(address(usdc), type(uint256).max);
        vm.startPrank(OP);
        child.toParent(address(usdc), type(uint256).max);
        child.toParent(address(0), 0.4 ether);
        vm.expectRevert(TivaWallet.BadValue.selector);
        child.toParent(address(usdc), type(uint256).max);
        vm.stopPrank();
        assertEq(usdc.balanceOf(address(treasury)), 50e6);
        assertEq(address(treasury).balance, 0.4 ether);
        vm.prank(OP);
        treasury.debit("invoice", master, 50e6, _none());
        assertEq(usdc.balanceOf(master), 50e6);
    }

    function test_a_child_that_holds_its_balance_settles_only_when_told() public {
        vm.startPrank(OP);
        TivaWallet treasury = TivaWallet(payable(hub.create(partner, "treasury")));
        TivaWallet child = TivaWallet(payable(hub.createChild(address(treasury), "customer-1", false)));
        vm.stopPrank();
        usdc.mint(address(child), 50e6);
        vm.expectRevert(TivaWallet.NotOperator.selector);
        child.toParent(address(usdc), 1);
        vm.expectRevert(TivaWallet.NotOperator.selector);  // nor by the partner: a payment may be on its way
        vm.prank(partner);
        child.toParent(address(usdc), 5e6);
        vm.prank(OP);
        child.toParent(address(usdc), 25e6);
        vm.prank(OP);
        child.debit("tap", master, 25e6, _none());         // Tiva can debit a child directly too
        assertEq(usdc.balanceOf(address(treasury)), 25e6);
        vm.expectRevert(TivaWallet.NotAllowed.selector);
        vm.prank(OP);
        treasury.toParent(address(usdc), 1);
    }

    function test_who_may_create_and_what() public {
        vm.expectRevert(WalletHub.NotAllowed.selector);
        hub.create(partner, "treasury");
        vm.prank(partner);                                 // the owner, without Tiva
        address t = hub.create(partner, "treasury");
        vm.expectRevert(WalletHub.NotAllowed.selector);
        hub.createChild(t, "c", true);
        vm.startPrank(OP);
        address c = hub.createChild(t, "c", true);
        vm.expectRevert(WalletHub.BadValue.selector);      // two levels only
        hub.createChild(c, "cc", true);
        vm.expectRevert(WalletHub.BadValue.selector);
        hub.createChild(address(usdc), "c", true);
        vm.expectRevert();                                 // once
        hub.create(partner, "treasury");
        vm.stopPrank();
        assertTrue(hub.childOf(t, "c", true) != hub.childOf(t, "c", false));
    }

    function test_nobody_takes_over_a_wallet_or_the_implementation() public {
        vm.expectRevert(TivaWallet.AlreadyInitialized.selector);
        wallet.initialize(address(this), address(0), false);
        TivaWallet impl = TivaWallet(payable(hub.implementation()));
        vm.expectRevert(TivaWallet.AlreadyInitialized.selector);
        impl.initialize(address(this), address(0), false);
    }

    function test_the_hub_address_and_so_every_wallet_is_the_same_on_every_network() public {
        bytes memory init = abi.encodePacked(type(WalletHub).creationCode, abi.encode(ADMIN));
        address a = address(new WalletHub{salt: "tiva"}(ADMIN));
        assertEq(a, vm.computeCreate2Address("tiva", keccak256(init), address(this)));
        address w = WalletHub(a).walletOf(user, "main");
        vm.chainId(10);
        assertEq(w, WalletHub(a).walletOf(user, "main"));
    }

    function test_new_code_is_only_for_new_wallets_and_waits_a_week() public {
        address v2 = address(new TivaWallet());
        vm.prank(ADMIN);
        hub.proposeImplementation(v2);
        vm.expectRevert(WalletHub.NotReady.selector);
        hub.activateImplementation();
        vm.warp(block.timestamp + 7 days);
        hub.activateImplementation();
        assertEq(hub.implementation(), v2);
        vm.expectRevert(WalletHub.NotAllowed.selector);
        vm.prank(ADMIN);
        hub.renounceOwnership();
    }

    /// Whatever the sale, the wallet never ends poorer than the payment plus the loss limit.
    function testFuzz_the_most_a_debit_can_cost(uint256 tokens, uint256 had, uint256 amount, uint256 skim) public {
        tokens = bound(tokens, 1e18, 1_000_000e18);
        had = bound(had, 0, 100e6);
        amount = bound(amount, 1, 2_100e6);
        router.set(bound(skim, 0, 2_000), 10_000);
        wiki.mint(address(wallet), 1_000_000e18);
        usdc.mint(address(wallet), had);
        uint256 before = had + uint256(1_000_000e18) * WIKI / 1e36;
        Sale[] memory s = _sale(wiki, tokens, WIKI, address(via));
        vm.prank(OP);
        try wallet.debit("x", master, amount, s) {
            uint256 left = usdc.balanceOf(address(wallet)) + wiki.balanceOf(address(wallet)) * WIKI / 1e36;
            uint256 sold = tokens * WIKI / 1e36;
            assertLe(before - left, amount + sold * 500 / 10_000 + 2);
            assertEq(usdc.balanceOf(master), amount);
        } catch {
            assertEq(usdc.balanceOf(address(wallet)), had);
            assertEq(usdc.balanceOf(master), 0);
        }
    }

    /// The fuzz test above is only worth something if honest sales go through.
    function test_an_honest_sale_of_any_size_goes_through() public {
        wiki.mint(address(wallet), 1_000_000e18);
        for (uint256 i = 1; i <= 100; i *= 10) {
            Sale[] memory s = _sale(wiki, i * 1_010e18, WIKI, address(via));
            vm.prank(OP);
            wallet.debit(bytes32(i), master, i * 2e6, s);
        }
        assertEq(usdc.balanceOf(master), 222e6);
    }
}

/// A worthless token whose transfer runs something else in the middle of a route.
contract EvilToken is Token("EVIL", 18) {
    address target;
    bytes data;
    function aim(address t, bytes calldata d) external { (target, data) = (t, d); }
    function poke() external { (bool ok,) = target.call(data); require(ok); }
}

/// An honest router whose route the thief chose: the token goes to the thief's pool, and nothing useful comes back.
contract EvilRoute {
    function swap(Token token, uint256 amount, address thief, EvilToken evil) external {
        token.transferFrom(msg.sender, thief, amount);
        evil.poke();
    }
}

/// The agents' audit of 25 December 2026: each finding on these contracts, which must now be refused.
contract AuditTest is Base {
    address constant THIEF = address(0xBAD);

    function _route() internal returns (EvilRoute r, RouterAdapter a) {
        r = new EvilRoute();
        address[] memory rs = new address[](1);
        rs[0] = address(r);
        a = new RouterAdapter(rs);
        vm.prank(ADMIN);
        hub.setAdapter(address(a), true);
        vm.warp(block.timestamp + 2 days);
        ethFeed.set(ETH, block.timestamp);
    }

    function test_money_swept_in_during_a_sale_is_not_its_proceeds() public {
        (EvilRoute r, RouterAdapter a) = _route();
        vm.startPrank(OP);
        TivaWallet treasury = TivaWallet(payable(hub.create(partner, "treasury")));
        TivaWallet child = TivaWallet(payable(hub.createChild(address(treasury), "c", true)));
        vm.stopPrank();
        weth.mint(address(treasury), 10e18);
        usdc.mint(address(child), 39_700e6);
        EvilToken evil = new EvilToken();
        evil.aim(address(child), abi.encodeCall(TivaWallet.toParent, (address(usdc), type(uint256).max)));
        vm.mockCall(address(hub), abi.encodeCall(hub.operator, (address(evil))), abi.encode(true));
        Sale[] memory s = new Sale[](1);
        s[0] = Sale(address(weth), 10e18, 0, address(a),
                    abi.encode(address(r), abi.encodeCall(EvilRoute.swap, (weth, 10e18, THIEF, evil))), SignedPrice(0, 0, ""));
        vm.expectRevert(TivaWallet.SoldTooLittle.selector);
        vm.prank(OP);
        treasury.debit("x", master, 39_700e6, s);
        assertEq(weth.balanceOf(THIEF), 0);
    }

    function test_a_stolen_owner_key_cannot_sell_assets_cheaply_the_same_day() public {
        weth.mint(address(wallet), 25e18);
        Feed bad = new Feed();
        bad.set(1, block.timestamp);
        vm.startPrank(ADMIN);
        hub.setAsset(address(weth), bad, 1 hours, 3000);
        hub.setPriceSigner(THIEF, true);
        vm.stopPrank();
        assertFalse(hub.priceSigner(THIEF));
        Sale[] memory s = _sale(weth, 0.02e18, 1, address(via));
        vm.expectRevert(TivaWallet.SoldTooLittle.selector);      // still at the old feed's price
        vm.prank(OP);
        wallet.debit("x", master, 1, s);
        vm.warp(block.timestamp + 2 days);
        (WalletHub.Asset memory now_,) = hub.asset(address(weth));
        assertEq(address(now_.oracle), address(bad));
        assertTrue(hub.priceSigner(THIEF));
    }

    function test_sales_of_an_asset_stop_at_once_and_start_again_after_the_delay() public {
        weth.mint(address(wallet), 1e18);
        Sale[] memory s = _sale(weth, 0.01e18, ETH, address(via));
        vm.expectRevert(WalletHub.NotGuardian.selector);
        hub.stopAsset(address(weth));
        vm.prank(GUARD);
        hub.stopAsset(address(weth));
        vm.expectRevert(WalletHub.NotListed.selector);
        vm.prank(OP);
        wallet.debit("x", master, 40e6, s);
        vm.prank(ADMIN);
        hub.setAsset(address(weth), ethFeed, 1 hours, 100);
        vm.expectRevert(WalletHub.NotListed.selector);
        vm.prank(OP);
        wallet.debit("x", master, 40e6, s);
        vm.warp(block.timestamp + 2 days);
        ethFeed.set(ETH, block.timestamp);
        vm.prank(OP);
        wallet.debit("x", master, 40e6, s);
    }

    function test_a_small_gift_does_not_make_a_payment_fail() public {
        wiki.mint(address(wallet), 1_000_000e18);
        Sale[] memory s = _sale(wiki, 12_600e18, WIKI, address(via));          // $25.20 for a $25 payment
        usdc.mint(address(wallet), 24e6);
        vm.prank(OP);
        wallet.debit("x", master, 25e6, s);
        assertEq(usdc.balanceOf(master), 25e6);
    }

    function test_the_owner_can_void_a_transfer_they_signed() public {
        usdc.mint(address(wallet), 100e6);
        bytes memory sig = _transferSig(wallet, USER_KEY, address(usdc), 30e6, address(0xF), 7, block.timestamp + 60);
        vm.expectRevert(TivaWallet.NotAllowed.selector);
        wallet.voidTransfer(7);
        vm.prank(user);
        wallet.voidTransfer(7);
        vm.expectRevert(TivaWallet.AlreadyDone.selector);
        vm.prank(OP);
        wallet.transferOut(address(usdc), 30e6, address(0xF), 7, block.timestamp + 60, sig);
        vm.expectRevert(TivaWallet.AlreadyDone.selector);
        vm.prank(user);
        wallet.voidTransfer(7);
        assertTrue(wallet.voided(7));                      // told apart from one that was sent
        sig = _transferSig(wallet, USER_KEY, address(usdc), 30e6, address(0xF), 8, block.timestamp + 60);
        vm.prank(OP);
        wallet.transferOut(address(usdc), 30e6, address(0xF), 8, block.timestamp + 60, sig);
        assertTrue(wallet.usedNonce(8) && !wallet.voided(8));
    }

    function test_a_sweeping_child_also_pays_debits_and_signed_transfers() public {
        vm.startPrank(OP);
        TivaWallet treasury = TivaWallet(payable(hub.create(partner, "treasury")));
        TivaWallet child = TivaWallet(payable(hub.createChild(address(treasury), "c", true)));
        usdc.mint(address(child), 10e6);
        child.debit("x", master, 4e6, _none());
        bytes memory sig = _transferSig(child, PARTNER_KEY, address(usdc), 6e6, address(0xF), 1, block.timestamp + 60);
        child.transferOut(address(usdc), 6e6, address(0xF), 1, block.timestamp + 60, sig);
        vm.stopPrank();
    }
}

contract ConnectedWalletsTest is Base {
    function setUp() public override {
        super.setUp();
        usdc.mint(user, 100e6);
        wiki.mint(user, 100_000e18);
        vm.startPrank(user);
        usdc.approve(address(con), type(uint256).max);
        wiki.approve(address(con), type(uint256).max);
        vm.stopPrank();
    }

    function _connect(uint128 limit, uint64 nonce) internal {
        (, string memory n, string memory v, uint256 c, address a,,) = con.eip712Domain();
        bytes32 d = keccak256(abi.encode(keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                                         keccak256(bytes(n)), keccak256(bytes(v)), c, a));
        uint256 dl = block.timestamp + 60;
        bytes32 h = keccak256(abi.encode(con.CONNECT_TYPEHASH(), user, uint256(limit), uint256(nonce), dl));
        (uint8 sv, bytes32 r, bytes32 s) = vm.sign(USER_KEY, keccak256(abi.encodePacked(hex"1901", d, h)));
        con.connect(user, limit, nonce, dl, abi.encodePacked(r, s, sv));
    }

    function test_an_approval_alone_is_not_enough() public {
        vm.expectRevert(ConnectedWallets.OverLimit.selector);
        vm.prank(OP);
        con.debit("x", user, master, 1e6, 1e6, _none());
    }

    function test_the_tap_takes_usdc_then_sells_and_returns_the_change() public {
        _connect(500e6, 1);
        vm.prank(OP);
        con.debit("a", user, master, 30e6, 30e6, _none());
        assertEq(usdc.balanceOf(master), 30e6);
        Sale[] memory s = _sale(wiki, 5_100e18, WIKI, address(via));
        vm.prank(OP);
        con.debit("b", user, master, 80e6, 70e6, s);
        assertEq(usdc.balanceOf(master), 110e6);
        assertEq(usdc.balanceOf(user), 0.2e6);
        assertEq(usdc.balanceOf(address(con)), 0);
        vm.expectRevert(ConnectedWallets.AlreadyDone.selector);
        vm.prank(OP);
        con.debit("a", user, master, 1e6, 0, _none());
    }

    function test_the_daily_limit_a_moved_balance_and_disconnecting() public {
        _connect(50e6, 1);
        vm.prank(OP);
        con.debit("a", user, master, 50e6, 50e6, _none());
        vm.expectRevert(ConnectedWallets.OverLimit.selector);
        vm.prank(OP);
        con.debit("b", user, master, 1, 1, _none());
        vm.warp(block.timestamp + 1 days);
        vm.prank(user);
        usdc.transfer(address(0xF), 50e6);                 // the money moved: the payment just fails
        vm.expectRevert();
        vm.prank(OP);
        con.debit("b", user, master, 1e6, 1e6, _none());
        usdc.mint(user, 10e6);
        vm.prank(user);
        con.disconnect(5);
        vm.expectRevert(ConnectedWallets.OverLimit.selector);
        vm.prank(OP);
        con.debit("b", user, master, 1e6, 1e6, _none());
        vm.expectRevert(ConnectedWallets.BadValue.selector);
        this.connectAgain(5);
        _connect(10e6, 6);
    }

    function connectAgain(uint64 nonce) external {
        _connect(10e6, nonce);
    }

    function test_only_tiva_and_only_to_a_listed_destination_and_never_short() public {
        _connect(500e6, 1);
        vm.expectRevert(ConnectedWallets.NotOperator.selector);
        con.debit("x", user, master, 1e6, 1e6, _none());
        vm.startPrank(OP);
        vm.expectRevert(ConnectedWallets.BadDestination.selector);
        con.debit("x", user, OP, 1e6, 1e6, _none());
        usdc.mint(address(con), 5e6);                      // money left here by mistake can't fill a gap
        vm.expectRevert(ConnectedWallets.Short.selector);
        con.debit("x", user, master, 5e6, 1e6, _none());
        router.set(600, 10_000);
        Sale[] memory s = _sale(wiki, 5_000e18, WIKI, address(via));
        vm.expectRevert(ConnectedWallets.SoldTooLittle.selector);
        con.debit("x", user, master, 9e6, 0, s);
        vm.stopPrank();
    }

    function test_the_daily_limit_bounds_what_is_sold_too() public {
        _connect(10e6, 1);
        Sale[] memory s = _sale(wiki, 100_000e18, WIKI, address(via));         // everything, for a millionth of a dollar
        vm.startPrank(OP);
        vm.expectRevert(ConnectedWallets.SoldTooMuch.selector);
        con.debit("x", user, master, 1, 0, s);
        router.set(500, 10_000);                                               // each small sale loses its 5%
        uint256 before = wiki.balanceOf(user) * WIKI / 1e36 + usdc.balanceOf(user);
        s = _sale(wiki, 500e18, WIKI, address(via));                           // $1
        uint256 n;
        for (uint256 i = 1; i < 400; ++i) {
            try con.debit(bytes32(i), user, master, 1, 0, s) { ++n; } catch { break; }
        }
        vm.stopPrank();
        assertGt(n, 100);
        assertLe(before - wiki.balanceOf(user) * WIKI / 1e36 - usdc.balanceOf(user), 10e6);
    }

    /// Sales for connected users count against the same day's limit as those of the wallets.
    function test_the_hubs_loss_limit_covers_connected_wallets() public {
        vm.prank(ADMIN);
        hub.setDailyLossLimit(1e6);
        vm.warp(block.timestamp + 2 days);
        _connect(500e6, 1);
        router.set(400, 10_000);
        Sale[] memory s = _sale(wiki, 5_000e18, WIKI, address(via));           // $10, for $9.60
        vm.startPrank(OP);
        con.debit("a", user, master, 9e6, 0, s);
        con.debit("b", user, master, 9e6, 0, s);
        assertEq(hub.lostToday(), 0.8e6);
        vm.expectRevert(WalletHub.LossLimit.selector);
        con.debit("c", user, master, 9e6, 0, s);
        vm.stopPrank();
        vm.prank(GUARD);
        hub.removeSeller(address(con));
        vm.warp(block.timestamp + 1 days);
        s = _sale(wiki, 5_000e18, WIKI, address(via));
        vm.expectRevert(WalletHub.NotAllowed.selector);
        vm.prank(OP);
        con.debit("d", user, master, 9e6, 0, s);
    }

    function test_nothing_is_sold_when_usdc_covers_the_payment() public {
        _connect(500e6, 1);
        Sale[] memory s = _sale(wiki, 500e18, WIKI, address(via));
        vm.prank(OP);
        con.debit("x", user, master, 30e6, 30e6, s);
        assertEq(wiki.balanceOf(user), 100_000e18);
    }
}
