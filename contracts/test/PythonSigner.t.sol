// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {LombardMarket} from "../src/LombardMarket.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {QuoteAdapter} from "../src/adapters/QuoteAdapter.sol";
import {ISwapAdapter} from "../src/Interfaces.sol";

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

    /// The keeper's market-maker quote (app/onchain/keeper.py: quote_digest, quote_data, key
    /// 0x3A4E, chain 31337) and its liquidate call encode as the contracts expect.
    function test_python_quote_and_liquidate_call() public {
        vm.chainId(31337);
        deployCodeTo("QuoteAdapter.sol:QuoteAdapter", abi.encode(address(0x0B)), address(0xbEEF));
        QuoteAdapter qa = QuoteAdapter(address(0xbEEF));
        bytes memory data = hex"0000000000000000000000009930a70df3e2f54f3be954c348feabc192009bf500000000000000000000000000000000000000000000000000000000000000a100000000000000000000000000000000000000000000000000000000000000a20000000000000000000000000000000000000000000000000de0b6b3a764000000000000000000000000000000000000000000000000000000000000075bb290000000000000000000000000000000000000000000000000000000006b49d278000000000000000000000000000000000000000000000000000000000000004d00000000000000000000000000000000000000000000000000000000000001000000000000000000000000000000000000000000000000000000000000000041364431ce3f80bca3973c67ab5beeb0fe91754a5b5c201d3fe6088b3813249e3124f2b3e06c2d9bfdd2d4123ef0a0df0069c08c3ba45c1535a542ccb20035b3cb1b00000000000000000000000000000000000000000000000000000000000000";
        (QuoteAdapter.Quote memory q, bytes memory sig) = abi.decode(data, (QuoteAdapter.Quote, bytes));
        assertEq(q.maker, vm.addr(0x3A4E));
        assertEq(q.amountIn, 1e18);
        assertEq(q.amountOut, 123_450_000);
        assertEq(q.nonce, 77);
        bytes32 d = qa.quoteDigest(q);
        assertEq(d, 0x200a9566623b0d88e9f8ce691f81f72b0a3a1ea47a04dfb403e47fae8cdce610);
        assertEq(ECDSA.recover(d, sig), vm.addr(0x3A4E));
        bytes memory liq = hex"89c80eea000000000000000000000000000000000000000000000000000000000000000500000000000000000000000000000000000000000000000000000000000000a10000000000000000000000000000000000000000000000000de0b6b3a7640000000000000000000000000000000000000000000000000000000000000000beef00000000000000000000000000000000000000000000000000000000000000a000000000000000000000000000000000000000000000000000000000000000030102030000000000000000000000000000000000000000000000000000000000";
        assertEq(liq, abi.encodeCall(LombardMarketV2.liquidate, (5, address(0xA1), 1e18, ISwapAdapter(address(0xbEEF)), hex"010203")));
    }

    /// The borrow transaction the API hands a borrower's wallet (app/onchain/wallet.py: borrow_tx).
    function test_python_borrow_transaction() public pure {
        LombardMarketV2.LoanTerms memory t = LombardMarketV2.LoanTerms(address(0xb0), 3, bytes32(uint256(0x2222222222222222222222222222222222222222222222222222222222222222)),
            123456789, 5000, LombardMarketV2.Levels(6500, 7500, 5500), 42, 1_800_000_600);
        address[] memory a = new address[](2);
        uint256[] memory q = new uint256[](2);
        (a[0], a[1]) = (address(0xA1), address(0xA2));
        (q[0], q[1]) = (1e18, 5e17);
        bytes memory sig = hex"1111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111";
        bytes memory py = hex"88a84afd00000000000000000000000000000000000000000000000000000000000000b00000000000000000000000000000000000000000000000000000000000000003222222222222222222222222222222222222222222222222222222222222222200000000000000000000000000000000000000000000000000000000075bcd15000000000000000000000000000000000000000000000000000000000000138800000000000000000000000000000000000000000000000000000000000019640000000000000000000000000000000000000000000000000000000000001d4c000000000000000000000000000000000000000000000000000000000000157c000000000000000000000000000000000000000000000000000000000000002a000000000000000000000000000000000000000000000000000000006b49d45800000000000000000000000000000000000000000000000000000000000001e000000000000000000000000000000000000000000000000000000000000000fa000000000000000000000000000000000000000000000000000000000000026000000000000000000000000000000000000000000000000000000000000002c000000000000000000000000000000000000000000000000000000000000000ec0000000000000000000000000000000000000000000000000000000000000041111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111100000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000200000000000000000000000000000000000000000000000000000000000000a100000000000000000000000000000000000000000000000000000000000000a200000000000000000000000000000000000000000000000000000000000000020000000000000000000000000000000000000000000000000de0b6b3a764000000000000000000000000000000000000000000000000000006f05b59d3b20000";
        assertEq(py, abi.encodeCall(LombardMarketV2.borrow, (t, sig, address(0xFa), a, q, address(0xeC))));
    }
}
