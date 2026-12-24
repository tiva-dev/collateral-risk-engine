// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

/// EIP-712 for a clone: the domain is worked out each time, from the clone's own address and network, so a
/// signature for one wallet or network is worth nothing at another.
abstract contract EIP712Clone {
    bytes32 internal constant DOMAIN_TYPEHASH =
        keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)");

    function domainSeparator() public view returns (bytes32) {
        return keccak256(abi.encode(DOMAIN_TYPEHASH, keccak256("Tiva Wallet"), keccak256("1"), block.chainid, address(this)));
    }

    function _hashTypedData(bytes32 structHash) internal view returns (bytes32) {
        return keccak256(abi.encodePacked(hex"1901", domainSeparator(), structHash));
    }
}
