// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script} from "forge-std/Script.sol";

/// The core contracts' stored bytecode (deployments/*.hex), the only one that is ever deployed. The compiler's
/// output for the same source depends on what else is compiled with it, so a script's own build is not
/// byte for byte what was audited. CI rebuilds the sources alone and compares.
abstract contract Stored is Script {
    bytes32 constant FACTORY_SALT = keccak256("lombard-vault-factory-v2");
    bytes32 constant IMPL_SALT = keccak256("lombard-vault-impl-v2");

    function stored(string memory name) internal view returns (bytes memory) {
        return vm.parseBytes(string.concat("0x", vm.trim(vm.readFile(string.concat("deployments/", name, ".hex")))));
    }

    function factoryCode(address admin) internal view returns (bytes memory) {
        return abi.encodePacked(stored("VaultFactory"), abi.encode(admin));
    }

    function at(bytes32 salt, bytes memory init) internal pure returns (address) {
        return vm.computeCreate2Address(salt, keccak256(init), CREATE2_FACTORY);
    }

    /// Through the standard CREATE2 deployer, unless it is there already.
    function deploy2(bytes32 salt, bytes memory init) internal returns (address a) {
        a = at(salt, init);
        if (a.code.length != 0) return a;
        (bool ok,) = CREATE2_FACTORY.call(abi.encodePacked(salt, init));
        require(ok, "CREATE2 deployer");
    }

    function deploy(bytes memory init) internal returns (address a) {
        assembly ("memory-safe") { a := create(0, add(init, 0x20), mload(init)) }
        require(a != address(0), "deploy");
    }
}
