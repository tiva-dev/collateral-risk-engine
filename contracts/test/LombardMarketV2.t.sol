// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MockToken, MockOracle, MockAdapter, RoundingToken, RebasingToken} from "./Mocks.sol";

/// Lombard Markets v2: a borrower's own vault, funded by plain transfers (an exchange
/// withdrawal), borrowed against in place, paid out to any address.
contract LombardMarketV2Test is Test {
    LombardMarketV2 mkt;
    VaultFactory factory;
    MockToken usdc;
    MockToken tsla;     // 18 decimals, $350
    MockToken wbtc;     // 8 decimals, $90,000
    MockOracle oTsla;
    MockOracle oBtc;
    MockAdapter aTsla;

    uint256 riskKey = 0xA11CE;
    address risk;
    address keeper = address(0x4EE9);
    address owner = address(0x0B);
    address lender = address(0x1E);
    address borrower = address(0xB0);              // a passkey account or a wallet: just an address
    address exchange = address(0xEC5);             // the exchange the tokens come from and the loan goes to
    address vault;
    uint64 nonce = 1;

    function setUp() public {
        vm.warp(1_800_000_000);
        risk = vm.addr(riskKey);
        factory = new VaultFactory(owner);
        {
            address impl = address(new LombardVault());
            vm.prank(owner);
            factory.proposeImplementation(impl);
        }
        mkt = new LombardMarketV2(owner, risk, keeper, factory);
        vm.prank(owner);
        factory.setMarket(address(mkt));
        usdc = new MockToken("USDC", 6);
        tsla = new MockToken("TSLAx", 18);
        wbtc = new MockToken("WBTC", 8);
        (oTsla, oBtc) = (new MockOracle(), new MockOracle());
        oTsla.set(350e24);
        oBtc.set(9e38);
        aTsla = new MockAdapter(oTsla);
        vm.startPrank(owner);
        mkt.listAsset(address(tsla), address(usdc), IPriceOracle(address(oTsla)), 3600, 300, true);
        mkt.listAsset(address(wbtc), address(usdc), IPriceOracle(address(oBtc)), 3600, 200, true);
        mkt.setAdapter(address(aTsla), true);
        vm.stopPrank();
        usdc.mint(lender, 1_000_000e6);
        vm.prank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        tsla.mint(exchange, 1_000e18);
        wbtc.mint(exchange, 10e8);
        vault = factory.vaultOf(borrower);
    }

    // ---------------------------------------------------------------- helpers

    function _sign(bytes32 structHash) internal view returns (bytes memory) {
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), structHash));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(riskKey, d);
        return abi.encodePacked(r, s, v);
    }

    function _lv(uint16 c, uint16 l, uint16 t) internal pure returns (LombardMarketV2.Levels memory) {
        return LombardMarketV2.Levels(c, l, t);
    }

    function _terms(uint64 offerId, address[] memory a, uint256[] memory q, uint256 amount)
        internal returns (LombardMarketV2.LoanTerms memory t, bytes memory sig)
    {
        LombardMarketV2.Levels memory lv = _lv(6500, 7500, 5500);
        t = LombardMarketV2.LoanTerms(borrower, offerId, keccak256(abi.encode(vault, a, q)), amount, 6000, lv, nonce++,
                                      uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        sig = _sign(keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount,
                                         t.maxLtvBps, lh, t.nonce, t.deadline)));
    }

    function _offer(bool automatic) internal returns (uint64 id) {
        vm.prank(lender);
        id = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 1200, 90 days, 1 days, automatic, 100_000e6);
    }

    /// 10 TSLAx ($3,500) withdrawn from the exchange to the vault; a $1,500 loan paid to the exchange.
    function _open() internal returns (uint256 id) {
        vm.prank(exchange);
        tsla.transfer(vault, 10e18);                       // before the vault even exists
        vm.prank(borrower);
        factory.create(borrower);
        uint64 offerId = _offer(true);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(tsla), 10e18);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 1_500e6);
        vm.prank(borrower);
        (id,) = mkt.borrow(t, sig, vault, a, q, exchange);
    }

    // ---------------------------------------------------------------- vaults

    function test_the_vault_address_is_known_before_it_exists_and_takes_plain_transfers() public {
        assertEq(vault.code.length, 0);
        vm.prank(exchange);
        tsla.transfer(vault, 5e18);
        vm.prank(borrower);
        address created = factory.create(borrower);
        assertEq(created, vault);
        assertEq(tsla.balanceOf(vault), 5e18);
        assertEq(LombardVault(payable(vault)).owner(), borrower);
        assertTrue(factory.isVault(vault));
        vm.prank(borrower);
        vm.expectRevert();
        factory.create(borrower);                         // one vault per owner
    }

    function test_borrowing_from_the_vault_pays_the_exchange_and_leaves_the_tokens_in_the_vault() public {
        uint256 id = _open();
        assertEq(usdc.balanceOf(exchange), 1_500e6);
        assertEq(tsla.balanceOf(vault), 10e18);            // never moved
        assertEq(tsla.balanceOf(address(mkt)), 0);
        assertEq(mkt.ltvBps(id), 4285);                     // 1,500 / 3,500
        assertEq(mkt.loanOf(vault), id + 1);
    }

    function test_a_pledged_token_cannot_leave_but_others_can_and_only_to_saved_addresses() public {
        uint256 id = _open();
        vm.startPrank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        LombardVault(payable(vault)).withdraw(address(tsla), 1e18, borrower);
        vm.stopPrank();
        MockToken junk = new MockToken("JUNK", 18);
        junk.mint(vault, 1e18);
        vm.prank(borrower);
        vm.expectRevert(LombardVault.NotAWithdrawalAddress.selector);
        LombardVault(payable(vault)).withdraw(address(junk), 1e18, address(0xBAD));
        vm.startPrank(borrower);
        LombardVault(payable(vault)).withdraw(address(junk), 1e18, borrower);
        LombardVault(payable(vault)).setWithdrawalAddress(exchange, true);
        vm.stopPrank();
        // repaid: free again
        usdc.mint(borrower, 2_000e6);
        vm.startPrank(borrower);
        usdc.approve(address(mkt), type(uint256).max);
        mkt.repay(id, type(uint256).max);
        LombardVault(payable(vault)).withdraw(address(tsla), 10e18, exchange);
        vm.stopPrank();
        assertEq(tsla.balanceOf(exchange), 1_000e18);
        assertEq(mkt.loanOf(vault), 0);
    }

    function test_a_deposit_answers_a_margin_call_without_any_call() public {
        uint256 id = _open();
        oTsla.set(350e24 * 64 / 100);                        // LTV ~67%: past the 65% call
        vm.prank(keeper);
        mkt.marginCall(id);
        assertGt(mkt.loan(id).callDeadline, 0);
        vm.prank(exchange);
        tsla.transfer(vault, 5e18);                          // straight from the exchange
        mkt.refresh(id);
        assertEq(mkt.loan(id).callDeadline, 0);
    }

    function test_a_second_listed_token_counts_once_included() public {
        uint256 id = _open();
        vm.prank(exchange);
        wbtc.transfer(vault, 1e7);                           // 0.1 WBTC = $9,000
        uint256 before = mkt.ltvBps(id);
        vm.prank(borrower);
        mkt.includeAsset(id, address(wbtc));
        assertLt(mkt.ltvBps(id), before);
        assertEq(mkt.ltvBps(id), 1_500e6 * 10_000 / 12_500e6);
    }

    function test_liquidation_sells_from_the_vault_and_returns_any_excess_to_it() public {
        uint256 id = _open();
        oTsla.set(350e24 * 52 / 100);                        // LTV ~82%: past the 75% liquidation level
        uint256 debt = mkt.loan(id).debt;
        vm.prank(keeper);
        mkt.liquidate(id, address(tsla), 3e18, aTsla, "");
        assertEq(tsla.balanceOf(vault), 7e18);
        assertLe(usdc.balanceOf(lender), 1_000_000e6 - 100_000e6 + debt);
        assertLt(mkt.ltvBps(id), 7500);                      // back within the liquidation level
    }

    function test_no_one_but_the_market_can_release_and_lombards_keys_cannot_take_the_vault() public {
        _open();
        address[3] memory who = [owner, keeper, risk];
        for (uint256 i; i < who.length; ++i) {
            vm.prank(who[i]);
            vm.expectRevert(LombardVault.NotMarket.selector);
            LombardVault(payable(vault)).release(address(tsla), 1e18, who[i]);
            vm.prank(who[i]);
            vm.expectRevert(LombardVault.NotOwner.selector);
            LombardVault(payable(vault)).withdraw(address(tsla), 1e18, who[i]);
        }
        assertEq(tsla.balanceOf(vault), 10e18);
    }

    function test_only_the_vault_owner_can_borrow_against_it() public {
        vm.prank(exchange);
        tsla.transfer(vault, 10e18);
        vm.prank(borrower);
        factory.create(borrower);
        uint64 offerId = _offer(true);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(tsla), 10e18);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 1_500e6);
        vm.prank(address(0xE71));
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.borrow(t, sig, vault, a, q, address(0xE71));
    }

    function test_an_approval_request_holds_the_tokens_in_place_and_cancelling_frees_them() public {
        vm.prank(exchange);
        tsla.transfer(vault, 10e18);
        vm.prank(borrower);
        factory.create(borrower);
        uint64 offerId = _offer(false);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(tsla), 10e18);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 1_500e6);
        vm.prank(borrower);
        (uint256 rid, bool opened) = mkt.borrow(t, sig, vault, a, q, exchange);
        assertFalse(opened);
        assertTrue(mkt.pledged(vault, address(tsla)));
        vm.prank(borrower);
        mkt.cancelRequest(rid);
        assertFalse(mkt.pledged(vault, address(tsla)));
        vm.prank(borrower);
        LombardVault(payable(vault)).withdraw(address(tsla), 10e18, borrower);
    }

    function test_approval_pays_from_the_lender_and_the_tokens_never_move() public {
        vm.prank(exchange);
        tsla.transfer(vault, 10e18);
        vm.prank(borrower);
        factory.create(borrower);
        uint64 offerId = _offer(false);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(tsla), 10e18);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 1_500e6);
        vm.prank(borrower);
        (uint256 rid,) = mkt.borrow(t, sig, vault, a, q, exchange);
        vm.prank(lender);
        uint256 id = mkt.approveRequest(rid);
        assertEq(usdc.balanceOf(exchange), 1_500e6);
        assertEq(tsla.balanceOf(vault), 10e18);
        assertEq(mkt.loanOf(vault), id + 1);
    }

    function test_terms_need_the_vault_to_hold_what_lombard_priced() public {
        vm.prank(exchange);
        tsla.transfer(vault, 5e18);
        vm.prank(borrower);
        factory.create(borrower);
        uint64 offerId = _offer(true);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(tsla), 10e18);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 1_000e6);
        vm.prank(borrower);
        vm.expectRevert(abi.encodeWithSelector(LombardMarketV2.Short.selector, address(tsla)));
        mkt.borrow(t, sig, vault, a, q, exchange);
    }

    function test_tokens_that_round_or_rebase_are_valued_as_the_vault_holds_them() public {
        RoundingToken r = new RoundingToken();
        RebasingToken b = new RebasingToken();
        MockOracle o = new MockOracle();
        o.set(100e6 * 1e36 / 1e18);
        vm.startPrank(owner);
        mkt.listAsset(address(r), address(usdc), IPriceOracle(address(o)), 3600, 300, true);
        mkt.listAsset(address(b), address(usdc), IPriceOracle(address(o)), 3600, 300, true);
        vm.stopPrank();
        r.mint(exchange, 100e18);
        b.mint(vault, 100e18);
        vm.prank(exchange);
        r.transfer(vault, 100e18);                           // arrives as 100e18 - 1
        vm.prank(borrower);
        factory.create(borrower);
        uint64 offerId = _offer(true);
        address[] memory a = new address[](2);
        uint256[] memory q = new uint256[](2);
        (a[0], q[0], a[1], q[1]) = (address(r), 100e18 - 1, address(b), 100e18);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 5_000e6);
        vm.prank(borrower);
        (uint256 id,) = mkt.borrow(t, sig, vault, a, q, exchange);
        uint256 before = mkt.ltvBps(id);
        b.setMultiplier(1.1e18);                             // a dividend paid in tokens, in the vault
        assertLt(mkt.ltvBps(id), before);
    }

    function _withdrawSig(uint256 id, address asset, uint256 amount, uint16 maxLtv) internal returns (uint64 n, uint64 dl, bytes memory sig) {
        (n, dl) = (nonce++, uint64(block.timestamp + 600));
        sig = _sign(keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), id, asset, amount, maxLtv, mkt.loan(id).withdrawals, n, dl)));
    }

    /// Part of the collateral back to the exchange while the loan stays open: Lombard's check
    /// signs it, the contract re-checks the LTV after, and it only goes to a saved address.
    function test_part_of_the_collateral_goes_back_to_the_exchange_when_lombard_approves() public {
        uint256 id = _open();                                   // 10 TSLAx, $1,500 loan: 42.9%
        vm.prank(borrower);
        LombardVault(payable(vault)).setWithdrawalAddress(exchange, true);
        (uint64 n, uint64 dl, bytes memory sig) = _withdrawSig(id, address(tsla), 2e18, 6000);
        vm.prank(borrower);
        mkt.withdrawCollateral(id, address(tsla), 2e18, exchange, 6000, n, dl, sig);
        assertEq(tsla.balanceOf(vault), 8e18);
        assertEq(mkt.ltvBps(id), 5357);                          // 1,500 / 2,800
        // too much: the contract refuses even with a signature (LTV after would pass the signed limit)
        (n, dl, sig) = _withdrawSig(id, address(tsla), 4e18, 6000);
        vm.prank(borrower);
        vm.expectRevert(LombardMarketV2.OverLtv.selector);
        mkt.withdrawCollateral(id, address(tsla), 4e18, exchange, 6000, n, dl, sig);
        // without Lombard's signature, or to an address the borrower has not saved: refused
        (n, dl, sig) = _withdrawSig(id, address(tsla), 1e18, 6000);
        vm.prank(borrower);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.withdrawCollateral(id, address(tsla), 1e18, address(0xBAD), 6000, n, dl, sig);
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.WITHDRAWAL_TYPEHASH(), id, address(tsla), uint256(1e18), uint16(6000), mkt.loan(id).withdrawals, n, dl))));
        (uint8 v, bytes32 r, bytes32 s_) = vm.sign(0xB0B, d);          // the borrower signing for Lombard
        vm.prank(borrower);
        vm.expectRevert(LombardMarketV2.BadSignature.selector);
        mkt.withdrawCollateral(id, address(tsla), 1e18, exchange, 6000, n, dl, abi.encodePacked(r, s_, v));
    }

    /// Lombard's signed withdrawal moves only the loan's own collateral: a token the vault holds but
    /// did not pledge leaves only by the owner's withdraw.
    function test_a_signed_withdrawal_cannot_take_a_token_that_is_not_collateral() public {
        uint256 id = _open();
        wbtc.mint(vault, 1e8);                                   // in the vault, not pledged to this loan
        vm.prank(borrower);
        LombardVault(payable(vault)).setWithdrawalAddress(exchange, true);
        (uint64 n, uint64 dl, bytes memory sig) = _withdrawSig(id, address(wbtc), 1e8, 6000);
        vm.prank(borrower);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.withdrawCollateral(id, address(wbtc), 1e8, exchange, 6000, n, dl, sig);
        assertEq(wbtc.balanceOf(vault), 1e8);
    }

    /// Whatever the fall and the sale, the lender never gets more than the debt.
    function testFuzz_lender_never_paid_more_than_the_debt(uint256 fallBps, uint256 sell) public {
        uint256 id = _open();
        fallBps = bound(fallBps, 2_000, 9_000);
        oTsla.set(350e24 * (10_000 - fallBps) / 10_000);
        uint256 debt = mkt.loan(id).debt;
        sell = bound(sell, 1e15, 10e18);
        uint256 before = usdc.balanceOf(lender);
        vm.prank(keeper);
        try mkt.liquidate(id, address(tsla), sell, aTsla, "") {
            uint256 paid = usdc.balanceOf(lender) - before;
            assertLe(paid, debt);
            assertEq(paid + mkt.loan(id).debt, debt);
        } catch {}
    }
}
