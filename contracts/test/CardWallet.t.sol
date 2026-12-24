// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {Vm} from "forge-std/Vm.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";
import {CardProgram} from "../src/cards/CardProgram.sol";
import {CardWallet} from "../src/cards/CardWallet.sol";
import {CardFloat, IFloatProgram} from "../src/cards/CardFloat.sol";
import {ChainlinkPrice, IAggregatorV3} from "../src/cards/ChainlinkPrice.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {CctpAdapter, ITokenMessengerV2} from "../src/bridges/CctpAdapter.sol";
import {IBridgeAdapter} from "../src/v2/LombardVault.sol";
import {MockToken, MockOracle, MockAdapter, ThiefAdapter} from "./Mocks.sol";

contract BurnMessenger is ITokenMessengerV2 {
    bytes32 public recipient;

    function depositForBurn(uint256 a, uint32, bytes32 r, address token, bytes32, uint256, uint32) external {
        IERC20(token).transferFrom(msg.sender, address(this), a);
        recipient = r;
    }
}

contract MockFeed is IAggregatorV3 {
    int256 public answer;

    function set(int256 a) external { answer = a; }
    function decimals() external pure returns (uint8) { return 8; }
    function latestRoundData() external view returns (uint80, int256, uint256, uint256, uint80) {
        return (1, answer, 0, block.timestamp, 1);
    }
}

/// Tiva card wallets (24 Dec 2026): any asset, any network, USDC to one signed address at authorisation.
contract CardWalletTest is Test {
    address admin = address(0xAD);
    address op = address(0x0B);
    address anyone = address(0xA11);
    address visaWallet = address(0x715A);
    address out = address(0x0A7);
    uint256 key = 0xC0DE;
    address customer;

    CardProgram program;
    CardFloat fl;
    CardWallet w;
    MockToken usdc;
    WrappedNative weth;
    MockOracle oEth;
    MockAdapter pool;

    function setUp() public {
        vm.warp(1_800_000_000);
        customer = vm.addr(key);
        usdc = new MockToken("USDC", 6);
        weth = new WrappedNative("Wrapped Ether", "WETH");
        oEth = new MockOracle();
        oEth.set(3000e6 * 1e18);
        pool = new MockAdapter(oEth);
        program = _program(address(usdc));
        fl = new CardFloat(admin, IFloatProgram(address(program)), 1_000e6, 5_000e6);
        vm.prank(admin);
        program.setFloat(address(fl));
        w = CardWallet(payable(program.create(customer)));
    }

    function _program(address usd) internal returns (CardProgram p) {
        p = new CardProgram(admin);
        address impl = address(new CardWallet());
        vm.startPrank(admin);
        p.setUp(usd, address(weth), impl);
        p.setOperator(op, true);
        p.setAdapter(address(pool), true);
        p.setAsset(address(weth), IPriceOracle(address(oEth)), 1 hours, 100);
        vm.stopPrank();
    }

    function _termsSig(uint256 k, CardWallet wallet, address to, uint128 limit, uint64 nonce) internal view returns (bytes memory) {
        bytes32 h = keccak256(abi.encode(wallet.TERMS_TYPEHASH(), to, limit, nonce, uint64(block.timestamp + 600)));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(k, keccak256(abi.encodePacked("\x19\x01", wallet.domainSeparator(), h)));
        return abi.encodePacked(r, s, v);
    }

    function _on(uint128 limit) internal {
        bytes memory sig = _termsSig(key, w, visaWallet, limit, 1);
        vm.prank(op);
        w.setTerms(visaWallet, limit, 1, uint64(block.timestamp + 600), sig);
    }

    function _none() internal pure returns (CardWallet.Sale[] memory) {
        return new CardWallet.Sale[](0);
    }

    function _eth(uint256 amount, uint256 minOut) internal view returns (CardWallet.Sale[] memory s) {
        s = new CardWallet.Sale[](1);
        s[0] = CardWallet.Sale(address(weth), amount, minOut, address(pool), "");
    }

    // ---------------------------------------------------------------- addresses, terms

    function test_the_address_is_the_customers_before_and_after_it_is_deployed() public {
        address c = address(0xCAFE);
        address at = program.walletOf(c);
        usdc.mint(at, 5e6);                                 // a deposit can arrive first
        vm.prank(anyone);
        assertEq(program.create(c), at);
        assertEq(CardWallet(payable(at)).customer(), c);
        assertTrue(program.isWallet(at));
        vm.expectRevert();
        program.create(c);
        vm.expectRevert();
        CardWallet(payable(at)).initialize(anyone);
    }

    function test_no_spending_before_the_customer_signs() public {
        usdc.mint(address(w), 100e6);
        vm.prank(op);
        vm.expectRevert(CardWallet.CardOff.selector);
        w.pay("a", 1e6, _none());
    }

    function test_terms_need_the_customers_signature_and_an_operator_and_a_new_nonce() public {
        uint64 dl = uint64(block.timestamp + 600);
        bytes memory bad = _termsSig(0xBAD, w, visaWallet, 100e6, 1);
        vm.prank(op);
        vm.expectRevert(CardWallet.BadSignature.selector);
        w.setTerms(visaWallet, 100e6, 1, dl, bad);
        bytes memory good = _termsSig(key, w, visaWallet, 100e6, 1);
        vm.expectRevert(CardWallet.NotOperator.selector);
        w.setTerms(visaWallet, 100e6, 1, dl, good);
        vm.startPrank(op);
        vm.expectRevert(CardWallet.BadSignature.selector);
        w.setTerms(address(0xBAD), 100e6, 1, dl, good);     // not the address that was signed
        w.setTerms(visaWallet, 100e6, 1, dl, good);
        vm.expectRevert(CardWallet.BadTerms.selector);
        w.setTerms(visaWallet, 100e6, 1, dl, good);         // once
        vm.warp(dl + 1);
        vm.expectRevert(CardWallet.Expired.selector);
        w.setTerms(visaWallet, 100e6, 2, dl, good);
        vm.stopPrank();
    }

    function test_one_signature_turns_the_card_on_on_every_network() public {
        bytes memory sig = _termsSig(key, w, visaWallet, 100e6, 1);
        vm.chainId(10);
        vm.prank(op);
        w.setTerms(visaWallet, 100e6, 1, uint64(block.timestamp + 600), sig);
        assertEq(w.payTo(), visaWallet);
    }

    // ---------------------------------------------------------------- payments

    function test_usdc_goes_straight_to_the_cardholders_wallet_once() public {
        _on(100e6);
        usdc.mint(address(w), 60e6);
        vm.startPrank(op);
        w.pay("a", 25e6, _none());
        assertEq(usdc.balanceOf(visaWallet), 25e6);
        vm.expectRevert(CardWallet.AlreadyPaid.selector);
        w.pay("a", 25e6, _none());
        vm.stopPrank();
        vm.prank(anyone);
        vm.expectRevert(CardWallet.NotOperator.selector);
        w.pay("b", 1e6, _none());
    }

    function test_eth_sent_as_eth_tops_up_the_usdc_in_the_same_transaction() public {
        _on(500e6);
        usdc.mint(address(w), 40e6);
        vm.deal(address(w), 1 ether);
        vm.prank(op);
        w.pay("a", 100e6, _eth(0.0202 ether, 60e6));        // $60.60 of ETH for the $60 missing
        assertEq(usdc.balanceOf(visaWallet), 100e6);
        assertEq(usdc.balanceOf(address(w)), 0.6e6);        // the change stays the customer's
        assertEq(weth.balanceOf(address(w)), 1 ether - 0.0202 ether);
    }

    function test_nothing_is_sold_while_usdc_covers_it_nor_more_than_needed() public {
        _on(500e6);
        usdc.mint(address(w), 100e6);
        vm.deal(address(w), 1 ether);
        vm.startPrank(op);
        vm.expectRevert(CardWallet.SoldTooMuch.selector);
        w.pay("a", 100e6, _eth(0.01 ether, 0));
        vm.expectRevert(CardWallet.SoldTooMuch.selector);
        w.pay("a", 101e6, _eth(0.1 ether, 0));              // $300 of ETH for $1
        vm.stopPrank();
    }

    function test_a_sale_never_goes_below_the_oracle_floor_or_on_an_old_price() public {
        _on(500e6);
        vm.deal(address(w), 1 ether);
        pool.setHaircut(101);                               // 1.01%: past the 1% the asset allows
        vm.startPrank(op);
        vm.expectRevert(CardWallet.TooLittle.selector);
        w.pay("a", 29e6, _eth(0.01 ether, 0));
        pool.setHaircut(0);
        vm.warp(block.timestamp + 1 hours + 1);
        vm.expectRevert(CardWallet.BadPrice.selector);
        w.pay("a", 29e6, _eth(0.01 ether, 0));
        oEth.set(0);
        vm.expectRevert(CardWallet.BadPrice.selector);
        w.pay("a", 29e6, _eth(0.01 ether, 0));
        vm.stopPrank();
    }

    function test_only_listed_assets_and_adapters() public {
        _on(500e6);
        vm.deal(address(w), 1 ether);
        ThiefAdapter thief = new ThiefAdapter();
        CardWallet.Sale[] memory s = _eth(0.01 ether, 0);
        s[0].adapter = address(thief);
        vm.prank(op);
        vm.expectRevert(CardWallet.NotListed.selector);
        w.pay("a", 29e6, s);
        MockToken junk = new MockToken("JUNK", 18);
        junk.mint(address(w), 1e18);
        s[0] = CardWallet.Sale(address(junk), 1e18, 0, address(pool), "");
        vm.prank(op);
        vm.expectRevert(CardWallet.NotListed.selector);
        w.pay("a", 29e6, s);
        vm.prank(admin);
        program.setAdapter(address(thief), true);           // even a listed one that pays nothing
        s = _eth(0.01 ether, 0);
        s[0].adapter = address(thief);
        vm.prank(op);
        vm.expectRevert(CardWallet.TooLittle.selector);
        w.pay("a", 29e6, s);
        vm.expectRevert(CardProgram.NotAllowed.selector);   // the program sells only for its wallets
        program.sell(address(pool), address(weth), 1, 0, "");
    }

    function test_the_daily_limit_and_a_new_day() public {
        _on(100e6);
        usdc.mint(address(w), 500e6);
        vm.startPrank(op);
        w.pay("a", 70e6, _none());
        vm.expectRevert(CardWallet.OverLimit.selector);
        w.pay("b", 30e6 + 1, _none());
        w.pay("b", 30e6, _none());
        vm.expectRevert(CardWallet.OverLimit.selector);
        w.pay("c", 1, _none());
        vm.warp(block.timestamp + 1 days);
        w.pay("c", 100e6, _none());
        vm.stopPrank();
    }

    /// BNB Chain's USDC has 18 decimals: the signed limit still means dollars.
    function test_the_limit_is_in_dollars_whatever_the_decimals() public {
        MockToken usd18 = new MockToken("USDC", 18);
        CardProgram p = _program(address(usd18));
        CardWallet x = CardWallet(payable(p.create(customer)));
        bytes memory sig = _termsSig(key, x, visaWallet, 100e6, 1);
        usd18.mint(address(x), 500e18);
        vm.startPrank(op);
        x.setTerms(visaWallet, 100e6, 1, uint64(block.timestamp + 600), sig);
        vm.expectRevert(CardWallet.OverLimit.selector);
        x.pay("a", 100e18 + 1, _none());
        x.pay("a", 100e18, _none());
        vm.stopPrank();
        assertEq(usd18.balanceOf(visaWallet), 100e18);
    }

    function testFuzz_spending_never_passes_the_limit(uint128 limit, uint96[6] memory asks) public {
        limit = uint128(bound(limit, 1, 1_000_000e6));
        _on(limit);
        usdc.mint(address(w), 10_000_000e6);
        for (uint256 i; i < asks.length; ++i) {
            vm.prank(op);
            try w.pay(bytes32(i), bound(asks[i], 1, 1_000_000e6), _none()) {} catch {}
            assertLe(usdc.balanceOf(visaWallet), limit);
        }
    }

    // ---------------------------------------------------------------- another network: float now, asset after

    function test_the_float_pays_now_and_the_customers_eth_repays_it() public {
        _on(500e6);
        usdc.mint(address(fl), 1_000e6);
        vm.deal(address(w), 1 ether);
        vm.startPrank(op);
        fl.advance("a", address(w), 90e6);                  // the card network
        assertEq(usdc.balanceOf(visaWallet), 90e6);
        w.collect("a", 90e6, _eth(0.0303 ether, 0));        // the ETH's own network
        assertEq(usdc.balanceOf(address(fl)), 1_000e6);
        vm.expectRevert(CardFloat.AlreadyPaid.selector);
        fl.advance("a", address(w), 90e6);
        vm.stopPrank();
    }

    function test_the_float_pays_only_real_wallets_signed_addresses_within_its_caps() public {
        usdc.mint(address(fl), 100_000e6);
        vm.startPrank(op);
        vm.expectRevert(CardFloat.NotAllowed.selector);
        fl.advance("a", address(w), 1e6);                   // no terms signed yet
        vm.expectRevert(CardFloat.NotAllowed.selector);
        fl.advance("a", address(this), 1e6);
        vm.stopPrank();
        _on(500e6);
        vm.startPrank(op);
        vm.expectRevert(CardFloat.OverLimit.selector);
        fl.advance("a", address(w), 1_000e6 + 1);
        for (uint256 i; i < 5; ++i) fl.advance(bytes32(i + 1), address(w), 1_000e6);
        vm.expectRevert(CardFloat.OverLimit.selector);
        fl.advance("z", address(w), 1);
        vm.stopPrank();
        vm.expectRevert(CardFloat.NotOperator.selector);
        fl.advance("y", address(w), 1);
    }

    function test_the_float_goes_home_only() public {
        BurnMessenger m = new BurnMessenger();
        CctpAdapter cctp = new CctpAdapter(m, address(usdc));
        usdc.mint(address(fl), 100e6);
        bytes memory route = abi.encode(uint32(6), uint256(0), uint32(2000));
        vm.prank(op);
        vm.expectRevert(CardFloat.NotAllowed.selector);
        fl.rebalance(IBridgeAdapter(address(cctp)), 100e6, route);
        vm.startPrank(admin);
        fl.setHome(address(0x40E));
        fl.setBridgeAdapter(address(cctp), true);
        vm.stopPrank();
        vm.prank(op);
        fl.rebalance(IBridgeAdapter(address(cctp)), 100e6, route);
        assertEq(m.recipient(), bytes32(uint256(0x40E)));
        vm.prank(op);
        vm.expectRevert();
        fl.withdraw(IERC20(address(usdc)), 1, op);
    }

    // ---------------------------------------------------------------- the customer's way out

    function test_the_customer_takes_anything_out_without_tiva_after_the_delay() public {
        _on(100e6);
        usdc.mint(address(w), 100e6);
        vm.deal(address(w), 1 ether);
        vm.startPrank(customer);
        uint256 a = w.requestWithdrawal(address(usdc), 60e6, out);
        uint256 b = w.requestWithdrawal(address(0), 1 ether, out);
        vm.expectRevert(CardWallet.NotReady.selector);
        w.withdraw(a);
        vm.stopPrank();
        vm.prank(op);
        w.pay("a", 40e6, _none());                          // a payment approved before it still lands
        vm.warp(block.timestamp + 10 minutes);
        vm.startPrank(customer);
        w.withdraw(a);
        w.withdraw(b);
        vm.expectRevert(CardWallet.NotReady.selector);
        w.withdraw(a);
        vm.stopPrank();
        assertEq(usdc.balanceOf(out), 60e6);
        assertEq(out.balance, 1 ether);
        assertEq(w.withdrawalCount(), 2);
    }

    /// A request can't be kept ready for later, to be used the moment a card is approved.
    function test_a_withdrawal_request_lapses() public {
        usdc.mint(address(w), 100e6);
        vm.startPrank(customer);
        uint256 a = w.requestWithdrawal(address(usdc), 100e6, out);
        uint256 b = w.requestWithdrawal(address(usdc), 100e6, out);
        w.cancelWithdrawal(b);
        vm.warp(block.timestamp + 10 minutes);
        vm.expectRevert(CardWallet.NotReady.selector);
        w.withdraw(b);
        vm.warp(block.timestamp + 1 days + 1);
        vm.expectRevert(CardWallet.NotReady.selector);
        w.withdraw(a);
        vm.stopPrank();
    }

    function test_at_once_when_an_operator_countersigns_on_this_network_only() public {
        uint256 opKey = 0x0FF1CE;
        vm.chainId(31337);
        vm.prank(admin);
        program.setOperator(vm.addr(opKey), true);
        usdc.mint(address(w), 100e6);
        uint64 dl = uint64(block.timestamp + 60);
        bytes32 h = keccak256(abi.encode(w.RELEASE_TYPEHASH(), uint256(31337), address(usdc), 70e6, out, uint64(9), dl));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(opKey, keccak256(abi.encodePacked("\x19\x01", w.domainSeparator(), h)));
        bytes memory sig = abi.encodePacked(r, s, v);
        vm.prank(op);
        vm.expectRevert(CardWallet.NotCustomer.selector);
        w.withdrawNow(address(usdc), 70e6, out, 9, dl, sig);
        vm.startPrank(customer);
        vm.chainId(10);
        vm.expectRevert(CardWallet.BadSignature.selector);
        w.withdrawNow(address(usdc), 70e6, out, 9, dl, sig);
        vm.chainId(31337);                                  // a constant: the optimizer re-reads block.chainid
        w.withdrawNow(address(usdc), 70e6, out, 9, dl, sig);
        vm.expectRevert(CardWallet.BadSignature.selector);
        w.withdrawNow(address(usdc), 70e6, out, 9, dl, sig);
        vm.stopPrank();
        assertEq(usdc.balanceOf(out), 70e6);
    }

    function test_the_customer_stops_the_card_and_only_new_terms_restart_it() public {
        _on(100e6);
        usdc.mint(address(w), 100e6);
        vm.prank(customer);
        w.stopCard();
        vm.prank(op);
        w.pay("a", 1e6, _none());                           // approved before the stop takes hold
        vm.warp(block.timestamp + 10 minutes);
        vm.prank(op);
        vm.expectRevert(CardWallet.CardOff.selector);
        w.pay("b", 1e6, _none());
        bytes memory sig = _termsSig(key, w, visaWallet, 50e6, 2);
        vm.startPrank(op);
        w.setTerms(visaWallet, 50e6, 2, uint64(block.timestamp + 600), sig);
        w.pay("b", 1e6, _none());
        vm.stopPrank();
    }

    function test_the_wallet_moves_to_a_new_key_in_two_steps() public {
        vm.prank(customer);
        w.transferCustomer(anyone);
        vm.expectRevert(CardWallet.NotCustomer.selector);
        w.acceptCustomer();
        vm.prank(anyone);
        w.acceptCustomer();
        assertEq(w.customer(), anyone);
        vm.prank(customer);
        vm.expectRevert(CardWallet.NotCustomer.selector);
        w.requestWithdrawal(address(usdc), 1, out);
    }

    // ---------------------------------------------------------------- setup, prices, the back end's encoding

    function test_the_program_is_set_up_once_by_its_owner() public {
        address impl = program.implementation();
        vm.expectRevert();
        program.setUp(address(usdc), address(0), impl);
        vm.startPrank(admin);
        vm.expectRevert(CardProgram.AlreadySet.selector);
        program.setUp(address(usdc), address(0), impl);
        vm.expectRevert(CardProgram.BadValue.selector);
        program.setAsset(address(weth), IPriceOracle(address(oEth)), 60, 1_001);
        vm.expectRevert(CardProgram.BadValue.selector);
        program.setAsset(address(usdc), IPriceOracle(address(oEth)), 60, 100);
        vm.stopPrank();
        CardProgram p = new CardProgram(admin);
        vm.expectRevert(CardProgram.NotReady.selector);
        p.create(customer);
    }

    function test_a_chainlink_feed_reads_as_usdc_per_token() public {
        MockFeed f = new MockFeed();
        f.set(3000e8);
        ChainlinkPrice c = new ChainlinkPrice(f, address(weth), address(usdc));
        (uint256 p,) = c.latest();
        assertEq(p, 3000e6 * 1e18);
        f.set(-1);
        (p,) = c.latest();
        assertEq(p, 0);
    }

    /// app/onchain/cards.py spend_calldata and advance_calldata, byte for byte.
    function test_python_card_calldata() public pure {
        CardWallet.Sale[] memory s = new CardWallet.Sale[](2);
        s[0] = CardWallet.Sale(address(0xaa), 5, 6, address(0xbb), hex"010203");
        s[1] = CardWallet.Sale(address(0xcc), 7, 8, address(0xdd), "");
        assertEq(abi.encodeCall(CardWallet.pay, (bytes32(uint256(1)), 25e6, s)), hex"bf5f78ee000000000000000000000000000000000000000000000000000000000000000100000000000000000000000000000000000000000000000000000000017d7840000000000000000000000000000000000000000000000000000000000000006000000000000000000000000000000000000000000000000000000000000000020000000000000000000000000000000000000000000000000000000000000040000000000000000000000000000000000000000000000000000000000000012000000000000000000000000000000000000000000000000000000000000000aa0000000000000000000000000000000000000000000000000000000000000005000000000000000000000000000000000000000000000000000000000000000600000000000000000000000000000000000000000000000000000000000000bb00000000000000000000000000000000000000000000000000000000000000a00000000000000000000000000000000000000000000000000000000000000003010203000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000cc0000000000000000000000000000000000000000000000000000000000000007000000000000000000000000000000000000000000000000000000000000000800000000000000000000000000000000000000000000000000000000000000dd00000000000000000000000000000000000000000000000000000000000000a00000000000000000000000000000000000000000000000000000000000000000");
        assertEq(abi.encodeCall(CardWallet.collect, (bytes32(uint256(1)), 25e6, new CardWallet.Sale[](0))), hex"ad3a7eab000000000000000000000000000000000000000000000000000000000000000100000000000000000000000000000000000000000000000000000000017d784000000000000000000000000000000000000000000000000000000000000000600000000000000000000000000000000000000000000000000000000000000000");
        assertEq(abi.encodeCall(CardFloat.advance, (bytes32(uint256(1)), address(0xee), 25e6)), hex"ea7a4329000000000000000000000000000000000000000000000000000000000000000100000000000000000000000000000000000000000000000000000000000000ee00000000000000000000000000000000000000000000000000000000017d7840");
    }
}
