// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {IERC20Metadata} from "@openzeppelin/contracts/token/ERC20/extensions/IERC20Metadata.sol";
import {Math} from "@openzeppelin/contracts/utils/math/Math.sol";
import {IPriceOracle} from "./Interfaces.sol";

interface IAggregatorV3 {
    function decimals() external view returns (uint8);
    function latestRoundData() external view
        returns (uint80 roundId, int256 answer, uint256 startedAt, uint256 updatedAt, uint80 answeredInRound);
}

/// @title Chainlink's free price feeds, for LombardMarketV2 (``latest``) and for Morpho markets (``price``)
/// @notice Loan-token units per asset unit, times 1e36, from the asset's USD feed and, unless the loan
/// token is taken at one dollar, the loan token's own USD feed. Nobody can set it.
///   - Each feed has its own longest age and the range its answer must be in (a feed pinned at its
///     limit, or a wrong feed, falls outside it).
///   - On a layer 2, ``sequencer`` is Chainlink's uptime feed: while the network was down, and for
///     GRACE after, the price counts as old, so nobody is sold before they could react.
///     Some networks have no uptime feed. That has to be said (NO_SEQUENCER_FEED), not left out.
/// The oracle judges age itself: a price it accepts comes back with the time now, an old one with a time
/// of zero, which the market treats as an old price, and a refused one as no price at all.
/// The asset's feed must be the token's own, not the share's behind it: a tokenized stock's multiplier
/// changes with splits and dividends.
contract ChainlinkOracle is IPriceOracle {
    uint256 public constant GRACE = 1 hours;
    /// For ``sequencer``: a layer 1, or a network Chainlink has no uptime feed for.
    address public constant NO_SEQUENCER_FEED = address(1);

    struct Feed {
        IAggregatorV3 aggregator;
        uint32 maxAge;             // the feed's heartbeat and a margin
        uint128 min;               // answers outside [min, max] are refused
        uint128 max;
    }

    address public immutable token;
    address public immutable loanToken;
    IAggregatorV3 public immutable sequencer;
    uint256 internal immutable _numerator;
    uint256 internal immutable _denominator;
    Feed internal _asset;
    Feed internal _loan;           // aggregator zero: the loan token is taken at one dollar

    error BadFeed();
    error NoPrice();

    constructor(address token_, address loanToken_, Feed memory asset_, Feed memory loan_, IAggregatorV3 sequencer_) {
        if (address(asset_.aggregator) == address(0) || asset_.maxAge == 0 || asset_.min == 0 || asset_.max <= asset_.min) {
            revert BadFeed();
        }
        if (address(sequencer_) == address(0)) revert BadFeed();
        bool priced = address(loan_.aggregator) != address(0);
        if (priced && (loan_.maxAge == 0 || loan_.min == 0 || loan_.max <= loan_.min)) revert BadFeed();
        (token, loanToken, sequencer, _asset, _loan) = (token_, loanToken_, sequencer_, asset_, loan_);
        _numerator = 10 ** (36 + IERC20Metadata(loanToken_).decimals() + (priced ? loan_.aggregator.decimals() : 0));
        _denominator = 10 ** (uint256(IERC20Metadata(token_).decimals()) + asset_.aggregator.decimals());
        (, uint256 at) = latest();
        if (at == 0) revert BadFeed();                     // it must work on the day it is deployed
    }

    function feeds() external view returns (Feed memory assetFeed, Feed memory loanFeed) {
        return (_asset, _loan);
    }

    function latest() public view returns (uint256 price, uint256 updatedAt) {
        (uint256 a, bool good) = _read(_asset);
        (uint256 l, bool loanGood) = address(_loan.aggregator) == address(0) ? (1, true) : _read(_loan);
        if (a == 0 || l == 0) return (0, 0);
        price = Math.mulDiv(a, _numerator, _denominator * l);
        updatedAt = good && loanGood && _sequencerUp() ? block.timestamp : 0;
    }

    /// Morpho Blue's oracle. No price stops new loans and liquidations there; repaying never needs one.
    function price() external view returns (uint256 p) {
        uint256 at;
        (p, at) = latest();
        if (p == 0 || at == 0) revert NoPrice();
    }

    /// The answer (zero if it is refused), and whether it is recent.
    function _read(Feed storage f) internal view returns (uint256 answer, bool good) {
        (bool ok, int256 a,, uint256 updated) = _round(f.aggregator);
        if (!ok || a <= 0 || uint256(a) < f.min || uint256(a) > f.max) return (0, false);
        return (uint256(a), updated <= block.timestamp && block.timestamp - updated <= f.maxAge);
    }

    /// An aggregator that refuses, is gone or answers with nothing gives no price; it never makes this fail.
    function _round(IAggregatorV3 g) internal view returns (bool ok, int256 answer, uint256 since, uint256 updated) {
        bytes memory out;
        (ok, out) = address(g).staticcall(abi.encodeCall(IAggregatorV3.latestRoundData, ()));
        if (!ok || out.length < 160) return (false, 0, 0, 0);
        (, answer, since, updated,) = abi.decode(out, (uint256, int256, uint256, uint256, uint256));
    }

    /// Chainlink's uptime feed answers 0 while the sequencer is up, and says since when.
    function _sequencerUp() internal view returns (bool) {
        if (address(sequencer) == NO_SEQUENCER_FEED) return true;
        (bool ok, int256 a, uint256 since,) = _round(sequencer);
        return ok && a == 0 && since != 0 && block.timestamp >= since + GRACE;
    }
}
