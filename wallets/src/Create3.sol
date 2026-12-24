// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

/// @title CREATE3: an address that depends only on the deployer and a salt, never on the code.
/// @notice The deployer CREATE2s a 16-byte proxy (always the same code, so its address depends only
/// on the salt), and the proxy CREATEs the contract with its first nonce. The contract's address is
/// therefore keccak(rlp(proxy, 1)): the same on every EVM chain for the same deployer and salt,
/// whatever code is deployed there (the standard pattern, as in Solady's CREATE3).
library Create3 {
    /// CALLDATACOPY the init code, CREATE with the call's value, return the new address.
    bytes internal constant PROXY = hex"67363d3d37363d34f03d5260086018f3";
    bytes32 internal constant PROXY_HASH = keccak256(PROXY);

    error DeployFailed();

    function deploy(bytes32 salt, bytes memory creationCode) internal returns (address deployed) {
        bytes memory proxyCode = PROXY;
        address proxy;
        assembly ("memory-safe") {
            proxy := create2(0, add(proxyCode, 32), mload(proxyCode), salt)
        }
        if (proxy == address(0)) revert DeployFailed();
        deployed = addressOf(salt, address(this));
        (bool ok,) = proxy.call(creationCode);
        if (!ok || deployed.code.length == 0) revert DeployFailed();
    }

    function addressOf(bytes32 salt, address deployer) internal pure returns (address) {
        address proxy = address(uint160(uint256(keccak256(abi.encodePacked(bytes1(0xff), deployer, salt, PROXY_HASH)))));
        return address(uint160(uint256(keccak256(abi.encodePacked(hex"d694", proxy, hex"01")))));
    }

    /// EIP-1167 minimal proxy creation code for ``implementation`` (the same code OpenZeppelin's Clones uses).
    function cloneCode(address implementation) internal pure returns (bytes memory) {
        return abi.encodePacked(hex"3d602d80600a3d3981f3363d3d373d3d3d363d73", implementation,
                                hex"5af43d82803e903d91602b57fd5bf3");
    }
}
