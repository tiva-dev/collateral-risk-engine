// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {IPriceOracle, ISwapAdapter} from "../src/Interfaces.sol";

contract MockToken is ERC20 {
    uint8 internal immutable _dec;

    constructor(string memory n, uint8 d) ERC20(n, n) { _dec = d; }

    function decimals() public view override returns (uint8) { return _dec; }
    function mint(address to, uint256 a) external { _mint(to, a); }
}

contract MockOracle is IPriceOracle {
    uint256 public price;
    uint256 public updatedAt;

    function set(uint256 p) external { price = p; updatedAt = block.timestamp; }
    function setAt(uint256 p, uint256 t) external { price = p; updatedAt = t; }
    function latest() external view returns (uint256, uint256) { return (price, updatedAt); }
}

/// Sells at the oracle price less `haircutBps` (a stand-in for a DEX or exchange route).
contract MockAdapter is ISwapAdapter {
    MockOracle public oracle;
    uint256 public haircutBps;

    constructor(MockOracle o) { oracle = o; }

    function setHaircut(uint256 h) external { haircutBps = h; }

    function sell(address, address loanToken, uint256 amountIn, uint256, address to, bytes calldata)
        external returns (uint256 out)
    {
        out = amountIn * oracle.price() / 1e36 * (10_000 - haircutBps) / 10_000;
        MockToken(loanToken).mint(to, out);
    }
}

/// An adapter that tries to keep the collateral and pay nothing.
contract ThiefAdapter is ISwapAdapter {
    function sell(address, address, uint256, uint256, address, bytes calldata) external pure returns (uint256) {
        return 0;
    }
}
