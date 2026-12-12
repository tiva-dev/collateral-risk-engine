"""Lombard's risk signers held in Cloud KMS instead of Secret Manager (the key never leaves KMS).

EVM: a ``EC_SIGN_SECP256K1_SHA256`` key. KMS signs the 32-byte digest it is given (here the EIP-712
digest, passed in the ``sha256`` field: KMS signs those bytes as they are) and returns DER; the
signature is brought to low-s and its recovery id found by recovering against the key's own
address. Solana: an ``EC_SIGN_ED25519`` key signs the raw message.

Set ``CRI_MARKETS_RISK_SIGNER_KMS`` (EVM) or ``CRI_MARKETS_SOLANA_RISK_SIGNER_KMS`` (Solana) to the
key version's resource name to use it; otherwise the Secret Manager key is used as today.
Changing signer means telling each market contract its new signer address (an owner action).
"""

from __future__ import annotations

import base64
import os
from typing import Any

from app.onchain import evm

KMS = "https://cloudkms.googleapis.com/v1"


def _post(url: str, body: dict[str, Any]) -> dict[str, Any]:
    import httpx

    from app.platform.gcp import access_token
    r = httpx.post(url, json=body, headers={"Authorization": f"Bearer {access_token()}"}, timeout=15.0)
    r.raise_for_status()
    return dict(r.json())


def _get(url: str) -> dict[str, Any]:
    import httpx

    from app.platform.gcp import access_token
    r = httpx.get(url, headers={"Authorization": f"Bearer {access_token()}"}, timeout=15.0)
    r.raise_for_status()
    return dict(r.json())


def _der_ints(der: bytes) -> tuple[int, int]:
    """r and s from a DER ECDSA signature (SEQUENCE of two INTEGERs)."""
    if der[0] != 0x30:
        raise ValueError("not a DER signature")
    i = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7F)
    out = []
    for _ in range(2):
        if der[i] != 0x02:
            raise ValueError("not a DER integer")
        n = der[i + 1]
        out.append(int.from_bytes(der[i + 2:i + 2 + n], "big"))
        i += 2 + n
    return out[0], out[1]


def _pem_body(pem: str) -> bytes:
    return base64.b64decode("".join(x for x in pem.strip().splitlines() if not x.startswith("-----")))


def evm_address_from_pem(pem: str) -> str:
    """The Ethereum address of a secp256k1 public key in PEM (SubjectPublicKeyInfo ends with 04||X||Y)."""
    raw = _pem_body(pem)[-65:]
    if raw[0] != 4:
        raise ValueError("not an uncompressed secp256k1 key")
    return evm.checksum("0x" + evm.keccak256(raw[1:])[-20:].hex())


def ed25519_public_from_pem(pem: str) -> bytes:
    return _pem_body(pem)[-32:]


class KmsEvmSigner:
    def __init__(self, name: str, post: Any = _post, get: Any = _get) -> None:
        self.name, self._post = name, post
        self.address = evm_address_from_pem(get(f"{KMS}/{name}/publicKey")["pem"])

    def sign_digest(self, digest: bytes) -> evm.Signature:
        out = self._post(f"{KMS}/{self.name}:asymmetricSign", {"digest": {"sha256": base64.b64encode(digest).decode()}})
        r, s = _der_ints(base64.b64decode(out["signature"]))
        if s > evm._N // 2:                                    # low-s (EIP-2), which OpenZeppelin requires
            s = evm._N - s
        for v in (27, 28):
            raw = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes([v])
            try:
                if evm.recover(digest, raw) == self.address:
                    return evm.Signature(r, s, v)
            except ValueError:
                continue
        raise ValueError("KMS signature does not recover to the key's address")


class KmsEd25519Signer:
    def __init__(self, name: str, post: Any = _post, get: Any = _get) -> None:
        self.name, self._post = name, post
        self.public_key = ed25519_public_from_pem(get(f"{KMS}/{name}/publicKey")["pem"])

    def sign(self, message: bytes) -> tuple[bytes, bytes]:
        out = self._post(f"{KMS}/{self.name}:asymmetricSign", {"data": base64.b64encode(message).decode()})
        return base64.b64decode(out["signature"]), self.public_key


_cache: dict[str, Any] = {}


def evm_signer() -> KmsEvmSigner | None:
    name = os.environ.get("CRI_MARKETS_RISK_SIGNER_KMS")
    if not name:
        return None
    if name not in _cache:
        _cache[name] = KmsEvmSigner(name)
    return _cache[name]  # type: ignore[no-any-return]


def solana_signer() -> KmsEd25519Signer | None:
    name = os.environ.get("CRI_MARKETS_SOLANA_RISK_SIGNER_KMS")
    if not name:
        return None
    if name not in _cache:
        _cache[name] = KmsEd25519Signer(name)
    return _cache[name]  # type: ignore[no-any-return]
