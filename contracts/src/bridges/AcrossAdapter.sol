// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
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
/// on arrival. Holds nothing between calls. Only on the routes its owner lists: for each token and
/// network, the one token that may arrive there and the least of it per unit sent.
contract AcrossAdapter is IBridgeAdapter, Ownable2Step {
    /// ``minRate``: units that must arrive for each unit sent, times 1e18 (0.99e18 is 1% at equal decimals,
    /// 0.99e30 from a token with 6 decimals to one with 18).
    struct Route {
        address outputToken;
        uint256 minRate;
    }

    using SafeERC20 for IERC20;

    ISpokePool public immutable spokePool;
    uint256 public constant MAX_WAIT = 1 days;           // then Across refunds the vault
    mapping(address => mapping(uint256 => Route)) public route;

    event RouteSet(address token, uint256 chainId, address outputToken, uint256 minRate);

    event Sent(address indexed from, address token, uint256 amount, uint256 destinationChainId, address recipient);

    error NoValue();
    error NotADestination();
    error TooCostly();
    error TooLong();

    constructor(address owner_, ISpokePool spokePool_) Ownable(owner_) {
        spokePool = spokePool_;
    }

    /// ``outputToken`` zero closes the route.
    function setRoute(address token, uint256 chainId, address outputToken, uint256 minRate) external onlyOwner {
        if (outputToken != address(0) && minRate == 0) revert TooCostly();
        route[token][chainId] = Route(outputToken, minRate);
        emit RouteSet(token, chainId, outputToken, minRate);
    }

    function bridge(address token, uint256 amount, address recipient, bytes calldata data) external payable {
        if (msg.value != 0) revert NoValue();
        (address outToken, uint256 outAmount, uint256 chainId, address relayer, uint32 quoteTs, uint32 fillBy,
         uint32 exclusiveUntil) = abi.decode(data, (address, uint256, uint256, address, uint32, uint32, uint32));
        Route memory r = route[token][chainId];
        if (r.outputToken == address(0) || r.outputToken != outToken) revert NotADestination();
        if (outAmount < amount * r.minRate / 1e18) revert TooCostly();
        if (fillBy > block.timestamp + MAX_WAIT) revert TooLong();
        IERC20(token).safeTransferFrom(msg.sender, address(this), amount);
        IERC20(token).forceApprove(address(spokePool), amount);
        spokePool.depositV3(msg.sender, recipient, token, outToken, amount, outAmount, chainId, relayer, quoteTs, fillBy,
                            exclusiveUntil, "");
        IERC20(token).forceApprove(address(spokePool), 0);
        emit Sent(msg.sender, token, amount, chainId, recipient);
    }
}
