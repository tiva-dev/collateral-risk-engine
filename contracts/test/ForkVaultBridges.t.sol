// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test, console2} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {CctpAdapter, ITokenMessengerV2} from "../src/bridges/CctpAdapter.sol";
import {Usdt0Adapter, IOFT, SendParam, MessagingFee} from "../src/bridges/Usdt0Adapter.sol";
import {AcrossAdapter, ISpokePool} from "../src/bridges/AcrossAdapter.sol";
import {ICurrentEvm} from "./ICurrentEvm.sol";

interface IOFTQuote {
    function quoteSend(SendParam calldata p, bool payInLzToken) external view returns (MessagingFee memory);
}

/// The vault's cross-network sends against the live contracts on an Ethereum mainnet fork (no keys, no
/// transactions): Circle's CCTP V2 burns the vault's USDC for Base, USDT0 locks its USDT for Arbitrum
/// and Across takes its WETH for Arbitrum, each to the vault's own address there.
/// FORK_VAULT_BRIDGES=true forge test --match-contract ForkVaultBridgesTest --fork-url <ethereum rpc>
contract ForkVaultBridgesTest is Test {
    address constant USDC = 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48;
    address constant USDT = 0xdAC17F958D2ee523a2206206994597C13D831ec7;
    address constant WETH = 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2;
    address constant CCTP_MESSENGER = 0x28b5a0e9C621a5BadaA536219b3a228C8168cf5d;
    address constant USDT0_ADAPTER = 0x6C96dE32CEa08842dcc4058c14d3aaAD7Fa41dee;
    address constant ACROSS_SPOKE = 0x5c7BCd6E7De5423a257D81B442095A1a6ced35C5;
    address constant ARB_WETH = 0x82aF49447D8a07e3bd95BD0d56f35241523fBab1;
    uint32 constant ARBITRUM_EID = 30110;

    address owner = address(0xA11CE);
    address borrower = address(0xB0B);
    VaultFactory factory;
    address vault;
    CctpAdapter cctp;
    Usdt0Adapter usdt0;
    AcrossAdapter across;

    function setUp() public {
        ICurrentEvm(address(vm)).setEvmVersion("cancun"); // live contracts use it; ours stay compiled for shanghai
        if (!vm.envOr("FORK_VAULT_BRIDGES", false)) return;
        factory = new VaultFactory(owner);
        address impl = address(new LombardVault());
        LombardMarketV2 mkt = new LombardMarketV2(owner, address(0x5157), address(0x4EE9), factory);
        cctp = new CctpAdapter(address(this), ITokenMessengerV2(CCTP_MESSENGER), USDC);
        usdt0 = new Usdt0Adapter(address(this), IOFT(USDT0_ADAPTER), USDT);
        across = new AcrossAdapter(address(this), ISpokePool(ACROSS_SPOKE));
        cctp.setDestination(6, true);
        usdt0.setDestination(ARBITRUM_EID, true);
        across.setRoute(WETH, 42161, ARB_WETH, 0.99e18);
        vm.startPrank(owner);
        factory.proposeImplementation(impl);
        factory.setMarket(address(mkt));
        factory.setBridgeAdapter(address(cctp), true);
        factory.setBridgeAdapter(address(usdt0), true);
        factory.setBridgeAdapter(address(across), true);
        vm.stopPrank();
        vm.prank(borrower);
        vault = factory.create(borrower);
    }

    function test_cctp_burns_the_vaults_usdc_for_its_address_on_base() public {
        if (!vm.envOr("FORK_VAULT_BRIDGES", false)) return;
        deal(USDC, vault, 1_000e6);
        uint256 supply = IERC20(USDC).totalSupply();
        vm.prank(borrower);
        LombardVault(payable(vault)).bridge(address(cctp), USDC, 1_000e6, vault, abi.encode(uint32(6), uint256(0), uint32(2000)));
        assertEq(IERC20(USDC).balanceOf(vault), 0);
        assertEq(IERC20(USDC).totalSupply(), supply - 1_000e6, "burned for minting on Base");
        console2.log("FORKVAULTBRIDGES cctp ok");
    }

    function test_usdt0_sends_the_vaults_usdt_to_its_address_on_arbitrum() public {
        if (!vm.envOr("FORK_VAULT_BRIDGES", false)) return;
        deal(USDT, vault, 1_000e6, false);
        SendParam memory p = SendParam(ARBITRUM_EID, bytes32(uint256(uint160(vault))), 1_000e6, 995e6, "", "", "");
        MessagingFee memory fee = IOFTQuote(USDT0_ADAPTER).quoteSend(p, false);
        vm.deal(borrower, fee.nativeFee * 2);
        uint256 locked = IERC20(USDT).balanceOf(USDT0_ADAPTER);
        vm.prank(borrower);
        LombardVault(payable(vault)).bridge{value: fee.nativeFee}(address(usdt0), USDT, 1_000e6, vault,
            abi.encode(ARBITRUM_EID, uint256(995e6), bytes("")));
        assertEq(IERC20(USDT).balanceOf(vault), 0);
        assertEq(IERC20(USDT).balanceOf(USDT0_ADAPTER), locked + 1_000e6, "locked on Ethereum for Arbitrum");
        console2.log("FORKVAULTBRIDGES usdt0 ok, fee", fee.nativeFee);
    }

    function test_across_takes_the_vaults_weth_for_its_address_on_arbitrum() public {
        if (!vm.envOr("FORK_VAULT_BRIDGES", false)) return;
        deal(WETH, vault, 1 ether);
        uint256 pool = IERC20(WETH).balanceOf(ACROSS_SPOKE);
        bytes memory route = abi.encode(ARB_WETH, uint256(0.995 ether), uint256(42161), address(0), uint32(block.timestamp),
                                        uint32(block.timestamp + 2 hours), uint32(0));
        vm.prank(borrower);
        LombardVault(payable(vault)).bridge(address(across), WETH, 1 ether, vault, route);
        assertEq(IERC20(WETH).balanceOf(vault), 0);
        assertEq(IERC20(WETH).balanceOf(ACROSS_SPOKE), pool + 1 ether, "deposited for a relayer to fill on Arbitrum");
        console2.log("FORKVAULTBRIDGES across ok");
    }
}
