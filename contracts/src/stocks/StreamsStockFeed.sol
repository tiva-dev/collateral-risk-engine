// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

/// Chainlink Data Streams' on-chain verifier (docs.chain.link, onchain report verification).
interface IVerifierProxy {
    function verify(bytes calldata payload, bytes calldata parameterPayload) external payable returns (bytes memory);
}

/// Chainlink Data Streams report schema v8 (RWA Standard), field for field.
struct ReportV8 {
    bytes32 feedId;
    uint32 validFromTimestamp;
    uint32 observationsTimestamp;
    uint192 nativeFee;
    uint192 linkFee;
    uint32 expiresAt;
    uint64 lastUpdateTimestamp;
    int192 midPrice;
    uint32 marketStatus;
}

/// @title A tokenized stock's price from Chainlink Data Streams, for a Morpho market (founder, 23 Dec 2026)
/// @notice Anyone (Lombard's keeper, in practice) submits a signed Chainlink report for the stock; the
/// contract has Chainlink's verifier check the signatures, takes the report's price only if it is the
/// stream this feed was built for and newer than the last one, and serves it as Morpho's oracle
/// (loan-token units per collateral-token unit, x1e36). Lombard cannot set or alter the price; it only
/// pays the gas to bring Chainlink's price on chain. Outside market hours the last price stands (the
/// report's marketStatus is kept for anyone who wants it). Billing is Tiva's Data Streams subscription.
contract StreamsStockFeed {
    IVerifierProxy public immutable verifier;
    bytes32 public immutable feedId;
    uint256 internal immutable scaleNum;     // 10^loanDecimals * 1e36
    uint256 internal immutable scaleDen;     // 10^streamDecimals * 10^collateralDecimals
    uint256 internal _price;
    uint32 public observedAt;
    uint32 public marketStatus;

    event PriceVerified(int192 midPrice, uint256 price, uint32 observedAt, uint32 marketStatus);

    error WrongStream(bytes32 feedId);
    error Stale(uint32 observedAt);
    error BadPrice();

    constructor(IVerifierProxy verifier_, bytes32 feedId_, uint8 streamDecimals, uint8 loanDecimals, uint8 collateralDecimals) {
        verifier = verifier_;
        feedId = feedId_;
        scaleNum = 10 ** uint256(loanDecimals) * 1e36;
        scaleDen = 10 ** uint256(streamDecimals) * 10 ** uint256(collateralDecimals);
    }

    /// A signed report as Chainlink's Data Streams API returns it (abi-encoded (bytes32[3], bytes, ...)).
    function update(bytes calldata signedReport) external payable {
        bytes memory verified = verifier.verify{value: msg.value}(signedReport, "");
        ReportV8 memory r = abi.decode(verified, (ReportV8));
        if (r.feedId != feedId) revert WrongStream(r.feedId);
        if (r.observationsTimestamp <= observedAt) revert Stale(r.observationsTimestamp);
        if (r.midPrice <= 0) revert BadPrice();
        _price = uint256(uint192(r.midPrice)) * scaleNum / scaleDen;
        observedAt = r.observationsTimestamp;
        marketStatus = r.marketStatus;
        emit PriceVerified(r.midPrice, _price, r.observationsTimestamp, r.marketStatus);
    }

    /// Morpho Blue's IOracle.
    function price() external view returns (uint256) {
        return _price;
    }

    /// LombardMarketV2's oracle interface.
    function latest() external view returns (uint256, uint256) {
        return (_price, observedAt);
    }
}
