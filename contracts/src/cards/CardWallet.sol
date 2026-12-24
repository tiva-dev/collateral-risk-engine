// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {SignatureChecker} from "@openzeppelin/contracts/utils/cryptography/SignatureChecker.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {Math} from "@openzeppelin/contracts/utils/math/Math.sol";
import {Initializable} from "@openzeppelin/contracts/proxy/utils/Initializable.sol";
import {IPriceOracle} from "../Interfaces.sol";

interface ICardProgram {
    function usdc() external view returns (address);
    function oneUsdc() external view returns (uint256);
    function wrappedNative() external view returns (address);
    function float() external view returns (address);
    function operator(address) external view returns (bool);
    function adapter(address) external view returns (bool);
    function asset(address) external view returns (IPriceOracle oracle, uint32 maxAge, uint16 maxSlippageBps);
    function sell(address via, address token, uint256 amountIn, uint256 minOut, bytes calldata data) external;
}

interface IWrappedCoin {
    function deposit() external payable;
}

/// @title A customer's card wallet: any asset, on any EVM network, at one address
/// @notice Not a Lombard vault: no loans, no collateral. The customer signs the card's terms once (where
/// payments go and the most per day); the signature holds on every network, because the wallet's address
/// is the same on all of them. Then, in one transaction at authorisation:
///   - on the card network, ``pay`` sends USDC to the customer's ``payTo`` (Tiva's settlement wallet, or
///     the cardholder's own USDC wallet in a Visa programme), selling other assets for the shortfall;
///   - on any other network, ``collect`` does the same into Tiva's float there, repaying a payment the
///     float already made on the card network (CardFloat.advance).
/// USDC is always used before anything is sold, no more is sold than the payment needs, and never below
/// the oracle price less the asset's limit. The customer takes anything out after WITHDRAW_DELAY, or at
/// once when an operator countersigns; Tiva cannot stop a withdrawal. Not audited.
contract CardWallet is Initializable, ReentrancyGuard {
    using SafeERC20 for IERC20;

    uint256 public constant WITHDRAW_DELAY = 10 minutes;
    uint256 public constant WITHDRAW_WINDOW = 1 days;
    uint256 internal constant BPS = 10_000;

    bytes32 public constant TERMS_TYPEHASH =
        keccak256("CardTerms(address payTo,uint128 dailyLimit,uint64 nonce,uint64 deadline)");
    bytes32 public constant RELEASE_TYPEHASH =
        keccak256("Release(uint256 chainId,address token,uint256 amount,address to,uint64 nonce,uint64 deadline)");
    bytes32 internal constant DOMAIN_TYPEHASH = keccak256("EIP712Domain(string name,string version,address verifyingContract)");

    /// One sale: ``amountIn`` of ``token`` through ``adapter`` for at least ``minOut`` USDC.
    struct Sale {
        address token;
        uint256 amountIn;
        uint256 minOut;
        address adapter;
        bytes data;
    }

    struct Withdrawal {
        address token;             // zero: the native coin
        address to;
        uint256 amount;
        uint64 readyAt;            // zero: none (done or cancelled)
    }

    ICardProgram public program;
    address public customer;
    address public pendingCustomer;

    address public payTo;
    uint128 public dailyLimit;     // dollars, 6 decimals, whatever USDC's decimals on this network
    uint128 public spentToday;
    uint64 public day;
    uint64 public termsNonce;
    uint64 public stopsAt;         // the customer stopped the card: no spending from then on

    mapping(bytes32 => bool) public paid;              // authorisation id => done on this network
    mapping(uint64 => bool) public releaseUsed;
    Withdrawal[] public withdrawals;

    event TermsSet(address payTo, uint128 dailyLimit, uint64 nonce);
    event StopRequested(uint64 stopsAt);
    event Sold(bytes32 indexed authId, address indexed token, uint256 amountIn, uint256 usdcOut);
    event Paid(bytes32 indexed authId, address indexed to, uint256 usdc, bool toFloat);
    event WithdrawalRequested(uint256 indexed id, address token, uint256 amount, address to, uint64 readyAt);
    event WithdrawalCancelled(uint256 indexed id);
    event Withdrawn(address indexed token, uint256 amount, address indexed to);
    event CustomerTransferStarted(address indexed to);
    event CustomerTransferred(address indexed from, address indexed to);

    error NotCustomer();
    error NotOperator();
    error BadSignature();
    error BadTerms();
    error Expired();
    error CardOff();
    error AlreadyPaid();
    error OverLimit();
    error NotListed();
    error BadPrice();
    error TooLittle();
    error SoldTooMuch();
    error NotReady();
    error SendFailed();

    constructor() {
        _disableInitializers();
    }

    function initialize(address customer_) external initializer {
        program = ICardProgram(msg.sender);
        customer = customer_;
    }

    modifier onlyCustomer() {
        if (msg.sender != customer) revert NotCustomer();
        _;
    }

    modifier onlyOperator() {
        if (!program.operator(msg.sender)) revert NotOperator();
        _;
    }

    receive() external payable {}

    // ------------------------------------------------------------------ the card's terms

    /// The customer's signature and an operator's call: neither changes the terms alone. No chain id in
    /// the signed domain on purpose: one signature turns the card on for every network.
    function setTerms(address payTo_, uint128 dailyLimit_, uint64 nonce, uint64 deadline, bytes calldata sig)
        external onlyOperator
    {
        if (block.timestamp > deadline) revert Expired();
        if (payTo_ == address(0) || payTo_ == address(this) || dailyLimit_ == 0 || nonce <= termsNonce) revert BadTerms();
        bytes32 h = _digest(keccak256(abi.encode(TERMS_TYPEHASH, payTo_, dailyLimit_, nonce, deadline)));
        if (!SignatureChecker.isValidSignatureNow(customer, h, sig)) revert BadSignature();
        (payTo, dailyLimit, termsNonce, stopsAt) = (payTo_, dailyLimit_, nonce, 0);
        emit TermsSet(payTo_, dailyLimit_, nonce);
    }

    /// The customer stops the card without Tiva, after the same delay as a withdrawal. New signed terms
    /// turn it on again.
    function stopCard() external onlyCustomer {
        if (stopsAt == 0) stopsAt = uint64(block.timestamp + WITHDRAW_DELAY);
        emit StopRequested(stopsAt);
    }

    // ------------------------------------------------------------------ payments

    /// On the card network: ``usdcOut`` to the customer's ``payTo``.
    function pay(bytes32 authId, uint256 usdcOut, Sale[] calldata sales) external onlyOperator nonReentrant {
        _spend(authId, usdcOut, sales, payTo, false);
    }

    /// On another network: ``usdcOut`` to Tiva's float here, for a payment the float already made.
    function collect(bytes32 authId, uint256 usdcOut, Sale[] calldata sales) external onlyOperator nonReentrant {
        _spend(authId, usdcOut, sales, program.float(), true);
    }

    function _spend(bytes32 authId, uint256 usdcOut, Sale[] calldata sales, address to, bool toFloat) internal {
        if (payTo == address(0) || to == address(0) || (stopsAt != 0 && block.timestamp >= stopsAt)) revert CardOff();
        if (paid[authId]) revert AlreadyPaid();
        paid[authId] = true;
        uint64 today = uint64(block.timestamp / 1 days);
        if (today != day) (day, spentToday) = (today, 0);
        uint256 one = program.oneUsdc();
        uint256 dollars = Math.mulDiv(usdcOut, 1e6, one, Math.Rounding.Ceil);
        if (dollars == 0 || spentToday + dollars > dailyLimit) revert OverLimit();
        spentToday += uint128(dollars);

        IERC20 usdc = IERC20(program.usdc());
        if (sales.length != 0) {
            if (usdc.balanceOf(address(this)) >= usdcOut) revert SoldTooMuch();      // USDC first
            for (uint256 i; i < sales.length; ++i) _sell(authId, sales[i], usdc);
        }
        usdc.safeTransfer(to, usdcOut);
        // what the sales brought beyond the payment stays here as USDC: a price's movement, not a sale
        // of the customer's assets nobody asked for
        if (sales.length != 0 && usdc.balanceOf(address(this)) > usdcOut / 10 + one) revert SoldTooMuch();
        emit Paid(authId, to, usdcOut, toFloat);
    }

    function _sell(bytes32 authId, Sale calldata s, IERC20 usdc) internal {
        if (!program.adapter(s.adapter)) revert NotListed();
        (IPriceOracle oracle, uint32 maxAge, uint16 maxSlippageBps) = program.asset(s.token);
        if (address(oracle) == address(0)) revert NotListed();
        (uint256 price, uint256 at) = oracle.latest();
        if (price == 0 || block.timestamp > at + maxAge) revert BadPrice();
        uint256 floor = s.amountIn * price / 1e36 * (BPS - maxSlippageBps) / BPS;
        if (s.minOut > floor) floor = s.minOut;
        if (floor == 0) revert TooLittle();
        if (s.token == program.wrappedNative() && address(this).balance > 0) {
            IWrappedCoin(s.token).deposit{value: address(this).balance}();
        }
        uint256 before = usdc.balanceOf(address(this));
        IERC20(s.token).safeTransfer(s.adapter, s.amountIn);
        program.sell(s.adapter, s.token, s.amountIn, floor, s.data);
        uint256 got = usdc.balanceOf(address(this)) - before;
        if (got < floor) revert TooLittle();
        emit Sold(authId, s.token, s.amountIn, got);
    }

    // ------------------------------------------------------------------ the customer's money out

    /// Without Tiva: ask now, take it after WITHDRAW_DELAY and within WITHDRAW_WINDOW of that. The delay
    /// lets a payment already approved land first; the authorisation service counts a requested amount
    /// as gone, so a request never leaves a later payment short.
    function requestWithdrawal(address token, uint256 amount, address to) external onlyCustomer returns (uint256 id) {
        if (to == address(0) || amount == 0) revert BadTerms();
        uint64 ready = uint64(block.timestamp + WITHDRAW_DELAY);
        id = withdrawals.length;
        withdrawals.push(Withdrawal(token, to, amount, ready));
        emit WithdrawalRequested(id, token, amount, to, ready);
    }

    function cancelWithdrawal(uint256 id) external onlyCustomer {
        withdrawals[id].readyAt = 0;
        emit WithdrawalCancelled(id);
    }

    function withdraw(uint256 id) external onlyCustomer nonReentrant {
        Withdrawal memory w = withdrawals[id];
        if (w.readyAt == 0 || block.timestamp < w.readyAt || block.timestamp > w.readyAt + WITHDRAW_WINDOW) revert NotReady();
        withdrawals[id].readyAt = 0;
        _send(w.token, w.amount, w.to);
    }

    /// At once, with an operator's signature that no payment is waiting on this money.
    function withdrawNow(address token, uint256 amount, address to, uint64 nonce, uint64 deadline, bytes calldata sig)
        external onlyCustomer nonReentrant
    {
        if (block.timestamp > deadline) revert Expired();
        if (releaseUsed[nonce]) revert BadSignature();
        releaseUsed[nonce] = true;
        bytes32 h = _digest(keccak256(abi.encode(RELEASE_TYPEHASH, block.chainid, token, amount, to, nonce, deadline)));
        if (!program.operator(ECDSA.recover(h, sig))) revert BadSignature();
        _send(token, amount, to);
    }

    function withdrawalCount() external view returns (uint256) {
        return withdrawals.length;
    }

    function transferCustomer(address to) external onlyCustomer {
        pendingCustomer = to;
        emit CustomerTransferStarted(to);
    }

    function acceptCustomer() external {
        if (msg.sender != pendingCustomer) revert NotCustomer();
        emit CustomerTransferred(customer, msg.sender);
        (customer, pendingCustomer) = (msg.sender, address(0));
    }

    // ------------------------------------------------------------------ internals

    function domainSeparator() public view returns (bytes32) {
        return keccak256(abi.encode(DOMAIN_TYPEHASH, keccak256("Tiva Card Wallet"), keccak256("1"), address(this)));
    }

    function _digest(bytes32 structHash) internal view returns (bytes32) {
        return keccak256(abi.encodePacked("\x19\x01", domainSeparator(), structHash));
    }

    function _send(address token, uint256 amount, address to) internal {
        if (token == address(0)) {
            (bool ok,) = to.call{value: amount}("");
            if (!ok) revert SendFailed();
        } else {
            IERC20(token).safeTransfer(to, amount);
        }
        emit Withdrawn(token, amount, to);
    }
}
