"""Read-only JSON-RPC for Lombard Markets: the loan's debt and collateral as the market contract
holds them (never what a caller says they are)."""
from __future__ import annotations

import json
import urllib.request
from typing import Any

from app.onchain import evm

# Some public RPC endpoints sit behind bot filters that refuse Python's default user agent.
HEADERS = {"content-type": "application/json", "accept": "application/json", "user-agent": "rpc-client/1.0"}


def call(rpc: str, to: str, data: bytes, timeout: float = 20.0) -> bytes:
    if not rpc.startswith("https://"):
        raise ValueError("RPC endpoints must be https")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": to, "data": "0x" + data.hex()}, "latest"]}).encode()
    req = urllib.request.Request(rpc, data=body, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310 - https only (checked above)
        out = json.loads(r.read())
    if "error" in out:
        raise RuntimeError(f"eth_call failed: {str(out['error'])[:200]}")
    return bytes.fromhex(str(out["result"]).removeprefix("0x"))


def selector(signature: str) -> bytes:
    return evm.keccak256(signature.encode())[:4]


def _word(b: bytes, i: int) -> int:
    return int.from_bytes(b[32 * i:32 * i + 32], "big")


def loan_state(rpc: str, market: str, loan_id: int) -> dict[str, Any]:
    """loan(id): v1 and v2 share the head layout (offerId, borrower|vault, ..., open at 7, debt at 14)."""
    raw = call(rpc, market, selector("loan(uint256)") + evm.encode((loan_id, "uint256")))
    t = raw[_word(raw, 0):]
    return {"offer_id": _word(t, 0), "owner_or_vault": evm.checksum("0x" + t[32 + 12:64].hex()), "open": bool(_word(t, 7)),
            "call_deadline": _word(t, 4), "maturity": _word(t, 2),
            "debt": _word(t, 14), "levels": (_word(t, 8), _word(t, 9), _word(t, 10))}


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
    if not rpc.startswith("https://"):
        raise ValueError("RPC endpoints must be https")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(rpc, data=body, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310 - https only (checked above)
        out = json.loads(r.read())
    if "error" in out:
        raise RuntimeError(f"{method} failed: {str(out['error'])[:300]}")
    return out["result"]


def send(rpc: str, chain_id: int, key: int, to: str, data: bytes, value: int = 0) -> str:
    """Sign and send a transaction from ``key`` (the keeper). Gas is estimated first, so a call
    the contract would refuse is never sent."""
    sender = evm.address_of(key)
    tx = {"from": sender, "to": to, "data": "0x" + data.hex(), "value": hex(value)}
    gas = int(request(rpc, "eth_estimateGas", [tx]), 16)
    price = int(request(rpc, "eth_gasPrice", []), 16)
    nonce = int(request(rpc, "eth_getTransactionCount", [sender, "pending"]), 16)
    raw = evm.sign_legacy_tx(key, nonce=nonce, gas_price=price * 12 // 10 + 1, gas=gas * 12 // 10 + 10_000, to=to,
                             value=value, data=data, chain_id=chain_id)
    return str(request(rpc, "eth_sendRawTransaction", ["0x" + raw.hex()]))
