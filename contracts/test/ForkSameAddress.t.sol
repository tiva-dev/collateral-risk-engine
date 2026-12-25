// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

/// One borrower, one vault address on every EVM chain (FORK_SAME_ADDRESS=true): the factory is
/// deployed through the standard CREATE2 deployer with the same admin and salt, so its address,
/// its vault implementation and every owner's vault address (CREATE3: factory and owner only) are
/// the same on each chain.
contract ForkSameAddressTest is Test {
    address constant CREATE2_DEPLOYER = 0x4e59b44847b379578588920cA78FbF26c0B4956C;
    bytes32 constant SALT = keccak256("lombard-vault-factory-v2");
    bytes32 constant IMPL_SALT = keccak256("lombard-vault-impl-v2");
    address constant ADMIN = address(0xA11CE);
    address constant OWNER = address(0xB0B0B);

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
        if (!vm.envOr("FORK_SAME_ADDRESS", false)) vm.skip(true);
    }

    function _deploy(string memory url, string memory blockVar) internal returns (address factory, address vault, address impl) {
        vm.createSelectFork(url, vm.envUint(blockVar));            // a little behind the tip: every RPC node has it
        assertGt(CREATE2_DEPLOYER.code.length, 0, "no CREATE2 deployer on this chain");
        bytes memory init = abi.encodePacked(type(VaultFactory).creationCode, abi.encode(ADMIN));
        (bool ok, bytes memory out) = CREATE2_DEPLOYER.call(abi.encodePacked(SALT, init));
        require(ok && out.length == 20, "deploy failed");
        factory = address(bytes20(out));
        assertEq(factory, vm.computeCreate2Address(SALT, keccak256(init), CREATE2_DEPLOYER));
        VaultFactory f = VaultFactory(factory);
        // on a network Lombard has already deployed to, the implementation is at this address already
        address code = vm.computeCreate2Address(IMPL_SALT, keccak256(type(LombardVault).creationCode), CREATE2_DEPLOYER);
        if (code.code.length == 0) {
            (bool ok2,) = CREATE2_DEPLOYER.call(abi.encodePacked(IMPL_SALT, type(LombardVault).creationCode));
            require(ok2 && code.code.length != 0, "implementation deploy failed");
        }
        vm.startPrank(ADMIN);
        f.proposeImplementation(code);
        f.setMarket(address(0xBEEF));                          // each chain's own market; not part of the address
        vm.stopPrank();
        vm.prank(OWNER);
        vault = f.create(OWNER);
        assertEq(vault, f.vaultOf(OWNER));
        impl = f.implementation();
        emit log_named_uint("FORKSAME chain id", block.chainid);
        emit log_named_address("FORKSAME factory", factory);
        emit log_named_address("FORKSAME vault of the owner", vault);
    }

    function test_fork_a_borrower_has_the_same_vault_address_on_every_chain() public {
        (address f1, address v1, address i1) = _deploy(vm.envString("RPC_BASE"), "BLOCK_BASE");
        (address f2, address v2, address i2) = _deploy(vm.envString("RPC_ETHEREUM"), "BLOCK_ETHEREUM");
        (address f3, address v3, address i3) = _deploy(vm.envString("RPC_ROBINHOOD_TESTNET"), "BLOCK_ROBINHOOD_TESTNET");
        assertEq(f1, f2); assertEq(f2, f3);
        assertEq(i1, i2); assertEq(i2, i3);
        assertEq(v1, v2); assertEq(v2, v3);
    }
}
