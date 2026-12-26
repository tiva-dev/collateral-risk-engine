"""What each token can be sold for, worked out again every few seconds by the worker, for payments to use as they are.

A payment has no time to ask a dozen questions. So the worker asks them ahead: the price outside (an exchange), what the
network's own pools really pay for 100, 1,000, 10,000 and 50,000 dollars' worth, and by which route. From that come the
four figures ``spendable`` needs. Nothing here is guessed: a token without a fresh answer has no price, and counts as nothing.

The worker also signs the price the contract checks each sale against. The payment service never holds that key, so
whoever takes it over still can't sell anybody's coins for less than the contract allows.

A network's record says how to sell: ``sell`` = {adapter, router, quoter, via: [tokens], legacy, multicall}, and a token's
``price`` names the coin on the exchanges ("ETH"). Without a name the pools' own price is used, and then the token has to be
watched for a day before it can pay."""
from __future__ import annotations

import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from typing import Any

from app.onchain import evm, quotes, rpc
from app.platform.db import current_connection
from app.wallets import chain

logger = logging.getLogger("cri.wallets")

SIZES = (100.0, 1_000.0, 10_000.0, 50_000.0)
IMPACT = 0.02                        # "depth" is what can be sold before the price has moved this much
EVERY, ROUNDS = 20.0, 3              # seconds between looks within the worker's minute, while anyone can use them
IDLE = 300.0                         # and where nobody holds anything but USDC
APART = 0.03                         # an exchange and a pool further apart than this: one of them is wrong
FLOOR_VOL, START_VOL, NEW_VOL = 0.02, 0.10, 0.30    # daily: never less; before a day of prices; the same with no exchange
FEES = (100, 500, 3_000, 10_000)
FIND = 3_600.0                       # a better route is looked for this often
AT_ONCE = 16                         # questions in one call; fewer when a node finds that too much work
DAY = 86_400.0


def sold_as(d: dict[str, Any], token: str) -> str:
    """The network's own coin is sold wrapped."""
    return str(d["wrapped_native"]) if token == chain.NATIVE else token


def latest() -> dict[tuple[str, str], dict[str, Any]]:
    return {(r["network"], r["token"]): r for r in current_connection().fetchall("SELECT * FROM wallet_prices", ())}


def daily_vol(points: list[tuple[float, float]], now: float, outside: bool) -> float:
    """From (time, price), oldest first: the wilder of the last day and the last hour, so that a coin that starts to
    move is seen at once. Too short a history counts as a nervous coin."""
    def of(since: float) -> float:
        p = [x for x in points if x[0] >= since]
        span = p[-1][0] - p[0][0] if len(p) > 1 else 0.0
        return math.sqrt(sum(math.log(b[1] / a[1]) ** 2 for a, b in pairwise(p)) / span * DAY) if span > 0 else 0.0
    whole = bool(points) and now - points[0][0] >= 0.8 * DAY and len(points) >= 200
    return max(of(now - DAY), of(now - 3_600), FLOOR_VOL if whole else START_VOL if outside else NEW_VOL)


def depth_and_rate(got: list[tuple[float, float | None]]) -> tuple[float, float]:
    """From (tokens sold, dollars they bring), smallest first: the dollars that can be sold within 2%, and the rate of
    the smallest. The steepest of the sizes counts, and never more than twice the largest that was asked for."""
    if not got or not got[0][1]:
        return 0.0, 0.0
    rate, depth = got[0][1] / got[0][0], math.inf
    top = 0.0
    for tokens, dollars in got:
        if not dollars:
            break                                            # that much can't be sold at all
        worth = tokens * rate
        top = worth
        if (impact := 1 - dollars / worth) > 0:
            depth = min(depth, IMPACT * worth / impact)
    return min(depth, 2 * top), rate


class Prices:
    def __init__(self, gw: Any) -> None:
        self.gw, self.rounds = gw, ROUNDS
        self._last: dict[str, float] = {}                    # when each network was last looked at
        self._paths: dict[tuple[str, str], tuple[float, bytes]] = {}
        self._used: set[str] = set()                         # networks where somebody can pay with something else than USDC
        self._told: dict[tuple[str, str], float] = {}

    def run(self, db: Any) -> int:
        """The worker's minute. The number of prices worked out."""
        start, n = time.monotonic(), 0
        for i in range(self.rounds):
            if i and not self._used:
                break
            time.sleep(max(0.0, start + i * EVERY - time.monotonic()))
            n += self.look(db)
        return n

    def look(self, db: Any) -> int:
        nets = {n: d for n, d in self.gw.networks().items() if d.get("sell")}
        if not nets:
            return 0
        now = time.time()
        with db.transaction("*") as c:
            for n, d in nets.items():
                if n not in self._used and c.fetchone(
                        "SELECT 1 FROM wallet_transactions WHERE network=%s AND ((type='deposit' AND lower(token)<>%s) OR (type='create' AND reference LIKE %s)) LIMIT 1",
                        (n, d["usdc"].lower(), "connect:%")):
                    self._used.add(n)
        due = {n: d for n, d in nets.items() if n in self._used or now - self._last.get(n, 0.0) >= IDLE}
        names = {t["price"] for d in due.values() for t in d["tokens"] if t.get("price")}
        outside = {s: q for s in sorted(names) if (q := self._outside(s, now)) is not None}
        if not due:
            return 0
        with ThreadPoolExecutor(max_workers=min(8, len(due))) as pool:
            return sum(pool.map(lambda x: self._network(db, x[0], x[1], outside, now), due.items()))

    def _outside(self, symbol: str, now: float) -> float | None:
        try:
            q = quotes.live_coin(symbol, now)
            if q is not None:
                return q.price
        except Exception:  # noqa: BLE001 - then the other exchange
            logger.info("%s: no price from the first exchange", symbol)
        return quotes.second_source("CRYPTO", symbol, now)

    def _network(self, db: Any, n: str, d: dict[str, Any], outside: dict[str, float], now: float) -> int:
        self._last[n] = now
        seen: set[str] = set()
        jobs: list[tuple[dict[str, Any], float | None, bytes, list[int]]] = []
        for t in d["tokens"]:
            token = sold_as(d, t["token"])
            if token in seen or token == chain.NATIVE or token.lower() == d["usdc"].lower():
                continue
            seen.add(token)
            try:
                jobs.append(self._ask(db, n, d, {**t, "token": token}, outside.get(t["price"]) if t.get("price") else None, now))
            except Exception as exc:  # noqa: BLE001 - this token has no fresh price then, and can't pay
                self._say(n, t["symbol"], str(exc)[:200])
        try:                                                 # all tokens' questions together: few calls
            paid = self.gw.pool_quotes(n, [(path, u) for *_, path, units in jobs for u in units])
        except Exception as exc:  # noqa: BLE001 - nothing on this network can be sold for now
            self._say(n, "everything", str(exc)[:200])
            return 0
        done = 0
        for i, (t, out, path, units) in enumerate(jobs):
            try:
                done += self._keep(db, n, d, t, out, path, units, paid[i * len(SIZES):(i + 1) * len(SIZES)], now)
            except Exception as exc:  # noqa: BLE001
                self._say(n, t["symbol"], str(exc)[:200])
        return done

    def _say(self, n: str, symbol: str, why: str) -> None:
        if time.time() - self._told.get((n, symbol), 0.0) > 3_600:
            self._told[(n, symbol)] = time.time()
            logger.warning("%s on %s can't pay now: %s", symbol, n, why)

    def _ask(self, db: Any, n: str, d: dict[str, Any], t: dict[str, Any], out: float | None, now: float
             ) -> tuple[dict[str, Any], float | None, bytes, list[int]]:
        """What to ask the pools about this token: the route, and the amounts."""
        if t.get("price") and out is None:
            raise RuntimeError("no exchange has a price")
        token, one = t["token"], 10 ** int(t["decimals"])
        with db.transaction("*") as c:
            old = c.fetchone("SELECT price FROM wallet_prices WHERE network=%s AND token=%s", (n, token.lower()))
        guess = out or (float(old["price"]) if old else self._first(n, d, t))
        path = self._path(n, d, t, guess, now)
        return t, out, path, [max(1, int(s / guess * one)) for s in SIZES]

    def _keep(self, db: Any, n: str, d: dict[str, Any], t: dict[str, Any], out: float | None, path: bytes, units: list[int],
              paid: list[int | None], now: float) -> int:
        token, one = t["token"], 10 ** int(t["decimals"])
        depth, rate = depth_and_rate([(u / one, p / 10 ** int(d["usdc_decimals"]) if p else None) for u, p in zip(units, paid, strict=True)])
        if rate <= 0:
            self._paths.pop((n, token), None)                # another route next time
            raise RuntimeError("no pool buys it")
        if out is not None and abs(rate / out - 1) > APART:
            self._paths.pop((n, token), None)
            raise RuntimeError(f"the pools pay {rate:g} and the exchange says {out:g}")
        price = out or rate
        fee = max(0.0, 1 - rate / price)                     # what a small sale already loses: the pool's fee, and its lag
        with db.transaction("*") as c:
            points = [(float(r["at"]), float(r["price"])) for r in c.fetchall(
                "SELECT at, price FROM wallet_price_history WHERE network=%s AND token=%s AND at>=%s ORDER BY at", (n, token.lower(), now - DAY - 3_600))]
            vol = daily_vol([*points, (now, price)], now, out is not None)
            per_unit = int(price * 10 ** int(d["usdc_decimals"]) / one * 1e36)
            sig = self.gw.sign_price(n, token, per_unit, int(now))
            c.execute("INSERT INTO wallet_prices (network, token, at, price, depth, fee, daily_vol, path, per_unit, sig) VALUES "
                      "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (network, token) DO UPDATE SET at=excluded.at, price=excluded.price, "
                      "depth=excluded.depth, fee=excluded.fee, daily_vol=excluded.daily_vol, path=excluded.path, per_unit=excluded.per_unit, "
                      "sig=excluded.sig WHERE wallet_prices.at<excluded.at",
                      (n, token.lower(), int(now), price, depth, fee, vol, path.hex(), str(per_unit), sig.hex()))
            if not points or now - points[-1][0] >= 55:
                c.execute("INSERT INTO wallet_price_history (network, token, at, price) VALUES (%s,%s,%s,%s) ON CONFLICT (network, token, at) DO NOTHING",
                          (n, token.lower(), int(now), price))
                c.execute("DELETE FROM wallet_price_history WHERE network=%s AND token=%s AND at<%s", (n, token.lower(), int(now - 2 * DAY)))
        return 1

    # ------------------------------------------------------------ routes

    def _all_paths(self, d: dict[str, Any], token: str) -> list[bytes]:
        def b(a: str) -> bytes:
            return bytes.fromhex(a[2:])
        fees = [int(f).to_bytes(3, "big") for f in d["sell"].get("fees", FEES)]
        usdc = d["usdc"]
        mids = {a.lower(): a for a in [d["wrapped_native"], *d["sell"].get("via", [])] if a != chain.NATIVE and a.lower() not in (token.lower(), usdc.lower())}
        return [b(token) + f + b(usdc) for f in fees] + [b(token) + f + b(m) + g + b(usdc) for m in mids.values() for f in fees for g in fees]

    def _path(self, n: str, d: dict[str, Any], t: dict[str, Any], guess: float, now: float) -> bytes:
        """The route that pays most for a thousand dollars' worth."""
        hit = self._paths.get((n, t["token"]))
        if hit and now - hit[0] < FIND:
            return hit[1]
        ways = self._all_paths(d, t["token"])
        amount = max(1, int(1_000 / guess * 10 ** int(t["decimals"])))
        paid = self.gw.pool_quotes(n, [(w, amount) for w in ways])
        missed = [i for i, x in enumerate(paid) if x is None]           # no such pool, or a thin one before it in the same call used up the gas
        for i, x in zip(missed, self.gw.pool_quotes(n, [(ways[i], amount) for i in missed]), strict=True):
            paid[i] = x
        best = max(range(len(ways)), key=lambda i: paid[i] or 0)
        if not paid[best]:
            raise RuntimeError("no pool buys a thousand dollars' worth")
        self._paths[(n, t["token"])] = (now, ways[best])
        return ways[best]

    def _first(self, n: str, d: dict[str, Any], t: dict[str, Any]) -> float:
        """A first idea of the price of a token no exchange lists: what the pools pay for one, or a thousand, or a million."""
        ways, dec = self._all_paths(d, t["token"]), int(t["decimals"])
        for k in (0, 3, 6, 9):
            best = max((p or 0 for p in self.gw.pool_quotes(n, [(w, 10 ** (dec + k)) for w in ways])), default=0)
            if best >= 10 ** int(d["usdc_decimals"]) // 10:
                return float(best / 10 ** int(d["usdc_decimals"]) / 10**k)
        raise RuntimeError("no pool buys it")


# ---------------------------------------------------------------------------- the calls

def quote_calldata(path: bytes, amount: int) -> bytes:
    return rpc.selector("quoteExactInput(bytes,uint256)") + evm.encode((64, "uint256"), (amount, "uint256")) + chain._dyn(path)


def many_calldata(to: str, calls: list[bytes]) -> bytes:
    """Multicall3.aggregate3, each call allowed to fail."""
    items = [evm.encode((to, "address"), (1, "uint256"), (96, "uint256")) + chain._dyn(c) for c in calls]
    heads, at = b"", 32 * len(items)
    for i in items:
        heads += evm.encode((at, "uint256"))
        at += len(i)
    return rpc.selector("aggregate3((address,bool,bytes)[])") + evm.encode((32, "uint256"), (len(items), "uint256")) + heads + b"".join(items)


def many_results(raw: bytes) -> list[bytes | None]:
    def word(i: int) -> int:
        return int.from_bytes(raw[i:i + 32], "big")
    base = word(0) + 32
    out: list[bytes | None] = []
    for k in range(word(base - 32)):
        at = base + word(base + 32 * k)
        data = at + word(at + 32)
        out.append(raw[data + 32:data + 32 + word(data)] if word(at) else None)
    return out


def sale_data(d: dict[str, Any], path: bytes, amount: int, now: float) -> bytes:
    """For RouterAdapter: abi.encode(router, callData), the adapter itself receiving the dollars. The least it may bring is
    checked by the wallet, on what really arrived."""
    s = d["sell"]
    legacy = bool(s.get("legacy"))
    kind = "exactInput((bytes,address,uint256,uint256,uint256))" if legacy else "exactInput((bytes,address,uint256,uint256))"
    times = [(int(now) + 600, "uint256")] if legacy else []
    params = evm.encode((32 * (4 + len(times)), "uint256"), (s["adapter"], "address"), *times, (amount, "uint256"), (0, "uint256")) + chain._dyn(path)
    call = rpc.selector(kind) + evm.encode((32, "uint256")) + params
    return evm.encode((s["router"], "address"), (64, "uint256")) + chain._dyn(call)
