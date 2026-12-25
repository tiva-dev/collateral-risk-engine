// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {MockToken, MockOracle} from "./Mocks.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

interface ICoinbaseSmartWalletFactory {
    function createAccount(bytes[] calldata owners, uint256 nonce) external payable returns (address);
}

interface ICoinbaseSmartWallet {
    function execute(address target, uint256 value, bytes calldata data) external payable;
    function entryPoint() external view returns (address);
    function isOwnerBytes(bytes calldata account) external view returns (bool);
}

/// A borrower whose account is a passkey (FORK_PASSKEY=true, fork of Base): Coinbase's Smart Wallet
/// owned only by a P-256 public key, no Ethereum key. Its vault is created, receives the stock,
/// borrows with Lombard's signed terms, repays and withdraws, every call made by the wallet itself
/// as the ERC-4337 EntryPoint executes it once the passkey has signed (the wallet checks the
/// passkey's WebAuthn signature; that check is the wallet's, so the EntryPoint is impersonated).
contract ForkPasskeyTest is Test {
    address constant FACTORY = 0x0BA5ED0c6AA8c49038F819E587E2633c4A9F428a;

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
        if (!vm.envOr("FORK_PASSKEY", false)) vm.skip(true);
    }

    function test_fork_a_passkey_account_owns_a_vault_and_borrows() public {
        // a P-256 public key (x, y): the passkey; no Ethereum address owns this account
        bytes[] memory owners = new bytes[](1);
        owners[0] = abi.encode(uint256(0x65a2fa44daad46eab0278703edb6c4dcf5e30b8a9aec09fdc71611f4f0c4b4b5),
                               uint256(0x7c1fdc79b2ed8ab9e6bbfdc0e8e1f73a1e2d3b9c8a7f60e5d4c3b2a1908f7e6d));
        ICoinbaseSmartWallet w = ICoinbaseSmartWallet(ICoinbaseSmartWalletFactory(FACTORY).createAccount(owners, 0));
        assertTrue(w.isOwnerBytes(owners[0]));
        address ep = w.entryPoint();

        uint256 riskKey = 0xA11CE;
        VaultFactory factory = new VaultFactory(address(this));
        factory.proposeImplementation(address(new LombardVault()));
        LombardMarketV2 mkt = new LombardMarketV2(address(this), vm.addr(riskKey), address(0x4EE9), factory);
        factory.setMarket(address(mkt));
        MockToken usdc = new MockToken("USDC", 6);
        MockToken stock = new MockToken("NVDAx", 18);
        MockOracle o = new MockOracle();
        o.set(180e6 * 1e36 / 1e18);
        mkt.listAsset(address(stock), address(usdc), IPriceOracle(address(o)), 3600, 300, true);
        usdc.mint(address(0x1E), 1e12);
        vm.startPrank(address(0x1E));
        usdc.approve(address(mkt), type(uint256).max);
        uint64 offerId = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 1200, 90 days, 1 days, true, 1e11);
        vm.stopPrank();

        address vault = factory.vaultOf(address(w));
        stock.mint(vault, 10e18);                                     // 10 shares, $1,800, sent from an exchange
        vm.prank(address(w));
        factory.create(address(w));
        assertEq(LombardVault(payable(vault)).owner(), address(w));

        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(stock), 10e18);
        LombardMarketV2.Levels memory lv = LombardMarketV2.Levels(6500, 7500, 5500);
        LombardMarketV2.LoanTerms memory t = LombardMarketV2.LoanTerms(address(w), offerId, keccak256(abi.encode(vault, a, q)),
            500e6, 6000, lv, 1, uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 sh = keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps,
                                          lh, t.nonce, t.deadline));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(riskKey, keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), sh)));

        vm.startPrank(ep);                                            // the passkey signed; the EntryPoint executes
        w.execute(address(mkt), 0, abi.encodeCall(mkt.borrow, (t, abi.encodePacked(r, s, v), vault, a, q, address(w))));
        assertEq(usdc.balanceOf(address(w)), 500e6, "the loan reached the passkey account");
        usdc.mint(address(w), 10e6);                                  // a little for interest
        w.execute(address(usdc), 0, abi.encodeCall(IERC20.approve, (address(mkt), type(uint256).max)));
        w.execute(address(mkt), 0, abi.encodeCall(mkt.repay, (0, type(uint256).max)));
        w.execute(vault, 0, abi.encodeCall(LombardVault.withdraw, (address(stock), 10e18, address(w))));
        vm.stopPrank();
        assertEq(stock.balanceOf(address(w)), 10e18, "the stock is back with the passkey account");
        emit log_named_address("FORKPASSKEY passkey account", address(w));
        emit log_named_address("FORKPASSKEY its vault", vault);
    }
}
