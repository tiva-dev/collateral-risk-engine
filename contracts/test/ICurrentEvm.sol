// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

/// Foundry's cheatcode for the rules the simulated chain runs (missing from forge-std 1.9.4). Fork tests
/// call live contracts that need newer instructions than the ones our own bytecode is compiled for.
interface ICurrentEvm {
    function setEvmVersion(string calldata version) external;
}
