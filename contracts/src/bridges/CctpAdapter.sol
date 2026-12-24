// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {IBridgeAdapter} from "../v2/LombardVault.sol";

/// Circle's CCTP V2 TokenMessenger.
interface ITokenMessengerV2 {
    function depositForBurn(uint256 amount, uint32 destinationDomain, bytes32 mintRecipient, address burnToken,
                            bytes32 destinationCaller, uint256 maxFee, uint32 minFinalityThreshold) external;
}

/// @title USDC to another network through Circle's CCTP V2 (burn here, native USDC minted there)
/// @notice ``data`` = abi.encode(uint32 destinationDomain, uint256 maxFee, uint32 minFinalityThreshold):
/// maxFee 0 and threshold 2000 is a standard transfer (no Circle fee, waits for finality); 1000 with
/// Circle's quoted fee is a fast one. The USDC is minted to ``recipient`` on the destination; anyone
/// may submit Circle's attested message there (destinationCaller 0). Holds nothing between calls.
/// Only to the domains its owner lists (EVM networks where the vault's address is the vault), and never
/// for more than MAX_FEE_BPS, so a wrong or tampered route can't lose the amount.
contract CctpAdapter is IBridgeAdapter, Ownable2Step {
    using SafeERC20 for IERC20;

    ITokenMessengerV2 public immutable messenger;
    address public immutable usdc;
    uint256 public constant MAX_FEE_BPS = 50;
    mapping(uint32 => bool) public destination;

    event DestinationSet(uint32 domain, bool allowed);

    event Sent(address indexed from, uint32 destinationDomain, address recipient, uint256 amount, uint256 maxFee);

    error NotUsdc();
    error NoValue();
    error NotADestination();
    error TooCostly();

    constructor(address owner_, ITokenMessengerV2 messenger_, address usdc_) Ownable(owner_) {
        messenger = messenger_;
        usdc = usdc_;
    }

    function setDestination(uint32 domain, bool allowed) external onlyOwner {
        destination[domain] = allowed;
        emit DestinationSet(domain, allowed);
    }

    function bridge(address token, uint256 amount, address recipient, bytes calldata data) external payable {
        if (token != usdc) revert NotUsdc();
        if (msg.value != 0) revert NoValue();
        (uint32 domain, uint256 maxFee, uint32 finality) = abi.decode(data, (uint32, uint256, uint32));
        if (!destination[domain]) revert NotADestination();
        if (maxFee > amount * MAX_FEE_BPS / 10_000) revert TooCostly();
        IERC20(usdc).safeTransferFrom(msg.sender, address(this), amount);
        IERC20(usdc).forceApprove(address(messenger), amount);
        messenger.depositForBurn(amount, domain, bytes32(uint256(uint160(recipient))), usdc, bytes32(0), maxFee, finality);
        emit Sent(msg.sender, domain, recipient, amount, maxFee);
    }
}
