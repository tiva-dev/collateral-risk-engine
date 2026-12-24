// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";

/// The vault factory on a main network, the only step that fixes addresses. ADMIN is the multisig, the
/// same address on every network and already deployed on this one (a multisig that exists on one network
/// can be claimed by someone else on another). The bytecode is the stored one, not a fresh build, so
/// every network gets the same factory. Anyone can run it: it gives the sender no rights. The admin then
/// sets the implementation, the market, the wrapped coin and the lists itself, before any vault address
/// on that network is shown to a user.
/// ADMIN=0x.. EXPECTED=0x.. forge script script/DeployMain.s.sol --rpc-url .. --broadcast
contract DeployMain is Script {
    bytes32 constant SALT = keccak256("lombard-vault-factory-v2");

    function run() external returns (address factory) {
        address admin = vm.envAddress("ADMIN");
        require(admin.code.length > 23, "ADMIN must be a deployed multisig, not a key");   // 23: a delegated EOA
        bytes memory code = vm.parseBytes(string.concat("0x", vm.trim(vm.readFile("deployments/VaultFactory.hex"))));
        bytes memory init = abi.encodePacked(code, abi.encode(admin));
        factory = vm.computeCreate2Address(SALT, keccak256(init), CREATE2_FACTORY);
        require(factory == vm.envAddress("EXPECTED"), "not the published factory address");
        if (factory.code.length == 0) {
            vm.broadcast();
            (bool ok,) = CREATE2_FACTORY.call(abi.encodePacked(SALT, init));
            require(ok, "CREATE2 deployer");
        }
        require(VaultFactory(factory).admin() == admin, "admin");
        console2.log("factory", factory);
    }
}
