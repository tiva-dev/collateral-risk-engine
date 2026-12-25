// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault, LoanTermsLite, LevelsLite, IBridgeAdapter} from "../src/v2/LombardVault.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {MockToken, MockOracle, MockAdapter} from "./Mocks.sol";
import {MockMorpho} from "./VaultDefi.t.sol";

contract MockAave {
    mapping(address => uint256) public debt;

    function setDebt(address who, uint256 a) external { debt[who] = a; }

    function repay(address asset, uint256 amount, uint256, address onBehalf) external returns (uint256) {
        IERC20(asset).transferFrom(msg.sender, address(this), amount);
        debt[onBehalf] -= amount;
        return amount;
    }
}

/// A chain's gas coin that is also an ERC-20 (USDC on Arc, USDT0 on Stable): one balance, two views.
contract CoinToken {
    string public symbol = "USDC";
    uint8 public decimals = 18;

    function balanceOf(address a) external view returns (uint256) { return a.balance; }
}

contract PaidBridge is IBridgeAdapter {
    uint256 public fee;

    function bridge(address token, uint256 amount, address, bytes calldata) external payable {
        IERC20(token).transferFrom(msg.sender, address(this), amount);
        fee = msg.value;
    }
}

/// USDC with Circle's blocklist.
contract BlockableToken is MockToken {
    mapping(address => bool) public blocked;

    constructor() MockToken("bUSD", 6) {}

    function setBlocked(address a, bool b) external { blocked[a] = b; }

    function _update(address from, address to, uint256 v) internal override {
        require(!blocked[from] && !blocked[to], "blocked");
        super._update(from, to, v);
    }
}

/// Takes 1% on every transfer.
contract FeeToken is MockToken {
    constructor() MockToken("FEE", 6) {}

    function _update(address from, address to, uint256 v) internal override {
        if (from == address(0) || to == address(0)) return super._update(from, to, v);
        super._update(from, address(0xFEE), v / 100);
        super._update(from, to, v - v / 100);
    }
}

/// The review before the audit (24 Dec 2026): every way an owner could move collateral a Lombard loan
/// counts on, and every way someone else could stop a loan from being repaid or sold.
contract VaultPledgeTest is Test {
    LombardMarketV2 mkt;
    VaultFactory factory;
    MockToken usdc;                        // collateral here: pledged to a loan of ``ngn``
    MockToken ngn;                         // the loan token
    MockToken btc;
    WrappedNative weth;
    MockOracle oUsdc;
    MockOracle oBtc;
    MockOracle oEth;
    MockMorpho morpho;
    LombardVault v;
    MarketParams p;
    uint256 riskKey = 0xA11CE;
    address owner = address(0x0B);
    address borrower = address(0xB0);
    address lender = address(0x1E);
    address keeper = address(0x4EE9);
    address other = address(0x07);
    uint64 offerId;
    uint64 nonce = 1;

    function setUp() public {
        vm.warp(1_800_000_000);
        factory = new VaultFactory(owner);
        address impl = address(new LombardVault());
        mkt = new LombardMarketV2(owner, vm.addr(riskKey), keeper, factory);
        usdc = new MockToken("USDC", 6);
        ngn = new MockToken("NGN", 6);
        btc = new MockToken("BTC", 8);
        weth = new WrappedNative("Wrapped Ether", "WETH");
        (oUsdc, oBtc, oEth) = (new MockOracle(), new MockOracle(), new MockOracle());
        oUsdc.set(1500e36);                                        // 1,500 naira a dollar
        oBtc.set(90_000 * 1500 * 1e6 * 1e36 / 1e8);
        oEth.set(3_000 * 1500 * 1e6 * 1e18);
        morpho = new MockMorpho();
        vm.startPrank(owner);
        factory.proposeImplementation(impl);
        factory.setMarket(address(mkt));
        factory.setDefiVenue(address(morpho), true);
        mkt.listAsset(address(usdc), address(ngn), IPriceOracle(address(oUsdc)), 3600, 100, true);
        mkt.listAsset(address(btc), address(ngn), IPriceOracle(address(oBtc)), 3600, 300, true);
        mkt.listAsset(address(weth), address(ngn), IPriceOracle(address(oEth)), 3600, 300, true);
        vm.stopPrank();
        offerId = _offer(ngn);
        vm.prank(borrower);
        v = LombardVault(payable(factory.create(borrower)));
        p = MarketParams(address(usdc), address(btc), address(0x0AC1E), address(0x1A3), 0.86e18);
    }

    function _offer(MockToken loan) internal returns (uint64 id) {
        loan.mint(lender, 1_000_000_000e6);
        vm.startPrank(lender);
        loan.approve(address(mkt), type(uint256).max);
        id = mkt.postOffer(IERC20(address(loan)), true, new address[](0), 0, 1000, 90 days, 1 days, true, 500_000_000e6);
        vm.stopPrank();
    }

    function _terms(uint64 offer, address asset, uint256 held, uint256 amount)
        internal returns (LoanTermsLite memory t, bytes memory sig, address[] memory a, uint256[] memory q)
    {
        a = new address[](1);
        q = new uint256[](1);
        (a[0], q[0]) = (asset, held);
        LevelsLite memory lv = LevelsLite(7000, 8000, 6000);
        t = LoanTermsLite(borrower, offer, keccak256(abi.encode(address(v), a, q)), amount, 6500, lv, nonce++, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh, t.nonce, t.deadline))));
        (uint8 vv, bytes32 r, bytes32 s) = vm.sign(riskKey, d);
        sig = abi.encodePacked(r, s, vv);
    }

    function _borrow(uint64 offer, address asset, uint256 held, uint256 amount) internal returns (uint256 id) {
        (LoanTermsLite memory t, bytes memory sig, address[] memory a, uint256[] memory q) = _terms(offer, asset, held, amount);
        vm.prank(borrower);
        (id,) = mkt.borrow(LombardMarketV2.LoanTerms(t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps,
            LombardMarketV2.Levels(t.levels.callBps, t.levels.liquidationBps, t.levels.targetBps), t.nonce, t.deadline),
            sig, address(v), a, q, borrower);
    }

    // ---------------------------------------------------------------- pledged collateral stays

    function test_pledged_usdc_cannot_repay_a_morpho_loan() public {
        btc.mint(address(v), 1e8);
        vm.startPrank(borrower);
        v.morphoSupplyCollateral(address(morpho), p, 1e8);
        v.morphoBorrow(address(morpho), p, 10_000e6, borrower);
        vm.stopPrank();
        usdc.mint(address(v), 10_000e6);
        _borrow(offerId, address(usdc), 10_000e6, 9_000_000e6);
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        v.morphoRepay(address(morpho), p, 10_000e6, 0);
        assertEq(usdc.balanceOf(address(v)), 10_000e6);
    }

    function test_pledged_usdc_cannot_repay_an_aave_loan() public {
        MockAave aave = new MockAave();
        vm.prank(owner);
        factory.setDefiVenue(address(aave), true);
        vm.warp(block.timestamp + 2 days);
        oUsdc.set(oUsdc.price());
        aave.setDebt(address(v), 10_000e6);
        usdc.mint(address(v), 10_000e6);
        _borrow(offerId, address(usdc), 10_000e6, 9_000_000e6);
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        v.aaveRepay(address(aave), address(usdc), 10_000e6);
    }

    /// The flash loan's own dollars can't be counted as the new loan's collateral and then leave with it.
    function test_flash_loaned_money_cannot_be_the_new_loans_collateral() public {
        btc.mint(address(v), 1e8);
        vm.startPrank(borrower);
        v.morphoSupplyCollateral(address(morpho), p, 1e8);
        v.morphoBorrow(address(morpho), p, 1e6, borrower);
        vm.stopPrank();
        usdc.mint(address(v), 1e6);
        (LoanTermsLite memory t, bytes memory sig, address[] memory a, uint256[] memory q) =
            _terms(offerId, address(usdc), 100_000e6, 90_000_000e6);
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        v.refinanceMorphoToLombard(address(morpho), p, 100_000e6, 1e8, t, sig, a, q);
    }

    /// Repaying someone else's small loan inside a refinancing must not draw on pledged dollars.
    function test_a_refinance_out_cannot_draw_on_pledged_money() public {
        usdc.mint(address(v), 10_000e6);
        btc.mint(address(v), 1e8);
        // a friend's loan of USDC, in another vault
        vm.prank(owner);
        mkt.listAsset(address(btc), address(usdc), IPriceOracle(address(oBtc)), 3600, 300, true);
        uint64 usdOffer = _offer(usdc);
        address me = borrower;
        LombardVault mine = v;
        borrower = other;
        vm.prank(other);
        v = LombardVault(payable(factory.create(other)));
        btc.mint(address(v), 1e8);
        uint256 friend = _borrow(usdOffer, address(btc), 1e8, 10_000e6);
        (borrower, v) = (me, mine);
        _borrow(offerId, address(usdc), 10_000e6, 9_000_000e6);      // my USDC is pledged now
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        v.refinanceLombardToMorpho(address(morpho), p, friend, 10_000e6, 1e8, 1);
    }

    /// Where the gas coin is itself the pledged dollar token, it can't leave as "native coin".
    function test_the_gas_coin_cannot_leave_while_it_may_be_pledged() public {
        // this chain has no wrapped native token set
        CoinToken coin = new CoinToken();
        MockOracle o = new MockOracle();
        o.set(1500 * 1e6 * 1e18);
        vm.prank(owner);
        mkt.listAsset(address(coin), address(ngn), IPriceOracle(address(o)), 3600, 100, true);
        vm.deal(address(v), 10_000 ether);
        uint256 id = _borrow(offerId, address(coin), 10_000 ether, 9_000_000e6);
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        v.withdrawNative(10_000 ether, payable(borrower));
        ngn.mint(borrower, 9_000_000e6);
        vm.startPrank(borrower);
        ngn.approve(address(mkt), type(uint256).max);
        mkt.repay(id, type(uint256).max);
        v.withdrawNative(10_000 ether, payable(borrower));           // free again once repaid
        vm.stopPrank();
        assertEq(borrower.balance, 10_000 ether);
    }

    // ---------------------------------------------------------------- nobody else interferes

    function test_only_the_owner_adds_an_asset_to_the_loan() public {
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(offerId, address(usdc), 10_000e6, 9_000_000e6);
        btc.mint(address(v), 1e8);                                    // not pledged: the owner's to use
        vm.prank(other);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.includeAsset(id, address(btc));
        vm.startPrank(borrower);
        v.withdraw(address(btc), 0.5e8, borrower);
        mkt.includeAsset(id, address(btc));
        vm.expectRevert(LombardVault.Pledged.selector);
        v.withdraw(address(btc), 0.5e8, borrower);
        vm.stopPrank();
    }

    function test_an_asset_without_a_fresh_price_cannot_join_a_loan() public {
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(offerId, address(usdc), 10_000e6, 9_000_000e6);
        btc.mint(address(v), 1);
        oBtc.setAt(oBtc.price(), block.timestamp - 3601);
        vm.prank(borrower);
        vm.expectRevert(LombardMarketV2.StaleOracle.selector);
        mkt.includeAsset(id, address(btc));                          // it would block every later sale
    }

    function test_an_old_price_never_stops_a_part_repayment() public {
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(offerId, address(usdc), 10_000e6, 9_000_000e6);
        oUsdc.set(1250e36);                                           // 72%: past the call level
        vm.prank(keeper);
        mkt.marginCall(id);
        vm.warp(block.timestamp + 2 hours);                           // the price is old now
        ngn.mint(borrower, 1_000_000e6);
        vm.startPrank(borrower);
        ngn.approve(address(mkt), type(uint256).max);
        mkt.repay(id, 1_000_000e6);
        vm.stopPrank();
        assertGt(mkt.loan(id).callDeadline, 0);                       // cleared later, by anyone, on a fresh price
        oUsdc.set(1500e36);
        mkt.refresh(id);
        assertEq(mkt.loan(id).callDeadline, 0);
    }

    /// One asset's price stops: after maturity the others can still be sold for the lender.
    function test_after_maturity_a_stopped_price_does_not_protect_the_other_collateral() public {
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(offerId, address(usdc), 10_000e6, 9_000_000e6);
        btc.mint(address(v), 100);
        vm.prank(borrower);
        mkt.includeAsset(id, address(btc));
        MockAdapter sale = new MockAdapter(oUsdc);
        vm.prank(owner);
        mkt.setAdapter(address(sale), true);
        vm.warp(block.timestamp + 90 days + 1);
        oUsdc.set(1500e36);                                           // BTC's price has stopped
        vm.prank(keeper);
        mkt.liquidate(id, address(usdc), 1_000e6, sale, "");
        assertEq(usdc.balanceOf(address(v)), 9_000e6);
    }

    /// A lender its token's issuer has blocked can't stop the borrower repaying: the money waits for it.
    function test_a_blocked_lender_cannot_trap_the_borrower() public {
        BlockableToken b = new BlockableToken();
        MockOracle o = new MockOracle();
        o.set(1e36);
        vm.prank(owner);
        mkt.listAsset(address(usdc), address(b), IPriceOracle(address(o)), 365 days, 100, true);
        uint64 off = _offer(b);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(off, address(usdc), 10_000e6, 5_000e6);
        b.setBlocked(lender, true);
        vm.startPrank(borrower);
        b.approve(address(mkt), type(uint256).max);
        mkt.repay(id, type(uint256).max);
        v.withdraw(address(usdc), 10_000e6, borrower);
        vm.stopPrank();
        assertEq(mkt.owed(lender, address(b)), 5_000e6);
        b.setBlocked(lender, false);
        uint256 before = b.balanceOf(lender);
        mkt.claim(lender, IERC20(address(b)));                        // anyone may send it on, only to the lender
        assertEq(b.balanceOf(lender), before + 5_000e6);
        assertEq(mkt.owed(lender, address(b)), 0);
    }

    function test_an_offer_counts_only_what_arrived() public {
        FeeToken f = new FeeToken();
        f.mint(lender, 1_000e6);
        vm.startPrank(lender);
        f.approve(address(mkt), type(uint256).max);
        uint64 id = mkt.postOffer(IERC20(address(f)), true, new address[](0), 0, 1000, 90 days, 1 days, true, 1_000e6);
        vm.stopPrank();
        assertEq(mkt.offer(id).available, 990e6);
    }

    // ---------------------------------------------------------------- the vault's own hygiene

    /// Sending wrapped ETH over a route that charges its fee in ETH: the fee isn't wrapped with the rest.
    function test_a_route_fee_is_not_wrapped_with_the_vaults_ether() public {
        PaidBridge b = new PaidBridge();
        vm.startPrank(owner);
        factory.setWrappedNative(address(weth));
        factory.setBridgeAdapter(address(b), true);
        vm.stopPrank();
        vm.warp(block.timestamp + 2 days);
        vm.deal(address(v), 1 ether);
        vm.deal(borrower, 0.01 ether);
        vm.prank(borrower);
        v.bridge{value: 0.01 ether}(address(b), address(weth), 1 ether, address(v), "");
        assertEq(b.fee(), 0.01 ether);
        assertEq(weth.balanceOf(address(b)), 1 ether);
    }

    function test_no_approval_is_left_with_morpho_after_a_refinance() public {
        vm.prank(owner);
        mkt.listAsset(address(btc), address(usdc), IPriceOracle(address(oBtc)), 3600, 300, true);
        uint64 off = _offer(usdc);
        btc.mint(address(v), 1e8);
        vm.startPrank(borrower);
        v.morphoSupplyCollateral(address(morpho), p, 1e8);
        v.morphoBorrow(address(morpho), p, 30_000e6, borrower);
        vm.stopPrank();
        (LoanTermsLite memory t, bytes memory sig, address[] memory a, uint256[] memory q) = _terms(off, address(btc), 1e8, 30_000e6);
        vm.prank(borrower);
        v.refinanceMorphoToLombard(address(morpho), p, 30_000e6, 1e8, t, sig, a, q);
        assertEq(usdc.allowance(address(v), address(morpho)), 0);
    }

    // ---------------------------------------------------------------- the factory's admin

    function test_the_admin_hands_over_in_two_steps() public {
        vm.prank(owner);
        factory.transferAdmin(other);
        assertEq(factory.admin(), owner);
        vm.expectRevert(VaultFactory.AdminOnly.selector);
        factory.acceptAdmin();
        vm.prank(other);
        factory.acceptAdmin();
        assertEq(factory.admin(), other);
        vm.prank(owner);
        vm.expectRevert(VaultFactory.AdminOnly.selector);
        factory.setDefiVenue(address(1), true);
    }

    function test_a_token_fee_on_repayment_is_not_paid_from_other_lenders_money() public {
        FeeToken f = new FeeToken();
        MockOracle o = new MockOracle();
        o.set(1e36);
        vm.prank(owner);
        mkt.listAsset(address(usdc), address(f), IPriceOracle(address(o)), 365 days, 100, true);
        uint64 off = _offer(f);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(off, address(usdc), 10_000e6, 5_000e6);
        uint256 pooled = f.balanceOf(address(mkt));
        f.mint(borrower, 1_000e6);
        vm.startPrank(borrower);
        f.approve(address(mkt), type(uint256).max);
        mkt.repay(id, 1_000e6);
        vm.stopPrank();
        assertEq(f.balanceOf(address(mkt)), pooled);
        assertEq(mkt.loan(id).debt, 5_000e6 - 990e6);
    }
}
