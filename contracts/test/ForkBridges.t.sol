// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

interface ITokenMessengerV2 {
    function depositForBurn(uint256 amount, uint32 destinationDomain, bytes32 mintRecipient, address burnToken,
                            bytes32 destinationCaller, uint256 maxFee, uint32 minFinalityThreshold) external;
}

interface IMessageTransmitterV2 {
    function receiveMessage(bytes calldata message, bytes calldata attestation) external returns (bool);
}

struct SendParam { uint32 dstEid; bytes32 to; uint256 amountLD; uint256 minAmountLD; bytes extraOptions; bytes composeMsg; bytes oftCmd; }
struct MessagingFee { uint256 nativeFee; uint256 lzTokenFee; }
struct MessagingReceipt { bytes32 guid; uint64 nonce; MessagingFee fee; }
struct OFTReceipt { uint256 amountSentLD; uint256 amountReceivedLD; }

interface IOFT {
    function quoteSend(SendParam calldata p, bool payInLzToken) external view returns (MessagingFee memory);
    function send(SendParam calldata p, MessagingFee calldata fee, address refundAddress)
        external payable returns (MessagingReceipt memory, OFTReceipt memory);
    function peers(uint32 eid) external view returns (bytes32);
}

interface IUSDT { function approve(address, uint256) external; }

/// The issuers' own cross-chain routes, called exactly as the back end builds the calls
/// (app/onchain/bridges.py), on a fork of Ethereum. The calldata is checked byte for byte against
/// Solidity's encoding, then sent: CCTP burns the USDC for Base, USDT0 locks the USDT for Arbitrum.
contract BridgeEncodingTest is Test {
    address constant REC = address(0xB0B0B);

    function test_python_bridge_calls_match_solidity() public pure {
        assertEq(hex"8e0250ee000000000000000000000000000000000000000000000000000000003b9aca00000000000000000000000000000000000000000000000000000000000000000600000000000000000000000000000000000000000000000000000000000b0b0b000000000000000000000000a0b86991c6218b36c1d19d4a2e9eb0ce3606eb480000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000007d0", abi.encodeCall(ITokenMessengerV2.depositForBurn,
            (1_000e6, 6, bytes32(uint256(uint160(REC))), 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48, bytes32(0), 0, 2000)));
        assertEq(hex"8e0250ee000000000000000000000000000000000000000000000000000000003b9aca00000000000000000000000000000000000000000000000000000000000000000600000000000000000000000000000000000000000000000000000000000b0b0b000000000000000000000000a0b86991c6218b36c1d19d4a2e9eb0ce3606eb480000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000001fbd000000000000000000000000000000000000000000000000000000000000003e8", abi.encodeCall(ITokenMessengerV2.depositForBurn,
            (1_000e6, 6, bytes32(uint256(uint160(REC))), 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48, bytes32(0), 130_000, 1000)));
        SendParam memory p = SendParam(30110, bytes32(uint256(uint160(REC))), 1_000e6, 1_000e6, "", "", "");
        assertEq(hex"3b6f743b00000000000000000000000000000000000000000000000000000000000000400000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000759e00000000000000000000000000000000000000000000000000000000000b0b0b000000000000000000000000000000000000000000000000000000003b9aca00000000000000000000000000000000000000000000000000000000003b9aca0000000000000000000000000000000000000000000000000000000000000000e000000000000000000000000000000000000000000000000000000000000001000000000000000000000000000000000000000000000000000000000000000120000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000", abi.encodeCall(IOFT.quoteSend, (p, false)));
        assertEq(hex"c7c7f5b300000000000000000000000000000000000000000000000000000000000000800000000000000000000000000000000000000000000000000000000000000309000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000a11ce000000000000000000000000000000000000000000000000000000000000759e00000000000000000000000000000000000000000000000000000000000b0b0b000000000000000000000000000000000000000000000000000000003b9aca00000000000000000000000000000000000000000000000000000000003b9aca0000000000000000000000000000000000000000000000000000000000000000e000000000000000000000000000000000000000000000000000000000000001000000000000000000000000000000000000000000000000000000000000000120000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000", abi.encodeCall(IOFT.send, (p, MessagingFee(777, 0), address(0xA11cE))));
        bytes memory m = new bytes(70);
        bytes memory a = new bytes(65);
        for (uint256 i; i < 70; ++i) m[i] = 0xab;
        for (uint256 i; i < 65; ++i) a[i] = 0xcd;
        assertEq(hex"57ecfd28000000000000000000000000000000000000000000000000000000000000004000000000000000000000000000000000000000000000000000000000000000c00000000000000000000000000000000000000000000000000000000000000046abababababababababababababababababababababababababababababababababababababababababababababababababababababababababababababababababababababab00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000041cdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcd00000000000000000000000000000000000000000000000000000000000000", abi.encodeCall(IMessageTransmitterV2.receiveMessage, (m, a)));
    }
}

contract ForkBridgesTest is Test {
    address constant USDC = 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48;
    address constant USDT = 0xdAC17F958D2ee523a2206206994597C13D831ec7;
    address constant MESSENGER = 0x28b5a0e9C621a5BadaA536219b3a228C8168cf5d;
    address constant USDT0 = 0x6C96dE32CEa08842dcc4058c14d3aaAD7Fa41dee;
    address constant USER = address(0x5E4D);
    address constant REC = address(0xB0B0B);

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
        if (!vm.envOr("FORK_BRIDGES", false)) vm.skip(true);
    }

    function test_fork_cctp_burns_usdc_for_base() public {
        deal(USDC, USER, 1_000e6);
        uint256 supply = IERC20(USDC).totalSupply();
        vm.startPrank(USER);
        (bool ok,) = USDC.call(hex"095ea7b300000000000000000000000028b5a0e9c621a5badaa536219b3a228c8168cf5d000000000000000000000000000000000000000000000000000000003b9aca00");
        require(ok, "approve");
        (ok,) = MESSENGER.call(hex"8e0250ee000000000000000000000000000000000000000000000000000000003b9aca00000000000000000000000000000000000000000000000000000000000000000600000000000000000000000000000000000000000000000000000000000b0b0b000000000000000000000000a0b86991c6218b36c1d19d4a2e9eb0ce3606eb480000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000007d0");
        require(ok, "depositForBurn");
        vm.stopPrank();
        assertEq(IERC20(USDC).balanceOf(USER), 0);
        assertEq(supply - IERC20(USDC).totalSupply(), 1_000e6);        // burned on Ethereum, to be minted on Base
        emit log_named_uint("FORKBRIDGE CCTP burned for Base (6dp)", supply - IERC20(USDC).totalSupply());
    }

    function test_fork_usdt0_locks_usdt_for_arbitrum() public {
        assertTrue(IOFT(USDT0).peers(30110) != bytes32(0));            // USDT0 knows its Arbitrum contract
        deal(USDT, USER, 1_000e6, true);
        SendParam memory p = SendParam(30110, bytes32(uint256(uint160(REC))), 1_000e6, 1_000e6, "", "", "");
        MessagingFee memory fee = IOFT(USDT0).quoteSend(p, false);
        assertGt(fee.nativeFee, 0);
        vm.deal(USER, fee.nativeFee);
        vm.startPrank(USER);
        IUSDT(USDT).approve(USDT0, 1_000e6);
        (MessagingReceipt memory m, OFTReceipt memory o) = IOFT(USDT0).send{value: fee.nativeFee}(p, fee, USER);
        vm.stopPrank();
        assertEq(IERC20(USDT).balanceOf(USER), 0);                     // taken from the wallet and locked
        assertEq(o.amountSentLD, 1_000e6);
        assertEq(o.amountReceivedLD, 1_000e6);                         // one for one on Arbitrum
        assertEq(m.fee.nativeFee, fee.nativeFee);                      // the fee quoted is the fee paid
        assertTrue(m.guid != bytes32(0));
        emit log_named_uint("FORKBRIDGE USDT0 sent to Arbitrum (6dp)", o.amountReceivedLD);
        emit log_named_uint("FORKBRIDGE LayerZero fee (wei)", fee.nativeFee);
    }
}
