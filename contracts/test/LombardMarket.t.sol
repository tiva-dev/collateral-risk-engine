// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarket} from "../src/LombardMarket.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";
import {MockToken, MockOracle, MockAdapter, ThiefAdapter} from "./Mocks.sol";

contract LombardMarketTest is Test {
    LombardMarket mkt;
    MockToken col;        // e.g. a tokenized stock, 18 decimals
    MockToken usdc;       // 6 decimals
    MockOracle oracle;
    MockAdapter adapter;

    uint256 riskKey = 0xA11CE;
    address risk;
    address keeper = address(0x4EE9);
    address owner = address(0x0B);
    address lender = address(0x1E);
    address borrower = address(0xB0);
    address wallet = address(0xCA5);   // the borrower's external wallet
    uint64 marketId;
    uint64 nonce = 1;

    uint256 constant PRICE_200 = 200e24;   // 1e18 collateral = 200e6 USDC units

    function setUp() public {
        vm.warp(1_800_000_000);
        risk = vm.addr(riskKey);
        mkt = new LombardMarket(owner, risk, keeper);
        col = new MockToken("TSLAx", 18);
        usdc = new MockToken("USDC", 6);
        oracle = new MockOracle();
        oracle.set(PRICE_200);
        adapter = new MockAdapter(oracle);
        vm.startPrank(owner);
        marketId = mkt.listMarket(IERC20(address(col)), IERC20(address(usdc)), IPriceOracle(address(oracle)), 3600, 300);
        mkt.setAdapter(address(adapter), true);
        vm.stopPrank();
        usdc.mint(lender, 1_000_000e6);
        col.mint(borrower, 10_000e18);
        vm.prank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        vm.prank(borrower);
        col.approve(address(mkt), type(uint256).max);
    }

    // ---------------------------------------------------------------- helpers

    function _offer(bool automatic, uint256 amount) internal returns (uint64 id) {
        vm.prank(lender);
        id = mkt.postOffer(marketId, 7000, 1200, 90 days, automatic, amount);
    }

    function _terms(uint64 offerId, uint256 c, uint256 a, uint16 maxLtv, uint16 liqLtv)
        internal returns (LombardMarket.LoanTerms memory t, bytes memory sig)
    {
        t = LombardMarket.LoanTerms(borrower, offerId, c, a, maxLtv, liqLtv, nonce++, uint64(block.timestamp + 600));
        bytes32 sh = keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.collateral, t.amount,
                                          t.maxLtvBps, t.liquidationLtvBps, t.nonce, t.deadline));
        sig = _sign(riskKey, sh);
    }

    function _sign(uint256 key, bytes32 structHash) internal view returns (bytes memory) {
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), structHash));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(key, d);
        return abi.encodePacked(r, s, v);
    }

    /// 100 collateral (20,000 USDC) lent 12,000 (60%), liquidation past 80%.
    function _openAutomatic() internal returns (uint256 loanId, uint64 offerId) {
        offerId = _offer(true, 100_000e6);
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, 100e18, 12_000e6, 6500, 8000);
        vm.prank(borrower);
        (loanId,) = mkt.borrow(t, sig, wallet);
    }

    // ---------------------------------------------------------------- opening

    function test_automatic_offer_pays_the_wallet_at_once() public {
        (uint256 id, uint64 offerId) = _openAutomatic();
        assertEq(usdc.balanceOf(wallet), 12_000e6);
        assertEq(col.balanceOf(address(mkt)), 100e18);
        assertEq(mkt.offer(offerId).available, 88_000e6);
        assertEq(mkt.ltvBps(id), 6000);
    }

    function test_terms_must_be_signed_by_lombards_risk_engine() public {
        uint64 offerId = _offer(true, 100_000e6);
        LombardMarket.LoanTerms memory t =
            LombardMarket.LoanTerms(borrower, offerId, 100e18, 12_000e6, 6500, 8000, 7, uint64(block.timestamp + 600));
        bytes32 sh = keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.collateral, t.amount,
                                          t.maxLtvBps, t.liquidationLtvBps, t.nonce, t.deadline));
        bytes memory forged = _sign(0xBAD, sh);
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.BadSignature.selector);
        mkt.borrow(t, forged, wallet);
    }

    function test_signed_terms_cannot_be_reused_or_used_by_someone_else() public {
        uint64 offerId = _offer(true, 100_000e6);
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, 100e18, 12_000e6, 6500, 8000);
        vm.prank(address(0xE71));
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.borrow(t, sig, wallet);
        vm.prank(borrower);
        mkt.borrow(t, sig, wallet);
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.NonceUsed.selector);
        mkt.borrow(t, sig, wallet);
    }

    function test_amount_over_the_lower_of_lombard_and_lender_ceilings_is_refused() public {
        uint64 offerId = _offer(true, 100_000e6);
        // Lombard signs 75%, the lender's offer allows 70%: 72% is over the lender's ceiling.
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, 100e18, 14_400e6, 7500, 8500);
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.OverLtv.selector);
        mkt.borrow(t, sig, wallet);
    }

    function test_stale_oracle_blocks_new_loans() public {
        uint64 offerId = _offer(true, 100_000e6);
        oracle.setAt(PRICE_200, block.timestamp - 3601);
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, 100e18, 12_000e6, 6500, 8000);
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.StaleOracle.selector);
        mkt.borrow(t, sig, wallet);
    }

    // ---------------------------------------------------------------- approval mode

    function test_approval_mode_locks_collateral_until_the_lender_pays() public {
        uint64 offerId = _offer(false, 50_000e6);
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, 100e18, 12_000e6, 6500, 8000);
        vm.prank(borrower);
        (uint256 reqId, bool opened) = mkt.borrow(t, sig, wallet);
        assertFalse(opened);
        assertEq(col.balanceOf(address(mkt)), 100e18);
        assertEq(usdc.balanceOf(wallet), 0);
        vm.prank(lender);
        uint256 loanId = mkt.approveRequest(reqId);
        assertEq(usdc.balanceOf(wallet), 12_000e6);
        assertEq(mkt.loan(loanId).debt, 12_000e6);
    }

    function test_unanswered_request_releases_the_collateral_after_24_hours() public {
        uint64 offerId = _offer(false, 50_000e6);
        (LombardMarket.LoanTerms memory t, bytes memory sig) = _terms(offerId, 100e18, 12_000e6, 6500, 8000);
        vm.prank(borrower);
        (uint256 reqId,) = mkt.borrow(t, sig, wallet);
        vm.prank(address(0x5));
        vm.expectRevert(LombardMarket.Pending.selector);
        mkt.cancelRequest(reqId);
        vm.warp(block.timestamp + 24 hours + 1);
        vm.prank(lender);
        vm.expectRevert(LombardMarket.Expired.selector);
        mkt.approveRequest(reqId);
        vm.prank(address(0x5));
        mkt.cancelRequest(reqId);
        assertEq(col.balanceOf(borrower), 10_000e18);
    }

    // ---------------------------------------------------------------- repayment and withdrawal

    function test_full_repayment_with_interest_returns_the_collateral() public {
        (uint256 id,) = _openAutomatic();
        vm.warp(block.timestamp + 30 days);
        uint256 owed = mkt.loan(id).debt;
        assertGt(owed, 12_000e6);
        usdc.mint(borrower, owed);
        vm.startPrank(borrower);
        usdc.approve(address(mkt), owed);
        mkt.repay(id, owed);
        vm.stopPrank();
        assertFalse(mkt.loan(id).open);
        assertEq(col.balanceOf(borrower), 10_000e18);
        assertEq(usdc.balanceOf(lender), 1_000_000e6 - 100_000e6 + owed);
    }

    function test_withdrawal_needs_lombards_signature_and_stays_under_the_signed_ceiling() public {
        (uint256 id,) = _openAutomatic();
        uint64 n = nonce++;
        uint64 dl = uint64(block.timestamp + 600);
        bytes memory sig = _sign(riskKey, keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), id, 10e18, uint16(7000), n, dl)));
        vm.prank(borrower);
        mkt.withdrawCollateral(id, 10e18, 7000, n, dl, sig);       // 12,000 / 18,000 = 66.7% <= 70%
        n = nonce++;
        sig = _sign(riskKey, keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), id, 20e18, uint16(7000), n, dl)));
        vm.prank(borrower);
        vm.expectRevert(LombardMarket.OverLtv.selector);
        mkt.withdrawCollateral(id, 20e18, 7000, n, dl, sig);       // 12,000 / 14,000 = 85.7%
    }

    // ---------------------------------------------------------------- liquidation

    function test_keeper_cannot_liquidate_a_healthy_loan() public {
        (uint256 id,) = _openAutomatic();
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotLiquidatable.selector);
        mkt.liquidate(id, 10e18, adapter, "");
    }

    function test_liquidation_after_a_fall_pays_the_lender_and_returns_the_rest() public {
        (uint256 id,) = _openAutomatic();
        oracle.set(140e24);                                   // value 14,000: LTV 85.7% > 80%
        uint256 lenderBefore = usdc.balanceOf(lender);
        uint256 debt = mkt.loan(id).debt;
        uint256 maxSell = debt * 10_000 * 1e36 / (140e24 * 9_700) + 1;
        vm.prank(keeper);
        mkt.liquidate(id, maxSell, adapter, "");
        assertEq(usdc.balanceOf(lender) - lenderBefore, debt);
        LombardMarket.Loan memory l = mkt.loan(id);
        assertFalse(l.open);
        assertEq(col.balanceOf(borrower), 10_000e18 - maxSell);   // the rest of the collateral came back
    }

    function test_keeper_cannot_sell_more_than_the_debt_needs() public {
        (uint256 id,) = _openAutomatic();
        oracle.set(140e24);
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.TooMuch.selector);
        mkt.liquidate(id, 100e18, adapter, "");
    }

    function test_a_sale_below_the_slippage_floor_reverts() public {
        (uint256 id,) = _openAutomatic();
        oracle.set(140e24);
        adapter.setHaircut(500);                               // 5% below the oracle, the market allows 3%
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.TooMuch.selector);
        mkt.liquidate(id, 50e18, adapter, "");
    }

    function test_lombards_keys_and_the_owner_cannot_take_collateral_or_liquidity() public {
        (uint256 id, uint64 offerId) = _openAutomatic();
        oracle.set(140e24);
        // an adapter the owner has not allow-listed
        ThiefAdapter thief = new ThiefAdapter();
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.liquidate(id, 50e18, ISwapAdapter(address(thief)), "");
        // even if allow-listed, an adapter that pays nothing cannot keep the collateral
        vm.prank(owner);
        mkt.setAdapter(address(thief), true);
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.TooMuch.selector);
        mkt.liquidate(id, 50e18, ISwapAdapter(address(thief)), "");
        // the risk signer, the owner and the keeper cannot liquidate as someone else or withdraw
        vm.prank(risk);
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.liquidate(id, 10e18, adapter, "");
        vm.prank(owner);
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.withdrawOffer(offerId, 1);
        vm.prank(keeper);
        vm.expectRevert(LombardMarket.NotAllowed.selector);
        mkt.closeOffer(offerId);
        assertEq(col.balanceOf(address(mkt)), 100e18);
    }

    function test_lender_withdraws_unlent_liquidity_only() public {
        (, uint64 offerId) = _openAutomatic();
        vm.prank(lender);
        vm.expectRevert(LombardMarket.TooMuch.selector);
        mkt.withdrawOffer(offerId, 88_000e6 + 1);
        vm.prank(lender);
        mkt.withdrawOffer(offerId, 88_000e6);
        assertEq(usdc.balanceOf(address(mkt)), 0);
    }

    function test_after_maturity_an_unpaid_loan_can_be_liquidated() public {
        (uint256 id,) = _openAutomatic();
        vm.warp(block.timestamp + 91 days);
        oracle.set(PRICE_200);                                     // healthy, but past maturity
        vm.prank(keeper);
        mkt.liquidate(id, 63e18, adapter, "");
        assertFalse(mkt.loan(id).open);
    }

    /// Whatever the fall and the amount sold, the lender never receives more than the debt and
    /// the borrower keeps everything else.
    function testFuzz_liquidation_never_pays_the_lender_more_than_the_debt(uint256 priceDrop, uint256 sell) public {
        (uint256 id,) = _openAutomatic();
        priceDrop = bound(priceDrop, 2500, 9000);                  // price falls 25%..90%
        oracle.set(PRICE_200 * (10_000 - priceDrop) / 10_000);
        uint256 debt = mkt.loan(id).debt;
        sell = bound(sell, 1e15, 100e18);
        uint256 lenderBefore = usdc.balanceOf(lender);
        uint256 borrowerUsdc = usdc.balanceOf(borrower);
        vm.prank(keeper);
        try mkt.liquidate(id, sell, adapter, "") {
            uint256 paid = usdc.balanceOf(lender) - lenderBefore;
            assertLe(paid, debt);
            LombardMarket.Loan memory l = mkt.loan(id);
            assertEq(paid + l.debt, debt);
            if (!l.open) assertGe(usdc.balanceOf(borrower), borrowerUsdc);
        } catch {}
    }
}
