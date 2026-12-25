// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";
import {PoolAdapter, IRouter02, IRouterV1} from "../src/adapters/PoolAdapter.sol";
import {QuoteAdapter} from "../src/adapters/QuoteAdapter.sol";
import {Swapper} from "../src/adapters/Swapper.sol";
import {LiquidityVault} from "../src/liquidity/LiquidityVault.sol";
import {MockToken, MockOracle} from "./Mocks.sol";

/// A concentrated-liquidity router stand-in: pays the oracle price less a haircut, reads the path
/// like Uniswap (token, 3-byte fee, token, ...).
contract MockRouter {
    MockOracle public oracle;
    uint256 public haircutBps;
    bytes public lastPath;

    constructor(MockOracle o) { oracle = o; }
    function setHaircut(uint256 h) external { haircutBps = h; }

    function _swap(bytes memory path, address to, uint256 amountIn, uint256 minOut) internal returns (uint256 out) {
        address tokenIn;
        address tokenOut;
        assembly {
            tokenIn := shr(96, mload(add(path, 32)))
            tokenOut := shr(96, mload(add(add(path, 32), sub(mload(path), 20))))
        }
        lastPath = path;
        IERC20(tokenIn).transferFrom(msg.sender, address(this), amountIn);
        out = amountIn * oracle.price() / 1e36 * (10_000 - haircutBps) / 10_000;
        require(out >= minOut, "Too little received");
        MockToken(tokenOut).mint(to, out);
    }

    function exactInput(IRouter02.ExactInputParams calldata p) external payable returns (uint256) {
        return _swap(p.path, p.recipient, p.amountIn, p.amountOutMinimum);
    }
}

contract MockRouterV1 is MockRouter {
    constructor(MockOracle o) MockRouter(o) {}

    function exactInput(IRouterV1.ExactInputParams calldata p) external payable returns (uint256) {
        require(block.timestamp <= p.deadline, "Transaction too old");
        return _swap(p.path, p.recipient, p.amountIn, p.amountOutMinimum);
    }
}

contract AdaptersTest is Test {
    LombardMarketV2 mkt;
    VaultFactory factory;
    MockToken usdc;
    MockToken tsla;
    MockOracle oTsla;
    MockRouter router;
    PoolAdapter pools;
    QuoteAdapter quotes;

    uint256 riskKey = 0xA11CE;
    uint256 makerKey = 0x3A4E;
    address maker;
    address keeper = address(0x4EE9);
    address owner = address(0x0B);
    address lender = address(0x1E);
    address borrower = address(0xB0);
    address exchange = address(0xEC5);
    address vault;
    uint64 nonce = 1;

    function setUp() public {
        vm.warp(1_800_000_000);
        maker = vm.addr(makerKey);
        factory = new VaultFactory(owner);
        {
            address impl = address(new LombardVault());
            vm.prank(owner);
            factory.proposeImplementation(impl);
        }
        mkt = new LombardMarketV2(owner, vm.addr(riskKey), keeper, factory);
        usdc = new MockToken("USDC", 6);
        tsla = new MockToken("TSLAx", 18);
        oTsla = new MockOracle();
        oTsla.set(350e24);
        router = new MockRouter(oTsla);
        pools = new PoolAdapter(owner, address(router), false);
        quotes = new QuoteAdapter(owner);
        vm.startPrank(owner);
        factory.setMarket(address(mkt));
        mkt.listAsset(address(tsla), address(usdc), IPriceOracle(address(oTsla)), 3600, 300, true);
        mkt.setAdapter(address(pools), true);
        mkt.setAdapter(address(quotes), true);
        pools.setCaller(address(mkt), true);
        quotes.setCaller(address(mkt), true);
        quotes.setMaker(maker, true);
        vm.stopPrank();
        usdc.mint(lender, 1_000_000e6);
        vm.prank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        usdc.mint(maker, 1_000_000e6);
        vm.prank(maker);
        usdc.approve(address(quotes), type(uint256).max);
        tsla.mint(exchange, 1_000e18);
        vault = factory.vaultOf(borrower);
    }

    function _open() internal returns (uint256 id) {
        vm.prank(exchange);
        tsla.transfer(vault, 10e18);
        vm.prank(borrower);
        factory.create(borrower);
        vm.prank(lender);
        uint64 offerId = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 1200, 90 days, 1 days, true,
                                       100_000e6);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(tsla), 10e18);
        LombardMarketV2.Levels memory lv = LombardMarketV2.Levels(6500, 7500, 5500);
        LombardMarketV2.LoanTerms memory t = LombardMarketV2.LoanTerms(
            borrower, offerId, keccak256(abi.encode(vault, a, q)), 1_500e6, 6000, lv, nonce++, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh, t.nonce, t.deadline))));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(riskKey, d);
        vm.prank(borrower);
        (id,) = mkt.borrow(t, abi.encodePacked(r, s, v), vault, a, q, exchange);
        oTsla.set(350e24 * 52 / 100);                            // LTV ~82%: past the 75% liquidation level
    }

    function _path() internal view returns (bytes memory) {
        return abi.encodePacked(uint256(0), address(tsla), uint24(3000), address(usdc));
    }

    function _quote(uint256 amountIn, uint256 amountOut, uint256 n) internal view returns (bytes memory) {
        QuoteAdapter.Quote memory q = QuoteAdapter.Quote(maker, address(tsla), address(usdc), amountIn, amountOut,
                                                         block.timestamp + 60, n);
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(makerKey, quotes.quoteDigest(q));
        return abi.encode(q, abi.encodePacked(r, s, v));
    }

    // ---------------------------------------------------------------- pools

    function test_liquidation_through_an_onchain_pool() public {
        uint256 id = _open();
        uint256 debt = mkt.loan(id).debt;
        uint256 before = usdc.balanceOf(lender);
        vm.prank(keeper);
        mkt.liquidate(id, address(tsla), 3e18, pools, _path());
        assertEq(tsla.balanceOf(vault), 7e18);
        assertEq(usdc.balanceOf(lender) - before + mkt.loan(id).debt, debt);
        assertLt(mkt.ltvBps(id), 7500);
        assertEq(tsla.balanceOf(address(pools)), 0);
        assertEq(tsla.allowance(address(pools), address(router)), 0);
        assertEq(router.lastPath(), abi.encodePacked(address(tsla), uint24(3000), address(usdc)));
    }

    function test_a_pool_paying_below_the_markets_floor_is_refused() public {
        uint256 id = _open();
        router.setHaircut(500);                                  // 5% off; the asset allows 3%
        vm.prank(keeper);
        vm.expectRevert();
        mkt.liquidate(id, address(tsla), 3e18, pools, _path());
        assertEq(tsla.balanceOf(vault), 10e18);
    }

    /// The keeper's own minimum, tighter than the market's floor: a pool pushed around in between can't use up the rest.
    function test_the_sellers_own_minimum_holds() public {
        uint256 id = _open();
        uint256 fair = 3e18 * oTsla.price() / 1e36;
        router.setHaircut(200);                                  // 2% off: over the market's floor of 3%
        bytes memory path = abi.encodePacked(fair * 995 / 1000, address(tsla), uint24(3000), address(usdc));
        vm.prank(keeper);
        vm.expectRevert(bytes("Too little received"));
        mkt.liquidate(id, address(tsla), 3e18, pools, path);
        vm.prank(keeper);
        mkt.liquidate(id, address(tsla), 3e18, pools, _path());
    }

    /// A maker signed for 1, and a token that taxes its transfers delivers less: no sale.
    function test_a_maker_is_not_given_less_than_it_signed_for() public {
        vm.prank(owner);
        quotes.setCaller(address(this), true);
        bytes memory q = _quote(1e18, 100e6, 21);
        vm.prank(exchange);
        tsla.transfer(address(quotes), 0.99e18);
        vm.expectRevert(QuoteAdapter.BadQuote.selector);
        quotes.sell(address(tsla), address(usdc), 1e18, 0, address(this), q);
        vm.prank(exchange);
        tsla.transfer(address(quotes), 0.0095e18);               // within a thousandth
        quotes.sell(address(tsla), address(usdc), 1e18, 0, address(this), q);
        assertEq(usdc.balanceOf(address(this)), 100e6);
    }

    function test_a_path_to_another_token_is_refused() public {
        uint256 id = _open();
        MockToken other = new MockToken("OTHER", 6);
        vm.prank(keeper);
        vm.expectRevert(PoolAdapter.BadPath.selector);
        mkt.liquidate(id, address(tsla), 3e18, pools, abi.encodePacked(uint256(0), address(tsla), uint24(3000), address(other)));
        bytes memory twoHops = abi.encodePacked(uint256(0), address(tsla), uint24(3000), address(other), uint24(500), address(usdc));
        vm.prank(keeper);
        mkt.liquidate(id, address(tsla), 3e18, pools, twoHops);  // via another token, ending in the loan token: fine
    }

    function test_only_allowed_callers_can_sell_through_the_adapters() public {
        vm.expectRevert(PoolAdapter.NotCaller.selector);
        pools.sell(address(tsla), address(usdc), 1e18, 0, address(this), _path());
        vm.expectRevert(QuoteAdapter.NotCaller.selector);
        quotes.sell(address(tsla), address(usdc), 1e18, 0, address(this), "");
    }

    function test_the_older_router_shape_with_a_deadline_works_too() public {
        MockRouterV1 r1 = new MockRouterV1(oTsla);
        PoolAdapter slip = new PoolAdapter(owner, address(r1), true);
        vm.startPrank(owner);
        slip.setCaller(address(mkt), true);
        mkt.setAdapter(address(slip), true);
        vm.stopPrank();
        uint256 id = _open();
        vm.prank(keeper);
        mkt.liquidate(id, address(tsla), 3e18, slip, abi.encodePacked(uint256(0), address(tsla), uint24(100), address(usdc)));
        assertEq(tsla.balanceOf(vault), 7e18);
    }

    // ---------------------------------------------------------------- market-maker quotes

    function test_liquidation_to_a_market_maker_at_its_signed_price() public {
        uint256 id = _open();
        uint256 price = 3e18 * oTsla.price() / 1e36 * 99 / 100;  // 1% under Lombard's price
        uint256 before = usdc.balanceOf(lender);
        uint256 debt = mkt.loan(id).debt;
        bytes memory q = _quote(3e18, price, 1);                  // signing calls the adapter: before the prank
        vm.prank(keeper);
        mkt.liquidate(id, address(tsla), 3e18, quotes, q);
        assertEq(tsla.balanceOf(maker), 3e18);
        assertEq(tsla.balanceOf(vault), 7e18);
        assertEq(usdc.balanceOf(lender) - before + mkt.loan(id).debt, debt);
        assertEq(usdc.balanceOf(lender) - before, price);       // below the debt: all of it to the lender
    }

    function test_a_quote_is_used_once_and_expires() public {
        uint256 id = _open();
        uint256 price = 1e18 * oTsla.price() / 1e36;
        bytes memory q = _quote(1e18, price, 7);
        vm.prank(keeper);
        mkt.liquidate(id, address(tsla), 1e18, quotes, q);
        oTsla.set(350e24 * 40 / 100);                            // still past the liquidation level
        vm.prank(keeper);
        vm.expectRevert(QuoteAdapter.Used.selector);
        mkt.liquidate(id, address(tsla), 1e18, quotes, q);
        bytes memory late = _quote(1e18, 1e18 * oTsla.price() / 1e36, 8);
        vm.warp(block.timestamp + 61);
        oTsla.set(350e24 * 40 / 100);
        vm.prank(keeper);
        vm.expectRevert(QuoteAdapter.Expired.selector);
        mkt.liquidate(id, address(tsla), 1e18, quotes, late);
    }

    function test_a_quote_signed_by_an_unlisted_maker_or_for_other_terms_is_refused() public {
        uint256 id = _open();
        uint256 price = 1e18 * oTsla.price() / 1e36;
        vm.prank(owner);
        quotes.setMaker(maker, false);
        bytes memory q1 = _quote(1e18, price, 1);
        bytes memory q2 = _quote(2e18, price * 2, 2);
        vm.prank(keeper);
        vm.expectRevert(QuoteAdapter.NotMaker.selector);
        mkt.liquidate(id, address(tsla), 1e18, quotes, q1);
        vm.prank(owner);
        quotes.setMaker(maker, true);
        vm.prank(keeper);
        vm.expectRevert(QuoteAdapter.BadQuote.selector);         // the quote was for 2, the sale is 1
        mkt.liquidate(id, address(tsla), 1e18, quotes, q2);
        (QuoteAdapter.Quote memory q, bytes memory sig) = abi.decode(_quote(1e18, price, 3), (QuoteAdapter.Quote, bytes));
        q.amountOut = price + 1;                                  // changed after signing
        vm.prank(keeper);
        vm.expectRevert(QuoteAdapter.BadSignature.selector);
        mkt.liquidate(id, address(tsla), 1e18, quotes, abi.encode(q, sig));
    }

    function test_a_maker_can_withdraw_a_quote() public {
        uint256 id = _open();
        bytes memory q = _quote(1e18, 1e18 * oTsla.price() / 1e36, 9);
        vm.prank(maker);
        quotes.cancel(9);
        vm.prank(keeper);
        vm.expectRevert(QuoteAdapter.Used.selector);
        mkt.liquidate(id, address(tsla), 1e18, quotes, q);
    }
}

contract SwapperTest is Test {
    function test_conversion_inside_a_liquidity_vault() public {
        MockToken usdc = new MockToken("USDC", 6);
        MockToken usdt = new MockToken("USDT", 6);
        MockOracle one = new MockOracle();
        one.set(1e36);                                           // 1 USDC = 1 USDT (base units, x1e36)
        MockRouter router = new MockRouter(one);
        router.setHaircut(5);                                    // 0.05% pool fee
        Swapper sw = new Swapper(address(router));
        address inst = address(0x1E);
        address allocator = address(0xA110);
        LiquidityVault lv = new LiquidityVault(inst, allocator);
        usdc.mint(address(lv), 100_000e6);
        bytes memory path = abi.encodePacked(address(usdc), uint24(100), address(usdt));
        vm.prank(allocator);
        vm.expectRevert(LiquidityVault.NotVenue.selector);       // the institution has not allowed it yet
        lv.convert(address(sw), address(usdc), address(usdt), 10_000e6, 9_990e6, path);
        vm.prank(inst);
        lv.setVenue(address(sw), true);
        vm.prank(allocator);
        uint256 out = lv.convert(address(sw), address(usdc), address(usdt), 10_000e6, 9_990e6, path);
        assertEq(out, 9_995e6);
        assertEq(usdt.balanceOf(address(lv)), 9_995e6);         // the proceeds stay in the vault
        assertEq(usdc.balanceOf(address(lv)), 90_000e6);
        assertEq(usdc.balanceOf(address(sw)), 0);
        vm.prank(allocator);
        vm.expectRevert();                                        // below Lombard's minimum from the quote
        lv.convert(address(sw), address(usdc), address(usdt), 10_000e6, 9_999e6, path);
        vm.prank(address(0xBAD));
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.convert(address(sw), address(usdc), address(usdt), 1e6, 0, path);
    }
}
