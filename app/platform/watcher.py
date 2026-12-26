"""Lombard's live price watcher (10 Dec 2026).

Pledged collateral is watched on the markets' live streams instead of between scheduled passes:

* tokenized stocks: Kraken's v2 ticker (xStocks);
* crypto: Coinbase Exchange's public WebSocket (``ticker`` for every trade's price and the best
  bid and ask; ``level2_batch`` for the order book, from which the watcher keeps the bid depth
  within 2% of the mid);
* US stocks: Alpaca's WebSocket (``iex`` on the free plan, 30 symbols; ``sip`` with Algo Trader
  Plus);
* NGX: NGNMarket's prices channel (NGNMarket refreshes NGX prices about every 20 minutes).

Every price update is compared with each loan's current levels: the warning and margin-call
levels from the loan's latest check, which Lombard recomputes at every check (volatility,
liquidity, the portfolio, the debt), so they move through the loan's life (founder, 11 Dec
2026). The moment the live collateral value passes a level, the loan is re-checked at once:
the live quotes are recorded in Lombard's store and the same monitoring pass as the scheduled
one runs on them. The levels are refreshed by that re-check, and also when the collateral has
moved ``move`` (default 1%) since the last check or the order book behind a pledged coin has
thinned to under ``thin`` (default 40%) of its recent level. Moves and thinning wait
``cooldown`` seconds between re-checks of one loan; crossing a level does not. The scheduled
passes continue as before.

Run: ``python -m app.platform.watcher`` (an always-on service; it holds the WebSocket
connections). It needs the database and the provider keys, as the job runner does.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.onchain.quotes import Quote, tight, unix

COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
KRAKEN_WS = "wss://ws.kraken.com/v2"
ALPACA_WS = "wss://stream.data.alpaca.markets/v2/{feed}"
NGNMARKET_WS = "wss://api.ngnmarket.com/v1/ws/prices"
DEPTH_BAND = 0.02


# --------------------------------------------------------------------------- the decision

@dataclass
class LoanWatch:
    tenant_id: str
    loan_id: str
    holdings: dict[tuple[str, str], float]          # (market, symbol) -> quantity
    ref: dict[tuple[str, str], float] = field(default_factory=dict)
    last_check: float = 0.0
    levels: dict[str, Any] | None = None             # the latest check's levels (moving, see watch_levels)
    crossed: str | None = None                       # the level the live value is past, if any


@dataclass
class Watch:
    """Which loans to re-check now, from live prices and order-book depth (no I/O)."""

    move: float = 0.01
    thin: float = 0.40
    cooldown: float = 60.0
    loans: dict[str, LoanWatch] = field(default_factory=dict)
    prices: dict[tuple[str, str], float] = field(default_factory=dict)
    depth: dict[tuple[str, str], deque[float]] = field(default_factory=dict)

    def load(self, watchlist: list[dict[str, Any]]) -> None:
        keep: dict[str, LoanWatch] = {}
        for w in watchlist:
            key = f"{w['tenant_id']}:{w['loan_id']}"
            hold = {(str(h["market"]).upper(), str(h["symbol"]).upper()): float(h["quantity"])
                    for h in w["holdings"] if float(h["quantity"]) > 0}
            old = self.loans.get(key)
            lw = LoanWatch(w["tenant_id"], w["loan_id"], hold, levels=w.get("levels"))
            if old and old.holdings == hold:
                lw.ref, lw.last_check, lw.crossed = old.ref, old.last_check, old.crossed
            keep[key] = lw
        self.loans = keep

    def symbols(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for lw in self.loans.values():
            for m, s in lw.holdings:
                out.setdefault(m, set()).add(s)
        return out

    def price(self, market: str, symbol: str, px: float, now: float) -> list[tuple[LoanWatch, str]]:
        k = (market.upper(), symbol.upper())
        if px <= 0:
            return []
        self.prices[k] = px
        due = []
        for lw in self.loans.values():
            if k not in lw.holdings:
                continue
            for hk in lw.holdings:
                if not lw.ref.get(hk):
                    lw.ref[hk] = self.prices.get(hk, 0.0)
            if not all(lw.ref.get(hk) for hk in lw.holdings) or not all(self.prices.get(hk) for hk in lw.holdings):
                continue
            ref = sum(q * lw.ref[hk] for hk, q in lw.holdings.items())
            live = sum(q * self.prices[hk] for hk, q in lw.holdings.items())
            # Every price against the loan's current levels: the levels were set for the value at
            # the last check, so the live collateral value is that value moved as prices moved.
            lv = lw.levels or {}
            value = float(lv.get("checked_value") or 0.0) * live / ref if lv.get("checked_value") else None
            crossed = None
            if value is not None:
                for name in ("call_value", "warning_value"):
                    if lv.get(name) and value <= float(lv[name]):
                        crossed = name.replace("_value", "")
                        break
            if crossed and crossed != lw.crossed:
                lw.crossed = crossed
                due.append((lw, (f"live collateral value {value:,.0f} is past the {crossed} level "
                                 f"{float(lv[crossed + '_value']):,.0f}")))
                continue
            if not crossed:
                lw.crossed = None
            fall = 1.0 - live / ref
            if fall >= self.move and now - lw.last_check >= self.cooldown:
                due.append((lw, f"collateral value down {fall:.1%} since the last check: levels refreshed"))
        return due

    def book(self, market: str, symbol: str, bid_depth: float, now: float) -> list[tuple[LoanWatch, str]]:
        """``bid_depth``: the value bid within DEPTH_BAND of the mid."""
        k = (market.upper(), symbol.upper())
        hist = self.depth.setdefault(k, deque(maxlen=120))
        due = []
        if len(hist) >= 20:
            typical = statistics.median(hist)
            if typical > 0 and bid_depth < self.thin * typical:
                for lw in self.loans.values():
                    if k in lw.holdings and now - lw.last_check >= self.cooldown:
                        due.append((lw, (f"{symbol} order book thinned to {bid_depth / typical:.0%} of its "
                                         "recent depth within 2% of the price")))
        hist.append(bid_depth)
        return due

    def checked(self, lw: LoanWatch, now: float, levels: dict[str, Any] | None = None) -> None:
        lw.last_check = now
        lw.ref = {hk: self.prices.get(hk, lw.ref.get(hk, 0.0)) for hk in lw.holdings}
        if levels is not None:
            lw.levels = levels


# --------------------------------------------------------------------------- the streams

Tick = tuple[str, float, float | None, float | None, datetime | None]       # symbol, last, bid, ask, when it was made


def _made(text: Any) -> datetime | None:
    """The message's own time, never one from the future: a stream sends its last price again on every connection."""
    if not text:
        return None
    at = datetime.fromisoformat(str(text))
    return min(at if at.tzinfo else at.replace(tzinfo=UTC), datetime.now(UTC))


def onchain_prices(quotes: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Quote]:
    """The quotes good enough to act on on-chain: each with the time it was made (a stream that stopped must look
    stopped on chain too), none with a wide bid and ask, and coins at the middle of theirs."""
    out: dict[str, Quote] = {}
    for (m, s), q in quotes.items():
        if not q.get("last"):
            continue
        bid, ask = float(q.get("bid") or q["last"]), float(q.get("ask") or q["last"])
        if tight(bid, ask):
            out[s if m == "US" else f"{m}:{s}"] = Quote((bid + ask) / 2 if m == "CRYPTO" else float(q["last"]), unix(q["quoted_at"]))
    return out


def coinbase_ticker(msg: dict[str, Any]) -> Tick | None:
    """From a Coinbase ``ticker`` message for a USD product."""
    if msg.get("type") != "ticker" or not str(msg.get("product_id", "")).endswith("-USD"):
        return None
    try:
        last = float(msg["price"])
    except (KeyError, TypeError, ValueError):
        return None
    bid = float(msg["best_bid"]) if msg.get("best_bid") else None
    ask = float(msg["best_ask"]) if msg.get("best_ask") else None
    return str(msg["product_id"]).split("-")[0], last, bid, ask, _made(msg.get("time"))


class Book:
    """A Coinbase ``level2_batch`` order book for one product (bids and asks by price)."""

    def __init__(self) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}

    def apply(self, msg: dict[str, Any]) -> None:
        if msg.get("type") == "snapshot":
            self.bids = {float(p): float(q) for p, q in msg.get("bids", [])}
            self.asks = {float(p): float(q) for p, q in msg.get("asks", [])}
        elif msg.get("type") == "l2update":
            for side, p, q in msg.get("changes", []):
                book = self.bids if side == "buy" else self.asks
                if float(q) == 0:
                    book.pop(float(p), None)
                else:
                    book[float(p)] = float(q)

    def bid_depth(self, band: float = DEPTH_BAND) -> float:
        if not self.bids or not self.asks:
            return 0.0
        mid = (max(self.bids) + min(self.asks)) / 2
        return sum(p * q for p, q in self.bids.items() if p >= mid * (1 - band))


def kraken_ticker(msg: dict[str, Any]) -> list[Tick]:
    """From a Kraken v2 ticker message (tokenized stocks: "TSLAx/USD"
    -> TSLAX, the symbol Lombard uses)."""
    if msg.get("channel") != "ticker" or msg.get("type") not in ("snapshot", "update"):
        return []
    out = []
    for d in msg.get("data") or []:
        sym = str(d.get("symbol", "")).split("/")[0].upper()
        if sym and d.get("last"):
            out.append((sym, float(d["last"]), float(d["bid"]) if d.get("bid") else None,
                        float(d["ask"]) if d.get("ask") else None, _made(d.get("timestamp"))))
    return out


def alpaca_prices(msgs: list[dict[str, Any]]) -> list[Tick]:
    """From Alpaca stream messages: trades ("t") and quotes ("q")."""
    out: list[Tick] = []
    for m in msgs:
        if m.get("T") == "t" and m.get("p"):
            out.append((str(m["S"]), float(m["p"]), None, None, _made(m.get("t"))))
        elif m.get("T") == "q" and m.get("bp") and m.get("ap") and tight(float(m["bp"]), float(m["ap"])):
            out.append((str(m["S"]), (float(m["bp"]) + float(m["ap"])) / 2, float(m["bp"]), float(m["ap"]), _made(m.get("t"))))
    return out


# --------------------------------------------------------------------------- the service

class Watcher:
    def __init__(self, platform: Any, watch: Watch | None = None) -> None:
        self.platform = platform
        self.watch = watch or Watch()
        self.quotes: dict[tuple[str, str], dict[str, Any]] = {}
        self.queue: asyncio.Queue[tuple[LoanWatch, str]] = asyncio.Queue()
        self.stats: dict[str, int] = {"prices": 0, "rechecks": 0, "errors": 0}

    def _quote(self, market: str, symbol: str, last: float, bid: float | None, ask: float | None, at: datetime | None = None) -> None:
        self.quotes[(market, symbol)] = {"market": market, "symbol": symbol, "last": last, "bid": bid or last,
                                         "ask": ask or last, "quoted_at": (at or datetime.now(UTC)).isoformat()}

    def on_price(self, market: str, symbol: str, last: float, bid: float | None = None, ask: float | None = None,
                 at: datetime | None = None) -> None:
        """``at``: when the price was made, if the source says (now, for a live stream)."""
        self.stats["prices"] += 1
        self._quote(market, symbol, last, bid, ask, at)
        for item in self.watch.price(market, symbol, last, time.monotonic()):
            self.queue.put_nowait(item)

    def on_depth(self, market: str, symbol: str, depth: float) -> None:
        for item in self.watch.book(market, symbol, depth, time.monotonic()):
            self.queue.put_nowait(item)

    def refresh(self) -> None:
        from app.product import service as S
        self.watch.load(S.watchlist(self.platform.db))

    def recheck(self, lw: LoanWatch, reason: str) -> dict[str, Any]:
        from app.platform.context import reset_principal, set_principal
        from app.product import marketfeed
        from app.product import service as S
        quotes = [self.quotes[k] for k in lw.holdings if k in self.quotes]
        if quotes:
            with self.platform.db.transaction("*") as conn:
                marketfeed.ingest_quotes(conn, quotes, "lombard_live", "lombard_watcher")
        token = set_principal(S.principal_for_job({"tenant_id": lw.tenant_id}))
        try:
            with self.platform.db.transaction(lw.tenant_id):
                res = S.monitor_loan(lw.loan_id, force=True)
                S.emit("loan.live_recheck", lw.loan_id, {"reason": reason, "stage": res.get("stage")}, "info")
        finally:
            reset_principal(token)
        levels = None
        try:
            with self.platform.db.transaction(lw.tenant_id):
                token = set_principal(S.principal_for_job({"tenant_id": lw.tenant_id}))
                try:
                    levels = S.watch_levels(S._loan(lw.loan_id)["body"].get("latest_monitoring") or {})
                finally:
                    reset_principal(token)
        except Exception:  # noqa: BLE001, S110 - the next watchlist refresh brings them
            pass
        self.watch.checked(lw, time.monotonic(), levels)
        self.stats["rechecks"] += 1
        return res

    async def _rechecks(self) -> None:
        while True:
            lw, reason = await self.queue.get()
            urgent = reason.startswith("live collateral value")          # a level crossed: never waits
            if not urgent and time.monotonic() - lw.last_check < self.watch.cooldown:
                continue
            try:
                await asyncio.to_thread(self.recheck, lw, reason)
            except Exception as exc:  # noqa: BLE001 - one loan's failure must not stop the watcher
                self.stats["errors"] += 1
                print(json.dumps({"watcher": "recheck_failed", "loan": lw.loan_id, "error": str(exc)[:300]}),
                      flush=True)

    async def _refresh_loop(self, every: float = 60.0) -> None:
        while True:
            try:
                await asyncio.to_thread(self.refresh)
            except Exception as exc:  # noqa: BLE001
                print(json.dumps({"watcher": "refresh_failed", "error": str(exc)[:300]}), flush=True)
            print(json.dumps({"watcher": "status", "loans": len(self.watch.loans), **self.stats}), flush=True)
            await asyncio.sleep(every)

    async def _coinbase(self) -> None:
        import importlib
        ws_lib = importlib.import_module("websockets")
        books: dict[str, Book] = {}
        while True:
            syms = sorted(self.watch.symbols().get("CRYPTO", set()) - set(self._tokenized()))
            if not syms:
                await asyncio.sleep(15)
                continue
            products = [f"{s}-USD" for s in syms]
            try:
                async with ws_lib.connect(COINBASE_WS, max_size=2 ** 24) as ws:
                    await ws.send(json.dumps({"type": "subscribe", "product_ids": products,
                                              "channels": ["ticker", "level2_batch"]}))
                    started = time.monotonic()
                    async for raw in ws:
                        m = json.loads(raw)
                        t = coinbase_ticker(m)
                        if t:
                            self.on_price("CRYPTO", *t)
                        elif m.get("type") in ("snapshot", "l2update"):
                            sym = str(m.get("product_id", "")).split("-")[0]
                            b = books.setdefault(sym, Book())
                            b.apply(m)
                            if m.get("type") == "l2update":
                                self.on_depth("CRYPTO", sym, b.bid_depth())
                        if time.monotonic() - started > 300 and sorted(self.watch.symbols().get("CRYPTO", set()) - set(self._tokenized())) != syms:
                            break                                    # resubscribe to the new set
            except Exception as exc:  # noqa: BLE001 - reconnect
                print(json.dumps({"watcher": "coinbase_reconnect", "error": str(exc)[:200]}), flush=True)
                await asyncio.sleep(5)

    def _tokenized(self) -> dict[str, str]:
        try:
            from app.lab import data as labdata
            return labdata.tokenized_pairs()
        except Exception:  # noqa: BLE001
            return {}

    async def _kraken(self) -> None:
        """Tokenized stocks on Kraken's v2 ticker (11 Dec 2026)."""
        import importlib
        ws_lib = importlib.import_module("websockets")
        while True:
            pairs = self._tokenized()
            syms = sorted(self.watch.symbols().get("CRYPTO", set()) & set(pairs))
            if not syms:
                await asyncio.sleep(15)
                continue
            names = [pairs[s_][:-3] + "/USD" for s_ in syms]           # TSLAxUSD -> TSLAx/USD
            try:
                async with ws_lib.connect(KRAKEN_WS) as ws:
                    await ws.send(json.dumps({"method": "subscribe", "params": {"channel": "ticker", "symbol": names}}))
                    started = time.monotonic()
                    async for raw in ws:
                        for k in kraken_ticker(json.loads(raw)):
                            self.on_price("CRYPTO", *k)
                        if time.monotonic() - started > 300 and sorted(self.watch.symbols().get("CRYPTO", set()) & set(pairs)) != syms:
                            break
            except Exception as exc:  # noqa: BLE001 - reconnect
                print(json.dumps({"watcher": "kraken_reconnect", "error": str(exc)[:200]}), flush=True)
                await asyncio.sleep(5)

    async def _alpaca(self) -> None:
        import importlib
        ws_lib = importlib.import_module("websockets")
        feed = os.environ.get("ALPACA_STREAM_FEED", "iex")
        cap = int(os.environ.get("ALPACA_STREAM_SYMBOLS", "30"))
        while True:
            syms = self._us_stream(cap)[0]
            if not syms:
                await asyncio.sleep(15)
                continue
            try:
                async with ws_lib.connect(ALPACA_WS.format(feed=feed)) as ws:
                    await ws.send(json.dumps({"action": "auth", "key": os.environ.get("ALPACA_API_KEY", ""),
                                              "secret": os.environ.get("ALPACA_SECRET_KEY", "")}))
                    await ws.send(json.dumps({"action": "subscribe", "trades": syms, "quotes": syms}))
                    started = time.monotonic()
                    async for raw in ws:
                        for a in alpaca_prices(json.loads(raw)):
                            self.on_price("US", *a)
                        if time.monotonic() - started > 300 and self._us_stream(cap)[0] != syms:
                            break
            except Exception as exc:  # noqa: BLE001
                print(json.dumps({"watcher": "alpaca_reconnect", "error": str(exc)[:200]}), flush=True)
                await asyncio.sleep(10)

    def _us_stream(self, cap: int) -> tuple[list[str], list[str]]:
        """(streamed, left out). The on-chain markets' stocks come first: contracts act on those prices by themselves."""
        markets, loans = self._markets_symbols(), self.watch.symbols().get("US", set())
        syms = sorted(markets) + sorted(loans - markets)
        return syms[:cap], syms[cap:]

    async def _alpaca_left_out(self, every: float = 60.0) -> None:
        """Stocks over the stream's limit: their last trade, every minute, with the trade's own time."""
        from app.platform.ingestion import _alpaca_latest_trades
        cap = int(os.environ.get("ALPACA_STREAM_SYMBOLS", "30"))
        while True:
            await asyncio.sleep(every)
            left = self._us_stream(cap)[1]
            if not left:
                continue
            print(json.dumps({"watcher": "alpaca_over_the_limit", "polled_instead": left[:50]}), flush=True)
            for i in range(0, len(left), 100):
                try:
                    for s, (px, at) in (await asyncio.to_thread(_alpaca_latest_trades, left[i:i + 100])).items():
                        self.on_price("US", s, px, at=at)
                except Exception as exc:  # noqa: BLE001 - tried again in a minute
                    self.stats["errors"] += 1
                    print(json.dumps({"watcher": "alpaca_poll_failed", "error": str(exc)[:200]}), flush=True)

    @staticmethod
    def _markets_symbols() -> set[str]:
        """The listed on-chain assets' US symbols, only where this watcher runs the Markets keeper.

        Alpaca allows one live data stream per account. Production has no keeper key, so it does
        not subscribe to these symbols and stays off the stream until it watches loans of its own;
        staging, which runs the keeper for the test networks, keeps the connection (16 Dec 2026)."""
        try:
            from app.onchain import keeper
            return keeper.symbols() if keeper.enabled() and keeper.role() != "sales" else set()
        except Exception:  # noqa: BLE001
            return set()

    def _last_close(self, market: str, symbol: str) -> Quote | None:
        with self.platform.db.transaction("*") as c:
            r = c.fetchone("SELECT bar_date, close FROM product_market_bars WHERE market=%s AND symbol=%s "
                           "ORDER BY bar_date DESC, revision DESC LIMIT 1", (market, symbol))
        return Quote(float(r["close"]), unix(f"{r['bar_date']}T00:00:00+00:00")) if r else None

    async def _markets(self) -> None:
        """Lombard Markets (11 Dec 2026): every minute, push live prices to the on-chain oracles and
        check every loan held in the market contracts (app.onchain.keeper)."""
        from app.onchain import alarms, keeper, quotes
        if not keeper.enabled():
            return
        quotes.closes = self._last_close
        while True:
            await asyncio.sleep(60)
            prices, troubles = onchain_prices(self.quotes), []  # type: dict[str, Quote], list[str]
            if keeper.role() == "sales":
                try:
                    prices = await asyncio.to_thread(quotes.own, keeper.symbols())
                except Exception as exc:  # noqa: BLE001 - with nothing to compare with, the keeper holds back and says so
                    prices = {}
                    troubles.append(f"prices: own quotes failed: {str(exc)[:200]}")
                    print(json.dumps({"watcher": "own_quotes_failed", "error": str(exc)[:300]}), flush=True)
            try:
                from app.onchain import solana_keeper
                sol = await asyncio.to_thread(solana_keeper.tick, prices)
                troubles += [f"solana: {e}" for e in sol.get("errors") or []]
                if sol.get("pushed") or sol.get("errors") or any(r.get("margin_call_tx") or r.get("cured_tx") or r.get("sale")
                                                                  or r.get("refused") for r in sol.get("loans") or []):
                    print(json.dumps({"watcher": "markets_solana", **sol}, default=str)[:4000], flush=True)
            except Exception as exc:  # noqa: BLE001
                troubles.append(f"solana: pass failed: {str(exc)[:200]}")
                print(json.dumps({"watcher": "markets_solana_failed", "error": str(exc)[:300]}), flush=True)
            try:
                out = await asyncio.to_thread(keeper.tick, prices)
                troubles += out.get("errors") or []
                acted = out.get("pushed") or out.get("errors") or out.get("allocated") or [r for r in out.get("loans") or []
                                                                   if r.get("margin_call_tx") or r.get("past_liquidation_level")]
                if acted:
                    print(json.dumps({"watcher": "markets", **out}, default=str)[:4000], flush=True)
                from app.onchain import levels
                key = keeper.keeper_key()
                changed = [] if key is None else await asyncio.to_thread(
                    levels.step, self.platform.db, levels.open_loans_of(out.get("loans") or []), key)
                if changed:
                    print(json.dumps({"watcher": "markets_levels", "loans": changed}, default=str)[:4000], flush=True)
                self.stats["markets_ticks"] = self.stats.get("markets_ticks", 0) + 1
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                troubles.append(f"markets: pass failed: {str(exc)[:200]}")
                print(json.dumps({"watcher": "markets_failed", "error": str(exc)[:300]}), flush=True)
            if tell := alarms.due(troubles, time.time()):                 # a line of its own: the alert policy emails it
                print(json.dumps({"watcher": "markets_alarm", "say": tell})[:8000], flush=True)

    async def _ngx(self) -> None:
        from app.historical_data.ngnmarket import NGNMarketHistoricalProvider
        from app.platform.ingestion import ngx_stream_snapshot, parse_ngx_stream
        while True:
            syms = sorted(self.watch.symbols().get("NGX", set()))[:30]
            if syms:
                try:
                    key = NGNMarketHistoricalProvider()._api_key()
                    msgs = await asyncio.to_thread(ngx_stream_snapshot, syms, key)
                    for msg in msgs:
                        for r in parse_ngx_stream(msg):
                            self.on_price("NGX", r["symbol"], float(r["close"]))
                except Exception as exc:  # noqa: BLE001
                    print(json.dumps({"watcher": "ngx_failed", "error": str(exc)[:200]}), flush=True)
            await asyncio.sleep(120)      # NGNMarket refreshes NGX prices about every 20 minutes

    async def _wallet_prices(self) -> None:
        """What each coin in Tiva's wallets can be sold for (app.wallets.prices): here, because the payment service must not
        hold the key that signs these prices."""
        key = os.environ.get("CRI_WALLETS_PRICE_KEY")
        if not key or key == "UNSET":
            return
        from app.wallets.gateway import Gateway
        from app.wallets.prices import Prices
        prices = Prices(Gateway())
        while True:
            start = time.monotonic()
            try:
                self.stats["wallet_prices"] = await asyncio.to_thread(prices.run, self.platform.db)
            except Exception as exc:  # noqa: BLE001 - coins can't pay until it works again; dollars can
                print(json.dumps({"watcher": "wallet_prices_failed", "error": str(exc)[:200]}), flush=True)
            await asyncio.sleep(max(1.0, 60 - (time.monotonic() - start)))

    async def _health(self) -> None:
        """Cloud Run's health check and a status line: GET / answers with the watcher's counts."""
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readline()
                body = json.dumps({"watcher": "running", "loans": len(self.watch.loans),
                                   "symbols": {k: len(v) for k, v in self.watch.symbols().items()}, **self.stats})
                writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                             f"Connection: close\r\n\r\n{body}".encode())
                await writer.drain()
            finally:
                writer.close()
        server = await asyncio.start_server(handle, "0.0.0.0", int(os.environ.get("PORT", "8080")))  # nosec B104 - Cloud Run
        async with server:
            await server.serve_forever()

    async def run(self) -> None:
        if os.environ.get("CRI_MARKETS_ROLE") == "sales":          # cri-keeper: margin calls and sales, nothing else
            await asyncio.gather(self._health(), self._markets())
            return
        await asyncio.gather(self._health(), self._refresh_loop(), self._rechecks(), self._coinbase(),
                             self._kraken(), self._alpaca(), self._alpaca_left_out(), self._ngx(), self._markets(), self._wallet_prices())


def main() -> None:
    from app.platform.app import Platform
    from app.platform.db import Database
    from app.platform.settings import load_settings
    st = load_settings()
    asyncio.run(Watcher(Platform(st, Database(st.database_url))).run())


if __name__ == "__main__":
    main()
