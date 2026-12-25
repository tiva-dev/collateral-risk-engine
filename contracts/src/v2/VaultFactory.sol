// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Create3} from "./Create3.sol";
import {LombardVault} from "./LombardVault.sol";

/// @title The vault factory (v2, 16 Dec 2026): one address per owner on every EVM chain, for good.
/// @notice A vault's address depends only on this factory's address and the owner (CREATE3), never on
/// the vault's code. The factory itself is deployed through the standard CREATE2 deployer with the same
/// admin and salt on every chain, so it has one address everywhere, and so does every owner's vault:
/// on chains added later, and after vault upgrades. Tokens may be sent to the address before the vault
/// exists there; only this factory can create a contract at it, and that contract belongs to the owner.
///
/// Each vault is an immutable clone of the implementation that was active when it was created: a newer
/// implementation never changes an existing vault. A new implementation becomes active only
/// IMPLEMENTATION_DELAY after it is proposed (except the first, which bootstraps a new chain), so
/// owners and anyone watching see what new vaults will run before they run it. While one is waiting, only
/// an owner can create their own vault, so nobody fixes someone else's to the outgoing code.
///
/// The first admin is part of the address, and it sets up every chain the factory reaches: on main
/// networks it must be a multisig that controls the same address on each of them (DeployMain.s.sol),
/// and vault addresses are published only for chains already set up.
///
/// The admin's lists bound what a vault may be pointed at: DeFi venues (Morpho, Aave), and
/// bridge adapters for cross-network sends. Once the first vault exists an
/// addition waits LIST_DELAY; a removal is immediate. Being listed never lets anyone move a vault's
/// tokens; only the owner can use them, and only with the vault's own rules. Not audited.
contract VaultFactory {
    uint256 public constant IMPLEMENTATION_DELAY = 7 days;
    uint256 public constant LIST_DELAY = 2 days;

    address public admin;
    address public pendingAdmin;
    address public implementation;
    address public pendingImplementation;
    uint64 public pendingImplementationFrom;
    address public market;
    /// The chain's wrapped native coin (WETH, WAVAX, WBNB...): native coins sent to a vault count as
    /// this token. Zero on chains whose gas token is already a token (Arc's USDC, Stable's USDT0).
    address public wrappedNative;

    bool public paused;
    uint256 public vaults;
    mapping(address => bool) public isVault;
    /// DeFi protocols vault owners may use with their vault (Morpho Blue, Aave pools on this chain).
    /// Each listed from this time on; zero: not listed.
    mapping(address => uint256) public defiVenueFrom;
    mapping(address => bool) internal _wasVenue;
    /// Adapters that carry a vault's tokens to another network (CCTP, USDT0, Across), each delivering
    /// only to the recipient the vault names.
    mapping(address => uint256) public bridgeAdapterFrom;

    event VaultCreated(address indexed owner, address vault, address implementation);
    event AdminTransferStarted(address from, address to);
    event AdminTransferred(address from, address to);
    event MarketSet(address market);
    event WrappedNativeSet(address token);
    event ImplementationProposed(address implementation, uint64 activeFrom);
    event ImplementationActivated(address implementation);
    event DefiVenueSet(address venue, bool allowed, uint256 from);
    event BridgeAdapterSet(address adapter, bool allowed, uint256 from);
    event Paused(bool paused);

    error AdminOnly();
    error AlreadySet();
    error NotReady();
    error NoImplementation();
    error CreationPaused();
    error OwnerOnly();

    /// The constructor takes only the admin, so the factory's code, and its address, is the same on
    /// every chain and in every later version of the vault.
    constructor(address admin_) {
        admin = admin_;
    }

    modifier onlyAdmin() {
        if (msg.sender != admin) revert AdminOnly();
        _;
    }

    /// To a multisig behind a timelock before real funds. The new admin must accept. The factory's address
    /// comes from its first admin, so handing over changes no vault's address.
    function transferAdmin(address to) external onlyAdmin {
        pendingAdmin = to;
        emit AdminTransferStarted(admin, to);
    }

    function acceptAdmin() external {
        if (msg.sender != pendingAdmin) revert AdminOnly();
        emit AdminTransferred(admin, msg.sender);
        (admin, pendingAdmin) = (msg.sender, address(0));
    }

    // ------------------------------------------------------------------ chain setup (once)

    function setMarket(address market_) external onlyAdmin {
        if (market != address(0) || market_ == address(0)) revert AlreadySet();
        market = market_;
        emit MarketSet(market_);
    }

    function setWrappedNative(address token) external onlyAdmin {
        if (wrappedNative != address(0) || token == address(0)) revert AlreadySet();
        wrappedNative = token;
        emit WrappedNativeSet(token);
    }

    // ------------------------------------------------------------------ implementations

    /// The first implementation on a chain is active at once; any later one after the delay.
    function proposeImplementation(address impl) external onlyAdmin {
        if (impl.code.length == 0) revert NoImplementation();
        if (implementation == address(0)) {
            implementation = impl;
            emit ImplementationActivated(impl);
            return;
        }
        pendingImplementation = impl;
        pendingImplementationFrom = uint64(block.timestamp + IMPLEMENTATION_DELAY);
        emit ImplementationProposed(impl, pendingImplementationFrom);
    }

    /// Anyone, once the delay has passed.
    function activateImplementation() public {
        address impl = pendingImplementation;
        if (impl == address(0) || block.timestamp < pendingImplementationFrom) revert NotReady();
        implementation = impl;
        pendingImplementation = address(0);
        pendingImplementationFrom = 0;
        emit ImplementationActivated(impl);
    }

    // ------------------------------------------------------------------ lists

    function setDefiVenue(address venue, bool allowed) external onlyAdmin {
        if (allowed && venue.code.length == 0) revert NotReady();
        if (!allowed && _listed(defiVenueFrom[venue])) _wasVenue[venue] = true;
        defiVenueFrom[venue] = allowed ? _from(defiVenueFrom[venue]) : 0;
        emit DefiVenueSet(venue, allowed, defiVenueFrom[venue]);
    }

    function setBridgeAdapter(address adapter, bool allowed) external onlyAdmin {
        if (allowed && adapter.code.length == 0) revert NotReady();
        bridgeAdapterFrom[adapter] = allowed ? _from(bridgeAdapterFrom[adapter]) : 0;
        emit BridgeAdapterSet(adapter, allowed, bridgeAdapterFrom[adapter]);
    }

    function defiVenue(address venue) external view returns (bool) {
        return _listed(defiVenueFrom[venue]);
    }

    /// Listed now, or once: vaults may still repay and withdraw there after it is taken off.
    function defiVenueKnown(address venue) external view returns (bool) {
        return _wasVenue[venue] || _listed(defiVenueFrom[venue]);
    }

    function bridgeAdapter(address adapter) external view returns (bool) {
        return _listed(bridgeAdapterFrom[adapter]);
    }

    function _listed(uint256 from) internal view returns (bool) {
        return from != 0 && block.timestamp >= from;
    }

    /// Already listed (or waiting): unchanged. Otherwise at once while no vault exists, else after the delay.
    function _from(uint256 current) internal view returns (uint256) {
        if (current != 0) return current;
        return vaults == 0 ? block.timestamp : block.timestamp + LIST_DELAY;
    }

    /// Stops new vaults at once (a fault found in the code they would run). Existing vaults are untouched.
    function setPaused(bool on) external onlyAdmin {
        paused = on;
        emit Paused(on);
    }

    // ------------------------------------------------------------------ vaults

    function vaultOf(address owner) public view returns (address) {
        return Create3.addressOf(_salt(owner), address(this));
    }

    /// Only the owner: a vault's code can't be changed later, so nobody else picks the moment.
    function create(address owner) external returns (address vault) {
        if (paused) revert CreationPaused();
        if (msg.sender != owner) revert OwnerOnly();
        if (pendingImplementation != address(0) && block.timestamp >= pendingImplementationFrom) activateImplementation();
        address impl = implementation;
        if (market == address(0) || impl == address(0)) revert NotReady();
        vault = Create3.deploy(_salt(owner), Create3.cloneCode(impl));
        LombardVault(payable(vault)).initialize(owner, market);
        isVault[vault] = true;
        ++vaults;
        emit VaultCreated(owner, vault, impl);
    }

    function _salt(address owner) internal pure returns (bytes32) {
        return keccak256(abi.encode("lombard-vault-v2", owner));
    }
}
