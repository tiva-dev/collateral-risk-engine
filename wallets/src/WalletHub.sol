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
///   - a child of either: ``createChild(parent, ref, autoSweep)``. With autoSweep Tiva sends what it receives on to
///     its parent; without, it holds its balance. Tiva's debits and the owner's signed transfers work on both;
///   - Tiva's Master wallet: a wallet Tiva owns, listed as a destination.
/// Roles:
///   - ``owner`` (a multisig): the lists. Once the hub is open, everything added to a list or taken off it, every
///     change to how an asset is priced and to the loss limit works only after LIST_DELAY, and a new owner only after
///     OWNER_DELAY. So a stolen owner key can't redirect customers' money, sell it cheaply, stop payments or lock Tiva
///     out before someone has had time to act. Only after GUARDIAN_DELAY, with a guardian of its own, can it do as it
///     likes, and whoever still holds the same key can start that wait again: hence a multisig.
///   - ``guardian`` (other people, another key): can only take things back, at once: a waiting change, a new owner
///     not in place yet, an operator, destination, price signer, seller or adapter, the sales of an asset. It can't add
///     anything or move money, and it can't lock Tiva out either: what was there when the hub opened, or has worked for
///     ESTABLISHED, the owner puts back at once, within BACK_FOR. While a new guardian waits, the old one can't take
///     it off again. The owner replaces the guardian after GUARDIAN_DELAY, which it can't stop. Against a stolen
///     guardian key: propose another guardian, then put everything back. After removing a stolen key for good, the owner
///     clears it with set...(key, false).
///     Keep a second operator and price signer listed: a new one can't be added in an emergency.
///   - ``operator``: Tiva's service. Debits wallets, only to a listed destination.
///   - ``priceSigner``: signs prices of assets with no feed. Never also an operator, so neither key alone
///     can sell a customer's asset cheaply. Both together can, for assets without a feed: they belong in two services.
/// No two of the four may be the same key.
/// Not audited.
contract WalletHub is Ownable2Step, EIP712 {
    struct Asset {
        IPriceOracle oracle;       // zero: priced by a signed quote
        uint32 maxAge;             // seconds, for the oracle
        uint16 maxLossBps;         // the most a sale may bring under the price; zero: DEFAULT_LOSS_BPS
    }

    uint256 public constant LIST_DELAY = 2 days;
    uint256 public constant IMPLEMENTATION_DELAY = 7 days;
    uint256 public constant OWNER_DELAY = 4 days;
    uint256 public constant GUARDIAN_DELAY = 7 days;
    uint256 public constant ESTABLISHED = 30 days;
    uint256 public constant BACK_FOR = 3 days;
    uint256 public constant MOST_ADDED = 10;                // to the lists in a day: a guardian has to be able to look at each
    uint256 public constant FIRST_LOSS_LIMIT = 10_000;      // USDC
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
    bool public opened;            // wallets can be created, and every change to the lists waits
    uint64 public openedAt;
    uint64 public addedDay;
    uint64 public addedToday;
    address public guardian;
    address public nextGuardian;
    uint256 public nextGuardianFrom;
    uint256 public newOwnerFrom;   // zero: no change of owner is waiting

    /// The most all sales may lose to their assets' prices in a day (by UTC date), in USDC units: what a stolen
    /// operator key could burn (around midnight, twice). At the limit sales stop until the next day; payments from
    /// USDC go on.
    uint256 public dailyLossLimit;
    uint256 public baseLossLimit;  // the last one that waited: a lower limit works at once down to half of it
    uint256 public nextDailyLossLimit;
    uint256 public nextDailyLossLimitFrom;
    uint256 public lostToday;
    uint256 public lossDay;

    struct Entry {
        uint64 from;               // zero: not listed
        uint64 until;              // zero: no removal is waiting
        uint64 shield;             // BACK: taken off by the guardian, the owner may put it back. Later: until when
                                   // the guardian can't take it off, as long as another guardian waits
    }

    uint64 internal constant BACK = 1;

    mapping(address => bool) public isWallet;
    mapping(address => Entry) public operators;
    mapping(address => Entry) public priceSigners;
    mapping(address => Asset) internal _asset;
    mapping(address => Asset) internal _nextAsset;
    mapping(address => uint256) public nextAssetFrom;       // zero: no change is waiting
    mapping(address => bool) internal _stopped;
    mapping(address => uint256) public assetShield;         // as Entry.shield, after the owner resumed its sales
    mapping(address => Entry) public destinations;
    mapping(address => Entry) public adapters;
    mapping(address => Entry) public sellers;               // contracts besides the wallets that sell (ConnectedWallets)

    event SetUp(address usdc, address wrappedNative, address implementation);
    event ImplementationProposed(address implementation, uint64 from);
    event ImplementationActivated(address implementation);
    event ImplementationDropped(address implementation);
    event Opened(address guardian);
    event OperatorSet(address indexed who, uint256 from, uint256 until);
    event PriceSignerSet(address indexed who, uint256 from, uint256 until);
    event DestinationSet(address indexed who, uint256 from, uint256 until);
    event AdapterSet(address indexed adapter, uint256 from, uint256 until);
    event SellerSet(address indexed who, uint256 from, uint256 until);
    event GuardianProposed(address guardian, uint256 from);
    event GuardianSet(address guardian);
    event NewOwnerDropped();
    event DailyLossLimitSet(uint256 limit, uint256 from);
    event AssetSet(address token, address oracle, uint32 maxAge, uint16 maxLossBps, uint256 from);
    event AssetStopped(address token);
    event AssetResumed(address token);
    event AssetDropped(address token);
    event WalletCreated(address indexed wallet, address indexed owner, address indexed parent, bytes32 ref, bool autoSweep);

    error AlreadySet();
    error BadValue();
    error NotReady();
    error NotAllowed();
    error SameKey();
    error NotListed();
    error BadPrice();
    error NotGuardian();
    error LossLimit();
    error TooMany();

    modifier onlyGuardian() {
        if (msg.sender != guardian) revert NotGuardian();
        _;
    }

    constructor(address owner_) Ownable(owner_) EIP712("Tiva Wallets", "1") {}

    /// Once per network.
    function setUp(address usdc_, address wrappedNative_, address implementation_) external onlyOwner {
        if (usdc != address(0)) revert AlreadySet();
        if (usdc_.code.length == 0 || implementation_.code.length == 0) revert BadValue();
        (usdc, wrappedNative, implementation) = (usdc_, wrappedNative_, implementation_);
        oneUsdc = 10 ** IERC20Metadata(usdc_).decimals();
        dailyLossLimit = baseLossLimit = FIRST_LOSS_LIMIT * oneUsdc;
        emit SetUp(usdc_, wrappedNative_, implementation_);
    }

    /// Once the first lists are in. Before this no wallet can be made, by anyone; after it every change waits.
    function open(address guardian_, address operator_, address destination_) external onlyOwner {
        if (opened || implementation == address(0) || newOwnerFrom != 0) revert NotReady();      // hand over first, or after
        if (guardian_ == address(0) || guardian_ == owner() || !operator(operator_) || !destination(destination_)) revert BadValue();
        if (_onList(operators[guardian_]) || _onList(priceSigners[guardian_])) revert SameKey();
        (opened, openedAt, guardian) = (true, uint64(block.timestamp), guardian_);
        emit Opened(guardian_);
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

    /// The new owner accepts after OWNER_DELAY, unless the guardian took it back.
    function transferOwnership(address newOwner) public override onlyOwner {
        if (newOwner != address(0) && (_isGuardian(newOwner) || _hasRole(newOwner))) revert SameKey();
        super.transferOwnership(newOwner);
        newOwnerFrom = newOwner == address(0) ? 0 : opened ? block.timestamp + OWNER_DELAY : block.timestamp;
    }

    function acceptOwnership() public override {
        if (newOwnerFrom == 0 || block.timestamp < newOwnerFrom) revert NotReady();
        if (_isGuardian(msg.sender) || _hasRole(msg.sender)) revert SameKey();
        newOwnerFrom = 0;
        super.acceptOwnership();
    }

    /// The lists always need someone to keep them.
    function renounceOwnership() public pure override {
        revert NotAllowed();
    }

    /// It is, or is about to be.
    function _isGuardian(address who) internal view returns (bool) {
        return who == guardian || who == nextGuardian;
    }

    function _isOwner(address who) internal view returns (bool) {
        return who == owner() || (newOwnerFrom != 0 && who == pendingOwner());
    }

    function _hasRole(address who) internal view returns (bool) {
        return _onList(operators[who]) || _onList(priceSigners[who]);
    }

    // ------------------------------------------------------------------ roles and lists

    function setOperator(address who, bool allowed) external onlyOwner {
        if (allowed && (_onList(priceSigners[who]) || _isGuardian(who) || _isOwner(who))) revert SameKey();
        Entry memory e = _set(operators[who], allowed);
        emit OperatorSet(who, e.from, e.until);
    }

    function setPriceSigner(address who, bool allowed) external onlyOwner {
        if (allowed && (_onList(operators[who]) || _isGuardian(who) || _isOwner(who))) revert SameKey();
        Entry memory e = _set(priceSigners[who], allowed);
        emit PriceSignerSet(who, e.from, e.until);
    }

    /// Where a debit may send money: the Master wallet, and wallets Tiva authorises (a card programme's
    /// settlement wallet).
    function setDestination(address who, bool allowed) external onlyOwner {
        if (who == address(0)) revert BadValue();
        Entry memory e = _set(destinations[who], allowed);
        emit DestinationSet(who, e.from, e.until);
    }

    function setAdapter(address a, bool allowed) external onlyOwner {
        if (allowed && a.code.length == 0) revert BadValue();
        Entry memory e = _set(adapters[a], allowed);
        emit AdapterSet(a, e.from, e.until);
    }

    /// Another contract whose sales count against the day's loss limit, and which needs it to sell.
    function setSeller(address who, bool allowed) external onlyOwner {
        if (allowed && who.code.length == 0) revert BadValue();
        Entry memory e = _set(sellers[who], allowed);
        emit SellerSet(who, e.from, e.until);
    }

    /// Once the hub is open, being added waits, and so does being taken off what works.
    function _set(Entry storage s, bool allowed) internal returns (Entry memory e) {
        e = s;
        bool on = _onList(e);
        if (allowed && on) {
            e.until = 0;
        } else if (allowed && e.shield == BACK && block.timestamp < e.until + BACK_FOR) {
            e = Entry(e.from, 0, uint64(block.timestamp + GUARDIAN_DELAY));
        } else if (allowed) {
            e = Entry(uint64(_from()), 0, 0);
            _countAdded();
        } else if (opened && _listed(e)) {
            if (e.until == 0) e.until = uint64(block.timestamp + LIST_DELAY);
        } else {
            e = Entry(0, 0, 0);
        }
        (s.from, s.until, s.shield) = (e.from, e.until, e.shield);
    }

    function _countAdded() internal {
        if (!opened) return;
        uint64 today = uint64(block.timestamp / 1 days);
        if (addedDay != today) (addedDay, addedToday) = (today, 0);
        if (++addedToday > MOST_ADDED) revert TooMany();
    }

    /// The most that sales may lose in a day, in USDC units. Half as much works at once, against a stolen operator key;
    /// less waits, or a stolen owner key could all but stop sales.
    function setDailyLossLimit(uint256 limit) external onlyOwner {
        _foldLossLimit();
        (nextDailyLossLimit, nextDailyLossLimitFrom) = (limit, _from());
        if (limit <= dailyLossLimit && limit >= baseLossLimit / 2) (dailyLossLimit, nextDailyLossLimitFrom) = (limit, 0);
        emit DailyLossLimitSet(limit, nextDailyLossLimitFrom == 0 ? block.timestamp : nextDailyLossLimitFrom);
    }

    function _foldLossLimit() internal {
        if (nextDailyLossLimitFrom != 0 && block.timestamp >= nextDailyLossLimitFrom) {
            (dailyLossLimit, baseLossLimit, nextDailyLossLimitFrom) = (nextDailyLossLimit, nextDailyLossLimit, 0);
        }
    }

    function _lossLimit() internal view returns (uint256) {
        return nextDailyLossLimitFrom != 0 && block.timestamp >= nextDailyLossLimitFrom ? nextDailyLossLimit : dailyLossLimit;
    }

    /// By a wallet or a listed seller, after its sales: what they were worth and what they brought.
    function countLoss(uint256 worth, uint256 got) external {
        if (!isWallet[msg.sender] && !_listed(sellers[msg.sender])) revert NotAllowed();
        if (lossDay != block.timestamp / 1 days) (lossDay, lostToday) = (block.timestamp / 1 days, 0);
        if (worth > got) lostToday += worth - got;
        if (lostToday > _lossLimit()) revert LossLimit();
    }

    // ------------------------------------------------------------------ the guardian: only takes things back

    /// Off the list at once: a stolen operator key, a destination someone else added...
    function removeOperator(address who) external onlyGuardian {
        _remove(operators[who]);
        emit OperatorSet(who, 0, 0);
    }

    function removeDestination(address who) external onlyGuardian {
        _remove(destinations[who]);
        emit DestinationSet(who, 0, 0);
    }

    function removePriceSigner(address who) external onlyGuardian {
        _remove(priceSigners[who]);
        emit PriceSignerSet(who, 0, 0);
    }

    function removeAdapter(address a) external onlyGuardian {
        _remove(adapters[a]);
        emit AdapterSet(a, 0, 0);
    }

    function removeSeller(address who) external onlyGuardian {
        _remove(sellers[who]);
        emit SellerSet(who, 0, 0);
    }

    function _remove(Entry storage e) internal {
        if (e.shield == BACK) return;                      // off already
        if (_shielded(e.shield)) revert NotAllowed();
        bool back = _listed(e) && (e.from <= openedAt || block.timestamp >= e.from + ESTABLISHED);
        if (back) (e.until, e.shield) = (uint64(block.timestamp), BACK);
        else (e.from, e.until, e.shield) = (0, 0, 0);
    }

    /// Only while another guardian waits: a guardian whose owner trusts it can always act, also after a false alarm.
    function _shielded(uint256 until) internal view returns (bool) {
        return until > block.timestamp && nextGuardian != address(0);
    }

    /// A removal that waits doesn't happen.
    function keepOperator(address who) external onlyGuardian {
        emit OperatorSet(who, _keep(operators[who]), 0);
    }

    function keepDestination(address who) external onlyGuardian {
        emit DestinationSet(who, _keep(destinations[who]), 0);
    }

    function keepPriceSigner(address who) external onlyGuardian {
        emit PriceSignerSet(who, _keep(priceSigners[who]), 0);
    }

    function keepAdapter(address a) external onlyGuardian {
        emit AdapterSet(a, _keep(adapters[a]), 0);
    }

    function keepSeller(address who) external onlyGuardian {
        emit SellerSet(who, _keep(sellers[who]), 0);
    }

    function _keep(Entry storage e) internal returns (uint256) {
        if (!_onList(e)) revert NotListed();
        e.until = 0;
        return e.from;
    }

    function dropNewOwner() external onlyGuardian {
        newOwnerFrom = 0;
        emit NewOwnerDropped();
    }

    function dropImplementation() external {
        if (msg.sender != guardian && msg.sender != owner()) revert NotAllowed();
        emit ImplementationDropped(pendingImplementation);
        pendingImplementation = address(0);
    }

    function dropDailyLossLimit() external onlyGuardian {
        _foldLossLimit();
        nextDailyLossLimitFrom = 0;
        emit DailyLossLimitSet(dailyLossLimit, block.timestamp);
    }

    function proposeGuardian(address who) external onlyOwner {
        if (!opened || who == address(0)) revert BadValue();
        _apart(who);
        (nextGuardian, nextGuardianFrom) = (who, block.timestamp + GUARDIAN_DELAY);
        emit GuardianProposed(who, nextGuardianFrom);
    }

    function activateGuardian() external {
        if (nextGuardian == address(0) || block.timestamp < nextGuardianFrom) revert NotReady();
        _apart(nextGuardian);
        (guardian, nextGuardian) = (nextGuardian, address(0));
        emit GuardianSet(guardian);
    }

    /// A guardian has no other role.
    function _apart(address who) internal view {
        if (_isOwner(who) || _hasRole(who)) revert SameKey();
    }

    // ------------------------------------------------------------------ assets

    /// Not needed to sell an asset (a signed price does): gives it a feed, or its own loss limit. Ends a stop.
    function setAsset(address token, IPriceOracle oracle, uint32 maxAge, uint16 maxLossBps) external onlyOwner {
        if (token == address(0) || token == usdc || maxLossBps > MAX_LOSS_BPS) revert BadValue();
        if (address(oracle) != address(0) && maxAge == 0) revert BadValue();
        (_asset[token], _stopped[token]) = asset(token);            // a change that waited long enough took effect
        _countAdded();
        _nextAsset[token] = Asset(oracle, maxAge, maxLossBps);
        nextAssetFrom[token] = _from();
        emit AssetSet(token, address(oracle), maxAge, maxLossBps, nextAssetFrom[token]);
    }

    /// No sale of this asset, at once: its feed is wrong, or the token is. Also ends a change that waits.
    function stopAsset(address token) external onlyGuardian {
        if (_shielded(assetShield[token])) revert NotAllowed();
        (_asset[token],) = asset(token);
        (nextAssetFrom[token], _stopped[token]) = (0, true);
        emit AssetStopped(token);
    }

    /// A change that waits doesn't happen, and sales go on as they are.
    function dropAsset(address token) external onlyGuardian {
        (_asset[token], _stopped[token]) = asset(token);
        nextAssetFrom[token] = 0;
        emit AssetDropped(token);
    }

    /// Sold again as it was before the guardian stopped it.
    function resumeAsset(address token) external onlyOwner {
        (Asset memory a, bool stopped) = asset(token);
        if (!stopped) revert BadValue();
        _asset[token] = a;
        (_stopped[token], assetShield[token]) = (false, block.timestamp + GUARDIAN_DELAY);
        emit AssetResumed(token);
    }

    /// How the asset is priced now, and whether its sales are stopped.
    function asset(address token) public view returns (Asset memory, bool stopped) {
        if (nextAssetFrom[token] != 0 && block.timestamp >= nextAssetFrom[token]) return (_nextAsset[token], false);
        return (_asset[token], _stopped[token]);
    }

    function operator(address who) public view returns (bool) {
        return _listed(operators[who]);
    }

    function priceSigner(address who) public view returns (bool) {
        return _listed(priceSigners[who]);
    }

    function destination(address who) public view returns (bool) {
        return _listed(destinations[who]);
    }

    function adapter(address a) public view returns (bool) {
        return _listed(adapters[a]);
    }

    /// It works now.
    function _listed(Entry memory e) internal view returns (bool) {
        return e.from != 0 && block.timestamp >= e.from && (e.until == 0 || block.timestamp < e.until);
    }

    /// It works now, or will.
    function _onList(Entry memory e) internal view returns (bool) {
        return e.from != 0 && (e.until == 0 || block.timestamp < e.until);
    }

    function _from() internal view returns (uint256) {
        return opened ? block.timestamp + LIST_DELAY : block.timestamp;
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
        if (!opened) revert NotReady();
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
