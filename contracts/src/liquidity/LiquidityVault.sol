// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {MarketParams, IMorphoBlue, MidnightMarket, MidnightOffer, IMidnight, ILombardLender} from "./DeFi.sol";

interface ISwapper {
    function swap(address tokenIn, address tokenOut, uint256 amountIn, uint256 minOut, bytes calldata path)
        external returns (uint256 amountOut);
}

/// @title LiquidityVault
/// @notice An institution's pre-funded lending money for Lombard Markets ("automatic" funding).
///         Non-custodial: only the institution's own address can take money out. Lombard's
///         allocator can only move money between this vault and the venues the institution
///         allowed: its Lombard offers, Morpho Blue markets and Morpho Midnight, within the
///         institution's caps, maximum LTV and maximum term. Every position sits in this vault's
///         name and every withdrawal, repayment or sale comes back here.
contract LiquidityVault is ReentrancyGuard {
    using SafeERC20 for IERC20;

    address public owner;                    // the institution
    address public pendingOwner;
    address public allocator;                // Lombard's allocator (may be zero: owner only)

    mapping(address => bool) public venue;           // allowed Lombard markets, Morpho Blue, Midnight
    mapping(address => uint256) public defiCap;      // per loan token: most that may sit in DeFi
    mapping(address => uint256) public inDefi;       // per loan token: placed in DeFi (at cost)
    uint256 public maxLltv;                          // 1e18 = 100%: the riskiest DeFi market allowed
    uint256 public maxTerm;                          // seconds: the latest Midnight maturity allowed, from now
    /// Collateral the institution accepts in DeFi, with the price oracle it trusts for it:
    /// keccak256(abi.encode(token, oracle)). A market's creator picks its oracle, so the token
    /// alone is not enough.
    mapping(bytes32 => bool) public collateralAllowed;

    event OwnerProposed(address owner);
    event OwnerChanged(address owner);
    event AllocatorSet(address allocator);
    event VenueSet(address venue, bool allowed);
    event RulesSet(address token, uint256 defiCap);
    event LimitsSet(uint256 maxLltv, uint256 maxTerm);
    event CollateralSet(address token, address oracle, bool allowed);
    event Withdrawn(address token, uint256 amount, address to);
    event Placed(address venue, address token, uint256 assets, bytes32 what);
    event Returned(address venue, address token, uint256 assets, bytes32 what);
    event Converted(address swapper, address tokenIn, address tokenOut, uint256 amountIn, uint256 amountOut);

    error NotAllowed();
    error NotVenue();
    error OverCap();
    error TooRisky();
    error TooLong();
    error NotALend();
    error CollateralNotAllowed();

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotAllowed();
        _;
    }

    modifier onlyOperator() {
        if (msg.sender != owner && msg.sender != allocator) revert NotAllowed();
        _;
    }

    constructor(address owner_, address allocator_) {
        owner = owner_;
        allocator = allocator_;
        emit OwnerChanged(owner_);
        emit AllocatorSet(allocator_);
    }

    // ------------------------------------------------------------------ the institution

    function proposeOwner(address o) external onlyOwner { pendingOwner = o; emit OwnerProposed(o); }

    function acceptOwner() external {
        if (msg.sender != pendingOwner) revert NotAllowed();
        owner = pendingOwner;
        pendingOwner = address(0);
        emit OwnerChanged(owner);
    }

    function setAllocator(address a) external onlyOwner { allocator = a; emit AllocatorSet(a); }
    function setVenue(address v, bool allowed) external onlyOwner { venue[v] = allowed; emit VenueSet(v, allowed); }
    function setDefiCap(address token, uint256 cap) external onlyOwner { defiCap[token] = cap; emit RulesSet(token, cap); }

    function setLimits(uint256 maxLltv_, uint256 maxTerm_) external onlyOwner {
        maxLltv = maxLltv_;
        maxTerm = maxTerm_;
        emit LimitsSet(maxLltv_, maxTerm_);
    }

    function setCollateral(address token, address oracle, bool allowed) external onlyOwner {
        collateralAllowed[keccak256(abi.encode(token, oracle))] = allowed;
        emit CollateralSet(token, oracle, allowed);
    }

    /// Unlent money goes to wherever the institution says. Nobody else can call this.
    function withdraw(address token, uint256 amount, address to) external onlyOwner nonReentrant {
        IERC20(token).safeTransfer(to, amount);
        emit Withdrawn(token, amount, to);
    }

    // ------------------------------------------------------------------ Lombard offers (this vault lends)

    function postLombardOffer(address market, address loanToken, bool allAssets, address[] calldata assets,
                              uint16 maxLtvBps, uint16 rateBps, uint32 term, uint32 cureWindow, uint256 amount)
        external onlyOwner nonReentrant returns (uint64 id)
    {
        if (!venue[market]) revert NotVenue();
        IERC20(loanToken).forceApprove(market, amount);
        id = ILombardLender(market).postOffer(loanToken, allAssets, assets, maxLtvBps, rateBps, term, cureWindow, true, amount);
        IERC20(loanToken).forceApprove(market, 0);
        emit Placed(market, loanToken, amount, bytes32(uint256(id)));
    }

    function fundLombardOffer(address market, address loanToken, uint64 offerId, uint256 amount)
        external onlyOperator nonReentrant
    {
        if (!venue[market]) revert NotVenue();
        IERC20(loanToken).forceApprove(market, amount);
        ILombardLender(market).fundOffer(offerId, amount);
        IERC20(loanToken).forceApprove(market, 0);
        emit Placed(market, loanToken, amount, bytes32(uint256(offerId)));
    }

    /// The offer's unlent money comes back to this vault (the market pays the lender: this vault).
    function unfundLombardOffer(address market, address loanToken, uint64 offerId, uint256 amount)
        external onlyOperator nonReentrant
    {
        ILombardLender(market).withdrawOffer(offerId, amount);
        emit Returned(market, loanToken, amount, bytes32(uint256(offerId)));
    }

    function closeLombardOffer(address market, uint64 offerId) external onlyOwner nonReentrant {
        ILombardLender(market).closeOffer(offerId);
    }

    // ------------------------------------------------------------------ Morpho Blue (variable rate)

    function supplyMorpho(address morpho, MarketParams calldata p, uint256 assets) external onlyOperator nonReentrant {
        if (!venue[morpho]) revert NotVenue();
        if (p.lltv > maxLltv) revert TooRisky();
        if (!collateralAllowed[keccak256(abi.encode(p.collateralToken, p.oracle))]) revert CollateralNotAllowed();
        _place(p.loanToken, assets);
        IERC20(p.loanToken).forceApprove(morpho, assets);
        IMorphoBlue(morpho).supply(p, assets, 0, address(this), "");
        IERC20(p.loanToken).forceApprove(morpho, 0);
        emit Placed(morpho, p.loanToken, assets, keccak256(abi.encode(p)));
    }

    function withdrawMorpho(address morpho, MarketParams calldata p, uint256 assets, uint256 shares)
        external onlyOperator nonReentrant
    {
        uint256 before = IERC20(p.loanToken).balanceOf(address(this));
        IMorphoBlue(morpho).withdraw(p, assets, shares, address(this), address(this));
        _returned(p.loanToken, IERC20(p.loanToken).balanceOf(address(this)) - before);
        emit Returned(morpho, p.loanToken, IERC20(p.loanToken).balanceOf(address(this)) - before, keccak256(abi.encode(p)));
    }

    // ------------------------------------------------------------------ Morpho Midnight (fixed rate)

    /// Lend to a DeFi borrower: take their offer to borrow (they sell units, this vault buys them,
    /// paying at most ``maxSpend`` loan tokens). The credit sits in this vault's name.
    function lendMidnight(MidnightOffer calldata offer, bytes calldata ratifierData, uint256 units, uint256 maxSpend)
        external onlyOperator nonReentrant
    {
        MidnightMarket calldata m = offer.market;
        if (!venue[m.midnight] || m.chainId != block.chainid) revert NotVenue();
        if (offer.buy) revert NotALend();                       // the maker must be the borrower
        if (m.maturity > block.timestamp + maxTerm) revert TooLong();
        for (uint256 i; i < m.collateralParams.length; ++i) {
            if (m.collateralParams[i].lltv > maxLltv) revert TooRisky();
            if (!collateralAllowed[keccak256(abi.encode(m.collateralParams[i].token, m.collateralParams[i].oracle))]) {
                revert CollateralNotAllowed();
            }
        }
        _place(m.loanToken, maxSpend);
        IERC20(m.loanToken).forceApprove(m.midnight, maxSpend);
        uint256 before = IERC20(m.loanToken).balanceOf(address(this));
        IMidnight(m.midnight).take(offer, ratifierData, units, address(this), address(0), address(0), "");
        IERC20(m.loanToken).forceApprove(m.midnight, 0);
        uint256 spent = before - IERC20(m.loanToken).balanceOf(address(this));
        if (spent > maxSpend) revert OverCap();
        inDefi[m.loanToken] -= maxSpend - spent;                 // count what was really paid
        emit Placed(m.midnight, m.loanToken, spent, offer.group);
    }

    /// Redeem credit units for loan tokens, back into this vault.
    function redeemMidnight(MidnightMarket calldata m, uint256 units) external onlyOperator nonReentrant {
        uint256 before = IERC20(m.loanToken).balanceOf(address(this));
        IMidnight(m.midnight).withdraw(m, units, address(this), address(this));
        uint256 got = IERC20(m.loanToken).balanceOf(address(this)) - before;
        _returned(m.loanToken, got);
        emit Returned(m.midnight, m.loanToken, got, bytes32(0));
    }

    // ------------------------------------------------------------------ conversion

    /// One-click conversion inside the vault (e.g. USDC to USDT for a USDT loan), through a swapper
    /// the institution allowed. Lombard sets ``minOut`` from a fresh quote; the proceeds stay here.
    function convert(address swapper, address tokenIn, address tokenOut, uint256 amountIn, uint256 minOut, bytes calldata path)
        external onlyOperator nonReentrant returns (uint256 amountOut)
    {
        if (!venue[swapper]) revert NotVenue();
        uint256 before = IERC20(tokenOut).balanceOf(address(this));
        IERC20(tokenIn).forceApprove(swapper, amountIn);
        ISwapper(swapper).swap(tokenIn, tokenOut, amountIn, minOut, path);
        IERC20(tokenIn).forceApprove(swapper, 0);
        amountOut = IERC20(tokenOut).balanceOf(address(this)) - before;
        if (amountOut < minOut) revert OverCap();
        emit Converted(swapper, tokenIn, tokenOut, amountIn, amountOut);
    }

    // ------------------------------------------------------------------ internals

    function _place(address token, uint256 assets) internal {
        uint256 next = inDefi[token] + assets;
        if (next > defiCap[token]) revert OverCap();
        inDefi[token] = next;
    }

    function _returned(address token, uint256 assets) internal {
        uint256 d = inDefi[token];
        inDefi[token] = assets >= d ? 0 : d - assets;
    }
}
