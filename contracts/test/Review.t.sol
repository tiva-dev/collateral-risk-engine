// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault, IBridgeAdapter} from "../src/v2/LombardVault.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {PushOracle} from "../src/PushOracle.sol";
import {ChainlinkOracle, IAggregatorV3} from "../src/ChainlinkOracle.sol";
import {PoolAdapter, IRouter02} from "../src/adapters/PoolAdapter.sol";
import {Swapper} from "../src/adapters/Swapper.sol";
import {CctpAdapter} from "../src/bridges/CctpAdapter.sol";
import {Usdt0Adapter} from "../src/bridges/Usdt0Adapter.sol";
import {AcrossAdapter} from "../src/bridges/AcrossAdapter.sol";
import {StockMarkets, IMorphoCreate} from "../src/stocks/StockMarkets.sol";
import {StockPriceFeed} from "../src/stocks/StockPriceFeed.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {MockToken, MockOracle, MockAdapter} from "./Mocks.sol";
import {MockMorpho} from "./VaultDefi.t.sol";
import {BlockableToken} from "./VaultPledge.t.sol";
import {MiniMorpho} from "./StockMarkets.t.sol";
import {MockOft, MockSpoke, MockMessengerB} from "./BridgeAdapters.t.sol";

/// The security review of 24 December 2026: each of its exploits, which must now be refused.
/// Shared set-up: naira loans (NGN) against USDC and BTC; dollar loans (USDC) against BTC.
abstract contract ReviewBase is Test {
    LombardMarketV2 mkt;
    VaultFactory factory;
    MockToken usdc; MockToken ngn; MockToken btc;
    MockOracle oUsdc; MockOracle oBtc; MockOracle oBtcUsd;
    uint256 constant RISK = 0xA11CE;
    address admin = address(0xAD);
    address lender = address(0x1E);
    address keeper = address(0x4EE9);
    uint64 ngnOffer; uint64 usdOffer;
    uint64 nonce = 1;

    function setUp() public virtual {
        vm.warp(1_800_000_000);
        factory = new VaultFactory(admin);
        address impl = address(new LombardVault());
        mkt = new LombardMarketV2(admin, vm.addr(RISK), keeper, factory);
        (usdc, ngn, btc) = (new MockToken("USDC", 6), new MockToken("NGN", 6), new MockToken("BTC", 8));
        (oUsdc, oBtc, oBtcUsd) = (new MockOracle(), new MockOracle(), new MockOracle());
        oUsdc.set(1500e36);
        oBtc.set(uint256(90_000) * 1500 * 1e6 * 1e36 / 1e8);
        oBtcUsd.set(uint256(90_000) * 1e6 * 1e36 / 1e8);
        vm.startPrank(admin);
        factory.proposeImplementation(impl);
        factory.setMarket(address(mkt));
        mkt.listAsset(address(usdc), address(ngn), IPriceOracle(address(oUsdc)), 3600, 100, true);
        mkt.listAsset(address(btc), address(ngn), IPriceOracle(address(oBtc)), 3600, 300, true);
        mkt.listAsset(address(btc), address(usdc), IPriceOracle(address(oBtcUsd)), 3600, 300, true);
        vm.stopPrank();
        ngnOffer = _offer(ngn, 1000);
        usdOffer = _offer(usdc, 1000);
    }

    function _offer(MockToken loan, uint16 rate) internal returns (uint64 id) {
        loan.mint(lender, 1_000_000_000e6);
        vm.startPrank(lender);
        loan.approve(address(mkt), type(uint256).max);
        id = mkt.postOffer(IERC20(address(loan)), true, new address[](0), 0, rate, 90 days, 1 days, true, 500_000_000e6);
        vm.stopPrank();
    }

    function _one(address a, uint256 q) internal pure returns (address[] memory xs, uint256[] memory qs) {
        xs = new address[](1); qs = new uint256[](1); (xs[0], qs[0]) = (a, q);
    }

    function _sign(bytes32 structHash) internal view returns (bytes memory) {
        (uint8 vv, bytes32 r, bytes32 s) = vm.sign(RISK, keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), structHash)));
        return abi.encodePacked(r, s, vv);
    }

    function _terms(address who, uint64 offer, address vault, address asset, uint256 held, uint256 amount)
        internal returns (LombardMarketV2.LoanTerms memory t, bytes memory sig)
    {
        (address[] memory xs, uint256[] memory qs) = _one(asset, held);
        t = LombardMarketV2.LoanTerms(who, offer, keccak256(abi.encode(vault, xs, qs)), amount, 6500,
            LombardMarketV2.Levels(7000, 8000, 6000), nonce++, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), uint16(7000), uint16(8000), uint16(6000)));
        sig = _sign(keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount,
            t.maxLtvBps, lh, t.nonce, t.deadline)));
    }

    function _borrow(address who, uint64 offer, LombardVault v, address asset, uint256 held, uint256 amount) internal returns (uint256 id) {
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(who, offer, address(v), asset, held, amount);
        (address[] memory xs, uint256[] memory qs) = _one(asset, held);
        vm.prank(who);
        (id,) = mkt.borrow(t, sig, address(v), xs, qs, who);
    }

    function _levels(uint256 id, uint16 c, uint16 l, uint16 g) internal {
        LombardMarketV2.Levels memory lv = LombardMarketV2.Levels(c, l, g);
        uint64 n = nonce++; uint64 dl = uint64(block.timestamp + 600);
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), c, l, g));
        mkt.updateLevels(id, lv, n, dl, _sign(keccak256(abi.encode(mkt.LEVEL_UPDATE_TYPEHASH(), id, lh, n, dl))));
    }

    function _vault(address who) internal returns (LombardVault) {
        vm.prank(who);
        return LombardVault(payable(factory.create(who)));
    }
}

/// A worthless token anyone can deploy. Its transferFrom gives its maker control in the middle of the refinancing.
contract HookToken is ERC20 {
    Attacker immutable a;
    constructor(Attacker a_) ERC20("HOOK", "HOOK") { a = a_; }
    function mint(address to, uint256 q) external { _mint(to, q); }
    function transferFrom(address f, address t, uint256 q) public override returns (bool) { a.hook(); return super.transferFrom(f, t, q); }
}
/// The vault's owner is a contract (as a passkey smart account is).
contract Attacker {
    LombardMarketV2 mkt; LombardVault public v; bool armed;
    LombardMarketV2.LoanTerms t; bytes sig; address[] xs; uint256[] qs;
    constructor(LombardMarketV2 m) { mkt = m; }
    function use(LombardVault v_) external { v = v_; }
    function borrow(LombardMarketV2.LoanTerms calldata t_, bytes calldata s, address[] calldata x, uint256[] calldata q) external {
        mkt.borrow(t_, s, address(v), x, q, address(this));
    }
    function arm(LombardMarketV2.LoanTerms calldata t_, bytes calldata s, address[] calldata x, uint256[] calldata q) external {
        (t, sig, xs, qs, armed) = (t_, s, x, q, true);
    }
    function withdraw(address token, uint256 q) external { v.withdraw(token, q, address(this)); }
    function go(address morpho, MarketParams calldata p, uint256 loanId, uint256 debt, uint256 coll, uint256 out) external {
        v.refinanceLombardToMorpho(morpho, p, loanId, debt, coll, out);
    }
    function hook() external {
        if (!armed) return;
        armed = false;
        mkt.borrow(t, sig, address(v), xs, qs, address(this));     // the flash-loaned dollars are "held" right now
    }
}

contract Bridge is IBridgeAdapter {
    address public to; uint256 public amount;
    function bridge(address token, uint256 a, address r, bytes calldata) external payable {
        IERC20(token).transferFrom(msg.sender, address(this), a); (to, amount) = (r, a);
    }
}
/// SwapRouter02 with a route through the thief's own pool: it pays exactly the minimum asked for.
contract RouterWithRoguePool {
    address immutable thief; MockToken immutable out;
    constructor(address t, MockToken o) { (thief, out) = (t, o); }
    function exactInput(IRouter02.ExactInputParams calldata p) external payable returns (uint256) {
        IERC20(address(bytes20(p.path[:20]))).transferFrom(msg.sender, thief, p.amountIn);
        out.mint(p.recipient, p.amountOutMinimum); return p.amountOutMinimum;
    }
}
/// A pool that runs out of depth: Uniswap v3 stops at the price limit and takes only part of the input.
contract ShallowRouter {
    MockToken immutable out; uint256 immutable bps;
    constructor(MockToken o, uint256 b) { (out, bps) = (o, b); }
    function exactInput(IRouter02.ExactInputParams calldata p) external payable returns (uint256) {
        IERC20(address(bytes20(p.path[:20]))).transferFrom(msg.sender, address(this), p.amountIn * bps / 10_000);
        out.mint(p.recipient, p.amountOutMinimum); return p.amountOutMinimum;
    }
}
contract AToken is MockToken { bool public real; constructor() MockToken("aUSDC", 6) {} function setReal() external { real = true; } function UNDERLYING_ASSET_ADDRESS() external view returns (address) { require(real); return address(1); } function burn(address f, uint256 q) external { _burn(f, q); } }
/// Aave V3's withdraw as it matters here: it burns the caller's aTokens (no allowance) and sends the underlying.
contract AavePool {
    AToken public a = new AToken();
    function supply(address asset, uint256 q, address to, uint16) external { IERC20(asset).transferFrom(msg.sender, address(this), q); a.mint(to, q); }
    function withdraw(address asset, uint256 q, address to) external returns (uint256) { a.burn(msg.sender, q); IERC20(asset).transfer(to, q); return q; }
}
/// A listed venue whose borrow() pays nothing.
contract HollowPool { function borrow(address, uint256, uint256, uint16, address) external {} }
/// The native coin's own ERC-20 view (as Celo, Metis or Moonbeam have), next to a separate wrapped token.
contract NativeErc20View {
    function balanceOf(address a) external view returns (uint256) { return a.balance; }
    function transfer(address to, uint256 q) external returns (bool) {
        (bool ok,) = address(HEVM).call(abi.encodeWithSignature("deal(address,uint256)", msg.sender, msg.sender.balance - q));
        (bool ok2,) = address(HEVM).call(abi.encodeWithSignature("deal(address,uint256)", to, to.balance + q)); return ok && ok2;
    }
    address constant HEVM = 0x7109709ECfa91a80626fF3989D68f67F5b1DD12D;
}


contract ReviewTest is ReviewBase {
    address bob = address(0xB0B);
    address thief = address(0x7EEF);
    bytes4 immutable PLEDGED = LombardVault.Pledged.selector;

    // ---------------------------------------------------------------- C-1: flash-loaned collateral

    function test_C1_no_loan_opens_against_flash_loaned_money() public {
        MockMorpho morpho = new MockMorpho();
        vm.prank(admin);
        factory.setDefiVenue(address(morpho), true);
        Attacker a = new Attacker(mkt);
        LombardVault v = _vault(address(a));
        a.use(v);
        btc.mint(address(v), 0.01e8);
        (LombardMarketV2.LoanTerms memory t0, bytes memory s0) = _terms(address(a), usdOffer, address(v), address(btc), 0.01e8, 100e6);
        (address[] memory x0, uint256[] memory q0) = _one(address(btc), 0.01e8);
        a.borrow(t0, s0, x0, q0);
        usdc.mint(address(v), 1_000_000e6);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) =
            _terms(address(a), ngnOffer, address(v), address(usdc), 1_000_000e6, 450_000_000e6);
        (address[] memory xs, uint256[] memory qs) = _one(address(usdc), 1_000_000e6);
        a.arm(t, sig, xs, qs);
        a.withdraw(address(usdc), 1_000_000e6);
        HookToken hk = new HookToken(a);
        MarketParams memory p = MarketParams(address(usdc), address(hk), address(1), address(0), 0.86e18);
        hk.mint(address(v), 1e18);
        vm.expectRevert(LombardMarketV2.VaultBusy.selector);
        a.go(address(morpho), p, 0, 1_000_100e6, 1e18, 100e6);
        assertEq(ngn.balanceOf(address(a)), 0);
    }

    // ---------------------------------------------------------------- H-1: ownership and addresses

    function test_H1_a_transferred_vault_never_sends_to_its_own_address_elsewhere() public {
        Bridge br = new Bridge();
        vm.prank(admin);
        factory.setBridgeAdapter(address(br), true);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 50_000e6);
        vm.startPrank(bob);
        v.bridge(address(br), address(usdc), 1e6, address(v), "");              // still the first owner's
        v.setWithdrawalAddress(thief, true);
        v.transferOwnership(lender);
        vm.stopPrank();
        vm.startPrank(lender);
        v.acceptOwnership();
        vm.expectRevert(LombardVault.NotAWithdrawalAddress.selector);
        v.bridge(address(br), address(usdc), 1e6, address(v), "");
        assertFalse(v.withdrawalAddress(thief), "the old owner's saved addresses are gone");
        assertFalse(v.withdrawalAddress(bob));
        v.bridge(address(br), address(usdc), 1e6, lender, "");                  // the new owner's own address
        vm.stopPrank();
        assertEq(v.firstOwner(), bob);
    }

    // ---------------------------------------------------------------- H-2: one key, two powers

    function test_H2_the_key_that_sets_a_price_cannot_sell_at_it() public {
        PushOracle o = new PushOracle(admin, address(0x1234), "BTC");
        uint256 fair = oBtc.price();
        vm.prank(admin);
        o.set(fair);
        PoolAdapter pa = new PoolAdapter(admin, address(new RouterWithRoguePool(thief, ngn)), false);
        vm.startPrank(admin);
        mkt.listAsset(address(btc), address(ngn), IPriceOracle(address(o)), 4 days, 500, true);
        mkt.setAdapter(address(pa), true);
        pa.setCaller(address(mkt), true);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        btc.mint(address(v), 5e8);
        uint256 id = _borrow(bob, ngnOffer, v, address(btc), 5e8, 425_000_000e6);
        vm.prank(admin);
        o.setUpdater(keeper);                                                   // the roles mixed up later
        vm.startPrank(keeper);
        vm.expectRevert(PushOracle.BadPrice.selector);
        o.set(1);                                                               // at most 15% in ten minutes
        o.set(fair * 86 / 100);
        vm.warp(vm.getBlockTimestamp() + 20 minutes);
        o.set(fair * 74 / 100);
        bytes memory path = abi.encodePacked(uint256(0), address(btc), uint24(3000), address(ngn));
        vm.expectRevert(LombardMarketV2.SameKey.selector);
        mkt.liquidate(id, address(btc), 1e8, ISwapAdapter(address(pa)), path);
        vm.stopPrank();
        vm.prank(admin);
        o.setUpdater(address(0x1234));                                          // someone else sets the price
        vm.prank(keeper);
        mkt.liquidate(id, address(btc), 1e8, ISwapAdapter(address(pa)), path);
    }

    // ---------------------------------------------------------------- the market

    function test_M1_a_stopped_price_does_not_hold_up_a_call_or_a_sale() public {
        MockToken stock = new MockToken("STOCK", 18);
        MockOracle os = new MockOracle();
        os.set(1e24);
        vm.prank(admin);
        mkt.listAsset(address(stock), address(ngn), IPriceOracle(address(os)), 3600, 300, true);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        stock.mint(address(v), 1e18);
        vm.prank(bob);
        mkt.includeAsset(id, address(stock));
        MockAdapter sale = new MockAdapter(oUsdc);
        vm.prank(admin);
        mkt.setAdapter(address(sale), true);
        vm.warp(vm.getBlockTimestamp() + 1 days);
        oUsdc.set(900e36);
        vm.startPrank(keeper);
        mkt.marginCall(id);
        mkt.liquidate(id, address(usdc), 1_000e6, sale, "");
        assertEq(usdc.balanceOf(address(v)), 9_000e6);
        os.setAt(0, 0);                                                         // no price at all
        mkt.liquidate(id, address(usdc), 1_000e6, sale, "");                    // the last price used here, half as much again
        vm.stopPrank();
        vm.prank(admin);
        mkt.listAsset(address(stock), address(ngn), IPriceOracle(address(os)), 3600, 300, false);
        vm.prank(keeper);
        mkt.liquidate(id, address(usdc), 1_000e6, sale, "");                    // off the list, it counts for nothing
        assertEq(mkt.ltvBps(id), mkt.callLtvBps(id));
    }

    /// The borrower has the benefit of the doubt on an old price: half as much again.
    function test_M1_an_old_price_counts_for_more_not_less() public {
        MockOracle os = new MockOracle();
        MockToken stock = new MockToken("STOCK", 18);
        os.set(1500e24);                                                        // 1,500 naira each
        vm.prank(admin);
        mkt.listAsset(address(stock), address(ngn), IPriceOracle(address(os)), 3600, 300, true);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 5_000e6);
        stock.mint(address(v), 5_000e18);
        address[] memory xs = new address[](2);
        uint256[] memory qs = new uint256[](2);
        (xs[0], xs[1], qs[0], qs[1]) = (address(usdc), address(stock), 5_000e6, 5_000e18);
        uint256 id = _borrowMany(bob, ngnOffer, v, xs, qs, 9_000_000e6);
        assertEq(mkt.callLtvBps(id), 6000);
        vm.warp(vm.getBlockTimestamp() + 2 hours);
        oUsdc.set(oUsdc.price());
        assertEq(mkt.callLtvBps(id), 4800);
    }

    function test_M9_signed_levels_stay_within_range_of_the_loans_own() public {
        LombardVault v = _vault(bob);
        btc.mint(address(v), 10e8);
        uint256 id = _borrow(bob, ngnOffer, v, address(btc), 10e8, 135_000_000e6);
        vm.expectRevert(LombardMarketV2.BadLevels.selector);
        this.levels(id, 2, 3, 1);
        vm.expectRevert(LombardMarketV2.BadLevels.selector);
        this.levels(id, 9100, 9200, 9000);
        this.levels(id, 6000, 7000, 5000);
        vm.warp(vm.getBlockTimestamp() + 1 days);
        this.levels(id, 5000, 6000, 4000);                                       // 2000 from the opening, not from the last
        vm.warp(vm.getBlockTimestamp() + 1 days);
        vm.expectRevert(LombardMarketV2.BadLevels.selector);
        this.levels(id, 4999, 5999, 3999);
    }

    function levels(uint256 id, uint16 c, uint16 l, uint16 g) external { _levels(id, c, l, g); }

    function test_L1_refresh_does_not_wipe_a_call_made_on_a_pending_level() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        _levels(id, 5000, 7000, 4000);
        vm.prank(keeper);
        mkt.marginCall(id);
        vm.prank(bob);
        mkt.refresh(id);
        assertGt(mkt.loan(id).callDeadline, 0);
        usdc.mint(address(v), 3_000e6);                                          // 46%: answered
        mkt.refresh(id);
        assertEq(mkt.loan(id).callDeadline, 0);
    }

    function test_L2_interest_is_simple_and_exact_however_often_it_is_touched() public {
        LombardVault v = _vault(bob);
        btc.mint(address(v), 1e8);
        uint256 id = _borrow(bob, usdOffer, v, address(btc), 1e8, 300e6);         // $300 at 10%
        uint256 s = vm.getBlockTimestamp();
        uint256 snap = vm.snapshotState();
        vm.warp(s + 30 days);
        uint256 untouched = mkt.loan(id).debt;
        vm.revertToState(snap);
        for (uint256 i = 1; i <= 2_000; ++i) {
            vm.warp(s + i);
            mkt.refresh(id);
        }
        assertEq(mkt.loan(id).debt, 300e6 + uint256(300e6) * 1000 * 2_000 / (10_000 * 365 days));
        for (uint256 i = 1; i <= 30; ++i) {
            vm.warp(s + i * 1 days);
            mkt.refresh(id);
        }
        assertEq(mkt.loan(id).debt, untouched);
        // interest is paid first, then principal
        usdc.mint(bob, 1_000e6);
        vm.startPrank(bob);
        usdc.approve(address(mkt), type(uint256).max);
        mkt.repay(id, 1e6);
        vm.stopPrank();
        assertEq(mkt.loan(id).principal, 300e6);
        assertEq(mkt.loan(id).debt, untouched - 1e6);
    }

    function test_L3_a_blocked_vault_does_not_stop_a_sale() public {
        BlockableToken b = new BlockableToken();
        MockOracle o = new MockOracle();
        o.set(1e36);
        vm.prank(admin);
        mkt.listAsset(address(usdc), address(b), IPriceOracle(address(o)), 365 days, 100, true);
        uint64 off = _offer(MockToken(address(b)), 1000);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, off, v, address(usdc), 10_000e6, 5_000e6);
        MockAdapter sale = new MockAdapter(o);
        vm.prank(admin);
        mkt.setAdapter(address(sale), true);
        b.setBlocked(address(v), true);
        vm.warp(vm.getBlockTimestamp() + 91 days);
        uint256 debt = mkt.loan(id).debt;
        vm.prank(keeper);
        mkt.liquidate(id, address(usdc), debt + 1e6, sale, "");
        assertFalse(mkt.loan(id).open);
        assertEq(mkt.owed(address(v), address(b)), 1e6);
        b.setBlocked(address(v), false);
        mkt.claim(address(v), IERC20(address(b)));
        assertEq(b.balanceOf(address(v)), 1e6);
    }

    function test_L4_what_a_pool_did_not_take_goes_back() public {
        PoolAdapter pa = new PoolAdapter(admin, address(new ShallowRouter(ngn, 9800)), false);
        vm.startPrank(admin);
        mkt.setAdapter(address(pa), true);
        pa.setCaller(address(mkt), true);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        btc.mint(address(v), 1e8);
        uint256 id = _borrow(bob, ngnOffer, v, address(btc), 1e8, 85_000_000e6);
        vm.warp(vm.getBlockTimestamp() + 91 days);
        oBtc.set(oBtc.price());
        bytes memory path = abi.encodePacked(address(btc), uint24(3000), address(ngn));
        vm.prank(keeper);
        mkt.liquidate(id, address(btc), 0.5e8, ISwapAdapter(address(pa)), abi.encodePacked(uint256(0), path));
        assertEq(btc.balanceOf(address(pa)), 0);
        assertEq(btc.balanceOf(address(mkt)), 0);
        assertEq(btc.balanceOf(address(v)), 0.51e8);
        Swapper sw = new Swapper(address(new ShallowRouter(ngn, 9800)));
        btc.mint(bob, 1e8);
        vm.startPrank(bob);
        btc.approve(address(sw), 1e8);
        sw.swap(address(btc), address(ngn), 1e8, 1, path);
        vm.stopPrank();
        assertEq(btc.balanceOf(address(sw)), 0);
        assertEq(btc.balanceOf(bob), 0.02e8);
    }

    function test_L7_only_the_lender_writes_off_a_loan_and_the_vault_is_free() public {
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        uint256 id = _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        vm.prank(bob);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.writeOff(id);
        vm.prank(lender);
        mkt.writeOff(id);
        assertFalse(mkt.loan(id).open);
        assertEq(mkt.loan(id).debt, 0);
        assertFalse(mkt.busy(address(v)));
        vm.prank(lender);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.writeOff(id);
    }

    function test_a_sale_does_not_overshoot_the_target() public {
        vm.prank(admin);
        mkt.listAsset(address(btc), address(ngn), IPriceOracle(address(oBtc)), 3600, 1500, true);
        LombardVault v = _vault(bob);
        btc.mint(address(v), 1e8);
        uint256 id = _borrow(bob, ngnOffer, v, address(btc), 1e8, 85_000_000e6);
        oBtc.set(uint256(70_000) * 1500 * 1e6 * 1e36 / 1e8);
        MockAdapter sale = new MockAdapter(oBtc);
        vm.prank(admin);
        mkt.setAdapter(address(sale), true);
        uint256 value = 105_000_000e6;
        uint256 raise = (85_000_000e6 - value * 6000 / 10000) * 10000 / 4000;
        vm.prank(keeper);
        vm.expectRevert(LombardMarketV2.TooMuch.selector);
        mkt.liquidate(id, address(btc), raise * 1e8 / value * 10000 / 8500, sale, "");
        vm.prank(keeper);
        mkt.liquidate(id, address(btc), raise * 1e8 / value, sale, "");
        assertApproxEqAbs(mkt.ltvBps(id), 6000, 2);
    }

    // ---------------------------------------------------------------- the vault's DeFi calls

    function test_M5_pledged_lending_receipts_stay_and_are_never_listed() public {
        AavePool pool = new AavePool();
        MockOracle o = new MockOracle();
        o.set(1500e36);
        AToken aT = pool.a();
        vm.startPrank(admin);
        factory.setDefiVenue(address(pool), true);
        mkt.listAsset(address(aT), address(ngn), IPriceOracle(address(o)), 3600, 100, true);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        vm.prank(bob);
        v.aaveSupply(address(pool), address(usdc), 10_000e6);
        _borrow(bob, ngnOffer, v, address(aT), 10_000e6, 9_000_000e6);
        vm.prank(bob);
        vm.expectRevert(PLEDGED);
        v.aaveWithdraw(address(pool), address(usdc), 1);
        aT.setReal();                                                            // it says it is a receipt, as Aave's do
        vm.prank(admin);
        vm.expectRevert(LombardMarketV2.NotAllowed.selector);
        mkt.listAsset(address(aT), address(ngn), IPriceOracle(address(o)), 3600, 100, true);
    }

    function test_M6_aave_borrow_sends_only_what_the_pool_paid() public {
        HollowPool pool = new HollowPool();
        vm.prank(admin);
        factory.setDefiVenue(address(pool), true);
        LombardVault v = _vault(bob);
        usdc.mint(address(v), 10_000e6);
        _borrow(bob, ngnOffer, v, address(usdc), 10_000e6, 9_000_000e6);
        vm.prank(bob);
        v.aaveBorrow(address(pool), address(usdc), 10_000e6, bob);
        assertEq(usdc.balanceOf(bob), 0);
        assertEq(usdc.balanceOf(address(v)), 10_000e6);
    }

    function test_M6_additions_to_the_lists_wait_and_removals_do_not() public {
        for (uint160 i = 0x51; i < 0x54; ++i) vm.etch(address(i), hex"00");
        vm.prank(admin);
        vm.expectRevert(VaultFactory.NotReady.selector);                         // nothing is there
        factory.setDefiVenue(address(0x54), true);
        vm.prank(admin);
        factory.setDefiVenue(address(0x51), true);
        assertTrue(factory.defiVenue(address(0x51)), "before the first vault: at once");
        _vault(bob);
        vm.startPrank(admin);
        factory.setDefiVenue(address(0x52), true);
        factory.setBridgeAdapter(address(0x53), true);
        assertFalse(factory.defiVenue(address(0x52)));
        vm.warp(vm.getBlockTimestamp() + 1 days);
        factory.setDefiVenue(address(0x52), true);                                  // asking again changes nothing
        vm.warp(vm.getBlockTimestamp() + 1 days);
        assertTrue(factory.defiVenue(address(0x52)));
        assertTrue(factory.bridgeAdapter(address(0x53)));
        factory.setDefiVenue(address(0x52), false);
        factory.setBridgeAdapter(address(0x53), false);
        assertFalse(factory.defiVenue(address(0x52)));
        assertFalse(factory.bridgeAdapter(address(0x53)));
        vm.stopPrank();
    }

    function test_L8_native_coin_does_not_leave_through_its_own_erc20() public {
        WrappedNative w = new WrappedNative("Wrapped", "W");
        NativeErc20View n = new NativeErc20View();
        vm.allowCheatcodes(address(n));
        MockOracle o = new MockOracle();
        o.set(3000 * 1500 * 1e6 * 1e18);
        vm.startPrank(admin);
        factory.setWrappedNative(address(w));
        mkt.listAsset(address(w), address(ngn), IPriceOracle(address(o)), 3600, 100, true);
        vm.stopPrank();
        LombardVault v = _vault(bob);
        vm.deal(address(v), 1 ether);
        _borrow(bob, ngnOffer, v, address(w), 1 ether, 2_000_000e6);
        vm.prank(bob);
        vm.expectRevert(PLEDGED);
        v.withdraw(address(n), 1 ether, bob);
    }

    // ---------------------------------------------------------------- the factory

    function test_L5_nobody_fixes_another_owners_vault_to_the_outgoing_code() public {
        address next = address(new LombardVault());
        vm.prank(admin);
        factory.proposeImplementation(next);
        vm.prank(thief);
        vm.expectRevert(VaultFactory.OwnerOnly.selector);
        factory.create(bob);
        vm.prank(lender);
        factory.create(lender);                                                  // one's own, still possible
        vm.warp(vm.getBlockTimestamp() + 7 days);
        vm.prank(bob);
        address v = factory.create(bob);                                         // due: it activates by itself
        assertEq(factory.implementation(), next);
        bytes memory c = v.code;
        address got;
        assembly { got := shr(96, mload(add(c, 42))) }
        assertEq(got, next);
    }

    function test_the_admin_can_stop_new_vaults_at_once() public {
        vm.expectRevert(VaultFactory.AdminOnly.selector);
        factory.setPaused(true);
        vm.prank(admin);
        factory.setPaused(true);
        vm.prank(bob);
        vm.expectRevert(VaultFactory.CreationPaused.selector);
        factory.create(bob);
        vm.prank(admin);
        factory.setPaused(false);
        vm.prank(bob);
        factory.create(bob);
    }

    // ---------------------------------------------------------------- bridges

    function test_L9_bridges_refuse_unlisted_routes_and_dear_ones() public {
        CctpAdapter c = new CctpAdapter(admin, new MockMessengerB(), address(usdc));
        Usdt0Adapter u = new Usdt0Adapter(admin, new MockOft(IERC20(address(usdc))), address(usdc));
        AcrossAdapter x = new AcrossAdapter(admin, new MockSpoke());
        usdc.mint(address(this), 1_000e6);
        usdc.approve(address(c), type(uint256).max);
        usdc.approve(address(u), type(uint256).max);
        usdc.approve(address(x), type(uint256).max);
        vm.expectRevert(CctpAdapter.NotADestination.selector);
        c.bridge(address(usdc), 100e6, bob, abi.encode(uint32(5), uint256(0), uint32(2000)));       // Solana
        vm.expectRevert(Usdt0Adapter.NotADestination.selector);
        u.bridge(address(usdc), 100e6, bob, abi.encode(uint32(5), uint256(100e6), bytes("")));
        vm.expectRevert(AcrossAdapter.NotADestination.selector);
        x.bridge(address(usdc), 100e6, bob, _across(address(9), 100e6, 10));
        vm.startPrank(admin);
        c.setDestination(6, true);
        u.setDestination(30110, true);
        x.setRoute(address(usdc), 10, address(9), 0.99e18);
        vm.stopPrank();
        vm.expectRevert(CctpAdapter.TooCostly.selector);
        c.bridge(address(usdc), 100e6, bob, abi.encode(uint32(6), uint256(0.5e6 + 1), uint32(1000)));
        vm.expectRevert(Usdt0Adapter.TooCostly.selector);
        u.bridge(address(usdc), 100e6, bob, abi.encode(uint32(30110), uint256(99.5e6 - 1), bytes("")));
        vm.expectRevert(AcrossAdapter.TooCostly.selector);
        x.bridge(address(usdc), 100e6, bob, _across(address(9), 99e6 - 1, 10));
        vm.expectRevert(AcrossAdapter.NotADestination.selector);
        x.bridge(address(usdc), 100e6, bob, _across(address(8), 100e6, 10));                       // another token there
        c.bridge(address(usdc), 100e6, bob, abi.encode(uint32(6), uint256(0.5e6), uint32(1000)));
        u.bridge(address(usdc), 100e6, bob, abi.encode(uint32(30110), uint256(99.5e6), bytes("")));
        x.bridge(address(usdc), 100e6, bob, _across(address(9), 99e6, 10));
        assertEq(usdc.balanceOf(address(this)), 700e6);
    }

    function _across(address outToken, uint256 out, uint256 chain) internal view returns (bytes memory) {
        return abi.encode(outToken, out, chain, address(0), uint32(block.timestamp), uint32(block.timestamp + 1 hours), uint32(0));
    }

    function _borrowMany(address who, uint64 offer, LombardVault v, address[] memory xs, uint256[] memory qs, uint256 amount)
        internal returns (uint256 id)
    {
        LombardMarketV2.LoanTerms memory t = LombardMarketV2.LoanTerms(who, offer, keccak256(abi.encode(address(v), xs, qs)), amount, 6500,
            LombardMarketV2.Levels(7000, 8000, 6000), nonce++, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), uint16(7000), uint16(8000), uint16(6000)));
        bytes memory sig = _sign(keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount,
            t.maxLtvBps, lh, t.nonce, t.deadline)));
        vm.prank(who);
        (id,) = mkt.borrow(t, sig, address(v), xs, qs, who);
    }
}

/// Stock prices: how far, how fast and by whom.
contract ReviewStocksTest is ReviewBase {
    StockMarkets sm;
    MiniMorpho morpho;
    address feed;
    MockToken nvda;
    address irm = address(0x1235);
    uint256 constant P = 100e24;

    function setUp() public override {
        super.setUp();
        morpho = new MiniMorpho(irm);
        sm = new StockMarkets(admin, IMorphoCreate(address(morpho)), keeper, true);
        vm.prank(admin);
        sm.setMaxStep(2500);
        nvda = new MockToken("NVDAx", 18);
        vm.prank(admin);
        (, feed) = sm.open(address(nvda), address(usdc), "NVDA", P, irm, 0.625e18);
        vm.warp(vm.getBlockTimestamp() + 1 days);
    }

    function _now(uint256 n) internal view returns (uint256[] memory ats) {
        ats = new uint256[](n);
        for (uint256 i; i < n; ++i) ats[i] = vm.getBlockTimestamp();
    }

    function _push(address who, uint256 p) internal {
        (address[] memory f, uint256[] memory q) = _one(feed, p);
        vm.prank(who);
        sm.push(f, q, _now(f.length));
    }

    function test_M2_two_pushes_either_side_of_a_window_stay_within_the_step() public {
        _push(keeper, P);
        vm.warp(vm.getBlockTimestamp() + 10 minutes - 1);
        _push(keeper, P * 75 / 100);
        vm.warp(vm.getBlockTimestamp() + 1);
        _push(keeper, P * 5625 / 10000);                                         // left out
        assertEq(StockPriceFeed(feed).price(), P * 75 / 100);
    }

    /// Whatever the keeper pushes and whenever, no two prices within ten minutes are more than 25% apart.
    function testFuzz_M2_no_ten_minutes_see_more_than_the_step(uint256 seed) public {
        uint256[60] memory at;
        uint256[60] memory px;
        for (uint256 i; i < 60; ++i) {
            uint256 r = uint256(keccak256(abi.encode(seed, i)));
            vm.warp(vm.getBlockTimestamp() + (r >> 8) % 7 minutes);
            (uint256 low, uint256 high) = sm.bounds(feed);
            _push(keeper, r % 3 == 0 ? low : r % 3 == 1 ? high : low + (r >> 40) % (high - low + 1));
            (at[i], px[i]) = (vm.getBlockTimestamp(), StockPriceFeed(feed).price());
            // every price in force in the last ten minutes, the one standing at their start included
            for (uint256 j = i; j > 0; --j) {
                assertLe(px[i], px[j - 1] * 12_501 / 10_000);
                assertGe(px[i], px[j - 1] * 7_499 / 10_000);
                if (at[j - 1] + 10 minutes <= at[i]) break;
            }
        }
    }

    function test_M2_the_step_follows_the_markets_ltv() public {
        MockToken amd = new MockToken("AMDx", 18);
        vm.prank(admin);
        (, address f77) = sm.open(address(amd), address(usdc), "AMD", P, irm, 0.77e18);
        assertEq(sm.stepOf(feed), 3000);                                         // and never more than maxStepBps
        assertEq(sm.stepOf(f77), 1493);                                          // half of the 29.87% above 77%
    }

    function test_M3_the_owners_split_price_is_where_the_keeper_starts() public {
        _push(keeper, P);
        _push(admin, P / 10);
        (uint256 low, uint256 high) = sm.bounds(feed);
        assertEq(low, P / 10 * 75 / 100);
        assertEq(high, P / 10 * 125 / 100);
        _push(keeper, P);                                                        // the old price: left out
        assertEq(StockPriceFeed(feed).price(), P / 10);
        _push(keeper, P / 10 * 101 / 100);
        assertEq(StockPriceFeed(feed).price(), P / 10 * 101 / 100);
    }

    function test_M4_only_the_owner_opens_and_retires_a_market() public {
        MockToken tsla = new MockToken("TSLAx", 18);
        MockOracle e = new MockOracle();
        e.set(1);
        vm.startPrank(keeper);
        vm.expectRevert();
        sm.openWithOracle(address(tsla), address(usdc), "TSLA", address(e), irm, 0.625e18);
        vm.expectRevert();
        sm.open(address(tsla), address(usdc), "TSLA", P, irm, 0.625e18);
        vm.expectRevert();
        sm.retire(address(nvda), address(usdc));
        vm.stopPrank();
        vm.startPrank(admin);
        sm.retire(address(nvda), address(usdc));
        (address f,,) = sm.opened(address(nvda), address(usdc));
        assertEq(f, address(0));
        address expected = sm.feedAddress(address(nvda), address(usdc));
        (, f) = sm.open(address(nvda), address(usdc), "NVDA", P, irm, 0.625e18);
        assertEq(f, expected);
        assertTrue(f != feed);
        vm.expectRevert(StockMarkets.NotEnabled.selector);
        sm.retire(address(tsla), address(usdc));
        vm.stopPrank();
    }

    function test_L6_one_price_out_of_bounds_does_not_stop_the_batch() public {
        MockToken amd = new MockToken("AMDx", 18);
        vm.prank(admin);
        (, address f2) = sm.open(address(amd), address(usdc), "AMD", P, irm, 0.625e18);
        address[] memory f = new address[](2);
        uint256[] memory q = new uint256[](2);
        (f[0], f[1], q[0], q[1]) = (f2, feed, P * 70 / 100, P * 101 / 100);
        vm.expectEmit();
        emit StockMarkets.Skipped(f2, P * 70 / 100);
        vm.prank(keeper);
        sm.push(f, q, _now(f.length));
        assertEq(StockPriceFeed(f2).price(), P);
        assertEq(StockPriceFeed(feed).price(), P * 101 / 100);
        assertEq(StockPriceFeed(feed).updater(), keeper);
        f[0] = address(oBtc);
        vm.prank(keeper);
        vm.expectRevert(abi.encodeWithSelector(StockMarkets.BadPrice.selector, address(oBtc)));
        sm.push(f, q, _now(f.length));
    }
}

contract Aggregator is IAggregatorV3 {
    uint8 public immutable decimals;
    int256 a;
    uint256 since;
    uint256 at;
    bool dead;

    constructor(uint8 d, int256 x) { (decimals, a, since, at) = (d, x, 1, block.timestamp); }
    function set(int256 x, uint256 s, uint256 t) external { (a, since, at) = (x, s, t); }
    function kill() external { dead = true; }

    function latestRoundData() external view returns (uint80, int256, uint256, uint256, uint80) {
        require(!dead);
        return (1, a, since, at, 1);
    }
}

/// Chainlink's feeds as the market's price.
contract ChainlinkOracleTest is ReviewBase {
    Aggregator btcUsd;
    Aggregator ngnUsd;
    Aggregator up;

    function setUp() public override {
        super.setUp();
        btcUsd = new Aggregator(8, 90_000e8);
        ngnUsd = new Aggregator(8, 66667);                                        // $0.00066667
        up = new Aggregator(0, 0);
    }

    function _btc(address loan, bool priced) internal returns (ChainlinkOracle) {
        ChainlinkOracle.Feed memory none;
        return new ChainlinkOracle(address(btc), loan, ChainlinkOracle.Feed(btcUsd, 1 hours, 1_000e8, 10_000_000e8),
            priced ? ChainlinkOracle.Feed(ngnUsd, 25 hours, 1e4, 1e6) : none, up);
    }

    function test_the_price_is_loan_units_per_asset_unit() public {
        ChainlinkOracle o = _btc(address(usdc), false);
        (uint256 p, uint256 at) = o.latest();
        assertEq(p, uint256(90_000e6) * 1e36 / 1e8);
        assertEq(at, block.timestamp);
        assertEq(o.price(), p);
        (p,) = _btc(address(ngn), true).latest();                                 // BTC in naira
        assertApproxEqRel(p, uint256(135_000_000e6) * 1e36 / 1e8, 0.0001e18);
    }

    function _refused(ChainlinkOracle o) internal {
        (, uint256 at) = o.latest();
        assertEq(at, 0);
        vm.expectRevert(ChainlinkOracle.NoPrice.selector);
        o.price();
    }

    function test_old_absurd_or_missing_answers_are_refused() public {
        ChainlinkOracle o = _btc(address(ngn), true);
        uint256 t = vm.getBlockTimestamp() + 2 hours;
        vm.warp(t);
        _refused(o);                                                              // BTC's answer is old
        btcUsd.set(90_000e8, 1, t);
        (, uint256 at) = o.latest();
        assertEq(at, t);                                                          // each feed within its own age: a price for now
        btcUsd.set(999e8, 1, t);
        _refused(o);
        btcUsd.set(-1, 1, t);
        _refused(o);
        btcUsd.set(90_000e8, 1, t + 1);
        _refused(o);
        btcUsd.set(90_000e8, 1, t);
        ngnUsd.set(1e7, 1, t);
        _refused(o);
        ngnUsd.set(66667, 1, t);
        o.price();
        btcUsd.kill();
        _refused(o);
    }

    function test_nothing_is_sold_while_the_network_was_down_or_just_back() public {
        ChainlinkOracle o = _btc(address(usdc), false);
        uint256 t = vm.getBlockTimestamp();
        up.set(1, t, t);
        _refused(o);
        up.set(0, t, t);
        vm.warp(t + 59 minutes);
        _refused(o);
        vm.warp(t + 1 hours);
        o.price();
        up.kill();
        _refused(o);
    }

    /// Chainlink's uptime feed says "up, since 0" while a round is not finished: not an answer.
    function test_an_uptime_feed_without_a_start_is_not_an_answer() public {
        ChainlinkOracle o = _btc(address(usdc), false);
        o.price();
        up.set(0, 0, vm.getBlockTimestamp());
        _refused(o);
    }

    function test_a_wrong_setup_is_refused() public {
        ChainlinkOracle.Feed memory none;
        vm.expectRevert(ChainlinkOracle.BadFeed.selector);
        new ChainlinkOracle(address(btc), address(usdc), none, none, up);
        vm.expectRevert(ChainlinkOracle.BadFeed.selector);
        new ChainlinkOracle(address(btc), address(usdc), ChainlinkOracle.Feed(btcUsd, 1 hours, 1, 2), none, up);      // outside its range today
        vm.expectRevert(ChainlinkOracle.BadFeed.selector);
        new ChainlinkOracle(address(btc), address(usdc), ChainlinkOracle.Feed(btcUsd, 1 hours, 1_000e8, 10_000_000e8),
            ChainlinkOracle.Feed(ngnUsd, 0, 1, 2), up);
    }

    /// End to end: a loan priced by Chainlink, sold when its price falls.
    function test_the_market_lends_and_sells_on_chainlink() public {
        ChainlinkOracle o = _btc(address(usdc), false);
        MockAdapter sale = new MockAdapter(oBtcUsd);
        vm.startPrank(admin);
        mkt.listAsset(address(btc), address(usdc), IPriceOracle(address(o)), 1 hours, 300, true);
        mkt.setAdapter(address(sale), true);
        vm.stopPrank();
        address bob = address(0xB0B);
        LombardVault v = _vault(bob);
        btc.mint(address(v), 1e8);
        uint256 id = _borrow(bob, usdOffer, v, address(btc), 1e8, 55_000e6);
        btcUsd.set(65_000e8, 1, block.timestamp);
        oBtcUsd.set(uint256(65_000e6) * 1e36 / 1e8);
        vm.prank(keeper);
        mkt.liquidate(id, address(btc), 0.3e8, sale, "");
        assertEq(btc.balanceOf(address(v)), 0.7e8);
    }
}
