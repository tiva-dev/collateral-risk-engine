// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";

/// A test token for test networks with the decimals of the real one it stands in for (wrapped
/// bitcoin: 8). Minted by the owner. No value.
contract TestToken is ERC20, Ownable {
    uint8 private immutable _decimals;

    constructor(address owner_, string memory name_, string memory symbol_, uint8 decimals_)
        ERC20(name_, symbol_) Ownable(owner_) { _decimals = decimals_; }

    function decimals() public view override returns (uint8) { return _decimals; }

    function mint(address to, uint256 amount) external onlyOwner { _mint(to, amount); }
}
