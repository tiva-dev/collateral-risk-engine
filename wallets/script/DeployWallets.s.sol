// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {WalletHub} from "../src/WalletHub.sol";
import {TivaWallet} from "../src/TivaWallet.sol";
import {ConnectedWallets} from "../src/ConnectedWallets.sol";
import {RouterAdapter} from "../src/RouterAdapter.sol";
import {IWalletHub} from "../src/Interfaces.sol";

/// A dollar for test networks that have no test USDC of Circle's.
contract TestUSDC is ERC20("Test USDC", "tUSDC") {
    address public immutable owner = tx.origin;

    function decimals() public pure override returns (uint8) {
        return 6;
    }

    function mint(address to, uint256 v) external {
        require(msg.sender == owner);
        _mint(to, v);
    }
}

/// Tiva's wallets on one test network. Run again after a failure, it goes on where it stopped: each step looks first.
/// The hub's address depends only on its first owner and SALT, so it is the same on every network, and so are the wallets.
/// PRIVATE_KEY (first owner), OPERATOR, SPARE_OPERATOR, PRICE_SIGNER, SPARE_PRICE_SIGNER, GUARDIAN, MASTER_REF; USDC and
/// WRAPPED_NATIVE where the network has them; ROUTER, the swap router that other coins are sold through, if there is one; CHAIN_ID, so that it can't land on another network.
contract DeployWallets is Script {
    bytes32 constant SALT = "tiva-wallets-v1";

    function run() external {
        require(block.chainid == vm.envUint("CHAIN_ID"), "another network");
        require(_test(block.chainid), "test networks only");
        uint256 key = vm.envUint("PRIVATE_KEY");
        address owner = vm.addr(key);
        address op = vm.envAddress("OPERATOR");
        address usdc = vm.envOr("USDC", address(0));
        vm.startBroadcast(key);
        if (usdc == address(0)) usdc = _make("usdc", type(TestUSDC).creationCode);
        WalletHub hub = WalletHub(_make("hub", abi.encodePacked(type(WalletHub).creationCode, abi.encode(owner))));
        address impl = _make("implementation", type(TivaWallet).creationCode);
        address con = _make("connected", abi.encodePacked(type(ConnectedWallets).creationCode, abi.encode(IWalletHub(address(hub)))));
        if (hub.usdc() == address(0)) hub.setUp(usdc, vm.envOr("WRAPPED_NATIVE", address(0)), impl);
        require(hub.usdc() == usdc, "set up with another USDC");
        address master = hub.walletOf(owner, vm.envBytes32("MASTER_REF"));
        address adapter = _adapter(hub);
        if (!hub.opened()) _lists(hub, op, master, con);
        require(hub.operator(op) && hub.destination(master) && hub.guardian() == vm.envAddress("GUARDIAN"), "opened with other roles");
        if (master.code.length == 0) hub.create(owner, vm.envBytes32("MASTER_REF"));
        vm.stopBroadcast();
        console2.log("WALLETSDEPLOY usdc", usdc);
        console2.log("WALLETSDEPLOY hub", address(hub));
        console2.log("WALLETSDEPLOY implementation", impl);
        console2.log("WALLETSDEPLOY connected", con);
        console2.log("WALLETSDEPLOY master", master);
        if (adapter != address(0)) {
            console2.log("WALLETSDEPLOY adapter", adapter);
            console2.log("WALLETSDEPLOY adapter_works", hub.adapter(adapter));
        }
        console2.log("WALLETSDEPLOY start_block", block.number);
    }

    /// Before the hub opens everything counts at once. After it, a spare operator or price signer would take two days.
    function _lists(WalletHub hub, address op, address master, address con) internal {
        address op2 = vm.envAddress("SPARE_OPERATOR");
        address signer = vm.envAddress("PRICE_SIGNER");
        address signer2 = vm.envAddress("SPARE_PRICE_SIGNER");
        if (!hub.operator(op)) hub.setOperator(op, true);
        if (!hub.operator(op2)) hub.setOperator(op2, true);
        if (!hub.priceSigner(signer)) hub.setPriceSigner(signer, true);
        if (!hub.priceSigner(signer2)) hub.setPriceSigner(signer2, true);
        if (!hub.destination(master)) hub.setDestination(master, true);
        hub.setSeller(con, true);
        hub.open(vm.envAddress("GUARDIAN"), op, master);
    }

    /// Before the hub opens it counts at once. On an open hub only when ADD_ADAPTER says so, since the guardian may have taken
    /// it off for a reason, and then after two days.
    function _adapter(WalletHub hub) internal returns (address a) {
        address[] memory routers = new address[](1);
        routers[0] = vm.envOr("ROUTER", address(0));
        if (routers[0] == address(0)) return a;
        require(routers[0].code.length != 0, "no router there");
        a = _make("adapter", abi.encodePacked(type(RouterAdapter).creationCode, abi.encode(routers)));
        (uint64 from,,) = hub.adapters(a);
        if (from == 0 && (!hub.opened() || vm.envOr("ADD_ADAPTER", false))) hub.setAdapter(a, true);
    }

    function _make(string memory what, bytes memory code) internal returns (address a) {
        a = vm.computeCreate2Address(SALT, keccak256(code), CREATE2_FACTORY);
        if (a.code.length != 0) return a;
        (bool ok,) = CREATE2_FACTORY.call(abi.encodePacked(SALT, code));
        require(ok && a.code.length != 0, what);
    }

    /// The registry of infra/markets/testnets.json. A main network needs its own script and its own approval.
    function _test(uint256 id) internal pure returns (bool) {
        uint256[17] memory ids = [uint256(31337), 11155111, 84532, 421614, 11155420, 1301, 763373, 80002, 43113, 97, 10143, 9746, 1952, 5042002, 2201, 42431, 46630];
        for (uint256 i; i < ids.length; ++i) if (ids[i] == id) return true;
        return false;
    }
}
