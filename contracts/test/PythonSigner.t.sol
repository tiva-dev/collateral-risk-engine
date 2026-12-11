// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {LombardMarket} from "../src/LombardMarket.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";

/// Signatures made by Lombard's back end (app/onchain/evm.py, fixed inputs, key 0xA11CE) are
/// accepted by the contract's own hashing: portfolio hash, EIP-712 domain, LoanTerms and
/// LevelUpdate. If the Python or the Solidity encoding drifts, this fails.
contract PythonSignerTest is Test {
    address constant MARKET = address(0xbEEF);

    function setUp() public {
        deployCodeTo("LombardMarket.sol:LombardMarket", abi.encode(address(0x0B), vm.addr(0xA11CE), address(0x4EE9)),
                     MARKET);
    }

    function test_python_portfolio_hash_and_loan_terms_signature() public view {
        LombardMarket mkt = LombardMarket(MARKET);
        address[] memory a = new address[](2);
        uint256[] memory q = new uint256[](2);
        (a[0], a[1]) = (address(0xA1), address(0xA2));
        (q[0], q[1]) = (1e18, 5e17);
        bytes32 port = mkt.portfolioHash(a, q);
        assertEq(port, 0x9b3f51bf72e7fc51bf29d1d3c04eacbf06e8926b001a8c3041fc12b9a8c79b93);
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), uint16(6500), uint16(7500), uint16(5500)));
        bytes32 sh = keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), address(0xb0), uint64(3), port, uint256(123456789),
                                          uint16(5000), lh, uint64(42), uint64(1_800_000_600)));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), sh));
        assertEq(d, 0xfcba954610ba72a9ba23226a9e9f8a72ec724459fbd9ecc8b62ca2a16518def5);
        bytes memory sig = hex"63d32c22142fde01b6080ad7cb95992da6d753ec2e09baede55f489b2836d3520b67d04d6ad8555a9ca42e4fcebc1df80a607d19468fd7ac88071bc1cb7ce8ef1b";
        assertEq(ECDSA.recover(d, sig), vm.addr(0xA11CE));
    }

    function test_python_level_update_signature() public view {
        LombardMarket mkt = LombardMarket(MARKET);
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), uint16(6000), uint16(7000), uint16(5000)));
        bytes32 sh = keccak256(abi.encode(mkt.LEVEL_UPDATE_TYPEHASH(), uint256(7), lh, uint64(43), uint64(1_800_000_600)));
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), sh));
        bytes memory sig = hex"959003d1ca0e05390c980011225341d8b32ff5c06494e2399f4894e60b1a1ed83738250320bdae5fd0b20c7c271fc3bdaf0f1695860e1b4697a067aa104cd5af1c";
        assertEq(ECDSA.recover(d, sig), vm.addr(0xA11CE));
    }

    function test_python_v2_vault_portfolio_and_terms_signature() public {
        address v2 = address(0xbEEF2);
        deployCodeTo("LombardMarketV2.sol:LombardMarketV2",
                     abi.encode(address(0x0B), vm.addr(0xA11CE), address(0x4EE9), address(0xFAC)), v2);
        LombardMarketV2 mkt = LombardMarketV2(v2);
        address[] memory a = new address[](1);
        uint256[] memory q = new uint256[](1);
        (a[0], q[0]) = (address(0xA1), 1e18);
        bytes32 port = mkt.portfolioHash(address(0xc0de), a, q);
        bytes32 lh = keccak256(abi.encode(mkt.LEVELS_TYPEHASH(), uint16(6500), uint16(7500), uint16(5500)));
        bytes32 sh = keccak256(abi.encode(mkt.LOAN_TERMS_TYPEHASH(), address(0xb0), uint64(0), port, uint256(1000),
                                          uint16(5000), lh, uint64(7), uint64(1_800_000_600)));
        assertEq(port, 0x4b554acf65f7394a6c3092a7b539e2a1f4daaf659403d98f1d8f1736564aa4aa);
        bytes32 d = keccak256(abi.encodePacked("\x19\x01", mkt.domainSeparator(), sh));
        assertEq(d, 0x8d26aa61f066fa6796b41d368f7577ec43d90586d91affc6633bd1b9c386dd6c);
        assertEq(ECDSA.recover(d, hex"126854aefa070aa5f701157d3557d8205f41cead639d72cf7a045f5dd50121094be9009bc2facc53b0dbb68dd2e0504effc6b1f49bd9d6c86c13b1e496e465471b"), vm.addr(0xA11CE));
    }
}
