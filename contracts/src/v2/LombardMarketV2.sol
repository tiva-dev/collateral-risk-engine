// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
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
///   - no single key takes a vault's tokens or a lender's money: the keeper calls and sells only at prices
///     set by someone else; the risk signer's terms, withdrawals and levels all stay within the ceiling the owner
///     set for each asset (75% unless set) and the lender's own, and levels move only within LEVEL_RANGE of
///     the loan's own. A signer's mistake or theft can still lend up to those ceilings. The owner's lists (oracles, sale adapters) are trusted, so the owner is a multisig
///     behind a timelock.
/// One open loan (or pending request) per vault. Not audited. Not for real funds.
contract LombardMarketV2 is IVaultMarket, ReentrancyGuard, Ownable2Step {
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
    /// The most a loan may be of an asset's value when it opens and after any withdrawal, whatever Lombard's risk
    /// key signs, unless the owner set another ceiling for the asset.
    uint16 public constant DEFAULT_MAX_LTV_BPS = 7_500;
    uint16 public constant HIGHEST_MAX_LTV_BPS = 9_000;
    /// An unanswered margin call lets the keeper sell for this long after its deadline. Then it must call again.
    uint256 public constant CALL_LIFE = 5 days;
    /// This long after maturity the lender may sell too, under the same rules as the keeper.
    uint256 public constant LENDER_SALE_AFTER = 7 days;
    /// The furthest ahead a deadline signed by Lombard may be.
    uint256 public constant SIGNATURE_LIFE = 1 hours;

    struct AssetConfig {
        IPriceOracle oracle;        // price of the asset in the loan token, scaled 1e36
        uint32 maxOracleAge;
        uint16 maxSlippageBps;
        bool listed;
        uint16 maxLtvBps;           // 0: DEFAULT_MAX_LTV_BPS
        uint256 lastPrice;          // the last fresh price a loan or withdrawal here was measured at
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
        uint64 levelsSignedTo;      // the last level update's deadline: an older one can't follow it
        uint64 withdrawals;         // each approval of a withdrawal is for the next one: it was judged on what the last left
        uint64 pendingSigner;       // which of the signers, by number, signed ``pending``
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
        address borrower;           // the vault's owner when it asked
        uint16 maxLtvBps;           // what Lombard signed: the approval keeps to it too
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
        "Withdrawal(uint256 loanId,address asset,uint256 amount,uint16 maxLtvBps,uint64 count,uint64 nonce,uint64 deadline)");

    VaultFactory public immutable factory;
    address public riskSigner;
    uint64 public signerNumber;     // tighter levels that still waited when their signer was replaced never take effect
    mapping(uint64 => uint64) public replacedAt;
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
    event MaxLtvSet(address indexed asset, address indexed loanToken, uint16 maxLtvBps);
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
        Ownable(owner_)
    {
        factory = factory_;
        _setKeys(riskSigner_, keeper_);
    }

    // ------------------------------------------------------------------ configuration (owner)

    function setKeys(address riskSigner_, address keeper_) external onlyOwner { _setKeys(riskSigner_, keeper_); }

    function _setKeys(address riskSigner_, address keeper_) internal {
        if (riskSigner_ == address(0) || keeper_ == address(0) || riskSigner_ == keeper_) revert NotAllowed();
        if (riskSigner != address(0) && riskSigner_ != riskSigner) replacedAt[signerNumber++] = uint64(block.timestamp);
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
        (bool ok, bytes memory out) = asset.staticcall{gas: 100_000}(abi.encodeWithSignature("UNDERLYING_ASSET_ADDRESS()"));
        if (listed && ok && out.length == 32) revert NotAllowed();
        AssetConfig storage c = _asset[asset][loanToken];
        (c.oracle, c.maxOracleAge, c.maxSlippageBps, c.listed) = (oracle, maxOracleAge, maxSlippageBps, listed);
        emit AssetListed(asset, loanToken, address(oracle));
    }

    /// The asset's own ceiling (see DEFAULT_MAX_LTV_BPS). 0: the default.
    function setMaxLtv(address asset, address loanToken, uint16 maxLtvBps) external onlyOwner {
        if (maxLtvBps > HIGHEST_MAX_LTV_BPS) revert NotAllowed();
        _asset[asset][loanToken].maxLtvBps = maxLtvBps;
        emit MaxLtvSet(asset, loanToken, maxLtvBps);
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
    /// must hold at least the amounts Lombard priced, and the loan is measured against those.
    /// Automatic offers pay ``receiver`` at once (any address: an exchange deposit address);
    /// approval offers hold the vault's tokens in place for up to 24 hours.
    function borrow(LoanTerms calldata t, bytes calldata sig, address vault, address[] calldata assets,
                    uint256[] calldata amounts, address receiver) external nonReentrant returns (uint256 id, bool opened)
    {
        if (!factory.isVault(vault)) revert NotAVault();
        // the owner, or the vault itself acting for its owner (a refinancing it runs in one transaction)
        address owner_ = LombardVault(payable(vault)).owner();
        if ((msg.sender != owner_ && msg.sender != vault) || t.borrower != owner_) revert NotAllowed();
        if (address(LombardVault(payable(vault)).market()) != address(this)) revert NotAVault();   // it obeys another market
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
        for (uint256 i; i < assets.length; ++i) {
            for (uint256 j; j < i; ++j) if (assets[j] == assets[i]) revert NotAllowed();
            _accepted(t.offerId, o, assets[i]);
            if (amounts[i] == 0 || _held(vault, assets[i]) < amounts[i]) revert Short(assets[i]);
        }
        _within(address(o.loanToken), assets, amounts, t.amount, cap);
        _sellable(assets, address(o.loanToken), t.levels.liquidationBps);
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
        (r.borrower, r.maxLtvBps) = (owner_, cap);
        requestOf[vault] = id + 1;
        emit LoanRequested(id, t.offerId, vault, t.amount);
        return (id, false);
    }

    function approveRequest(uint256 requestId) external nonReentrant returns (uint256 id) {
        Request storage r = _requests[requestId];
        Offer storage o = _offers[r.offerId];
        if (o.lender != msg.sender) revert NotAllowed();
        if (!r.pending) revert Closed();
        // a vault that changed hands since: its new owner asked for nothing
        if (block.timestamp > r.createdAt + APPROVAL_WINDOW || LombardVault(payable(r.vault)).owner() != r.borrower) {
            revert Expired();
        }
        if (r.amount > o.available) revert TooMuch();
        r.pending = false;
        requestOf[r.vault] = 0;
        o.available -= r.amount;
        id = _open(r.offerId, r.vault, r.amount, r.levels, r.assets);
        // the tokens never left the vault; the loan must still be within every ceiling now
        _withinNow(_loans[id], r.maxLtvBps);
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
    /// another listed token to the loan here; nobody else can, because it can't leave after that. The vault
    /// must hold some, at a fresh price, and it must be as good as what the loan has: sellable at the loan's
    /// liquidation level, with a ceiling no lower than the lowest of the others.
    function includeAsset(uint256 loanId, address asset) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        Offer storage o = _offers[l.offerId];
        LombardVault v = LombardVault(payable(l.vault));
        if (v.owner() != msg.sender || v.refinancing()) revert NotAllowed();
        if (_slot(l, asset) != l.assets.length) return;
        if (l.assets.length == MAX_ASSETS) revert TooMuch();
        AssetConfig storage c = _accepted(l.offerId, o, asset);
        uint256 lowest = BPS;
        for (uint256 i; i < l.assets.length; ++i) {
            uint256 x = _ceiling(_asset[l.assets[i]][address(o.loanToken)]);
            if (x < lowest) lowest = x;
        }
        if (_valueOf(c, _held(l.vault, asset)) == 0 || _ceiling(c) < lowest) revert NotAccepted(asset);
        l.assets.push(asset);
        _sellable(l.assets, address(o.loanToken), _effective(l).liquidationBps);
        _notPricedBy(l, keeper);
        emit AssetIncluded(loanId, asset);
        _clearCallIfCured(loanId, l);
    }

    /// A deposit answered a margin call: anyone may clear it once the loan is back within the call level.
    function refresh(uint256 loanId) external nonReentrant {
        Loan storage l = _loans[loanId];
        if (!l.open) revert Closed();
        _keepPrices(l);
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
        _useSignature(keccak256(abi.encode(WITHDRAWAL_TYPEHASH, loanId, asset, amount, maxLtvBps, l.withdrawals++, nonce, deadline)),
                      nonce, deadline, sig);
        v.release(asset, amount, to);
        if (maxLtvBps >= _effective(l).callBps) revert OverLtv();
        _withinNow(l, maxLtvBps);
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
        _settle(loanId, l);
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
        _useSignature(keccak256(abi.encode(LEVEL_UPDATE_TYPEHASH, loanId, _hashLevels(lv), nonce, deadline)),
                      nonce, deadline, sig);
        // in the order they were signed; a tighter one that waits takes effect on its own date before another can
        if (deadline <= l.levelsSignedTo) revert Expired();
        l.levelsSignedTo = deadline;
        if (!_pendingCounts(l)) l.pendingFrom = 0;
        if (l.pendingFrom != 0 && block.timestamp < l.pendingFrom && (lv.liquidationBps < l.pending.liquidationBps
            || lv.callBps < l.pending.callBps || lv.targetBps < l.pending.targetBps)) revert Pending();
        _checkLevels(lv, 0);
        _sellable(l.assets, address(_offers[l.offerId].loanToken), lv.liquidationBps);
        if (_far(lv.callBps, l.opened.callBps) || _far(lv.liquidationBps, l.opened.liquidationBps)
            || _far(lv.targetBps, l.opened.targetBps)) revert BadLevels();
        Levels memory now_ = _effective(l);
        l.levels = now_;
        if (lv.liquidationBps < now_.liquidationBps || lv.callBps < now_.callBps || lv.targetBps < now_.targetBps) {
            (l.pending, l.pendingSigner) = (lv, signerNumber);
            if (block.timestamp >= l.pendingFrom) l.pendingFrom = uint64(block.timestamp) + _offers[l.offerId].cureWindow;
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
        if (!l.open || (l.callDeadline != 0 && block.timestamp <= l.callDeadline + CALL_LIFE)) revert NotAllowed();
        _notPricedBy(l, msg.sender);
        _keepPrices(l);
        uint256 ltv = _ltv(l, false);
        if (ltv <= _callAt(l)) revert NotLiquidatable();
        l.callDeadline = uint64(block.timestamp) + _offers[l.offerId].cureWindow;
        emit MarginCall(loanId, ltv, l.callDeadline);
    }

    function liquidate(uint256 loanId, address asset, uint256 amount, ISwapAdapter adapter, bytes calldata data)
        external nonReentrant
    {
        if (!adapterAllowed[address(adapter)]) revert NotAllowed();
        Loan storage l = _loans[loanId];
        Offer storage o = _offers[l.offerId];
        if (msg.sender != keeper && (msg.sender != o.lender || block.timestamp <= l.maturity + LENDER_SALE_AFTER)) {
            revert NotAllowed();
        }
        if (!l.open || amount == 0 || _slot(l, asset) == l.assets.length) revert NotAllowed();
        if (amount > _held(l.vault, asset)) revert TooMuch();
        _accrue(l);
        Levels memory lv = _effective(l);
        bool matured = block.timestamp > l.maturity;
        // after maturity the loan is due whatever its LTV: one asset's stopped price can't hold up the rest
        uint256 ltv = matured ? 0 : _ltv(l, false);
        bool calledOut = l.callDeadline != 0 && block.timestamp >= l.callDeadline
            && block.timestamp <= l.callDeadline + CALL_LIFE && ltv > lv.callBps;
        if (ltv <= lv.liquidationBps && !calledOut && !matured) revert NotLiquidatable();
        AssetConfig storage c = _asset[asset][address(o.loanToken)];
        if (msg.sender == keeper) _notPricedBy(l, msg.sender);
        // a lender may be anyone: it never sells at a price someone pushes (after maturity no other price matters)
        else if (_pushed(c)) revert SameKey();
        uint256 worth = _valueOf(c, amount);                      // a fresh price: this asset is being sold
        uint256 floor = worth * (BPS - c.maxSlippageBps) / BPS;
        // no more than the target needs, at the oracle's price; after maturity, enough to clear the debt
        // even at the floor
        uint256 maxRaise = matured ? l.debt : _toTarget(l.debt, _value(l), lv.targetBps);
        // (the smallest unit of a token can always be sold: what it brings over the debt goes to the vault)
        if (amount > 1 && (matured ? floor : worth) > maxRaise + maxRaise / 1000 + 1) revert TooMuch();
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
        _settle(loanId, l);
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
        held = _holdings(vault, assets);
    }

    /// The vault has an open loan or a pending request.
    function busy(address vault) external view returns (bool) {
        return loanOf[vault] != 0 || requestOf[vault] != 0;
    }

    // ------------------------------------------------------------------ views

    function offer(uint64 id) external view returns (Offer memory) { return _offers[id]; }
    function request(uint256 id) external view returns (Request memory) { return _requests[id]; }
    function assetConfig(address a, address loanToken) external view returns (AssetConfig memory) { return _asset[a][loanToken]; }

    function loanCount() external view returns (uint256) { return _loans.length; }
    function offerCount() external view returns (uint256) { return _offers.length; }
    function requestCount() external view returns (uint256) { return _requests.length; }

    function loan(uint256 id) external view returns (Loan memory l) {
        l = _loans[id];
        if (l.open) l.debt += _interest(l.principal, l.rateBps, l.accruedAt);
        if (!_pendingCounts(_loans[id])) l.pendingFrom = 0;
    }

    /// A loan's collateral: the vault's balance of each token the loan counts.
    function collateral(uint256 id) external view returns (address[] memory assets, uint256[] memory amounts) {
        Loan storage l = _loans[id];
        assets = l.assets;
        amounts = _holdings(l.vault, assets);
    }

    function levelsNow(uint256 id) external view returns (Levels memory) { return _effective(_loans[id]); }

    /// The loan's LTV on fresh prices (reverts if one is old).
    function ltvBps(uint256 id) external view returns (uint256) { return _ltvNow(id, true); }

    /// The LTV calls and sales go by: an old price counts at OLD_PRICE_BPS of itself.
    function callLtvBps(uint256 id) external view returns (uint256) { return _ltvNow(id, false); }

    function _ltvNow(uint256 id, bool strict) internal view returns (uint256) {
        Loan storage l = _loans[id];
        return _ltv(l, strict);
    }

    function portfolioHash(address vault, address[] calldata assets, uint256[] calldata amounts)
        external pure returns (bytes32)
    {
        return keccak256(abi.encode(vault, assets, amounts));
    }

    /// EIP-712, for this chain and this contract.
    function domainSeparator() public view returns (bytes32) {
        return keccak256(abi.encode(
            keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
            keccak256("LombardMarket"), keccak256("2"), block.chainid, address(this)));
    }

    // ------------------------------------------------------------------ internals

    function _useTerms(LoanTerms calldata t, bytes calldata sig) internal {
        _useSignature(keccak256(abi.encode(LOAN_TERMS_TYPEHASH, t.borrower, t.offerId, t.portfolio, t.amount,
                                           t.maxLtvBps, _hashLevels(t.levels), t.nonce, t.deadline)),
                      t.nonce, t.deadline, sig);
    }

    /// Lombard's signature on a message: in time, once, and from the risk signer.
    function _useSignature(bytes32 structHash, uint64 nonce, uint64 deadline, bytes calldata sig) internal {
        if (block.timestamp > deadline || deadline > block.timestamp + SIGNATURE_LIFE) revert Expired();
        if (usedNonce[nonce]) revert NonceUsed();
        if (ECDSA.recover(keccak256(abi.encodePacked("\x19\x01", domainSeparator(), structHash)), sig) != riskSigner) revert BadSignature();
        usedNonce[nonce] = true;
    }

    /// The asset's configuration, if it is listed and the offer takes it.
    function _accepted(uint64 offerId, Offer storage o, address asset) internal view returns (AssetConfig storage c) {
        c = _asset[asset][address(o.loanToken)];
        if (!c.listed || (!o.allAssets && !offerAccepts[offerId][asset])) revert NotAccepted(asset);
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
        _notPricedBy(l, keeper);                        // or nobody could ever call or sell it
        loanOf[vault] = id + 1;
    }

    function _close(uint256 loanId, Loan storage l) internal {
        l.open = false;
        l.callDeadline = 0;
        loanOf[l.vault] = 0;
        emit LoanClosed(loanId);
    }

    /// After a payment: the loan closes if nothing is owed, or its margin call may be answered.
    function _settle(uint256 loanId, Loan storage l) internal {
        if (l.debt == 0) _close(loanId, l);
        else _clearCallIfCured(loanId, l);
    }

    /// The level a margin call goes by: the loan's own, or a tighter one already signed and pending.
    function _callAt(Loan storage l) internal view returns (uint16 callAt) {
        callAt = _effective(l).callBps;
        if (_pendingCounts(l) && l.pending.callBps < callAt) callAt = l.pending.callBps;
    }

    /// On an old price nothing is cleared and nothing fails: a repayment always goes through, and anyone
    /// may ``refresh`` once the price is back.
    function _clearCallIfCured(uint256 loanId, Loan storage l) internal {
        if (l.callDeadline == 0) return;
        (uint256 v,, bool fresh) = _values(l);
        if (fresh && _owed(l) * BPS <= v * _callAt(l)) {
            l.callDeadline = 0;
            emit MarginCallCleared(loanId);
        }
    }

    function _effective(Loan storage l) internal view returns (Levels memory) {
        if (_pendingCounts(l) && block.timestamp >= l.pendingFrom) return l.pending;
        return l.levels;
    }

    /// There are tighter levels, waiting or in effect. Not ones that still waited when the key that signed them was
    /// replaced, however often it has been since.
    function _pendingCounts(Loan storage l) internal view returns (bool) {
        return l.pendingFrom != 0 && (l.pendingSigner == signerNumber || l.pendingFrom <= replacedAt[l.pendingSigner]);
    }

    function _slot(Loan storage l, address a) internal view returns (uint256 i) {
        for (; i < l.assets.length; ++i) if (l.assets[i] == a) return i;
    }

    /// The price now, or a refusal: zero, old, or an oracle that fails.
    function _price(AssetConfig storage c) internal view returns (uint256 price, bool fresh) {
        (bool ok, bytes memory out) = address(c.oracle).staticcall(abi.encodeCall(IPriceOracle.latest, ()));
        if (!ok || out.length < 64) return (0, false);
        uint256 updatedAt;
        (price, updatedAt) = abi.decode(out, (uint256, uint256));
        fresh = price != 0 && updatedAt <= block.timestamp && updatedAt + c.maxOracleAge >= block.timestamp;
    }

    /// What the loan's assets are worth, two ways.
    /// ``value`` counts fresh prices only (new loans, withdrawals, clearing a call), and ``fresh`` is false if
    /// a listed asset has none.
    /// ``callValue`` is what calls and sales go by: an old price counts at OLD_PRICE_BPS of itself, and if the
    /// feed gives nothing at all, of the last price used here, so one stopped feed can't hold up a call or
    /// the sale of the rest. Taking the asset off the list ends that: from then on it counts at the price its
    /// feed still gives, or for nothing.
    function _values(Loan storage l) internal view returns (uint256 value, uint256 callValue, bool fresh) {
        address lt = address(_offers[l.offerId].loanToken);
        fresh = true;
        for (uint256 i; i < l.assets.length; ++i) {
            uint256 held = _held(l.vault, l.assets[i]);
            if (held == 0) continue;
            AssetConfig storage c = _asset[l.assets[i]][lt];
            (uint256 price, bool now_) = _price(c);
            if (now_) value += held * price / ORACLE_SCALE;
            else if (c.listed) {
                fresh = false;
                price = (price == 0 ? c.lastPrice : price) * OLD_PRICE_BPS / BPS;
            }
            callValue += held * price / ORACLE_SCALE;
        }
    }

    function _value(Loan storage l) internal view returns (uint256 callValue) {
        (, callValue,) = _values(l);
    }

    /// A sale at the liquidation level still covers the debt at the lowest price it may bring.
    function _sellable(address[] memory assets, address loanToken, uint256 liquidationBps) internal view {
        for (uint256 i; i < assets.length; ++i) {
            if (liquidationBps + _asset[assets[i]][loanToken].maxSlippageBps >= BPS) revert BadLevels();
        }
    }

    /// Neither Lombard's signature nor a lender's approval takes a loan past these: ``cap`` over the whole
    /// value, and each asset's own ceiling.
    function _within(address loanToken, address[] memory assets, uint256[] memory amounts, uint256 debt, uint256 cap)
        internal
    {
        uint256 value;
        uint256 room;
        for (uint256 i; i < assets.length; ++i) {
            AssetConfig storage c = _asset[assets[i]][loanToken];
            if (amounts[i] == 0 || !c.listed) continue;
            uint256 worth = _valueOf(c, amounts[i]);
            value += worth;
            room += worth * _ceiling(c);
        }
        if (debt * BPS > value * cap || debt * BPS > room) revert OverLtv();
    }

    function _ceiling(AssetConfig storage c) internal view returns (uint256) {
        return c.maxLtvBps == 0 ? DEFAULT_MAX_LTV_BPS : c.maxLtvBps;
    }

    /// The same for an open loan and what its vault holds now, with the lender's own ceiling.
    function _withinNow(Loan storage l, uint256 cap) internal {
        Offer storage o = _offers[l.offerId];
        if (o.maxLtvBps != 0 && o.maxLtvBps < cap) cap = o.maxLtvBps;
        _within(address(o.loanToken), l.assets, _holdings(l.vault, l.assets), _owed(l), cap);
    }

    /// ``who`` may not set any of the loan's prices.
    function _notPricedBy(Loan storage l, address who) internal view {
        address lt = address(_offers[l.offerId].loanToken);
        for (uint256 i; i < l.assets.length; ++i) {
            (bool pushed, address by) = _updater(_asset[l.assets[i]][lt]);
            if (pushed && by == who) revert SameKey();
        }
    }

    /// Someone sets this asset's price (PushOracle, StockPriceFeed), if only its owner for now. An outside feed names nobody.
    function _pushed(AssetConfig storage c) internal view returns (bool pushed) {
        (pushed,) = _updater(c);
    }

    function _updater(AssetConfig storage c) internal view returns (bool pushed, address who) {
        (bool ok, bytes memory out) = address(c.oracle).staticcall(abi.encodeWithSignature("updater()"));
        if (ok && out.length == 32) (pushed, who) = (true, abi.decode(out, (address)));
    }

    /// Every fresh price is kept for the day its feed stops.
    function _keepPrices(Loan storage l) internal {
        address lt = address(_offers[l.offerId].loanToken);
        for (uint256 i; i < l.assets.length; ++i) {
            AssetConfig storage c = _asset[l.assets[i]][lt];
            (uint256 price, bool fresh) = _price(c);
            if (fresh) c.lastPrice = price;
        }
    }

    function _holdings(address vault, address[] memory assets) internal view returns (uint256[] memory held) {
        held = new uint256[](assets.length);
        for (uint256 i; i < assets.length; ++i) held[i] = _held(vault, assets[i]);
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

    /// At a fresh price, which is kept for the day the feed stops.
    function _valueOf(AssetConfig storage c, uint256 amount) internal returns (uint256) {
        (uint256 price, bool fresh) = _price(c);
        if (!fresh) revert StaleOracle();
        c.lastPrice = price;
        return amount * price / ORACLE_SCALE;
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
        (uint256 v, uint256 callValue, bool fresh) = _values(l);
        if (!strict) v = callValue;
        else if (!fresh) revert StaleOracle();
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
