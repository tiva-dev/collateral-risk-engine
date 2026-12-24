// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";

import {IPriceOracle, ISwapAdapter} from "../Interfaces.sol";
import {LombardVault, IVaultMarket} from "./LombardVault.sol";
import {VaultFactory} from "./VaultFactory.sol";

/// @title Lombard Markets v2: loans against a borrower's own vault (test networks only)
/// @notice Founder decisions, 11 Dec 2026: borrowing starts from a vault, not a wallet. The
/// borrower sends tokens from anywhere (an exchange that does not lend, a wallet) to their vault;
/// the collateral is whatever listed tokens the vault holds (the native coin counting as the chain's
/// wrapped native token, 16 Dec 2026), valued live, and stays in the vault
/// (never pooled with other borrowers). The loan is paid to any address the borrower names,
/// such as an exchange deposit address.
///
/// Lombard's rights are those of v1, limited by code:
///   - the risk signer signs loan terms, withdrawals and level updates; it cannot move assets;
///   - levels move through the loan's life; looser apply at once, a tighter liquidation level
///     only after the offer's cure window; a margin call may follow the tighter call level;
///   - the keeper calls margins past the call level and liquidates only past the effective
///     liquidation level, after an unanswered call, or after maturity, selling only enough to
///     restore the target (all of the debt after maturity), through allow-listed adapters that
///     return at least the oracle value less the asset's slippage limit;
///   - proceeds pay the lender up to the debt; anything over goes back to the vault;
///   - no single key takes a vault's tokens or a lender's money: the keeper sells only at prices
///     set by someone else, and the risk signer moves levels only within LEVEL_RANGE of the loan's
///     own. The owner's lists (oracles, sale adapters) are trusted, so the owner is a multisig
///     behind a timelock.
/// One open loan (or pending request) per vault. Not audited. Not for real funds.
contract LombardMarketV2 is IVaultMarket, EIP712, ReentrancyGuard, Ownable2Step {
    using SafeERC20 for IERC20;

    uint256 internal constant BPS = 10_000;
    uint256 internal constant ORACLE_SCALE = 1e36;
    uint256 internal constant YEAR = 365 days;
    uint256 public constant APPROVAL_WINDOW = 24 hours;
    uint256 public constant MAX_ASSETS = 16;
    /// How far, in basis points, signed updates may take a loan's levels from those it opened with.
    uint256 public constant LEVEL_RANGE = 2000;
    /// An old price counts at this much of itself when a loan may be called or sold: the borrower has the
    /// benefit of the doubt on that asset, and the others can still be sold.
    uint256 public constant OLD_PRICE_BPS = 15_000;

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
        uint32 term;
        uint32 cureWindow;
        uint256 available;
    }

    struct Levels {
        uint16 callBps;
        uint16 liquidationBps;
        uint16 targetBps;
    }

    struct Loan {
        uint64 offerId;
        address vault;
        uint64 maturity;
        uint64 accruedAt;
        uint64 callDeadline;
        uint64 pendingFrom;
        uint16 rateBps;
        bool open;
        Levels levels;
        Levels pending;
        uint256 debt;
        address[] assets;           // the listed tokens of the vault that count for this loan
        uint256 principal;          // the part of ``debt`` that bears interest
        Levels opened;
    }

    struct Request {
        uint64 offerId;
        address vault;
        address receiver;
        uint64 createdAt;
        bool pending;
        Levels levels;
        uint256 amount;
        address[] assets;
    }

    /// ``portfolio`` = keccak256(abi.encode(vault, assets, amounts)): the vault and the least of
    /// each token it must hold when the loan opens (what Lombard priced).
    struct LoanTerms {
        address borrower;
        uint64 offerId;
        bytes32 portfolio;
        uint256 amount;
        uint16 maxLtvBps;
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

    VaultFactory public immutable factory;
    address public riskSigner;
    address public keeper;
    mapping(address => bool) public adapterAllowed;
    mapping(uint64 => bool) public usedNonce;
    mapping(address => mapping(address => AssetConfig)) internal _asset;
    mapping(uint64 => mapping(address => bool)) public offerAccepts;
    /// a vault's open loan (loan id + 1) or pending request (request id + 1); 0 = none
    mapping(address => uint256) public loanOf;
    mapping(address => uint256) public requestOf;
    /// lender or vault => loan token => what the token refused to deliver to it (an issuer's blocklist)
    mapping(address => mapping(address => uint256)) public owed;

    Offer[] internal _offers;
    Loan[] internal _loans;
    Request[] internal _requests;

    event AssetListed(address indexed asset, address indexed loanToken, address oracle);
    event OfferPosted(uint64 indexed offerId, address indexed lender, address loanToken, bool allAssets, bool automatic);
    event OfferFunded(uint64 indexed offerId, uint256 amount);
    event OfferWithdrawn(uint64 indexed offerId, uint256 amount);
    event OfferClosed(uint64 indexed offerId);
    event LoanRequested(uint256 indexed requestId, uint64 indexed offerId, address indexed vault, uint256 amount);
    event RequestCancelled(uint256 indexed requestId);
    event LoanOpened(uint256 indexed loanId, uint64 indexed offerId, address indexed vault, uint256 amount,
                     address receiver);
    event AssetIncluded(uint256 indexed loanId, address asset);
    event LevelsUpdated(uint256 indexed loanId, Levels levels, uint64 effectiveFrom);
    event MarginCall(uint256 indexed loanId, uint256 ltvBps, uint64 deadline);
    event MarginCallCleared(uint256 indexed loanId);
    event CollateralWithdrawn(uint256 indexed loanId, address asset, uint256 amount, address to);
    event Repaid(uint256 indexed loanId, address payer, uint256 amount, uint256 debtLeft);
    event Liquidated(uint256 indexed loanId, address asset, uint256 sold, uint256 proceeds, uint256 toLender,
                     uint256 toVault, uint256 debtLeft);
    event WrittenOff(uint256 indexed loanId, uint256 debt);
    event LoanClosed(uint256 indexed loanId);
    event LenderOwed(address indexed lender, address loanToken, uint256 amount);
    event LenderClaimed(address indexed lender, address loanToken, uint256 amount);
    event KeysSet(address riskSigner, address keeper);
    event AdapterSet(address adapter, bool allowed);

    error NotAllowed();
    error NotAVault();
    error VaultBusy();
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
    error Short(address asset);
    error SameKey();

    constructor(address owner_, address riskSigner_, address keeper_, VaultFactory factory_)
        EIP712("LombardMarket", "2") Ownable(owner_)
    {
        factory = factory_;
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

    function listAsset(address asset, address loanToken, IPriceOracle oracle, uint32 maxOracleAge,
                       uint16 maxSlippageBps, bool listed) external onlyOwner {
        if (maxSlippageBps >= BPS || asset == loanToken || address(oracle) == address(0)) revert NotAllowed();
        // a lending receipt (aUSDC) can be redeemed or borrowed against where it was issued: never collateral
        (bool ok, bytes memory out) = asset.staticcall(abi.encodeWithSignature("UNDERLYING_ASSET_ADDRESS()"));
        if (listed && ok && out.length == 32) revert NotAllowed();
        _asset[asset][loanToken] = AssetConfig(oracle, maxOracleAge, maxSlippageBps, listed);
        emit AssetListed(asset, loanToken, address(oracle));
    }

    // ------------------------------------------------------------------ lenders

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
            uint256 before = o.loanToken.balanceOf(address(this));
            o.loanToken.safeTransferFrom(msg.sender, address(this), amount);
            amount = o.loanToken.balanceOf(address(this)) - before;      // a token may take a fee on the way
        }
        o.available += amount;
        emit OfferFunded(offerId, amount);
    }

    function withdrawOffer(uint64 offerId, uint256 amount) external nonReentrant {
        Offer storage o = _offers[offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        if (amount > o.available) revert TooMuch();
        o.available -= amount;
        if (o.automatic) o.loanToken.safeTransfer(msg.sender, amount);
        emit OfferWithdrawn(offerId, amount);
    }

    function closeOffer(uint64 offerId) external nonReentrant {
        Offer storage o = _offers[offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        o.open = false;
        uint256 left = o.available;
        o.available = 0;
        if (o.automatic && left > 0) o.loanToken.safeTransfer(msg.sender, left);
        emit OfferClosed(offerId);
    }

    // ------------------------------------------------------------------ borrowers

    /// The vault's owner opts in to an offer with Lombard's signed terms for the vault. The vault
    /// must hold at least the amounts Lombard priced; the loan's value is what it holds now.
    /// Automatic offers pay ``receiver`` at once (any address: an exchange deposit address);
    /// approval offers hold the vault's tokens in place for up to 24 hours.
    function borrow(LoanTerms calldata t, bytes calldata sig, address vault, address[] calldata assets,
                    uint256[] calldata amounts, address receiver) external nonReentrant returns (uint256 id, bool opened)
    {
        if (!factory.isVault(vault)) revert NotAVault();
        // the owner, or the vault itself acting for its owner (a refinancing it runs in one transaction)
        address owner_ = LombardVault(payable(vault)).owner();
        if ((msg.sender != owner_ && msg.sender != vault) || t.borrower != owner_) revert NotAllowed();
        if (loanOf[vault] != 0 || requestOf[vault] != 0) revert VaultBusy();
        // flash-loaned money passing through the vault is not collateral
        if (msg.sender != vault && LombardVault(payable(vault)).refinancing()) revert VaultBusy();
        if (receiver == address(0) || t.amount == 0 || assets.length == 0 || assets.length > MAX_ASSETS
            || assets.length != amounts.length || keccak256(abi.encode(vault, assets, amounts)) != t.portfolio) {
            revert NotAllowed();
        }
        _useTerms(t, sig);
        Offer storage o = _offers[t.offerId];
        if (!o.open) revert Closed();
        if (t.amount > o.available) revert TooMuch();
        uint16 cap = (o.maxLtvBps == 0 || t.maxLtvBps < o.maxLtvBps) ? t.maxLtvBps : o.maxLtvBps;
        _checkLevels(t.levels, cap);
        uint256 value;
        for (uint256 i; i < assets.length; ++i) {
            for (uint256 j; j < i; ++j) if (assets[j] == assets[i]) revert NotAllowed();
            AssetConfig storage c = _asset[assets[i]][address(o.loanToken)];
            if (!c.listed || (!o.allAssets && !offerAccepts[t.offerId][assets[i]])) revert NotAccepted(assets[i]);
            uint256 held = _held(vault, assets[i]);
            if (held < amounts[i]) revert Short(assets[i]);
            value += _valueOf(c, held);
        }
        if (t.amount * BPS > value * cap) revert OverLtv();
        if (o.automatic) {
            o.available -= t.amount;
            id = _open(t.offerId, vault, t.amount, t.levels, assets);
            o.loanToken.safeTransfer(receiver, t.amount);
            emit LoanOpened(id, t.offerId, vault, t.amount, receiver);
            return (id, true);
        }
        id = _requests.length;
        Request storage r = _requests.push();
        (r.offerId, r.vault, r.receiver, r.createdAt, r.pending, r.levels, r.amount) =
            (t.offerId, vault, receiver, uint64(block.timestamp), true, t.levels, t.amount);
        r.assets = assets;
        requestOf[vault] = id + 1;
        emit LoanRequested(id, t.offerId, vault, t.amount);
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
        requestOf[r.vault] = 0;
        o.available -= r.amount;
        id = _open(r.offerId, r.vault, r.amount, r.levels, r.assets);
        // the tokens never left the vault; the loan must still be within the call level now
        if (_ltv(_loans[id], true) >= r.levels.callBps) revert OverLtv();
        o.loanToken.safeTransferFrom(msg.sender, r.receiver, r.amount);
        emit LoanOpened(id, r.offerId, r.vault, r.amount, r.receiver);
    }

    /// The borrower or the lender at any time; anyone after the approval window.
    function cancelRequest(uint256 requestId) external nonReentrant {
        Request storage r = _requests[requestId];
        if (!r.pending) revert Closed();
        bool byParty = msg.sender == LombardVault(payable(r.vault)).owner() || msg.sender == _offers[r.offerId].lender;
        if (!byParty && block.timestamp <= r.createdAt + APPROVAL_WINDOW) revert Pending();
        r.pending = false;
        requestOf[r.vault] = 0;
        emit RequestCancelled(requestId);
    }

    /// Deposits of a token the loan counts need no call: send it to the vault. The vault's owner adds
    /// another listed token to the loan here; nobody else can, because it can't leave after that. Its
    /// price must be fresh, or it would block the loan's own valuation.
    function includeAsset(uint256 loanId, address asset) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        Offer storage o = _offers[l.offerId];
        LombardVault v = LombardVault(payable(l.vault));
        if (v.owner() != msg.sender || v.refinancing()) revert NotAllowed();
        AssetConfig storage c = _asset[asset][address(o.loanToken)];
        if (!c.listed || (!o.allAssets && !offerAccepts[l.offerId][asset])) revert NotAccepted(asset);
        _valueOf(c, 1);
        if (_slot(l, asset) != l.assets.length) return;
        if (l.assets.length == MAX_ASSETS) revert TooMuch();
        l.assets.push(asset);
        emit AssetIncluded(loanId, asset);
        _clearCallIfCured(loanId, l);
    }

    /// A deposit answered a margin call: anyone may clear it once the loan is back within the call level.
    function refresh(uint256 loanId) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        _clearCallIfCured(loanId, l);
    }

    /// Collateral out while a loan is open: the owner, Lombard's signed check, and only to the
    /// vault's saved withdrawal addresses.
    function withdrawCollateral(uint256 loanId, address asset, uint256 amount, address to, uint16 maxLtvBps,
                                uint64 nonce, uint64 deadline, bytes calldata sig) external nonReentrant {
        Loan storage l = _loans[loanId];
        LombardVault v = LombardVault(payable(l.vault));
        if (!l.open || v.owner() != msg.sender || !v.withdrawalAddress(to)) revert NotAllowed();
        // Only the loan's own collateral: anything else in the vault leaves by the owner's own withdraw.
        if (_slot(l, asset) == l.assets.length) revert NotAllowed();
        if (block.timestamp > deadline) revert Expired();
        if (usedNonce[nonce]) revert NonceUsed();
        bytes32 h = _hashTypedDataV4(keccak256(abi.encode(WITHDRAWAL_TYPEHASH, loanId, asset, amount, maxLtvBps, nonce,
                                                          deadline)));
        if (ECDSA.recover(h, sig) != riskSigner) revert BadSignature();
        usedNonce[nonce] = true;
        v.release(asset, amount, to);
        if (maxLtvBps >= _effective(l).callBps || _owed(l) * BPS > _value(l, true) * maxLtvBps) revert OverLtv();
        emit CollateralWithdrawn(loanId, asset, amount, to);
    }

    function repay(uint256 loanId, uint256 amount) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        if (amount == 0) revert NotAllowed();
        _accrue(l);
        if (amount > l.debt) amount = l.debt;
        Offer storage o = _offers[l.offerId];
        uint256 before = o.loanToken.balanceOf(address(this));
        o.loanToken.safeTransferFrom(msg.sender, address(this), amount);
        amount = o.loanToken.balanceOf(address(this)) - before;          // only what arrived pays the debt
        _reduce(l, amount);
        _deliver(o.lender, o.loanToken, amount);
        emit Repaid(loanId, msg.sender, amount, l.debt);
        if (l.debt == 0) _close(loanId, l);
        else _clearCallIfCured(loanId, l);
    }

    /// Money a token refused to deliver to a lender or a vault. Anyone may send it on, only to them.
    function claim(address lender, IERC20 loanToken) external nonReentrant {
        uint256 amount = owed[lender][address(loanToken)];
        if (amount == 0) revert TooMuch();
        owed[lender][address(loanToken)] = 0;
        loanToken.safeTransfer(lender, amount);
        emit LenderClaimed(lender, address(loanToken), amount);
    }

    /// The lender gives up what is left (collateral sold out, or an agreement): the loan closes and the
    /// vault is free.
    function writeOff(uint256 loanId) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open || _offers[l.offerId].lender != msg.sender) revert NotAllowed();
        _accrue(l);
        emit WrittenOff(loanId, l.debt);
        _reduce(l, l.debt);
        _close(loanId, l);
    }

    // ------------------------------------------------------------------ Lombard's risk engine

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
        if (_far(lv.callBps, l.opened.callBps) || _far(lv.liquidationBps, l.opened.liquidationBps)
            || _far(lv.targetBps, l.opened.targetBps)) revert BadLevels();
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

    function marginCall(uint256 loanId) external nonReentrant {
        if (msg.sender != keeper) revert NotAllowed();
        Loan storage l = _loans[loanId];
        if (!l.open || l.callDeadline != 0) revert NotAllowed();
        uint256 ltv = _ltv(l, false);
        Levels memory lv = _effective(l);
        uint16 callAt = l.pendingFrom != 0 && l.pending.callBps < lv.callBps ? l.pending.callBps : lv.callBps;
        if (ltv <= callAt) revert NotLiquidatable();
        l.callDeadline = uint64(block.timestamp) + _offers[l.offerId].cureWindow;
        emit MarginCall(loanId, ltv, l.callDeadline);
    }

    function liquidate(uint256 loanId, address asset, uint256 amount, ISwapAdapter adapter, bytes calldata data)
        external nonReentrant
    {
        if (msg.sender != keeper || !adapterAllowed[address(adapter)]) revert NotAllowed();
        Loan storage l = _loans[loanId];
        if (!l.open || amount == 0 || _slot(l, asset) == l.assets.length) revert NotAllowed();
        if (amount > _held(l.vault, asset)) revert TooMuch();
        _accrue(l);
        Levels memory lv = _effective(l);
        bool matured = block.timestamp > l.maturity;
        // after maturity the loan is due whatever its LTV: one asset's stopped price can't hold up the rest
        uint256 ltv = matured ? 0 : _ltv(l, false);
        bool calledOut = l.callDeadline != 0 && block.timestamp >= l.callDeadline && ltv > lv.callBps;
        if (ltv <= lv.liquidationBps && !calledOut && !matured) revert NotLiquidatable();
        Offer storage o = _offers[l.offerId];
        AssetConfig storage c = _asset[asset][address(o.loanToken)];
        _notSetBy(c.oracle, msg.sender);
        uint256 worth = _valueOf(c, amount);                      // a fresh price: this asset is being sold
        uint256 floor = worth * (BPS - c.maxSlippageBps) / BPS;
        // no more than the target needs, at the oracle's price; after maturity, enough to clear the debt
        // even at the floor
        uint256 maxRaise = matured ? l.debt : _toTarget(l.debt, _value(l, false), lv.targetBps);
        if ((matured ? floor : worth) > maxRaise + maxRaise / 1000 + 1) revert TooMuch();
        uint256 before = o.loanToken.balanceOf(address(this));
        uint256 unsold = IERC20(asset).balanceOf(address(this));
        LombardVault(payable(l.vault)).release(asset, amount, address(adapter));
        adapter.sell(asset, address(o.loanToken), amount, floor, address(this), data);
        uint256 proceeds = o.loanToken.balanceOf(address(this)) - before;
        if (proceeds < floor) revert TooMuch();
        unsold = IERC20(asset).balanceOf(address(this)) - unsold;     // a shallow pool gave some back
        if (unsold > 0) IERC20(asset).safeTransfer(l.vault, unsold);
        uint256 toLender = proceeds < l.debt ? proceeds : l.debt;
        uint256 toVault = proceeds - toLender;
        _reduce(l, toLender);
        _deliver(o.lender, o.loanToken, toLender);
        _deliver(l.vault, o.loanToken, toVault);
        emit Liquidated(loanId, asset, amount, proceeds, toLender, toVault, l.debt);
        if (l.debt == 0) _close(loanId, l);
        else _clearCallIfCured(loanId, l);
    }

    // ------------------------------------------------------------------ the vault's question

    /// Whether the vault's owner must not move ``token`` now: it counts for the vault's open loan,
    /// or the vault has a pending request.
    function pledged(address vault, address token) external view returns (bool) {
        uint256 r = requestOf[vault];
        if (r != 0) {
            Request storage q = _requests[r - 1];
            for (uint256 i; i < q.assets.length; ++i) if (q.assets[i] == token) return true;
        }
        uint256 id = loanOf[vault];
        if (id == 0) return false;
        Loan storage l = _loans[id - 1];
        return _slot(l, token) != l.assets.length;
    }

    /// What the vault may not lose: the assets of its open loan or pending request, and what it holds of them.
    function pledge(address vault) external view returns (address[] memory assets, uint256[] memory held) {
        if (loanOf[vault] != 0) assets = _loans[loanOf[vault] - 1].assets;
        else if (requestOf[vault] != 0) assets = _requests[requestOf[vault] - 1].assets;
        held = new uint256[](assets.length);
        for (uint256 i; i < assets.length; ++i) held[i] = _held(vault, assets[i]);
    }

    /// The vault has an open loan or a pending request.
    function busy(address vault) external view returns (bool) {
        return loanOf[vault] != 0 || requestOf[vault] != 0;
    }

    // ------------------------------------------------------------------ views

    function offer(uint64 id) external view returns (Offer memory) { return _offers[id]; }
    function request(uint256 id) external view returns (Request memory) { return _requests[id]; }
    function assetConfig(address a, address loanToken) external view returns (AssetConfig memory) { return _asset[a][loanToken]; }

    function loan(uint256 id) external view returns (Loan memory l) {
        l = _loans[id];
        if (l.open) l.debt += _interest(l.principal, l.rateBps, l.accruedAt);
    }

    /// A loan's collateral: the vault's balance of each token the loan counts.
    function collateral(uint256 id) external view returns (address[] memory assets, uint256[] memory amounts) {
        Loan storage l = _loans[id];
        assets = l.assets;
        amounts = new uint256[](assets.length);
        for (uint256 i; i < assets.length; ++i) amounts[i] = _held(l.vault, assets[i]);
    }

    function levelsNow(uint256 id) external view returns (Levels memory) { return _effective(_loans[id]); }

    /// The loan's LTV on fresh prices (reverts if one is old).
    function ltvBps(uint256 id) external view returns (uint256) { return _ltvNow(id, true); }

    /// The LTV calls and sales go by: an old price counts at OLD_PRICE_BPS of itself.
    function callLtvBps(uint256 id) external view returns (uint256) { return _ltvNow(id, false); }

    function _ltvNow(uint256 id, bool strict) internal view returns (uint256) {
        Loan storage l = _loans[id];
        uint256 v = _value(l, strict);
        return v == 0 ? type(uint256).max : _owed(l) * BPS / v;
    }

    function portfolioHash(address vault, address[] calldata assets, uint256[] calldata amounts)
        external pure returns (bytes32)
    {
        return keccak256(abi.encode(vault, assets, amounts));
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

    function _checkLevels(Levels calldata lv, uint16 cap) internal pure {
        if (!(lv.targetBps < lv.callBps && lv.callBps < lv.liquidationBps && lv.liquidationBps < BPS)
            || (cap != 0 && cap >= lv.callBps)) revert BadLevels();
    }

    function _open(uint64 offerId, address vault, uint256 amount, Levels memory lv, address[] memory assets)
        internal returns (uint256 id)
    {
        Offer storage o = _offers[offerId];
        id = _loans.length;
        Loan storage l = _loans.push();
        l.offerId = offerId;
        l.vault = vault;
        l.maturity = uint64(block.timestamp) + o.term;
        l.accruedAt = uint64(block.timestamp);
        l.rateBps = o.rateBps;
        l.open = true;
        l.levels = lv;
        (l.debt, l.principal) = (amount, amount);
        l.opened = lv;
        l.assets = assets;
        loanOf[vault] = id + 1;
    }

    function _close(uint256 loanId, Loan storage l) internal {
        l.open = false;
        l.callDeadline = 0;
        loanOf[l.vault] = 0;
        emit LoanClosed(loanId);
    }

    /// On an old price nothing is cleared and nothing fails: a repayment always goes through, and anyone
    /// may ``refresh`` once the price is back.
    function _clearCallIfCured(uint256 loanId, Loan storage l) internal {
        if (l.callDeadline == 0) return;
        uint16 callAt = _effective(l).callBps;
        if (l.pendingFrom != 0 && l.pending.callBps < callAt) callAt = l.pending.callBps;     // the level a call may use
        if (_priced(l) && _ltv(l, true) <= callAt) {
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

    /// ``strict``: every price must be fresh (new loans, withdrawals, clearing a call). Otherwise an old price
    /// counts at OLD_PRICE_BPS of itself, so one stopped feed can't hold up a call or the sale of the rest.
    /// A price of zero says nothing: it stops the sale until the owner takes the asset off the list, and
    /// from then on it counts for nothing.
    function _value(Loan storage l, bool strict) internal view returns (uint256 v) {
        address lt = address(_offers[l.offerId].loanToken);
        for (uint256 i; i < l.assets.length; ++i) {
            uint256 held = _held(l.vault, l.assets[i]);
            if (held == 0) continue;
            AssetConfig storage c = _asset[l.assets[i]][lt];
            (uint256 price, uint256 updatedAt) = c.oracle.latest();
            bool old = price == 0 || block.timestamp > updatedAt + c.maxOracleAge;
            if (old && (strict || (price == 0 && c.listed))) revert StaleOracle();
            v += held * price / ORACLE_SCALE * (old ? OLD_PRICE_BPS : BPS) / BPS;
        }
    }

    /// The key that sells may not be the key that set the price (PushOracle, StockPriceFeed: ``updater``).
    function _notSetBy(IPriceOracle oracle, address seller) internal view {
        (bool ok, bytes memory out) = address(oracle).staticcall(abi.encodeWithSignature("updater()"));
        if (ok && out.length == 32 && abi.decode(out, (address)) == seller) revert SameKey();
    }

    function _far(uint16 a, uint16 b) internal pure returns (bool) {
        return a > b ? a - b > LEVEL_RANGE : b - a > LEVEL_RANGE;
    }

    /// What the vault holds of ``asset``: its token balance and, for the chain's wrapped native token,
    /// the native coin it holds unwrapped too (an exchange sent ETH; it counts as WETH).
    function _held(address vault, address asset) internal view returns (uint256 h) {
        h = IERC20(asset).balanceOf(vault);
        if (asset == factory.wrappedNative()) h += vault.balance;
    }

    function _valueOf(AssetConfig storage c, uint256 amount) internal view returns (uint256) {
        (uint256 price, uint256 updatedAt) = c.oracle.latest();
        if (price == 0 || block.timestamp > updatedAt + c.maxOracleAge) revert StaleOracle();
        return amount * price / ORACLE_SCALE;
    }

    /// Every asset the vault holds for the loan has a fresh price.
    function _priced(Loan storage l) internal view returns (bool) {
        address lt = address(_offers[l.offerId].loanToken);
        for (uint256 i; i < l.assets.length; ++i) {
            AssetConfig storage c = _asset[l.assets[i]][lt];
            (uint256 price, uint256 updatedAt) = c.oracle.latest();
            if ((price == 0 || block.timestamp > updatedAt + c.maxOracleAge) && _held(l.vault, l.assets[i]) > 0) return false;
        }
        return true;
    }

    /// Pays a lender or a vault. If the token refuses (its issuer blocked them), the money waits here for
    /// them instead of trapping the other side.
    function _deliver(address lender, IERC20 token, uint256 amount) internal {
        if (amount == 0) return;
        (bool ok, bytes memory out) = address(token).call(abi.encodeCall(IERC20.transfer, (lender, amount)));
        if (ok && (out.length == 0 ? address(token).code.length != 0 : abi.decode(out, (bool)))) return;
        owed[lender][address(token)] += amount;
        emit LenderOwed(lender, address(token), amount);
    }

    function _ltv(Loan storage l, bool strict) internal view returns (uint256) {
        uint256 v = _value(l, strict);
        return v == 0 ? type(uint256).max : _owed(l) * BPS / v;
    }

    function _toTarget(uint256 debt, uint256 value, uint16 targetBps) internal pure returns (uint256) {
        uint256 keep = value * targetBps / BPS;
        if (debt <= keep) return 0;
        return (debt - keep) * BPS / (BPS - targetBps);
    }

    /// Simple interest on the principal alone, however often the loan is touched.
    function _interest(uint256 principal, uint16 rateBps, uint64 from) internal view returns (uint256) {
        return principal * rateBps * (block.timestamp - from) / (BPS * YEAR);
    }

    /// What is owed now. Interest is only written down when money moves, so looking at a loan, calling its
    /// margin or refreshing it never costs the lender a fraction.
    function _owed(Loan storage l) internal view returns (uint256) {
        return l.debt + _interest(l.principal, l.rateBps, l.accruedAt);
    }

    function _accrue(Loan storage l) internal {
        l.debt = _owed(l);
        l.accruedAt = uint64(block.timestamp);
    }

    /// A payment covers interest first, then principal.
    function _reduce(Loan storage l, uint256 amount) internal {
        l.debt -= amount;
        if (l.principal > l.debt) l.principal = l.debt;
    }
}
