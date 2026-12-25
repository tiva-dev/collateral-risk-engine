// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable2Step, Ownable} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {SignatureChecker} from "@openzeppelin/contracts/utils/cryptography/SignatureChecker.sol";
import {ISwapAdapter} from "../Interfaces.sol";

/// @title QuoteAdapter
/// @notice Sells collateral to a market maker at a firm price the market maker signed (RFQ), for
///         assets without deep on-chain pools. The maker gets the collateral and pays the loan
///         token from its own address in the same transaction (it approves this adapter once).
/// @dev `data` = abi.encode(Quote, signature). The maker must be allow-listed; each quote is used
///      once (nonce) and expires. The calling market still enforces its own price floor.
contract QuoteAdapter is ISwapAdapter, Ownable2Step, EIP712 {
    using SafeERC20 for IERC20;

    struct Quote {
        address maker;
        address collateralToken;
        address loanToken;
        uint256 amountIn;           // collateral the maker takes
        uint256 amountOut;          // loan tokens the maker pays
        uint256 expiry;
        uint256 nonce;
    }

    bytes32 public constant QUOTE_TYPEHASH = keccak256(
        "Quote(address maker,address collateralToken,address loanToken,uint256 amountIn,uint256 amountOut,uint256 expiry,uint256 nonce)");

    mapping(address => bool) public callers;
    mapping(address => bool) public makers;
    mapping(address => mapping(uint256 => bool)) public used;

    event CallerSet(address caller, bool allowed);
    event MakerSet(address maker, bool allowed);
    event Filled(address indexed maker, address indexed collateralToken, address indexed loanToken, uint256 amountIn,
                 uint256 amountOut, uint256 nonce, address to);

    error NotCaller();
    error NotMaker();
    error BadQuote();
    error Expired();
    error Used();
    error BadSignature();

    constructor(address owner_) Ownable(owner_) EIP712("LombardQuote", "1") {}

    function setCaller(address caller, bool allowed) external onlyOwner {
        callers[caller] = allowed;
        emit CallerSet(caller, allowed);
    }

    function setMaker(address maker, bool allowed) external onlyOwner {
        makers[maker] = allowed;
        emit MakerSet(maker, allowed);
    }

    function quoteDigest(Quote memory q) public view returns (bytes32) {
        return _hashTypedDataV4(keccak256(abi.encode(QUOTE_TYPEHASH, q.maker, q.collateralToken, q.loanToken,
                                                     q.amountIn, q.amountOut, q.expiry, q.nonce)));
    }

    function sell(address collateralToken, address loanToken, uint256 amountIn, uint256 minOut, address to,
                  bytes calldata data) external returns (uint256) {
        if (!callers[msg.sender]) revert NotCaller();
        (Quote memory q, bytes memory sig) = abi.decode(data, (Quote, bytes));
        if (!makers[q.maker]) revert NotMaker();
        if (q.collateralToken != collateralToken || q.loanToken != loanToken || q.amountIn != amountIn
            || q.amountOut < minOut) revert BadQuote();
        if (block.timestamp > q.expiry) revert Expired();
        if (used[q.maker][q.nonce]) revert Used();
        if (!SignatureChecker.isValidSignatureNow(q.maker, quoteDigest(q), sig)) revert BadSignature();
        used[q.maker][q.nonce] = true;
        // what arrived: some tokens deliver a unit less than was sent
        uint256 got = IERC20(collateralToken).balanceOf(address(this));
        if (got > amountIn) got = amountIn;
        if (got + amountIn / 1000 + 1 < amountIn) revert BadQuote();
        IERC20(collateralToken).safeTransfer(q.maker, got);
        IERC20(loanToken).safeTransferFrom(q.maker, to, q.amountOut);
        emit Filled(q.maker, collateralToken, loanToken, got, q.amountOut, q.nonce, to);
        return q.amountOut;
    }

    /// A maker withdraws a quote it no longer stands behind.
    function cancel(uint256 nonce) external {
        used[msg.sender][nonce] = true;
    }
}
