// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {IERC20Metadata} from "@openzeppelin/contracts/token/ERC20/extensions/IERC20Metadata.sol";
import {LombardMarket} from "../src/LombardMarket.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MockToken, MockOracle, MockAdapter} from "./Mocks.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

/// Can the market contract hold a real tokenized stock? Runs only on a fork of a live chain
/// (FORK=true, FORK_TOKEN, FORK_HOLDER), from the "Lombard Markets fork custody" workflow.
///
/// A real holder borrows against part of their tokens, so the token moves holder -> market
/// (deposit), market -> holder (repayment closes the loan) and market -> sale adapter
/// (liquidation). A token whose issuer blocks contracts, or a contract it has not allow-listed,
/// fails here. The loan token, oracle and sale adapter are stand-ins: only the collateral is real.
/// Tokens that round on transfer (xStocks) may be off by a unit or two; the market credits what
/// arrived (collateral shares), so the tolerances below are about the token, not the market.
contract ForkCustodyTest is Test {
    LombardMarket mkt;
    MockToken usdc;
    MockOracle oracle;
    MockAdapter adapter;
    IERC20 token;
    address holder;
    uint256 amount;

    uint256 riskKey = 0xA11CE;
    address keeper = address(0x4EE9);
    address owner = address(0x0B);
    address lender = address(0x1E);
    uint64 nonce = 1;

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
        if (!vm.envOr("FORK", false)) {
            vm.skip(true);
            return;
        }
        token = IERC20(vm.envAddress("FORK_TOKEN"));
        holder = vm.envAddress("FORK_HOLDER");
        uint8 dec = IERC20Metadata(address(token)).decimals();
        amount = token.balanceOf(holder) / 10;
        if (amount > 1000 * 10 ** dec) amount = 1000 * 10 ** dec;
        require(amount > 0, "holder has no balance");

        mkt = new LombardMarket(owner, vm.addr(riskKey), keeper);
        usdc = new MockToken("USDC", 6);
        oracle = new MockOracle();
        oracle.set(100e6 * 1e36 / 10 ** dec);          // a nominal $100 a token: only custody is tested
        adapter = new MockAdapter(oracle);
        vm.startPrank(owner);
        mkt.listAsset(address(token), address(usdc), IPriceOracle(address(oracle)), 3600, 300, true);
        mkt.setAdapter(address(adapter), true);
        vm.stopPrank();
        usdc.mint(lender, 1e15);
        usdc.mint(holder, 1e15);                        // to repay
        vm.prank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        vm.startPrank(holder);
        token.approve(address(mkt), type(uint256).max);
        usdc.approve(address(mkt), type(uint256).max);
        vm.stopPrank();
    }

    function _open() internal returns (uint256 id) {
        vm.prank(lender);
        uint64 offerId = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 1200, 90 days, 1 days,
                                       true, 1e14);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(token), amount);
        uint256 value = amount * oracle.price() / 1e36;
        uint256 loanAmt = value * 30 / 100;
        LombardMarket.Levels memory lv = LombardMarket.Levels(6500, 7500, 5500);
        LombardMarket.LoanTerms memory t = LombardMarket.LoanTerms(holder, offerId, keccak256(abi.encode(a, q)),
            loanAmt, 6000, lv, nonce++, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 sh = keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount,
                                          t.maxLtvBps, lh, t.nonce, t.deadline));
        (uint8 v, bytes32 r, bytes32 s) =
            vm.sign(riskKey, keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), sh)));
        vm.prank(holder);
        (id,) = mkt.borrow(t, abi.encodePacked(r, s, v), a, q, holder);
    }

    function test_fork_deposit_and_return_on_repayment() public {
        uint256 before = token.balanceOf(holder);
        uint256 id = _open();
        (, uint256[] memory q) = mkt.collateral(id);
        assertApproxEqAbs(token.balanceOf(address(mkt)), amount, 2, "market holds the collateral");
        assertEq(q[0], token.balanceOf(address(mkt)), "the loan is credited with what arrived");
        vm.prank(holder);
        mkt.repay(id, type(uint256).max);
        assertLe(token.balanceOf(address(mkt)), 2, "collateral returned");
        assertApproxEqAbs(token.balanceOf(holder), before, 4);
    }

    function test_fork_liquidation_sends_the_token_to_the_sale_adapter() public {
        uint256 id = _open();
        oracle.set(oracle.price() * 38 / 100);         // LTV 30% -> ~79%, past the 75% liquidation level
        vm.prank(keeper);
        mkt.liquidate(id, address(token), amount / 4, adapter, "");
        assertApproxEqAbs(token.balanceOf(address(adapter)), amount / 4, 2, "adapter received the sold collateral");
    }
}
