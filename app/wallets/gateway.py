"""Reading and writing the chains for the wallet service. Tests replace this whole object."""
from __future__ import annotations

import os
import time
from typing import Any

from app.onchain import evm, rpc
from app.wallets import chain
from app.wallets.spendable import Asset

TRANSFER_TOPIC = "0x" + evm.keccak256(b"Transfer(address,address,uint256)").hex()
MAX_OPEN_EXITS = 50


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

    def open_exits(self, network: str, wallet: str) -> list[tuple[str, int]]:
        """What the owner has asked to take out without Tiva and still can: (token, amount). It counts as gone,
        or a matured request could empty the wallet from under a payment. Requests are in time order."""
        url = self.networks()[network]["rpc"]
        n = int.from_bytes(rpc.call(url, wallet, rpc.selector("exitCount()"))[:32], "big")
        out: list[tuple[str, int]] = []
        for i in range(n - 1, -1, -1):
            if n - i > MAX_OPEN_EXITS:
                raise GatewayError("too many open exit requests")
            raw = rpc.call(url, wallet, rpc.selector("exits(uint256)") + evm.encode((i, "uint256")))
            ready = int.from_bytes(raw[96:128], "big")
            if ready == 0:                                  # done or cancelled
                continue
            if ready + 3 * 86_400 < time.time():            # lapsed, and so is every earlier one
                break
            out.append((evm.checksum("0x" + raw[12:32].hex()), int.from_bytes(raw[64:96], "big")))
        return out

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
            gas = int(rpc.request(d["rpc"], "eth_estimateGas", [{"from": sender, "to": to, "data": "0x" + data.hex()}]), 16)
        except RuntimeError as exc:
            raise GatewayError(str(exc)[:300]) from exc
        price = int(rpc.request(d["rpc"], "eth_gasPrice", []), 16)
        nonce = max(min_nonce, int(rpc.request(d["rpc"], "eth_getTransactionCount", [sender, "pending"]), 16))
        raw = evm.sign_legacy_tx(key, nonce=nonce, gas_price=price * 12 // 10 + 1, gas=gas * 12 // 10 + 10_000, to=to,
                                 value=0, data=data, chain_id=int(d["chain_id"]))
        return nonce, "0x" + raw.hex(), "0x" + evm.keccak256(raw).hex()

    def broadcast(self, network: str, raw: str) -> None:
        rpc.request(self.networks()[network]["rpc"], "eth_sendRawTransaction", [raw])

    def outcome(self, network: str, tx_hash: str, sender: str, nonce: int) -> str:
        """confirmed, failed or open. A transaction with no receipt has failed only once another one has used
        its number: until then it can still land, and its money stays reserved."""
        url = self.networks()[network]["rpc"]
        for _ in range(2):
            receipt = rpc.request(url, "eth_getTransactionReceipt", [tx_hash])
            if receipt:
                return "confirmed" if int(receipt["status"], 16) == 1 else "failed"
            if int(rpc.request(url, "eth_getTransactionCount", [sender, "latest"]), 16) <= nonce:
                return "open"
        return "failed"

    # ------------------------------------------------------------ deposits

    def head(self, network: str) -> int:
        return int(rpc.request(self.networks()[network]["rpc"], "eth_blockNumber", []), 16)

    def deposits(self, network: str, wallets: list[str], first: int, last: int) -> list[dict[str, Any]]:
        out = []
        for i in range(0, len(wallets), 200):
            topics = [TRANSFER_TOPIC, None, ["0x" + "0" * 24 + w[2:].lower() for w in wallets[i:i + 200]]]
            for x in rpc.request(self.networks()[network]["rpc"], "eth_getLogs",
                                 [{"fromBlock": hex(first), "toBlock": hex(last), "topics": topics}]):
                if len(x["topics"]) != 3 or len(x["data"]) < 66 or x.get("removed"):
                    continue                                # an NFT's Transfer has a fourth topic
                out.append({"token": evm.checksum(x["address"]), "from": evm.checksum("0x" + x["topics"][1][-40:]),
                            "to": evm.checksum("0x" + x["topics"][2][-40:]), "amount": int(x["data"][:66], 16),
                            "tx_hash": x["transactionHash"], "log": int(x["logIndex"], 16)})
        return out
