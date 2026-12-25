// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {DeployMain} from "../script/DeployMain.s.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";

contract Multisig {
    address public singleton;
    address[] owners;
    address[] modules;
    uint256 public getThreshold;
    function add(address m) external { modules.push(m); }
    function drop() external { modules.pop(); }
    function getModulesPaginated(address, uint256) external view returns (address[] memory, address) { return (modules, address(1)); }
    function set(address[] memory o, uint256 n) external { (owners, getThreshold) = (o, n); }
    function getOwners() external view returns (address[] memory) { return owners; }
}

/// The one deployment that can't be repaired: it stops at anything but the multisig that was named.
contract DeployMainTest is Test {
    address constant C2 = 0x4e59b44847b379578588920cA78FbF26c0B4956C;

    function test_only_the_named_multisig_is_taken_as_admin() public {
        Multisig m = new Multisig();
        address[] memory o = new address[](3);
        (o[0], o[1], o[2]) = (address(0xA1), address(0xA2), address(0xA3));
        m.set(o, 2);
        bytes memory init = abi.encodePacked(vm.parseBytes(string.concat("0x", vm.trim(vm.readFile("deployments/VaultFactory.hex")))), abi.encode(address(m)));
        address f = vm.computeCreate2Address(keccak256("lombard-vault-factory-v2"), keccak256(init), C2);
        vm.setEnv("ADMIN", vm.toString(address(m)));
        vm.setEnv("EXPECTED", vm.toString(f));
        vm.setEnv("OWNERS", string.concat(vm.toString(o[0]), ",", vm.toString(o[1]), ",", vm.toString(address(0xBAD))));
        DeployMain d = new DeployMain();
        vm.expectRevert(bytes("an owner named in OWNERS is not on the multisig"));
        d.run();
        vm.setEnv("OWNERS", string.concat(vm.toString(o[2]), ",", vm.toString(o[0]), ",", vm.toString(o[1])));
        m.set(o, 1);
        vm.expectRevert(bytes("a multisig of at least 2 of 3"));
        d.run();
        m.set(o, 3);                                        // everyone must sign: one lost key locks it for good
        vm.expectRevert(bytes("a multisig of at least 2 of 3"));
        d.run();
        m.set(o, 2);
        vm.setEnv("ADMIN", vm.toString(address(0xA1)));
        vm.expectRevert(bytes("ADMIN must be a deployed multisig, not a key"));
        d.run();
        vm.setEnv("ADMIN", vm.toString(address(m)));
        m.add(address(0xDEAD));
        vm.expectRevert(bytes("the multisig has a module"));
        d.run();
        m.drop();
        vm.store(address(m), keccak256("guard_manager.guard.address"), bytes32(uint256(1)));
        vm.expectRevert(bytes("the multisig has a guard"));
        d.run();
        vm.store(address(m), keccak256("guard_manager.guard.address"), 0);
        if (C2.code.length == 0) {
            vm.etch(C2, hex"7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffe03601600081602082378035828234f58015156039578182fd5b8082525050506014600cf3");
        }
        assertEq(d.run(), f);
        assertEq(VaultFactory(f).admin(), address(m));
    }
}
