// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {IERC20Metadata} from "@openzeppelin/contracts/token/ERC20/extensions/IERC20Metadata.sol";
import {Create3} from "../v2/Create3.sol";
import {IPriceOracle, ISwapAdapter} from "../Interfaces.sol";
import {CardWallet} from "./CardWallet.sol";

/// @title Tiva's card program on one network: the card wallets' factory, roles and lists
/// @notice Separate from Lombard vaults. The constructor takes only the owner, so with the standard
/// CREATE2 deployer the program has one address on every EVM network, and so does each customer's card
/// wallet (CREATE3 from this address and the customer): any network, any asset, one address.
///   - ``operator``: the authorisation service's keys. They spend within a wallet's signed terms.
///   - ``asset``: what may be sold for a payment, with its price oracle and the most a sale may lose
///     against it. A token without an oracle can be held and withdrawn, but not sold by a card.
///   - ``adapter``: how it is sold (a pool, a market maker's quote).
///   - ``float``: where a payment made for the customer on the card network is repaid from here.
/// Not audited.
contract CardProgram is Ownable2Step {
    struct Asset {
        IPriceOracle oracle;       // USDC units per token unit, x1e36
        uint32 maxAge;             // seconds
        uint16 maxSlippageBps;
    }

    uint16 public constant MAX_SLIPPAGE_BPS = 1_000;

    address public usdc;
    address public wrappedNative;
    address public implementation;
    uint256 public oneUsdc;
    address public float;

    mapping(address => bool) public operator;
    mapping(address => bool) public adapter;
    mapping(address => Asset) public asset;
    mapping(address => bool) public isWallet;

    event SetUp(address usdc, address wrappedNative, address implementation);
    event FloatSet(address float);
    event OperatorSet(address operator, bool allowed);
    event AdapterSet(address adapter, bool allowed);
    event AssetSet(address token, address oracle, uint32 maxAge, uint16 maxSlippageBps);
    event WalletCreated(address indexed customer, address wallet);

    error AlreadySet();
    error BadValue();
    error NotReady();
    error NotAllowed();

    constructor(address owner_) Ownable(owner_) {}

    /// Once per network. ``wrappedNative_`` is zero where the gas coin is already a token.
    function setUp(address usdc_, address wrappedNative_, address implementation_) external onlyOwner {
        if (usdc != address(0)) revert AlreadySet();
        if (usdc_ == address(0) || implementation_.code.length == 0) revert BadValue();
        (usdc, wrappedNative, implementation) = (usdc_, wrappedNative_, implementation_);
        oneUsdc = 10 ** IERC20Metadata(usdc_).decimals();
        emit SetUp(usdc_, wrappedNative_, implementation_);
    }

    function setFloat(address f) external onlyOwner {
        if (f == address(0)) revert BadValue();
        float = f;
        emit FloatSet(f);
    }

    function setOperator(address who, bool allowed) external onlyOwner {
        operator[who] = allowed;
        emit OperatorSet(who, allowed);
    }

    function setAdapter(address a, bool allowed) external onlyOwner {
        adapter[a] = allowed;
        emit AdapterSet(a, allowed);
    }

    /// ``oracle`` zero takes the asset off the list.
    function setAsset(address token, IPriceOracle oracle, uint32 maxAge, uint16 maxSlippageBps) external onlyOwner {
        if (token == address(0) || token == usdc || maxSlippageBps > MAX_SLIPPAGE_BPS) revert BadValue();
        asset[token] = Asset(oracle, maxAge, maxSlippageBps);
        emit AssetSet(token, address(oracle), maxAge, maxSlippageBps);
    }

    function walletOf(address customer) public view returns (address) {
        return Create3.addressOf(_salt(customer), address(this));
    }

    /// Anyone may deploy anyone's wallet: it can only belong to ``customer``, and no card can spend
    /// from it until the customer signs its terms.
    function create(address customer) external returns (address wallet) {
        if (implementation == address(0) || customer == address(0)) revert NotReady();
        wallet = Create3.deploy(_salt(customer), Create3.cloneCode(implementation));
        CardWallet(payable(wallet)).initialize(customer);
        isWallet[wallet] = true;
        emit WalletCreated(customer, wallet);
    }

    /// A wallet's sale. Sale adapters serve only listed callers, so they list this program once instead of
    /// every wallet. The wallet sends the tokens to the adapter first and checks what it received.
    function sell(address via, address token, uint256 amountIn, uint256 minOut, bytes calldata data) external {
        if (!isWallet[msg.sender] || !adapter[via]) revert NotAllowed();
        ISwapAdapter(via).sell(token, usdc, amountIn, minOut, msg.sender, data);
    }

    function _salt(address customer) internal pure returns (bytes32) {
        return keccak256(abi.encode("tiva-card-wallet-v1", customer));
    }
}
