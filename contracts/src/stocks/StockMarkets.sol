// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {MarketParams} from "../liquidity/DeFi.sol";
import {StockPriceFeed} from "./StockPriceFeed.sol";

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
/// StockPriceFeed Lombard's keeper sets (``open``; one address per stock and loan token, CREATE2). Lombard's keeper pushes the
/// prices, in batches; within any STEP_WINDOW the keeper can move a price at most ``maxStepBps`` from
/// where the window began, however many pushes it makes, so a stolen keeper key cannot crash a price at once (the owner can, for a split or a corporate
/// action, and can change the keeper). Opening a market lends nothing: lenders' money reaches it
/// through lender vaults (LiquidityVault.supplyMorpho) or Morpho vaults. Not audited.
contract StockMarkets is Ownable2Step {
    IMorphoCreate public immutable morpho;
    address public keeper;
    uint16 public maxStepBps = 2500;
    uint256 public constant STEP_WINDOW = 10 minutes;

    struct Window {
        uint192 price;         // the feed's price when the window began
        uint64 from;
    }

    mapping(address => Window) public window;

    struct Market {
        address feed;
        bytes32 id;
        uint256 lltv;
    }

    /// collateral (tokenized stock) => loan token => the market Lombard opened
    mapping(address => mapping(address => Market)) public opened;
    bytes32[] public ids;

    event KeeperSet(address keeper);
    event MaxStepSet(uint16 bps);
    event Opened(address indexed collateral, address indexed loanToken, string symbol, address feed, bytes32 id,
                 address irm, uint256 lltv);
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
        bytes32 h = keccak256(abi.encodePacked(bytes1(0xff), address(this), keccak256(abi.encode(collateral, loanToken)),
            keccak256(abi.encodePacked(type(StockPriceFeed).creationCode, abi.encode(collateral, loanToken)))));
        return address(uint160(uint256(h)));
    }

    /// The Morpho market id of the market Lombard opens for these parameters.
    function marketId(MarketParams memory p) public pure returns (bytes32) {
        return keccak256(abi.encode(p));
    }

    /// Open the market for a tokenized stock: its price feed (starting at ``price``), then Morpho's
    /// market with ``irm`` and ``lltv``. The keeper or the owner; the keeper's openings follow
    /// Lombard's risk limits off chain and Morpho's governance lists on chain.
    function open(address collateral, address loanToken, string calldata symbol, uint256 price, address irm, uint256 lltv)
        external returns (bytes32 id, address feed)
    {
        if (msg.sender != keeper && msg.sender != owner()) revert NotKeeper();
        if (!morpho.isIrmEnabled(irm) || !morpho.isLltvEnabled(lltv)) revert NotEnabled();
        if (opened[collateral][loanToken].feed != address(0)) revert Exists();
        if (price == 0) revert BadPrice(address(0));
        feed = address(new StockPriceFeed{salt: keccak256(abi.encode(collateral, loanToken))}(collateral, loanToken));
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
                            uint256 lltv) external returns (bytes32 id) {
        if (msg.sender != keeper && msg.sender != owner()) revert NotKeeper();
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

    /// The least and most the keeper may set this feed to now.
    function bounds(address feed) public view returns (uint256 low, uint256 high) {
        Window memory w = window[feed];
        uint256 base = _windowOver(w) ? StockPriceFeed(feed).price() : w.price;
        uint256 step = base * maxStepBps / 10_000;
        return (base - step, base + step);
    }

    function _windowOver(Window memory w) internal view returns (bool) {
        return w.from == 0 || block.timestamp >= w.from + STEP_WINDOW;
    }

    /// The keeper's price updates, many feeds per transaction.
    function push(address[] calldata feeds, uint256[] calldata prices) external {
        bool isOwner = msg.sender == owner();
        if (msg.sender != keeper && !isOwner) revert NotKeeper();
        for (uint256 i; i < feeds.length; ++i) {
            StockPriceFeed f = StockPriceFeed(feeds[i]);
            if (f.markets() != address(this) || prices[i] == 0) revert BadPrice(feeds[i]);
            if (!isOwner) {
                (uint256 low, uint256 high) = bounds(feeds[i]);
                if (prices[i] < low || prices[i] > high) revert BadPrice(feeds[i]);
                if (_windowOver(window[feeds[i]])) {
                    window[feeds[i]] = Window(uint192(f.price()), uint64(block.timestamp));
                }
            }
            f.set(prices[i]);
            emit Pushed(feeds[i], prices[i]);
        }
    }

    function count() external view returns (uint256) {
        return ids.length;
    }
}
