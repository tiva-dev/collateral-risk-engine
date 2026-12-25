// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {IPriceOracle, ISaleAdapter} from "../src/Interfaces.sol";

contract Token is ERC20 {
    uint8 internal immutable _dec;
    uint256 public taxBps;

    constructor(string memory s, uint8 d) ERC20(s, s) {
        _dec = d;
    }

    function decimals() public view override returns (uint8) {
        return _dec;
    }

    function mint(address to, uint256 v) external {
        _mint(to, v);
    }

    function setTax(uint256 bps) external {
        taxBps = bps;
    }

    function _update(address from, address to, uint256 v) internal override {
        if (taxBps != 0 && from != address(0) && to != address(0)) {
            uint256 t = v * taxBps / 10_000;
            super._update(from, address(0xdead), t);
            v -= t;
        }
        super._update(from, to, v);
    }
}

contract Wrapped is Token("WETH", 18) {
    function deposit() external payable {
        _mint(msg.sender, msg.value);
    }
}

contract Feed is IPriceOracle {
    uint256 public price;
    uint256 public at;

    function set(uint256 p, uint256 t) external {
        (price, at) = (p, t);
    }

    function latest() external view returns (uint256, uint256) {
        return (price, at);
    }
}

/// A swap router: takes the token, pays USDC at ``price`` (USDC units per token unit, x1e36) less ``skimBps``.
contract Router {
    Token public usdc;
    uint256 public skimBps;
    uint256 public useBps = 10_000;

    constructor(Token u) {
        usdc = u;
    }

    function set(uint256 skim, uint256 use) external {
        (skimBps, useBps) = (skim, use);
    }

    function swap(Token token, uint256 amount, uint256 price, address to) external {
        amount = amount * useBps / 10_000;
        token.transferFrom(msg.sender, address(this), amount);
        usdc.mint(to, amount * price / 1e36 * (10_000 - skimBps) / 10_000);
    }
}

/// An adapter that keeps the token and pays nothing, or calls back into something first.
contract BadAdapter is ISaleAdapter {
    address public target;
    bytes public callback;
    bool public callbackWorked;
    bool public called;

    function aim(address t, bytes calldata c) external {
        (target, callback) = (t, c);
    }

    function sell(address token, uint256 amountIn, address usdc, bytes calldata) external returns (uint256 out) {
        ERC20(token).transferFrom(msg.sender, address(this), amountIn);
        if (target != address(0)) (called, callbackWorked) = (true, _call());
        out = ERC20(usdc).balanceOf(address(this));
        ERC20(usdc).approve(msg.sender, out);
    }

    function _call() internal returns (bool ok) {
        (ok,) = target.call(callback);
    }
}
