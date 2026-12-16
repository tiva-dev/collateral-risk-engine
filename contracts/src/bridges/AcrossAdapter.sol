// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {IBridgeAdapter} from "../v2/LombardVault.sol";

/// Across V3 SpokePool.
interface ISpokePool {
    function depositV3(address depositor, address recipient, address inputToken, address outputToken,
                       uint256 inputAmount, uint256 outputAmount, uint256 destinationChainId, address exclusiveRelayer,
                       uint32 quoteTimestamp, uint32 fillDeadline, uint32 exclusivityDeadline, bytes calldata message)
        external payable;
}

/// @title Any token Across carries (WETH, WBTC, USDC, USDT...) to another network
/// @notice ``data`` = abi.encode(address outputToken, uint256 outputAmount, uint256 destinationChainId,
/// address exclusiveRelayer, uint32 quoteTimestamp, uint32 fillDeadline, uint32 exclusivityDeadline),
/// from Across's quote. A relayer pays ``recipient`` ``outputAmount`` of ``outputToken`` there; if none
/// does by the deadline, Across refunds the input to the depositor (the vault). No message: nothing runs
/// on arrival. Holds nothing between calls.
contract AcrossAdapter is IBridgeAdapter {
    using SafeERC20 for IERC20;

    ISpokePool public immutable spokePool;

    event Sent(address indexed from, address token, uint256 amount, uint256 destinationChainId, address recipient);

    error NoValue();

    constructor(ISpokePool spokePool_) {
        spokePool = spokePool_;
    }

    function bridge(address token, uint256 amount, address recipient, bytes calldata data) external payable {
        if (msg.value != 0) revert NoValue();
        (address outToken, uint256 outAmount, uint256 chainId, address relayer, uint32 quoteTs, uint32 fillBy,
         uint32 exclusiveUntil) = abi.decode(data, (address, uint256, uint256, address, uint32, uint32, uint32));
        IERC20(token).safeTransferFrom(msg.sender, address(this), amount);
        IERC20(token).forceApprove(address(spokePool), amount);
        spokePool.depositV3(msg.sender, recipient, token, outToken, amount, outAmount, chainId, relayer, quoteTs, fillBy,
                            exclusiveUntil, "");
        IERC20(token).forceApprove(address(spokePool), 0);
        emit Sent(msg.sender, token, amount, chainId, recipient);
    }
}
