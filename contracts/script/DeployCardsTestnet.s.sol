// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {PushOracle} from "../src/PushOracle.sol";
import {TestUSD} from "../src/testnet/TestUSD.sol";
import {TestToken} from "../src/testnet/TestToken.sol";
import {TestPool} from "../src/testnet/TestPool.sol";
import {CardProgram} from "../src/cards/CardProgram.sol";
import {CardWallet} from "../src/cards/CardWallet.sol";
import {CardFloat, IFloatProgram} from "../src/cards/CardFloat.sol";

/// Tiva card wallets on a test network, with test dollars and test ETH, ready to be timed
/// (infra/markets/card_latency.py). Every role is the deployer; no value. A test run's addresses are new
/// each time (no CREATE2 salt), so runs never collide.
contract DeployCardsTestnet is Script {
    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address me = vm.addr(pk);
        vm.startBroadcast(pk);
        TestUSD usd = new TestUSD(me);
        TestToken eth = new TestToken(me, "Card Test ETH", "cETH", 18);
        PushOracle oracle = new PushOracle(me, me, "ETH");
        oracle.set(3000e6 * 1e18);
        TestPool pool = new TestPool(oracle);
        CardWallet impl = new CardWallet();
        CardProgram program = new CardProgram(me);
        program.setUp(address(usd), address(0), address(impl));
        CardFloat fl = new CardFloat(me, IFloatProgram(address(program)), 1_000e6, 10_000e6);
        program.setFloat(address(fl));
        program.setOperator(me, true);
        program.setAdapter(address(pool), true);
        program.setAsset(address(eth), IPriceOracle(address(oracle)), 1 days, 100);
        CardWallet w = CardWallet(payable(program.create(me)));
        usd.mint(address(w), 1_000e6);
        usd.mint(address(pool), 1_000_000e6);
        eth.mint(address(w), 10e18);
        uint64 deadline = uint64(block.timestamp + 1 days);
        bytes32 h = keccak256(abi.encodePacked("\x19\x01", w.domainSeparator(),
            keccak256(abi.encode(w.TERMS_TYPEHASH(), address(0x715A), uint128(100_000e6), uint64(1), deadline))));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, h);
        w.setTerms(address(0x715A), 100_000e6, 1, deadline, abi.encodePacked(r, s, v));
        vm.stopBroadcast();
        console2.log("MARKETSDEPLOY card_program", address(program));
        console2.log("MARKETSDEPLOY card_float", address(fl));
        console2.log("MARKETSDEPLOY card_wallet", address(w));
        console2.log("MARKETSDEPLOY card_eth", address(eth));
        console2.log("MARKETSDEPLOY card_pool", address(pool));
    }
}
