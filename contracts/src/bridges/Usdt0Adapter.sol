// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {IBridgeAdapter} from "../v2/LombardVault.sol";

struct SendParam {
    uint32 dstEid;
    bytes32 to;
    uint256 amountLD;
    uint256 minAmountLD;
    bytes extraOptions;
    bytes composeMsg;
    bytes oftCmd;
}

struct MessagingFee {
    uint256 nativeFee;
    uint256 lzTokenFee;
}

struct MessagingReceipt {
    bytes32 guid;
    uint64 nonce;
    MessagingFee fee;
}

struct OFTReceipt {
    uint256 amountSentLD;
    uint256 amountReceivedLD;
}

/// USDT0 (Tether's omnichain USDT on LayerZero): the OFT on most chains, the lockbox adapter on Ethereum.
interface IOFT {
    function send(SendParam calldata p, MessagingFee calldata fee, address refundAddress)
        external payable returns (MessagingReceipt memory, OFTReceipt memory);
}

/// @title USDT to another network through USDT0 (LayerZero OFT)
/// @notice ``data`` = abi.encode(uint32 dstEid, uint256 minAmount, bytes extraOptions). LayerZero's fee
/// (quoted with ``quoteSend``) is the call's value; any excess is refunded to the sender (the vault).
/// Delivers only to ``recipient``; no compose message. Holds nothing between calls. Only to the endpoints
/// its owner lists, and at least all but MAX_FEE_BPS of the amount must arrive.
contract Usdt0Adapter is IBridgeAdapter, Ownable2Step {
    using SafeERC20 for IERC20;

    IOFT public immutable oft;
    address public immutable token;
    uint256 public constant MAX_FEE_BPS = 50;
    mapping(uint32 => bool) public destination;

    event DestinationSet(uint32 eid, bool allowed);

    event Sent(address indexed from, uint32 dstEid, address recipient, uint256 amount);

    error NotUsdt();
    error NotADestination();
    error TooCostly();

    constructor(address owner_, IOFT oft_, address token_) Ownable(owner_) {
        oft = oft_;
        token = token_;
    }

    function setDestination(uint32 eid, bool allowed) external onlyOwner {
        destination[eid] = allowed;
        emit DestinationSet(eid, allowed);
    }

    function bridge(address token_, uint256 amount, address recipient, bytes calldata data) external payable {
        if (token_ != token) revert NotUsdt();
        (uint32 eid, uint256 minAmount, bytes memory options) = abi.decode(data, (uint32, uint256, bytes));
        if (!destination[eid]) revert NotADestination();
        if (minAmount < amount - amount * MAX_FEE_BPS / 10_000) revert TooCostly();
        IERC20(token).safeTransferFrom(msg.sender, address(this), amount);
        IERC20(token).forceApprove(address(oft), amount);
        oft.send{value: msg.value}(
            SendParam(eid, bytes32(uint256(uint160(recipient))), amount, minAmount, options, "", ""),
            MessagingFee(msg.value, 0), msg.sender);
        IERC20(token).forceApprove(address(oft), 0);
        emit Sent(msg.sender, eid, recipient, amount);
    }
}
