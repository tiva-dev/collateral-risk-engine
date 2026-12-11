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

/// Delivers one unit less than sent, like xStocks (balances derived from shares round down).
contract RoundingToken is ERC20 {
    constructor() ERC20("ROUND", "ROUND") {}

    function mint(address to, uint256 a) external { _mint(to, a); }

    function _update(address from, address to, uint256 value) internal override {
        if (from != address(0) && to != address(0) && value > 1) {
            super._update(from, to, value - 1);
            super._update(from, address(0xdead), 1);
        } else {
            super._update(from, to, value);
        }
    }
}

/// Balances follow a multiplier (dividends paid as more tokens), like xStocks and Coinbase B20.
contract RebasingToken {
    string public name = "REBASE";
    string public symbol = "REBASE";
    uint8 public decimals = 18;
    uint256 public multiplier = 1e18;
    mapping(address => uint256) public raw;
    mapping(address => mapping(address => uint256)) public allowance;

    function setMultiplier(uint256 m) external { multiplier = m; }
    function mint(address to, uint256 a) external { raw[to] += a * 1e18 / multiplier; }
    function balanceOf(address a) external view returns (uint256) { return raw[a] * multiplier / 1e18; }

    function approve(address s, uint256 a) external returns (bool) { allowance[msg.sender][s] = a; return true; }

    function transfer(address to, uint256 a) external returns (bool) { _move(msg.sender, to, a); return true; }

    function transferFrom(address f, address to, uint256 a) external returns (bool) {
        if (allowance[f][msg.sender] != type(uint256).max) allowance[f][msg.sender] -= a;
        _move(f, to, a);
        return true;
    }

    function _move(address f, address to, uint256 a) internal {
        uint256 r = a * 1e18 / multiplier;
        raw[f] -= r;
        raw[to] += r;
    }
}
