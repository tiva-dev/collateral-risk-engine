"""The wallet contracts from the back end: addresses, signed messages and calldata (wallets/src)."""
from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from app.onchain import evm, rpc

NATIVE = "0x" + "0" * 40
EVERYTHING = 2**256 - 1
PROXY_HASH = evm.keccak256(bytes.fromhex("67363d3d37363d34f03d5260086018f3"))
TRANSFER_TYPE = b"Transfer(address token,uint256 amount,address to,uint256 nonce,uint256 deadline)"
PRICE_TYPE = b"Price(address token,uint256 price,uint64 at)"
CONNECT_TYPE = b"Connect(address user,uint256 dailyLimit,uint256 nonce,uint256 deadline)"


@cache
def networks() -> dict[str, dict[str, Any]]:
    """Networks the hub is deployed on: {rpc, chain_id, hub, usdc, usdc_decimals, wrapped_native, master, tokens}."""
    return {p.stem: json.loads(p.read_text()) for p in sorted((Path(__file__).parent / "networks").glob("*.json"))}


def _addr(b: bytes) -> str:
    return evm.checksum("0x" + b[-20:].hex())


def _bytes(a: str) -> bytes:
    return bytes.fromhex(a[2:])


def create3(deployer: str, salt: bytes) -> str:
    proxy = evm.keccak256(b"\xff" + _bytes(deployer) + salt + PROXY_HASH)[-20:]
    return _addr(evm.keccak256(b"\xd6\x94" + proxy + b"\x01"))


def _dyn(b: bytes) -> bytes:
    return evm.encode((len(b), "uint256")) + b + b"\0" * (-len(b) % 32)


def wallet_address(hub: str, owner: str, ref: bytes) -> str:
    """WalletHub.walletOf, without the network: known before the wallet exists anywhere."""
    salt = evm.keccak256(evm.encode((96, "uint256"), (owner, "address"), (ref, "bytes32")) + _dyn(b"tiva-wallet-v1"))
    return create3(hub, salt)


def child_address(hub: str, parent: str, ref: bytes, auto_sweep: bool) -> str:
    salt = evm.keccak256(evm.encode((128, "uint256"), (parent, "address"), (ref, "bytes32"), (int(auto_sweep), "uint256"))
                         + _dyn(b"tiva-child-v1"))
    return create3(hub, salt)


def onchain_ref(tenant_id: str, ref: str) -> bytes:
    """A partner's own reference can't collide with another partner's."""
    return evm.keccak256(json.dumps(["tiva-ref-v1", tenant_id, ref]).encode())


def debit_id(wallet_id: str, reference: str) -> bytes:
    """The same payment always has the same id, and the contract takes an id once: a retry can't pay twice."""
    return evm.keccak256(json.dumps(["tiva-debit-v1", wallet_id, reference]).encode())


# ---------------------------------------------------------------------------- signed messages

def transfer_typed_data(chain_id: int, wallet: str, token: str, amount: int, to: str, nonce: int, deadline: int) -> dict[str, Any]:
    """What the owner's wallet shows and signs (eth_signTypedData_v4)."""
    fields = {"EIP712Domain": [("name", "string"), ("version", "string"), ("chainId", "uint256"), ("verifyingContract", "address")],
              "Transfer": [("token", "address"), ("amount", "uint256"), ("to", "address"), ("nonce", "uint256"), ("deadline", "uint256")]}
    return {"domain": {"name": "Tiva Wallet", "version": "1", "chainId": chain_id, "verifyingContract": wallet},
            "primaryType": "Transfer", "types": {k: [{"name": n, "type": t} for n, t in v] for k, v in fields.items()},
            "message": {"token": token, "amount": str(amount), "to": to, "nonce": str(nonce), "deadline": str(deadline)}}


def transfer_digest(chain_id: int, wallet: str, token: str, amount: int, to: str, nonce: int, deadline: int) -> bytes:
    body = evm.keccak256(evm.keccak256(TRANSFER_TYPE) + evm.encode(
        (token, "address"), (amount, "uint256"), (to, "address"), (nonce, "uint256"), (deadline, "uint256")))
    return evm.typed_digest(evm.domain_separator("Tiva Wallet", "1", chain_id, wallet), body)


def connect_typed_data(chain_id: int, connected: str, user: str, daily_limit: int, nonce: int, deadline: int) -> dict[str, Any]:
    fields = {"EIP712Domain": [("name", "string"), ("version", "string"), ("chainId", "uint256"), ("verifyingContract", "address")],
              "Connect": [("user", "address"), ("dailyLimit", "uint256"), ("nonce", "uint256"), ("deadline", "uint256")]}
    return {"domain": {"name": "Tiva Connected Wallets", "version": "1", "chainId": chain_id, "verifyingContract": connected},
            "primaryType": "Connect", "types": {k: [{"name": n, "type": t} for n, t in v] for k, v in fields.items()},
            "message": {"user": user, "dailyLimit": str(daily_limit), "nonce": str(nonce), "deadline": str(deadline)}}


def connect_digest(chain_id: int, connected: str, user: str, daily_limit: int, nonce: int, deadline: int) -> bytes:
    body = evm.keccak256(evm.keccak256(CONNECT_TYPE) + evm.encode(
        (user, "address"), (daily_limit, "uint256"), (nonce, "uint256"), (deadline, "uint256")))
    return evm.typed_digest(evm.domain_separator("Tiva Connected Wallets", "1", chain_id, connected), body)


def price_digest(chain_id: int, hub: str, token: str, price: int, at: int) -> bytes:
    body = evm.keccak256(evm.keccak256(PRICE_TYPE) + evm.encode((token, "address"), (price, "uint256"), (at, "uint64")))
    return evm.typed_digest(evm.domain_separator("Tiva Wallets", "1", chain_id, hub), body)


def sign(key: int, digest: bytes) -> bytes:
    s = evm.sign_digest(key, digest)
    return s.r.to_bytes(32, "big") + s.s.to_bytes(32, "big") + bytes([s.v])


# ---------------------------------------------------------------------------- calldata

def _sale(s: dict[str, Any]) -> bytes:
    data = _dyn(s.get("data") or b"")
    quote = evm.encode((s.get("price", 0), "uint256"), (s.get("at", 0), "uint64"), (96, "uint256")) + _dyn(s.get("sig") or b"")
    return (evm.encode((s["token"], "address"), (s["amount_in"], "uint256"), (s.get("min_out", 0), "uint256"),
                       (s["adapter"], "address"), (192, "uint256"), (192 + len(data), "uint256")) + data + quote)


def _sales(sales: list[dict[str, Any]]) -> bytes:
    items = [_sale(s) for s in sales]
    heads, at = b"", 32 * len(items)
    for i in items:
        heads += evm.encode((at, "uint256"))
        at += len(i)
    return evm.encode((len(items), "uint256")) + heads + b"".join(items)


def debit_calldata(did: bytes, to: str, amount: int, sales: list[dict[str, Any]]) -> bytes:
    return (rpc.selector("debit(bytes32,address,uint256,(address,uint256,uint256,address,bytes,(uint256,uint64,bytes))[])")
            + evm.encode((did, "bytes32"), (to, "address"), (amount, "uint256"), (128, "uint256")) + _sales(sales))


def connected_debit_calldata(did: bytes, user: str, to: str, amount: int, from_usdc: int, sales: list[dict[str, Any]]) -> bytes:
    """ConnectedWallets.debit: from a wallet the user already had."""
    return (rpc.selector("debit(bytes32,address,address,uint256,uint256,(address,uint256,uint256,address,bytes,(uint256,uint64,bytes))[])")
            + evm.encode((did, "bytes32"), (user, "address"), (to, "address"), (amount, "uint256"), (from_usdc, "uint256"), (192, "uint256"))
            + _sales(sales))


def connect_calldata(user: str, daily_limit: int, nonce: int, deadline: int, sig: bytes) -> bytes:
    return (rpc.selector("connect(address,uint128,uint64,uint256,bytes)")
            + evm.encode((user, "address"), (daily_limit, "uint256"), (nonce, "uint64"), (deadline, "uint256"), (160, "uint256")) + _dyn(sig))


def disconnect_calldata(through_nonce: int) -> bytes:
    """The user sends this one themselves; it works at once."""
    return rpc.selector("disconnect(uint64)") + evm.encode((through_nonce, "uint64"))


def approve_calldata(spender: str, amount: int) -> bytes:
    return rpc.selector("approve(address,uint256)") + evm.encode((spender, "address"), (amount, "uint256"))


def connected_debited_calldata(user: str, did: bytes) -> bytes:
    return rpc.selector("debited(address,bytes32)") + evm.encode((user, "address"), (did, "bytes32"))


def transfer_calldata(token: str, amount: int, to: str, nonce: int, deadline: int, sig: bytes) -> bytes:
    return (rpc.selector("transferOut(address,uint256,address,uint256,uint256,bytes)")
            + evm.encode((token, "address"), (amount, "uint256"), (to, "address"), (nonce, "uint256"), (deadline, "uint256"),
                         (192, "uint256")) + _dyn(sig))


def create_calldata(owner: str, ref: bytes) -> bytes:
    return rpc.selector("create(address,bytes32)") + evm.encode((owner, "address"), (ref, "bytes32"))


def create_child_calldata(parent: str, ref: bytes, auto_sweep: bool) -> bytes:
    return (rpc.selector("createChild(address,bytes32,bool)")
            + evm.encode((parent, "address"), (ref, "bytes32"), (int(auto_sweep), "uint256")))


def debited_calldata(did: bytes) -> bytes:
    return rpc.selector("debited(bytes32)") + did


def operator_calldata(who: str) -> bytes:
    return rpc.selector("operator(address)") + evm.encode((who, "address"))


def used_nonce_calldata(nonce: int) -> bytes:
    return rpc.selector("usedNonce(uint256)") + evm.encode((nonce, "uint256"))


def voided_calldata(nonce: int) -> bytes:
    return rpc.selector("voided(uint256)") + evm.encode((nonce, "uint256"))


def to_parent_calldata(token: str, amount: int) -> bytes:
    return rpc.selector("toParent(address,uint256)") + evm.encode((token, "address"), (amount, "uint256"))
