"""Ethereum signing for Lombard Markets: Keccak-256, secp256k1 ECDSA (RFC 6979) and EIP-712.

Standard library only. Lombard's risk signer signs the loan terms, level updates and
withdrawals that LombardMarket checks (contracts/src/LombardMarket.sol). On test networks the
key comes from Secret Manager; for real funds the signer moves to Cloud KMS (secp256k1 keys in
an HSM), so no process holds the key. This pure-Python signer is not constant-time.
"""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------- Keccak-256

_RC = [0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000, 0x000000000000808B,
       0x0000000080000001, 0x8000000080008081, 0x8000000000008009, 0x000000000000008A, 0x0000000000000088,
       0x0000000080008009, 0x000000008000000A, 0x000000008000808B, 0x800000000000008B, 0x8000000000008089,
       0x8000000000008003, 0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
       0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008]
_ROT = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61], [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]]
_M = (1 << 64) - 1


def _rol(x: int, n: int) -> int:
    return ((x << n) | (x >> (64 - n))) & _M if n else x


def _f1600(a: list[list[int]]) -> None:
    for rc in _RC:
        c = [a[x][0] ^ a[x][1] ^ a[x][2] ^ a[x][3] ^ a[x][4] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5):
                a[x][y] ^= d[x]
        b = [[0] * 5 for _ in range(5)]
        for x in range(5):
            for y in range(5):
                b[y][(2 * x + 3 * y) % 5] = _rol(a[x][y], _ROT[x][y])
        for x in range(5):
            for y in range(5):
                a[x][y] = b[x][y] ^ ((~b[(x + 1) % 5][y]) & b[(x + 2) % 5][y])
        a[0][0] ^= rc


def keccak256(data: bytes) -> bytes:
    rate = 136
    msg = bytearray(data) + b"\0" * (rate - len(data) % rate)
    msg[len(data)] ^= 0x01
    msg[-1] ^= 0x80                      # the same byte when only one is left to pad (135 mod 136): 0x81
    a = [[0] * 5 for _ in range(5)]
    for off in range(0, len(msg), rate):
        block = msg[off:off + rate]
        for i in range(rate // 8):
            a[i % 5][i // 5] ^= int.from_bytes(block[8 * i:8 * i + 8], "little")
        _f1600(a)
    return b"".join(a[i % 5][i // 5].to_bytes(8, "little") for i in range(4))


# ---------------------------------------------------------------------------- secp256k1

_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
      0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def _add(p: tuple[int, int] | None, q: tuple[int, int] | None) -> tuple[int, int] | None:
    if p is None:
        return q
    if q is None:
        return p
    if p[0] == q[0] and (p[1] + q[1]) % _P == 0:
        return None
    if p == q:
        lam = 3 * p[0] * p[0] * pow(2 * p[1], -1, _P) % _P
    else:
        lam = (q[1] - p[1]) * pow(q[0] - p[0], -1, _P) % _P
    x = (lam * lam - p[0] - q[0]) % _P
    return x, (lam * (p[0] - x) - p[1]) % _P


def _mul(k: int, p: tuple[int, int]) -> tuple[int, int]:
    r: tuple[int, int] | None = None
    q: tuple[int, int] | None = p
    while k:
        if k & 1:
            r = _add(r, q)
        q = _add(q, q)
        k >>= 1
    assert r is not None
    return r


def address_of(private_key: int) -> str:
    x, y = _mul(private_key, _G)
    return checksum("0x" + keccak256(x.to_bytes(32, "big") + y.to_bytes(32, "big"))[-20:].hex())


def checksum(addr: str) -> str:
    a = addr.lower().removeprefix("0x")
    h = keccak256(a.encode()).hex()
    return "0x" + "".join(c.upper() if c.isalpha() and int(h[i], 16) >= 8 else c for i, c in enumerate(a))


def _rfc6979_k(key: int, digest: bytes) -> int:
    x = key.to_bytes(32, "big")
    h = (int.from_bytes(digest, "big") % _N).to_bytes(32, "big")
    v, k = b"\x01" * 32, b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        t = int.from_bytes(v, "big")
        if 1 <= t < _N:
            return t
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


@dataclass(frozen=True)
class Signature:
    r: int
    s: int
    v: int  # 27 or 28

    def hex(self) -> str:
        """65 bytes r || s || v, as LombardMarket and OpenZeppelin ECDSA.recover expect."""
        return "0x" + (self.r.to_bytes(32, "big") + self.s.to_bytes(32, "big") + bytes([self.v])).hex()


def sign_digest(private_key: int, digest: bytes) -> Signature:
    if not 1 <= private_key < _N or len(digest) != 32:
        raise ValueError("bad key or digest")
    z = int.from_bytes(digest, "big")
    k = _rfc6979_k(private_key, digest)
    rx, ry = _mul(k, _G)
    r = rx % _N
    s = pow(k, -1, _N) * (z + r * private_key) % _N
    if r == 0 or s == 0:
        raise ValueError("retry")
    rec = (ry & 1) | (2 if rx >= _N else 0)
    if s > _N // 2:  # low-s (EIP-2), which OpenZeppelin requires
        s = _N - s
        rec ^= 1
    return Signature(r, s, 27 + rec)


def personal_digest(message: str) -> bytes:
    """EIP-191 digest of a text message, as wallets' personal_sign computes it."""
    m = message.encode()
    return keccak256(b"\x19Ethereum Signed Message:\n" + str(len(m)).encode() + m)


def recover(digest: bytes, signature: bytes) -> str:
    """The address that signed ``digest`` (65-byte r||s||v, v 27/28 or 0/1); raises ValueError if invalid."""
    if len(signature) != 65 or len(digest) != 32:
        raise ValueError("a signature is 65 bytes")
    r, s, v = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:64], "big"), signature[64]
    v = v - 27 if v >= 27 else v
    if not (1 <= r < _N and 1 <= s <= _N // 2 and v in (0, 1)):
        raise ValueError("signature out of range")
    y2 = (pow(r, 3, _P) + 7) % _P
    y = pow(y2, (_P + 1) // 4, _P)
    if y * y % _P != y2:
        raise ValueError("no point for r")
    if y & 1 != v:
        y = _P - y
    z = int.from_bytes(digest, "big")
    ri = pow(r, -1, _N)
    q = _add(_mul(s * ri % _N, (r, y)), _mul((-z * ri) % _N, _G))
    if q is None:
        raise ValueError("invalid signature")
    return checksum("0x" + keccak256(q[0].to_bytes(32, "big") + q[1].to_bytes(32, "big"))[-20:].hex())


def parse_private_key(text: str) -> int:
    k = int(text.strip().removeprefix("0x"), 16)
    if not 1 <= k < _N:
        raise ValueError("not a secp256k1 private key")
    return k


# ---------------------------------------------------------------------------- EIP-712

def _word(v: Any, typ: str) -> bytes:
    if typ == "address":
        return int(str(v), 16).to_bytes(32, "big")
    if typ == "bytes32":
        b = bytes.fromhex(str(v).removeprefix("0x")) if isinstance(v, str) else bytes(v)
        if len(b) != 32:
            raise ValueError("bytes32")
        return b
    if typ.startswith("uint"):
        n = int(v)
        if n < 0 or n >= 1 << int(typ[4:] or 256):
            raise ValueError(f"{typ} out of range")
        return n.to_bytes(32, "big")
    if typ == "string":
        return keccak256(str(v).encode())
    if typ == "bool":
        return (1 if v else 0).to_bytes(32, "big")
    raise ValueError(typ)


def encode(*pairs: tuple[Any, str]) -> bytes:
    return b"".join(_word(v, t) for v, t in pairs)


def domain_separator(name: str, version: str, chain_id: int, contract: str) -> bytes:
    th = keccak256(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
    return keccak256(th + encode((name, "string"), (version, "string"), (chain_id, "uint256"), (contract, "address")))


def typed_digest(domain: bytes, struct_hash: bytes) -> bytes:
    return keccak256(b"\x19\x01" + domain + struct_hash)


# ---------------------------------------------------------------------------- LombardMarket types

LEVELS_TYPE = b"Levels(uint16 callBps,uint16 liquidationBps,uint16 targetBps)"
LOAN_TERMS_TYPE = (b"LoanTerms(address borrower,uint64 offerId,bytes32 portfolio,uint256 amount,uint16 maxLtvBps,"
                   b"Levels levels,uint64 nonce,uint64 deadline)" + LEVELS_TYPE)
LEVEL_UPDATE_TYPE = b"LevelUpdate(uint256 loanId,Levels levels,uint64 nonce,uint64 deadline)" + LEVELS_TYPE
WITHDRAWAL_TYPE = b"Withdrawal(uint256 loanId,address asset,uint256 amount,uint16 maxLtvBps,uint64 nonce,uint64 deadline)"


def market_domain(chain_id: int, market: str, version: int = 1) -> bytes:
    """EIP-712 domain of LombardMarket (version 1) or LombardMarketV2 (version 2, vaults)."""
    return domain_separator("LombardMarket", str(version), chain_id, market)


def levels_hash(call_bps: int, liquidation_bps: int, target_bps: int) -> bytes:
    if not 0 < target_bps < call_bps < liquidation_bps < 10_000:
        raise ValueError("levels must satisfy target < call < liquidation < 100%")
    return keccak256(keccak256(LEVELS_TYPE) + encode((call_bps, "uint16"), (liquidation_bps, "uint16"),
                                                     (target_bps, "uint16")))


def portfolio_hash(assets: list[str], amounts: list[int]) -> bytes:
    """keccak256(abi.encode(address[], uint256[])), as LombardMarket.portfolioHash."""
    n = len(assets)
    if n != len(amounts) or n == 0:
        raise ValueError("assets and amounts")
    head = encode((64, "uint256"), (64 + 32 * (n + 1), "uint256"))
    a = encode((n, "uint256"), *[(x, "address") for x in assets])
    q = encode((n, "uint256"), *[(x, "uint256") for x in amounts])
    return keccak256(head + a + q)


def portfolio_hash_vault(vault: str, assets: list[str], amounts: list[int]) -> bytes:
    """keccak256(abi.encode(address vault, address[], uint256[])), as LombardMarketV2.portfolioHash."""
    n = len(assets)
    if n != len(amounts) or n == 0:
        raise ValueError("assets and amounts")
    head = encode((vault, "address"), (96, "uint256"), (96 + 32 * (n + 1), "uint256"))
    a = encode((n, "uint256"), *[(x, "address") for x in assets])
    q = encode((n, "uint256"), *[(x, "uint256") for x in amounts])
    return keccak256(head + a + q)


def loan_terms_digest(chain_id: int, market: str, *, borrower: str, offer_id: int, portfolio: bytes, amount: int,
                      max_ltv_bps: int, levels: tuple[int, int, int], nonce: int, deadline: int,
                      version: int = 1) -> bytes:
    sh = keccak256(keccak256(LOAN_TERMS_TYPE) + encode(
        (borrower, "address"), (offer_id, "uint64"), (portfolio, "bytes32"), (amount, "uint256"),
        (max_ltv_bps, "uint16"), (levels_hash(*levels), "bytes32"), (nonce, "uint64"), (deadline, "uint64")))
    return typed_digest(market_domain(chain_id, market, version), sh)


def level_update_digest(chain_id: int, market: str, *, loan_id: int, levels: tuple[int, int, int], nonce: int,
                        deadline: int, version: int = 1) -> bytes:
    sh = keccak256(keccak256(LEVEL_UPDATE_TYPE) + encode(
        (loan_id, "uint256"), (levels_hash(*levels), "bytes32"), (nonce, "uint64"), (deadline, "uint64")))
    return typed_digest(market_domain(chain_id, market, version), sh)


def withdrawal_digest(chain_id: int, market: str, *, loan_id: int, asset: str, amount: int, max_ltv_bps: int,
                      nonce: int, deadline: int, version: int = 1, count: int | None = None) -> bytes:
    """``count``: how many withdrawals the loan has had (markets of 25 Dec 2026; None before)."""
    kind = WITHDRAWAL_TYPE if count is None else WITHDRAWAL_TYPE.replace(b"uint64 nonce", b"uint64 count,uint64 nonce")
    sh = keccak256(keccak256(kind) + encode(
        (loan_id, "uint256"), (asset, "address"), (amount, "uint256"), (max_ltv_bps, "uint16"),
        *([] if count is None else [(count, "uint64")]), (nonce, "uint64"), (deadline, "uint64")))
    return typed_digest(market_domain(chain_id, market, version), sh)


# ---------------------------------------------------------------------------- transactions (keeper)

def _rlp_bytes(b: bytes) -> bytes:
    if len(b) == 1 and b[0] < 0x80:
        return b
    return _rlp_len(len(b), 0x80) + b


def _rlp_len(n: int, offset: int) -> bytes:
    if n < 56:
        return bytes([offset + n])
    nb = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([offset + 55 + len(nb)]) + nb


def rlp(item: Any) -> bytes:
    if isinstance(item, int):
        return _rlp_bytes(item.to_bytes((item.bit_length() + 7) // 8, "big") if item else b"")
    if isinstance(item, (bytes, bytearray)):
        return _rlp_bytes(bytes(item))
    if isinstance(item, list):
        body = b"".join(rlp(x) for x in item)
        return _rlp_len(len(body), 0xC0) + body
    raise TypeError(type(item))


def sign_legacy_tx(private_key: int, *, nonce: int, gas_price: int, gas: int, to: str, value: int, data: bytes,
                   chain_id: int) -> bytes:
    """A legacy transaction with EIP-155 replay protection, ready for eth_sendRawTransaction."""
    to_b = bytes.fromhex(to.removeprefix("0x"))
    unsigned = rlp([nonce, gas_price, gas, to_b, value, data, chain_id, 0, 0])
    sig = sign_digest(private_key, keccak256(unsigned))
    if recover(keccak256(unsigned), sig.r.to_bytes(32, "big") + sig.s.to_bytes(32, "big") + bytes([sig.v])) != address_of(private_key):
        raise RuntimeError("the signature does not lead back to its key: nothing is sent")
    v = (sig.v - 27) + chain_id * 2 + 35
    return rlp([nonce, gas_price, gas, to_b, value, data, v, sig.r, sig.s])
