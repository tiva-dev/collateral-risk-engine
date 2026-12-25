"""Reading and writing the chains for the wallet service. Tests replace this whole object."""
from __future__ import annotations

import os
from typing import Any, NamedTuple

from app.onchain import evm, rpc
from app.wallets import chain
from app.wallets.spendable import Asset

# Blocks on top of one before what it says counts: some seconds' worth, because the nodes behind one address
# don't all have the last few. A network's record can say its own (``depth``).
DEPTHS = {1: 3, 11155111: 3, 42161: 40, 421614: 40}
DEPTH = 10
TRANSFER_TOPIC = "0x" + evm.keccak256(b"Transfer(address,address,uint256)").hex()


class GatewayError(RuntimeError):
    """The contract refused the call before anything was sent, or something here isn't set up."""


class Signed(NamedTuple):
    nonce: int
    raw: str
    tx_hash: str
    gas: int
    price: int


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

    def prepare(self, network: str, to: str, data: bytes, min_nonce: int) -> Signed:
        """Sign a transaction from the operator. A call the contract would refuse raises GatewayError here, before
        anything is sent; a network that doesn't answer, or not well, raises something else. The caller records it,
        then ``broadcast``."""
        d, key = self.networks()[network], _key("CRI_WALLETS_OPERATOR_KEY")
        sender = evm.address_of(key)
        try:
            gas = rpc.gas_limit(int(rpc.request(d["rpc"], "eth_estimateGas", [{"from": sender, "to": to, "data": "0x" + data.hex()}]), 16))
        except rpc.Reverted as exc:
            raise GatewayError(str(exc)[:300]) from exc
        price = rpc.gas_price(d["rpc"], int(d["chain_id"]))
        nonce = max(min_nonce, int(rpc.request(d["rpc"], "eth_getTransactionCount", [sender, "pending"]), 16))
        return self._sign(network, to, data, nonce, gas, price)

    def _sign(self, network: str, to: str, data: bytes, nonce: int, gas: int, price: int) -> Signed:
        raw = evm.sign_legacy_tx(_key("CRI_WALLETS_OPERATOR_KEY"), nonce=nonce, gas_price=price, gas=gas, to=to,
                                 value=0, data=data, chain_id=int(self.networks()[network]["chain_id"]))
        return Signed(nonce, "0x" + raw.hex(), "0x" + evm.keccak256(raw).hex(), gas, price)

    def dearer(self, network: str, to: str, data: bytes, nonce: int, gas: int, price: int) -> Signed | None:
        """The same transaction, number and all, at a price that gets it mined now. None if the price isn't the trouble."""
        d = self.networks()[network]
        want = max(rpc.gas_price(d["rpc"], int(d["chain_id"])), price * 9 // 8 + 1)
        if want > rpc.gas_ceiling(int(d["chain_id"])):
            return None
        return self._sign(network, to, data, nonce, gas, want)

    def broadcast(self, network: str, raw: str) -> None:
        h = str(rpc.request(self.networks()[network]["rpc"], "eth_sendRawTransaction", [raw]))
        if h.lower() != "0x" + evm.keccak256(bytes.fromhex(raw[2:])).hex():
            raise RuntimeError(f"the network names the transaction {h}, not by our hash")

    def says(self, network: str, to: str, data: bytes, block: str = "latest") -> bool:
        """A yes-or-no view on a wallet (``debited``, ``usedNonce``). A wallet that isn't there says no."""
        out = str(rpc.request(self.networks()[network]["rpc"], "eth_call", [{"to": to, "data": "0x" + data.hex()}, block]))
        return int(out[2:66] or "0", 16) == 1

    def mined(self, network: str, tx_hash: str) -> bool:
        """In a block, however new: its money has left the balance."""
        r = rpc.request(self.networks()[network]["rpc"], "eth_getTransactionReceipt", [tx_hash])
        return bool(r and r.get("blockNumber"))

    def depth(self, network: str) -> int:
        d = self.networks()[network]
        return int(d.get("depth") or DEPTHS.get(int(d["chain_id"]), DEPTH))

    def outcome(self, network: str, hashes: list[str], sender: str, nonce: int, done: tuple[str, bytes] | None = None) -> str:
        """confirmed, failed, open, or gone: its number was used and nothing says it was by this transaction.
        Everything but the receipts is read at one block, ``depth`` under the head: a node that doesn't have that block
        yet gives an error, never a no. ``done``: what the wallet itself says about the payment, which settles it."""
        url = self.networks()[network]["rpc"]
        settled = self.head(network) - self.depth(network)
        for h in hashes:
            receipt = rpc.request(url, "eth_getTransactionReceipt", [h])
            if receipt:
                if int(receipt["blockNumber"], 16) > settled:
                    return "open"
                return "confirmed" if int(receipt["status"], 16) == 1 else "failed"
        if settled < 0:
            return "open"
        if done and self.says(network, *done, hex(settled)):
            return "confirmed"
        used = int(rpc.request(url, "eth_getTransactionCount", [sender, hex(settled)]), 16)
        return "gone" if used > nonce else "open"

    # ------------------------------------------------------------ deposits

    def head(self, network: str) -> int:
        return int(rpc.request(self.networks()[network]["rpc"], "eth_blockNumber", []), 16)

    def deposits(self, network: str, wallets: list[str], first: int, last: int) -> list[dict[str, Any]]:
        """Transfers of the listed tokens to these wallets in these blocks. Raises if the provider won't answer for that many."""
        return self._transfers(network, wallets, first, last)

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
