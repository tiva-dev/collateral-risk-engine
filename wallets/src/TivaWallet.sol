// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {EIP712Clone} from "./EIP712Clone.sol";
import {SignatureChecker} from "@openzeppelin/contracts/utils/cryptography/SignatureChecker.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {IWalletHub, ISaleAdapter, IWrappedCoin, Sale} from "./Interfaces.sol";

/// @title A Tiva wallet: a user's, a partner's treasury, a child of either, or Tiva's Master wallet
/// @notice Holds any ERC-20 and the native coin. Money leaves in two ways only, and Tiva submits both:
///   - ``debit``: Tiva's operator, at any time and for any amount, in USDC and only to a destination the
///     hub lists. If the wallet's USDC is short, other assets are sold for the shortfall in the same
///     transaction, never under the hub's floor. The change stays here as USDC.
///   - ``transferOut``: the owner's signature and Tiva's submission. Tiva submits only when no debit is
///     pending, so money can't leave from under a payment already approved. The owner can void a signature.
/// A child also sends to its parent. The owner of a wallet never changes: a partner uses a multisig, a
/// user a smart account, and changes keys there. Not a Lombard vault: no loans, no collateral. Not audited.
contract TivaWallet is ReentrancyGuard, EIP712Clone {
    using SafeERC20 for IERC20;

    bytes32 public constant TRANSFER_TYPEHASH =
        keccak256("Transfer(address token,uint256 amount,address to,uint256 nonce,uint256 deadline)");

    IWalletHub public hub;
    address public parent;         // zero for a user's wallet, a treasury and the Master
    bool public autoSweep;
    address public owner;

    mapping(bytes32 => bool) public debited;           // Tiva's debit id => done
    mapping(uint256 => bool) public usedNonce;         // sent, or voided
    mapping(uint256 => bool) public voided;

    event Debited(bytes32 indexed id, address indexed to, uint256 usdc);
    event Sold(bytes32 indexed id, address indexed token, uint256 amountIn, uint256 usdcOut);
    event SentOut(address indexed token, address indexed to, uint256 amount);
    event SentToParent(address indexed token, uint256 amount);
    event Voided(uint256 nonce);

    error AlreadyInitialized();
    error NotOperator();
    error NotAllowed();
    error BadDestination();
    error BadValue();
    error BadSignature();
    error Expired();
    error AlreadyDone();
    error SoldTooLittle();
    error SoldTooMuch();
    error SendFailed();

    constructor() {
        hub = IWalletHub(address(1));                  // the implementation itself can't be used
    }

    /// By the hub, in the transaction that creates the wallet.
    function initialize(address owner_, address parent_, bool autoSweep_) external {
        if (address(hub) != address(0)) revert AlreadyInitialized();
        (hub, owner, parent, autoSweep) = (IWalletHub(msg.sender), owner_, parent_, autoSweep_);
    }

    receive() external payable {}

    modifier onlyOperator() {
        if (!hub.operator(msg.sender)) revert NotOperator();
        _;
    }

    // ------------------------------------------------------------------ Tiva's debits

    /// ``id``: Tiva's own id of the payment; a debit happens at most once per id.
    function debit(bytes32 id, address to, uint256 amount, Sale[] calldata sales) external onlyOperator nonReentrant {
        if (debited[id]) revert AlreadyDone();
        if (amount == 0) revert BadValue();
        if (to == address(this) || !hub.destination(to)) revert BadDestination();
        debited[id] = true;
        IERC20 usdc = IERC20(hub.usdc());
        // USDC first: if enough arrived since the payment was planned, nothing is sold
        if (sales.length != 0 && usdc.balanceOf(address(this)) < amount) {
            uint256 got;
            uint256 worth;
            for (uint256 i; i < sales.length; ++i) {
                (uint256 g, uint256 v) = _sell(id, sales[i], usdc);
                (got, worth) = (got + g, worth + v);
            }
            hub.countLoss(worth, got);
            // no sale larger than the payment, give or take a tenth and a dollar. (Measured on the sale alone: a
            // small gift arriving first can't make a payment fail.)
            if (got > amount + amount / 10 + hub.oneUsdc()) revert SoldTooMuch();
        }
        usdc.safeTransfer(to, amount);
        emit Debited(id, to, amount);
    }

    function _sell(bytes32 id, Sale calldata s, IERC20 usdc) internal returns (uint256 got, uint256 worth) {
        uint256 floor;
        (floor, worth) = hub.floorFor(s);
        IERC20 token = IERC20(s.token);
        uint256 tokens = token.balanceOf(address(this));
        if (tokens < s.amountIn && s.token == hub.wrappedNative()) {
            IWrappedCoin(s.token).deposit{value: s.amountIn - tokens}();
        }
        token.forceApprove(s.adapter, s.amountIn);
        uint256 out = ISaleAdapter(s.adapter).sell(s.token, s.amountIn, address(usdc), s.data);
        token.forceApprove(s.adapter, 0);
        uint256 before = usdc.balanceOf(address(this));
        usdc.safeTransferFrom(s.adapter, address(this), out);
        got = usdc.balanceOf(address(this)) - before;
        if (got < floor) revert SoldTooLittle();
        emit Sold(id, s.token, s.amountIn, got);
    }

    // ------------------------------------------------------------------ the owner's money out

    /// The owner signs, Tiva submits (and pays the gas).
    function transferOut(address token, uint256 amount, address to, uint256 nonce, uint256 deadline, bytes calldata sig)
        external onlyOperator nonReentrant
    {
        if (block.timestamp > deadline) revert Expired();
        if (usedNonce[nonce]) revert AlreadyDone();
        usedNonce[nonce] = true;
        bytes32 h = _hashTypedData(keccak256(abi.encode(TRANSFER_TYPEHASH, token, amount, to, nonce, deadline)));
        if (!SignatureChecker.isValidSignatureNow(owner, h, sig)) revert BadSignature();
        _send(token, amount, to);
    }

    /// The owner voids a transfer they signed and Tiva has not submitted. Moves nothing, so Tiva isn't needed.
    function voidTransfer(uint256 nonce) external {
        if (msg.sender != owner) revert NotAllowed();
        if (usedNonce[nonce]) revert AlreadyDone();
        (usedNonce[nonce], voided[nonce]) = (true, true);
        emit Voided(nonce);
    }

    // ------------------------------------------------------------------ a child to its parent

    /// Everything (the largest number) or part of a balance to the parent. Only the operator, also for a child that
    /// sweeps: anyone else could move the money from under a payment already approved.
    function toParent(address token, uint256 amount) external onlyOperator nonReentrant {
        if (parent == address(0)) revert NotAllowed();
        emit SentToParent(token, _move(token, amount, parent));
    }

    // ------------------------------------------------------------------ internals

    function _send(address token, uint256 amount, address to) internal {
        if (to == address(0) || to == address(this)) revert BadValue();
        emit SentOut(token, to, _move(token, amount, to));
    }

    function _move(address token, uint256 amount, address to) internal returns (uint256) {
        if (amount == type(uint256).max) {
            amount = token == address(0) ? address(this).balance : IERC20(token).balanceOf(address(this));
        }
        if (amount == 0) revert BadValue();
        if (token == address(0)) {
            (bool ok,) = to.call{value: amount}("");
            if (!ok) revert SendFailed();
        } else {
            IERC20(token).safeTransfer(to, amount);
        }
        return amount;
    }
}
