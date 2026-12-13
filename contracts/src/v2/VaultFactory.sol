// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Clones} from "@openzeppelin/contracts/proxy/Clones.sol";
import {LombardVault} from "./LombardVault.sol";

/// @title Lombard vault factory (test networks only)
/// @notice A borrower's vault address depends only on this factory, the vault implementation and
/// the owner. Deployed at the same address on every EVM chain (a deterministic deployer), each
/// borrower has one vault address everywhere, known before the vault exists, so tokens can be
/// sent to it first and the vault deployed when the borrower borrows.
contract VaultFactory {
    address public immutable implementation;
    address public immutable admin;
    address public market;
    mapping(address => bool) public isVault;
    /// The DeFi protocols vault owners may borrow from with their vault (Morpho Blue, Aave pools on
    /// this chain). A list, so a stolen owner key can't move tokens to an arbitrary contract.
    mapping(address => bool) public defiVenue;

    event DefiVenueSet(address venue, bool allowed);

    event VaultCreated(address indexed owner, address vault);
    event MarketSet(address market);

    /// The constructor takes only the admin (the same deployer on every chain), so the factory's
    /// creation code, and with a deterministic deployer its address, is the same everywhere.
    constructor(address admin_) {
        admin = admin_;
        implementation = address(new LombardVault());
    }

    /// Set once, after the chain's market is deployed.
    function setMarket(address market_) external {
        require(msg.sender == admin && market == address(0) && market_ != address(0), "market already set");
        market = market_;
        emit MarketSet(market_);
    }

    function setDefiVenue(address venue, bool allowed) external {
        require(msg.sender == admin, "admin only");
        defiVenue[venue] = allowed;
        emit DefiVenueSet(venue, allowed);
    }

    function vaultOf(address owner) public view returns (address) {
        return Clones.predictDeterministicAddress(implementation, _salt(owner), address(this));
    }

    /// Anyone may deploy anyone's vault: it can only ever belong to ``owner``.
    function create(address owner) external returns (address vault) {
        require(market != address(0), "market not set");
        vault = Clones.cloneDeterministic(implementation, _salt(owner));
        LombardVault(payable(vault)).initialize(owner, market);
        isVault[vault] = true;
        emit VaultCreated(owner, vault);
    }

    function _salt(address owner) internal pure returns (bytes32) {
        return keccak256(abi.encode("lombard-vault-v1", owner));
    }
}
