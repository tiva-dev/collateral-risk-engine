// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {EIP712Clone} from "./EIP712Clone.sol";
import {SignatureChecker} from "@openzeppelin/contracts/utils/cryptography/SignatureChecker.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {IWalletHub, ISaleAdapter, IWrappedCoin, Sale} from "./Interfaces.sol";

/// @title A Tiva wallet: a user's, a partner's treasury, a child of either, or Tiva's Master wallet
/// @notice Holds any ERC-20 and the native coin. Money leaves in three ways only:
///   - ``debit``: Tiva's operator, at any time and for any amount, in USDC and only to a destination the
///     hub lists. If the wallet's USDC is short, other assets are sold for the shortfall in the same
///     transaction, never under the hub's floor. The change stays here as USDC.
///   - ``transferOut``: the owner's signature and Tiva's submission. Tiva submits only when no debit is
///     pending, so money can't leave from under a payment already approved.
///   - ``requestExit`` and ``exit``: the owner without Tiva, after EXIT_DELAY. Any payment already approved
///     is debited long before then. This is what makes the money the owner's even if Tiva disappears.
/// A child also sends to its parent. The owner of a wallet never changes: a partner uses a multisig, a
/// user a smart account, and changes keys there. Not a Lombard vault: no loans, no collateral. Not audited.
contract TivaWallet is ReentrancyGuard, EIP712Clone {
    using SafeERC20 for IERC20;

    uint256 public constant EXIT_DELAY = 24 hours;
    uint256 public constant EXIT_WINDOW = 3 days;
    bytes32 public constant TRANSFER_TYPEHASH =
        keccak256("Transfer(address token,uint256 amount,address to,uint256 nonce,uint256 deadline)");

    struct Exit {
        address token;             // zero: the native coin
        address to;
        uint256 amount;            // the largest number: everything there at the time
        uint64 readyAt;            // zero: none (done or cancelled)
    }

    IWalletHub public hub;
    address public parent;         // zero for a user's wallet, a treasury and the Master
    bool public autoSweep;
    address public owner;

    mapping(bytes32 => bool) public debited;           // Tiva's debit id => done
    mapping(uint256 => bool) public usedNonce;
    Exit[] public exits;

    event Debited(bytes32 indexed id, address indexed to, uint256 usdc);
    event Sold(bytes32 indexed id, address indexed token, uint256 amountIn, uint256 usdcOut);
    event SentOut(address indexed token, address indexed to, uint256 amount);
    event SentToParent(address indexed token, uint256 amount);
    event ExitRequested(uint256 indexed exitId, address token, uint256 amount, address to, uint64 readyAt);
    event ExitCancelled(uint256 indexed exitId);

    error AlreadyInitialized();
    error NotOwner();
    error NotOperator();
    error NotAllowed();
    error BadDestination();
    error BadValue();
    error BadSignature();
    error Expired();
    error AlreadyDone();
    error NothingToSell();
    error SoldTooLittle();
    error SoldTooMuch();
    error NotReady();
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

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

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
        if (sales.length != 0) {
            uint256 had = usdc.balanceOf(address(this));
            if (had >= amount) revert NothingToSell();                        // USDC first
            for (uint256 i; i < sales.length; ++i) _sell(id, sales[i], usdc);
            // no more is sold than the payment needs, give or take a tenth of the shortfall and a dollar
            uint256 short = amount - had;
            if (usdc.balanceOf(address(this)) > amount + short / 10 + hub.oneUsdc()) revert SoldTooMuch();
        }
        usdc.safeTransfer(to, amount);
        emit Debited(id, to, amount);
    }

    function _sell(bytes32 id, Sale calldata s, IERC20 usdc) internal {
        uint256 floor = hub.floorFor(s);
        IERC20 token = IERC20(s.token);
        uint256 tokens = token.balanceOf(address(this));
        if (tokens < s.amountIn && s.token == hub.wrappedNative()) {
            IWrappedCoin(s.token).deposit{value: s.amountIn - tokens}();
        }
        uint256 before = usdc.balanceOf(address(this));
        token.forceApprove(s.adapter, s.amountIn);
        ISaleAdapter(s.adapter).sell(s.token, s.amountIn, address(usdc), s.data);
        token.forceApprove(s.adapter, 0);
        uint256 got = usdc.balanceOf(address(this)) - before;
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

    /// Without Tiva: ask, wait EXIT_DELAY, take it within EXIT_WINDOW.
    function requestExit(address token, uint256 amount, address to) external onlyOwner returns (uint256 exitId) {
        if (to == address(0) || to == address(this) || amount == 0) revert BadValue();
        exitId = exits.length;
        uint64 ready = uint64(block.timestamp + EXIT_DELAY);
        exits.push(Exit(token, to, amount, ready));
        emit ExitRequested(exitId, token, amount, to, ready);
    }

    function cancelExit(uint256 exitId) external onlyOwner {
        exits[exitId].readyAt = 0;
        emit ExitCancelled(exitId);
    }

    function exit(uint256 exitId) external onlyOwner nonReentrant {
        Exit memory e = exits[exitId];
        if (e.readyAt == 0 || block.timestamp < e.readyAt || block.timestamp > e.readyAt + EXIT_WINDOW) revert NotReady();
        exits[exitId].readyAt = 0;
        _send(e.token, e.amount, e.to);
    }

    function exitCount() external view returns (uint256) {
        return exits.length;
    }

    // ------------------------------------------------------------------ a child to its parent

    /// Everything (the largest number) or part of a balance to the parent: anyone for a child that sweeps,
    /// the operator or the owner for one that holds its balance.
    function toParent(address token, uint256 amount) external nonReentrant {
        if (parent == address(0)) revert NotAllowed();
        if (!autoSweep && msg.sender != owner && !hub.operator(msg.sender)) revert NotAllowed();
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
