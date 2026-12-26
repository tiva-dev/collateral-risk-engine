"""Reading and writing the chains for the wallet service. Tests replace this whole object."""
from __future__ import annotations

import os
import re
import time
from typing import Any, NamedTuple

from app.onchain import evm, rpc
from app.wallets import chain, prices
from app.wallets.spendable import Asset

# Blocks on top of one before what it says counts: some seconds' worth, because the nodes behind one address
# don't all have the last few. A network's record can say its own (``depth``).
DEPTHS = {1: 6, 11155111: 6, 42161: 40, 421614: 40}
DEPTH = 10
MULTICALL = "0xcA11bde05977b3631167028862bE2a173976CA11"        # at the same address on nearly every network
LEAST_GAS = 45_000                   # no call to a wallet costs less: an estimate below it was made where the wallet isn't yet
DEBITED_TOPIC = "0x" + evm.keccak256(b"Debited(bytes32,address,uint256)").hex()
CONNECTED_DEBITED_TOPIC = "0x" + evm.keccak256(b"Debited(bytes32,address,address,uint256)").hex()
PRICE_FOR = 10.0                     # seconds a network's gas price is used again: a payment then waits for one answer less
DEAREST = 3                          # times the network's price of the moment: past that, the price isn't what holds it up
TRANSFER_TOPIC = "0x" + evm.keccak256(b"Transfer(address,address,uint256)").hex()


class GatewayError(RuntimeError):
    """The contract refused the call before anything was sent, or something here isn't set up."""


class NotSetUp(RuntimeError):
    """Something here isn't configured: nobody's payment is declined for it."""


class Signed(NamedTuple):
    nonce: int
    raw: str
    tx_hash: str
    gas: int
    price: int


def _key(name: str) -> int:
    raw = os.environ.get(name)
    if not raw or raw == "UNSET":
        raise NotSetUp(f"{name} is not configured")
    return evm.parse_private_key(raw)


class Gateway:
    def __init__(self) -> None:
        self._prices: dict[str, tuple[int, float]] = {}
        self.known: dict[tuple[str, str], dict[str, Any]] = {}     # what each token can be sold for, as the worker last wrote it

    def networks(self) -> dict[str, dict[str, Any]]:
        return chain.networks()

    def operator(self) -> str:
        return evm.address_of(_key("CRI_WALLETS_OPERATOR_KEY"))

    # ------------------------------------------------------------ reads

    def deployed(self, network: str, address: str) -> bool:
        return str(rpc.request(self.networks()[network]["rpc"], "eth_getCode", [address, "latest"])) not in ("0x", "")

    def at(self, network: str, floor: int) -> int:
        """The block to read balances at: one that surely has everything up to block ``floor``."""
        return max(floor, self.head(network))

    def balance(self, network: str, token: str, holder: str, block: int) -> int:
        """At one named block: a node that doesn't have it yet says so, instead of giving an older balance. Asked again
        then, since the next answer may come from another node."""
        url = self.networks()[network]["rpc"]
        q = ("eth_getBalance", [holder, hex(block)]) if token == chain.NATIVE else (
            "eth_call", [{"to": token, "data": "0x" + (rpc.selector("balanceOf(address)") + evm.encode((holder, "address"))).hex()}, hex(block)])
        for attempt in range(3):
            try:
                return int(str(rpc.request(url, *q))[:66], 16)
            except rpc.Reverted:
                raise
            except (RuntimeError, ValueError):
                if attempt == 2:
                    raise
                time.sleep(0.2 * (attempt + 1))
        raise AssertionError("unreachable")

    def allowance(self, network: str, token: str, holder: str, spender: str, block: int) -> int:
        data = rpc.selector("allowance(address,address)") + evm.encode((holder, "address"), (spender, "address"))
        return int(self._view(network, token, data, block)[:66], 16)

    def connection(self, network: str, user: str, block: int) -> tuple[int, int, int, int]:
        """What the user signed, as ConnectedWallets has it: (daily limit, spent on ``day``, day, nonce). Limit zero: not connected."""
        out = self._view(network, str(self.networks()[network]["connected"]), rpc.selector("connection(address)") + evm.encode((user, "address")), block)
        if len(out) < 2 + 4 * 64:
            raise RuntimeError(f"{network}: no answer about the connection")
        limit, spent, day, nonce = (int(out[2 + 64 * i:66 + 64 * i], 16) for i in range(4))
        return limit, spent, day, nonce

    def _view(self, network: str, to: str, data: bytes, block: int) -> str:
        out = str(rpc.request(self.networks()[network]["rpc"], "eth_call", [{"to": to, "data": "0x" + data.hex()}, hex(block)]))
        if len(out) < 66:
            raise RuntimeError(f"{network}: an empty answer from {to}")
        return out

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
        d = self.networks()[network]
        r = self.known.get((network, prices.sold_as(d, token["token"]).lower())) if d.get("sell") else None
        if r is None:
            return None
        return Asset(network, token["symbol"], token["token"], amount, float(r["price"]), time.time() - float(r["at"]),
                     float(r["depth"]) if r["sig"] else 0.0,             # without a signed price it can't be sold, whatever it is worth
                     float(r["daily_vol"]), float(r["fee"]))

    def route(self, network: str, token: str, amount_in: int) -> dict[str, Any]:
        """How to sell it: {adapter, data, price (contract units), at, sig}."""
        d, r = self.networks()[network], self.known.get((network, token.lower()))
        if r is None or not d.get("sell"):
            raise NotSetUp("no sale route on this network yet")
        if not r["sig"]:
            raise GatewayError("this coin has no signed price now")
        return {"adapter": d["sell"]["adapter"], "data": prices.sale_data(d, bytes.fromhex(r["path"]), amount_in, time.time()),
                "price": int(r["per_unit"]), "at": int(r["at"]), "sig": bytes.fromhex(r["sig"])}

    def pool_quotes(self, network: str, asks: list[tuple[bytes, int]]) -> list[int | None]:
        """What the network's pools pay for each (route, amount) now. None: that route can't."""
        if len(asks) > prices.AT_ONCE:
            return [x for i in range(0, len(asks), prices.AT_ONCE) for x in self.pool_quotes(network, asks[i:i + prices.AT_ONCE])]
        if not asks:
            return []
        d = self.networks()[network]
        s = d["sell"]
        try:
            raw = rpc.call(d["rpc"], s.get("multicall") or MULTICALL, prices.many_calldata(s["quoter"], [prices.quote_calldata(*a) for a in asks]),
                           timeout=8.0)
        except RuntimeError as exc:
            if "gas" not in str(exc).lower():
                raise
            if len(asks) == 1:
                return [None]                                # a sale across that many price steps is no sale to make
            half = len(asks) // 2
            return self.pool_quotes(network, asks[:half]) + self.pool_quotes(network, asks[half:])
        got = prices.many_results(raw)
        if len(got) != len(asks):
            raise RuntimeError(f"{network}: no answer from the pools")
        return [int.from_bytes(x[:32], "big") if x and len(x) >= 32 else None for x in got]

    def sign_price(self, network: str, token: str, per_unit: int, at: int) -> bytes:
        """The worker only: the payment service doesn't have this key."""
        d = self.networks()[network]
        return chain.sign(_key("CRI_WALLETS_PRICE_KEY"), chain.price_digest(d["chain_id"], d["hub"], token, per_unit, at))

    # ------------------------------------------------------------ writes

    def estimate(self, network: str, to: str, data: bytes, block: int | None = None) -> tuple[int, int]:
        """(gas, price) of a transaction from the operator. A call the contract would refuse raises GatewayError here,
        before anything is signed; a network that doesn't answer, or not well, raises something else. ``block``: the one
        the balance was read at, so that a node which is behind doesn't refuse for money it hasn't seen."""
        d, sender = self.networks()[network], self.operator()
        ask: list[Any] = [{"from": sender, "to": to, "data": "0x" + data.hex()}]
        try:
            try:
                got = rpc.request(d["rpc"], "eth_estimateGas", [*ask, hex(block)] if block else ask)
            except rpc.Reverted:
                raise
            except RuntimeError as exc:
                if not block or not re.search(r"param|argument|unsupported", str(exc), re.IGNORECASE):
                    raise
                got = rpc.request(d["rpc"], "eth_estimateGas", ask)              # a node that takes no block here
            shared = {str(d.get(k) or "").lower() for k in ("hub", "connected")}     # there since the network was set up
            if data and to.lower() not in shared and int(got, 16) < LEAST_GAS:
                raise RuntimeError(f"{int(got, 16)} gas: this node doesn't have the wallet yet")
            gas = rpc.gas_limit(int(got, 16))
        except rpc.Reverted as exc:
            raise GatewayError(str(exc)[:300]) from exc
        price, at = self._prices.get(network, (0, float("-inf")))
        if time.monotonic() - at > PRICE_FOR:
            price = rpc.gas_price(d["rpc"], int(d["chain_id"]))
            self._prices[network] = (price, time.monotonic())
        return gas, price

    def count(self, network: str, block: str = "pending") -> int:
        """The operator's transactions so far: in blocks (``latest``), or with those that wait (``pending``)."""
        return int(rpc.request(self.networks()[network]["rpc"], "eth_getTransactionCount", [self.operator(), block]), 16)

    def sign(self, network: str, to: str, data: bytes, nonce: int, gas: int, price: int) -> Signed:
        """The caller records it, then ``broadcast``."""
        raw = evm.sign_legacy_tx(_key("CRI_WALLETS_OPERATOR_KEY"), nonce=nonce, gas_price=price, gas=gas, to=to,
                                 value=0, data=data, chain_id=int(self.networks()[network]["chain_id"]))
        return Signed(nonce, "0x" + raw.hex(), "0x" + evm.keccak256(raw).hex(), gas, price)

    def dearer(self, network: str, to: str, data: bytes, nonce: int, gas: int, price: int) -> Signed | None:
        """The same transaction, number and all, at a price that gets it mined now. None if the price isn't the trouble:
        a network that stands still would otherwise drive it up, step by step, to hundreds of times what it costs."""
        d = self.networks()[network]
        now = rpc.gas_price(d["rpc"], int(d["chain_id"]))
        want = max(now, price * 9 // 8 + 1)
        if want > min(now * DEAREST, rpc.gas_ceiling(int(d["chain_id"]))):
            return None
        return self.sign(network, to, data, nonce, gas, want)

    def fill(self, network: str, nonce: int) -> None:
        """A transaction to ourselves that uses up a number no payment has, so that those after it can go on."""
        me = self.operator()
        gas, price = self.estimate(network, me, b"")
        self.broadcast(network, self.sign(network, me, b"", nonce, gas, price).raw)

    def broadcast(self, network: str, raw: str) -> None:
        h = str(rpc.request(self.networks()[network]["rpc"], "eth_sendRawTransaction", [raw]))
        if h.lower() != "0x" + evm.keccak256(bytes.fromhex(raw[2:])).hex():
            raise RuntimeError(f"the network names the transaction {h}, not by our hash")

    def says(self, network: str, to: str, data: bytes, block: str = "latest") -> bool:
        """A yes-or-no view on a wallet (``debited``, ``usedNonce``). A wallet that isn't there says no."""
        out = str(rpc.request(self.networks()[network]["rpc"], "eth_call", [{"to": to, "data": "0x" + data.hex()}, block]))
        return int(out[2:66] or "0", 16) == 1

    def mined(self, network: str, tx_hash: str) -> int:
        """Its block, however new: from that block on, its money has left the balance. Zero: in none."""
        r = rpc.request(self.networks()[network]["rpc"], "eth_getTransactionReceipt", [tx_hash])
        return int(r["blockNumber"], 16) if r and r.get("blockNumber") else 0

    def depth(self, network: str) -> int:
        d = self.networks()[network]
        return int(d.get("depth") or DEPTHS.get(int(d["chain_id"]), DEPTH))

    def settled(self, network: str, sender: str) -> tuple[int, int]:
        """The last block that counts, and how many transactions the operator had made by then."""
        b = self.head(network) - self.depth(network)
        return b, int(rpc.request(self.networks()[network]["rpc"], "eth_getTransactionCount", [sender, hex(b)]), 16) if b >= 0 else 0

    def outcome(self, network: str, hashes: list[str], nonce: int, upto: tuple[int, int], done: tuple[str, bytes, bytes | None] | None = None) -> str:
        """confirmed, failed, open, or gone: its number was used and nothing says it was by this transaction.
        ``upto``: from ``settled``. ``done``: how the wallet itself says that the payment was made, which settles it, and
        that its owner voided it. Asked at that one block: a node that doesn't have it yet gives an error, never a no."""
        url, (settled, used) = self.networks()[network]["rpc"], upto
        for h in hashes:
            receipt = rpc.request(url, "eth_getTransactionReceipt", [h])
            if receipt:
                if int(receipt["blockNumber"], 16) > settled:
                    return "open"
                # the wallet's word counts for more than the receipt: a refusal may mean that a transaction whose record
                # was lost had paid already, and a success at an address with no contract that nothing was
                ok = int(receipt["status"], 16) == 1 if done is None else self._made(network, done, settled)
                return "confirmed" if ok else "failed" if used > nonce else "open"       # over only when its number is used for good
        if used <= nonce:
            return "open"
        if done and self.says(network, done[0], done[1], hex(settled)):
            return "confirmed" if self._made(network, done, settled) else "failed"
        return "gone"

    def _made(self, network: str, done: tuple[str, bytes, bytes | None] | None, block: int) -> bool:
        if done is None or not self.says(network, done[0], done[1], hex(block)):
            return False
        return done[2] is None or not self.says(network, done[0], done[2], hex(block))

    def paid(self, network: str, wallet: str, did: bytes, user: str | None = None) -> int:
        """What was paid under this id, from the contract's own log. ``user``: whose, where ``wallet`` is ConnectedWallets,
        which serves everybody. Raises if the provider doesn't say."""
        d = self.networks()[network]
        logs = rpc.request(d["rpc"], "eth_getLogs", [{"address": wallet, "fromBlock": hex(int(d["start_block"])), "toBlock": "latest",
                                                      "topics": [CONNECTED_DEBITED_TOPIC, "0x" + did.hex(), "0x" + "0" * 24 + user[2:].lower()] if user
                                                      else [DEBITED_TOPIC, "0x" + did.hex()]}])
        if not logs:
            raise RuntimeError("the payment is made, and this node has no log of it")
        return int(logs[0]["data"][:66], 16)

    def never(self, network: str, sender: str, block: int, done: tuple[str, bytes, bytes | None] | None) -> bool:
        """A transaction from this sender can't happen any more: the hub doesn't list it, and it hasn't happened."""
        return not self.says(network, self.networks()[network]["hub"], chain.operator_calldata(sender), hex(block)) and not self._made(network, done, block)

    # ------------------------------------------------------------ the hub's own changes

    def hub_logs(self, network: str, topics: list[str], first: int, last: int) -> list[dict[str, Any]]:
        d = self.networks()[network]
        return [x for x in rpc.request(d["rpc"], "eth_getLogs", [{"address": d["hub"], "fromBlock": hex(first), "toBlock": hex(last), "topics": [topics]}])
                if not x.get("removed")]

    # ------------------------------------------------------------ deposits

    def head(self, network: str) -> int:
        return int(rpc.request(self.networks()[network]["rpc"], "eth_blockNumber", []), 16)

    def deposits(self, network: str, wallets: list[str], first: int, last: int, small: bool = False) -> list[dict[str, Any]]:
        """Transfers of the listed tokens to these wallets in these blocks. Raises if the provider won't answer for that
        many. ``small``: in as many small questions as it takes."""
        d, out = self.networks()[network], []
        tokens, step = [t["token"] for t in d["tokens"] if t["token"] != chain.NATIVE], 20 if small else 200
        for i, asked in ((i, a) for i in range(0, len(wallets), step) for a in ([[t] for t in tokens] if small else [tokens])):
            topics = [TRANSFER_TOPIC, None, ["0x" + "0" * 24 + w[2:].lower() for w in wallets[i:i + step]]]
            for x in rpc.request(d["rpc"], "eth_getLogs",
                                 [{"address": asked, "fromBlock": hex(first), "toBlock": hex(last), "topics": topics}]):
                if len(x["topics"]) != 3 or len(x["data"]) < 66 or x.get("removed"):
                    continue                                # an NFT's Transfer has a fourth topic
                out.append({"token": evm.checksum(x["address"]), "from": evm.checksum("0x" + x["topics"][1][-40:]),
                            "to": evm.checksum("0x" + x["topics"][2][-40:]), "amount": int(x["data"][:66], 16),
                            "tx_hash": x["transactionHash"], "log": int(x["logIndex"], 16), "block": int(x["blockNumber"], 16)})
        return out
