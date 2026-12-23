"""Every tokenized stock, from every issuer, on every network (founder, 23 Dec 2026).

Lombard Markets lends against any tokenized stock a borrower puts in their vault: xStocks (NVDAx),
Ondo (NVDAon), Robinhood's stock tokens, Binance's bStocks, Dinari's dShares and whoever issues next.
This module keeps the list, from CoinGecko's tokenized-stock categories joined with every coin's
contract addresses, and maps each token to the US stock or ETF it tracks (one token, one share), so
Lombard's risk engine and price feeds treat NVDAx on X Layer, NVDAon on Ethereum and Robinhood's NVDA
on Robinhood Chain as NVIDIA.

Read-only, cached for a day. CoinGecko's public API needs no key; COINGECKO_API_KEY (a demo key)
raises its rate limit. A token whose stock can't be identified is listed with ``underlying`` None
and is not lent against until it is mapped (``OVERRIDES``).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

API = "https://api.coingecko.com/api/v3"
# CoinGecko's category ids (checked 24 Dec 2026); a token in a category that isn't a US stock or ETF
# (a treasury fund, a pre-IPO share) finds no ticker on Alpaca's list and is not lent against.
CATEGORIES = ("tokenized-stock", "xstocks-ecosystem", "robinhood-chain-stocks-ecosystem", "ondo-tokenized-assets",
              "tokenized-exchange-traded-funds-etfs", "bstocks-ecosystem", "dinari-ecosystem",
              "remora-markets-tokenized-rstocks", "openstock-ecosystem", "four-meme-tokenized-stocks-4stock")
TTL = 24 * 3600
# Hand-checked where a token's name or symbol doesn't say which stock it tracks.
OVERRIDES: dict[str, str] = {"brk.bx": "BRK.B", "brk-bx": "BRK.B", "googlx": "GOOGL", "gldx": "GLD"}
ISSUERS = (("xstock", "xStocks (Backed)"), ("ondo", "Ondo Global Markets"), ("robinhood", "Robinhood"),
           ("bstock", "bStocks (Binance)"), ("dinari", "Dinari dShares"), ("dshare", "Dinari dShares"),
           ("backed", "Backed"), ("swarm", "Swarm"), ("coinbase", "Coinbase"), ("remora", "Remora Markets"),
           ("openstock", "OpenStock"), ("4stock", "Four.meme"))

_cache: dict[str, tuple[float, Any]] = {}


def _get(path: str, params: dict[str, Any] | None = None) -> Any:
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    headers = {"accept": "application/json", "user-agent": "lombard/1.0"}
    if os.environ.get("COINGECKO_API_KEY"):
        headers["x-cg-demo-api-key"] = os.environ["COINGECKO_API_KEY"]
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{API}{path}{q}", headers=headers), timeout=60) as r:  # nosec B310 - fixed https host
                return json.loads(r.read())
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 3:
                raise
            time.sleep(20 * (attempt + 1))         # the public API allows a few calls a minute
    raise RuntimeError("unreachable")


def us_symbols() -> set[str]:
    """Every active US stock and ETF Alpaca lists (Lombard's US price source), for mapping tokens."""
    hit = _cache.get("us_symbols")
    if hit and time.time() - hit[0] < TTL:
        return set(hit[1])
    headers = {"APCA-API-KEY-ID": os.environ.get("ALPACA_API_KEY", ""),
               "APCA-API-SECRET-KEY": os.environ.get("ALPACA_SECRET_KEY", ""), "accept": "application/json"}
    syms: set[str] = set()
    for host in (os.environ.get("ALPACA_TRADING_URL", ""), "https://paper-api.alpaca.markets", "https://api.alpaca.markets"):
        if not host:
            continue
        try:
            req = urllib.request.Request(host.rstrip("/") + "/v2/assets?status=active&asset_class=us_equity", headers=headers)
            with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed https hosts
                syms = {a["symbol"] for a in json.loads(r.read()) if a.get("tradable")}
            if syms:
                break
        except Exception:  # noqa: BLE001, S112 - the next host (a missing key or a down host)
            continue
    if syms:
        _cache["us_symbols"] = (time.time(), syms)
    return syms


def is_us_stock(sym: str) -> bool:
    """With Alpaca's list when it can be read; otherwise a ticker's shape (flagged in the summary)."""
    syms = us_symbols()
    return sym in syms if syms else bool(re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", sym))


def issuer(name: str, categories: set[str]) -> str:
    text = (name + " " + " ".join(sorted(categories))).lower()
    for key, label in ISSUERS:
        if key in text:
            return label
    return "other"


def underlying(symbol: str, name: str, is_stock: Callable[[str], bool]) -> str | None:
    """The US ticker a token tracks: NVDAx, NVDAON, XNVDA, NVDA.d, bNVDA, NVDA (Robinhood) -> NVDA,
    checked against the stock universe so XRP isn't read as R, nor GMX as GM."""
    s = symbol.strip()
    if s.lower() in OVERRIDES:
        return OVERRIDES[s.lower()]
    u = s.upper()
    cands = [u]
    for suf in ("X", "ON", ".D", "D", "B", "C"):
        if u.endswith(suf) and len(u) > len(suf):
            cands.append(u[: -len(suf)])
    for pre in ("X", "B", "D", "W"):
        if u.startswith(pre) and len(u) > len(pre):
            cands.append(u[len(pre):])
    m = re.search(r"\(([A-Z.]{1,6})\)", name)            # "NVIDIA Corp (NVDA)"
    if m:
        cands.insert(0, m.group(1))
    for c in cands:
        c = c.strip(".-")
        if 1 <= len(c) <= 6 and is_stock(c):
            return c
    return None


def registry(is_stock: Callable[[str], bool], get: Callable[..., Any] = _get) -> list[dict[str, Any]]:
    """One row per token per network: issuer, the stock it tracks, network, contract address."""
    ids: dict[str, set[str]] = {}
    for cat in CATEGORIES:
        page = 1
        while True:
            try:
                rows = get("/coins/markets", {"vs_currency": "usd", "category": cat, "per_page": 250, "page": page})
            except Exception:  # noqa: BLE001 - a category CoinGecko doesn't have
                rows = []
            for r in rows or []:
                ids.setdefault(r["id"], set()).add(cat)
            if not os.environ.get("COINGECKO_API_KEY"):
                time.sleep(2)
            if not rows or len(rows) < 250:
                break
            page += 1
    platforms = {p["id"]: p for p in get("/asset_platforms")}
    out = []
    for coin in get("/coins/list", {"include_platform": "true"}):
        cats = ids.get(coin["id"])
        if not cats:
            continue
        under = underlying(coin.get("symbol", ""), coin.get("name", ""), is_stock)
        for plat, addr in (coin.get("platforms") or {}).items():
            if not plat or not addr:
                continue
            p = platforms.get(plat) or {}
            out.append({"id": coin["id"], "token_symbol": coin.get("symbol", "").upper(), "name": coin.get("name"),
                        "issuer": issuer(coin.get("name", ""), cats), "underlying": under,
                        "network": plat, "chain_id": p.get("chain_identifier"), "address": addr,
                        "evm": isinstance(p.get("chain_identifier"), int)})
    return sorted(out, key=lambda r: (r["underlying"] or "~", r["issuer"], r["network"]))


_building: dict[str, Any] = {}


def cached(is_stock: Callable[[str], bool]) -> list[dict[str, Any]] | None:
    """The registry if built in the last day; otherwise starts building it in the background (CoinGecko's
    public API allows a few calls a minute, so a first build takes minutes) and returns the last one, or
    None if there is none yet."""
    import threading

    hit = _cache.get("registry")
    if hit and time.time() - hit[0] < TTL:
        return list(hit[1])
    t = _building.get("thread")
    if not (t and t.is_alive()):
        def build() -> None:
            try:
                _cache["registry"] = (time.time(), registry(is_stock))
                _building.pop("error", None)
            except Exception as exc:  # noqa: BLE001 - reported by the route, retried on the next request
                _building["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        t = threading.Thread(target=build, daemon=True, name="stocks-registry")
        _building["thread"] = t
        t.start()
    return list(hit[1]) if hit else None


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    stocks = {r["underlying"] for r in rows if r["underlying"]}
    return {"tokens": len({r["id"] for r in rows}), "stocks": len(stocks), "listings": len(rows),
            "unmapped": sorted({r["token_symbol"] for r in rows if not r["underlying"]}),
            "issuers": sorted({r["issuer"] for r in rows}), "networks": sorted({r["network"] for r in rows})}
