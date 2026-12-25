// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {SignatureChecker} from "@openzeppelin/contracts/utils/cryptography/SignatureChecker.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {IWalletHub, ISaleAdapter, Sale} from "./Interfaces.sol";

/// @title Payments straight from a wallet the user already has
/// @notice The user keeps their money where it is. They approve this contract for the tokens they want to
/// spend and sign ``Connect`` once with the most per day; Tiva's operator then takes a payment at the
/// moment of the tap. Nobody can lock money in someone's own wallet, so if it isn't there any more the
/// debit fails and Tiva declines the payment. An approval alone, without the signature, is never enough.
///   - money goes only to a destination the hub lists;
///   - other tokens are sold under the same floor as in a Tiva wallet, never much more than the payment, and
///     what is over goes back. What a sale loses to its price counts against the daily limit too, so the
///     limit is the most the user's wealth can fall in a day (by UTC date);
///   - ``disconnect``, by the user, works at once. Not audited.
contract ConnectedWallets is EIP712, ReentrancyGuard {
    using SafeERC20 for IERC20;

    bytes32 public constant CONNECT_TYPEHASH =
        keccak256("Connect(address user,uint256 dailyLimit,uint256 nonce,uint256 deadline)");

    struct Connection {
        uint128 dailyLimit;        // USDC units; zero: not connected
        uint128 spentToday;
        uint64 day;
        uint64 nonce;              // the next signature must be above it
    }

    IWalletHub public immutable hub;
    mapping(address => Connection) public connection;
    mapping(address => mapping(bytes32 => bool)) public debited;

    event Connected(address indexed user, uint256 dailyLimit, uint256 nonce);
    event Disconnected(address indexed user);
    event Debited(bytes32 indexed id, address indexed user, address indexed to, uint256 usdc);
    event Sold(bytes32 indexed id, address indexed token, uint256 amountIn, uint256 usdcOut);

    error NotOperator();
    error BadDestination();
    error BadSignature();
    error BadValue();
    error Expired();
    error AlreadyDone();
    error OverLimit();
    error SoldTooLittle();
    error SoldTooMuch();
    error Short();

    constructor(IWalletHub hub_) EIP712("Tiva Connected Wallets", "1") {
        hub = hub_;
    }

    function connect(address user, uint128 dailyLimit, uint64 nonce, uint256 deadline, bytes calldata sig) external {
        if (block.timestamp > deadline) revert Expired();
        Connection storage c = connection[user];
        if (dailyLimit == 0 || nonce <= c.nonce) revert BadValue();
        bytes32 h = _hashTypedDataV4(keccak256(abi.encode(CONNECT_TYPEHASH, user, dailyLimit, nonce, deadline)));
        if (!SignatureChecker.isValidSignatureNow(user, h, sig)) revert BadSignature();
        (c.dailyLimit, c.nonce) = (dailyLimit, nonce);
        emit Connected(user, dailyLimit, nonce);
    }

    /// Also voids any connection the user signed that nobody has submitted yet, up to ``throughNonce``.
    function disconnect(uint64 throughNonce) external {
        Connection storage c = connection[msg.sender];
        c.dailyLimit = 0;
        if (throughNonce > c.nonce) c.nonce = throughNonce;
        emit Disconnected(msg.sender);
    }

    /// ``fromUsdc`` of the user's USDC, and ``sales`` of their other tokens, for ``amount`` to ``to``.
    function debit(bytes32 id, address user, address to, uint256 amount, uint256 fromUsdc, Sale[] calldata sales)
        external nonReentrant
    {
        if (!hub.operator(msg.sender)) revert NotOperator();
        if (!hub.destination(to)) revert BadDestination();
        if (amount == 0 || fromUsdc > amount) revert BadValue();
        if (debited[user][id]) revert AlreadyDone();
        debited[user][id] = true;

        IERC20 usdc = IERC20(hub.usdc());
        uint256 start = usdc.balanceOf(address(this));
        if (fromUsdc != 0) usdc.safeTransferFrom(user, address(this), fromUsdc);
        uint256 got;
        uint256 worth;
        if (fromUsdc < amount) {
            for (uint256 i; i < sales.length; ++i) {
                (uint256 g, uint256 w) = _sell(id, user, sales[i], usdc);
                (got, worth) = (got + g, worth + w);
            }
        }
        if (worth != 0) hub.countLoss(worth, got);           // the hub must list this contract as a seller
        uint256 have = usdc.balanceOf(address(this)) - start;
        if (have < amount) revert Short();
        uint256 short = amount - fromUsdc;
        if (got > short + short / 10 + hub.oneUsdc()) revert SoldTooMuch();
        _count(user, amount + (worth > got ? worth - got : 0));
        usdc.safeTransfer(to, amount);
        if (have > amount) usdc.safeTransfer(user, have - amount);
        emit Debited(id, user, to, amount);
    }

    function _count(address user, uint256 amount) internal {
        Connection storage c = connection[user];
        uint64 today = uint64(block.timestamp / 1 days);
        if (c.day != today) (c.day, c.spentToday) = (today, 0);
        if (amount + c.spentToday > c.dailyLimit) revert OverLimit();
        c.spentToday += uint128(amount);
    }

    function _sell(bytes32 id, address user, Sale calldata s, IERC20 usdc) internal returns (uint256 out, uint256 worth) {
        uint256 floor;
        (floor, worth) = hub.floorFor(s);
        IERC20 token = IERC20(s.token);
        uint256 held = token.balanceOf(address(this));
        token.safeTransferFrom(user, address(this), s.amountIn);
        uint256 got = token.balanceOf(address(this)) - held;
        token.forceApprove(s.adapter, got);
        uint256 paid = ISaleAdapter(s.adapter).sell(s.token, got, address(usdc), s.data);
        token.forceApprove(s.adapter, 0);
        uint256 before = usdc.balanceOf(address(this));
        usdc.safeTransferFrom(s.adapter, address(this), paid);
        out = usdc.balanceOf(address(this)) - before;
        if (out < floor) revert SoldTooLittle();
        uint256 unsold = token.balanceOf(address(this)) - held;
        if (unsold != 0) token.safeTransfer(user, unsold);
        emit Sold(id, s.token, s.amountIn, out);
    }
}
