// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {IERC20Metadata} from "@openzeppelin/contracts/token/ERC20/extensions/IERC20Metadata.sol";
import {Math} from "@openzeppelin/contracts/utils/math/Math.sol";
import {Create3} from "./Create3.sol";
import {IPriceOracle, Sale} from "./Interfaces.sol";
import {TivaWallet} from "./TivaWallet.sol";

/// @title Tiva's wallets on one network: the factory, the roles and the lists
/// @notice The constructor takes only the first owner, so through the standard CREATE2 deployer the hub, and
/// with it every wallet, has one address on every EVM network. Three kinds of wallet, one contract:
///   - a user's or entity's wallet, and a partner's treasury: ``create(owner, ref)``;
///   - a child of either: ``createChild(parent, ref, autoSweep)``. With autoSweep anyone may push what it
///     receives on to its parent; without, only Tiva does. Tiva's debits and the owner's signed transfers
///     work on both;
///   - Tiva's Master wallet: a wallet Tiva owns, listed as a destination.
/// Roles:
///   - ``owner`` (a multisig): the lists. A new destination, adapter, operator or price signer, and any change to
///     how an asset is priced, works only after LIST_DELAY once wallets exist, so a stolen owner key can't
///     redirect customers' money or sell it cheaply the same day. Removals, and stopping an asset's sales, are
///     immediate. Keep a second operator and price signer listed: a new one can't be added in an emergency.
///   - ``operator``: Tiva's service. Debits wallets, only to a listed destination.
///   - ``priceSigner``: signs prices of assets with no feed. Never also an operator, so neither key alone
///     can sell a customer's asset cheaply.
/// Not audited.
contract WalletHub is Ownable2Step, EIP712 {
    struct Asset {
        IPriceOracle oracle;       // zero: priced by a signed quote
        uint32 maxAge;             // seconds, for the oracle
        uint16 maxLossBps;         // the most a sale may bring under the price; zero: DEFAULT_LOSS_BPS
    }

    uint256 public constant LIST_DELAY = 2 days;
    uint256 public constant IMPLEMENTATION_DELAY = 7 days;
    uint256 public constant QUOTE_AGE = 2 minutes;
    uint256 public constant CLOCK_SKEW = 15 seconds;
    uint16 public constant DEFAULT_LOSS_BPS = 500;
    uint16 public constant MAX_LOSS_BPS = 3_000;
    bytes32 public constant PRICE_TYPEHASH = keccak256("Price(address token,uint256 price,uint64 at)");

    address public usdc;
    uint256 public oneUsdc;        // USDC has 6 decimals on most networks, 18 on BNB Chain
    address public wrappedNative;  // zero where the gas coin is already a token
    address public implementation;
    address public pendingImplementation;
    uint64 public pendingFrom;
    uint256 public wallets;

    mapping(address => bool) public isWallet;
    mapping(address => uint256) public operatorFrom;
    mapping(address => uint256) public priceSignerFrom;
    mapping(address => Asset) internal _asset;
    mapping(address => Asset) internal _nextAsset;
    mapping(address => uint256) public nextAssetFrom;       // zero: no change is waiting
    mapping(address => bool) internal _stopped;
    mapping(address => uint256) public destinationFrom;
    mapping(address => uint256) public adapterFrom;

    event SetUp(address usdc, address wrappedNative, address implementation);
    event ImplementationProposed(address implementation, uint64 from);
    event ImplementationActivated(address implementation);
    event OperatorSet(address who, uint256 from);
    event PriceSignerSet(address who, uint256 from);
    event DestinationSet(address who, uint256 from);
    event AdapterSet(address adapter, uint256 from);
    event AssetSet(address token, address oracle, uint32 maxAge, uint16 maxLossBps, uint256 from);
    event AssetStopped(address token);
    event WalletCreated(address indexed wallet, address indexed owner, address indexed parent, bytes32 ref, bool autoSweep);

    error AlreadySet();
    error BadValue();
    error NotReady();
    error NotAllowed();
    error SameKey();
    error NotListed();
    error BadPrice();

    constructor(address owner_) Ownable(owner_) EIP712("Tiva Wallets", "1") {}

    /// Once per network.
    function setUp(address usdc_, address wrappedNative_, address implementation_) external onlyOwner {
        if (usdc != address(0)) revert AlreadySet();
        if (usdc_.code.length == 0 || implementation_.code.length == 0) revert BadValue();
        (usdc, wrappedNative, implementation) = (usdc_, wrappedNative_, implementation_);
        oneUsdc = 10 ** IERC20Metadata(usdc_).decimals();
        emit SetUp(usdc_, wrappedNative_, implementation_);
    }

    /// For wallets created from then on. An existing wallet's code never changes.
    function proposeImplementation(address impl) external onlyOwner {
        if (impl.code.length == 0) revert BadValue();
        (pendingImplementation, pendingFrom) = (impl, uint64(block.timestamp + IMPLEMENTATION_DELAY));
        emit ImplementationProposed(impl, pendingFrom);
    }

    function activateImplementation() external {
        address impl = pendingImplementation;
        if (impl == address(0) || block.timestamp < pendingFrom) revert NotReady();
        (implementation, pendingImplementation) = (impl, address(0));
        emit ImplementationActivated(impl);
    }

    /// The lists always need someone to keep them.
    function renounceOwnership() public pure override {
        revert NotAllowed();
    }

    // ------------------------------------------------------------------ roles and lists

    function setOperator(address who, bool allowed) external onlyOwner {
        if (allowed && priceSignerFrom[who] != 0) revert SameKey();
        operatorFrom[who] = allowed ? _from(operatorFrom[who]) : 0;
        emit OperatorSet(who, operatorFrom[who]);
    }

    function setPriceSigner(address who, bool allowed) external onlyOwner {
        if (allowed && operatorFrom[who] != 0) revert SameKey();
        priceSignerFrom[who] = allowed ? _from(priceSignerFrom[who]) : 0;
        emit PriceSignerSet(who, priceSignerFrom[who]);
    }

    /// Where a debit may send money: the Master wallet, and wallets Tiva authorises (a card programme's
    /// settlement wallet).
    function setDestination(address who, bool allowed) external onlyOwner {
        if (who == address(0)) revert BadValue();
        destinationFrom[who] = allowed ? _from(destinationFrom[who]) : 0;
        emit DestinationSet(who, destinationFrom[who]);
    }

    function setAdapter(address a, bool allowed) external onlyOwner {
        if (allowed && a.code.length == 0) revert BadValue();
        adapterFrom[a] = allowed ? _from(adapterFrom[a]) : 0;
        emit AdapterSet(a, adapterFrom[a]);
    }

    /// Not needed to sell an asset (a signed price does): gives it a feed, or its own loss limit. Ends a stop.
    function setAsset(address token, IPriceOracle oracle, uint32 maxAge, uint16 maxLossBps) external onlyOwner {
        if (token == address(0) || token == usdc || maxLossBps > MAX_LOSS_BPS) revert BadValue();
        if (address(oracle) != address(0) && maxAge == 0) revert BadValue();
        (_asset[token], _stopped[token]) = asset(token);            // a change that waited long enough took effect
        _nextAsset[token] = Asset(oracle, maxAge, maxLossBps);
        nextAssetFrom[token] = _from(0);
        emit AssetSet(token, address(oracle), maxAge, maxLossBps, nextAssetFrom[token]);
    }

    /// No sale of this asset, at once: its feed is wrong, or the token is.
    function stopAsset(address token) external onlyOwner {
        (_asset[token],) = asset(token);
        (nextAssetFrom[token], _stopped[token]) = (0, true);
        emit AssetStopped(token);
    }

    /// How the asset is priced now, and whether its sales are stopped.
    function asset(address token) public view returns (Asset memory, bool stopped) {
        if (_listed(nextAssetFrom[token])) return (_nextAsset[token], false);
        return (_asset[token], _stopped[token]);
    }

    function operator(address who) public view returns (bool) {
        return _listed(operatorFrom[who]);
    }

    function priceSigner(address who) public view returns (bool) {
        return _listed(priceSignerFrom[who]);
    }

    function destination(address who) external view returns (bool) {
        return _listed(destinationFrom[who]);
    }

    function adapter(address a) public view returns (bool) {
        return _listed(adapterFrom[a]);
    }

    function _listed(uint256 from) internal view returns (bool) {
        return from != 0 && block.timestamp >= from;
    }

    function _from(uint256 current) internal view returns (uint256) {
        if (current != 0) return current;
        return wallets == 0 ? block.timestamp : block.timestamp + LIST_DELAY;
    }

    // ------------------------------------------------------------------ prices

    /// The least USDC a sale must bring (its price less the asset's loss limit, or the operator's own
    /// minimum if that is higher), and what it is worth.
    function floorFor(Sale calldata s) external view returns (uint256 floor, uint256 worth) {
        (Asset memory a, bool stopped) = asset(s.token);
        if (!adapter(s.adapter) || s.token == usdc || stopped) revert NotListed();
        uint256 price;
        if (address(a.oracle) != address(0)) {
            uint256 at;
            (price, at) = a.oracle.latest();
            if (at > block.timestamp || block.timestamp - at > a.maxAge) revert BadPrice();
        } else {
            price = s.quote.price;
            uint256 at = s.quote.at;
            if (at > block.timestamp + CLOCK_SKEW || block.timestamp > at + QUOTE_AGE) revert BadPrice();
            bytes32 h = _hashTypedDataV4(keccak256(abi.encode(PRICE_TYPEHASH, s.token, price, s.quote.at)));
            if (!priceSigner(ECDSA.recover(h, s.quote.sig))) revert BadPrice();
        }
        uint256 loss = a.maxLossBps == 0 ? DEFAULT_LOSS_BPS : a.maxLossBps;
        worth = Math.mulDiv(s.amountIn, price, 1e36);
        floor = Math.mulDiv(worth, 10_000 - loss, 10_000);
        if (s.minOut > floor) floor = s.minOut;
        if (price == 0 || floor == 0) revert BadPrice();
    }

    // ------------------------------------------------------------------ wallets

    function walletOf(address owner_, bytes32 ref) public view returns (address) {
        return Create3.addressOf(_salt(owner_, ref), address(this));
    }

    /// The sweep rule is part of a child's address: nobody can create it with another.
    function childOf(address parent, bytes32 ref, bool autoSweep) public view returns (address) {
        return Create3.addressOf(_childSalt(parent, ref, autoSweep), address(this));
    }

    /// An operator, or the owner without Tiva: money can be sent to the address before the wallet exists there.
    function create(address owner_, bytes32 ref) external returns (address wallet) {
        if (owner_ == address(0)) revert BadValue();
        if (!operator(msg.sender) && msg.sender != owner_) revert NotAllowed();
        wallet = _create(_salt(owner_, ref), owner_, address(0), false);
        emit WalletCreated(wallet, owner_, address(0), ref, false);
    }

    function createChild(address parent, bytes32 ref, bool autoSweep) external returns (address wallet) {
        if (!isWallet[parent] || TivaWallet(payable(parent)).parent() != address(0)) revert BadValue();
        address owner_ = TivaWallet(payable(parent)).owner();
        if (!operator(msg.sender) && msg.sender != owner_) revert NotAllowed();
        wallet = _create(_childSalt(parent, ref, autoSweep), owner_, parent, autoSweep);
        emit WalletCreated(wallet, owner_, parent, ref, autoSweep);
    }

    function _create(bytes32 salt, address owner_, address parent, bool autoSweep) internal returns (address wallet) {
        if (implementation == address(0)) revert NotReady();
        wallet = Create3.deploy(salt, Create3.cloneCode(implementation));
        TivaWallet(payable(wallet)).initialize(owner_, parent, autoSweep);
        isWallet[wallet] = true;
        ++wallets;
    }

    function _salt(address owner_, bytes32 ref) internal pure returns (bytes32) {
        return keccak256(abi.encode("tiva-wallet-v1", owner_, ref));
    }

    function _childSalt(address parent, bytes32 ref, bool autoSweep) internal pure returns (bytes32) {
        return keccak256(abi.encode("tiva-child-v1", parent, ref, autoSweep));
    }
}
