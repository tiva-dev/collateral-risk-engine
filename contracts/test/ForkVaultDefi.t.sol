// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault, LoanTermsLite, LevelsLite} from "../src/v2/LombardVault.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MarketParams, IMorphoBlue} from "../src/liquidity/DeFi.sol";
import {MockOracle} from "./Mocks.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

/// A Lombard vault against the real Morpho Blue and Aave v3 on a fork of Base (FORK_MORPHO=true;
/// the Morpho market from Morpho's API, MB_*). Lombard's own market is deployed on the fork.
contract ForkVaultDefiTest is Test {
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant AAVE = 0xA238Dd80C259a72e81d7e4664a9801593F98d1c5;     // Aave v3 Pool on Base
    address constant WETH = 0x4200000000000000000000000000000000000006;
    LombardMarketV2 mkt;
    VaultFactory factory;
    LombardVault v;
    MarketParams p;
    uint256 riskKey = 0xA11CE;
    address borrower = address(0xB0);
    address lender = address(0x1E);
    uint64 offerId;

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
        if (!vm.envOr("FORK_MORPHO", false)) {
            vm.skip(true);
            return;
        }
        p = MarketParams(vm.envAddress("MB_LOAN"), vm.envAddress("MB_COLL"), vm.envAddress("MB_ORACLE"), vm.envAddress("MB_IRM"),
                         vm.envUint("MB_LLTV"));
        factory = new VaultFactory(address(this));
        factory.proposeImplementation(address(new LombardVault()));
        mkt = new LombardMarketV2(address(this), vm.addr(riskKey), address(this), factory);
        factory.setMarket(address(mkt));
        factory.setDefiVenue(MORPHO, true);
        factory.setDefiVenue(AAVE, true);
        MockOracle o = new MockOracle();
        uint8 dec = IERC20Meta(p.collateralToken).decimals();
        o.set(uint256(60_000e6) * 1e36 / (10 ** dec));        // Lombard's price for the fork test: $60,000 a coin
        mkt.listAsset(p.collateralToken, p.loanToken, IPriceOracle(address(o)), 3600, 300, true);
        deal(p.loanToken, lender, 1_000_000e6);
        vm.startPrank(lender);
        IERC20(p.loanToken).approve(address(mkt), type(uint256).max);
        offerId = mkt.postOffer(IERC20(p.loanToken), true, new address[](0), 0, 1000, 90 days, 1 days, true, 500_000e6);
        vm.stopPrank();
        deal(p.collateralToken, factory.vaultOf(borrower), 10 ** dec);   // one coin in the vault
        vm.prank(borrower);
        v = LombardVault(payable(factory.create(borrower)));
    }

    function _terms(uint256 amount, uint256 held) internal view returns (LoanTermsLite memory t, bytes memory sig,
                                                                          address[] memory a, uint256[] memory q) {
        a = new address[](1);
        q = new uint256[](1);
        (a[0], q[0]) = (p.collateralToken, held);
        LevelsLite memory lv = LevelsLite(7000, 8000, 6000);
        t = LoanTermsLite(borrower, offerId, keccak256(abi.encode(address(v), a, q)), amount, 6500, lv, 1, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh, t.nonce, t.deadline))));
        (uint8 vv, bytes32 r, bytes32 s) = vm.sign(riskKey, d);
        sig = abi.encodePacked(r, s, vv);
    }

    function test_fork_borrow_on_morpho_from_the_vault_then_refinance_into_lombard() public {
        uint256 one = 10 ** IERC20Meta(p.collateralToken).decimals();
        vm.startPrank(borrower);
        v.morphoSupplyCollateral(MORPHO, p, one);
        v.morphoBorrow(MORPHO, p, 20_000e6, borrower);
        vm.stopPrank();
        bytes32 id = keccak256(abi.encode(p));
        (, uint128 shares, uint128 coll) = IMorphoBlue(MORPHO).position(id, address(v));
        assertEq(coll, one);
        assertGt(shares, 0);
        assertEq(IERC20(p.loanToken).balanceOf(borrower), 20_000e6);
        emit log_named_uint("FORKVAULT Morpho: borrowed USDC (6dp) with the vault's coin", 20_000e6);

        (LoanTermsLite memory t, bytes memory sig, address[] memory a, uint256[] memory q) = _terms(20_001e6, one);
        vm.prank(borrower);
        v.refinanceMorphoToLombard(MORPHO, p, 20_001e6, one, t, sig, a, q);
        (, shares, coll) = IMorphoBlue(MORPHO).position(id, address(v));
        assertEq(shares, 0);
        assertEq(coll, 0);
        assertEq(IERC20(p.collateralToken).balanceOf(address(v)), one);
        assertEq(mkt.loanOf(address(v)), 1);
        emit log_named_uint("FORKVAULT refinanced into Lombard: loan debt (6dp)", mkt.loan(0).debt);

        // and back: the Lombard loan repaid and closed in the same transaction that moves the coin to Morpho
        vm.warp(block.timestamp + 1 days);
        uint256 owed = mkt.loan(0).debt;
        vm.prank(borrower);
        v.refinanceLombardToMorpho(MORPHO, p, 0, owed, one, owed + 1e6);   // borrow a little more on Morpho: any change stays in the vault
        assertFalse(mkt.loan(0).open);
        (, shares, coll) = IMorphoBlue(MORPHO).position(id, address(v));
        assertEq(coll, one);
        assertGt(shares, 0);
        emit log_named_uint("FORKVAULT refinanced back to Morpho: Lombard debt repaid (6dp)", owed);
    }

    function test_fork_borrow_on_aave_from_the_vault() public {
        deal(WETH, address(v), 1e18);
        vm.startPrank(borrower);
        v.aaveSupply(AAVE, WETH, 1e18);
        v.aaveBorrow(AAVE, p.loanToken, 500e6, borrower);
        vm.stopPrank();
        assertEq(IERC20(p.loanToken).balanceOf(borrower), 500e6);
        deal(p.loanToken, address(v), 501e6);                    // repayment sent to the vault
        vm.startPrank(borrower);
        v.aaveRepay(AAVE, p.loanToken, 501e6);
        v.aaveWithdraw(AAVE, WETH, type(uint256).max);
        vm.stopPrank();
        // Aave keeps scaled balances in ray units and rounds on both the supply and the withdrawal,
        // so the full amount can come back a few wei short (here 2 wei on one block, 1 on another)
        assertApproxEqAbs(IERC20(WETH).balanceOf(address(v)), 1e18, 10);
        emit log_named_uint("FORKVAULT Aave: WETH back in the vault (wei)", IERC20(WETH).balanceOf(address(v)));
    }
}

interface IERC20Meta {
    function decimals() external view returns (uint8);
}
