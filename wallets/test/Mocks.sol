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

/// Uniswap's quoter and router in one, as the wallet service calls them. A route is one constant-product pool of dollars,
/// named by its whole path; the dollars paid out are the contract's own.
contract Pools {
    struct Params {
        bytes path;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
    }

    mapping(bytes32 => uint256[2]) public pool;
    uint256 public skimBps;

    function set(bytes calldata path, uint256 tokens, uint256 dollars) external {
        pool[keccak256(path)] = [tokens, dollars];
    }

    /// The router pays this much less than the quoter says: a price that moved in between.
    function skim(uint256 bps) external {
        skimBps = bps;
    }

    function quoteExactInput(bytes memory path, uint256 amountIn)
        public
        view
        returns (uint256 out, uint160[] memory after_, uint32[] memory ticks, uint256 gas)
    {
        uint256[2] memory p = pool[keccak256(path)];
        require(p[0] != 0, "no pool");
        amountIn = amountIn * 9995 / 10_000;
        out = p[1] * amountIn / (p[0] + amountIn);
        (after_, ticks, gas) = (new uint160[](1), new uint32[](1), 0);
    }

    function exactInput(Params calldata s) external payable returns (uint256 out) {
        (out,,,) = quoteExactInput(s.path, s.amountIn);
        out = out * (10_000 - skimBps) / 10_000;
        require(out >= s.amountOutMinimum, "too little");
        uint256[2] storage p = pool[keccak256(s.path)];
        (p[0], p[1]) = (p[0] + s.amountIn, p[1] - out);
        ERC20(address(bytes20(s.path[:20]))).transferFrom(msg.sender, address(this), s.amountIn);
        ERC20(address(bytes20(s.path[s.path.length - 20:]))).transfer(s.recipient, out);
    }
}

/// Multicall3's aggregate3.
contract Many {
    struct Call {
        address target;
        bool allowFailure;
        bytes callData;
    }

    struct Result {
        bool success;
        bytes returnData;
    }

    function aggregate3(Call[] calldata calls) external payable returns (Result[] memory r) {
        r = new Result[](calls.length);
        for (uint256 i; i < calls.length; ++i) {
            (r[i].success, r[i].returnData) = calls[i].target.call(calls[i].callData);
            require(r[i].success || calls[i].allowFailure, "failed");
        }
    }
}
