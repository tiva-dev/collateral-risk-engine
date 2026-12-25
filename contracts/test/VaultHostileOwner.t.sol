// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault, LoanTermsLite, LevelsLite} from "../src/v2/LombardVault.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {MockToken, MockOracle} from "./Mocks.sol";
import {MockMorpho} from "./VaultDefi.t.sol";
import {MockAave, PaidBridge} from "./VaultPledge.t.sol";

/// A worthless token anyone can deploy: moving it hands control to the attacker in the middle of a call.
contract HookToken is ERC20 {
    HostileOwner immutable a;

    constructor(HostileOwner a_) ERC20("HOOK", "HOOK") { a = a_; }

    function mint(address to, uint256 q) external { _mint(to, q); }

    function transferFrom(address f, address t, uint256 q) public override returns (bool) {
        a.hook();
        return super.transferFrom(f, t, q);
    }
}

/// A vault owner that tries everything, with real signed terms, and calls back in from inside its own token.
contract HostileOwner is Test {
    struct Signed {
        LoanTermsLite t;
        bytes sig;
        address[] xs;
        uint256[] qs;
        bool dollars;
    }

    LombardMarketV2 mkt;
    LombardVault v;
    MockMorpho morpho;
    MockAave aave;
    PaidBridge br;
    MockToken usdc;
    MockToken ngn;
    MockToken btc;
    WrappedNative weth;
    HookToken public hk;
    uint64 ngnOffer;
    uint64 usdOffer;
    uint64 nonce = 1;
    uint256 constant RISK = 0xA11CE;
    Signed[] signed;
    MarketParams[4] ps;                 // the loan token, against: BTC, HOOK (dollars); USDC, HOOK (naira)
    uint256 hookSeed;
    bool armed;
    mapping(string => uint256) public did;

    constructor(LombardMarketV2 m, MockMorpho mo, MockAave av, PaidBridge b, MockToken u, MockToken n, MockToken bt, WrappedNative w) {
        (mkt, morpho, aave, br, usdc, ngn, btc, weth) = (m, mo, av, b, u, n, bt, w);
        hk = new HookToken(this);
        ps[0] = MarketParams(address(u), address(bt), address(1), address(1), 0.86e18);
        ps[1] = MarketParams(address(u), address(hk), address(1), address(1), 0.86e18);
        ps[2] = MarketParams(address(n), address(u), address(1), address(1), 0.86e18);
        ps[3] = MarketParams(address(n), address(hk), address(1), address(1), 0.86e18);
        u.approve(address(m), type(uint256).max);
        n.approve(address(m), type(uint256).max);
    }

    receive() external payable {}

    function use(LombardVault v_, uint64 n, uint64 u) external { (v, ngnOffer, usdOffer) = (v_, n, u); }

    function hook() external {
        if (!armed) return;
        armed = false;                                     // once per call
        did["hooked"]++;
        this.act(hookSeed);
    }

    /// One attempt. Whatever fails, fails alone.
    function act(uint256 seed) public {
        uint256 k = seed % 17;
        uint256 x = uint256(keccak256(abi.encode(seed, "x")));
        uint256 y = uint256(keccak256(abi.encode(seed, "y")));
        if (k == 0) { usdc.mint(address(v), x % 200_000e6); return; }
        if (k == 1) { btc.mint(address(v), x % 2e8); return; }
        if (k == 2) { (bool ok,) = address(v).call{value: x % 5 ether}(""); ok; hk.mint(address(v), 1e24); return; }
        if (k == 3) { _signNow(x); return; }
        if (k == 4 && signed.length > 0) {
            Signed memory s = signed[x % signed.length];
            LombardMarketV2.LoanTerms memory t = LombardMarketV2.LoanTerms(s.t.borrower, s.t.offerId, s.t.portfolio, s.t.amount,
                s.t.maxLtvBps, LombardMarketV2.Levels(7000, 8000, 6000), s.t.nonce, s.t.deadline);
            try mkt.borrow(t, s.sig, address(v), s.xs, s.qs, address(this)) { did["borrowed"]++; } catch {}
            return;
        }
        uint256 id = mkt.loanOf(address(v));
        if (k == 5 && id > 0) { try mkt.repay(id - 1, y % 2 == 0 ? type(uint256).max : x % 1e13) { did["repaid"]++; } catch {} return; }
        if (k == 6) { address z = _any(x); try v.withdraw(z, _some(z, y), address(this)) { did["withdrew"]++; } catch {} return; }
        if (k == 7) { try v.withdrawNative(address(v).balance, payable(address(this))) { did["native"]++; } catch {} return; }
        if (k == 8) { address z = _any(x); try v.bridge(address(br), z, _some(z, y), address(this), "") { did["bridged"]++; } catch {} return; }
        MarketParams memory p = ps[x % 4];
        if (k == 9) { try v.morphoSupplyCollateral(address(morpho), p, _some(p.collateralToken, y)) { did["supplied"]++; } catch {} return; }
        if (k == 10) { try v.morphoBorrow(address(morpho), p, y % 1e11, y % 3 == 0 ? address(v) : address(this)) { did["mborrowed"]++; } catch {} return; }
        if (k == 11) { try v.morphoRepay(address(morpho), p, _some(p.loanToken, y), 0) { did["mrepaid"]++; } catch {} return; }
        if (k == 12) {
            (,, uint128 c) = morpho.position(keccak256(abi.encode(p)), address(v));
            try v.morphoWithdrawCollateral(address(morpho), p, c / 2) { did["mback"]++; } catch {}
            return;
        }
        if (k == 13) { try v.aaveRepay(address(aave), _any(x), y % 1e10) { did["arepaid"]++; } catch {} return; }
        if (k == 14 && signed.length > 0) {                // Morpho to Lombard
            Signed memory s = signed[y % signed.length];
            (, uint128 owes, uint128 c) = morpho.position(keccak256(abi.encode(p)), address(v));
            uint256 flash = y % 5 == 0 ? owes + x % 1e12 : owes;
            try v.refinanceMorphoToLombard(address(morpho), p, flash, c, s.t, s.sig, s.xs, s.qs) { did["refinanced in"]++; } catch {}
            return;
        }
        if (k == 15 && id > 0) {                           // Lombard to Morpho
            uint256 debt = mkt.loan(id - 1).debt;
            uint256 flash = y % 3 == 0 ? debt + x % 1e12 : debt;
            try v.refinanceLombardToMorpho(address(morpho), p, y % 7 == 0 ? 0 : id - 1, flash, _some(p.collateralToken, y | 1), debt) {
                did["refinanced out"]++;
            } catch {}
            return;
        }
        if (k == 16 && id > 0) { try mkt.includeAsset(id - 1, _any(x)) { did["included"]++; } catch {} }
    }

    function step(uint256 seed) external {
        uint256 h = uint256(keccak256(abi.encode(seed, "hook")));
        if (h % 2 == 0) h = h - h % 17 + 4;                // half the time, the call-back opens a loan
        if (seed % 40 == 0) return _aim(h);
        (armed, hookSeed) = (true, h);
        this.act(seed);
        armed = false;
    }

    /// The review's critical finding, step by step, from whatever state the vault is in: free the vault, a
    /// small honest dollar loan, naira terms signed over dollars that then leave, and a refinancing out whose
    /// flash loan is large enough to stand in for them while the attacker's token calls back.
    function _aim(uint256 h) internal {
        uint256 id = mkt.loanOf(address(v));
        if (id > 0) try mkt.repay(id - 1, type(uint256).max) {} catch { return; }
        uint256 free = usdc.balanceOf(address(v));
        if (free > 0) v.withdraw(address(usdc), free, address(this));
        btc.mint(address(v), 1e8);
        _signNow(0);                                       // dollars against BTC
        this.act(_seedFor(4, signed.length - 1));
        id = mkt.loanOf(address(v));
        if (id == 0) return;
        uint256 debt = mkt.loan(id - 1).debt;
        uint256 lent = 1e9 + h % 1e12;
        usdc.mint(address(v), lent);
        _signNow(1);                                       // naira against the dollars held now
        v.withdraw(address(usdc), usdc.balanceOf(address(v)), address(this));
        hk.mint(address(v), 1e18);
        (armed, hookSeed) = (true, _seedFor(4, signed.length - 1));
        try v.refinanceLombardToMorpho(address(morpho), ps[1], id - 1, debt + lent, 1e18, debt) { did["aimed"]++; } catch {}
        armed = false;
    }

    /// A seed whose action is ``k`` and whose choice among the signed terms is ``i``.
    function _seedFor(uint256 k, uint256 i) internal view returns (uint256 seed) {
        for (seed = k;; seed += 17) if (uint256(keccak256(abi.encode(seed, "x"))) % signed.length == i) return seed;
    }

    function _any(uint256 x) internal view returns (address) {
        return x % 3 == 0 ? address(usdc) : x % 3 == 1 ? address(btc) : address(weth);
    }

    function _some(address z, uint256 y) internal view returns (uint256) {
        uint256 b = IERC20(z).balanceOf(address(v)) + (z == address(weth) ? address(v).balance : 0);
        return y % 2 == 0 ? y % (b + 1) : b;
    }

    /// Lombard's honest signer: it signs 64% of what the vault really holds at that moment.
    function _signNow(uint256 x) internal {
        Signed storage s = signed.push();
        s.dollars = x % 3 == 0;
        address a = s.dollars ? address(btc) : x % 3 == 1 ? address(usdc) : address(weth);
        uint256 q = IERC20(a).balanceOf(address(v)) + (a == address(weth) ? address(v).balance : 0);
        s.xs.push(a);
        s.qs.push(q);
        uint256 worth = s.dollars ? q * 900 : a == address(usdc) ? q * 1500 : q * 4_500_000e6 / 1e18;
        LevelsLite memory lv = LevelsLite(7000, 8000, 6000);
        s.t = LoanTermsLite(address(this), s.dollars ? usdOffer : ngnOffer, keccak256(abi.encode(address(v), s.xs, s.qs)),
                            worth * 64 / 100, 6500, lv, nonce++, uint64(block.timestamp + 1 hours));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), s.t.borrower, s.t.offerId, s.t.portfolio, s.t.amount, s.t.maxLtvBps, lh, s.t.nonce, s.t.deadline))));
        (uint8 vv, bytes32 r, bytes32 ss) = vm.sign(RISK, d);
        s.sig = abi.encodePacked(r, ss, vv);
    }
}

/// Prices stand still and no one may take collateral out with Lombard's signature, so an open loan can
/// never be past the 65% it was allowed at opening. Anything the owner does that breaks this took
/// collateral out from under a loan, or opened one against money that was not there.
contract VaultHostileOwnerTest is Test {
    LombardMarketV2 mkt;
    MockToken usdc;
    MockToken ngn;
    HostileOwner bad;
    LombardVault v;
    uint64 ngnOffer;
    uint64 usdOffer;

    function setUp() public {
        vm.warp(1_800_000_000);
        address admin = address(0x0B);
        VaultFactory factory = new VaultFactory(admin);
        address impl = address(new LombardVault());
        mkt = new LombardMarketV2(admin, vm.addr(0xA11CE), address(0x4EE9), factory);
        usdc = new MockToken("USDC", 6);
        ngn = new MockToken("NGN", 6);
        MockToken btc = new MockToken("BTC", 8);
        WrappedNative weth = new WrappedNative("Wrapped Ether", "WETH");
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
        mkt.listAsset(address(usdc), address(ngn), _price(1500e36), 365 days, 100, true);
        mkt.listAsset(address(weth), address(ngn), _price(4_500_000e6 * 1e18), 365 days, 100, true);
        mkt.listAsset(address(btc), address(ngn), _price(1_350_000 * 1e36), 365 days, 100, true);
        mkt.listAsset(address(btc), address(usdc), _price(900e36), 365 days, 100, true);
        vm.stopPrank();
        ngnOffer = _offer(ngn);
        usdOffer = _offer(usdc);
        bad = new HostileOwner(mkt, morpho, aave, br, usdc, ngn, btc, weth);
        vm.prank(address(bad));
        v = LombardVault(payable(factory.create(address(bad))));
        bad.use(v, ngnOffer, usdOffer);
        aave.setDebt(address(v), 1e30);
        vm.deal(address(this), 1_000_000 ether);
        (bool ok,) = address(bad).call{value: 1_000_000 ether}("");
        assertTrue(ok);
    }

    function _price(uint256 p) internal returns (IPriceOracle) {
        MockOracle o = new MockOracle();
        o.set(p);
        return IPriceOracle(address(o));
    }

    function _offer(MockToken t) internal returns (uint64) {
        t.mint(address(this), 1e30);
        t.approve(address(mkt), type(uint256).max);
        return mkt.postOffer(IERC20(address(t)), true, new address[](0), 0, 0, 365 days, 1 days, true, 1e30);
    }

    function _check() internal view {
        uint256 id = mkt.loanOf(address(v));
        if (id > 0) assertLe(mkt.ltvBps(id - 1), 6500, "an open loan lost its collateral");
        assertGe(usdc.balanceOf(address(mkt)), mkt.offer(usdOffer).available, "lenders' dollars");
        assertGe(ngn.balanceOf(address(mkt)), mkt.offer(ngnOffer).available, "lenders' naira");
        assertFalse(v.refinancing());
    }

    function testFuzz_a_hostile_owner_never_uncovers_a_loan(uint256 seed) public {
        for (uint256 i; i < 60; ++i) {
            bad.step(uint256(keccak256(abi.encode(seed, i))));
            _check();
        }
    }

    /// The same, long enough that every kind of call has succeeded: otherwise the test proves nothing about it.
    function test_every_action_succeeds_somewhere_and_no_loan_is_uncovered() public {
        for (uint256 i; i < 6_000; ++i) {
            bad.step(uint256(keccak256(abi.encode("long", i))));
            _check();
        }
        string[14] memory what = ["borrowed", "repaid", "withdrew", "native", "bridged", "supplied", "mborrowed", "mrepaid", "mback",
                                  "arepaid", "refinanced in", "refinanced out", "included", "hooked"];
        for (uint256 i; i < what.length; ++i) {
            emit log_named_uint(what[i], bad.did(what[i]));
            assertGt(bad.did(what[i]), 0, what[i]);
        }
    }
}
