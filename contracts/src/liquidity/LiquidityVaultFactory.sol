// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {LiquidityVault} from "./LiquidityVault.sol";

/// @title LiquidityVaultFactory
/// @notice One liquidity vault per institution, at an address known before it exists (CREATE2 on
///         the institution's address). The institution owns it; Lombard's allocator is set at
///         creation and the institution can change or remove it at any time (setAllocator).
contract LiquidityVaultFactory {
    address public immutable allocator;               // Lombard's allocator (the keeper) by default
    mapping(address => address) public vaultOf;

    event Created(address indexed owner, address vault, address allocator);

    error Exists();

    constructor(address allocator_) {
        allocator = allocator_;
    }

    function salt(address owner) public pure returns (bytes32) {
        return keccak256(abi.encode("lombard-liquidity-v1", owner));
    }

    /// The vault address for ``owner``, whether or not it exists yet.
    function predict(address owner) external view returns (address) {
        bytes32 h = keccak256(abi.encodePacked(bytes1(0xff), address(this), salt(owner),
            keccak256(abi.encodePacked(type(LiquidityVault).creationCode, abi.encode(owner, allocator)))));
        return address(uint160(uint256(h)));
    }

    /// The caller's own vault (an institution creates its own; nobody else can).
    function create() external returns (address vault) {
        if (vaultOf[msg.sender] != address(0)) revert Exists();
        vault = address(new LiquidityVault{salt: salt(msg.sender)}(msg.sender, allocator));
        vaultOf[msg.sender] = vault;
        emit Created(msg.sender, vault, allocator);
    }
}
