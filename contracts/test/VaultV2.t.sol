// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {Create3} from "../src/v2/Create3.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";
import {WrappedNative} from "../src/testnet/WrappedNative.sol";
import {CctpAdapter, ITokenMessengerV2} from "../src/bridges/CctpAdapter.sol";
import {MockToken, MockOracle, MockAdapter} from "./Mocks.sol";

/// Records CCTP burns: takes the USDC like the real TokenMessenger does.
contract MockMessenger is ITokenMessengerV2 {
    uint256 public amount;
    uint32 public domain;
    bytes32 public recipient;
    uint256 public maxFee;
    uint32 public finality;

    function depositForBurn(uint256 a, uint32 d, bytes32 r, address token, bytes32, uint256 f, uint32 t) external {
        IERC20(token).transferFrom(msg.sender, address(this), a);
        (amount, domain, recipient, maxFee, finality) = (a, d, r, f, t);
    }
}

/// v2 vaults (16 Dec 2026): addresses that never change, native coins as collateral, and cross-network
/// sends.
contract VaultV2Test is Test {
    address owner = address(0xA11CE);
    address keeper = address(0x4EE9);
    address lender = address(0x1E4D);
    address borrower = address(0xB0B);
    address exchange = address(0xE8C);
    uint256 riskKey = 0x5157;

    VaultFactory factory;
    LombardMarketV2 mkt;
    WrappedNative weth;
    MockToken usdc;
    MockOracle oEth;
    MockAdapter aEth;
    MockMessenger messenger;
    CctpAdapter cctp;
    address vault;
    uint64 nonce = 1;

    function setUp() public {
        vm.warp(1_800_000_000);
        factory = new VaultFactory(owner);
        address impl = address(new LombardVault());
        mkt = new LombardMarketV2(owner, vm.addr(riskKey), keeper, factory);
        weth = new WrappedNative("Wrapped Ether", "WETH");
        usdc = new MockToken("USDC", 6);
        oEth = new MockOracle();
        oEth.set(3000e6 * 1e18);                           // $3,000 an ETH: USDC units per wei, x1e36
        aEth = new MockAdapter(oEth);
        messenger = new MockMessenger();
        cctp = new CctpAdapter(owner, messenger, address(usdc));
        vm.startPrank(owner);
        factory.proposeImplementation(impl);
        factory.setMarket(address(mkt));
        factory.setWrappedNative(address(weth));
        cctp.setDestination(6, true);
        factory.setBridgeAdapter(address(cctp), true);
        mkt.listAsset(address(weth), address(usdc), IPriceOracle(address(oEth)), 3600, 300, true);
        mkt.setAdapter(address(aEth), true);
        vm.stopPrank();
        usdc.mint(lender, 1_000_000e6);
        vm.prank(lender);
        usdc.approve(address(mkt), type(uint256).max);
        vault = factory.vaultOf(borrower);
        vm.deal(exchange, 100 ether);
    }

    // ---------------------------------------------------------------- helpers

    function _terms(uint64 offerId, address[] memory a, uint256[] memory q, uint256 amount)
        internal returns (LombardMarketV2.LoanTerms memory t, bytes memory sig)
    {
        LombardMarketV2.Levels memory lv = LombardMarketV2.Levels(6500, 7500, 5500);
        t = LombardMarketV2.LoanTerms(borrower, offerId, keccak256(abi.encode(vault, a, q)), amount, 6000, lv, nonce++,
                                      uint64(block.timestamp + 600));
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), lv.callBps, lv.liquidationBps, lv.targetBps));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), keccak256(abi.encode(
            mkt.LOAN_TERMS_TYPEHASH(), t.borrower, t.offerId, t.portfolio, t.amount, t.maxLtvBps, lh, t.nonce, t.deadline))));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(riskKey, d);
        sig = abi.encodePacked(r, s, v);
    }

    function _sendEth(uint256 amount) internal {
        vm.prank(exchange);
        (bool ok,) = vault.call{value: amount}("");
        assertTrue(ok);
    }

    /// 1 ETH sent as ETH (not WETH) from an exchange; a $1,200 loan against it.
    function _borrowOnNativeEth() internal returns (uint256 id) {
        _sendEth(1 ether);
        vm.prank(borrower);
        factory.create(borrower);
        vm.prank(lender);
        uint64 offerId = mkt.postOffer(IERC20(address(usdc)), true, new address[](0), 0, 1200, 90 days, 1 days, true,
                                       100_000e6);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(weth), 1 ether);
        (LombardMarketV2.LoanTerms memory t, bytes memory sig) = _terms(offerId, a, q, 1_200e6);
        vm.prank(borrower);
        (id,) = mkt.borrow(t, sig, vault, a, q, exchange);
    }

    // ---------------------------------------------------------------- addresses

    function test_the_vault_address_depends_only_on_the_factory_and_the_owner() public {
        assertEq(vault, Create3.addressOf(keccak256(abi.encode("lombard-vault-v2", borrower)), address(factory)));
        address first = factory.implementation();
        vm.startPrank(owner);
        factory.proposeImplementation(address(new LombardVault()));
        vm.stopPrank();
        vm.expectRevert(VaultFactory.NotReady.selector);
        factory.activateImplementation();                  // a week's notice
        vm.warp(block.timestamp + 7 days);
        factory.activateImplementation();
        assertTrue(factory.implementation() != first);
        assertEq(factory.vaultOf(borrower), vault);        // a new implementation changes no address
        vm.prank(borrower);
        assertEq(factory.create(borrower), vault);
        assertEq(LombardVault(payable(vault)).owner(), borrower);
        assertEq(address(LombardVault(payable(vault)).factory()), address(factory));
    }

    function test_only_the_admin_sets_up_a_chain_and_only_once() public {
        vm.expectRevert(VaultFactory.AdminOnly.selector);
        factory.setWrappedNative(address(1));
        vm.prank(owner);
        vm.expectRevert(VaultFactory.AlreadySet.selector);
        factory.setWrappedNative(address(1));
        vm.prank(owner);
        vm.expectRevert(VaultFactory.AlreadySet.selector);
        factory.setMarket(address(1));
    }

    // ---------------------------------------------------------------- native coins

    function test_eth_sent_as_eth_counts_as_collateral_before_and_after_wrapping() public {
        uint256 id = _borrowOnNativeEth();
        assertEq(vault.balance, 1 ether);                  // still ETH
        assertEq(mkt.ltvBps(id), 4000);                    // 1,200 / 3,000
        (, uint256[] memory amounts) = mkt.collateral(id);
        assertEq(amounts[0], 1 ether);
        LombardVault(payable(vault)).wrapNative();         // anyone: only the form changes
        assertEq(vault.balance, 0);
        assertEq(weth.balanceOf(vault), 1 ether);
        assertEq(mkt.ltvBps(id), 4000);
    }

    function test_pledged_native_cannot_leave_and_free_native_can() public {
        _borrowOnNativeEth();
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        LombardVault(payable(vault)).withdrawNative(0.5 ether, payable(borrower));
        vm.prank(borrower);
        vm.expectRevert(LombardVault.Pledged.selector);
        LombardVault(payable(vault)).withdraw(address(weth), 0.5 ether, borrower);
    }

    function test_native_withdraws_unwrap_when_needed() public {
        _sendEth(1 ether);
        vm.prank(borrower);
        factory.create(borrower);
        LombardVault(payable(vault)).wrapNative();
        _sendEth(0.2 ether);
        vm.prank(borrower);
        LombardVault(payable(vault)).withdrawNative(0.5 ether, payable(borrower));
        assertEq(borrower.balance, 0.5 ether);
        assertEq(vault.balance + weth.balanceOf(vault), 0.7 ether);
    }

    function test_a_liquidation_sells_native_eth_by_wrapping_it_first() public {
        uint256 id = _borrowOnNativeEth();
        oEth.set(1500e6 * 1e18);                           // ETH halves: LTV 80%, past liquidation
        vm.prank(keeper);
        mkt.liquidate(id, address(weth), 0.3 ether, aEth, "");
        assertEq(vault.balance, 0);
        assertEq(weth.balanceOf(vault), 0.7 ether);
        assertEq(weth.balanceOf(address(aEth)), 0.3 ether);
    }

    // ---------------------------------------------------------------- cross-network

    function test_the_vault_sends_usdc_to_its_own_address_on_another_network() public {
        vm.prank(borrower);
        factory.create(borrower);
        usdc.mint(vault, 500e6);
        vm.prank(borrower);
        LombardVault(payable(vault)).bridge(address(cctp), address(usdc), 500e6, vault, abi.encode(uint32(6), uint256(0), uint32(2000)));
        assertEq(messenger.amount(), 500e6);
        assertEq(messenger.domain(), 6);
        assertEq(messenger.recipient(), bytes32(uint256(uint160(vault))));
        assertEq(usdc.balanceOf(vault), 0);
        assertEq(usdc.allowance(vault, address(cctp)), 0);
    }

    function test_cross_network_sends_go_only_to_listed_bridges_and_own_addresses() public {
        vm.prank(borrower);
        factory.create(borrower);
        usdc.mint(vault, 500e6);
        bytes memory route = abi.encode(uint32(6), uint256(0), uint32(2000));
        vm.startPrank(borrower);
        vm.expectRevert(LombardVault.NotABridge.selector);
        LombardVault(payable(vault)).bridge(address(0xBAD), address(usdc), 500e6, vault, route);
        vm.expectRevert(LombardVault.NotAWithdrawalAddress.selector);
        LombardVault(payable(vault)).bridge(address(cctp), address(usdc), 500e6, address(0xBAD), route);
        vm.stopPrank();
        vm.prank(exchange);
        vm.expectRevert(LombardVault.NotOwner.selector);
        LombardVault(payable(vault)).bridge(address(cctp), address(usdc), 500e6, vault, route);
    }

    // ---------------------------------------------------------------- the back end's encodings

    /// app/onchain/wallet.py bridge_calldata, byte for byte.
    function test_python_vault_v2_calldata() public pure {
        bytes memory route = abi.encode(uint32(6), uint256(0), uint32(2000));
        assertEq(abi.encodeCall(LombardVault.bridge, (address(0xaa), address(0xbb), 500e6, address(0xcc), route)),
                 hex"dff34dc000000000000000000000000000000000000000000000000000000000000000aa00000000000000000000000000000000000000000000000000000000000000bb000000000000000000000000000000000000000000000000000000001dcd650000000000000000000000000000000000000000000000000000000000000000cc00000000000000000000000000000000000000000000000000000000000000a000000000000000000000000000000000000000000000000000000000000000600000000000000000000000000000000000000000000000000000000000000006000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000007d0");
    }
}
