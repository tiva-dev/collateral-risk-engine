// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {console2} from "forge-std/Script.sol";
import {Stored} from "./Stored.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";

/// The vault factory and the vault implementation on a main network, the only step that fixes addresses. ADMIN is the multisig, the
/// same address on every network and already deployed on this one (a multisig that exists on one network
/// can be claimed by someone else on another). The bytecode is the stored one, not a fresh build, so
/// every network gets the same factory. Anyone can run it: it gives the sender no rights. The admin then
/// sets the implementation, the market, the wrapped coin and the lists itself, before any vault address
/// on that network is shown to a user.
/// The admin must be a Safe with exactly the owners named in OWNERS, two of whom at least must sign.
/// ADMIN=0x.. OWNERS=0x..,0x..,0x.. EXPECTED=0x.. forge script script/DeployMain.s.sol --rpc-url .. --broadcast
interface ISafe {
    function getOwners() external view returns (address[] memory);
    function getThreshold() external view returns (uint256);
    function getModulesPaginated(address start, uint256 pageSize) external view returns (address[] memory, address);
}

contract DeployMain is Stored {
    function _checkAdmin(address admin) internal view {
        require(admin.code.length > 23, "ADMIN must be a deployed multisig, not a key");   // 23: a delegated EOA
        address[] memory expected = vm.envAddress("OWNERS", ",");
        address[] memory owners = ISafe(admin).getOwners();
        uint256 need = ISafe(admin).getThreshold();
        require(need >= 2 && owners.length > need && owners.length == expected.length, "a multisig of at least 2 of 3");
        for (uint256 i; i < expected.length; ++i) {
            bool found;
            for (uint256 j; j < owners.length; ++j) found = found || owners[j] == expected[i];
            require(found, "an owner named in OWNERS is not on the multisig");
            for (uint256 j; j < i; ++j) require(expected[j] != expected[i], "OWNERS repeats an address");
        }
        // a module can act without the owners, and a guard can stop them
        (address[] memory modules,) = ISafe(admin).getModulesPaginated(address(1), 10);
        require(modules.length == 0, "the multisig has a module");
        require(vm.load(admin, keccak256("guard_manager.guard.address")) == 0, "the multisig has a guard");
        console2.log("the multisig's code is a proxy to (check it is Safe's own)", address(uint160(uint256(vm.load(admin, 0)))));
    }

    function run() external returns (address factory) {
        address admin = vm.envAddress("ADMIN");
        _checkAdmin(admin);
        bytes memory init = factoryCode(admin);
        factory = at(FACTORY_SALT, init);
        require(factory == vm.envAddress("EXPECTED"), "not the published factory address");
        vm.startBroadcast();
        deploy2(FACTORY_SALT, init);
        address impl = deploy2(IMPL_SALT, stored("LombardVault"));
        vm.stopBroadcast();
        require(VaultFactory(factory).admin() == admin, "admin");
        console2.log("factory", factory);
        console2.log("implementation, for the admin to propose", impl);
    }
}
