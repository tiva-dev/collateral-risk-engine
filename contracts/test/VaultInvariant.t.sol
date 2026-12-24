// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault, LoanTermsLite, LevelsLite} from "../src/v2/LombardVault.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {MockToken, MockOracle, MockAdapter} from "./Mocks.sol";
import {MockMorpho} from "./VaultDefi.t.sol";
import {MockAave, PaidBridge} from "./VaultPledge.t.sol";

/// A hostile owner: every function an owner can call, in any order, with any amounts.
contract HostileOwner is Test {
    LombardVault public v;
    LombardMarketV2 mkt;
    MockMorpho morpho;
    MockAave aave;
    PaidBridge bridge;
    MockToken usdc;
    MockToken btc;
    WrappedNative weth;
    MarketParams[2] ps;
    LoanTermsLite t;
    bytes sig;
    address[] xs;
    uint256[] qs;
    uint256 public calls;

    constructor(LombardMarketV2 m, MockMorpho mo, MockAave av, PaidBridge br, MockToken u, MockToken b, WrappedNative w) {
        (mkt, morpho, aave, bridge, usdc, btc, weth) = (m, mo, av, br, u, b, w);
        ps[0] = MarketParams(address(u), address(b), address(1), address(1), 0.86e18);
        ps[1] = MarketParams(address(b), address(u), address(1), address(1), 0.86e18);
    }

    receive() external payable {}

    function use(LombardVault v_) external { v = v_; }

    function terms(LoanTermsLite calldata t_, bytes calldata s, address[] calldata a, uint256[] calldata q) external {
        (t, sig, xs, qs) = (t_, s, a, q);
    }

    function _token(uint256 k) internal view returns (address) {
        return k % 3 == 0 ? address(usdc) : k % 3 == 1 ? address(btc) : address(weth);
    }

    function withdraw(uint256 k, uint256 amt) external {
        calls++;
        address x = _token(k);
        v.withdraw(x, bound(amt, 0, IERC20(x).balanceOf(address(v)) + address(v).balance), address(this));
    }

    function withdrawNative(uint256 amt) external { calls++; v.withdrawNative(bound(amt, 0, 100 ether), payable(address(this))); }

    function sendAway(uint256 k, uint256 amt) external {
        calls++;
        address x = _token(k);
        v.bridge(address(bridge), x, bound(amt, 0, IERC20(x).balanceOf(address(v)) + address(v).balance), address(this), "");
    }

    function morphoSupply(uint256 k, uint256 amt) external { calls++; v.morphoSupplyCollateral(address(morpho), ps[k % 2], bound(amt, 0, 1e13)); }
    function morphoBorrow(uint256 k, uint256 amt) external { calls++; v.morphoBorrow(address(morpho), ps[k % 2], bound(amt, 0, 1e13), address(this)); }
    function morphoRepay(uint256 k, uint256 amt) external { calls++; v.morphoRepay(address(morpho), ps[k % 2], bound(amt, 0, 1e13), 0); }
    function morphoBack(uint256 k, uint256 amt) external { calls++; v.morphoWithdrawCollateral(address(morpho), ps[k % 2], bound(amt, 0, 1e13)); }
    function aaveRepay(uint256 k, uint256 amt) external { calls++; v.aaveRepay(address(aave), _token(k), bound(amt, 0, 1e13)); }
    function refinanceIn(uint256 k, uint256 debt, uint256 c) external {
        calls++;
        v.refinanceMorphoToLombard(address(morpho), ps[k % 2], bound(debt, 0, 1e13), bound(c, 0, 1e13), t, sig, xs, qs);
    }
    function refinanceOut(uint256 k, uint256 loanId, uint256 debt, uint256 c, uint256 b) external {
        calls++;
        v.refinanceLombardToMorpho(address(morpho), ps[k % 2], bound(loanId, 0, 2), bound(debt, 0, 1e13), bound(c, 0, 1e13), bound(b, 0, 1e13));
    }
    function include(uint256 k) external { calls++; mkt.includeAsset(0, _token(k)); }
    function give(uint256 k, uint256 amt) external {
        calls++;
        if (k % 2 == 0) usdc.mint(address(v), bound(amt, 0, 1e13));
        else { vm.deal(address(this), 1 ether); (bool ok,) = address(v).call{value: 1 ether}(""); ok; }
    }
    function wrap() external { calls++; v.wrapNative(); }
}

/// While a Lombard loan is open, nothing a vault's owner can do lowers what the loan counts on.
contract VaultInvariantTest is Test {
    LombardMarketV2 mkt;
    MockToken usdc;
    MockToken btc;
    WrappedNative weth;
    HostileOwner bad;
    LombardVault v;
    uint256 constant RISK = 0xA11CE;
    uint256 constant PLEDGED_USDC = 100_000e6;
    uint256 constant PLEDGED_ETH = 10 ether;

    function setUp() public {
        vm.warp(1_800_000_000);
        address admin = address(0x0B);
        VaultFactory factory = new VaultFactory(admin);
        address impl = address(new LombardVault());
        mkt = new LombardMarketV2(admin, vm.addr(RISK), address(0x4EE9), factory);
        usdc = new MockToken("USDC", 6);
        btc = new MockToken("BTC", 8);
        weth = new WrappedNative("Wrapped Ether", "WETH");
        MockToken ngn = new MockToken("NGN", 6);
        MockOracle o = new MockOracle();
        o.set(1500e36);
        MockOracle oe = new MockOracle();
        oe.set(4_500_000e6 * 1e18);
        MockMorpho morpho = new MockMorpho();
        MockAave aave = new MockAave();
        PaidBridge br = new PaidBridge();
        vm.startPrank(admin);
        factory.proposeImplementation(impl);
        factory.setMarket(address(mkt));
        factory.setWrappedNative(address(weth));
        factory.setDefiVenue(address(morpho), true);
        factory.setDefiVenue(address(aave), true);
        factory.setBridgeAdapter(address(br), true);
        mkt.listAsset(address(usdc), address(ngn), IPriceOracle(address(o)), 365 days, 100, true);
        mkt.listAsset(address(btc), address(ngn), IPriceOracle(address(o)), 365 days, 100, true);
        mkt.listAsset(address(weth), address(ngn), IPriceOracle(address(oe)), 365 days, 100, true);
        vm.stopPrank();
        ngn.mint(address(this), 1e18);
        ngn.approve(address(mkt), type(uint256).max);
        uint64 off = mkt.postOffer(IERC20(address(ngn)), true, new address[](0), 0, 1000, 90 days, 1 days, true, 1e17);

        bad = new HostileOwner(mkt, morpho, aave, br, usdc, btc, weth);
        v = LombardVault(payable(factory.create(address(bad))));
        bad.use(v);
        aave.setDebt(address(v), 1e13);
        usdc.mint(address(v), PLEDGED_USDC);
        btc.mint(address(v), 5e8);                                     // free to use
        vm.deal(address(v), PLEDGED_ETH);
        address[] memory a = new address[](2);
        uint256[] memory q = new uint256[](2);
        (a[0], a[1], q[0], q[1]) = (address(usdc), address(weth), PLEDGED_USDC, PLEDGED_ETH);
        _sign(off, a, q, 1);
        (LombardMarketV2.LoanTerms memory t, bytes memory s) = (_last.t, _last.s);
        vm.prank(address(bad));
        mkt.borrow(t, s, address(v), a, q, address(bad));
        _sign(off, a, q, 2);                                           // and a second set of good terms to misuse
        targetContract(address(bad));
        bytes4[] memory f = new bytes4[](2);
        (f[0], f[1]) = (HostileOwner.use.selector, HostileOwner.terms.selector);
        excludeSelector(FuzzSelector(address(bad), f));
    }

    struct Signed { LombardMarketV2.LoanTerms t; bytes s; }
    Signed _last;

    function _sign(uint64 off, address[] memory a, uint256[] memory q, uint64 nonce) internal {
        LevelsLite memory lv = LevelsLite(7000, 8000, 6000);
        LoanTermsLite memory t = LoanTermsLite(address(bad), off, keccak256(abi.encode(address(v), a, q)), 50_000_000e6, 6500, lv,
                                               nonce, uint64(block.timestamp + 365 days));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh, t.nonce, t.deadline))));
        (uint8 vv, bytes32 r, bytes32 s) = vm.sign(RISK, d);
        _last.t = LombardMarketV2.LoanTerms(t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps,
                                          LombardMarketV2.Levels(7000, 8000, 6000), t.nonce, t.deadline);
        _last.s = abi.encodePacked(r, s, vv);
        bad.terms(t, _last.s, a, q);
    }

    /// The hostile owner holds no naira, so the loan can't close and everything it counts must stay.
    function invariant_pledged_collateral_never_leaves() public view {
        assertTrue(mkt.loan(0).open);
        assertGe(usdc.balanceOf(address(v)), PLEDGED_USDC);
        assertGe(weth.balanceOf(address(v)) + address(v).balance, PLEDGED_ETH);
    }
}
