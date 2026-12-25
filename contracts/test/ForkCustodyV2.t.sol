// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {IERC20Metadata} from "@openzeppelin/contracts/token/ERC20/extensions/IERC20Metadata.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MockToken, MockOracle, MockAdapter} from "./Mocks.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

/// The vault version with a real tokenized stock (FORK=true, FORK_TOKEN, FORK_HOLDER; same matrix as
/// ForkCustody.t.sol). The collateral never goes to the market: the holder sends it to their own
/// vault (a plain transfer, as from an exchange), borrows, takes part back while the loan is open,
/// repays and withdraws the rest; or the keeper sells from the vault past the sale level. A token
/// whose issuer blocks contracts, or the vault clone it has not allow-listed, fails here.
contract ForkCustodyV2Test is Test {
    LombardMarketV2 mkt;
    VaultFactory factory;
    MockToken usdc;
    MockOracle oracle;
    MockAdapter adapter;
    IERC20 token;
    address holder;
    address vault;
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
        factory = new VaultFactory(owner);
        {
            address impl = address(new LombardVault());
            vm.prank(owner);
            factory.proposeImplementation(impl);
        }
        mkt = new LombardMarketV2(owner, vm.addr(riskKey), keeper, factory);
        usdc = new MockToken("USDC", 6);
        oracle = new MockOracle();
        oracle.set(100e6 * 1e36 / 10 ** dec);           // a nominal $100 a token: only custody is tested
        adapter = new MockAdapter(oracle);
        vm.startPrank(owner);
        factory.setMarket(address(mkt));
        mkt.listAsset(address(token), address(usdc), IPriceOracle(address(oracle)), 3600, 300, true);
        mkt.setAdapter(address(adapter), true);
        vm.stopPrank();
        usdc.mint(lender, 1e15);
        usdc.mint(holder, 1e15);
        vm.prank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        vm.prank(holder);
        usdc.approve(address(mkt), type(uint256).max);
        vault = factory.vaultOf(holder);
        vm.prank(holder);
        token.transfer(vault, amount);                   // before the vault exists, as from an exchange
        vm.prank(holder);
        factory.create(holder);
    }

    function _sign(bytes32 structHash) internal view returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(riskKey, keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), structHash)));
        return abi.encodePacked(r, s, v);
    }

    function _open() internal returns (uint256 id, uint256 held) {
        vm.prank(lender);
        uint64 offerId = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 1200, 90 days, 1 days, true, 1e14);
        held = token.balanceOf(vault);                   // what arrived (xStocks may round by a unit)
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(token), held);
        uint256 loanAmt = held * oracle.price() / 1e36 * 30 / 100;
        LombardMarketV2.Levels memory lv = LombardMarketV2.Levels(6500, 7500, 5500);
        LombardMarketV2.LoanTerms memory t = LombardMarketV2.LoanTerms(holder, offerId, keccak256(abi.encode(vault, a, q)),
            loanAmt, 6000, lv, nonce++, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes memory sig = _sign(keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount,
                                                      t.maxLtvBps, lh, t.nonce, t.deadline)));
        vm.prank(holder);
        (id,) = mkt.borrow(t, sig, vault, a, q, holder);
    }

    function test_fork_vault_withdraw_while_open_then_repay_and_take_back() public {
        uint256 before = token.balanceOf(holder);
        (uint256 id, uint256 held) = _open();
        assertEq(token.balanceOf(address(mkt)), 0, "the market never holds the collateral");
        uint256 part = held / 5;
        (uint64 n, uint64 dl) = (nonce++, uint64(block.timestamp + 600));
        bytes memory sig = _sign(keccak256(abi.encode(mkt.WITHDRAWAL_TYPEHASH(), id, address(token), part, uint16(6000), mkt.loan(id).withdrawals, n, dl)));
        vm.prank(holder);
        mkt.withdrawCollateral(id, address(token), part, holder, 6000, n, dl, sig);
        assertApproxEqAbs(token.balanceOf(vault), held - part, 2, "part came back while the loan is open");
        vm.prank(holder);
        mkt.repay(id, type(uint256).max);
        uint256 rest = token.balanceOf(vault);
        vm.prank(holder);
        LombardVault(payable(vault)).withdraw(address(token), rest, holder);
        assertLe(token.balanceOf(vault), 2, "vault emptied by its owner");
        // the holder sent ``amount`` to the vault in setUp (before ``before`` was read): all of what
        // the vault held is back with them, give or take the token's own rounding
        assertApproxEqAbs(token.balanceOf(holder), before + held, 6);
    }

    function test_fork_vault_liquidation_sends_the_token_to_the_sale_adapter() public {
        (uint256 id, uint256 held) = _open();
        oracle.set(oracle.price() * 38 / 100);          // LTV 30% -> ~79%, past the 75% sale level
        vm.prank(keeper);
        mkt.liquidate(id, address(token), held / 4, adapter, "");
        assertApproxEqAbs(token.balanceOf(address(adapter)), held / 4, 2, "the sale adapter received it from the vault");
    }
}
