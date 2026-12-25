// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test, console2} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {Usdt0Adapter, IOFT, SendParam, MessagingFee} from "../src/bridges/Usdt0Adapter.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

interface IQuote {
    function quoteSend(SendParam calldata p, bool payInLzToken) external view returns (MessagingFee memory);
}

/// The vault's USDT sent through USDT0 from one network to its own address on another, against the live contracts
/// on a fork (no keys, no transactions). OFT, TOKEN: that network's USDT0 contract and token; DST: LayerZero's id
/// of the destination. FORK_USDT0=true OFT=0x.. TOKEN=0x.. DST=30101 forge test --match-contract ForkUsdt0Test --fork-url ..
contract ForkUsdt0Test is Test {
    function test_the_vaults_usdt_leaves_through_usdt0() public {
        if (!vm.envOr("FORK_USDT0", false)) return;
        ICurrentEvm(address(vm)).setEvmVersion("cancun");
        address oft = vm.envAddress("OFT");
        IERC20 token = IERC20(vm.envAddress("TOKEN"));
        uint32 dst = uint32(vm.envUint("DST"));
        address borrower = address(0xB0B);
        VaultFactory factory = new VaultFactory(address(this));
        factory.proposeImplementation(address(new LombardVault()));
        factory.setMarket(address(new LombardMarketV2(address(this), address(0x5157), address(0x4EE9), factory)));
        Usdt0Adapter adapter = new Usdt0Adapter(address(this), IOFT(oft), address(token));
        adapter.setDestination(dst, true);
        factory.setBridgeAdapter(address(adapter), true);
        vm.prank(borrower);
        address vault = factory.create(borrower);

        deal(address(token), vault, 1_000e6);
        SendParam memory p = SendParam(dst, bytes32(uint256(uint160(vault))), 1_000e6, 995e6, "", "", "");
        uint256 fee = IQuote(oft).quoteSend(p, false).nativeFee;
        vm.deal(borrower, fee * 2);
        uint256 supply = token.totalSupply();
        uint256 lockbox = token.balanceOf(oft);
        vm.prank(borrower);
        LombardVault(payable(vault)).bridge{value: fee}(address(adapter), address(token), 1_000e6, vault,
            abi.encode(dst, uint256(995e6), bytes("")));
        assertEq(token.balanceOf(vault), 0);
        assertEq(token.balanceOf(address(adapter)), 0);
        assertEq((supply - token.totalSupply()) + (token.balanceOf(oft) - lockbox), 1_000e6, "burned or locked");
        console2.log("FORKUSDT0 ok, LayerZero fee (wei)", fee);
    }
}
