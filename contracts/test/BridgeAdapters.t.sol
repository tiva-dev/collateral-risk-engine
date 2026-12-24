// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {CctpAdapter, ITokenMessengerV2} from "../src/bridges/CctpAdapter.sol";
import {Usdt0Adapter, IOFT, SendParam, MessagingFee, MessagingReceipt, OFTReceipt} from "../src/bridges/Usdt0Adapter.sol";
import {AcrossAdapter, ISpokePool} from "../src/bridges/AcrossAdapter.sol";
import {MockToken} from "./Mocks.sol";

contract MockOft is IOFT {
    IERC20 public token;
    SendParam public last;
    uint256 public fee;
    address public refund;

    constructor(IERC20 t) { token = t; }

    function send(SendParam calldata p, MessagingFee calldata f, address refundAddress)
        external payable returns (MessagingReceipt memory r, OFTReceipt memory o)
    {
        token.transferFrom(msg.sender, address(this), p.amountLD);
        (last, fee, refund) = (p, f.nativeFee, refundAddress);
        require(msg.value == f.nativeFee, "fee");
        o = OFTReceipt(p.amountLD, p.amountLD);
        r.fee = f;
    }
}

contract MockSpoke is ISpokePool {
    address public depositor;
    address public recipient;
    address public outToken;
    uint256 public inAmount;
    uint256 public outAmount;
    uint256 public chainId;

    function depositV3(address d, address r, address inToken, address o, uint256 i, uint256 out, uint256 c, address,
                       uint32, uint32, uint32, bytes calldata) external payable {
        IERC20(inToken).transferFrom(msg.sender, address(this), i);
        (depositor, recipient, outToken, inAmount, outAmount, chainId) = (d, r, o, i, out, c);
    }
}

contract MockMessengerB is ITokenMessengerV2 {
    function depositForBurn(uint256 a, uint32, bytes32, address token, bytes32, uint256, uint32) external {
        IERC20(token).transferFrom(msg.sender, address(this), a);
    }
}

/// The three bridge adapters with mocked protocols: what they pass on, what they refuse, and that
/// they hold nothing (no tokens, no approvals) after a call. Fork tests check them against the live
/// protocols (ForkVaultBridges.t.sol).
contract BridgeAdaptersTest is Test {
    MockToken usdt = new MockToken("USDT", 6);
    MockToken usdc = new MockToken("USDC", 6);
    MockToken weth = new MockToken("WETH", 18);
    address vault = address(0xBA17);
    address there = address(0x7E4E);

    function test_usdt0_sends_to_the_recipient_with_the_fee_and_refunds_to_the_sender() public {
        MockOft oft = new MockOft(IERC20(address(usdt)));
        Usdt0Adapter a = new Usdt0Adapter(address(this), oft, address(usdt));
        a.setDestination(30110, true);
        usdt.mint(vault, 100e6);
        vm.deal(vault, 1 ether);
        vm.startPrank(vault);
        usdt.approve(address(a), 100e6);
        a.bridge{value: 0.01 ether}(address(usdt), 100e6, there, abi.encode(uint32(30110), uint256(99.5e6), bytes("")));
        vm.stopPrank();
        (uint32 eid, bytes32 to, uint256 amt, uint256 minAmt,,,) = oft.last();
        assertEq(eid, 30110);
        assertEq(to, bytes32(uint256(uint160(there))));
        assertEq(amt, 100e6);
        assertEq(minAmt, 99.5e6);
        assertEq(oft.fee(), 0.01 ether);
        assertEq(oft.refund(), vault);
        assertEq(usdt.balanceOf(address(a)), 0);
        assertEq(usdt.allowance(address(a), address(oft)), 0);
    }

    function test_usdt0_refuses_another_token() public {
        Usdt0Adapter a = new Usdt0Adapter(address(this), new MockOft(IERC20(address(usdt))), address(usdt));
        vm.expectRevert(Usdt0Adapter.NotUsdt.selector);
        a.bridge(address(usdc), 1, there, abi.encode(uint32(1), uint256(1), bytes("")));
    }

    function test_across_deposits_for_the_recipient_and_refunds_go_to_the_sender() public {
        MockSpoke spoke = new MockSpoke();
        AcrossAdapter a = new AcrossAdapter(address(this), spoke);
        a.setRoute(address(weth), 42161, address(0xA4), 0.98e18);
        weth.mint(vault, 1 ether);
        vm.startPrank(vault);
        weth.approve(address(a), 1 ether);
        a.bridge(address(weth), 1 ether, there, abi.encode(address(0xA4), uint256(0.99 ether), uint256(42161), address(0),
                 uint32(block.timestamp), uint32(block.timestamp + 1 hours), uint32(0)));
        vm.stopPrank();
        assertEq(spoke.depositor(), vault);                 // an unfilled deposit is refunded to the vault
        assertEq(spoke.recipient(), there);
        assertEq(spoke.outToken(), address(0xA4));
        assertEq(spoke.inAmount(), 1 ether);
        assertEq(spoke.outAmount(), 0.99 ether);
        assertEq(spoke.chainId(), 42161);
        assertEq(weth.balanceOf(address(a)), 0);
        assertEq(weth.allowance(address(a), address(spoke)), 0);
    }

    function test_across_and_cctp_refuse_native_value() public {
        AcrossAdapter a = new AcrossAdapter(address(this), new MockSpoke());
        CctpAdapter c = new CctpAdapter(address(this), new MockMessengerB(), address(usdc));
        vm.deal(vault, 1 ether);
        vm.startPrank(vault);
        vm.expectRevert(AcrossAdapter.NoValue.selector);
        a.bridge{value: 1}(address(weth), 1, there, "");
        vm.expectRevert(CctpAdapter.NoValue.selector);
        c.bridge{value: 1}(address(usdc), 1, there, abi.encode(uint32(6), uint256(0), uint32(2000)));
        vm.expectRevert(CctpAdapter.NotUsdc.selector);
        c.bridge(address(weth), 1, there, abi.encode(uint32(6), uint256(0), uint32(2000)));
        vm.stopPrank();
    }
}
