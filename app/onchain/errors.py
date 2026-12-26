"""The contracts' refusals by name, so that a log or an alarm says NotUpdater and not 0x9a280f39 (26 Dec 2026)."""
from __future__ import annotations

import re
from functools import cache

from app.onchain import evm

ERRORS = (
    "AdminOnly()", "AlreadyDone()", "AlreadyInitialized()", "AlreadySet()", "BadDestination()", "BadFeed()", "BadLevels()", "BadPath()", "BadPrice()",
    "BadPrice(address)", "BadQuote()", "BadSignature()", "BadStep()", "BadValue()", "Closed()", "CollateralNotAllowed()", "CreationPaused()",
    "DeployFailed()", "Exists()", "Expired()", "LossLimit()", "NoImplementation()", "NoPrice()", "NoValue()", "NonceUsed()", "NotABridge()",
    "NotADestination()", "NotALend()", "NotAVault()", "NotAVenue()", "NotAWithdrawalAddress()", "NotAccepted(address)", "NotAllowed()", "NotCaller()",
    "NotEnabled()", "NotFlashing()", "NotGuardian()", "NotKeeper()", "NotLiquidatable()", "NotListed()", "NotMaker()", "NotMarket()", "NotMarkets()",
    "NotOperator()", "NotOwner()", "NotReady()", "NotUpdater()", "NotUsdc()", "NotUsdt()", "NotVenue()", "OnPause()", "OutsideOraclesOnly()",
    "OverCap()", "OverLimit()", "OverLtv()", "OwnableInvalidOwner(address)", "OwnableUnauthorizedAccount(address)", "OwnerOnly()", "Pending()",
    "Pledged()", "Refinancing()", "RouteFailed(bytes)", "SameKey()", "SendFailed()", "Short()", "Short(address)", "SoldTooLittle()", "SoldTooMuch()",
    "StaleOracle()", "TooCostly()", "TooLittle(uint256,uint256)", "TooLong()", "TooMany()", "TooMuch()", "TooRisky()", "Used()", "VaultBusy()",
)


@cache
def _names() -> dict[str, str]:
    return {evm.keccak256(e.encode())[:4].hex(): e.partition("(")[0] for e in ERRORS}


def named(text: str) -> str:
    """What the node said, with the refusal's name in front if it is one of ours."""
    names = [n for x in re.findall(r"0x([0-9a-fA-F]{8})(?:[0-9a-fA-F]{64})*(?![0-9a-fA-F])", text) if (n := _names().get(x.lower()))]
    return f"{names[0]}: {text}" if names else text
