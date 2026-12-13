"""Aave and Morpho in Lombard Markets (founder, 11 Dec 2026): every market either protocol offers,
market agnostic, read live from their public APIs and cached.

- Borrowers see what Aave and Morpho would lend against what they hold, next to Lombard's
  lenders (``markets``).
- Institutions see DeFi borrowers' open requests: Morpho Midnight's public order books, the
  borrowers' side (``borrow_requests``), labelled "DeFi borrower" only.
Lombard's view: where Lombard's risk engine covers a market's collateral (crypto majors, US
stocks), each row carries Lombard's own limit, margin-call and sale levels next to the protocol's
liquidation LTV (a ``markets_view`` job, refreshed daily); elsewhere it says "not assessed yet".
Read-only; nothing here moves money."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

MORPHO_GRAPHQL = "https://blue-api.morpho.org/graphql"
MORPHO_REST = "https://api.morpho.org"
AAVE_GRAPHQL = "https://api.v3.aave.com/graphql"
TTL = 600
NOT_ASSESSED = "not assessed yet"
MIDNIGHT_CHAINS = (1, 8453, 42161, 10, 137, 130, 747474, 4663)
AAVE_CHAINS = [1, 8453, 42161, 10, 137, 56, 43114, 100, 59144, 324, 534352, 1088, 5000, 146, 57073, 9745, 4326]
CHAIN_NAMES = {1: "Ethereum", 8453: "Base", 42161: "Arbitrum", 10: "Optimism", 137: "Polygon", 130: "Unichain",
               747474: "Katana", 4663: "Robinhood Chain", 56: "BNB Chain", 43114: "Avalanche"}

_cache: dict[str, tuple[float, Any]] = {}


def _get(url: str, timeout: float = 30) -> Any:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"accept": "application/json", "user-agent": "rpc-client/1.0"}),  # nosec B310 - fixed https URLs
                                timeout=timeout) as r:
        return json.loads(r.read())


def _post(url: str, query: str, variables: dict[str, Any] | None = None, timeout: float = 60) -> Any:
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json", "accept": "application/json", "user-agent": "rpc-client/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310 - fixed https URLs
        js = json.loads(r.read())
    if js.get("errors") and not js.get("data"):
        raise RuntimeError(str(js["errors"])[:300])
    return js["data"]


def _cached(name: str, fn: Any) -> Any:
    hit = _cache.get(name)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    val = fn()
    _cache[name] = (time.time(), val)
    return val


def _f(x: Any) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------- lenders' side

MORPHO_Q = """query($skip:Int){ markets(first: 1000, skip: $skip, where: {listed: true}) {
  items { marketId lltv oracle { address } irmAddress morphoBlue { address chain { id network } }
          loanAsset { symbol address decimals } collateralAsset { symbol address decimals }
          state { supplyAssetsUsd borrowAssetsUsd liquidityAssetsUsd borrowApy utilization } } } }"""

AAVE_Q = """query($chains:[ChainId!]!) { markets(request: {chainIds: $chains}) {
  name address chain { chainId name }
  reserves { underlyingToken { symbol address decimals }
             supplyInfo { maxLTV { value } liquidationThreshold { value } canBeCollateral }
             borrowInfo { apy { value } borrowingState availableLiquidity { usd } total { usd } }
             size { usd } } } }"""


def morpho_blue() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for skip in range(0, 10_000, 1000):
        page = (_post(MORPHO_GRAPHQL, MORPHO_Q, {"skip": skip}).get("markets") or {}).get("items") or []
        items += page
        if len(page) < 1000:
            break
    rows = []
    for m in items:
        col, loan = m.get("collateralAsset"), m.get("loanAsset")
        if not col or not loan:
            continue                                     # idle markets: nothing to borrow against
        st = m.get("state") or {}
        chain = (m.get("morphoBlue") or {}).get("chain") or {}
        rows.append({
            "protocol": "Morpho", "kind": "variable rate", "chain_id": chain.get("id"), "chain": chain.get("network"),
            "market": m.get("marketId"), "collateral": col["symbol"], "collateral_address": col["address"],
            "loan": loan["symbol"], "loan_address": loan["address"],
            "liquidation_ltv": (_f(m.get("lltv")) or 0) / 1e18 or None,     # Morpho borrowers may go up to the LLTV
            "max_ltv": (_f(m.get("lltv")) or 0) / 1e18 or None,
            "borrow_apy": _f(st.get("borrowApy")), "available_usd": _f(st.get("liquidityAssetsUsd")),
            "borrowed_usd": _f(st.get("borrowAssetsUsd")), "lombard_view": NOT_ASSESSED,
            # what a vault needs to act on this market (Morpho's own contract and the market's key)
            "morpho": (m.get("morphoBlue") or {}).get("address"),
            "params": {"loan_token": loan["address"], "collateral_token": col["address"], "oracle": (m.get("oracle") or {}).get("address"),
                       "irm": m.get("irmAddress"), "lltv": str(m.get("lltv") or 0)}})
    return rows


def aave() -> list[dict[str, Any]]:
    """Aave lends from a pool per market: each collateral reserve can back each borrowable reserve."""
    rows = []
    for mk in _post(AAVE_GRAPHQL, AAVE_Q, {"chains": AAVE_CHAINS}).get("markets") or []:
        reserves = mk.get("reserves") or []
        borrowable = [r for r in reserves if ((r.get("borrowInfo") or {}).get("borrowingState") or "").upper() == "ENABLED"]
        chain = mk.get("chain") or {}
        for c in reserves:
            si = c.get("supplyInfo") or {}
            if not si.get("canBeCollateral"):
                continue
            for b in borrowable:
                if b is c:
                    continue
                rows.append({
                    "protocol": "Aave", "kind": "variable rate", "market": mk.get("name"), "pool": mk.get("address"),
                    "chain_id": chain.get("chainId"), "chain": chain.get("name"),
                    "collateral": c["underlyingToken"]["symbol"], "collateral_address": c["underlyingToken"]["address"],
                    "loan": b["underlyingToken"]["symbol"], "loan_address": b["underlyingToken"]["address"],
                    "max_ltv": _f((si.get("maxLTV") or {}).get("value")),
                    "liquidation_ltv": _f((si.get("liquidationThreshold") or {}).get("value")),
                    "borrow_apy": _f(((b.get("borrowInfo") or {}).get("apy") or {}).get("value")),
                    "available_usd": _f(((b.get("borrowInfo") or {}).get("availableLiquidity") or {}).get("usd")),
                    "borrowed_usd": _f(((b.get("borrowInfo") or {}).get("total") or {}).get("usd")),
                    "pool_size_usd": _f((b.get("size") or {}).get("usd")),
                    "lombard_view": NOT_ASSESSED})
    return rows


# Aave V4 (hub and spoke; the Equities Hub on Base since 25 Sep 2026): Aave's public V4 API.
AAVE_V4_GRAPHQL = "https://api.v4.aave.com/graphql"
AAVE_V4_CHAINS = [1, 8453]
AAVE_V4_Q = """query($chains: [ChainId!]!) { reserves(request: {query: {chainIds: $chains}}) {
  id canBorrow canUseAsCollateral status { frozen paused active }
  chain { chainId name }
  spoke { id name displayName address }
  settings { collateralFactor { value normalized } borrowable collateral }
  summary { borrowApy { value normalized } borrowable { exchange { value } } borrowed { exchange { value } } supplied { exchange { value } } }
  asset { underlying { address tokenizedStock { __typename } info { symbol decimals } } } } }"""


def _frac(p: Any) -> float | None:
    """Aave's PercentNumber as a fraction: ``normalized`` when it is one (0.79), else ``value`` in percent."""
    if not p:
        return None
    for k in ("normalized", "value"):
        v = _f(p.get(k))
        if v is not None:
            return v if v <= 1.5 else v / 100
    return None


def aave_v4(post: Any = None) -> list[dict[str, Any]]:
    """Aave V4: within one spoke, each collateral reserve backs each borrowable reserve (the
    Equities Hub's spoke on Base: Coinbase's tokenized stocks against USDC)."""
    data = (post or _post)(AAVE_V4_GRAPHQL, AAVE_V4_Q, {"chains": AAVE_V4_CHAINS})
    by_spoke: dict[str, list[dict[str, Any]]] = {}
    for r in data.get("reserves") or []:
        st = r.get("status") or {}
        if st.get("paused") or st.get("frozen") or st.get("active") is False:
            continue
        by_spoke.setdefault(str((r.get("spoke") or {}).get("id")), []).append(r)
    rows = []
    for reserves in by_spoke.values():
        coll = [r for r in reserves if r.get("canUseAsCollateral") or (r.get("settings") or {}).get("collateral")]
        borr = [r for r in reserves if r.get("canBorrow") or (r.get("settings") or {}).get("borrowable")]
        for c in coll:
            for b in borr:
                if b is c:
                    continue
                cu, bu = c["asset"]["underlying"], b["asset"]["underlying"]
                sp, ch, bs = c.get("spoke") or {}, c.get("chain") or {}, b.get("summary") or {}
                rows.append({
                    "protocol": "Aave", "version": "V4", "kind": "variable rate",
                    "market": sp.get("displayName") or sp.get("name"), "spoke": sp.get("address"),
                    "chain_id": ch.get("chainId"), "chain": ch.get("name"),
                    "collateral": cu["info"]["symbol"], "collateral_address": cu["address"],
                    "tokenized_stock": bool(cu.get("tokenizedStock")),
                    "loan": bu["info"]["symbol"], "loan_address": bu["address"],
                    "max_ltv": _frac((c.get("settings") or {}).get("collateralFactor")),
                    "liquidation_ltv": _frac((c.get("settings") or {}).get("collateralFactor")),
                    "borrow_apy": _frac(bs.get("borrowApy")),
                    "available_usd": _f(((bs.get("borrowable") or {}).get("exchange") or {}).get("value")),
                    "borrowed_usd": _f(((bs.get("borrowed") or {}).get("exchange") or {}).get("value")),
                    "lombard_view": NOT_ASSESSED})
    return rows


CRYPTO_COVERED = ("BTC", "ETH", "SOL", "XRP", "DOGE", "LTC", "BCH", "LINK", "AVAX", "DOT", "UNI", "AAVE")
STABLES = ("USDC", "USDT", "DAI", "USDS", "USDE", "SUSDE", "PYUSD", "USD1", "FDUSD", "USDG", "GHO", "FRAX", "LUSD", "USDBC", "EURC")


def coverage(symbol: str) -> tuple[str, str] | None:
    """(Lombard market, symbol) for a DeFi collateral symbol Lombard can assess, else None."""
    n = _norm(symbol)
    if n in CRYPTO_COVERED:
        return "CRYPTO", n
    if n in STABLES or not n.isalpha() or len(n) > 5 or not n.isupper():
        return None
    return "US", n                                   # a tokenized stock (TSLA, NVDA, ...)


def view_items(limit: int = 40) -> list[dict[str, str]]:
    """The collateral Lombard should assess: the covered symbols of the most-borrowed markets."""
    rows = []
    for name, fn in (("morpho", morpho_blue), ("aave", aave), ("aave_v4", aave_v4)):
        try:
            rows += _cached(name, fn)
        except (OSError, RuntimeError, ValueError, urllib.error.URLError):
            continue
    seen: dict[str, dict[str, str]] = {}
    for r in sorted(rows, key=lambda r: -(r.get("borrowed_usd") or r.get("pool_size_usd") or 0)):
        c = coverage(r["collateral"])
        if c and f"{c[0]}:{c[1]}" not in seen:
            seen[f"{c[0]}:{c[1]}"] = {"key": f"{c[0]}:{c[1]}", "market": c[0], "symbol": c[1]}
        if len(seen) >= limit:
            break
    return list(seen.values())


def apply_views(rows: list[dict[str, Any]], views: dict[str, Any]) -> None:
    for r in rows:
        c = coverage(r["collateral"])
        v = views.get(f"{c[0]}:{c[1]}") if c else None
        if v and v.get("status") == "assessed":
            r["lombard_view"] = {"max_ltv": v["max_ltv"], "call_ltv": v["call_ltv"], "sale_ltv": v["sale_ltv"]}
            lltv = r.get("liquidation_ltv")
            r["lombard_note"] = (f"Lombard would lend up to {v['max_ltv']:.0%} (margin call at {v['call_ltv']:.0%})"
                                 + (f"; this market liquidates at {lltv:.0%}" if lltv else ""))
        else:
            r["lombard_view"] = NOT_ASSESSED


DOLLARS = {"USDC", "USDT", "USDT0", "USD₮0", "PYUSD", "USDS", "DAI", "USDG", "RLUSD", "FDUSD", "USD1", "GHO", "FRAX", "USDE"}
MIN_AVAILABLE_USD = 50_000


def _relevance(r: dict[str, Any]) -> tuple[Any, ...]:
    """A borrower's order: dollar loans first, then markets with real money left to borrow, the
    deepest first (sorting by rate alone puts idle markets with a near-zero rate on top)."""
    dollar = str(r.get("loan") or "").upper() in DOLLARS
    raw = r.get("available_usd")
    avail = float(raw) if raw is not None else float(r.get("pool_size_usd") or 0.0)
    return (not dollar, avail < MIN_AVAILABLE_USD, -avail)


def markets(collateral: list[str] | None = None, loan: str | None = None, limit: int = 200,
            views: dict[str, Any] | None = None, sort: str = "relevant") -> dict[str, Any]:
    """Every Aave and Morpho market that lends against ``collateral`` (symbols, any of them):
    dollar loans with money available first (``sort="cheapest"``: lowest rate first). Each protocol
    is fetched separately so one outage does not hide the other."""
    rows, errors = [], {}
    for name, fn in (("morpho", morpho_blue), ("aave", aave), ("aave_v4", aave_v4)):
        try:
            rows += _cached(name, fn)
        except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
            errors[name] = f"{type(exc).__name__}: {str(exc)[:200]}"
    want = {_norm(s) for s in collateral or []}
    if want:
        rows = [r for r in rows if _norm(r["collateral"]) in want]
    if loan:
        rows = [r for r in rows if _norm(r["loan"]) == _norm(loan)]
    if sort == "cheapest":
        rows = sorted(rows, key=lambda r: (r["borrow_apy"] is None, r["borrow_apy"] or 0))
    else:
        rows = sorted(rows, key=_relevance)
    out = [dict(r) for r in rows[:limit]]
    apply_views(out, views or {})
    return {"markets": out, "count": len(rows), "errors": errors, "lombard_views": len(views or {}), "cached_for_seconds": TTL}


def _norm(sym: str) -> str:
    """TSLA, TSLAx (xStocks), TSLAon (Ondo), TSLAc (Coinbase) and Robinhood's TSLA token count as the same stock;
    WETH as ETH. Only the issuers' lowercase suffixes are stripped (GMX stays GMX)."""
    s = (sym or "").strip()
    for suffix in ("on", "x", "c"):                      # Ondo, xStocks, Coinbase (NVDAc)
        base = s[:-len(suffix)]
        if (s.endswith(suffix) and 1 <= len(base) <= 5 and base.isalpha() and base.isupper()
                and base not in ("ETH", "BTC", "SOL", "USD")):     # ETHx is staked ETH, not a stock
            return base
    s = s.upper()
    return {"WETH": "ETH", "WBTC": "BTC", "CBBTC": "BTC", "TBTC": "BTC"}.get(s, s)


# ---------------------------------------------------------------------------- borrowers' side

def midnight_books() -> list[dict[str, Any]]:
    books = []
    for chain in MIDNIGHT_CHAINS:
        cursor = None
        for _ in range(100):
            js = _get(f"{MORPHO_REST}/v0/midnight/books?chain_ids={chain}&limit=20" + (f"&cursor={cursor}" if cursor else ""))
            for b in js.get("data") or []:
                if b.get("asks") or b.get("bids"):
                    books.append({"chain_id": chain, "chain": CHAIN_NAMES.get(chain, str(chain)), **b})
            cursor = js.get("cursor") or (js.get("pagination") or {}).get("next_cursor") or (js.get("meta") or {}).get("next_cursor")
            if not cursor:
                break
    return books


def borrow_requests() -> dict[str, Any]:
    """DeFi borrowers' open requests on Morpho Midnight (fixed rate, fixed maturity): what each
    borrower posts to borrow, against which collateral. Institutions can fill them."""
    try:
        books = _cached("midnight", midnight_books)
    except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
        return {"requests": [], "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    out = []
    for b in books:
        for a in b.get("asks") or []:
            out.append({"label": "DeFi borrower", "protocol": "Morpho Midnight", "chain_id": b["chain_id"], "chain": b["chain"],
                        "market": b.get("market_id"), "loan_token": b.get("loan_token"), "maturity": b.get("maturity"),
                        "collaterals": [c.get("token") for c in b.get("collaterals") or []], "offer": a,
                        "lombard_view": NOT_ASSESSED})
    return {"requests": out, "books_with_offers": len(books), "cached_for_seconds": TTL}
