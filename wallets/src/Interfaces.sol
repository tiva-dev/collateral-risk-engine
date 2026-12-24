// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

/// USDC units per token unit, times 1e36, and when it was set.
interface IPriceOracle {
    function latest() external view returns (uint256 price, uint256 updatedAt);
}

/// Sells ``amountIn`` of ``token``, taken from the caller, for ``usdc`` sent to the caller, and returns what
/// it did not sell. The caller checks what it received; the adapter is not trusted to.
interface ISaleAdapter {
    function sell(address token, uint256 amountIn, address usdc, bytes calldata data) external;
}

interface IWrappedCoin {
    function deposit() external payable;
}

/// A price Tiva's price key signed, for assets with no on-chain feed. Ignored when the asset has one.
struct SignedPrice {
    uint256 price;             // USDC units per token unit, x1e36
    uint64 at;
    bytes sig;
}

/// One sale inside a debit: ``amountIn`` of ``token`` through ``adapter`` for at least ``minOut`` USDC.
struct Sale {
    address token;
    uint256 amountIn;
    uint256 minOut;
    address adapter;
    bytes data;
    SignedPrice quote;
}

interface IWalletHub {
    function usdc() external view returns (address);
    function oneUsdc() external view returns (uint256);
    function wrappedNative() external view returns (address);
    function operator(address) external view returns (bool);
    function destination(address) external view returns (bool);
    function floorFor(Sale calldata s) external view returns (uint256 usdcFloor);
}
