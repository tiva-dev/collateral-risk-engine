// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

/// Morpho Blue (variable rate), as in morpho-org/morpho-blue IMorpho.
struct MarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

interface IMorphoBlue {
    function supply(MarketParams memory marketParams, uint256 assets, uint256 shares, address onBehalf, bytes memory data)
        external returns (uint256 assetsSupplied, uint256 sharesSupplied);
    function withdraw(MarketParams memory marketParams, uint256 assets, uint256 shares, address onBehalf, address receiver)
        external returns (uint256 assetsWithdrawn, uint256 sharesWithdrawn);
    function supplyCollateral(MarketParams memory marketParams, uint256 assets, address onBehalf, bytes memory data) external;
    function withdrawCollateral(MarketParams memory marketParams, uint256 assets, address onBehalf, address receiver) external;
    function borrow(MarketParams memory marketParams, uint256 assets, uint256 shares, address onBehalf, address receiver)
        external returns (uint256 assetsBorrowed, uint256 sharesBorrowed);
    function repay(MarketParams memory marketParams, uint256 assets, uint256 shares, address onBehalf, bytes memory data)
        external returns (uint256 assetsRepaid, uint256 sharesRepaid);
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
    function position(bytes32 id, address user) external view returns (uint256 supplyShares, uint128 borrowShares, uint128 collateral);
}

/// Aave v3 Pool.
interface IAavePool {
    function supply(address asset, uint256 amount, address onBehalfOf, uint16 referralCode) external;
    function withdraw(address asset, uint256 amount, address to) external returns (uint256);
    function borrow(address asset, uint256 amount, uint256 interestRateMode, uint16 referralCode, address onBehalfOf) external;
    function repay(address asset, uint256 amount, uint256 interestRateMode, address onBehalfOf) external returns (uint256);
}

/// Morpho Midnight (fixed rate, fixed maturity), from docs.morpho.org/developers/contracts/midnight
/// (11 Dec 2026). Not yet exercised against the live contract: see the plan's order of work.
struct CollateralParams {
    address token;
    uint256 lltv;
    uint256 liquidationCursor;
    address oracle;
}

struct MidnightMarket {
    uint256 chainId;
    address midnight;
    address loanToken;
    CollateralParams[] collateralParams;
    uint256 maturity;
    uint256 rcfThreshold;
    address enterGate;
    address liquidatorGate;
}

struct MidnightOffer {
    MidnightMarket market;
    bool buy;                       // true: the maker buys units (lends); false: sells (borrows)
    address maker;
    uint256 start;
    uint256 expiry;
    uint256 tick;
    bytes32 group;
    address callback;
    bytes callbackData;
    address receiverIfMakerIsSeller;
    address ratifier;
    bool reduceOnly;
    uint128 maxUnits;
    uint128 maxAssets;
    uint256 continuousFeeCap;
}

interface IMidnight {
    function take(MidnightOffer memory offer, bytes memory ratifierData, uint256 units, address taker,
                  address receiverIfTakerIsSeller, address takerCallback, bytes memory takerCallbackData)
        external returns (uint256 buyerAssets, uint256 sellerAssets);
    function withdraw(MidnightMarket memory market, uint256 units, address onBehalf, address receiver) external;
}

/// The Lombard market functions a lender uses.
interface ILombardLender {
    function postOffer(address loanToken, bool allAssets, address[] calldata assets, uint16 maxLtvBps, uint16 rateBps,
                       uint32 term, uint32 cureWindow, bool automatic, uint256 amount) external returns (uint64 id);
    function fundOffer(uint64 offerId, uint256 amount) external;
    function withdrawOffer(uint64 offerId, uint256 amount) external;
    function closeOffer(uint64 offerId) external;
}
