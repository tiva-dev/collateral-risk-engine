"""Lombard Markets keeper (11 Dec 2026): keeps loans held in the market contracts under live watch.

Run by the live watcher every minute:
  - pushes Lombard's live prices to each listed asset's PushOracle when the price has moved by
    more than PUSH_MOVE or the last push is older than PUSH_AGE (the contracts refuse stale prices);
  - reads every open loan and sends a margin call when its LTV is past the call level and no call
    is open (the contract itself checks, and estimateGas stops a call it would refuse).
  - sells collateral of a loan past its liquidation level (or called out and not cured, or past
    maturity): enough of the largest holding to bring it back to its target LTV (all of the debt
    after maturity), through whichever route pays most right now: on-chain pools (the pool
    adapter, priced with the pool's quoter) or a market maker's signed quote (the quote
    adapter). The market contract still refuses a sale below its own price floor.
The keeper key comes from Secret Manager (CRI_MARKETS_KEEPER_KEY); test networks only. On test
networks the keeper also stands in as the market maker (test dollars, no value).
"""
from __future__ import annotations

import os
import time
from typing import Any

from app.onchain import evm, rpc
from app.onchain.deployments import DEPLOYMENTS

PUSH_MOVE = 0.005           # 0.5%
PUSH_AGE = 6 * 3600         # seconds
MAX_PRICE_AGE = 4 * 86400    # the assets' maxOracleAge
TEST_MAKER_DISCOUNT_BPS = 50   # the test market maker buys 0.5% under Lombard's price
QUOTE_TTL = 120                # seconds
QUOTE_TYPE = (b"Quote(address maker,address collateralToken,address loanToken,uint256 amountIn,uint256 amountOut,"
              b"uint256 expiry,uint256 nonce)")


def keeper_key() -> int | None:
    raw = os.environ.get("CRI_MARKETS_KEEPER_KEY")
    return evm.parse_private_key(raw) if raw and raw != "UNSET" else None


def price_key(d: dict[str, Any], keeper: int) -> int | None:
    """The key that sets prices. The market refuses a sale by the key that set the price, so on every
    deployment that names a ``price_updater`` it is its own secret (CRI_MARKETS_PRICE_KEY); None if missing."""
    if not d.get("price_updater"):
        return keeper                                    # deployed before the split (24 Dec 2026)
    raw = os.environ.get("CRI_MARKETS_PRICE_KEY")
    return evm.parse_private_key(raw) if raw and raw != "UNSET" else None


def oracle_price(rpc_url: str, oracle: str) -> tuple[int, int]:
    raw = rpc.call(rpc_url, oracle, rpc.selector("latest()"))
    return int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:64], "big")


def wanted_price(dollars: float, decimals: int = 18, loan_decimals: int = 6) -> int:
    from fractions import Fraction
    return round(Fraction(str(dollars)) * 10**loan_decimals * 10**36 / 10**decimals)      # exact, not float


def price_of(info: dict[str, Any], prices: dict[str, float], fetch: Any = None) -> float | None:
    """US stocks by symbol; other markets as ``MARKET:SYMBOL`` (the watcher's crypto quotes). A coin the
    watcher is not streaming (wrapped bitcoin before anyone's portfolio holds BTC) is read from
    Coinbase's ticker, mid of bid and ask; None if that fails (the price is not pushed)."""
    market, sym = info.get("market", "US"), info.get("symbol", "")
    if market == "US":
        return prices.get(sym)
    if prices.get(f"{market}:{sym}"):
        return prices[f"{market}:{sym}"]
    if market != "CRYPTO":
        return None
    try:
        if fetch is None:
            from app.historical_data.crypto_venues import coinbase_quote as fetch
        q = fetch(sym)
        return (float(q["bid"]) + float(q["ask"])) / 2 or None
    except Exception:  # noqa: BLE001 - a missing quote only delays a price push
        return None


def push_prices(network: str, prices: dict[str, float], key: int, now: float | None = None,
                fetch: Any = None) -> list[dict[str, Any]]:
    """``prices``: symbol -> dollars, from the watcher's live quotes (``CRYPTO:BTC`` for coins)."""
    d = DEPLOYMENTS[network]
    now = now or time.time()
    out = []
    for token, oracle in (d.get("oracles") or {}).items():
        info = d["assets"].get(token) or {}
        px = price_of(info, prices, fetch)
        if not px:
            continue
        want = wanted_price(px, info.get("decimals", 18))
        have, at = oracle_price(d["rpc"], oracle)
        moved = abs(want - have) / have if have else 1.0
        if moved < d.get("push_move", PUSH_MOVE) and now - at < d.get("push_age", PUSH_AGE):
            continue
        lo, hi = _bounds(d["rpc"], oracle, b"")            # a big move is taken in steps; the next tick continues
        want = max(lo, min(want, hi))
        tx = rpc.send(d["rpc"], d["chain_id"], key, oracle, rpc.selector("set(uint256)") + evm.encode((want, "uint256")))
        out.append({"network": network, "symbol": info["symbol"], "price": px, "moved": round(moved, 5), "tx": tx})
    return out


# ---------------------------------------------------------------------------- every tokenized stock's Morpho market

STOCK_MAX_STEP = 0.24        # StockMarkets refuses a keeper push over 25% from the last price


def stock_feed_pushes(d: dict[str, Any], prices: dict[str, float], now: float, read: Any = None) -> list[tuple[str, int, str]]:
    """(feed, price, symbol) for each Lombard-set stock feed that moved or aged enough, a big move taken
    in steps the contract accepts (the next tick continues). Feeds on Chainlink are not Lombard's to set."""
    read = read or oracle_price
    out = []
    for m in d.get("stock_markets_opened") or []:
        if m.get("independent"):
            continue
        px = prices.get(m["symbol"])
        if not px:
            continue
        want = wanted_price(px, int(m.get("decimals", 18)), 6)
        have, at = read(d["rpc"], m["feed"])
        moved = abs(want - have) / have if have else 1.0
        if moved < d.get("push_move", PUSH_MOVE) and now - at < d.get("push_age", PUSH_AGE):
            continue
        if have and moved > STOCK_MAX_STEP:
            want = int(have * (1 + STOCK_MAX_STEP)) if want > have else int(have * (1 - STOCK_MAX_STEP))
        out.append((m["feed"], want, m["symbol"]))
    return out


def feed_bounds(d: dict[str, Any], feed: str) -> tuple[int, int]:
    """The least and most StockMarkets lets the keeper set this feed to now."""
    return _bounds(d["rpc"], d["stock_markets"], evm.encode((feed, "address")))


def _bounds(url: str, contract: str, arg: bytes) -> tuple[int, int]:
    try:
        out = rpc.call(url, contract, rpc.selector("bounds(address)" if arg else "bounds()") + arg)
    except RuntimeError:                       # deployed before the limits (24 Dec 2026)
        return 0, 2**256 - 1
    if len(out) < 64:
        return 0, 2**256 - 1
    return int.from_bytes(out[:32], "big"), int.from_bytes(out[32:64], "big")


def push_stock_feeds(network: str, prices: dict[str, float], key: int, now: float | None = None) -> list[dict[str, Any]]:
    """One StockMarkets.push for every stock feed on the network that needs it."""
    d = DEPLOYMENTS[network]
    todo = stock_feed_pushes(d, prices, now or time.time())
    if not todo or not d.get("stock_markets"):
        return []
    # the contract bounds the keeper's total move per window: stay inside, the next window continues
    todo = [(f, max(lo, min(p, hi)), sym) for f, p, sym in todo for lo, hi in [feed_bounds(d, f)]]
    n = len(todo)
    data = (rpc.selector("push(address[],uint256[])") + evm.encode((64, "uint256"), (64 + 32 + 32 * n, "uint256"), (n, "uint256"))
            + b"".join(evm.encode((f, "address")) for f, _, _ in todo)
            + evm.encode((n, "uint256")) + b"".join(evm.encode((p, "uint256")) for _, p, _ in todo))
    tx = rpc.send(d["rpc"], d["chain_id"], key, d["stock_markets"], data)
    return [{"network": network, "symbol": sym, "feed": f, "tx": tx} for f, _, sym in todo]


# ---------------------------------------------------------------------------- selling

def _abi_bytes(b: bytes) -> bytes:
    return evm.encode((len(b), "uint256")) + b + b"\0" * (-len(b) % 32)


def liquidate_calldata(loan_id: int, asset: str, amount: int, adapter: str, data: bytes) -> bytes:
    head = evm.encode((loan_id, "uint256"), (asset, "address"), (amount, "uint256"), (adapter, "address"), (5 * 32, "uint256"))
    return rpc.selector("liquidate(uint256,address,uint256,address,bytes)") + head + _abi_bytes(data)


def quote_digest(chain_id: int, adapter: str, q: dict[str, Any]) -> bytes:
    struct = evm.keccak256(evm.keccak256(QUOTE_TYPE) + evm.encode(
        (q["maker"], "address"), (q["collateral"], "address"), (q["loan_token"], "address"), (q["amount_in"], "uint256"),
        (q["amount_out"], "uint256"), (q["expiry"], "uint256"), (q["nonce"], "uint256")))
    return evm.typed_digest(evm.domain_separator("LombardQuote", "1", chain_id, adapter), struct)


def quote_data(q: dict[str, Any], sig: bytes) -> bytes:
    """abi.encode(Quote, bytes): the quote is all static words, then the signature's offset (8 words)."""
    head = evm.encode((q["maker"], "address"), (q["collateral"], "address"), (q["loan_token"], "address"),
                      (q["amount_in"], "uint256"), (q["amount_out"], "uint256"), (q["expiry"], "uint256"),
                      (q["nonce"], "uint256"), (8 * 32, "uint256"))
    return head + _abi_bytes(sig)


def sale_size(debt: int, value: int, target_bps: int, matured: bool) -> int:
    """Loan-token value to raise: back to the target LTV, or all of the debt after maturity
    (the contract's own ceiling, _toTarget)."""
    if matured:
        return debt
    keep = value * target_bps // 10_000
    return 0 if debt <= keep else (debt - keep) * 10_000 // (10_000 - target_bps)


def _test_maker_quote(d: dict[str, Any], adapter: str, key: int, asset: str, loan_token: str, amount: int,
                      value: int, now: float) -> dict[str, Any]:
    q = {"maker": evm.address_of(key), "collateral": asset, "loan_token": loan_token, "amount_in": amount,
         "amount_out": value * (10_000 - TEST_MAKER_DISCOUNT_BPS) // 10_000, "expiry": int(now) + QUOTE_TTL,
         "nonce": int(now * 1000)}
    sig = evm.sign_digest(key, quote_digest(d["chain_id"], adapter, q))
    return {"route": "market maker (test)", "adapter": adapter, "out": q["amount_out"],
            "data": quote_data(q, sig.r.to_bytes(32, "big") + sig.s.to_bytes(32, "big") + bytes([sig.v]))}


def _ensure_maker_allowance(d: dict[str, Any], key: int, loan_token: str, adapter: str, need: int) -> None:
    me = evm.address_of(key)
    raw = rpc.call(d["rpc"], loan_token, rpc.selector("allowance(address,address)") + evm.encode((me, "address"), (adapter, "address")))
    if int.from_bytes(raw[:32], "big") < need:
        rpc.send(d["rpc"], d["chain_id"], key, loan_token,
                 rpc.selector("approve(address,uint256)") + evm.encode((adapter, "address"), (2**256 - 1, "uint256")))


def maker_quotes(d: dict[str, Any], adapter: str, asset: str, loan_token: str, amount: int, now: float,
                 post: Any = None) -> list[dict[str, Any]]:
    """Firm quotes from the market makers this network lists (docs/product/LOMBARD_MARKETS_RFQ.md).
    A quote is used only if it is exactly for this sale, unexpired and signed; the transaction is
    simulated before it is sent, and the quote adapter checks the maker and the signature again."""
    import json as _json
    import urllib.request as _u
    post = post or (lambda url, body: _json.loads(_u.urlopen(_u.Request(url, data=_json.dumps(body).encode(),  # nosec B310 - configured https makers
                                                                       headers={"content-type": "application/json"}), timeout=5).read()))
    out = []
    for mk in (d.get("sale") or {}).get("quote", {}).get("makers") or []:
        if not str(mk.get("url", "")).startswith("https://"):
            continue
        req = {"chain_id": d["chain_id"], "adapter": adapter, "collateral": asset, "loan_token": loan_token,
               "amount_in": str(amount), "valid_for_seconds": QUOTE_TTL}
        try:
            r = post(mk["url"], req)
            q = r["quote"]
            if (q["collateral"].lower() != asset.lower() or q["loan_token"].lower() != loan_token.lower() or int(q["amount_in"]) != amount
                    or int(q["expiry"]) < now + 10 or q["maker"].lower() != str(mk["address"]).lower()):
                continue
            quote = {"maker": q["maker"], "collateral": asset, "loan_token": loan_token, "amount_in": amount,
                     "amount_out": int(q["amount_out"]), "expiry": int(q["expiry"]), "nonce": int(q["nonce"])}
            sig = bytes.fromhex(str(r["signature"]).removeprefix("0x"))
            out.append({"route": f"market maker ({mk.get('name', q['maker'])})", "adapter": adapter, "out": quote["amount_out"],
                        "data": quote_data(quote, sig)})
        except Exception as exc:  # noqa: BLE001 - a maker that fails or answers badly is skipped
            print(_json.dumps({"keeper": "maker_skipped", "maker": mk.get("name"), "error": str(exc)[:200]}), flush=True)
    return out


def routes(d: dict[str, Any], key: int, asset: str, loan_token: str, amount: int, value: int,
           now: float) -> list[dict[str, Any]]:
    """Every route's price for selling ``amount`` of ``asset`` now, best first."""
    out: list[dict[str, Any]] = []
    sale = d.get("sale") or {}
    pool = sale.get("pool")
    if pool and (path := (pool.get("paths") or {}).get(asset)):
        try:
            raw = rpc.call(d["rpc"], pool["quoter"], rpc.selector("quoteExactInput(bytes,uint256)")
                           + evm.encode((2 * 32, "uint256"), (amount, "uint256")) + _abi_bytes(bytes.fromhex(path[2:])))
            out.append({"route": "on-chain pool", "adapter": pool["adapter"], "out": int.from_bytes(raw[:32], "big"),
                        "data": bytes.fromhex(path[2:])})
        except (RuntimeError, OSError) as exc:
            out.append({"route": "on-chain pool", "error": str(exc)[:160], "out": 0})
    quote = sale.get("quote")
    if quote and quote.get("makers"):
        out += maker_quotes(d, quote["adapter"], asset, loan_token, amount, now)
    if quote and quote.get("test_maker") and d.get("test_network"):
        out.append(_test_maker_quote(d, quote["adapter"], key, asset, loan_token, amount, value, now))
    return sorted(out, key=lambda r: -r["out"])


def liquidate(d: dict[str, Any], key: int, loan_id: int, st: dict[str, Any], target_bps: int, matured: bool,
              now: float) -> dict[str, Any]:
    loan_token = next(iter(d["loan_tokens"]))
    assets, amounts = rpc.collateral(d["rpc"], d["market"], loan_id)
    held = []
    for a, q in zip(assets, amounts, strict=True):
        oracle = lookup_oracle(d, a)
        if not q or not oracle:
            continue
        price, at = oracle_price(d["rpc"], oracle)
        if now - at > MAX_PRICE_AGE:
            continue                                      # the market won't sell at an old price; it sells the others
        held.append((q * price // 10**36, a, q, price))
    if not held:
        return {"sale": "nothing to sell"}
    value = sum(h[0] for h in held)
    raise_ = sale_size(st["debt"], value, target_bps, matured)
    if raise_ <= 0:
        return {"sale": "nothing to raise"}
    _, asset, bal, price = max(held)
    amount = min(bal, raise_ * 10**36 // price) if price else bal
    sell_value = amount * price // 10**36
    floor = sell_value * (10_000 - d.get("max_slippage_bps", 500)) // 10_000
    options = routes(d, key, asset, loan_token, amount, sell_value, now)
    best = next((r for r in options if r.get("out", 0) >= floor and r.get("adapter")), None)
    row: dict[str, Any] = {"asset": asset, "amount": amount, "value": sell_value, "floor": floor,
                           "routes": [{k: r[k] for k in ("route", "out", "error") if k in r} for r in options]}
    if best is None:
        row["sale"] = "no route at or above the floor"
        return row
    if best["route"].startswith("market maker (test)"):
        _ensure_maker_allowance(d, key, loan_token, best["adapter"], best["out"])
    row["route"] = best["route"]
    row["liquidate_tx"] = rpc.send(d["rpc"], d["chain_id"], key, d["market"],
                                   liquidate_calldata(loan_id, asset, amount, best["adapter"], best["data"]))
    return row


def lookup_oracle(d: dict[str, Any], token: str) -> str | None:
    for k, v in (d.get("oracles") or {}).items():
        if k.lower() == token.lower():
            return str(v)
    return None


def _ltv(d: dict[str, Any], loan_id: int, view: str) -> int:
    return int.from_bytes(rpc.call(d["rpc"], d["market"], rpc.selector(view) + evm.encode((loan_id, "uint256")))[:32], "big")


def check_loans(network: str, key: int, max_loans: int = 100_000) -> list[dict[str, Any]]:
    d = DEPLOYMENTS[network]
    out = []
    for loan_id in range(max_loans):
        try:
            st = rpc.loan_state(d["rpc"], d["market"], loan_id)
        except (RuntimeError, OSError, IndexError):
            break                                        # past the last loan
        if not st["open"]:
            continue
        now = time.time()
        matured = bool(st.get("maturity")) and now > st["maturity"]
        try:
            # what the contract calls and sells by: one stopped price does not hold up the rest
            ltv = _ltv(d, loan_id, "callLtvBps(uint256)" if d.get("price_updater") else "ltvBps(uint256)")
        except RuntimeError as exc:                      # an old price: this loan waits, the others don't
            if not matured:
                out.append({"network": network, "loan_id": loan_id, "unpriced": str(exc)[:200]})
                continue
            ltv = 0
        lv = rpc.call(d["rpc"], d["market"], rpc.selector("levelsNow(uint256)") + evm.encode((loan_id, "uint256")))
        call_bps, liq_bps = int.from_bytes(lv[:32], "big"), int.from_bytes(lv[32:64], "big")
        target_bps = int.from_bytes(lv[64:96], "big")
        row: dict[str, Any] = {"network": network, "loan_id": loan_id, "ltv_bps": ltv, "call_bps": call_bps,
                               "liquidation_bps": liq_bps, "call_open": bool(st.get("call_deadline"))}
        if ltv > call_bps and not st.get("call_deadline"):
            try:
                row["margin_call_tx"] = rpc.send(d["rpc"], d["chain_id"], key, d["market"],
                                                 rpc.selector("marginCall(uint256)") + evm.encode((loan_id, "uint256")))
            except RuntimeError as exc:
                row["margin_call_refused"] = str(exc)[:200]
        if st.get("call_deadline") and 0 < ltv <= call_bps:
            # answered: clear it, or the old deadline would count against the borrower at the next fall
            try:
                row["call_cleared_tx"] = rpc.send(d["rpc"], d["chain_id"], key, d["market"],
                                                  rpc.selector("refresh(uint256)") + evm.encode((loan_id, "uint256")))
            except RuntimeError as exc:
                row["call_clear_refused"] = str(exc)[:200]
        called_out = bool(st.get("call_deadline")) and now >= st["call_deadline"] and ltv > call_bps
        if ltv > liq_bps or called_out or matured:
            row["past_liquidation_level"] = ltv > liq_bps
            try:
                row["sale"] = liquidate(d, key, loan_id, st, target_bps, matured, now)
            except RuntimeError as exc:
                row["sale"] = {"refused": str(exc)[:200]}
        out.append(row)
    return out


# ---------------------------------------------------------------------------- allocation

def allocate(d: dict[str, Any], key: int) -> list[dict[str, Any]]:
    """Keep each liquidity vault's Lombard offer funded: below ``low``, top it up to ``high`` from
    the vault's idle money. The vault only lets the allocator move money to venues the
    institution allowed; nothing here can send money anywhere else."""
    out = []
    loan_token = next(iter(d["loan_tokens"]))
    for lv in d.get("liquidity_vaults") or []:
        o = rpc.call(d["rpc"], d["market"], rpc.selector("offer(uint64)") + evm.encode((lv["offer_id"], "uint64")))
        available, is_open = int.from_bytes(o[288:320], "big"), bool(int.from_bytes(o[128:160], "big"))
        if not is_open or available >= lv["low"]:
            continue
        idle = rpc.balance_of(d["rpc"], loan_token, lv["vault"])
        amount = min(lv["high"] - available, idle)
        if amount <= 0:
            out.append({"vault": lv["vault"], "offer_id": lv["offer_id"], "available": available, "idle": 0})
            continue
        tx = rpc.send(d["rpc"], d["chain_id"], key, lv["vault"],
                      rpc.selector("fundLombardOffer(address,address,uint64,uint256)")
                      + evm.encode((d["market"], "address"), (loan_token, "address"), (lv["offer_id"], "uint64"),
                                   (amount, "uint256")))
        out.append({"vault": lv["vault"], "offer_id": lv["offer_id"], "available": available, "funded": amount, "tx": tx})
    return out


def _market_params_word(mp: dict[str, Any]) -> bytes:
    return evm.encode((mp["loan_token"], "address"), (mp["collateral_token"], "address"), (mp["oracle"], "address"),
                      (mp["irm"], "address"), (int(mp["lltv"]), "uint256"))


def allocate_defi(d: dict[str, Any], key: int, read: Any = None) -> list[dict[str, Any]]:
    """Within each institution's rules: idle money above what its Lombard offer keeps in reserve
    goes to the Morpho Blue market the institution allowed (up to its DeFi cap); when the Lombard
    offer runs low and the vault has too little idle, money comes back from Morpho first. The
    vault itself refuses anything outside the institution's venues, collateral, LTV and cap."""
    read = read or (lambda to, sig, *a: rpc.call(d["rpc"], to, rpc.selector(sig) + evm.encode(*a)))
    loan_token = next(iter(d["loan_tokens"]))
    out = []
    for lv in d.get("liquidity_vaults") or []:
        dm = lv.get("defi")
        if not dm:
            continue
        vault, morpho, mp = lv["vault"], dm["morpho"], dm["params"]
        idle = rpc.balance_of(d["rpc"], loan_token, vault)
        cap = int.from_bytes(read(vault, "defiCap(address)", (loan_token, "address"))[:32], "big")
        placed = int.from_bytes(read(vault, "inDefi(address)", (loan_token, "address"))[:32], "big")
        o = read(d["market"], "offer(uint64)", (lv["offer_id"], "uint64"))
        available = int.from_bytes(o[288:320], "big")
        reserve = int(dm.get("reserve", lv["high"]))
        if available < lv["low"] and idle < lv["high"] - available and placed:
            need = min(placed, lv["high"] - available - idle)
            data = (rpc.selector("withdrawMorpho(address,(address,address,address,address,uint256),uint256,uint256)")
                    + evm.encode((morpho, "address")) + _market_params_word(mp) + evm.encode((need, "uint256"), (0, "uint256")))
            out.append({"vault": vault, "from_morpho": need, "tx": rpc.send(d["rpc"], d["chain_id"], key, vault, data)})
            continue
        room = min(idle - reserve, cap - placed) if idle > reserve and cap > placed else 0
        if room >= int(dm.get("min_move", 1_000 * 10**6)):
            data = (rpc.selector("supplyMorpho(address,(address,address,address,address,uint256),uint256)")
                    + evm.encode((morpho, "address")) + _market_params_word(mp) + evm.encode((room, "uint256")))
            out.append({"vault": vault, "to_morpho": room, "tx": rpc.send(d["rpc"], d["chain_id"], key, vault, data)})
    return out


def tick(prices: dict[str, float]) -> dict[str, Any]:
    key = keeper_key()
    if key is None:
        return {"keeper": "no key"}
    pushed, loans, errors, allocated = [], [], [], []
    done_oracles: set[tuple[int, str]] = set()           # the same address on two networks is two oracles
    for network, d in DEPLOYMENTS.items():
        if not d.get("test_network") or d.get("chain") == "solana":
            continue                                     # Solana prices and sales come later
        pk = price_key(d, key)
        try:                                             # a failed push must not stop this network's margin calls
            oracles = {(int(d["chain_id"]), o.lower()) for o in (d.get("oracles") or {}).values()}
            if pk is None:
                errors.append(f"{network}: no price key, so no prices were pushed")
            else:
                if not oracles <= done_oracles:
                    pushed += push_prices(network, prices, pk)
                    done_oracles |= oracles
                pushed += push_stock_feeds(network, prices, pk)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{network}: prices not pushed: {type(exc).__name__}: {str(exc)[:200]}")
        try:
            loans += check_loans(network, key)
            allocated += allocate(d, key)
            allocated += allocate_defi(d, key)
        except Exception as exc:  # noqa: BLE001 - one network's failure must not stop the rest
            errors.append(f"{network}: {type(exc).__name__}: {str(exc)[:200]}")
    return {"pushed": pushed, "loans": loans, "allocated": allocated, "errors": errors}


def symbols() -> set[str]:
    """US symbols of every listed on-chain asset (the watcher subscribes to them)."""
    return ({a["symbol"] for d in DEPLOYMENTS.values() for a in d["assets"].values() if a.get("market") == "US"}
            | {m["symbol"] for d in DEPLOYMENTS.values() for m in d.get("stock_markets_opened") or []})
