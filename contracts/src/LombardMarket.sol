// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";

import {IPriceOracle, ISwapAdapter} from "./Interfaces.sol";

/// @title Lombard Markets: collateral vault, lender liquidity and offer book (test networks only)
/// @notice A non-custodial lending market. Borrowers lock collateral in this contract; lenders
/// publish offers on a market and either pre-fund them (automatic mode: a borrower who opts in
/// is paid at once) or approve each request (approval mode: the lender's wallet pays on
/// approval). Lombard's rights are limited by code:
///   - the risk signer (Lombard's risk engine) signs each loan's terms and each collateral
///     withdrawal; it cannot move anything by itself;
///   - the keeper (Lombard's liquidator) can liquidate only a loan the on-chain oracle shows past
///     its agreed liquidation level, only as much collateral as the debt needs, only through an
///     allow-listed adapter that must return at least the oracle value less the market's
///     slippage limit; proceeds go to the lender up to the debt and the rest to the borrower;
///   - the owner configures markets, keys and adapters; no function lets the owner, the keeper
///     or the risk signer withdraw collateral or lender liquidity.
/// Not audited. Not for real funds.
contract LombardMarket is EIP712, ReentrancyGuard, Ownable2Step {
    using SafeERC20 for IERC20;

    uint256 internal constant BPS = 10_000;
    uint256 internal constant ORACLE_SCALE = 1e36;
    uint256 internal constant YEAR = 365 days;
    uint256 public constant APPROVAL_WINDOW = 24 hours;

    struct Market {
        IERC20 collateral;
        IERC20 loanToken;
        IPriceOracle oracle;
        uint32 maxOracleAge;        // seconds
        uint16 maxSlippageBps;      // liquidation sale floor below the oracle value
        bool active;
    }

    struct Offer {
        address lender;
        uint64 marketId;
        uint16 maxLtvBps;           // the lender's own ceiling (Lombard's signed terms may be lower)
        uint16 rateBps;             // simple annual interest
        uint32 term;                // seconds
        bool automatic;             // pre-funded: pays at once
        bool open;
        uint256 available;          // automatic: pre-funded and not lent; approval: the most it will lend
    }

    struct Loan {
        uint64 offerId;
        address borrower;
        uint16 liquidationLtvBps;
        uint16 rateBps;
        uint64 start;
        uint64 maturity;
        uint64 accruedAt;
        uint256 collateral;
        uint256 debt;               // principal and interest up to accruedAt
        bool open;
    }

    struct Request {
        uint64 offerId;
        address borrower;
        address receiver;
        uint16 liquidationLtvBps;
        uint64 createdAt;
        uint256 collateral;
        uint256 amount;
        bool pending;
    }

    /// Lombard's risk engine's terms for a loan (EIP-712).
    struct LoanTerms {
        address borrower;
        uint64 offerId;
        uint256 collateral;
        uint256 amount;
        uint16 maxLtvBps;           // the most this loan may start at
        uint16 liquidationLtvBps;   // the level past which the keeper may liquidate
        uint64 nonce;
        uint64 deadline;
    }

    bytes32 public constant LOAN_TERMS_TYPEHASH = keccak256(
        "LoanTerms(address borrower,uint64 offerId,uint256 collateral,uint256 amount,uint16 maxLtvBps,"
        "uint16 liquidationLtvBps,uint64 nonce,uint64 deadline)");
    bytes32 public constant WITHDRAWAL_TYPEHASH =
        keccak256("Withdrawal(uint256 loanId,uint256 amount,uint16 maxLtvBps,uint64 nonce,uint64 deadline)");

    address public riskSigner;
    address public keeper;
    mapping(address => bool) public adapterAllowed;
    mapping(uint64 => bool) public usedNonce;

    Market[] internal _markets;
    Offer[] internal _offers;
    Loan[] internal _loans;
    Request[] internal _requests;

    event MarketListed(uint64 indexed marketId, address collateral, address loanToken, address oracle);
    event OfferPosted(uint64 indexed offerId, address indexed lender, uint64 indexed marketId, bool automatic);
    event OfferFunded(uint64 indexed offerId, uint256 amount);
    event OfferWithdrawn(uint64 indexed offerId, uint256 amount);
    event OfferClosed(uint64 indexed offerId);
    event LoanRequested(uint256 indexed requestId, uint64 indexed offerId, address indexed borrower, uint256 amount);
    event RequestCancelled(uint256 indexed requestId);
    event LoanOpened(uint256 indexed loanId, uint64 indexed offerId, address indexed borrower, uint256 amount,
                     address receiver);
    event CollateralAdded(uint256 indexed loanId, uint256 amount);
    event CollateralWithdrawn(uint256 indexed loanId, uint256 amount);
    event Repaid(uint256 indexed loanId, address payer, uint256 amount, uint256 debtLeft);
    event Liquidated(uint256 indexed loanId, uint256 collateralSold, uint256 proceeds, uint256 toLender,
                     uint256 toBorrower, uint256 debtLeft);
    event KeysSet(address riskSigner, address keeper);
    event AdapterSet(address adapter, bool allowed);

    error NotAllowed();
    error BadSignature();
    error Expired();
    error NonceUsed();
    error OverLtv();
    error NotLiquidatable();
    error StaleOracle();
    error TooMuch();
    error Closed();
    error Pending();

    constructor(address owner_, address riskSigner_, address keeper_)
        EIP712("LombardMarket", "1") Ownable(owner_)
    {
        _setKeys(riskSigner_, keeper_);
    }

    // ------------------------------------------------------------------ configuration (owner)

    function setKeys(address riskSigner_, address keeper_) external onlyOwner {
        _setKeys(riskSigner_, keeper_);
    }

    function _setKeys(address riskSigner_, address keeper_) internal {
        if (riskSigner_ == address(0) || keeper_ == address(0)) revert NotAllowed();
        riskSigner = riskSigner_;
        keeper = keeper_;
        emit KeysSet(riskSigner_, keeper_);
    }

    function setAdapter(address adapter, bool allowed) external onlyOwner {
        adapterAllowed[adapter] = allowed;
        emit AdapterSet(adapter, allowed);
    }

    function listMarket(IERC20 collateral, IERC20 loanToken, IPriceOracle oracle, uint32 maxOracleAge,
                        uint16 maxSlippageBps) external onlyOwner returns (uint64 id) {
        if (maxSlippageBps >= BPS || address(collateral) == address(loanToken)) revert NotAllowed();
        id = uint64(_markets.length);
        _markets.push(Market(collateral, loanToken, oracle, maxOracleAge, maxSlippageBps, true));
        emit MarketListed(id, address(collateral), address(loanToken), address(oracle));
    }

    function setMarketActive(uint64 marketId, bool active) external onlyOwner {
        _markets[marketId].active = active;          // new loans only; open loans keep every right
    }

    // ------------------------------------------------------------------ lenders

    function postOffer(uint64 marketId, uint16 maxLtvBps, uint16 rateBps, uint32 term, bool automatic,
                       uint256 amount) external nonReentrant returns (uint64 id) {
        Market storage m = _markets[marketId];
        if (!m.active || maxLtvBps == 0 || maxLtvBps >= BPS || term == 0) revert NotAllowed();
        id = uint64(_offers.length);
        _offers.push(Offer(msg.sender, marketId, maxLtvBps, rateBps, term, automatic, true, 0));
        emit OfferPosted(id, msg.sender, marketId, automatic);
        if (amount > 0) _fund(id, amount);
    }

    function fundOffer(uint64 offerId, uint256 amount) external nonReentrant {
        if (_offers[offerId].lender != msg.sender) revert NotAllowed();
        _fund(offerId, amount);
    }

    function _fund(uint64 offerId, uint256 amount) internal {
        Offer storage o = _offers[offerId];
        if (!o.open) revert Closed();
        if (o.automatic) {
            _markets[o.marketId].loanToken.safeTransferFrom(msg.sender, address(this), amount);
        }
        o.available += amount;
        emit OfferFunded(offerId, amount);
    }

    /// Withdraws liquidity that is not lent (automatic offers) or lowers the approval-mode limit.
    function withdrawOffer(uint64 offerId, uint256 amount) external nonReentrant {
        Offer storage o = _offers[offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        if (amount > o.available) revert TooMuch();
        o.available -= amount;
        if (o.automatic) _markets[o.marketId].loanToken.safeTransfer(msg.sender, amount);
        emit OfferWithdrawn(offerId, amount);
    }

    function closeOffer(uint64 offerId) external nonReentrant {
        Offer storage o = _offers[offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        o.open = false;
        uint256 left = o.available;
        o.available = 0;
        if (o.automatic && left > 0) _markets[o.marketId].loanToken.safeTransfer(msg.sender, left);
        emit OfferClosed(offerId);
    }

    // ------------------------------------------------------------------ borrowers

    /// Opt in to an offer with Lombard's signed terms. Automatic offers pay `receiver` at once;
    /// approval-mode offers lock the collateral and wait up to 24 hours for the lender.
    function borrow(LoanTerms calldata t, bytes calldata sig, address receiver)
        external nonReentrant returns (uint256 id, bool opened)
    {
        if (t.borrower != msg.sender || receiver == address(0)) revert NotAllowed();
        _useTerms(t, sig);
        Offer storage o = _offers[t.offerId];
        Market storage m = _markets[o.marketId];
        if (!o.open || !m.active) revert Closed();
        if (t.amount > o.available) revert TooMuch();
        uint16 cap = t.maxLtvBps < o.maxLtvBps ? t.maxLtvBps : o.maxLtvBps;
        if (t.liquidationLtvBps <= cap || t.liquidationLtvBps >= BPS) revert NotAllowed();
        if (t.amount * BPS > _value(m, t.collateral) * cap) revert OverLtv();
        m.collateral.safeTransferFrom(msg.sender, address(this), t.collateral);
        if (o.automatic) {
            o.available -= t.amount;
            id = _open(t.offerId, msg.sender, t.collateral, t.amount, t.liquidationLtvBps);
            m.loanToken.safeTransfer(receiver, t.amount);
            emit LoanOpened(id, t.offerId, msg.sender, t.amount, receiver);
            return (id, true);
        }
        id = _requests.length;
        _requests.push(Request(t.offerId, msg.sender, receiver, t.liquidationLtvBps, uint64(block.timestamp),
                               t.collateral, t.amount, true));
        emit LoanRequested(id, t.offerId, msg.sender, t.amount);
        return (id, false);
    }

    /// The lender approves a request: its wallet pays the borrower's receiver and the loan opens.
    function approveRequest(uint256 requestId) external nonReentrant returns (uint256 id) {
        Request storage r = _requests[requestId];
        Offer storage o = _offers[r.offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        if (!r.pending) revert Closed();
        if (block.timestamp > r.createdAt + APPROVAL_WINDOW) revert Expired();
        if (r.amount > o.available) revert TooMuch();
        r.pending = false;
        o.available -= r.amount;
        id = _open(r.offerId, r.borrower, r.collateral, r.amount, r.liquidationLtvBps);
        _markets[o.marketId].loanToken.safeTransferFrom(msg.sender, r.receiver, r.amount);
        emit LoanOpened(id, r.offerId, r.borrower, r.amount, r.receiver);
    }

    /// The borrower withdraws a request at any time before approval; the lender may decline it;
    /// after 24 hours anyone may release it. The collateral goes back to the borrower.
    function cancelRequest(uint256 requestId) external nonReentrant {
        Request storage r = _requests[requestId];
        if (!r.pending) revert Closed();
        bool byParty = msg.sender == r.borrower || msg.sender == _offers[r.offerId].lender;
        if (!byParty && block.timestamp <= r.createdAt + APPROVAL_WINDOW) revert Pending();
        r.pending = false;
        _markets[_offers[r.offerId].marketId].collateral.safeTransfer(r.borrower, r.collateral);
        emit RequestCancelled(requestId);
    }

    function addCollateral(uint256 loanId, uint256 amount) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        _market(l).collateral.safeTransferFrom(msg.sender, address(this), amount);
        l.collateral += amount;
        emit CollateralAdded(loanId, amount);
    }

    /// Withdraws collateral with Lombard's signed check of the resulting position; the contract
    /// also checks the result against the signed ceiling at the oracle price.
    function withdrawCollateral(uint256 loanId, uint256 amount, uint16 maxLtvBps, uint64 nonce, uint64 deadline,
                                bytes calldata sig) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (l.borrower != msg.sender || !l.open) revert NotAllowed();
        if (block.timestamp > deadline) revert Expired();
        if (usedNonce[nonce]) revert NonceUsed();
        bytes32 h = _hashTypedDataV4(keccak256(abi.encode(WITHDRAWAL_TYPEHASH, loanId, amount, maxLtvBps, nonce,
                                                          deadline)));
        if (ECDSA.recover(h, sig) != riskSigner) revert BadSignature();
        usedNonce[nonce] = true;
        if (amount > l.collateral) revert TooMuch();
        _accrue(l);
        l.collateral -= amount;
        if (l.debt > 0 && (maxLtvBps >= l.liquidationLtvBps
                           || l.debt * BPS > _value(_market(l), l.collateral) * maxLtvBps)) revert OverLtv();
        _market(l).collateral.safeTransfer(msg.sender, amount);
        emit CollateralWithdrawn(loanId, amount);
    }

    /// Anyone may repay. Repayments go to the lender; a loan repaid in full returns its collateral.
    function repay(uint256 loanId, uint256 amount) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        _accrue(l);
        if (amount > l.debt) amount = l.debt;
        l.debt -= amount;
        Offer storage o = _offers[l.offerId];
        _markets[o.marketId].loanToken.safeTransferFrom(msg.sender, o.lender, amount);
        emit Repaid(loanId, msg.sender, amount, l.debt);
        if (l.debt == 0) _close(loanId, l);
    }

    // ------------------------------------------------------------------ liquidation (keeper)

    /// Sells `amount` collateral through an allow-listed adapter when the oracle shows the loan
    /// past its liquidation level (or past maturity). The sale must return at least the oracle
    /// value less the market's slippage limit, and no more collateral may be sold than the debt
    /// needs at that floor.
    function liquidate(uint256 loanId, uint256 amount, ISwapAdapter adapter, bytes calldata data)
        external nonReentrant
    {
        if (msg.sender != keeper || !adapterAllowed[address(adapter)]) revert NotAllowed();
        Loan storage l = _loans[loanId];
        if (!l.open || amount == 0 || amount > l.collateral) revert NotAllowed();
        _accrue(l);
        Market storage m = _market(l);
        uint256 value = _value(m, l.collateral);
        bool pastLevel = l.debt * BPS > value * l.liquidationLtvBps;
        if (!pastLevel && block.timestamp <= l.maturity) revert NotLiquidatable();
        uint256 floor = _value(m, amount) * (BPS - m.maxSlippageBps) / BPS;
        uint256 needed = l.debt * BPS * ORACLE_SCALE;
        // at most the collateral whose floor value covers the debt, plus one unit for rounding
        (uint256 price,) = m.oracle.latest();
        uint256 maxAmount = needed / (price * (BPS - m.maxSlippageBps)) + 1;
        if (amount > maxAmount) revert TooMuch();
        l.collateral -= amount;
        uint256 before = m.loanToken.balanceOf(address(this));
        m.collateral.safeTransfer(address(adapter), amount);
        adapter.sell(address(m.collateral), address(m.loanToken), amount, floor, address(this), data);
        uint256 proceeds = m.loanToken.balanceOf(address(this)) - before;
        if (proceeds < floor) revert TooMuch();
        uint256 toLender = proceeds < l.debt ? proceeds : l.debt;
        uint256 toBorrower = proceeds - toLender;
        l.debt -= toLender;
        m.loanToken.safeTransfer(_offers[l.offerId].lender, toLender);
        if (toBorrower > 0) m.loanToken.safeTransfer(l.borrower, toBorrower);
        emit Liquidated(loanId, amount, proceeds, toLender, toBorrower, l.debt);
        if (l.debt == 0) _close(loanId, l);
    }

    // ------------------------------------------------------------------ views

    function market(uint64 id) external view returns (Market memory) { return _markets[id]; }
    function offer(uint64 id) external view returns (Offer memory) { return _offers[id]; }
    function request(uint256 id) external view returns (Request memory) { return _requests[id]; }

    function loan(uint256 id) external view returns (Loan memory l) {
        l = _loans[id];
        if (l.open) l.debt = _debtNow(l);
    }

    /// Current loan-to-value in basis points at the oracle price (type(uint256).max without collateral).
    function ltvBps(uint256 id) external view returns (uint256) {
        Loan memory l = _loans[id];
        uint256 v = _value(_markets[_offers[l.offerId].marketId], l.collateral);
        return v == 0 ? type(uint256).max : _debtNow(l) * BPS / v;
    }

    function counts() external view returns (uint256 markets, uint256 offers, uint256 loans, uint256 requests) {
        return (_markets.length, _offers.length, _loans.length, _requests.length);
    }

    function domainSeparator() external view returns (bytes32) { return _domainSeparatorV4(); }

    // ------------------------------------------------------------------ internals

    function _useTerms(LoanTerms calldata t, bytes calldata sig) internal {
        if (block.timestamp > t.deadline) revert Expired();
        if (usedNonce[t.nonce]) revert NonceUsed();
        bytes32 h = _hashTypedDataV4(keccak256(abi.encode(LOAN_TERMS_TYPEHASH, t.borrower, t.offerId, t.collateral,
                                                          t.amount, t.maxLtvBps, t.liquidationLtvBps, t.nonce,
                                                          t.deadline)));
        if (ECDSA.recover(h, sig) != riskSigner) revert BadSignature();
        usedNonce[t.nonce] = true;
    }

    function _open(uint64 offerId, address borrower, uint256 collateral, uint256 amount, uint16 liqLtv)
        internal returns (uint256 id)
    {
        Offer storage o = _offers[offerId];
        id = _loans.length;
        _loans.push(Loan(offerId, borrower, liqLtv, o.rateBps, uint64(block.timestamp),
                         uint64(block.timestamp) + o.term, uint64(block.timestamp), collateral, amount, true));
    }

    function _close(uint256, Loan storage l) internal {
        l.open = false;
        uint256 c = l.collateral;
        l.collateral = 0;
        if (c > 0) _market(l).collateral.safeTransfer(l.borrower, c);
    }

    function _market(Loan storage l) internal view returns (Market storage) {
        return _markets[_offers[l.offerId].marketId];
    }

    function _value(Market storage m, uint256 amount) internal view returns (uint256) {
        (uint256 price, uint256 updatedAt) = m.oracle.latest();
        if (price == 0 || block.timestamp > updatedAt + m.maxOracleAge) revert StaleOracle();
        return amount * price / ORACLE_SCALE;
    }

    function _debtNow(Loan memory l) internal view returns (uint256) {
        uint256 dt = block.timestamp - l.accruedAt;
        return l.debt + l.debt * l.rateBps * dt / (BPS * YEAR);
    }

    function _accrue(Loan storage l) internal {
        l.debt = _debtNow(l);
        l.accruedAt = uint64(block.timestamp);
    }
}
