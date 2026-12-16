// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test, Vm} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {DeployNetworkTestnet} from "../script/DeployNetworkTestnet.s.sol";

/// The one-run network deploy: the factory lands at the CREATE2 address that depends only on the
/// deployer (so the vault address is the same on every network), the demo vault holds its assets,
/// and the market has its offer.
contract DeployNetworkTest is Test {
    address constant CREATE2_DEPLOYER = 0x4e59b44847b379578588920cA78FbF26c0B4956C;

    function test_one_run_deploys_a_network_with_the_shared_vault_address() public {
        if (CREATE2_DEPLOYER.code.length == 0) {
            vm.etch(CREATE2_DEPLOYER, hex"7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffe03601600081602082378035828234f58015156039578182fd5b8082525050506014600cf3");
        }
        uint256 pk = 0xA11CE;
        address deployer = vm.addr(pk);
        vm.deal(deployer, 100 ether);
        vm.setEnv("PRIVATE_KEY", vm.toString(pk));
        vm.setEnv("KEEPER", vm.toString(address(0x7EE)));
        vm.setEnv("RISK_SIGNER", vm.toString(address(0x515)));
        vm.setEnv("ASSETS", "TSLA:18:410000000,BTC:8:90000000000");
        vm.setEnv("DEMO", "TSLA:2000000000000000000,BTC:5000000");
        vm.setEnv("NATIVE_SYMBOL", "ETH");
        vm.setEnv("NATIVE_PRICE_E6", "3000000000");
        vm.setEnv("DEMO_NATIVE", "100000000000000");
        vm.recordLogs();
        new DeployNetworkTestnet().run();
        Vm.Log[] memory logs = vm.getRecordedLogs();
        bytes32 created = keccak256("VaultCreated(address,address,address)");
        address factory;
        address vault;
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].topics.length > 0 && logs[i].topics[0] == created) {
                factory = logs[i].emitter;
                (vault,) = abi.decode(logs[i].data, (address, address));
            }
        }
        bytes memory init = abi.encodePacked(type(VaultFactory).creationCode, abi.encode(deployer));
        assertEq(factory, vm.computeCreate2Address(keccak256("lombard-vault-factory-v2"), keccak256(init), CREATE2_DEPLOYER),
                 "factory not at the shared CREATE2 address");
        assertEq(vault, VaultFactory(factory).vaultOf(deployer));
        assertTrue(VaultFactory(factory).market() != address(0));
        // the demo vault holds what DEMO said: find the two test tokens by their Transfer logs to the vault
        uint256 got;
        bytes32 transfer = keccak256("Transfer(address,address,uint256)");
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].topics.length == 3 && logs[i].topics[0] == transfer && address(uint160(uint256(logs[i].topics[2]))) == vault) {
                got += 1;
                assertGt(IERC20(logs[i].emitter).balanceOf(vault), 0);
            }
        }
        assertEq(got, 2, "demo vault should hold both assets");
        assertEq(vault.balance, 1e14, "the demo vault holds a little native coin");
        assertTrue(VaultFactory(factory).wrappedNative() != address(0));
        bool cardListed;
        bytes32 cardSet = keccak256("CardProgramSet(address,bool)");
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].emitter == factory && logs[i].topics[0] == cardSet) {
                (address program,) = abi.decode(logs[i].data, (address, bool));
                cardListed = VaultFactory(factory).cardProgram(program);
            }
        }
        assertTrue(cardListed, "the test card program is on the factory's list");
    }
}
