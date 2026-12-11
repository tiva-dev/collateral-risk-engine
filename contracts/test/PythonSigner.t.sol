// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {LombardMarket} from "../src/LombardMarket.sol";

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
}
