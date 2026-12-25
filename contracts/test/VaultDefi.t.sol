// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault, LoanTermsLite, LevelsLite} from "../src/v2/LombardVault.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MarketParams} from "../src/liquidity/DeFi.sol";
import {MockToken, MockOracle} from "./Mocks.sol";

interface IFlashBorrower {
    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external;
}

/// Morpho Blue stand-in: 1 share = 1 asset; lends by minting the loan token.
contract MockMorpho {
    mapping(bytes32 => mapping(address => uint256)) public coll;
    mapping(bytes32 => mapping(address => uint256)) public debt;

    function _id(MarketParams memory p) internal pure returns (bytes32) { return keccak256(abi.encode(p)); }

    function supplyCollateral(MarketParams memory p, uint256 assets, address onBehalf, bytes memory) external {
        IERC20(p.collateralToken).transferFrom(msg.sender, address(this), assets);
        coll[_id(p)][onBehalf] += assets;
    }

    function withdrawCollateral(MarketParams memory p, uint256 assets, address onBehalf, address receiver) external {
        require(msg.sender == onBehalf, "unauthorized");
        require(debt[_id(p)][onBehalf] == 0 || coll[_id(p)][onBehalf] - assets > 0, "unhealthy");
        coll[_id(p)][onBehalf] -= assets;
        IERC20(p.collateralToken).transfer(receiver, assets);
    }

    function borrow(MarketParams memory p, uint256 assets, uint256, address onBehalf, address receiver) external returns (uint256, uint256) {
        require(msg.sender == onBehalf, "unauthorized");
        require(coll[_id(p)][onBehalf] > 0, "no collateral");
        debt[_id(p)][onBehalf] += assets;
        MockToken(p.loanToken).mint(receiver, assets);
        return (assets, assets);
    }

    function repay(MarketParams memory p, uint256 assets, uint256 shares, address onBehalf, bytes memory) external returns (uint256, uint256) {
        uint256 a = assets == 0 ? shares : assets;
        IERC20(p.loanToken).transferFrom(msg.sender, address(this), a);
        debt[_id(p)][onBehalf] -= a;
        return (a, a);
    }

    function position(bytes32 id, address user) external view returns (uint256, uint128, uint128) {
        return (0, uint128(debt[id][user]), uint128(coll[id][user]));
    }

    function flashLoan(address token, uint256 assets, bytes calldata data) external {
        MockToken(token).mint(msg.sender, assets);
        IFlashBorrower(msg.sender).onMorphoFlashLoan(assets, data);
        IERC20(token).transferFrom(msg.sender, address(this), assets);
    }
}

contract VaultDefiTest is Test {
    LombardMarketV2 mkt;
    VaultFactory factory;
    MockToken usdc;
    MockToken btc;
    MockOracle oBtc;
    MockMorpho morpho;
    LombardVault v;
    MarketParams p;
    uint256 riskKey = 0xA11CE;
    address owner = address(0x0B);
    address borrower = address(0xB0);
    address lender = address(0x1E);
    address keeper = address(0x4EE9);
    uint64 offerId;
    uint64 nonce = 1;

    function setUp() public {
        vm.warp(1_800_000_000);
        factory = new VaultFactory(owner);
        {
            address impl = address(new LombardVault());
            vm.prank(owner);
            factory.proposeImplementation(impl);
        }
        mkt = new LombardMarketV2(owner, vm.addr(riskKey), keeper, factory);
        usdc = new MockToken("USDC", 6);
        btc = new MockToken("cbBTC", 8);
        oBtc = new MockOracle();
        oBtc.set(90_000e6 * 1e36 / 1e8);                     // $90,000 a coin, in USDC base units per sat, x1e36
        morpho = new MockMorpho();
        vm.startPrank(owner);
        factory.setMarket(address(mkt));
        factory.setDefiVenue(address(morpho), true);
        mkt.listAsset(address(btc), address(usdc), IPriceOracle(address(oBtc)), 3600, 300, true);
        vm.stopPrank();
        usdc.mint(lender, 1_000_000e6);
        vm.startPrank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        offerId = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 1000, 90 days, 1 days, true, 500_000e6);
        vm.stopPrank();
        btc.mint(factory.vaultOf(borrower), 1e8);             // 1 coin, $90,000
        vm.prank(borrower);
        v = LombardVault(payable(factory.create(borrower)));
        p = MarketParams(address(usdc), address(btc), address(0x0AC1E), address(0x1A3), 0.86e18);
    }

    function _terms(uint256 amount, uint256 held) internal returns (LoanTermsLite memory t, bytes memory sig,
                                                                      address[] memory a, uint256[] memory q) {
        a = new address[](1);
        q = new uint256[](1);
        (a[0], q[0]) = (address(btc), held);
        LevelsLite memory lv = LevelsLite(7000, 8000, 6000);
        t = LoanTermsLite(borrower, offerId, keccak256(abi.encode(address(v), a, q)), amount, 6500, lv, nonce++, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh, t.nonce, t.deadline))));
        (uint8 vv, bytes32 r, bytes32 s) = vm.sign(riskKey, d);
        sig = abi.encodePacked(r, s, vv);
    }

    function test_borrowing_on_morpho_from_the_vault() public {
        vm.startPrank(borrower);
        v.morphoSupplyCollateral(address(morpho), p, 1e8);
        v.morphoBorrow(address(morpho), p, 40_000e6, borrower);           // to the owner (a saved address)
        vm.expectRevert(LombardVault.NotAWithdrawalAddress.selector);
        v.morphoBorrow(address(morpho), p, 1e6, address(0xBAD));
        vm.stopPrank();
        assertEq(usdc.balanceOf(borrower), 40_000e6);
        assertEq(morpho.coll(keccak256(abi.encode(p)), address(v)), 1e8);  // in the vault's name
        usdc.mint(address(v), 40_000e6);                                   // the owner sends repayment to the vault
        vm.startPrank(borrower);
        v.morphoRepay(address(morpho), p, 40_000e6, 0);
        v.morphoWithdrawCollateral(address(morpho), p, 1e8);
        vm.stopPrank();
        assertEq(btc.balanceOf(address(v)), 1e8);
    }

    function test_only_listed_protocols_and_free_collateral() public {
        MockMorpho rogue = new MockMorpho();
        vm.prank(borrower);
        vm.expectRevert(LombardVault.NotAVenue.selector);
        v.morphoSupplyCollateral(address(rogue), p, 1e8);
        (LoanTermsLite memory t, bytes memory sig, address[] memory a, uint256[] memory q) = _terms(30_000e6, 1e8);
        vm.prank(borrower);
        mkt.borrow(_lt(t), sig, address(v), a, q, borrower);               // the coin is now pledged to Lombard
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        v.morphoSupplyCollateral(address(morpho), p, 1e8);
        vm.prank(address(0xBAD));
        vm.expectRevert(LombardVault.NotOwner.selector);
        v.morphoBorrow(address(morpho), p, 1, borrower);
        vm.expectRevert(LombardVault.NotFlashing.selector);
        v.onMorphoFlashLoan(1, "");
    }

    function test_refinance_morpho_to_lombard_and_back() public {
        vm.startPrank(borrower);
        v.morphoSupplyCollateral(address(morpho), p, 1e8);
        v.morphoBorrow(address(morpho), p, 30_000e6, borrower);
        vm.stopPrank();
        bytes32 id = keccak256(abi.encode(p));
        // Morpho -> Lombard in one transaction: Lombard lends 30,000 and the Morpho loan is gone
        (LoanTermsLite memory t, bytes memory sig, address[] memory a, uint256[] memory q) = _terms(30_000e6, 1e8);
        vm.prank(borrower);
        v.refinanceMorphoToLombard(address(morpho), p, 30_000e6, 1e8, t, sig, a, q);
        assertEq(morpho.debt(id, address(v)), 0);
        assertEq(morpho.coll(id, address(v)), 0);
        assertEq(btc.balanceOf(address(v)), 1e8);                         // the coin is back in the vault
        assertEq(mkt.loanOf(address(v)), 1);                               // and pledged to the Lombard loan
        assertEq(mkt.loan(0).debt, 30_000e6);

        // Lombard -> Morpho: the Lombard loan is repaid and closed, the coin goes to Morpho
        vm.warp(block.timestamp + 1 days);
        uint256 owed = mkt.loan(0).debt;
        vm.prank(borrower);
        v.refinanceLombardToMorpho(address(morpho), p, 0, owed, 1e8, owed);
        assertFalse(mkt.loan(0).open);
        assertEq(morpho.coll(id, address(v)), 1e8);
        assertEq(morpho.debt(id, address(v)), owed);
    }

    function _lt(LoanTermsLite memory t) internal pure returns (LombardMarketV2.LoanTerms memory x) {
        x = LombardMarketV2.LoanTerms(t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps,
            LombardMarketV2.Levels(t.levels.callBps, t.levels.liquidationBps, t.levels.targetBps), t.nonce, t.deadline);
    }
}
