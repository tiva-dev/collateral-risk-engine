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

/// A token anyone can deploy: every move of it hands control to its maker.
contract CallbackToken is ERC20 {
    Colluder immutable a;
    constructor(Colluder a_) ERC20("CB", "CB") { a = a_; }
    function mint(address to, uint256 q) external { _mint(to, q); }
    function transfer(address t, uint256 q) public override returns (bool) { a.hook(); return super.transfer(t, q); }
    function transferFrom(address f, address t, uint256 q) public override returns (bool) { a.hook(); return super.transferFrom(f, t, q); }
    function approve(address s, uint256 q) public override returns (bool) { a.hook(); return super.approve(s, q); }
}

/// A lending pool that checks no health: whatever is asked is paid to the caller.
contract CarelessPool {
    mapping(address => mapping(address => uint256)) public supplied;
    function supply(address t, uint256 q, address o, uint16) external { IERC20(t).transferFrom(msg.sender, address(this), q); supplied[t][o] += q; }
    function withdraw(address t, uint256 q, address to) external returns (uint256) {
        supplied[t][msg.sender] -= q;
        IERC20(t).transfer(to, q);
        return q;
    }
    function borrow(address t, uint256 q, uint256, uint16, address) external { IERC20(t).transfer(msg.sender, q); }
    function repay(address t, uint256 q, uint256, address) external returns (uint256) { IERC20(t).transferFrom(msg.sender, address(this), q); return q; }
}

/// A listed bridge that hands control to the owner before and after, and may keep or give back the fee, or not take the tokens.
contract CallbackBridge {
    Colluder a;
    function set(Colluder a_) external { a = a_; }
    function bridge(address t, uint256 q, address, bytes calldata d) external payable {
        a.hook();
        if (d.length != 1) IERC20(t).transferFrom(msg.sender, address(this), q);
        a.hook();
        if (d.length == 2) { (bool ok,) = msg.sender.call{value: msg.value}(""); ok; }
    }
}

/// The vault's owner and the lender of two by-request offers, one contract, calling back in up to three deep from its
/// token, the bridge and its own receive(). Lombard signs any withdrawal it asks for at 65%.
contract Colluder is Test {
    struct Signed { LoanTermsLite t; bytes sig; address[] xs; uint256[] qs; }
    LombardMarketV2 mkt; LombardVault v; MockMorpho mo; CarelessPool pool; CallbackBridge br;
    MockToken usdc; MockToken ngn; MockToken btc; WrappedNative weth; CallbackToken cb;
    uint64[4] offers;                 // naira, dollars; then the same by request
    Signed[] signed;
    MarketParams[5] ps;
    uint256 rnd; uint256 depth; bool on; uint64 nonce = 1;
    mapping(string => uint256) public did;

    constructor(LombardMarketV2 m, MockMorpho a, CarelessPool b, CallbackBridge c, MockToken u, MockToken n, MockToken bt, WrappedNative w) {
        (mkt, mo, pool, br, usdc, ngn, btc, weth) = (m, a, b, c, u, n, bt, w);
        cb = new CallbackToken(this);
        ps[0] = MarketParams(address(u), address(bt), address(1), address(1), 1);
        ps[1] = MarketParams(address(u), address(cb), address(1), address(1), 1);
        ps[2] = MarketParams(address(n), address(u), address(1), address(1), 1);
        ps[3] = MarketParams(address(n), address(cb), address(1), address(1), 1);
        ps[4] = MarketParams(address(cb), address(u), address(1), address(1), 1);
        u.approve(address(m), type(uint256).max);
        n.approve(address(m), type(uint256).max);
    }

    function use(LombardVault v_, uint64 a, uint64 b) external {
        v = v_;
        ngn.mint(address(this), 1e31);
        usdc.mint(address(this), 1e31);
        offers = [a, b, mkt.postOffer(IERC20(address(ngn)), true, new address[](0), 0, 0, 3650 days, 1 days, false, 1e30),
                  mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 0, 3650 days, 1 days, false, 1e30)];
    }

    receive() external payable { if (gasleft() > 100_000) this.hook(); }

    function _r() internal returns (uint256) { return rnd = uint256(keccak256(abi.encode(rnd))); }
    function step(uint256 seed) external { (rnd, on, depth) = (seed, true, 0); this.act(); on = false; }

    function hook() external {
        if (!on || depth >= 3 || _r() % 3 == 0) return;
        ++depth;
        did["hook"]++;
        this.act();
        --depth;
    }

    function _token() internal returns (address) {
        uint256 x = _r() % 4;
        return x == 0 ? address(usdc) : x == 1 ? address(btc) : x == 2 ? address(weth) : address(cb);
    }

    function _held(address t) internal view returns (uint256) {
        return IERC20(t).balanceOf(address(v)) + (t == address(weth) ? address(v).balance : 0);
    }

    function _some(address t) internal returns (uint256) {
        uint256 b = _held(t);
        return _r() % 2 == 0 ? b : _r() % (b + 1);
    }

    function act() external {
        uint256 k = _r() % 26;
        if (k <= 1) { usdc.mint(address(v), _r() % 200_000e6); btc.mint(address(v), _r() % 2e8); cb.mint(address(v), 1e24); return; }
        if (k == 2) { (bool ok,) = address(v).call{value: _r() % 5 ether}(""); ok; return; }
        if (k <= 5) return _borrowing(k);
        if (k <= 8) return _loans(k);
        if (k <= 12) return _leaving(k);
        if (k <= 20) return _defi(k);
        _rest(k);
    }

    function _borrowing(uint256 k) internal {
        if (k < 5) { _signNow(); if (_r() % 2 == 1) return; }
        if (signed.length == 0) return;
        Signed memory s = signed[_r() % 2 == 0 ? signed.length - 1 : _r() % signed.length];
        try mkt.borrow(LombardMarketV2.LoanTerms(s.t.borrower, s.t.offerId, s.t.portfolio, s.t.amount, 6500,
            LombardMarketV2.Levels(7000, 8000, 6000), s.t.nonce, s.t.deadline), s.sig, address(v), s.xs, s.qs, address(this))
            returns (uint256, bool open) { did[open ? "borrowed" : "requested"]++; } catch {}
    }

    function _loans(uint256 k) internal {
        uint256 r = mkt.requestOf(address(v));
        uint256 id = mkt.loanOf(address(v));
        if (k == 6 && r > 0) try mkt.approveRequest(r - 1) { did["approved"]++; } catch {}
        if (k == 7 && r > 0) try mkt.cancelRequest(r - 1) { did["cancelled"]++; } catch {}
        if (k == 8 && id > 0) try mkt.repay(id - 1, _r() % 3 == 0 ? _r() % 1e13 : type(uint256).max) { did["repaid"]++; } catch {}
    }

    function _leaving(uint256 k) internal {
        if (k == 9) { address t = _token(); uint256 q = _some(t); try v.withdraw(t, q, address(this)) { did["withdrew"]++; } catch {} }
        if (k == 10) try v.withdrawNative(_some(address(weth)), payable(address(this))) { did["native"]++; } catch {}
        if (k == 11) {
            address t = _token();
            uint256 q = _some(t);
            uint256 fee = _r() % 2 == 0 ? 0 : _r() % 1 ether;
            bytes memory d = new bytes(_r() % 3);
            try v.bridge{value: fee}(address(br), t, q, address(this), d) { did["bridged"]++; } catch {}
        }
        if (k == 12) try v.wrapNative() { did["wrapped"]++; } catch {}
    }

    function _defi(uint256 k) internal {
        MarketParams memory p = ps[_r() % 5];
        (,, uint128 c) = mo.position(keccak256(abi.encode(p)), address(v));
        if (k == 13) { uint256 q = _some(p.collateralToken); try v.morphoSupplyCollateral(address(mo), p, q) { did["msupply"]++; } catch {} }
        if (k == 14) { uint256 q = _r() % 1e11; try v.morphoBorrow(address(mo), p, q, _r() % 3 == 0 ? address(v) : address(this)) { did["mborrow"]++; } catch {} }
        if (k == 15) { uint256 q = _some(p.loanToken); try v.morphoRepay(address(mo), p, q, 0) { did["mrepay"]++; } catch {} }
        if (k == 16) try v.morphoWithdrawCollateral(address(mo), p, c / 2) { did["mback"]++; } catch {}
        address t = _token();
        uint256 z = _some(t);
        if (k == 17) try v.aaveSupply(address(pool), t, z) { did["asupply"]++; } catch {}
        if (k == 18) { uint256 q = _r() % (IERC20(t).balanceOf(address(pool)) + 1); try v.aaveBorrow(address(pool), t, q, address(this)) { did["aborrow"]++; } catch {} }
        if (k == 19) try v.aaveRepay(address(pool), t, z) { did["arepay"]++; } catch {}
        if (k == 20) { uint256 q = pool.supplied(t, address(v)) / 2; try v.aaveWithdraw(address(pool), t, q) { did["aback"]++; } catch {} }
    }

    function _rest(uint256 k) internal {
        uint256 id = mkt.loanOf(address(v));
        MarketParams memory p = ps[_r() % 5];
        if (k == 21 && signed.length > 0) {
            (, uint128 owes, uint128 c) = mo.position(keccak256(abi.encode(p)), address(v));
            Signed memory s = signed[signed.length - 1];
            try v.refinanceMorphoToLombard(address(mo), p, owes + _r() % 1e6, c, s.t, s.sig, s.xs, s.qs) { did["refi in"]++; } catch {}
        }
        if (k == 25) try v.transferOwnership(address(this)) { v.acceptOwnership(); did["handed over"]++; } catch {}
        if (id == 0) return;
        if (k == 22) {
            uint256 debt = mkt.loan(id - 1).debt;
            uint256 q = _some(p.collateralToken);
            try v.refinanceLombardToMorpho(address(mo), p, id - 1, debt + _r() % 1e6, q, debt) { did["refi out"]++; } catch {}
        }
        if (k == 23) try mkt.includeAsset(id - 1, _token()) { did["included"]++; } catch {}
        if (k == 24) _takeOut(id - 1);
    }

    function _takeOut(uint256 loan) internal {
        address t = _token();
        uint256 q = _r() % (_some(t) + 1);
        uint64 n = nonce++;
        uint64 count = mkt.loan(loan).withdrawals;
        bytes memory sig = _sig(keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), loan, t, q, uint16(6500), count, n, _until())));
        try mkt.withdrawCollateral(loan, t, q, address(this), 6500, n, _until(), sig) { did["took out"]++; } catch {}
    }

    function _until() internal view returns (uint64) { return uint64(block.timestamp + 1 hours); }

    function _sig(bytes32 h) internal view returns (bytes memory) {
        (uint8 vv, bytes32 r, bytes32 s) = vm.sign(0xA11CE, keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), h)));
        return abi.encodePacked(r, s, vv);
    }

    /// Terms at 64% of what the vault holds of one asset at this moment.
    function _signNow() internal {
        uint256 o = _r() % 4;
        bool usd = o % 2 == 1;
        uint256 pick = _r() % 3;
        address a = usd || pick == 0 ? address(btc) : pick == 1 ? address(usdc) : address(weth);
        uint256 q = _held(a);
        if (q == 0) return;
        Signed storage s = signed.push();
        s.xs.push(a);
        s.qs.push(q);
        uint256 worth = a == address(btc) ? (usd ? q * 900 : q * 1_350_000) : a == address(usdc) ? q * 1500 : q * 4_500_000e6 / 1e18;
        s.t = LoanTermsLite(address(this), offers[o], keccak256(abi.encode(address(v), s.xs, s.qs)), worth * 64 / 100, 6500,
                            LevelsLite(7000, 8000, 6000), nonce++, _until());
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), uint16(7000), uint16(8000), uint16(6000)));
        s.sig = _sig(keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), s.t.borrower, s.t.offerId, s.t.portfolio, s.t.amount,
            s.t.maxLtvBps, lh, s.t.nonce, s.t.deadline)));
    }
}

/// The agents' audit of 25 December 2026. Prices stand still, so no loan can pass the 65% it was signed at, no request can
/// ask for more, and no contract the vault called may be left with an allowance.
contract VaultCollusionTest is Test {
    LombardMarketV2 mkt; Colluder a; LombardVault v;
    MockToken usdc; MockToken ngn;
    address[4] tokens;
    address[3] spenders;

    function _price(uint256 x) internal returns (IPriceOracle) {
        MockOracle o = new MockOracle();
        o.set(x);
        return IPriceOracle(address(o));
    }

    function _offer(MockToken t) internal returns (uint64) {
        t.mint(address(this), 1e30);
        t.approve(address(mkt), type(uint256).max);
        return mkt.postOffer(IERC20(address(t)), true, new address[](0), 0, 0, 3650 days, 1 days, true, 1e30);
    }

    function setUp() public {
        vm.warp(1_800_000_000);
        VaultFactory factory = new VaultFactory(address(this));
        factory.proposeImplementation(address(new LombardVault()));
        mkt = new LombardMarketV2(address(this), vm.addr(0xA11CE), address(0x4EE9), factory);
        factory.setMarket(address(mkt));
        (usdc, ngn) = (new MockToken("USDC", 6), new MockToken("NGN", 6));
        MockToken btc = new MockToken("BTC", 8);
        WrappedNative w = new WrappedNative("W", "W");
        (MockMorpho mo, CarelessPool pool, CallbackBridge br) = (new MockMorpho(), new CarelessPool(), new CallbackBridge());
        factory.setWrappedNative(address(w));
        factory.setDefiVenue(address(mo), true);
        factory.setDefiVenue(address(pool), true);
        factory.setBridgeAdapter(address(br), true);
        mkt.listAsset(address(usdc), address(ngn), _price(1500e36), 3650 days, 100, true);
        mkt.listAsset(address(w), address(ngn), _price(4_500_000e6 * 1e18), 3650 days, 100, true);
        mkt.listAsset(address(btc), address(ngn), _price(1_350_000 * 1e36), 3650 days, 100, true);
        mkt.listAsset(address(btc), address(usdc), _price(900e36), 3650 days, 100, true);
        a = new Colluder(mkt, mo, pool, br, usdc, ngn, btc, w);
        br.set(a);
        vm.prank(address(a));
        v = LombardVault(payable(factory.create(address(a))));
        a.use(v, _offer(ngn), _offer(usdc));
        vm.deal(address(this), 1e24);
        (bool ok,) = address(a).call{value: 1e24}("");
        assertTrue(ok);
        usdc.mint(address(pool), 1e15);
        btc.mint(address(pool), 1e12);
        tokens = [address(usdc), address(btc), address(w), address(ngn)];
        spenders = [address(mo), address(pool), address(br)];
    }

    function _check() internal view {
        uint256 id = mkt.loanOf(address(v));
        if (id > 0) assertLe(mkt.ltvBps(id - 1), 6500, "a loan lost its collateral");
        uint256 r = mkt.requestOf(address(v));
        if (r > 0) {
            LombardMarketV2.Request memory q = mkt.request(r - 1);
            uint256 held = IERC20(q.assets[0]).balanceOf(address(v)) + (q.assets[0] == tokens[2] ? address(v).balance : 0);
            (uint256 px,) = mkt.assetConfig(q.assets[0], address(mkt.offer(q.offerId).loanToken)).oracle.latest();
            assertLe(q.amount * 10_000, held * px / 1e36 * 6500, "a request lost its collateral");
        }
        assertFalse(v.refinancing());
        for (uint256 i; i < 4; ++i) for (uint256 j; j < 3; ++j) {
            assertEq(IERC20(tokens[i]).allowance(address(v), spenders[j]), 0, "an allowance was left");
        }
    }

    function test_no_loan_or_request_is_uncovered_and_no_allowance_is_left() public {
        for (uint256 i; i < 12_000; ++i) {
            a.step(uint256(keccak256(abi.encode("collusion", i))));
            _check();
        }
        string[23] memory w = ["hook", "borrowed", "requested", "approved", "cancelled", "repaid", "withdrew", "native", "bridged", "wrapped",
            "msupply", "mborrow", "mrepay", "mback", "asupply", "aborrow", "arepay", "aback", "refi in", "refi out", "included", "took out",
            "handed over"];
        for (uint256 i; i < w.length; ++i) assertGt(a.did(w[i]), 0, w[i]);           // each kind has succeeded, or it proves nothing
    }
}
