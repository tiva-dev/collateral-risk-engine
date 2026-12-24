// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {ISwapAdapter} from "../Interfaces.sol";
import {IBridgeAdapter} from "../v2/LombardVault.sol";

interface ICardVault {
    function cardPull(address token, uint256 amount) external;
}

/// @title A card program's settlement contract (Tiva cards; test networks only)
/// @notice The card program a vault owner turns on (``LombardVault.setCard``). When the card issuer
/// approves a payment, Tiva's operator charges the vault at once: the vault's ``cardPull`` sends the
/// tokens here (within the owner's allowance, never a pledged token), any token that isn't USDC is
/// sold for USDC through an allow-listed adapter at no less than the operator's minimum, and the USDC
/// waits here for the network's settlement. ``settle`` pays Tiva's settlement wallet on this network;
/// ``settleElsewhere`` sends it to Tiva's settlement wallet on another network through an allow-listed
/// bridge adapter. Reversals go back to the vault they came from. Each authorisation is charged once.
/// The operator can move nothing from a vault beyond what its owner allowed the card. Not audited.
contract CardSettlement is Ownable2Step {
    using SafeERC20 for IERC20;

    IERC20 public immutable usdc;
    address public settlementWallet;                   // on this network
    address public remoteSettlementWallet;             // on the settlement network, if it is another
    mapping(address => bool) public operator;
    mapping(address => bool) public swapAdapter;
    mapping(address => bool) public bridgeAdapter;
    mapping(bytes32 => uint256) public charged;        // authorisation id => USDC charged and not refunded
    mapping(bytes32 => address) public chargedVault;   // authorisation id => the vault (0: never charged)

    event OperatorSet(address operator, bool allowed);
    event AdapterSet(address adapter, bool swap, bool allowed);
    event SettlementWalletsSet(address local, address remote);
    event Charged(bytes32 indexed authId, address indexed vault, address token, uint256 amount, uint256 usdc);
    event Refunded(bytes32 indexed authId, address indexed vault, uint256 usdc);
    event Settled(address to, uint256 usdc);
    event SettledElsewhere(address adapter, address to, uint256 usdc);

    error NotOperator();
    error NotAllowed();
    error AlreadyCharged();
    error TooLittle();

    constructor(address owner_, IERC20 usdc_, address settlementWallet_) Ownable(owner_) {
        usdc = usdc_;
        settlementWallet = settlementWallet_;
        emit SettlementWalletsSet(settlementWallet_, address(0));
    }

    modifier onlyOperator() {
        if (!operator[msg.sender]) revert NotOperator();
        _;
    }

    function setOperator(address who, bool allowed) external onlyOwner {
        operator[who] = allowed;
        emit OperatorSet(who, allowed);
    }

    function setSwapAdapter(address a, bool allowed) external onlyOwner {
        swapAdapter[a] = allowed;
        emit AdapterSet(a, true, allowed);
    }

    function setBridgeAdapter(address a, bool allowed) external onlyOwner {
        bridgeAdapter[a] = allowed;
        emit AdapterSet(a, false, allowed);
    }

    function setSettlementWallets(address local, address remote) external onlyOwner {
        if (local == address(0)) revert NotAllowed();
        settlementWallet = local;
        remoteSettlementWallet = remote;
        emit SettlementWalletsSet(local, remote);
    }

    /// An approved card payment: take ``amount`` of ``token`` from the vault and turn it into at least
    /// ``minUsdc`` USDC (USDC itself is taken as it is).
    function charge(bytes32 authId, address vault, address token, uint256 amount, ISwapAdapter adapter,
                    bytes calldata swapData, uint256 minUsdc) external onlyOperator returns (uint256 out) {
        if (chargedVault[authId] != address(0) || vault == address(0)) revert AlreadyCharged();
        chargedVault[authId] = vault;                  // before any outside call: one charge per authorisation
        // What actually arrived from the vault counts, not what was asked for: a contract that only
        // claims to be a vault can't book a charge (and a refund) for tokens it never sent.
        uint256 got = IERC20(token).balanceOf(address(this));
        ICardVault(vault).cardPull(token, amount);
        got = IERC20(token).balanceOf(address(this)) - got;
        if (got != amount) revert TooLittle();
        if (token == address(usdc)) {
            out = amount;
        } else {
            if (!swapAdapter[address(adapter)]) revert NotAllowed();
            uint256 before = usdc.balanceOf(address(this));
            IERC20(token).safeTransfer(address(adapter), amount);
            adapter.sell(token, address(usdc), amount, minUsdc, address(this), swapData);
            out = usdc.balanceOf(address(this)) - before;
        }
        if (out < minUsdc || out == 0) revert TooLittle();
        charged[authId] = out;
        emit Charged(authId, vault, token, amount, out);
    }

    /// A reversal or refund: USDC back to the vault the payment came from, up to what it was charged.
    function refund(bytes32 authId, uint256 amount) external onlyOperator {
        address vault = chargedVault[authId];
        if (vault == address(0) || amount > charged[authId]) revert NotAllowed();
        charged[authId] -= amount;
        usdc.safeTransfer(vault, amount);
        emit Refunded(authId, vault, amount);
    }

    function settle(uint256 amount) external onlyOperator {
        usdc.safeTransfer(settlementWallet, amount);
        emit Settled(settlementWallet, amount);
    }

    /// To Tiva's settlement wallet on the settlement network (CCTP for USDC).
    function settleElsewhere(IBridgeAdapter adapter, uint256 amount, bytes calldata data) external payable onlyOperator {
        address to = remoteSettlementWallet;
        if (!bridgeAdapter[address(adapter)] || to == address(0)) revert NotAllowed();
        usdc.forceApprove(address(adapter), amount);
        adapter.bridge{value: msg.value}(address(usdc), amount, to, data);
        usdc.forceApprove(address(adapter), 0);
        emit SettledElsewhere(address(adapter), to, amount);
    }
}
