// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test} from "forge-std/Test.sol";
import {WalletHub} from "../src/WalletHub.sol";
import {TivaWallet} from "../src/TivaWallet.sol";
import {Sale, SignedPrice} from "../src/Interfaces.sol";

/// The back end (app/wallets/chain.py) and the contracts agree byte for byte: these hashes are the back end's,
/// and app/tests/test_wallets.py checks it still produces them.
contract VectorsTest is Test {
    address constant HUB = 0x000000000000000000000000000000000000cafE;
    address constant OWNER = 0x00000000000000000000000000000000000000B0;
    bytes32 constant REF = keccak256("ref");

    function test_addresses() public {
        vm.etch(HUB, address(new WalletHub(OWNER)).code);
        address w = WalletHub(HUB).walletOf(OWNER, REF);
        assertEq(w, 0x663646063Ef9952FBCb31788BbcC0dD20A80e862);
        assertEq(WalletHub(HUB).childOf(w, REF, true), 0xB2Db272DeA99535B3036d75bcDDBa3C86E49A3eA);
        assertEq(WalletHub(HUB).childOf(w, REF, false), 0x9CEf53E0c3668Fc508471B3b2BF47967558FFE93);
    }

    function test_calldata() public pure {
        Sale[] memory s = new Sale[](2);
        bytes memory sig = new bytes(65);
        bytes memory sig2 = new bytes(65);
        for (uint256 i; i < 65; ++i) (sig[i], sig2[i]) = (bytes1(0x01), bytes1(0x02));
        s[0] = Sale(OWNER, 5, 6, HUB, "hello", SignedPrice(7, 8, sig));
        s[1] = Sale(HUB, 1, 0, OWNER, "", SignedPrice(0, 0, ""));
        assertEq(keccak256(abi.encodeCall(TivaWallet.debit, (REF, OWNER, 9, s))), hex"139910881a097000a7ff04b63be45f1626ecc117c9302fc8f61da41babd2159d");
        assertEq(keccak256(abi.encodeCall(TivaWallet.transferOut, (OWNER, 5, HUB, 7, 9, sig2))), hex"1efbf6df6579cc760c853592148e6f0cadea092c337cf1722701c7b19c535366");
        assertEq(keccak256(abi.encodeCall(WalletHub.create, (OWNER, REF))), hex"a7fec0af091ba618cdcd3f30fafcb2972390fd38e04c760c8bac283424e71024");
        assertEq(keccak256(abi.encodeCall(WalletHub.createChild, (OWNER, REF, true))), hex"f813df799739cbdb175144233f8bc6ca4c8ee10f26d65fa9f7338d5b3b239b08");
        assertEq(keccak256(abi.encodeCall(TivaWallet.toParent, (OWNER, 5))), hex"0531dc6bced37c71aa3357c8579d9852117bdaffa34cb65ddcf9d2adbcc139e8");
    }

    function test_signed_messages() public {
        vm.chainId(31337);
        deployCodeTo("TivaWallet.sol:TivaWallet", HUB);
        bytes32 h = keccak256(abi.encode(TivaWallet(payable(HUB)).TRANSFER_TYPEHASH(), OWNER, 5, OWNER, 7, 9));
        assertEq(keccak256(abi.encodePacked(hex"1901", TivaWallet(payable(HUB)).domainSeparator(), h)),
                 hex"b36fb34d119cd331e2dc670430bddeaeb54152eabe1beb4b5a4a3c4776fcc256");
    }
}
