// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {MarketParams} from "../liquidity/DeFi.sol";
import {StockPriceFeed} from "./StockPriceFeed.sol";
import {RollingLimit} from "../RollingLimit.sol";

/// Morpho Blue's market creation and its governance lists (morpho-org/morpho-blue IMorpho).
interface IMorphoCreate {
    function createMarket(MarketParams memory marketParams) external;
    function isIrmEnabled(address irm) external view returns (bool);
    function isLltvEnabled(uint256 lltv) external view returns (bool);
    function market(bytes32 id) external view returns (uint128 totalSupplyAssets, uint128 totalSupplyShares,
        uint128 totalBorrowAssets, uint128 totalBorrowShares, uint128 lastUpdate, uint128 fee);
}

/// Morpho Blue's oracle interface.
interface IMorphoOracle {
    function price() external view returns (uint256);
}

/// @title Morpho markets for every tokenized stock (founder, 23 Dec 2026)
/// @notice Morpho Blue lets anyone open a market for any token with any price feed (the interest
/// model and the liquidation LTV must be ones Morpho's governance enabled). Lombard opens one per
/// tokenized stock and loan token on each network, on the most independent price available: a
/// Chainlink feed for the token or the stock where one exists (``openWithOracle``), otherwise a
/// StockPriceFeed Lombard's keeper sets (``open``; the address comes from the stock, the loan token and
/// how many times the pair was opened, CREATE2). Only the owner opens and retires markets: the first
/// price and an outside oracle decide what lenders' money rests on. The keeper pushes prices, in batches,
/// and within any ten minutes can move one at most by the feed's step: 25%, or half of what the
/// market's liquidation LTV leaves if that is less, so in that time a stolen key can't make a loan worth more than
/// its collateral. The owner is not limited (a split). Opening a market lends nothing: lenders' money
/// reaches it through lender vaults (LiquidityVault.supplyMorpho) or Morpho vaults. Not audited.
contract StockMarkets is Ownable2Step {
    using RollingLimit for RollingLimit.Range;

    IMorphoCreate public immutable morpho;
    address public keeper;
    uint16 public maxStepBps = 2500;
    struct Market {
        address feed;
        bytes32 id;
        uint256 lltv;
    }

    /// collateral (tokenized stock) => loan token => the market Lombard opened
    mapping(address => mapping(address => Market)) public opened;
    bytes32[] public ids;                                       // every market ever opened here
    /// collateral => loan token => how many times the pair's market was retired
    mapping(address => mapping(address => uint256)) public version;
    mapping(address => uint16) public stepOf;                   // per feed, from its market's liquidation LTV
    mapping(address => RollingLimit.Range) internal _range;

    event KeeperSet(address keeper);
    event MaxStepSet(uint16 bps);
    event Opened(address indexed collateral, address indexed loanToken, string symbol, address feed, bytes32 id,
                 address irm, uint256 lltv);
    event Retired(address indexed collateral, address indexed loanToken, bytes32 id);
    event Skipped(address indexed feed, uint256 price);
    event Pushed(address indexed feed, uint256 price);

    error NotKeeper();
    error NotEnabled();
    error Exists();
    error BadPrice(address feed);
    error BadStep();

    constructor(address owner_, IMorphoCreate morpho_, address keeper_) Ownable(owner_) {
        morpho = morpho_;
        keeper = keeper_;
        emit KeeperSet(keeper_);
    }

    function setKeeper(address k) external onlyOwner {
        keeper = k;
        emit KeeperSet(k);
    }

    function setMaxStep(uint16 bps) external onlyOwner {
        if (bps == 0 || bps >= 10_000) revert BadStep();
        maxStepBps = bps;
        emit MaxStepSet(bps);
    }

    function feedAddress(address collateral, address loanToken) public view returns (address) {
        bytes32 h = keccak256(abi.encodePacked(bytes1(0xff), address(this), _salt(collateral, loanToken),
            keccak256(abi.encodePacked(type(StockPriceFeed).creationCode, abi.encode(collateral, loanToken)))));
        return address(uint160(uint256(h)));
    }

    function _salt(address collateral, address loanToken) internal view returns (bytes32) {
        return keccak256(abi.encode(collateral, loanToken, version[collateral][loanToken]));
    }

    /// The Morpho market id of the market Lombard opens for these parameters.
    function marketId(MarketParams memory p) public pure returns (bytes32) {
        return keccak256(abi.encode(p));
    }

    /// Open the market for a tokenized stock: its price feed (starting at ``price``), then Morpho's
    /// market with ``irm`` and ``lltv``.
    function open(address collateral, address loanToken, string calldata symbol, uint256 price, address irm, uint256 lltv)
        external onlyOwner returns (bytes32 id, address feed)
    {
        if (!morpho.isIrmEnabled(irm) || !morpho.isLltvEnabled(lltv)) revert NotEnabled();
        if (opened[collateral][loanToken].feed != address(0)) revert Exists();
        if (price == 0) revert BadPrice(address(0));
        feed = address(new StockPriceFeed{salt: _salt(collateral, loanToken)}(collateral, loanToken));
        uint256 half = lltv == 0 ? 0 : (1e22 / lltv - 10_000) / 2;       // half of what is left above the LLTV, in bps
        stepOf[feed] = uint16(half > 2500 ? 2500 : half);
        _range[feed].reset(price);
        StockPriceFeed(feed).init(symbol, price);
        MarketParams memory p = MarketParams(loanToken, collateral, feed, irm, lltv);
        id = marketId(p);
        (,,,, uint128 lastUpdate,) = morpho.market(id);
        if (lastUpdate == 0) morpho.createMarket(p);
        opened[collateral][loanToken] = Market(feed, id, lltv);
        ids.push(id);
        emit Opened(collateral, loanToken, symbol, feed, id, irm, lltv);
    }

    /// Open the market on an independent price feed instead of Lombard's: a Chainlink price feed
    /// wrapped by Morpho's Chainlink oracle factory, or a Chainlink Data Streams feed verified on
    /// chain. Lombard then never sets this market's price; the keeper only watches it.
    function openWithOracle(address collateral, address loanToken, string calldata symbol, address oracle, address irm,
                            uint256 lltv) external onlyOwner returns (bytes32 id) {
        if (!morpho.isIrmEnabled(irm) || !morpho.isLltvEnabled(lltv)) revert NotEnabled();
        if (opened[collateral][loanToken].feed != address(0)) revert Exists();
        if (oracle.code.length == 0 || IMorphoOracle(oracle).price() == 0) revert BadPrice(oracle);
        MarketParams memory p = MarketParams(loanToken, collateral, oracle, irm, lltv);
        id = marketId(p);
        (,,,, uint128 lastUpdate,) = morpho.market(id);
        if (lastUpdate == 0) morpho.createMarket(p);
        opened[collateral][loanToken] = Market(oracle, id, lltv);
        ids.push(id);
        emit Opened(collateral, loanToken, symbol, oracle, id, irm, lltv);
    }

    /// Off the list: nothing that trusts ``opened`` uses the market again. Morpho's market itself stays (it
    /// can't be closed), and the pair can be opened again on another price.
    function retire(address collateral, address loanToken) external onlyOwner {
        bytes32 id = opened[collateral][loanToken].id;
        if (id == bytes32(0)) revert NotEnabled();
        delete opened[collateral][loanToken];
        ++version[collateral][loanToken];
        emit Retired(collateral, loanToken, id);
    }

    /// The least and most the keeper may set this feed to now.
    function bounds(address feed) public view returns (uint256 low, uint256 high) {
        uint256 step = stepOf[feed] < maxStepBps ? stepOf[feed] : maxStepBps;
        return _range[feed].bounds(StockPriceFeed(feed).price(), step);
    }

    /// The keeper's price updates, many feeds per transaction. One price out of bounds is left out
    /// (``Skipped``) and the others go through. The owner's price is taken as it is, and the keeper's
    /// limits start again from it.
    function push(address[] calldata feeds, uint256[] calldata prices) external {
        bool isOwner = msg.sender == owner();
        if (msg.sender != keeper && !isOwner) revert NotKeeper();
        for (uint256 i; i < feeds.length; ++i) {
            StockPriceFeed f = StockPriceFeed(feeds[i]);
            if (stepOf[feeds[i]] == 0 || prices[i] == 0) revert BadPrice(feeds[i]);          // not a feed of ours
            if (isOwner) {
                _range[feeds[i]].reset(prices[i]);
            } else {
                (uint256 low, uint256 high) = bounds(feeds[i]);
                if (prices[i] < low || prices[i] > high) {
                    emit Skipped(feeds[i], prices[i]);
                    continue;
                }
                _range[feeds[i]].record(f.price(), prices[i]);
            }
            f.set(prices[i]);
            emit Pushed(feeds[i], prices[i]);
        }
    }

    function count() external view returns (uint256) {
        return ids.length;
    }
}
