"""Reading and writing the chains for the wallet service. Tests replace this whole object."""
from __future__ import annotations

import os
from typing import Any

from app.onchain import evm, rpc
from app.wallets import chain
from app.wallets.spendable import Asset

DEPTH = 3                            # blocks on top of one before what it says counts
TRANSFER_TOPIC = "0x" + evm.keccak256(b"Transfer(address,address,uint256)").hex()


class GatewayError(RuntimeError):
    """The chain could not be read or refused the call before anything was sent."""


def _key(name: str) -> int:
    raw = os.environ.get(name)
    if not raw or raw == "UNSET":
        raise GatewayError(f"{name} is not configured")
    return evm.parse_private_key(raw)


class Gateway:
    def networks(self) -> dict[str, dict[str, Any]]:
        return chain.networks()

    def operator(self) -> str:
        return evm.address_of(_key("CRI_WALLETS_OPERATOR_KEY"))

    # ------------------------------------------------------------ reads

    def deployed(self, network: str, address: str) -> bool:
        return str(rpc.request(self.networks()[network]["rpc"], "eth_getCode", [address, "latest"])) not in ("0x", "")

    def balance(self, network: str, token: str, holder: str) -> int:
        url = self.networks()[network]["rpc"]
        return rpc.native_balance(url, holder) if token == chain.NATIVE else rpc.balance_of(url, token, holder)

    def decimals(self, network: str, token: str) -> int:
        d = self.networks()[network]
        for t in d.get("tokens", []):
            if t["token"].lower() == token.lower():
                return int(t["decimals"])
        if token == chain.NATIVE:
            return 18
        return int.from_bytes(rpc.call(d["rpc"], token, rpc.selector("decimals()"))[:32], "big")

    def market(self, network: str, token: dict[str, Any], amount: float) -> Asset | None:
        """The live price, depth and volatility of a listed token. None: not known, so not spendable."""
        return None

    def route(self, network: str, token: str, amount_in: int) -> dict[str, Any]:
        """How to sell it: {adapter, data, price (contract units), at, sig}."""
        raise GatewayError("no sale route on this network yet")

    # ------------------------------------------------------------ writes

    def prepare(self, network: str, to: str, data: bytes, min_nonce: int) -> tuple[int, str, str]:
        """Sign a transaction from the operator: (nonce, raw, hash). A call the contract would refuse raises here,
        before anything is sent. The caller records it, then ``broadcast``."""
        d, key = self.networks()[network], _key("CRI_WALLETS_OPERATOR_KEY")
        sender = evm.address_of(key)
        try:
            gas = rpc.gas_limit(int(rpc.request(d["rpc"], "eth_estimateGas", [{"from": sender, "to": to, "data": "0x" + data.hex()}]), 16))
        except RuntimeError as exc:
            raise GatewayError(str(exc)[:300]) from exc
        price = rpc.gas_price(d["rpc"], int(d["chain_id"]))
        nonce = max(min_nonce, int(rpc.request(d["rpc"], "eth_getTransactionCount", [sender, "pending"]), 16))
        raw = evm.sign_legacy_tx(key, nonce=nonce, gas_price=price, gas=gas, to=to,
                                 value=0, data=data, chain_id=int(d["chain_id"]))
        return nonce, "0x" + raw.hex(), "0x" + evm.keccak256(raw).hex()

    def broadcast(self, network: str, raw: str) -> None:
        h = str(rpc.request(self.networks()[network]["rpc"], "eth_sendRawTransaction", [raw]))
        if h.lower() != "0x" + evm.keccak256(bytes.fromhex(raw[2:])).hex():
            raise RuntimeError(f"the network names the transaction {h}, not by our hash")

    def says(self, network: str, to: str, data: bytes) -> bool:
        """A yes-or-no view on a wallet (``debited``). A wallet that isn't there says no."""
        return int.from_bytes(rpc.call(self.networks()[network]["rpc"], to, data)[:32], "big") == 1

    def outcome(self, network: str, tx_hash: str, sender: str, nonce: int, done: tuple[str, bytes] | None = None) -> str:
        """confirmed, failed or open, once DEPTH blocks stand on it. A transaction with no receipt has failed only when
        another one used its number that long ago; and never if the contract itself says the payment was made
        (``done``: a view on the wallet), because nodes behind one address don't all see the same block."""
        url = self.networks()[network]["rpc"]
        settled = self.head(network) - DEPTH
        receipt = rpc.request(url, "eth_getTransactionReceipt", [tx_hash])
        if receipt:
            if int(receipt["blockNumber"], 16) > settled:
                return "open"
            return "confirmed" if int(receipt["status"], 16) == 1 else "failed"
        if done and self.says(network, *done):
            return "confirmed"
        if settled < 0 or int(rpc.request(url, "eth_getTransactionCount", [sender, hex(settled)]), 16) <= nonce:
            return "open"
        return "failed"

    # ------------------------------------------------------------ deposits

    def head(self, network: str) -> int:
        return int(rpc.request(self.networks()[network]["rpc"], "eth_blockNumber", []), 16)

    def deposits(self, network: str, wallets: list[str], first: int, last: int) -> tuple[list[dict[str, Any]], int]:
        """Transfers of the listed tokens to these wallets, and the last block read. Too many for one answer: half the
        blocks, and half again; the next pass goes on from there."""
        while True:
            try:
                return self._transfers(network, wallets, first, last), last
            except RuntimeError:
                if last <= first:
                    raise
                last = first + (last - first) // 2

    def _transfers(self, network: str, wallets: list[str], first: int, last: int) -> list[dict[str, Any]]:
        d, out = self.networks()[network], []
        tokens = [t["token"] for t in d["tokens"] if t["token"] != chain.NATIVE]
        for i in range(0, len(wallets), 200):
            topics = [TRANSFER_TOPIC, None, ["0x" + "0" * 24 + w[2:].lower() for w in wallets[i:i + 200]]]
            for x in rpc.request(d["rpc"], "eth_getLogs",
                                 [{"address": tokens, "fromBlock": hex(first), "toBlock": hex(last), "topics": topics}]):
                if len(x["topics"]) != 3 or len(x["data"]) < 66 or x.get("removed"):
                    continue                                # an NFT's Transfer has a fourth topic
                out.append({"token": evm.checksum(x["address"]), "from": evm.checksum("0x" + x["topics"][1][-40:]),
                            "to": evm.checksum("0x" + x["topics"][2][-40:]), "amount": int(x["data"][:66], 16),
                            "tx_hash": x["transactionHash"], "log": int(x["logIndex"], 16)})
        return out
