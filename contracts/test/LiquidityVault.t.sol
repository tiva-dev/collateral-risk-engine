// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {LiquidityVault} from "../src/liquidity/LiquidityVault.sol";
import {LiquidityVaultFactory} from "../src/liquidity/LiquidityVaultFactory.sol";
import {MarketParams, CollateralParams, MidnightMarket, MidnightOffer} from "../src/liquidity/DeFi.sol";
import {MockToken, MockOracle} from "./Mocks.sol";

contract MockMorphoBlue {
    mapping(address => mapping(bytes32 => uint256)) public supplied;

    function supply(MarketParams memory p, uint256 assets, uint256, address onBehalf, bytes memory)
        external returns (uint256, uint256)
    {
        IERC20(p.loanToken).transferFrom(msg.sender, address(this), assets);
        supplied[onBehalf][keccak256(abi.encode(p))] += assets;
        return (assets, assets);
    }

    function withdraw(MarketParams memory p, uint256 assets, uint256, address onBehalf, address receiver)
        external returns (uint256, uint256)
    {
        require(msg.sender == onBehalf, "unauthorized");
        supplied[onBehalf][keccak256(abi.encode(p))] -= assets;
        IERC20(p.loanToken).transfer(receiver, assets);
        return (assets, assets);
    }
}

/// Buys units at 95% of face (a 5% fixed return to maturity); redeems at face.
contract MockMidnight {
    mapping(address => uint256) public credit;

    function take(MidnightOffer memory offer, bytes memory, uint256 units, address taker, address, address, bytes memory)
        external returns (uint256 buyerAssets, uint256 sellerAssets)
    {
        require(msg.sender == taker, "unauthorized");
        buyerAssets = units * 95 / 100;
        sellerAssets = buyerAssets;
        IERC20(offer.market.loanToken).transferFrom(taker, offer.maker, buyerAssets);
        credit[taker] += units;
    }

    function withdraw(MidnightMarket memory m, uint256 units, address onBehalf, address receiver) external {
        require(msg.sender == onBehalf, "unauthorized");
        credit[onBehalf] -= units;
        MockToken(m.loanToken).mint(receiver, units);
    }
}

contract LiquidityVaultTest is Test {
    MockToken usdc;
    MockToken tsla;
    MockToken cbbtc;
    MockOracle oTsla;
    LombardMarketV2 mkt;
    VaultFactory factory;
    MockMorphoBlue morpho;
    MockMidnight midnight;
    LiquidityVault lv;

    address institution = address(0x1E);
    address allocator = address(0xA110);
    address outsider = address(0xBAD);
    address keeper = address(0x4EE9);
    address owner = address(0x0B);
    address borrower = address(0xB0);
    address defiBorrower = address(0xDEF1);
    address btcOracle = address(0x0AC1E);
    uint256 riskKey = 0xA11CE;

    function setUp() public {
        vm.warp(1_800_000_000);
        usdc = new MockToken("USDC", 6);
        tsla = new MockToken("TSLAx", 18);
        cbbtc = new MockToken("cbBTC", 8);
        oTsla = new MockOracle();
        oTsla.set(350e24);
        factory = new VaultFactory(owner);
        {
            address impl = address(new LombardVault());
            vm.prank(owner);
            factory.proposeImplementation(impl);
        }
        mkt = new LombardMarketV2(owner, vm.addr(riskKey), keeper, factory);
        vm.startPrank(owner);
        factory.setMarket(address(mkt));
        mkt.listAsset(address(tsla), address(usdc), IPriceOracle(address(oTsla)), 3600, 300, true);
        vm.stopPrank();
        morpho = new MockMorphoBlue();
        midnight = new MockMidnight();
        lv = new LiquidityVault(institution, allocator);
        vm.startPrank(institution);
        lv.setVenue(address(mkt), true);
        lv.setVenue(address(morpho), true);
        lv.setVenue(address(midnight), true);
        lv.setDefiCap(address(usdc), 300_000e6);
        lv.setLimits(0.86e18, 180 days);
        lv.setCollateral(address(cbbtc), btcOracle, true);
        vm.stopPrank();
        usdc.mint(address(lv), 1_000_000e6);                     // the institution pre-funds the vault
    }

    function _params(uint256 lltv, address oracle) internal view returns (MarketParams memory) {
        return MarketParams(address(usdc), address(cbbtc), oracle, address(0x1A3), lltv);
    }

    function _offer(bool buy, uint256 maturity, uint256 lltv) internal view returns (MidnightOffer memory o) {
        CollateralParams[] memory c = new CollateralParams[](1);
        c[0] = CollateralParams(address(cbbtc), lltv, 0, btcOracle);
        MidnightMarket memory m = MidnightMarket(block.chainid, address(midnight), address(usdc), c, maturity, 0, address(0), address(0));
        o.market = m;
        o.buy = buy;
        o.maker = defiBorrower;
        o.expiry = block.timestamp + 1 days;
        o.maxUnits = 1_000_000e6;
    }

    // ---------------------------------------------------------------- who can take money out

    function test_only_the_institution_can_take_money_out() public {
        vm.prank(allocator);
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.withdraw(address(usdc), 1e6, allocator);
        vm.prank(outsider);
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.withdraw(address(usdc), 1e6, outsider);
        vm.prank(institution);
        lv.withdraw(address(usdc), 100_000e6, institution);
        assertEq(usdc.balanceOf(institution), 100_000e6);
    }

    function test_the_allocator_cannot_change_the_rules_or_venues() public {
        vm.startPrank(allocator);
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.setVenue(outsider, true);
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.setDefiCap(address(usdc), type(uint256).max);
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.setCollateral(address(tsla), outsider, true);
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.setAllocator(outsider);
        vm.stopPrank();
    }

    function test_ownership_moves_in_two_steps() public {
        vm.prank(institution);
        lv.proposeOwner(address(0x2E));
        assertEq(lv.owner(), institution);
        vm.prank(address(0x2E));
        lv.acceptOwner();
        assertEq(lv.owner(), address(0x2E));
    }

    // ---------------------------------------------------------------- Lombard loans

    function test_lombard_loans_are_paid_from_the_vault_and_repayments_come_back_to_it() public {
        vm.prank(institution);
        uint64 id = lv.postLombardOffer(address(mkt), address(usdc), true, new address[](0), 0, 1200, 90 days, 1 days, 400_000e6);
        assertEq(usdc.balanceOf(address(lv)), 600_000e6);
        vm.prank(allocator);
        lv.unfundLombardOffer(address(mkt), address(usdc), id, 100_000e6);   // the allocator rebalances
        assertEq(usdc.balanceOf(address(lv)), 700_000e6);
        vm.prank(allocator);
        lv.fundLombardOffer(address(mkt), address(usdc), id, 50_000e6);
        assertEq(mkt.offer(id).available, 350_000e6);

        // a borrower's vault holds 10 TSLAx and borrows 1,500 from the institution's offer
        address bv = factory.vaultOf(borrower);
        tsla.mint(bv, 10e18);
        vm.prank(borrower);
        factory.create(borrower);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(tsla), 10e18);
        LombardMarketV2.Levels memory lvl = LombardMarketV2.Levels(6500, 7500, 5500);
        LombardMarketV2.LoanTerms memory t = LombardMarketV2.LoanTerms(
            borrower, id, keccak256(abi.encode(bv, a, q)), 1_500e6, 6000, lvl, 1, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lvl.callBps, lvl.liquidationBps, lvl.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh, t.nonce, t.deadline))));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(riskKey, d);
        vm.prank(borrower);
        (uint256 loanId,) = mkt.borrow(t, abi.encodePacked(r, s, v), bv, a, q, borrower);
        assertEq(usdc.balanceOf(borrower), 1_500e6);

        uint256 before = usdc.balanceOf(address(lv));
        usdc.mint(borrower, 1_000e6);
        vm.startPrank(borrower);
        usdc.approve(address(mkt), type(uint256).max);
        mkt.repay(loanId, mkt.loan(loanId).debt);
        vm.stopPrank();
        assertEq(usdc.balanceOf(address(lv)) - before, 1_500e6);          // straight back to the vault
    }

    function test_only_the_institution_posts_or_closes_offers() public {
        vm.prank(allocator);
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.postLombardOffer(address(mkt), address(usdc), true, new address[](0), 0, 1200, 90 days, 1 days, 1e6);
    }

    // ---------------------------------------------------------------- Morpho Blue

    function test_morpho_supply_sits_in_the_vaults_name_and_comes_back_to_it() public {
        MarketParams memory p = _params(0.86e18, btcOracle);
        vm.prank(allocator);
        lv.supplyMorpho(address(morpho), p, 200_000e6);
        assertEq(morpho.supplied(address(lv), keccak256(abi.encode(p))), 200_000e6);
        assertEq(lv.inDefi(address(usdc)), 200_000e6);
        vm.prank(allocator);
        lv.withdrawMorpho(address(morpho), p, 200_000e6, 0);
        assertEq(usdc.balanceOf(address(lv)), 1_000_000e6);
        assertEq(lv.inDefi(address(usdc)), 0);
    }

    function test_morpho_markets_outside_the_institutions_rules_are_refused() public {
        vm.startPrank(allocator);
        vm.expectRevert(LiquidityVault.TooRisky.selector);
        lv.supplyMorpho(address(morpho), _params(0.915e18, btcOracle), 1e6);
        vm.expectRevert(LiquidityVault.CollateralNotAllowed.selector);
        lv.supplyMorpho(address(morpho), _params(0.86e18, outsider), 1e6);    // an oracle the institution never approved
        vm.expectRevert(LiquidityVault.OverCap.selector);
        lv.supplyMorpho(address(morpho), _params(0.86e18, btcOracle), 300_001e6);
        vm.expectRevert(LiquidityVault.NotVenue.selector);
        lv.supplyMorpho(outsider, _params(0.86e18, btcOracle), 1e6);
        vm.stopPrank();
    }

    // ---------------------------------------------------------------- Morpho Midnight

    function test_lending_to_a_defi_borrower_on_midnight() public {
        MidnightOffer memory o = _offer(false, block.timestamp + 90 days, 0.86e18);
        vm.prank(allocator);
        lv.lendMidnight(o, "", 100_000e6, 96_000e6);
        assertEq(midnight.credit(address(lv)), 100_000e6);                  // the credit is the vault's
        assertEq(usdc.balanceOf(defiBorrower), 95_000e6);
        assertEq(lv.inDefi(address(usdc)), 95_000e6);                       // what was really paid
        vm.warp(block.timestamp + 91 days);
        vm.prank(allocator);
        lv.redeemMidnight(o.market, 100_000e6);
        assertEq(usdc.balanceOf(address(lv)), 1_005_000e6);                // 5% fixed, back in the vault
        assertEq(lv.inDefi(address(usdc)), 0);
    }

    function test_midnight_offers_outside_the_institutions_rules_are_refused() public {
        vm.startPrank(allocator);
        vm.expectRevert(LiquidityVault.NotALend.selector);                    // a lender's offer: taking it would borrow
        lv.lendMidnight(_offer(true, block.timestamp + 90 days, 0.86e18), "", 1e6, 1e6);
        vm.expectRevert(LiquidityVault.TooLong.selector);
        lv.lendMidnight(_offer(false, block.timestamp + 365 days, 0.86e18), "", 1e6, 1e6);
        vm.expectRevert(LiquidityVault.TooRisky.selector);
        lv.lendMidnight(_offer(false, block.timestamp + 90 days, 0.945e18), "", 1e6, 1e6);
        MidnightOffer memory other = _offer(false, block.timestamp + 90 days, 0.86e18);
        other.market.collateralParams[0].oracle = outsider;
        vm.expectRevert(LiquidityVault.CollateralNotAllowed.selector);
        lv.lendMidnight(other, "", 1e6, 1e6);
        vm.expectRevert(LiquidityVault.OverCap.selector);
        lv.lendMidnight(_offer(false, block.timestamp + 90 days, 0.86e18), "", 400_000e6, 380_000e6);
        vm.stopPrank();
        vm.prank(outsider);
        vm.expectRevert(LiquidityVault.NotAllowed.selector);
        lv.lendMidnight(_offer(false, block.timestamp + 90 days, 0.86e18), "", 1e6, 1e6);
    }
}

contract LiquidityVaultFactoryTest is Test {
    function test_each_institution_gets_its_own_vault_at_a_known_address() public {
        LiquidityVaultFactory f = new LiquidityVaultFactory(address(0xA110));
        address inst = address(0x1E);
        address predicted = f.predict(inst);
        vm.prank(inst);
        address v = f.create();
        assertEq(v, predicted);
        assertEq(f.vaultOf(inst), v);
        assertEq(LiquidityVault(v).owner(), inst);
        assertEq(LiquidityVault(v).allocator(), address(0xA110));
        vm.prank(inst);
        vm.expectRevert(LiquidityVaultFactory.Exists.selector);
        f.create();
        vm.prank(inst);
        LiquidityVault(v).setAllocator(address(0));              // the institution can remove Lombard's allocator
        assertEq(LiquidityVault(v).allocator(), address(0));
    }
}
