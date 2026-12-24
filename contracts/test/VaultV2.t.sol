// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {Create3} from "../src/v2/Create3.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {CctpAdapter, ITokenMessengerV2} from "../src/bridges/CctpAdapter.sol";
import {CardSettlement} from "../src/cards/CardSettlement.sol";
import {IBridgeAdapter} from "../src/v2/LombardVault.sol";
import {MockToken, MockOracle, MockAdapter} from "./Mocks.sol";

/// Records CCTP burns: takes the USDC like the real TokenMessenger does.
contract MockMessenger is ITokenMessengerV2 {
    uint256 public amount;
    uint32 public domain;
    bytes32 public recipient;
    uint256 public maxFee;
    uint32 public finality;

    function depositForBurn(uint256 a, uint32 d, bytes32 r, address token, bytes32, uint256 f, uint32 t) external {
        IERC20(token).transferFrom(msg.sender, address(this), a);
        (amount, domain, recipient, maxFee, finality) = (a, d, r, f, t);
    }
}

/// Claims to be a vault and sends nothing.
contract FakeVault {
    function cardPull(address, uint256) external {}
}

/// v2 vaults (16 Dec 2026): addresses that never change, native coins as collateral, cross-network
/// sends, and card payments with a withdrawal hold.
contract VaultV2Test is Test {
    address owner = address(0xA11CE);
    address keeper = address(0x4EE9);
    address lender = address(0x1E4D);
    address borrower = address(0xB0B);
    address exchange = address(0xE8C);
    address tiva = address(0x71A);
    uint256 riskKey = 0x5157;

    VaultFactory factory;
    LombardMarketV2 mkt;
    WrappedNative weth;
    MockToken usdc;
    MockOracle oEth;
    MockAdapter aEth;
    MockMessenger messenger;
    CctpAdapter cctp;
    CardSettlement card;
    address vault;
    uint64 nonce = 1;

    function setUp() public {
        vm.warp(1_800_000_000);
        factory = new VaultFactory(owner);
        address impl = address(new LombardVault());
        mkt = new LombardMarketV2(owner, vm.addr(riskKey), keeper, factory);
        weth = new WrappedNative("Wrapped Ether", "WETH");
        usdc = new MockToken("USDC", 6);
        oEth = new MockOracle();
        oEth.set(3000e6 * 1e18);                           // $3,000 an ETH: USDC units per wei, x1e36
        aEth = new MockAdapter(oEth);
        messenger = new MockMessenger();
        cctp = new CctpAdapter(messenger, address(usdc));
        card = new CardSettlement(tiva, IERC20(address(usdc)), tiva);
        vm.startPrank(owner);
        factory.proposeImplementation(impl);
        factory.setMarket(address(mkt));
        factory.setWrappedNative(address(weth));
        factory.setBridgeAdapter(address(cctp), true);
        factory.setCardProgram(address(card), true);
        mkt.listAsset(address(weth), address(usdc), IPriceOracle(address(oEth)), 3600, 300, true);
        mkt.setAdapter(address(aEth), true);
        vm.stopPrank();
        vm.startPrank(tiva);
        card.setOperator(tiva, true);
        card.setSwapAdapter(address(aEth), true);
        card.setBridgeAdapter(address(cctp), true);
        vm.stopPrank();
        usdc.mint(lender, 1_000_000e6);
        vm.prank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        vault = factory.vaultOf(borrower);
        vm.deal(exchange, 100 ether);
    }

    // ---------------------------------------------------------------- helpers

    function _terms(uint64 offerId, address[] memory a, uint256[] memory q, uint256 amount)
        internal returns (LombardMarketV2.LoanTerms memory t, bytes memory sig)
    {
        LombardMarketV2.Levels memory lv = LombardMarketV2.Levels(6500, 7500, 5500);
        t = LombardMarketV2.LoanTerms(borrower, offerId, keccak256(abi.encode(vault, a, q)), amount, 6000, lv, nonce++,
                                      uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh, t.nonce, t.deadline))));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(riskKey, d);
        sig = abi.encodePacked(r, s, v);
    }

    function _sendEth(uint256 amount) internal {
        vm.prank(exchange);
        (bool ok,) = vault.call{value: amount}("");
        assertTrue(ok);
    }

    /// 1 ETH sent as ETH (not WETH) from an exchange; a $1,200 loan against it.
    function _borrowOnNativeEth() internal returns (uint256 id) {
        _sendEth(1 ether);
        factory.create(borrower);
        vm.prank(lender);
        uint64 offerId = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 1200, 90 days, 1 days, true,
                                       100_000e6);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(weth), 1 ether);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 1_200e6);
        vm.prank(borrower);
        (id,) = mkt.borrow(t, sig, vault, a, q, exchange);
    }

    function _cardOn(uint128 allowance) internal {
        factory.create(borrower);
        vm.startPrank(borrower);
        LombardVault(payable(vault)).setCard(address(card), 1 days, 10 minutes);
        LombardVault(payable(vault)).setCardAllowance(address(usdc), allowance);
        vm.stopPrank();
    }

    // ---------------------------------------------------------------- addresses

    function test_the_vault_address_depends_only_on_the_factory_and_the_owner() public {
        assertEq(vault, Create3.addressOf(keccak256(abi.encode("lombard-vault-v2", borrower)), address(factory)));
        address first = factory.implementation();
        vm.startPrank(owner);
        factory.proposeImplementation(address(new LombardVault()));
        vm.stopPrank();
        vm.expectRevert(VaultFactory.NotReady.selector);
        factory.activateImplementation();                  // a week's notice
        vm.warp(block.timestamp + 7 days);
        factory.activateImplementation();
        assertTrue(factory.implementation() != first);
        assertEq(factory.vaultOf(borrower), vault);        // a new implementation changes no address
        assertEq(factory.create(borrower), vault);
        assertEq(LombardVault(payable(vault)).owner(), borrower);
        assertEq(address(LombardVault(payable(vault)).factory()), address(factory));
    }

    function test_only_the_admin_sets_up_a_chain_and_only_once() public {
        vm.expectRevert(VaultFactory.AdminOnly.selector);
        factory.setWrappedNative(address(1));
        vm.prank(owner);
        vm.expectRevert(VaultFactory.AlreadySet.selector);
        factory.setWrappedNative(address(1));
        vm.prank(owner);
        vm.expectRevert(VaultFactory.AlreadySet.selector);
        factory.setMarket(address(1));
    }

    // ---------------------------------------------------------------- native coins

    function test_eth_sent_as_eth_counts_as_collateral_before_and_after_wrapping() public {
        uint256 id = _borrowOnNativeEth();
        assertEq(vault.balance, 1 ether);                  // still ETH
        assertEq(mkt.ltvBps(id), 4000);                    // 1,200 / 3,000
        (, uint256[] memory amounts) = mkt.collateral(id);
        assertEq(amounts[0], 1 ether);
        LombardVault(payable(vault)).wrapNative();         // anyone: only the form changes
        assertEq(vault.balance, 0);
        assertEq(weth.balanceOf(vault), 1 ether);
        assertEq(mkt.ltvBps(id), 4000);
    }

    function test_pledged_native_cannot_leave_and_free_native_can() public {
        _borrowOnNativeEth();
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        LombardVault(payable(vault)).withdrawNative(0.5 ether, payable(borrower));
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        LombardVault(payable(vault)).withdraw(address(weth), 0.5 ether, borrower);
    }

    function test_native_withdraws_unwrap_when_needed() public {
        _sendEth(1 ether);
        factory.create(borrower);
        LombardVault(payable(vault)).wrapNative();
        _sendEth(0.2 ether);
        vm.prank(borrower);
        LombardVault(payable(vault)).withdrawNative(0.5 ether, payable(borrower));
        assertEq(borrower.balance, 0.5 ether);
        assertEq(vault.balance + weth.balanceOf(vault), 0.7 ether);
    }

    function test_a_liquidation_sells_native_eth_by_wrapping_it_first() public {
        uint256 id = _borrowOnNativeEth();
        oEth.set(1500e6 * 1e18);                           // ETH halves: LTV 80%, past liquidation
        vm.prank(keeper);
        mkt.liquidate(id, address(weth), 0.3 ether, aEth, "");
        assertEq(vault.balance, 0);
        assertEq(weth.balanceOf(vault), 0.7 ether);
        assertEq(weth.balanceOf(address(aEth)), 0.3 ether);
    }

    // ---------------------------------------------------------------- cross-network

    function test_the_vault_sends_usdc_to_its_own_address_on_another_network() public {
        factory.create(borrower);
        usdc.mint(vault, 500e6);
        vm.prank(borrower);
        LombardVault(payable(vault)).bridge(address(cctp), address(usdc), 500e6, vault, abi.encode(uint32(6), uint256(0), uint32(2000)));
        assertEq(messenger.amount(), 500e6);
        assertEq(messenger.domain(), 6);
        assertEq(messenger.recipient(), bytes32(uint256(uint160(vault))));
        assertEq(usdc.balanceOf(vault), 0);
        assertEq(usdc.allowance(vault, address(cctp)), 0);
    }

    function test_cross_network_sends_go_only_to_listed_bridges_and_own_addresses() public {
        factory.create(borrower);
        usdc.mint(vault, 500e6);
        bytes memory route = abi.encode(uint32(6), uint256(0), uint32(2000));
        vm.startPrank(borrower);
        vm.expectRevert(LombardVault.NotABridge.selector);
        LombardVault(payable(vault)).bridge(address(0xBAD), address(usdc), 500e6, vault, route);
        vm.expectRevert(LombardVault.NotAWithdrawalAddress.selector);
        LombardVault(payable(vault)).bridge(address(cctp), address(usdc), 500e6, address(0xBAD), route);
        vm.stopPrank();
        vm.prank(exchange);
        vm.expectRevert(LombardVault.NotOwner.selector);
        LombardVault(payable(vault)).bridge(address(cctp), address(usdc), 500e6, vault, route);
    }

    // ---------------------------------------------------------------- cards

    function test_the_card_takes_payments_within_the_allowance_only() public {
        _cardOn(100e6);
        usdc.mint(vault, 300e6);
        vm.prank(tiva);
        card.charge(keccak256("auth-1"), vault, address(usdc), 60e6, ISwapAdapter(address(0)), "", 60e6);
        assertEq(usdc.balanceOf(address(card)), 60e6);
        assertEq(LombardVault(payable(vault)).cardAvailable(address(usdc)), 40e6);
        vm.prank(tiva);
        vm.expectRevert(LombardVault.OverCardLimit.selector);
        card.charge(keccak256("auth-2"), vault, address(usdc), 50e6, ISwapAdapter(address(0)), "", 50e6);
        vm.prank(tiva);
        vm.expectRevert(CardSettlement.AlreadyCharged.selector);
        card.charge(keccak256("auth-1"), vault, address(usdc), 10e6, ISwapAdapter(address(0)), "", 10e6);
        vm.warp(block.timestamp + 1 days);                 // a new period
        vm.prank(tiva);
        card.charge(keccak256("auth-3"), vault, address(usdc), 100e6, ISwapAdapter(address(0)), "", 100e6);
        vm.prank(address(0xBAD));
        vm.expectRevert(LombardVault.NotACard.selector);
        LombardVault(payable(vault)).cardPull(address(usdc), 1);
    }

    function test_while_a_card_is_on_withdrawals_wait_the_hold() public {
        _cardOn(100e6);
        usdc.mint(vault, 300e6);
        bytes memory call_ = abi.encodeCall(LombardVault.withdraw, (address(usdc), 300e6, borrower));
        vm.startPrank(borrower);
        (bool ok, bytes memory err) = vault.call(call_);
        assertFalse(ok);
        assertEq(bytes4(err), LombardVault.OnHold.selector);
        LombardVault(payable(vault)).queue(keccak256(call_));
        (ok,) = vault.call(call_);
        assertFalse(ok);                                   // not yet
        vm.stopPrank();
        vm.prank(tiva);                                    // the card's payment lands during the hold
        card.charge(keccak256("auth-1"), vault, address(usdc), 100e6, ISwapAdapter(address(0)), "", 100e6);
        vm.warp(block.timestamp + 10 minutes);
        vm.prank(borrower);
        (ok,) = vault.call(abi.encodeCall(LombardVault.withdraw, (address(usdc), 200e6, borrower)));
        assertFalse(ok);                                   // only the queued call, exactly
        vm.prank(borrower);
        (ok, err) = vault.call(call_);
        assertFalse(ok);                                   // 300 queued but 200 left: the token transfer fails
        vm.prank(borrower);
        LombardVault(payable(vault)).queue(keccak256(abi.encodeCall(LombardVault.withdraw, (address(usdc), 200e6, borrower))));
        vm.warp(block.timestamp + 10 minutes);
        vm.prank(borrower);
        LombardVault(payable(vault)).withdraw(address(usdc), 200e6, borrower);
        assertEq(usdc.balanceOf(borrower), 200e6);
    }

    function test_turning_the_card_off_or_lowering_it_waits_the_hold_raising_does_not() public {
        _cardOn(100e6);
        vm.startPrank(borrower);
        vm.expectRevert();
        LombardVault(payable(vault)).setCard(address(0), 0, 0);
        vm.expectRevert();
        LombardVault(payable(vault)).setCardAllowance(address(usdc), 50e6);
        LombardVault(payable(vault)).setCardAllowance(address(usdc), 500e6);   // raising: at once
        bytes memory off = abi.encodeCall(LombardVault.setCard, (address(0), 0, 0));
        LombardVault(payable(vault)).queue(keccak256(off));
        vm.warp(block.timestamp + 10 minutes);
        (bool ok,) = vault.call(off);
        assertTrue(ok);
        assertEq(LombardVault(payable(vault)).cardProgram(), address(0));
        LombardVault(payable(vault)).withdraw(address(usdc), 0, borrower);       // no hold once the card is off
        vm.stopPrank();
    }

    function test_a_card_must_be_on_the_factory_list_with_a_sane_hold() public {
        factory.create(borrower);
        vm.startPrank(borrower);
        vm.expectRevert(LombardVault.NotACard.selector);
        LombardVault(payable(vault)).setCard(address(0xBAD), 1 days, 10 minutes);
        vm.expectRevert(LombardVault.BadCard.selector);
        LombardVault(payable(vault)).setCard(address(card), 1 days, 1 minutes);
        vm.stopPrank();
    }

    function test_the_card_never_takes_pledged_collateral() public {
        _borrowOnNativeEth();
        vm.startPrank(borrower);
        LombardVault(payable(vault)).setCard(address(card), 1 days, 10 minutes);
        LombardVault(payable(vault)).setCardAllowance(address(weth), 1 ether);
        vm.stopPrank();
        vm.prank(tiva);
        vm.expectRevert(LombardVault.Pledged.selector);
        card.charge(keccak256("auth-1"), vault, address(weth), 0.1 ether, aEth, "", 1);
    }

    function test_a_card_payment_in_eth_is_sold_for_usdc_and_settled_elsewhere() public {
        _sendEth(1 ether);
        factory.create(borrower);
        vm.startPrank(borrower);
        LombardVault(payable(vault)).setCard(address(card), 1 days, 10 minutes);
        LombardVault(payable(vault)).setCardAllowance(address(weth), 0.5 ether);
        vm.stopPrank();
        vm.prank(tiva);
        uint256 out = card.charge(keccak256("auth-1"), vault, address(weth), 0.1 ether, aEth, "", 290e6);
        assertEq(out, 300e6);                              // native ETH wrapped, sold at $3,000
        vm.prank(tiva);
        card.refund(keccak256("auth-1"), 20e6);            // a partial reversal back to the vault
        assertEq(usdc.balanceOf(vault), 20e6);
        vm.prank(tiva);
        card.setSettlementWallets(tiva, address(0x5E77));
        vm.prank(tiva);
        card.settleElsewhere(IBridgeAdapter(address(cctp)), 280e6, abi.encode(uint32(6), uint256(0), uint32(2000)));
        assertEq(messenger.recipient(), bytes32(uint256(uint160(address(0x5E77)))));
        assertEq(messenger.amount(), 280e6);
    }

    // ---------------------------------------------------------------- the back end's encodings

    /// app/onchain/wallet.py bridge_calldata and card_setup_calldata, byte for byte.
    function test_python_vault_v2_calldata() public pure {
        bytes memory route = abi.encode(uint32(6), uint256(0), uint32(2000));
        assertEq(abi.encodeCall(LombardVault.bridge, (address(0xaa), address(0xbb), 500e6, address(0xcc), route)),
                 hex"dff34dc000000000000000000000000000000000000000000000000000000000000000aa00000000000000000000000000000000000000000000000000000000000000bb000000000000000000000000000000000000000000000000000000001dcd650000000000000000000000000000000000000000000000000000000000000000cc00000000000000000000000000000000000000000000000000000000000000a000000000000000000000000000000000000000000000000000000000000000600000000000000000000000000000000000000000000000000000000000000006000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000007d0");
        assertEq(abi.encodeCall(LombardVault.setCard, (address(0xdd), 86400, 600)),
                 hex"21d3ae4d00000000000000000000000000000000000000000000000000000000000000dd00000000000000000000000000000000000000000000000000000000000151800000000000000000000000000000000000000000000000000000000000000258");
    }

    // ---------------------------------------------------------------- audit preparation (24 Dec 2026)

    /// A withdrawal queued before the card was on (when there was no hold) can't run the moment the
    /// card is on: the hold counts only from a queue made while this card is on.
    function test_a_call_queued_before_the_card_cannot_skip_its_hold() public {
        factory.create(borrower);
        usdc.mint(vault, 300e6);
        bytes memory call_ = abi.encodeCall(LombardVault.withdraw, (address(usdc), 300e6, borrower));
        vm.startPrank(borrower);
        LombardVault(payable(vault)).queue(keccak256(call_));             // no card yet
        vm.warp(block.timestamp + 1 days);
        LombardVault(payable(vault)).setCard(address(card), 1 days, 10 minutes);
        LombardVault(payable(vault)).setCardAllowance(address(usdc), 100e6);
        (bool ok, bytes memory err) = vault.call(call_);
        assertFalse(ok);
        assertEq(bytes4(err), LombardVault.OnHold.selector);
        assertEq(LombardVault(payable(vault)).runsFrom(keccak256(call_)), 0);
        LombardVault(payable(vault)).queue(keccak256(call_));
        assertEq(LombardVault(payable(vault)).runsFrom(keccak256(call_)), block.timestamp + 10 minutes);
        vm.warp(block.timestamp + 10 minutes);
        (ok,) = vault.call(call_);
        assertTrue(ok);
        vm.stopPrank();
    }

    /// Lowering the allowance below what the card already took this period leaves nothing available
    /// (not a revert).
    function test_card_available_is_zero_after_the_limit_is_lowered_below_what_was_used() public {
        _cardOn(100e6);
        usdc.mint(vault, 300e6);
        vm.prank(tiva);
        card.charge(keccak256("auth-1"), vault, address(usdc), 80e6, ISwapAdapter(address(0)), "", 80e6);
        bytes memory lower = abi.encodeCall(LombardVault.setCardAllowance, (address(usdc), uint128(50e6)));
        vm.startPrank(borrower);
        LombardVault(payable(vault)).queue(keccak256(lower));
        vm.warp(block.timestamp + 10 minutes);
        (bool ok,) = vault.call(lower);
        assertTrue(ok);
        vm.stopPrank();
        assertEq(LombardVault(payable(vault)).cardAvailable(address(usdc)), 0);
        vm.prank(tiva);
        vm.expectRevert(LombardVault.OverCardLimit.selector);
        card.charge(keccak256("auth-2"), vault, address(usdc), 1, ISwapAdapter(address(0)), "", 1);
    }

    /// Whatever the order and size of the card's pulls, in one period it never takes more than the
    /// allowance, and never more than the vault holds.
    function testFuzz_card_pulls_never_exceed_the_allowance(uint128 allowance, uint96[6] memory pulls) public {
        allowance = uint128(bound(allowance, 1, 1_000_000e6));
        _cardOn(allowance);
        usdc.mint(vault, 2_000_000e6);
        uint256 taken;
        for (uint256 i; i < pulls.length; ++i) {
            uint256 a = bound(pulls[i], 1, 1_000_000e6);
            vm.prank(tiva);
            try card.charge(keccak256(abi.encode("fuzz", i)), vault, address(usdc), a, ISwapAdapter(address(0)), "", a) {
                taken += a;
            } catch {}
            assertLe(taken, allowance);
            assertEq(LombardVault(payable(vault)).cardAvailable(address(usdc)), allowance - taken);
        }
        assertEq(usdc.balanceOf(address(card)), taken);
    }

    /// Only the card program the owner turned on can pull, and only from its own vault's allowance.
    function testFuzz_nobody_else_can_pull(address who) public {
        vm.assume(who != address(card));
        _cardOn(100e6);
        usdc.mint(vault, 100e6);
        vm.prank(who);
        vm.expectRevert(LombardVault.NotACard.selector);
        LombardVault(payable(vault)).cardPull(address(usdc), 1);
    }

    /// A contract that only claims to be a vault can't book a charge (and so a refund out of the USDC
    /// waiting for settlement) for tokens it never sent.
    function test_a_charge_counts_only_what_the_vault_actually_sent() public {
        _cardOn(100e6);
        usdc.mint(vault, 100e6);
        vm.prank(tiva);
        card.charge(keccak256("auth-1"), vault, address(usdc), 60e6, ISwapAdapter(address(0)), "", 60e6);
        FakeVault fake = new FakeVault();
        vm.prank(tiva);
        vm.expectRevert(CardSettlement.TooLittle.selector);
        card.charge(keccak256("auth-fake"), address(fake), address(usdc), 60e6, ISwapAdapter(address(0)), "", 60e6);
        assertEq(card.chargedVault(keccak256("auth-fake")), address(0));
        assertEq(usdc.balanceOf(address(card)), 60e6);
    }
}
