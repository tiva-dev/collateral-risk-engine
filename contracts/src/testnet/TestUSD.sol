// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.24;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";

/// Lombard test dollar for test networks (6 decimals, minted by the owner). No value.
contract TestUSD is ERC20, Ownable {
    constructor(address owner_) ERC20("Lombard Test USD", "tUSD") Ownable(owner_) {}

    function decimals() public pure override returns (uint8) { return 6; }

    function mint(address to, uint256 amount) external onlyOwner { _mint(to, amount); }
}
