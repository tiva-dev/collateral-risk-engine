"""What each token can be sold for, worked out again every few seconds by the worker, for payments to use as they are.

A payment has no time to ask a dozen questions. So the worker asks them ahead: the price outside (an exchange), what the
network's own pools really pay for 100, 1,000, 10,000 and 50,000 dollars' worth, and by which route. From that come the
four figures ``spendable`` needs. Nothing here is guessed: a token without a fresh answer has no price, and counts as nothing.

It also signs the price the contract checks each sale against. The payment service, and the worker that sends
transactions, never hold that key, so whoever takes one over still can't sell anybody's coins for less than the contract
allows. That is why this runs in the always-on watcher (app/platform/watcher.py), and refuses to run next to the operator's key.

A network's record says how to sell: ``sell`` = {adapter, router, quoter, via: [tokens], legacy, multicall}, and a token's
``price`` names the coin on the exchanges ("ETH"). Without a name the pools' own price is used, and then the token has to be
watched for a day before it can pay."""
from __future__ import annotations

import logging
import math
import os
import secrets
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as Late
from itertools import pairwise
from threading import Lock
from typing import Any

from app.onchain import evm, quotes, rpc
from app.platform.db import current_connection
from app.wallets import chain, spendable

logger = logging.getLogger("cri.wallets")

SIZES = (100.0, 1_000.0, 10_000.0, 50_000.0, 250_000.0)
IMPACT = 0.02                        # "depth" is what can be sold before the price has moved this much
EVERY, ROUNDS = 20.0, 3              # seconds between looks within the worker's minute, while anyone can use them
IDLE = 300.0                         # and where nobody holds anything but USDC
APART = 0.03                         # an exchange and a pool further apart than this: one of them is wrong
FLOOR_VOL, START_VOL, NEW_VOL = 0.02, 0.10, 0.30    # daily: never less; before a day of prices; the same with no exchange
FALLS = 0.25                         # a coin without an exchange pays until it is this far under its high of the last day
FEES = (100, 500, 3_000, 10_000)
FIND = 3_600.0                       # a better route is looked for this often
AT_ONCE = 16                         # questions in one call; fewer when a node finds that too much work
FIRST_TIME, EXCHANGE_TIME, LOOK_TIME = 3.0, 10.0, 18.0     # seconds the first exchange, any exchange, and all of one look are waited for
ONE_BY_ONE = 1.1                     # seconds between questions to the second exchange
TRADED = 600.0                       # an exchange where a coin was last traded longer ago has no price for it
BEST, ROOM = 4, 20_000.0             # routes looked at closely, and the depth in dollars that is enough for one
DAY = 86_400.0


def sold_as(d: dict[str, Any], token: str) -> str:
    """The network's own coin is sold wrapped."""
    return str(d["wrapped_native"]) if token == chain.NATIVE else token


def latest() -> dict[tuple[str, str], dict[str, Any]]:
    return {(r["network"], r["token"]): r for r in current_connection().fetchall("SELECT * FROM wallet_prices", ())}


def moved(points: list[tuple[float, float]], since: float) -> float:
    """How much it really moved from then on, as daily volatility."""
    p = [x for x in points if x[0] >= since]
    span = max(p[-1][0] - p[0][0], EVERY) if len(p) > 1 else 0.0        # two looks within a second would make a breath a storm
    return math.sqrt(sum(math.log(b[1] / a[1]) ** 2 for a, b in pairwise(p)) / span * DAY) if span > 0 else 0.0


def watched(points: list[tuple[float, float]], now: float) -> bool:
    """For a day, and not just twice in it."""
    return bool(points) and now - points[0][0] >= 0.8 * DAY and len(points) >= 200


def daily_vol(points: list[tuple[float, float]], now: float, outside: bool) -> float:
    """From (time, price), oldest first: the wilder of the last day and the last hour, so that a coin that starts to
    move is seen at once. Too short a history counts as a nervous coin."""
    return max(moved(points, now - DAY), moved(points, now - 3_600), FLOOR_VOL if watched(points, now) else START_VOL if outside else NEW_VOL)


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


def _alone(nets: dict[str, dict[str, Any]]) -> bool:
    """The price key and the operator's key together could sell anybody's coins for nothing: never in one service where
    money is real."""
    key = os.environ.get("CRI_WALLETS_OPERATOR_KEY")
    return not key or key == "UNSET" or all(d.get("test_network") for d in nets.values())


class Prices:
    def __init__(self, gw: Any) -> None:
        self.gw, self.rounds = gw, ROUNDS
        self._last: dict[str, float] = {}                    # when each network was last looked at
        self._paths: dict[tuple[str, str], tuple[float, bytes, float]] = {}     # found when, the route, its depth then
        self._points: dict[tuple[str, str], list[tuple[float, float]]] = {}     # prices seen by this very process
        self._guess: dict[tuple[str, str], float] = {}
        self._used: set[str] = set()                         # networks where somebody can pay with something else than USDC
        self._told: dict[tuple[str, str], float] = {}
        self._busy: set[str] = set()                         # still being looked at: a network that hangs is not asked twice
        self._lock = Lock()
        self._second: dict[str, quotes.Quote] = {}
        self._slowly, self._next = Lock(), 0.0
        self._first_exchange, self._first_down = ThreadPoolExecutor(max_workers=8, thread_name_prefix="exchange"), 0.0

    def run(self, db: Any) -> int:
        """The worker's minute. The number of prices worked out."""
        nets = {n: d for n, d in self.gw.networks().items() if d.get("sell")}
        if not nets:
            return 0
        if not _alone(nets):
            logger.error("prices are not signed here: this service also holds the operator's key")
            return 0
        start, n = time.monotonic(), 0
        for i in range(self.rounds):
            if i and not self._used:
                break
            time.sleep(max(0.0, start + i * EVERY - time.monotonic()))
            n += self.look(db)
        return n

    def look(self, db: Any) -> int:
        nets, now = {n: d for n, d in self.gw.networks().items() if d.get("sell")}, time.time()
        with db.transaction("*") as c:
            for n, d in nets.items():
                if n not in self._used and c.fetchone(
                        "SELECT 1 FROM wallet_transactions WHERE network=%s AND ((type='deposit' AND lower(token)<>%s) OR (type='create' AND reference LIKE %s)) LIMIT 1",
                        (n, d["usdc"].lower(), "connect:%")):
                    self._used.add(n)
        with self._lock:
            due = {n: d for n, d in nets.items() if n not in self._busy and (n in self._used or now - self._last.get(n, 0.0) >= IDLE)}
            self._busy |= set(due)
        if not due:
            return 0
        names = sorted({t["price"] for d in due.values() for t in d["tokens"] if t.get("price")})
        pool = ThreadPoolExecutor(max_workers=min(16, len(due)))
        asks = ThreadPoolExecutor(max_workers=max(1, len(names)))
        try:                                                 # exchanges side by side, networks side by side: one that hangs costs itself its price
            outside = {s: asks.submit(self._outside, s) for s in names}
            jobs = [pool.submit(self._network, db, n, d, outside) for n, d in due.items()]
            wait(jobs, timeout=LOOK_TIME)
            return sum(j.result() for j in jobs if j.done())
        finally:
            pool.shutdown(wait=False)
            asks.shutdown(wait=False, cancel_futures=True)

    def _outside(self, symbol: str) -> quotes.Quote | None:
        asked = time.time()
        try:
            if asked < self._first_down:
                raise Late
            try:
                q = self._first_exchange.submit(quotes.live_coin, symbol, asked).result(timeout=FIRST_TIME)
            except Late:
                self._first_down = time.time() + 60          # not waited for again at once
                raise
            if q is not None and asked - q.at < TRADED:      # its last trade; bid and ask are of now
                return quotes.Quote(q.price, asked)
        except Exception:  # noqa: BLE001 - then the other exchange
            logger.info("%s: no price from the first exchange", symbol)
        hit = self._second.get(symbol)                       # it takes one question a second: not every coin at every look
        if hit and time.time() - hit.at < 1.5 * EVERY:
            return hit
        end = time.monotonic() + EXCHANGE_TIME
        with self._slowly:
            if self._next > end:
                return None                                  # not in this look: nobody waits for it any more
            time.sleep(max(0.0, self._next - time.monotonic()))
            self._next = time.monotonic() + ONE_BY_ONE
        asked = time.time()
        px = quotes.second_source("CRYPTO", symbol, asked, keep=0)
        if px:
            self._second[symbol] = quotes.Quote(px, asked)
        return self._second[symbol] if px else None

    def _network(self, db: Any, n: str, d: dict[str, Any], outside: dict[str, Future[quotes.Quote | None]]) -> int:
        self._last[n] = time.time()
        try:
            return self._tokens(db, n, d, outside)
        except Exception as exc:  # noqa: BLE001 - nothing on this network can be sold for now
            self._say(n, "everything", str(exc)[:200])
            return 0
        finally:
            with self._lock:
                self._busy.discard(n)

    def _tokens(self, db: Any, n: str, d: dict[str, Any], outside: dict[str, Future[quotes.Quote | None]]) -> int:
        seen, until = set(), time.monotonic() + EXCHANGE_TIME
        jobs: list[tuple[dict[str, Any], quotes.Quote | None, bytes, list[int]]] = []
        for t in d["tokens"]:
            token = sold_as(d, t["token"])
            if token in seen or token == chain.NATIVE or token.lower() == d["usdc"].lower():
                continue
            seen.add(token)
            try:
                out = outside[t["price"]].result(timeout=max(0.0, until - time.monotonic())) if t.get("price") else None
            except Late:
                self._say(n, t["symbol"], "the exchanges don't answer")
                continue
            try:
                jobs.append(self._ask(n, d, {**t, "token": token}, out))
            except OSError:                                  # the network doesn't answer: nor will it for the next coin
                raise
            except Exception as exc:  # noqa: BLE001 - this token has no fresh price then, and can't pay
                self._say(n, t["symbol"], str(exc)[:200])
        at = time.time()                                     # before the pools are asked: a price is never younger than it says
        asks = [(path, u) for *_, path, units in jobs for u in units]
        paid = self.gw.pool_quotes(n, asks)
        missed = [i for i, x in enumerate(paid) if x is None]           # one coin's large sale can use up the gas of the others' questions
        for i, x in zip(missed, self.gw.pool_quotes(n, [asks[i] for i in missed]), strict=True):
            paid[i] = x
        done = 0
        for i, (t, out, path, units) in enumerate(jobs):
            try:
                done += self._keep(db, n, d, t, out, path, units, paid[i * len(SIZES):(i + 1) * len(SIZES)], at)
            except Exception as exc:  # noqa: BLE001
                self._say(n, t["symbol"], str(exc)[:200])
        return done

    def _say(self, n: str, symbol: str, why: str) -> None:
        if time.time() - self._told.get((n, symbol), 0.0) > 3_600:
            self._told[(n, symbol)] = time.time()
            logger.warning("%s on %s can't pay now: %s", symbol, n, why)

    def _ask(self, n: str, d: dict[str, Any], t: dict[str, Any], out: quotes.Quote | None
             ) -> tuple[dict[str, Any], quotes.Quote | None, bytes, list[int]]:
        """What to ask the pools about this token: the route, and the amounts."""
        if t.get("price") and out is None:
            raise RuntimeError("no exchange has a price")
        k, one = (n, t["token"]), 10 ** int(t["decimals"])
        guess = out.price if out else self._guess.get(k) or self._first(n, d, t)
        self._guess[k] = guess
        return t, out, self._path(n, d, t, guess), [max(1, int(s / guess * one)) for s in SIZES]

    def _keep(self, db: Any, n: str, d: dict[str, Any], t: dict[str, Any], out: quotes.Quote | None, path: bytes, units: list[int],
              paid: list[int | None], at: float) -> int:
        token, one, k = t["token"], 10 ** int(t["decimals"]), (n, t["token"])
        depth, rate = depth_and_rate([(u / one, p / 10 ** int(d["usdc_decimals"]) if p else None) for u, p in zip(units, paid, strict=True)])
        if rate <= 0:
            self._paths.pop(k, None)                         # another route next time
            self._guess.pop(k, None)
            raise RuntimeError("no pool buys it")
        if out is not None and abs(rate / out.price - 1) > APART:
            self._paths.pop(k, None)
            raise RuntimeError(f"the pools pay {rate:g} and the exchange says {out.price:g}")
        if depth < 0.5 * self._paths.get(k, (0, b"", 0.0))[2]:
            self._paths.pop(k, None)                         # the market left this route
        if out is None:
            was, self._guess[k] = self._guess.get(k, 0.0), rate
            if not 0.5 < rate / was < 2:                     # what we asked about wasn't worth what we thought: this says little about the price
                raise RuntimeError(f"the pools pay {rate:g}, far from the {was:g} we expected; asked again")
        price = out.price if out else rate
        made = min(at, out.at) if out else at
        fee = max(0.0, 1 - rate / price)                     # what a small sale already loses: the pool's fee, and its lag
        with db.transaction("*") as c:
            points = [(float(r["at"]), float(r["price"])) for r in c.fetchall(
                "SELECT at, price FROM wallet_price_history WHERE network=%s AND token=%s AND at>=%s ORDER BY at", (n, token.lower(), made - DAY - 3_600))]
            mine = [*(x for x in self._points.get(k, []) if x[0] >= made - DAY), (made, price)]
            self._points[k] = mine if len(mine) < 2_000 else mine[::2]
            vol = max(daily_vol([*points, (made, price)], made, out is not None), moved(mine, made - 3_600))
            per_unit = int(price * 10 ** int(d["usdc_decimals"]) / one * 1e36)
            # Signed only while it could pay: a price that just jumped, or was pushed, is worth nothing to whoever holds the operator's key
            calm = spendable.cut(spendable.Asset(n, t["symbol"], token, 1.0, price, 0.0, depth, vol, fee), 0.0) is not None
            # A coin that only its own pool prices can also be walked down slowly by someone with patience: not signed far below
            # its day's high, nor before it was watched for a day
            high = max(x for _, x in [*(x for x in points if x[0] >= made - DAY), *mine])
            calm = calm and (out is not None or (watched(points, made) and price >= (1 - float(t.get("falls", FALLS))) * high))
            sig = self.gw.sign_price(n, token, per_unit, int(made)).hex() if calm else ""
            c.execute("INSERT INTO wallet_prices (network, token, at, price, depth, fee, daily_vol, path, per_unit, sig) VALUES "
                      "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (network, token) DO UPDATE SET at=excluded.at, price=excluded.price, "
                      "depth=excluded.depth, fee=excluded.fee, daily_vol=excluded.daily_vol, path=excluded.path, per_unit=excluded.per_unit, "
                      "sig=excluded.sig WHERE wallet_prices.at<excluded.at",
                      (n, token.lower(), int(made), price, depth, fee, vol, path.hex(), str(per_unit), sig))
            if not points or made - points[-1][0] >= 55:
                c.execute("INSERT INTO wallet_price_history (network, token, at, price) VALUES (%s,%s,%s,%s) ON CONFLICT (network, token, at) DO NOTHING",
                          (n, token.lower(), int(made), price))
                c.execute("DELETE FROM wallet_price_history WHERE network=%s AND token=%s AND at<%s", (n, token.lower(), int(made - 2 * DAY)))
        return 1

    # ------------------------------------------------------------ routes

    def _all_paths(self, d: dict[str, Any], token: str) -> list[bytes]:
        def b(a: str) -> bytes:
            return bytes.fromhex(a[2:])
        fees = [int(f).to_bytes(3, "big") for f in d["sell"].get("fees", FEES)]
        usdc = d["usdc"]
        mids = {a.lower(): a for a in [d["wrapped_native"], *d["sell"].get("via", [])] if a != chain.NATIVE and a.lower() not in (token.lower(), usdc.lower())}
        return [b(token) + f + b(usdc) for f in fees] + [b(token) + f + b(m) + g + b(usdc) for m in mids.values() for f in fees for g in fees]

    def _path(self, n: str, d: dict[str, Any], t: dict[str, Any], guess: float) -> bytes:
        """Of the routes that pay most for a thousand dollars' worth, the best that also has room; else the one with most
        room. A small pool that pays a hair more must not become everybody's route."""
        k, one, now = (n, t["token"]), 10 ** int(t["decimals"]), time.time()
        hit = self._paths.get(k)
        if hit and now - hit[0] < FIND:
            return hit[1]
        ways, amount = self._all_paths(d, t["token"]), max(1, int(1_000 / guess * one))
        paid = self.gw.pool_quotes(n, [(w, amount) for w in ways])
        missed = [i for i, x in enumerate(paid) if x is None]           # no such pool, or a thin one before it in the same call used up the gas
        for i, x in zip(missed, self.gw.pool_quotes(n, [(ways[i], amount) for i in missed]), strict=True):
            paid[i] = x
        best = sorted((i for i in range(len(ways)) if paid[i]), key=lambda i: -(paid[i] or 0))[:BEST]
        if not best:
            raise RuntimeError("no pool buys a thousand dollars' worth")
        units = [max(1, int(s / guess * one)) for s in SIZES]
        more = self.gw.pool_quotes(n, [(ways[i], u) for i in best for u in units])
        deep = [depth_and_rate([(u / one, p / 10 ** int(d["usdc_decimals"]) if p else None) for u, p in zip(units, more[j * len(units):], strict=False)])[0]
                for j in range(len(best))]
        j = next((j for j, x in enumerate(deep) if x >= ROOM), max(range(len(best)), key=lambda j: deep[j]))
        self._paths[k] = (now - secrets.randbelow(int(FIND / 2)), ways[best[j]], deep[j])     # not all coins looked for again in the same minute
        return ways[best[j]]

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
