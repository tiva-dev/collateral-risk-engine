// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";

import {IPriceOracle, ISwapAdapter} from "./Interfaces.sol";

/// @title Lombard Markets v1: portfolio vaults, lender offers, moving risk levels (test networks only)
/// @notice A borrower locks a portfolio (any mix of listed tokens: crypto, stablecoins, tokenized
/// stocks) and borrows a stablecoin from a lender's offer. An offer covers every listed asset or
/// a chosen set, with the lender's own LTV ceiling or none (Lombard's limit). Lombard's risk
/// engine sets each loan's levels and moves them through the loan's life as prices, volatility
/// and liquidity change (no fixed liquidation LTV). Lombard's rights are limited by code:
///   - the risk signer signs loan terms, withdrawals and level updates; it cannot move assets;
///   - a tighter liquidation level only takes effect after the offer's cure window (a margin
///     call the borrower can answer by adding collateral or repaying); looser levels apply at once;
///   - the keeper can issue a margin call only past the call level, and liquidate only past the
///     effective liquidation level, or after an unanswered margin call, or after maturity;
///   - a liquidation sells only enough to bring the loan back to its target level (all of the
///     debt after maturity), through allow-listed adapters that must return at least the
///     oracle value less the asset's slippage limit; proceeds pay the lender up to the debt and
///     anything over goes to the borrower;
///   - no function lets the owner, the keeper or the risk signer withdraw collateral or liquidity.
/// Collateral is held as shares of the market's balance of each asset, so tokens that round on
/// transfer or rebase (xStocks balances follow a multiplier) are accounted for exactly.
/// Not audited. Not for real funds.
contract LombardMarket is EIP712, ReentrancyGuard, Ownable2Step {
    using SafeERC20 for IERC20;

    uint256 internal constant BPS = 10_000;
    uint256 internal constant ORACLE_SCALE = 1e36;
    uint256 internal constant YEAR = 365 days;
    uint256 public constant APPROVAL_WINDOW = 24 hours;
    uint256 public constant MAX_ASSETS = 16;

    struct AssetConfig {
        IPriceOracle oracle;        // price of the asset in the loan token, scaled 1e36
        uint32 maxOracleAge;
        uint16 maxSlippageBps;
        bool listed;
    }

    struct Offer {
        address lender;
        IERC20 loanToken;
        bool allAssets;             // market agnostic: every asset listed for this loan token
        bool automatic;             // pre-funded: pays at once
        bool open;
        uint16 maxLtvBps;           // the lender's own ceiling; 0 = whatever Lombard allows
        uint16 rateBps;             // simple annual interest
        uint32 term;                // seconds
        uint32 cureWindow;          // seconds a margin call stays open
        uint256 available;          // automatic: pre-funded, not lent; approval: the most it will lend
    }

    struct Levels {
        uint16 callBps;             // margin call past this LTV
        uint16 liquidationBps;      // liquidation past this LTV
        uint16 targetBps;           // a liquidation restores the loan to this LTV
    }

    struct Loan {
        uint64 offerId;
        address borrower;
        uint64 maturity;
        uint64 accruedAt;
        uint64 callDeadline;        // 0: no open margin call
        uint64 pendingFrom;         // when ``pending`` takes effect (0: none)
        uint16 rateBps;
        bool open;
        Levels levels;
        Levels pending;             // a tighter set waiting for the cure window
        uint256 debt;
        address[] assets;
        uint256[] amounts;          // collateral shares (see ``collateral`` for token amounts)
    }

    struct Request {
        uint64 offerId;
        address borrower;
        address receiver;
        uint64 createdAt;
        bool pending;
        Levels levels;
        uint256 amount;
        address[] assets;
        uint256[] amounts;          // collateral shares
    }

    struct LoanTerms {
        address borrower;
        uint64 offerId;
        bytes32 portfolio;          // keccak256(abi.encode(assets, amounts))
        uint256 amount;
        uint16 maxLtvBps;           // the most this loan may start at (Lombard's limit)
        Levels levels;
        uint64 nonce;
        uint64 deadline;
    }

    bytes32 public constant LEVELS_TYPEHASH = keccak256("Levels(uint16 callBps,uint16 liquidationBps,uint16 targetBps)");
    bytes32 public constant LOAN_TERMS_TYPEHASH = keccak256(
        "LoanTerms(address borrower,uint64 offerId,bytes32 portfolio,uint256 amount,uint16 maxLtvBps,Levels levels,"
        "uint64 nonce,uint64 deadline)Levels(uint16 callBps,uint16 liquidationBps,uint16 targetBps)");
    bytes32 public constant LEVEL_UPDATE_TYPEHASH = keccak256(
        "LevelUpdate(uint256 loanId,Levels levels,uint64 nonce,uint64 deadline)"
        "Levels(uint16 callBps,uint16 liquidationBps,uint16 targetBps)");
    bytes32 public constant WITHDRAWAL_TYPEHASH = keccak256(
        "Withdrawal(uint256 loanId,address asset,uint256 amount,uint16 maxLtvBps,uint64 nonce,uint64 deadline)");

    address public riskSigner;
    address public keeper;
    mapping(address => bool) public adapterAllowed;
    mapping(uint64 => bool) public usedNonce;
    mapping(address => mapping(address => AssetConfig)) internal _asset;     // asset => loan token => config
    mapping(uint64 => mapping(address => bool)) public offerAccepts;          // offers limited to chosen assets
    mapping(address => uint256) public totalShares;                           // collateral shares per asset
    mapping(address => uint256) public liquidityHeld;                         // pre-funded offer money per token
    uint256 internal constant SHARE_OFFSET = 1e6;

    Offer[] internal _offers;
    Loan[] internal _loans;
    Request[] internal _requests;

    event AssetListed(address indexed asset, address indexed loanToken, address oracle);
    event OfferPosted(uint64 indexed offerId, address indexed lender, address loanToken, bool allAssets, bool automatic);
    event OfferFunded(uint64 indexed offerId, uint256 amount);
    event OfferWithdrawn(uint64 indexed offerId, uint256 amount);
    event OfferClosed(uint64 indexed offerId);
    event LoanRequested(uint256 indexed requestId, uint64 indexed offerId, address indexed borrower, uint256 amount);
    event RequestCancelled(uint256 indexed requestId);
    event LoanOpened(uint256 indexed loanId, uint64 indexed offerId, address indexed borrower, uint256 amount,
                     address receiver);
    event LevelsUpdated(uint256 indexed loanId, Levels levels, uint64 effectiveFrom);
    event MarginCall(uint256 indexed loanId, uint256 ltvBps, uint64 deadline);
    event MarginCallCleared(uint256 indexed loanId);
    event CollateralAdded(uint256 indexed loanId, address asset, uint256 amount);
    event CollateralWithdrawn(uint256 indexed loanId, address asset, uint256 amount);
    event Repaid(uint256 indexed loanId, address payer, uint256 amount, uint256 debtLeft);
    event Liquidated(uint256 indexed loanId, address asset, uint256 sold, uint256 proceeds, uint256 toLender,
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
    error BadLevels();
    error NotAccepted(address asset);

    constructor(address owner_, address riskSigner_, address keeper_)
        EIP712("LombardMarket", "1") Ownable(owner_)
    {
        _setKeys(riskSigner_, keeper_);
    }

    // ------------------------------------------------------------------ configuration (owner)

    function setKeys(address riskSigner_, address keeper_) external onlyOwner { _setKeys(riskSigner_, keeper_); }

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

    /// Lists an asset as collateral for loans in ``loanToken`` (new loans only can be affected by
    /// delisting: open loans keep their oracle and their rights).
    function listAsset(address asset, address loanToken, IPriceOracle oracle, uint32 maxOracleAge,
                       uint16 maxSlippageBps, bool listed) external onlyOwner {
        if (maxSlippageBps >= BPS || asset == loanToken || address(oracle) == address(0)) revert NotAllowed();
        _asset[asset][loanToken] = AssetConfig(oracle, maxOracleAge, maxSlippageBps, listed);
        emit AssetListed(asset, loanToken, address(oracle));
    }

    // ------------------------------------------------------------------ lenders

    /// ``assets`` empty with ``allAssets``: every listed asset; otherwise only those given.
    function postOffer(IERC20 loanToken, bool allAssets, address[] calldata assets, uint16 maxLtvBps,
                       uint16 rateBps, uint32 term, uint32 cureWindow, bool automatic, uint256 amount)
        external nonReentrant returns (uint64 id)
    {
        if (maxLtvBps >= BPS || term == 0 || cureWindow < 1 hours || (!allAssets && assets.length == 0)) {
            revert NotAllowed();
        }
        id = uint64(_offers.length);
        _offers.push(Offer(msg.sender, loanToken, allAssets, automatic, true, maxLtvBps, rateBps, term, cureWindow, 0));
        for (uint256 i; i < assets.length; ++i) offerAccepts[id][assets[i]] = true;
        emit OfferPosted(id, msg.sender, address(loanToken), allAssets, automatic);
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
            o.loanToken.safeTransferFrom(msg.sender, address(this), amount);
            liquidityHeld[address(o.loanToken)] += amount;
        }
        o.available += amount;
        emit OfferFunded(offerId, amount);
    }

    function withdrawOffer(uint64 offerId, uint256 amount) external nonReentrant {
        Offer storage o = _offers[offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        if (amount > o.available) revert TooMuch();
        o.available -= amount;
        if (o.automatic) {
            liquidityHeld[address(o.loanToken)] -= amount;
            o.loanToken.safeTransfer(msg.sender, amount);
        }
        emit OfferWithdrawn(offerId, amount);
    }

    function closeOffer(uint64 offerId) external nonReentrant {
        Offer storage o = _offers[offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        o.open = false;
        uint256 left = o.available;
        o.available = 0;
        if (o.automatic && left > 0) {
            liquidityHeld[address(o.loanToken)] -= left;
            o.loanToken.safeTransfer(msg.sender, left);
        }
        emit OfferClosed(offerId);
    }

    // ------------------------------------------------------------------ borrowers

    /// Opt in to an offer with a portfolio and Lombard's signed terms for it. Automatic offers
    /// pay ``receiver`` at once; approval offers lock the portfolio for up to 24 hours.
    function borrow(LoanTerms calldata t, bytes calldata sig, address[] calldata assets, uint256[] calldata amounts,
                    address receiver) external nonReentrant returns (uint256 id, bool opened)
    {
        if (t.borrower != msg.sender || receiver == address(0) || assets.length == 0 || assets.length > MAX_ASSETS
            || assets.length != amounts.length || keccak256(abi.encode(assets, amounts)) != t.portfolio) {
            revert NotAllowed();
        }
        _useTerms(t, sig);
        Offer storage o = _offers[t.offerId];
        if (!o.open) revert Closed();
        if (t.amount > o.available) revert TooMuch();
        uint16 cap = (o.maxLtvBps == 0 || t.maxLtvBps < o.maxLtvBps) ? t.maxLtvBps : o.maxLtvBps;
        _checkLevels(t.levels, cap);
        uint256 value;
        uint256[] memory shares = new uint256[](assets.length);
        for (uint256 i; i < assets.length; ++i) {
            for (uint256 j; j < i; ++j) if (assets[j] == assets[i]) revert NotAllowed();
            AssetConfig storage c = _asset[assets[i]][address(o.loanToken)];
            if (!c.listed || (!o.allAssets && !offerAccepts[t.offerId][assets[i]])) revert NotAccepted(assets[i]);
            uint256 received;
            (shares[i], received) = _deposit(assets[i], amounts[i]);
            value += _valueOf(c, received);           // what arrived, not what was sent
        }
        if (t.amount * BPS > value * cap) revert OverLtv();
        if (o.automatic) {
            o.available -= t.amount;
            liquidityHeld[address(o.loanToken)] -= t.amount;
            id = _open(t.offerId, msg.sender, t.amount, t.levels, assets, shares);
            o.loanToken.safeTransfer(receiver, t.amount);
            emit LoanOpened(id, t.offerId, msg.sender, t.amount, receiver);
            return (id, true);
        }
        id = _requests.length;
        Request storage r = _requests.push();
        (r.offerId, r.borrower, r.receiver, r.createdAt, r.pending, r.levels, r.amount) =
            (t.offerId, msg.sender, receiver, uint64(block.timestamp), true, t.levels, t.amount);
        r.assets = assets;
        r.amounts = shares;
        emit LoanRequested(id, t.offerId, msg.sender, t.amount);
        return (id, false);
    }

    function approveRequest(uint256 requestId) external nonReentrant returns (uint256 id) {
        Request storage r = _requests[requestId];
        Offer storage o = _offers[r.offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        if (!r.pending) revert Closed();
        if (block.timestamp > r.createdAt + APPROVAL_WINDOW) revert Expired();
        if (r.amount > o.available) revert TooMuch();
        r.pending = false;
        o.available -= r.amount;
        id = _open(r.offerId, r.borrower, r.amount, r.levels, r.assets, r.amounts);
        o.loanToken.safeTransferFrom(msg.sender, r.receiver, r.amount);
        emit LoanOpened(id, r.offerId, r.borrower, r.amount, r.receiver);
    }

    function cancelRequest(uint256 requestId) external nonReentrant {
        Request storage r = _requests[requestId];
        if (!r.pending) revert Closed();
        bool byParty = msg.sender == r.borrower || msg.sender == _offers[r.offerId].lender;
        if (!byParty && block.timestamp <= r.createdAt + APPROVAL_WINDOW) revert Pending();
        r.pending = false;
        for (uint256 i; i < r.assets.length; ++i) {
            _send(r.assets[i], r.borrower, r.amounts[i], _tokens(r.assets[i], r.amounts[i]));
        }
        emit RequestCancelled(requestId);
    }

    /// Anyone may add collateral of an asset the loan's offer accepts.
    function addCollateral(uint256 loanId, address asset, uint256 amount) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        Offer storage o = _offers[l.offerId];
        AssetConfig storage c = _asset[asset][address(o.loanToken)];
        if (!c.listed || (!o.allAssets && !offerAccepts[l.offerId][asset])) revert NotAccepted(asset);
        (uint256 sh,) = _deposit(asset, amount);
        uint256 i = _slot(l, asset);
        if (i == l.assets.length) {
            if (i == MAX_ASSETS) revert TooMuch();
            l.assets.push(asset);
            l.amounts.push(0);
        }
        l.amounts[i] += sh;
        emit CollateralAdded(loanId, asset, amount);
        _clearCallIfCured(loanId, l);
    }

    function withdrawCollateral(uint256 loanId, address asset, uint256 amount, uint16 maxLtvBps, uint64 nonce,
                                uint64 deadline, bytes calldata sig) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (l.borrower != msg.sender || !l.open) revert NotAllowed();
        if (block.timestamp > deadline) revert Expired();
        if (usedNonce[nonce]) revert NonceUsed();
        bytes32 h = _hashTypedDataV4(keccak256(abi.encode(WITHDRAWAL_TYPEHASH, loanId, asset, amount, maxLtvBps, nonce,
                                                          deadline)));
        if (ECDSA.recover(h, sig) != riskSigner) revert BadSignature();
        usedNonce[nonce] = true;
        uint256 i = _slot(l, asset);
        if (i == l.assets.length) revert TooMuch();
        uint256 sh = _sharesOut(asset, amount, l.amounts[i]);
        _accrue(l);
        l.amounts[i] -= sh;
        if (maxLtvBps >= _effective(l).callBps || l.debt * BPS > _value(l) * maxLtvBps) revert OverLtv();
        _send(asset, msg.sender, sh, amount);
        emit CollateralWithdrawn(loanId, asset, amount);
    }

    function repay(uint256 loanId, uint256 amount) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        _accrue(l);
        if (amount > l.debt) amount = l.debt;
        l.debt -= amount;
        Offer storage o = _offers[l.offerId];
        o.loanToken.safeTransferFrom(msg.sender, o.lender, amount);
        emit Repaid(loanId, msg.sender, amount, l.debt);
        if (l.debt == 0) _close(l);
        else _clearCallIfCured(loanId, l);
    }

    // ------------------------------------------------------------------ Lombard's risk engine

    /// Lombard's signed levels for a loan, as they move with the portfolio, prices, volatility and
    /// liquidity. Anyone may submit them. Looser levels apply at once; a tighter liquidation level
    /// waits for the offer's cure window.
    function updateLevels(uint256 loanId, Levels calldata lv, uint64 nonce, uint64 deadline, bytes calldata sig)
        external nonReentrant
    {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        if (block.timestamp > deadline) revert Expired();
        if (usedNonce[nonce]) revert NonceUsed();
        bytes32 h = _hashTypedDataV4(keccak256(abi.encode(LEVEL_UPDATE_TYPEHASH, loanId, _hashLevels(lv), nonce, deadline)));
        if (ECDSA.recover(h, sig) != riskSigner) revert BadSignature();
        usedNonce[nonce] = true;
        _checkLevels(lv, 0);
        Levels memory now_ = _effective(l);
        l.levels = now_;
        if (lv.liquidationBps < now_.liquidationBps || lv.callBps < now_.callBps || lv.targetBps < now_.targetBps) {
            l.pending = lv;
            l.pendingFrom = uint64(block.timestamp) + _offers[l.offerId].cureWindow;
            emit LevelsUpdated(loanId, lv, l.pendingFrom);
        } else {
            l.levels = lv;
            l.pendingFrom = 0;
            emit LevelsUpdated(loanId, lv, uint64(block.timestamp));
        }
    }

    /// The keeper calls a margin call when the loan is past its call level: the borrower has the
    /// offer's cure window to add collateral or repay.
    function marginCall(uint256 loanId) external nonReentrant {
        if (msg.sender != keeper) revert NotAllowed();
        Loan storage l = _loans[loanId];
        if (!l.open || l.callDeadline != 0) revert NotAllowed();
        _accrue(l);
        uint256 ltv = _ltv(l);
        Levels memory lv = _effective(l);
        uint16 callAt = l.pendingFrom != 0 && l.pending.callBps < lv.callBps ? l.pending.callBps : lv.callBps;
        if (ltv <= callAt) revert NotLiquidatable();
        l.callDeadline = uint64(block.timestamp) + _offers[l.offerId].cureWindow;
        emit MarginCall(loanId, ltv, l.callDeadline);
    }

    /// Sells ``amount`` of one asset through an allow-listed adapter when the loan is past its
    /// effective liquidation level, after an unanswered margin call, or after maturity. No more
    /// is sold than brings the loan back to its target level (all of the debt after maturity).
    function liquidate(uint256 loanId, address asset, uint256 amount, ISwapAdapter adapter, bytes calldata data)
        external nonReentrant
    {
        if (msg.sender != keeper || !adapterAllowed[address(adapter)]) revert NotAllowed();
        Loan storage l = _loans[loanId];
        if (!l.open || amount == 0) revert NotAllowed();
        uint256 i = _slot(l, asset);
        if (i == l.assets.length) revert TooMuch();
        uint256 sh = _sharesOut(asset, amount, l.amounts[i]);
        _accrue(l);
        Levels memory lv = _effective(l);
        uint256 ltv = _ltv(l);
        bool matured = block.timestamp > l.maturity;
        bool calledOut = l.callDeadline != 0 && block.timestamp >= l.callDeadline && ltv > lv.callBps;
        if (ltv <= lv.liquidationBps && !calledOut && !matured) revert NotLiquidatable();
        Offer storage o = _offers[l.offerId];
        AssetConfig storage c = _asset[asset][address(o.loanToken)];
        uint256 floor = _valueOf(c, amount) * (BPS - c.maxSlippageBps) / BPS;
        // the most this sale may raise: back to the target LTV, or the whole debt after maturity
        uint256 maxRaise = matured ? l.debt : _toTarget(l.debt, _value(l), lv.targetBps);
        if (floor > maxRaise + maxRaise / 1000 + 1) revert TooMuch();
        l.amounts[i] -= sh;
        uint256 before = o.loanToken.balanceOf(address(this));
        _send(asset, address(adapter), sh, amount);
        adapter.sell(asset, address(o.loanToken), amount, floor, address(this), data);
        uint256 proceeds = o.loanToken.balanceOf(address(this)) - before;
        if (proceeds < floor) revert TooMuch();
        uint256 toLender = proceeds < l.debt ? proceeds : l.debt;
        uint256 toBorrower = proceeds - toLender;
        l.debt -= toLender;
        o.loanToken.safeTransfer(o.lender, toLender);
        if (toBorrower > 0) o.loanToken.safeTransfer(l.borrower, toBorrower);
        emit Liquidated(loanId, asset, amount, proceeds, toLender, toBorrower, l.debt);
        if (l.debt == 0) _close(l);
        else _clearCallIfCured(loanId, l);
    }

    // ------------------------------------------------------------------ views

    function offer(uint64 id) external view returns (Offer memory) { return _offers[id]; }
    function request(uint256 id) external view returns (Request memory) { return _requests[id]; }
    function assetConfig(address a, address loanToken) external view returns (AssetConfig memory) { return _asset[a][loanToken]; }

    function loan(uint256 id) external view returns (Loan memory l) {
        l = _loans[id];
        if (l.open) l.debt = _debtNow(l.debt, l.rateBps, l.accruedAt);
    }

    /// A loan's collateral in token amounts (``loan`` holds shares).
    function collateral(uint256 id) external view returns (address[] memory assets, uint256[] memory amounts) {
        Loan storage l = _loans[id];
        assets = l.assets;
        amounts = new uint256[](assets.length);
        for (uint256 i; i < assets.length; ++i) amounts[i] = _tokens(assets[i], l.amounts[i]);
    }

    function levelsNow(uint256 id) external view returns (Levels memory) { return _effective(_loans[id]); }

    function ltvBps(uint256 id) external view returns (uint256) {
        Loan storage l = _loans[id];
        uint256 v = _value(l);
        return v == 0 ? type(uint256).max : _debtNow(l.debt, l.rateBps, l.accruedAt) * BPS / v;
    }

    function portfolioHash(address[] calldata assets, uint256[] calldata amounts) external pure returns (bytes32) {
        return keccak256(abi.encode(assets, amounts));
    }

    function domainSeparator() external view returns (bytes32) { return _domainSeparatorV4(); }

    // ------------------------------------------------------------------ internals

    function _useTerms(LoanTerms calldata t, bytes calldata sig) internal {
        if (block.timestamp > t.deadline) revert Expired();
        if (usedNonce[t.nonce]) revert NonceUsed();
        bytes32 h = _hashTypedDataV4(keccak256(abi.encode(LOAN_TERMS_TYPEHASH, t.borrower, t.offerId, t.portfolio,
                                                          t.amount, t.maxLtvBps, _hashLevels(t.levels), t.nonce,
                                                          t.deadline)));
        if (ECDSA.recover(h, sig) != riskSigner) revert BadSignature();
        usedNonce[t.nonce] = true;
    }

    function _hashLevels(Levels calldata lv) internal pure returns (bytes32) {
        return keccak256(abi.encode(LEVELS_TYPEHASH, lv.callBps, lv.liquidationBps, lv.targetBps));
    }

    /// target < call < liquidation < 100%, and the starting cap (if given) below the call level.
    function _checkLevels(Levels calldata lv, uint16 cap) internal pure {
        if (!(lv.targetBps < lv.callBps && lv.callBps < lv.liquidationBps && lv.liquidationBps < BPS)
            || (cap != 0 && cap >= lv.callBps)) revert BadLevels();
    }

    function _open(uint64 offerId, address borrower, uint256 amount, Levels memory lv, address[] memory assets,
                   uint256[] memory amounts) internal returns (uint256 id) {
        Offer storage o = _offers[offerId];
        id = _loans.length;
        Loan storage l = _loans.push();
        l.offerId = offerId;
        l.borrower = borrower;
        l.maturity = uint64(block.timestamp) + o.term;
        l.accruedAt = uint64(block.timestamp);
        l.rateBps = o.rateBps;
        l.open = true;
        l.levels = lv;
        l.debt = amount;
        l.assets = assets;
        l.amounts = amounts;
    }

    function _close(Loan storage l) internal {
        l.open = false;
        l.callDeadline = 0;
        for (uint256 i; i < l.assets.length; ++i) {
            uint256 sh = l.amounts[i];
            l.amounts[i] = 0;
            if (sh > 0) _send(l.assets[i], l.borrower, sh, _tokens(l.assets[i], sh));
        }
    }

    // ------------------------------------------------------------------ collateral shares

    /// The market's balance of ``asset`` that is collateral (pre-funded offer money excluded).
    function _held(address asset) internal view returns (uint256) {
        return IERC20(asset).balanceOf(address(this)) - liquidityHeld[asset];
    }

    function _tokens(address asset, uint256 sh) internal view returns (uint256) {
        return sh * (_held(asset) + 1) / (totalShares[asset] + SHARE_OFFSET);
    }

    /// Pulls ``amount`` from the caller; shares are minted for what actually arrived.
    function _deposit(address asset, uint256 amount) internal returns (uint256 sh, uint256 received) {
        uint256 before = _held(asset);
        IERC20(asset).safeTransferFrom(msg.sender, address(this), amount);
        received = _held(asset) - before;
        sh = received * (totalShares[asset] + SHARE_OFFSET) / (before + 1);
        if (sh == 0) revert TooMuch();
        totalShares[asset] += sh;
    }

    /// Shares to take out for ``amount`` tokens, rounded up so other holders never lose; all of
    /// ``held`` when ``amount`` is everything they are worth.
    function _sharesOut(address asset, uint256 amount, uint256 held) internal view returns (uint256 sh) {
        uint256 all = _tokens(asset, held);
        if (amount == 0 || amount > all) revert TooMuch();
        if (amount == all) return held;
        uint256 t = totalShares[asset] + SHARE_OFFSET;
        uint256 b = _held(asset) + 1;
        sh = (amount * t + b - 1) / b;
        if (sh > held) sh = held;
    }

    function _send(address asset, address to, uint256 sh, uint256 amount) internal {
        totalShares[asset] -= sh;
        IERC20(asset).safeTransfer(to, amount);
    }

    function _clearCallIfCured(uint256 loanId, Loan storage l) internal {
        if (l.callDeadline != 0 && _ltv(l) <= _effective(l).callBps) {
            l.callDeadline = 0;
            emit MarginCallCleared(loanId);
        }
    }

    function _effective(Loan storage l) internal view returns (Levels memory) {
        if (l.pendingFrom != 0 && block.timestamp >= l.pendingFrom) return l.pending;
        return l.levels;
    }

    function _slot(Loan storage l, address a) internal view returns (uint256 i) {
        for (; i < l.assets.length; ++i) if (l.assets[i] == a) return i;
    }

    function _value(Loan storage l) internal view returns (uint256 v) {
        address lt = address(_offers[l.offerId].loanToken);
        for (uint256 i; i < l.assets.length; ++i) {
            if (l.amounts[i] > 0) v += _valueOf(_asset[l.assets[i]][lt], _tokens(l.assets[i], l.amounts[i]));
        }
    }

    function _valueOf(AssetConfig storage c, uint256 amount) internal view returns (uint256) {
        (uint256 price, uint256 updatedAt) = c.oracle.latest();
        if (price == 0 || block.timestamp > updatedAt + c.maxOracleAge) revert StaleOracle();
        return amount * price / ORACLE_SCALE;
    }

    function _ltv(Loan storage l) internal view returns (uint256) {
        uint256 v = _value(l);
        return v == 0 ? type(uint256).max : l.debt * BPS / v;
    }

    /// The most a sale may raise so the loan ends at its target LTV:
    /// (debt - r) / (value - r) = target  =>  r = (debt - target x value) / (1 - target).
    function _toTarget(uint256 debt, uint256 value, uint16 targetBps) internal pure returns (uint256) {
        uint256 keep = value * targetBps / BPS;
        if (debt <= keep) return 0;
        return (debt - keep) * BPS / (BPS - targetBps);
    }

    function _debtNow(uint256 debt, uint16 rateBps, uint64 accruedAt) internal view returns (uint256) {
        return debt + debt * rateBps * (block.timestamp - accruedAt) / (BPS * YEAR);
    }

    function _accrue(Loan storage l) internal {
        l.debt = _debtNow(l.debt, l.rateBps, l.accruedAt);
        l.accruedAt = uint64(block.timestamp);
    }
}
