// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {LombardMarketV2} from "../src/v2/LombardMarketV2.sol";
import {VaultFactory} from "../src/v2/VaultFactory.sol";
import {LombardVault} from "../src/v2/LombardVault.sol";
import {IPriceOracle} from "../src/Interfaces.sol";
import {TestUSD} from "../src/testnet/TestUSD.sol";

/// Deploys the vault version on a test network next to v1: the vault factory, LombardMarketV2,
/// the same pushed prices (ORACLES "SYM:token:oracle,...") and test dollar (TUSD) as v1, an
/// all-markets automatic offer from the deployer as test lender, and the deployer's own vault
/// funded from its wallet as if from an exchange (VAULT_DEPOSITS "token:amount,...").
contract DeployV2Testnet is Script {
    function run() external {
        uint256 pk = vm.envUint("PRIVATE_KEY");
        address deployer = vm.addr(pk);
        TestUSD usd = TestUSD(vm.envAddress("TUSD"));
        string[] memory oracles = vm.split(vm.envString("ORACLES"), ",");
        string[] memory deposits = vm.split(vm.envString("VAULT_DEPOSITS"), ",");

        vm.startBroadcast(pk);
        // Through the standard CREATE2 deployer (Foundry uses it for `new ...{salt: ...}` in a
        // broadcast): with the same deployer as admin, the factory, and every borrower's vault, has
        // the same address on each chain (ForkSameAddress.t.sol)
        LombardVault impl = new LombardVault{salt: keccak256("lombard-vault-impl-v2")}();
        VaultFactory factory = new VaultFactory{salt: keccak256("lombard-vault-factory-v2")}(deployer);
        factory.proposeImplementation(address(impl));
        LombardMarketV2 mkt = new LombardMarketV2(deployer, vm.envAddress("RISK_SIGNER"), vm.envAddress("KEEPER"), factory);
        factory.setMarket(address(mkt));
        console2.log("MARKETSDEPLOY v2 factory", address(factory));
        console2.log("MARKETSDEPLOY v2 market", address(mkt));
        for (uint256 i; i < oracles.length; ++i) {
            string[] memory o = vm.split(oracles[i], ":");
            mkt.listAsset(vm.parseAddress(o[1]), address(usd), IPriceOracle(vm.parseAddress(o[2])), 4 days, 500, true);
        }
        usd.mint(deployer, 1_000_000e6);
        usd.approve(address(mkt), type(uint256).max);
        uint64 offerId = mkt.postOffer(IERC20(address(usd)), true, new address[](0), 0, 1200, 90 days, 1 days, true,
                                       500_000e6);
        console2.log("MARKETSDEPLOY v2 offer", uint256(offerId));
        address vault = factory.vaultOf(deployer);
        for (uint256 i; i < deposits.length; ++i) {
            string[] memory t = vm.split(deposits[i], ":");
            IERC20(vm.parseAddress(t[0])).transfer(vault, vm.parseUint(t[1]));   // a plain transfer, as from an exchange
        }
        factory.create(deployer);
        console2.log("MARKETSDEPLOY v2 deployer vault", vault);
        vm.stopBroadcast();
    }
}
