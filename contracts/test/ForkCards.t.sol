// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {Test, console2} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {CardProgram} from "../src/cards/CardProgram.sol";
import {CardWallet} from "../src/cards/CardWallet.sol";
import {ChainlinkPrice, IAggregatorV3} from "../src/cards/ChainlinkPrice.sol";
import {PoolAdapter} from "../src/adapters/PoolAdapter.sol";

/// A card payment on Base as it is now: ETH sent as ETH, sold through Uniswap's real pool at no less than
/// Chainlink's free ETH/USD feed less 1%, the USDC to the cardholder's wallet, in one transaction.
/// FORK_CARDS=true forge test --match-contract ForkCardsTest --fork-url <base rpc>
contract ForkCardsTest is Test {
    address constant USDC = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant WETH = 0x4200000000000000000000000000000000000006;
    address constant ROUTER = 0x2626664c2603336E57B271c5C0b26F421741e481;
    address constant ETH_USD = 0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70;

    function test_a_coffee_paid_in_eth() public {
        if (!vm.envOr("FORK_CARDS", false)) return;
        address customer = vm.addr(0xC0DE);
        address visaWallet = address(0x715A715A);
        CardProgram p = new CardProgram(address(this));
        p.setUp(USDC, WETH, address(new CardWallet()));
        PoolAdapter pool = new PoolAdapter(address(this), ROUTER, false);
        pool.setCaller(address(p), true);
        ChainlinkPrice px = new ChainlinkPrice(IAggregatorV3(ETH_USD), WETH, USDC);
        p.setAdapter(address(pool), true);
        p.setAsset(WETH, px, 1 hours, 100);
        p.setOperator(address(this), true);
        CardWallet w = CardWallet(payable(p.create(customer)));
        uint64 dl = uint64(block.timestamp + 60);
        bytes32 h = keccak256(abi.encode(w.TERMS_TYPEHASH(), visaWallet, uint128(500e6), uint64(1), dl));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(0xC0DE, keccak256(abi.encodePacked("\x19\x01", w.domainSeparator(), h)));
        w.setTerms(visaWallet, 500e6, 1, dl, abi.encodePacked(r, s, v));
        vm.deal(address(w), 1 ether);

        (uint256 price,) = px.latest();
        uint256 sell = 25.25e6 * 1e36 / price;               // 1% over a $25 payment
        CardWallet.Sale[] memory x = new CardWallet.Sale[](1);
        x[0] = CardWallet.Sale(WETH, sell, 25e6, address(pool), abi.encodePacked(WETH, uint24(500), USDC));
        uint256 g = gasleft();
        w.pay("coffee", 25e6, x);
        g -= gasleft();
        assertEq(IERC20(USDC).balanceOf(visaWallet), 25e6);
        assertLt(IERC20(USDC).balanceOf(address(w)), 0.5e6);
        console2.log("FORKCARDS paid $25 from ETH; change left (USDC units), gas", IERC20(USDC).balanceOf(address(w)), g);
    }
}
