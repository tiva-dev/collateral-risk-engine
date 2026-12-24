"""Moving dollars between chains with the issuers' own routes; Lombard does not run a bridge.

* USDC: Circle's CCTP V2. The wallet burns on the source chain (``depositForBurn``), Circle attests,
  and anyone submits the attested message on the destination chain (``receiveMessage``), which
  mints native USDC to the recipient. Standard transfers wait for finality and cost nothing in
  Circle fees; fast transfers pay the fee Circle quotes.
* USDT: USDT0 (Tether's omnichain USDT on LayerZero). The wallet calls ``send`` on the USDT0
  contract of its chain (on Ethereum, the adapter that locks USDT), paying LayerZero's fee in
  the chain's gas token, quoted on-chain by ``quoteSend``. The counterpart on each other chain is
  read on-chain from the adapter's ``peers``, never typed in.

Every function returns unsigned transactions for the user's own wallet; nothing here holds funds.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

from app.onchain import evm, rpc

# ---------------------------------------------------------------------------- CCTP V2 (Circle)

CCTP_TOKEN_MESSENGER = "0x28b5a0e9C621a5BadaA536219b3a228C8168cf5d"      # same on every EVM chain CCTP supports
CCTP_MESSAGE_TRANSMITTER = "0x81D40F21F12A8F0E3252Bccb954D722d4c464B64"
CCTP_DOMAIN = {"ethereum": 0, "avalanche": 1, "optimism": 2, "arbitrum": 3, "base": 6, "polygon": 7, "unichain": 10,
               "linea": 11, "sonic": 13, "worldchain": 14, "hyperevm": 19, "ink": 21}
USDC = {"ethereum": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "base": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "arbitrum": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", "optimism": "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85",
        "polygon": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", "avalanche": "0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E"}
IRIS = "https://iris-api.circle.com"
IRIS_SANDBOX = "https://iris-api-sandbox.circle.com"
CCTP_TOKEN_MESSENGER_TESTNET = "0x8FE6B999Dc680CcFDD5Bf7EB0974218be2542DAA"      # every CCTP V2 test network
CCTP_MESSAGE_TRANSMITTER_TESTNET = "0xE737e5cEBEEBa77EFE34D4aa090756590b1CE275"
FINALITY_FAST, FINALITY_STANDARD = 1000, 2000


def _tx(to: str, data: bytes, label: str, value: int = 0) -> dict[str, Any]:
    return {"to": to, "data": "0x" + data.hex(), "value": hex(value), "label": label}


def _b32(address: str) -> bytes:
    return bytes(12) + bytes.fromhex(address.removeprefix("0x"))


def _get(url: str) -> Any:
    req = urllib.request.Request(url, headers={"accept": "application/json", "user-agent": "rpc-client/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:  # nosec B310 - fixed https host
        return json.loads(r.read())


def cctp_fee(src: str, dst: str, fast: bool, get: Any = _get) -> dict[str, Any]:
    """Circle's fee for this route: basis points of the amount (0 for standard on most routes)."""
    rows = get(f"{IRIS}/v2/burn/USDC/fees/{CCTP_DOMAIN[src]}/{CCTP_DOMAIN[dst]}")
    want = FINALITY_FAST if fast else FINALITY_STANDARD
    row = next((r for r in rows if int(r.get("finalityThreshold", 0)) == want), None)
    if row is None:
        raise ValueError(f"Circle quotes no {'fast' if fast else 'standard'} transfer from {src} to {dst}")
    return {"bps": float(row.get("minimumFee", 0)), "finality": want}


def cctp_burn_txs(src: str, dst: str, amount: int, recipient: str, fast: bool = False, fee_bps: float = 0.0) -> list[dict[str, Any]]:
    """Approve and burn on ``src``; USDC appears on ``dst`` after Circle's attestation and the
    receive transaction. ``max_fee`` is the quoted fee rounded up, so the burn can't pay more."""
    if src == dst or src not in USDC or dst not in CCTP_DOMAIN or amount <= 0:
        raise ValueError("CCTP: two different supported chains and a positive amount")
    max_fee = -(-int(amount * fee_bps) // 10_000) if fast else 0
    approve = rpc.selector("approve(address,uint256)") + evm.encode((CCTP_TOKEN_MESSENGER, "address"), (amount, "uint256"))
    burn = (rpc.selector("depositForBurn(uint256,uint32,bytes32,address,bytes32,uint256,uint32)")
            + evm.encode((amount, "uint256"), (CCTP_DOMAIN[dst], "uint32")) + _b32(recipient)
            + evm.encode((USDC[src], "address")) + bytes(32)          # anyone may submit the message on arrival
            + evm.encode((max_fee, "uint256"), (FINALITY_FAST if fast else FINALITY_STANDARD, "uint32")))
    return [_tx(USDC[src], approve, f"Allow Circle's CCTP to take {amount / 1e6:,.2f} USDC"),
            _tx(CCTP_TOKEN_MESSENGER, burn, f"Send {amount / 1e6:,.2f} USDC from {src} to {dst} (CCTP)")]


def cctp_attestation(src: str, tx_hash: str, get: Any = _get) -> dict[str, Any] | None:
    """The attested message once Circle has signed it; None while it is pending."""
    out = get(f"{IRIS}/v2/messages/{CCTP_DOMAIN[src]}?transactionHash={tx_hash}")
    m = next(iter(out.get("messages") or []), None)
    if not m or m.get("status") != "complete" or not m.get("attestation") or m.get("attestation") == "PENDING":
        return None
    return {"message": m["message"], "attestation": m["attestation"]}


def cctp_attestation_by_domain(domain: int, tx_hash: str, test_network: bool = False, get: Any = _get) -> dict[str, Any] | None:
    """As ``cctp_attestation``, by CCTP domain; test networks use Circle's sandbox attestation service."""
    out = get(f"{IRIS_SANDBOX if test_network else IRIS}/v2/messages/{domain}?transactionHash={tx_hash}")
    m = next(iter(out.get("messages") or []), None)
    if not m or m.get("status") != "complete" or not m.get("attestation") or m.get("attestation") == "PENDING":
        return None
    return {"message": m["message"], "attestation": m["attestation"]}


def cctp_receive_tx(message: str, attestation: str, test_network: bool = False) -> dict[str, Any]:
    msg, att = bytes.fromhex(message.removeprefix("0x")), bytes.fromhex(attestation.removeprefix("0x"))
    data = (rpc.selector("receiveMessage(bytes,bytes)") + evm.encode((64, "uint256"), (64 + 32 + _pad(len(msg)), "uint256"))
            + _dyn(msg) + _dyn(att))
    return _tx(CCTP_MESSAGE_TRANSMITTER_TESTNET if test_network else CCTP_MESSAGE_TRANSMITTER, data,
               "Receive the USDC (CCTP)")


def _pad(n: int) -> int:
    return -(-n // 32) * 32


def _dyn(b: bytes) -> bytes:
    return evm.encode((len(b), "uint256")) + b + bytes(_pad(len(b)) - len(b))


# ---------------------------------------------------------------------------- USDT0 (LayerZero OFT)

USDT0_ETHEREUM_ADAPTER = "0x6C96dE32CEa08842dcc4058c14d3aaAD7Fa41dee"     # locks USDT on Ethereum
USDT_ETHEREUM = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
# USDT0 on each network: LayerZero's id, the contract that sends, the token it moves and a public RPC. Read on
# 24 Dec 2026 from the chains alone (research/data_sources/usdt0_networks.py): Tether's lockbox on Ethereum names
# each contract, and each names the lockbox back. Base, BNB Chain, Avalanche and Robinhood Chain have none.
USDT0: dict[str, dict[str, Any]] = {
    "ethereum": {"eid": 30101, "oft": USDT0_ETHEREUM_ADAPTER, "token": USDT_ETHEREUM, "rpc": "https://ethereum-rpc.publicnode.com"},
    "arbitrum": {"eid": 30110, "oft": "0x14E4A1B13bf7F943c8ff7C51fb60FA964A298D92",
                 "token": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", "rpc": "https://arbitrum-one-rpc.publicnode.com"},
    "optimism": {"eid": 30111, "oft": "0xF03b4d9AC1D5d1E7c4cEf54C2A313b9fe051A0aD",
                 "token": "0x01bFF41798a0BcF287b996046Ca68b395DbC1071", "rpc": "https://optimism-rpc.publicnode.com"},
    "polygon": {"eid": 30109, "oft": "0x6BA10300f0DC58B7a1e4c0e41f5daBb7D7829e13",
                "token": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F", "rpc": "https://polygon-bor-rpc.publicnode.com"},
    "unichain": {"eid": 30320, "oft": "0xc07bE8994D035631c36fb4a89C918CeFB2f03EC3",
                 "token": "0x9151434b16b9763660705744891fA906F660EcC5", "rpc": "https://mainnet.unichain.org"},
    "ink": {"eid": 30339, "oft": "0x1cb6de532588fca4a21b7209de7c456af8434a65",
            "token": "0x0200c29006150606b650577bbe7b6248f58470c1", "rpc": "https://rpc-gel.inkonchain.com"},
    "monad": {"eid": 30390, "oft": "0x9151434b16b9763660705744891fA906F660EcC5",
              "token": "0xe7cd86e13AC4309349F30B3435a9d337750fC82D", "rpc": "https://rpc.monad.xyz"},
    "plasma": {"eid": 30383, "oft": "0x02ca37966753bDdDf11216B73B16C1dE756A7CF9",
               "token": "0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb", "rpc": "https://rpc.plasma.to"},
    "xlayer": {"eid": 30274, "oft": "0x94bcca6bdfd6a61817ab0e960bfede4984505554",
               "token": "0x779Ded0c9e1022225f8E0630b35a9b54bE713736", "rpc": "https://rpc.xlayer.tech"},
    "stable": {"eid": 30396, "oft": "0xedaba024be4d87974d5aB11C6Dd586963CcCB027",
               "token": "0x779Ded0c9e1022225f8E0630b35a9b54bE713736", "rpc": "https://rpc.stable.xyz"},
    # no native coin: LayerZero's fee there is paid in a token, which a plain ``send`` can't do. USDT arrives there only.
    "tempo": {"eid": 30410, "oft": "0xaf37e8b6c9ed7f6318979f56fc287d76c30847ff",
              "token": "0x20c00000000000000000000014f22ca97301eb73", "rpc": "https://rpc.tempo.xyz", "receives_only": True},
}
LZ_EID = {**{k: int(v["eid"]) for k, v in USDT0.items()}, "bsc": 30102, "avalanche": 30106, "base": 30184, "solana": 30168}
SEND_PARAM = "(uint32,bytes32,uint256,uint256,bytes,bytes,bytes)"
RPC = {"ethereum": "https://ethereum-rpc.publicnode.com", "arbitrum": "https://arbitrum-one-rpc.publicnode.com",
       "base": "https://base-rpc.publicnode.com", "optimism": "https://optimism-rpc.publicnode.com",
       "polygon": "https://polygon-bor-rpc.publicnode.com"}


def send_param(dst_eid: int, recipient: bytes, amount: int, min_amount: int) -> bytes:
    """ABI encoding of SendParam (no extra options, compose message or command)."""
    return (evm.encode((dst_eid, "uint32")) + recipient + evm.encode((amount, "uint256"), (min_amount, "uint256"))
            + evm.encode((7 * 32, "uint256"), (8 * 32, "uint256"), (9 * 32, "uint256")) + bytes(96))


def usdt0_peer(rpc_url: str, oft: str, dst: str, reader: Any = None) -> str:
    """The USDT0 contract on ``dst`` as ``oft`` itself knows it (LayerZero ``peers``)."""
    r = reader or rpc
    out = r.call(rpc_url, oft, r.selector("peers(uint32)") + evm.encode((LZ_EID[dst], "uint32")))
    if len(out) < 32 or not any(out[:32]):
        raise ValueError(f"USDT0 has no route to {dst} from this contract")
    return "0x" + out[:32].hex()


def usdt0_send(src: str, dst: str, amount: int, sender: str, recipient: str, reader: Any = None) -> list[dict[str, Any]]:
    """USDT from any network USDT0 is on to any other. The sending contract must itself name the destination."""
    s = USDT0.get(src)
    if s is None:
        raise ValueError(f"USDT0 is not on {src}")
    if s.get("receives_only"):
        raise ValueError(f"USDT can arrive on {src} but not be sent from it yet: LayerZero's fee there is paid in a token")
    if src == dst:
        raise ValueError("source and destination are the same network")
    return usdt0_send_txs(s["rpc"], s["oft"], s["token"], dst, amount, sender, recipient, reader)


def usdt0_send_txs(rpc_url: str, oft: str, token: str, dst: str, amount: int, sender: str, recipient: str,
                   reader: Any = None) -> list[dict[str, Any]]:
    """Approve and send from ``sender``'s wallet. LayerZero's fee is quoted on-chain now and paid in
    gas token with ``send``; any excess comes back to the sender. USDT0 moves one for one."""
    r = reader or rpc
    usdt0_peer(rpc_url, oft, dst, r)
    if recipient.startswith("0x"):
        to = bytes.fromhex(recipient.removeprefix("0x")).rjust(32, b"\0")
    else:
        from app.onchain import solana
        to = solana.key(recipient)                               # a Solana wallet
    sp = send_param(LZ_EID[dst], to, amount, amount)
    q = r.call(rpc_url, oft, r.selector(f"quoteSend({SEND_PARAM},bool)") + evm.encode((64, "uint256"), (0, "uint256")) + sp)
    native_fee = int.from_bytes(q[:32], "big")
    send = (rpc.selector(f"send({SEND_PARAM},(uint256,uint256),address)")
            + evm.encode((128, "uint256"), (native_fee, "uint256"), (0, "uint256"), (sender, "address")) + sp)
    txs = []
    if token.lower() == USDT_ETHEREUM.lower():                   # Tether's USDT needs the allowance at 0 first
        txs.append(_tx(token, rpc.selector("approve(address,uint256)") + evm.encode((oft, "address"), (0, "uint256")),
                       "Reset the USDT allowance"))
    txs.append(_tx(token, rpc.selector("approve(address,uint256)") + evm.encode((oft, "address"), (amount, "uint256")),
                   f"Allow USDT0 to take {amount / 1e6:,.2f} USDT"))
    txs.append(_tx(oft, send, f"Send {amount / 1e6:,.2f} USDT to {dst} (USDT0; LayerZero fee {native_fee / 1e18:.6f} in gas token)",
                   value=native_fee))
    return txs
