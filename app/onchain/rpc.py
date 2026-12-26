"""Read-only JSON-RPC for Lombard Markets: the loan's debt and collateral as the market contract
holds them (never what a caller says they are)."""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from app.onchain import errors, evm

# Some public RPC endpoints sit behind bot filters that refuse Python's default user agent.
HEADERS = {"content-type": "application/json", "accept": "application/json", "user-agent": "rpc-client/1.0"}


MAX_GAS = 15_000_000                 # units, for one of our transactions
GAS_CEILING_GWEI = {1: 300, 11155111: 300}      # what we pay at most, whatever the RPC says the price is
DEFAULT_CEILING_GWEI = 2_000
STUCK_AFTER = 600                    # seconds: then the next transaction replaces the one everything waits behind
_waiting: dict[tuple[int, str], tuple[int, float]] = {}
LAG = 60                             # seconds a node behind a public RPC may not know yet what we sent through another one
_sent: dict[tuple[int, str], tuple[int, float]] = {}         # the last number we used, and when
_one_at_a_time = threading.Lock()
_locks: dict[tuple[int, str], threading.Lock] = {}


class Reverted(RuntimeError):
    """The contract itself refused. Any other error says nothing about the contract."""


# How networks' nodes word a contract's refusal without code 3. A node's own failure ("handler panicked") is not one.
REFUSED = re.compile(r"execution revert|vm execution error|vm exception|reverted 0x|transaction revert", re.IGNORECASE)


def _post(rpc: str, method: str, params: list[Any], timeout: float) -> Any:
    if not rpc.startswith("https://"):
        raise ValueError("RPC endpoints must be https")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for attempt in range(3):
        req = urllib.request.Request(rpc, data=body, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310 - https only (checked above)
                out = json.loads(r.read())
        except urllib.error.HTTPError as exc:
            if attempt == 2 or exc.code not in (429, 500, 502, 503, 504) or method == "eth_sendRawTransaction":
                raise
        else:
            err = out.get("error")
            if not err:
                return out["result"]
            text = str(err)
            if (isinstance(err, dict) and err.get("code") == 3) or REFUSED.search(text):
                raise Reverted(f"{method} failed: {errors.named(text[:300])}")
            if attempt == 2 or not any(w in text.lower() for w in ("rate", "limit", "too many", "timeout", "temporar")):
                raise RuntimeError(f"{method} failed: {text[:300]}")
        time.sleep(0.5 * (attempt + 1))
    raise AssertionError("unreachable")


def call(rpc: str, to: str, data: bytes, timeout: float = 20.0) -> bytes:
    return bytes.fromhex(str(_post(rpc, "eth_call", [{"to": to, "data": "0x" + data.hex()}, "latest"], timeout)).removeprefix("0x"))


def selector(signature: str) -> bytes:
    return evm.keccak256(signature.encode())[:4]


def _word(b: bytes, i: int) -> int:
    return int.from_bytes(b[32 * i:32 * i + 32], "big")


def loan_state(rpc: str, market: str, loan_id: int) -> dict[str, Any]:
    """loan(id): v1 and v2 share the head layout (offerId, borrower|vault, ..., open at 7, debt at 14)."""
    raw = call(rpc, market, selector("loan(uint256)") + evm.encode((loan_id, "uint256")))
    t = raw[_word(raw, 0):]
    if len(raw) < 32 or len(t) < 15 * 32:                # an empty answer is a node that isn't ready, never a closed loan
        raise RuntimeError(f"loan {loan_id}: the network answered {len(raw)} bytes")
    return {"offer_id": _word(t, 0), "owner_or_vault": evm.checksum("0x" + t[32 + 12:64].hex()), "open": bool(_word(t, 7)),
            "call_deadline": _word(t, 4), "maturity": _word(t, 2),
            "debt": _word(t, 14), "levels": (_word(t, 8), _word(t, 9), _word(t, 10)),
            "pending_call": _word(t, 11) if _word(t, 5) else 0,
            "pending": [_word(t, i) for i in (11, 12, 13)] if _word(t, 5) else None,
            "withdrawals": _word(t, 21) if len(t) >= 22 * 32 else None,
            "opened": (_word(t, 17), _word(t, 18), _word(t, 19)) if len(t) >= 20 * 32 else None}


def collateral(rpc: str, market: str, loan_id: int) -> tuple[list[str], list[int]]:
    """collateral(id) -> (address[], uint256[]) in token units."""
    raw = call(rpc, market, selector("collateral(uint256)") + evm.encode((loan_id, "uint256")))
    a_off, q_off = _word(raw, 0), _word(raw, 1)
    n = _word(raw[a_off:], 0)
    assets = [evm.checksum("0x" + raw[a_off + 32 * (i + 1) + 12:a_off + 32 * (i + 2)].hex()) for i in range(n)]
    amounts = [_word(raw[q_off:], i + 1) for i in range(n)]
    return assets, amounts


def balance_of(rpc: str, token: str, holder: str) -> int:
    raw = call(rpc, token, selector("balanceOf(address)") + evm.encode((holder, "address")))
    return _word(raw, 0)


def native_balance(rpc: str, holder: str) -> int:
    return int(str(request(rpc, "eth_getBalance", [holder, "latest"])), 16)


def held(rpc: str, token: str, holder: str, wrapped_native: str | None = None) -> int:
    """What a vault holds of ``token`` as the market counts it: the token balance, plus the native coin
    for the chain's wrapped native token (vault v2: ETH sent as ETH counts as WETH)."""
    out = balance_of(rpc, token, holder)
    if wrapped_native and token.lower() == wrapped_native.lower():
        out += native_balance(rpc, holder)
    return out


def vault_of(rpc: str, factory: str, owner: str) -> str:
    """VaultFactory.vaultOf(owner): the owner's vault address (it may not be deployed yet)."""
    raw = call(rpc, factory, selector("vaultOf(address)") + evm.encode((owner, "address")))
    return evm.checksum("0x" + raw[12:32].hex())


def request(rpc: str, method: str, params: list[Any], timeout: float = 20.0) -> Any:
    return _post(rpc, method, params, timeout)


def gas_ceiling(chain_id: int) -> int:
    return GAS_CEILING_GWEI.get(chain_id, DEFAULT_CEILING_GWEI) * 10**9


def gas_price(rpc: str, chain_id: int) -> int:
    """A fifth over the network's price. An absurd one is refused: the RPC doesn't decide what we spend."""
    price = int(request(rpc, "eth_gasPrice", []), 16) * 12 // 10 + 1
    if price > gas_ceiling(chain_id):
        raise RuntimeError(f"gas price {price / 1e9:.0f} gwei is over the ceiling for network {chain_id}")
    return price


def gas_limit(estimate: int) -> int:
    gas = estimate * 12 // 10 + 10_000
    if gas > MAX_GAS:
        raise RuntimeError(f"{gas} gas is over the limit for one transaction")
    return gas


def send(rpc: str, chain_id: int, key: int, to: str, data: bytes, value: int = 0) -> str:
    """Sign and send a transaction from ``key`` (the keeper). Gas is estimated first, so a call
    the contract would refuse is never sent."""
    sender = evm.address_of(key)
    with _one_at_a_time:
        lock = _locks.setdefault((chain_id, sender), threading.Lock())
    with lock:                                           # two threads with one key would take the same number
        return _send(rpc, chain_id, key, sender, to, data, value)


def _send(rpc: str, chain_id: int, key: int, sender: str, to: str, data: bytes, value: int) -> str:
    tx = {"from": sender, "to": to, "data": "0x" + data.hex(), "value": hex(value)}
    gas = gas_limit(int(request(rpc, "eth_estimateGas", [tx]), 16))
    price = gas_price(rpc, chain_id)
    nonce = int(request(rpc, "eth_getTransactionCount", [sender, "pending"]), 16)
    mined = int(request(rpc, "eth_getTransactionCount", [sender, "latest"]), 16)
    last = _sent.get((chain_id, sender))
    if last and time.time() - last[1] < LAG:             # else a node that lags gives the same number twice, and the second
        nonce = max(nonce, last[0] + 1)                  # transaction is refused, or takes the place of the first (a margin call)
    seen = _waiting.get((chain_id, sender))
    if nonce <= mined:
        _waiting.pop((chain_id, sender), None)
    elif seen is None or seen[0] != mined:
        _waiting[(chain_id, sender)] = (mined, time.time())
    elif time.time() - seen[1] > STUCK_AFTER:           # sent at a price nobody takes any more: this one goes instead
        nonce, price = mined, min(price * 3 // 2, gas_ceiling(chain_id))
        _waiting[(chain_id, sender)] = (mined, time.time())       # the next one waits behind this, and doesn't replace it
    raw = evm.sign_legacy_tx(key, nonce=nonce, gas_price=price, gas=gas, to=to, value=value, data=data, chain_id=chain_id)
    out = str(request(rpc, "eth_sendRawTransaction", ["0x" + raw.hex()]))
    _sent[(chain_id, sender)] = (nonce, time.time())
    return out
