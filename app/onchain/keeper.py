"""Lombard Markets keeper (11 Dec 2026): keeps loans held in the market contracts under live watch.

Run by the live watcher every minute:
  - pushes Lombard's live prices to each listed asset's PushOracle, each with its quote's own time, when the
    price has moved by more than PUSH_MOVE or the last push is older than PUSH_AGE (the contracts refuse
    old prices, so a source that stopped shows). The price is the token's, not the share's behind it, in the
    loan token's currency and both tokens' decimals as the chain has them; one that jumped is not pushed;
  - reads every open loan and sends a margin call when its LTV is past the call level and no call
    is open (the contract itself checks, and estimateGas stops a call it would refuse).
  - sells collateral of a loan past its liquidation level (or called out and not cured, or past
    maturity): enough of the largest holding to bring it back to its target LTV (all of the debt
    after maturity), through whichever route pays most right now: on-chain pools (the pool
    adapter, priced with the pool's quoter) or a market maker's signed quote (the quote
    adapter), the next route or holding if one fails. The market contract still refuses a sale below its
    own price floor.
It calls and sells only if the loan is past its level by prices it reads itself too (``judge``): the key that
sets prices is a different one, and whoever stole it would otherwise have the honest keeper sell for them.
The keeper key comes from Secret Manager (CRI_MARKETS_KEEPER_KEY); test networks only. On test
networks the keeper also stands in as the market maker (test dollars, no value).
"""
from __future__ import annotations

import os
import secrets
import time
from typing import Any

from app.onchain import evm, rpc
from app.onchain import quotes as Q
from app.onchain.deployments import DEPLOYMENTS
from app.onchain.quotes import Quote

PUSH_MOVE = 0.005           # 0.5%
PUSH_AGE = 6 * 3600         # seconds
MAX_PRICE_AGE = 4 * 86400    # the assets' maxOracleAge, on markets that can't say
MAX_GAP = 0.02               # between the price on chain and the live one, on top of what a push leaves (push_move)
MAX_JUMP = 0.5               # a price this far from the last is a split or a mistake: the owner sets it
LARGE_MOVE = 0.05            # a move this large needs a second source to agree
FEEDS_PER_PUSH = 20
TEST_MAKER_DISCOUNT_BPS = 50   # the test market maker buys 0.5% under Lombard's price
QUOTE_TTL = 120                # seconds
STALE_FOR = 5 * 86400          # a long weekend
STALE_GAIN, OLD_GAIN, UNKNOWN = 110, 150, 10       # percent, percent, times: the benefit of the doubt (judge)
LOOK_WHILE_FINE = 600          # seconds between comparisons of a loan that looks fine on chain with the live prices
CALL_LIFE = 5 * 86400          # LombardMarketV2.CALL_LIFE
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


_decimals: dict[tuple[str, str], int] = {}


def decimals(d: dict[str, Any], token: str) -> int:
    """As the token itself has them, never as someone wrote them down."""
    k = (d["rpc"], token.lower())
    if k not in _decimals:
        raw = rpc.call(d["rpc"], token, rpc.selector("decimals()"))
        if len(raw) < 32:
            raise RuntimeError(f"decimals of {token}: the network answered {len(raw)} bytes")
        _decimals[k] = int.from_bytes(raw[:32], "big")
    return _decimals[k]


def price_of(info: dict[str, Any], prices: dict[str, Quote], fetch: Any = None, now: float | None = None) -> Quote | None:
    """US stocks by symbol; other markets as ``MARKET:SYMBOL`` (the watcher's crypto quotes). A coin the
    watcher is not streaming (wrapped bitcoin before anyone's portfolio holds BTC) is read from
    Coinbase's ticker, mid of bid and ask; None if that fails (the price is not pushed)."""
    market, sym = info.get("market", "US"), info.get("symbol", "")
    now = now or time.time()
    q = prices.get(sym if market == "US" else f"{market}:{sym}")
    if q is not None and now - q.at <= Q.MAX_ACT_AGE:
        return Q.newest(market, sym, now, q)
    if market != "CRYPTO":
        return Q.newest(market, sym, now, q, Q.last_trade(sym, now))
    try:
        seen = (fetch or Q.live_coin)(sym, now)
    except Exception:  # noqa: BLE001 - the last one known, with its own time
        seen = None
    return Q.newest(market, sym, now, q, seen)


def token_dollars(d: dict[str, Any], token: str, info: dict[str, Any], px: float) -> float:
    """What one token is worth. An issuer's stock token is worth its share times a multiplier that changes with
    splits and dividends; a token whose balances change instead can't be priced or lent against unwrapped."""
    kind = info.get("multiplier") or ("none" if d.get("test_network") or info.get("market", "US") != "US" else None)
    if kind == "none":
        return px
    if kind == "uiMultiplier":
        return px * int.from_bytes(rpc.call(d["rpc"], token, rpc.selector("uiMultiplier()"))[:32], "big") / 1e18
    raise ValueError(f"{info.get('symbol')}: say how the token follows its share (multiplier: none or uiMultiplier; wrap a rebasing one)")


_wanted_now: set[tuple[Any, str]] = set()          # (chain, token) that held a loan back on the last pass: pushed at PUSH_MOVE


def _push_move(d: dict[str, Any], token: str) -> float:
    """A test network with dear gas may wait for a larger move, but not while a loan is waiting for the price; no
    network where money is real may."""
    if not d.get("test_network") or role() == "prices" or (d.get("chain_id"), token.lower()) in _wanted_now:
        return PUSH_MOVE
    return float(d.get("push_move", PUSH_MOVE))


def block_time(d: dict[str, Any]) -> int:
    """The contracts refuse a quote from the future, and a node tries a transaction out at its last block's time."""
    return int(str(rpc.request(d["rpc"], "eth_getBlockByNumber", ["latest", False])["timestamp"]), 16)


def _to_push(d: dict[str, Any], token: str, info: dict[str, Any], q: Quote, have: int, at: int, now: float,
             loan_token: str) -> tuple[int, float] | None:
    """(price, move) if the chain needs it, None if not. Raises when the price must not be pushed."""
    cur = (d["loan_tokens"].get(loan_token) or {}).get("currency", "USD") if d.get("loan_tokens") else "USD"
    if cur != "USD":
        raise ValueError(f"prices are in dollars and the loan token is in {cur}")
    want = wanted_price(token_dollars(d, token, info, q.price), decimals(d, token), decimals(d, loan_token))
    moved = abs(want - have) / have if have else 1.0
    if moved < _push_move(d, token) and (now - at < d.get("push_age", PUSH_AGE) or int(q.at) <= at):
        return None                                      # the chain keeps whole seconds: the same quote is not a newer one
    if int(q.at) < at:                                   # the chain has a later quote than ours
        if moved > MAX_GAP + _push_move(d, token):
            raise ValueError(f"{info.get('symbol')}: the chain has a price from after our last quote, {moved:.1%} away from it")
        return None
    if have and moved > MAX_JUMP:
        raise ValueError(f"{info.get('symbol')} is {moved:.0%} from the price on chain: a split or a mistake, so the owner sets it")
    market, sym = info.get("market", "US"), info.get("symbol", "")
    if (moved > LARGE_MOVE or not d.get("test_network")) and not Q.agree(q.price, Q.second_source(market, sym, now)):
        if not d.get("test_network"):
            raise ValueError(f"{sym}: no second source agrees with {q.price}")
        if now - q.at > Q.MAX_ACT_AGE:
            raise ValueError(f"{sym}: a {moved:.0%} move on an old quote")
    return want, moved


def push_prices(network: str, prices: dict[str, Quote], key: int, now: float | None = None,
                fetch: Any = None) -> list[dict[str, Any]]:
    """``prices``: symbol -> the watcher's live quote (``CRYPTO:BTC`` for coins). One asset's failure is reported
    in its own row (``error``) and stops no other."""
    d = DEPLOYMENTS[network]
    now = now or time.time()
    chain_now: int | None = None
    out: list[dict[str, Any]] = []
    for token, oracle in (d.get("oracles") or {}).items():
        info = d["assets"].get(token) or {}
        if info.get("independent"):                       # Chainlink's, not Lombard's to set
            continue
        try:
            q = price_of(info, prices, fetch, now)
            if q is None:
                continue
            have, at = oracle_price(d["rpc"], oracle)
            todo = _to_push(d, token, info, q, have, at, now, next(iter(d["loan_tokens"])))
            if todo is None:
                continue
            want, moved = todo
            lo, hi = _bounds(d["rpc"], oracle, b"")            # a big move is taken in steps; the next tick continues
            want = max(lo, min(want, hi))
            if d.get("price_times"):
                chain_now = chain_now or block_time(d)
                data = rpc.selector("setAt(uint256,uint256)") + evm.encode((want, "uint256"), (max(at, min(int(q.at), chain_now)), "uint256"))
            elif now - q.at > Q.MAX_ACT_AGE:
                continue                                  # deployed before prices carried a time: only live ones
            else:
                data = rpc.selector("set(uint256)") + evm.encode((want, "uint256"))
            tx = rpc.send(d["rpc"], d["chain_id"], key, oracle, data)
            out.append({"network": network, "symbol": info["symbol"], "price": q.price, "moved": round(moved, 5), "tx": tx})
        except Exception as exc:  # noqa: BLE001
            out.append({"network": network, "symbol": info.get("symbol"), "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    return out


# ---------------------------------------------------------------------------- every tokenized stock's Morpho market

def stock_feed_pushes(d: dict[str, Any], prices: dict[str, Quote], now: float, read: Any = None
                      ) -> tuple[list[tuple[str, int, str, int]], list[str]]:
    """(feed, price, symbol, quote's time) for each Lombard-set stock feed that moved or aged enough, and what went
    wrong with the others. Feeds on Chainlink are not Lombard's to set."""
    read = read or oracle_price
    out: list[tuple[str, int, str, int]] = []
    errors: list[str] = []
    for m in d.get("stock_markets_opened") or []:
        if m.get("independent"):
            continue
        q = prices.get(m["symbol"])
        if q is None or (not d.get("price_times") and now - q.at > Q.MAX_ACT_AGE):
            continue
        try:
            have, at = read(d["rpc"], m["feed"])
            todo = _to_push(d, m["collateral_token"], m, q, have, at, now, m["loan_address"])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{m['symbol']}: {type(exc).__name__}: {str(exc)[:200]}")
            continue
        if todo is not None:
            out.append((m["feed"], todo[0], m["symbol"], int(q.at)))
    return out, errors


def feed_bounds(d: dict[str, Any], feed: str) -> tuple[int, int]:
    """The least and most StockMarkets lets the keeper set this feed to now."""
    return _bounds(d["rpc"], d["stock_markets"], evm.encode((feed, "address")))


def _bounds(url: str, contract: str, arg: bytes) -> tuple[int, int]:
    try:
        out = rpc.call(url, contract, rpc.selector("bounds(address)" if arg else "bounds()") + arg)
    except rpc.Reverted:                       # deployed before the limits (24 Dec 2026)
        return 0, 2**256 - 1
    if len(out) < 64:
        return 0, 2**256 - 1
    return int.from_bytes(out[:32], "big"), int.from_bytes(out[32:64], "big")


def _array(typ: str, values: list[Any]) -> bytes:
    return evm.encode((len(values), "uint256")) + b"".join(evm.encode((v, typ)) for v in values)


def stock_push_calldata(todo: list[tuple[str, int, str, int]], times: bool) -> bytes:
    cols = [_array("address", [t[0] for t in todo]), _array("uint256", [t[1] for t in todo])]
    if times:
        cols.append(_array("uint256", [t[3] for t in todo]))
    heads, at = b"", 32 * len(cols)
    for c in cols:
        heads += evm.encode((at, "uint256"))
        at += len(c)
    return rpc.selector("push(address[],uint256[],uint256[])" if times else "push(address[],uint256[])") + heads + b"".join(cols)


def push_stock_feeds(network: str, prices: dict[str, Quote], key: int, now: float | None = None) -> list[dict[str, Any]]:
    """The stock feeds on the network that need it, FEEDS_PER_PUSH to a transaction."""
    d = DEPLOYMENTS[network]
    if not d.get("stock_markets"):
        return []
    todo, errors = stock_feed_pushes(d, prices, now or time.time())
    if todo and d.get("price_times"):
        latest = block_time(d)
        todo = [(f, p, sym, min(at, latest)) for f, p, sym, at in todo]
    out: list[dict[str, Any]] = [{"network": network, "error": e} for e in errors]
    for i in range(0, len(todo), FEEDS_PER_PUSH):
        try:
            # the contract bounds the keeper's total move per window: stay inside, the next window continues
            part = [(f, max(lo, min(p, hi)), sym, at) for f, p, sym, at in todo[i:i + FEEDS_PER_PUSH] for lo, hi in [feed_bounds(d, f)]]
            tx = rpc.send(d["rpc"], d["chain_id"], key, d["stock_markets"], stock_push_calldata(part, bool(d.get("price_times"))))
            out += [{"network": network, "symbol": sym, "feed": f, "tx": tx} for f, _, sym, _ in part]
        except Exception as exc:  # noqa: BLE001 - the other batches still go
            out.append({"network": network, "error": f"stock prices {i}-{i + FEEDS_PER_PUSH}: {type(exc).__name__}: {str(exc)[:200]}"})
    return out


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
         "nonce": secrets.randbits(128)}
    sig = evm.sign_digest(key, quote_digest(d["chain_id"], adapter, q))
    return {"route": "market maker (test)", "adapter": adapter, "out": q["amount_out"],
            "data": quote_data(q, sig.r.to_bytes(32, "big") + sig.s.to_bytes(32, "big") + bytes([sig.v]))}


def _ensure_maker_allowance(d: dict[str, Any], key: int, loan_token: str, adapter: str, need: int) -> None:
    me = evm.address_of(key)
    raw = rpc.call(d["rpc"], loan_token, rpc.selector("allowance(address,address)") + evm.encode((me, "address"), (adapter, "address")))
    if int.from_bytes(raw[:32], "big") < need:
        tx = rpc.send(d["rpc"], d["chain_id"], key, loan_token,
                      rpc.selector("approve(address,uint256)") + evm.encode((adapter, "address"), (2**256 - 1, "uint256")))
        for _ in range(15):                              # in a block first, or the sale is refused for want of it
            if rpc.request(d["rpc"], "eth_getTransactionReceipt", [tx]):
                break
            time.sleep(2)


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
            got = int.from_bytes(raw[:32], "big")
            # the least the router may pay: half a percent under this quote, not the market's own floor
            least = evm.encode((got * 995 // 1000, "uint256")) if pool.get("takes_minimum") else b""
            out.append({"route": "on-chain pool", "adapter": pool["adapter"], "out": got, "data": least + bytes.fromhex(path[2:])})
        except (RuntimeError, OSError) as exc:
            out.append({"route": "on-chain pool", "error": str(exc)[:160], "out": 0})
    quote = sale.get("quote")
    if quote and quote.get("makers"):
        out += maker_quotes(d, quote["adapter"], asset, loan_token, amount, now)
    if quote and quote.get("test_maker") and d.get("test_network"):
        out.append(_test_maker_quote(d, quote["adapter"], key, asset, loan_token, amount, value, now))
    return sorted(out, key=lambda r: -r["out"])


def holdings(d: dict[str, Any], loan_id: int, loan_token: str, now: float) -> tuple[int, list[dict[str, Any]]]:
    """The loan's value as the contract counts it for calls and sales (an old price at 150% of itself, or of the last
    one the market used; off the list, at its last price), and each holding."""
    assets, amounts = rpc.collateral(d["rpc"], d["market"], loan_id)
    value, held = 0, []
    for a, q in zip(assets, amounts, strict=True):
        if not q:
            continue
        cfg = _asset_config(d, a, loan_token)
        oracle = cfg["oracle"] or lookup_oracle(d, a)    # the one the market itself uses, whatever our records say
        if not oracle:
            continue
        try:
            price, at = oracle_price(d["rpc"], oracle)
        except rpc.Reverted:                             # as the contract takes it: no price
            price, at = 0, 0
        fresh = price != 0 and at + cfg["max_age"] >= now
        counted = price
        if not fresh and cfg["listed"]:
            counted = (price or cfg["last_price"]) * 15_000 // 10_000
        value += q * counted // 10**36
        held.append({"asset": a, "held": q, "price": price, "at": at, "fresh": fresh, "worth": q * price // 10**36,
                     "counted": q * counted // 10**36, "last": q * cfg["last_price"] // 10**36,
                     "slippage_bps": cfg["slippage_bps"], "listed": cfg["listed"]})
    return value, held


def _asset_config(d: dict[str, Any], asset: str, loan_token: str) -> dict[str, Any]:
    """LombardMarketV2.assetConfig: (oracle, maxOracleAge, maxSlippageBps, listed, maxLtvBps, lastPrice)."""
    slip = int(d.get("max_slippage_bps", 500))
    try:
        raw = rpc.call(d["rpc"], d["market"], rpc.selector("assetConfig(address,address)")
                       + evm.encode((asset, "address"), (loan_token, "address")))
    except rpc.Reverted:
        raw = b""
    w = [int.from_bytes(raw[i:i + 32], "big") for i in range(0, len(raw) - 31, 32)]
    if len(w) < 4:                                       # the first market (11 Dec 2026)
        return {"oracle": None, "max_age": MAX_PRICE_AGE, "slippage_bps": slip, "listed": True, "last_price": 0}
    return {"oracle": evm.checksum("0x" + raw[12:32].hex()), "max_age": w[1], "slippage_bps": w[2], "listed": bool(w[3]), "last_price": w[5] if len(w) > 5 else 0}


def judge(d: dict[str, Any], held: list[dict[str, Any]], prices: dict[str, Quote], now: float, loan_token: str,
          fetch: Any = None) -> tuple[int, dict[str, str]]:
    """The most the loan's collateral can be said to be worth, by prices the keeper reads itself, and asset -> why it
    may not be sold now. The keeper acts only if the loan is past its level even at that worth, so a price moved on
    chain (or moved and then stopped) makes it do nothing, and a doubtful asset holds a loan back only by its value.
      - an independent feed's price (Chainlink) counts as the contract counts it;
      - a live quote counts as it is;
      - a last trade from before (a closed stock market) at STALE_GAIN over it, or OLD_GAIN after a long weekend;
      - one this service has not seen quoted since it started at Lombard's last stored close, and OLD_GAIN over it;
      - one taken off the list as the contract counts it, unless there is a live quote;
      - an asset with none of these at UNKNOWN times what the chain says, whose price may be the thief's. Dust stays dust.
        Something was then listed which nobody quotes and Lombard has no history of. It is reported every pass."""
    worth, doubt = 0, {}
    for h in held:
        info: dict[str, Any] = next((i for t, i in d["assets"].items() if t.lower() == h["asset"].lower()), {})
        if info.get("independent"):
            worth += h["counted"]
            continue
        sym = info.get("symbol") or f"{h['asset']} (not in Lombard's records)"
        try:
            q, close = price_of(info, prices, fetch, now), False
            if q is None:
                q = Q.last_close(info.get("market", "US"), info.get("symbol", ""), now)
                close = q is not None
            live = 0 if q is None else wanted_price(token_dollars(d, h["asset"], info, q.price),
                                                    decimals(d, h["asset"]), decimals(d, loan_token))
        except Exception as exc:  # noqa: BLE001 - can't compare
            q, live, close = None, 0, False
            doubt[h["asset"]] = f"{sym}: {type(exc).__name__}: {str(exc)[:120]}"
        if not h["listed"] and (q is None or close or now - q.at > Q.MAX_ACT_AGE):       # the owner ended the benefit of the doubt
            worth += h["counted"]
            doubt.setdefault(h["asset"], f"{sym}: off the list, and no live price")
        elif q is None or live <= 0:
            worth += UNKNOWN * max(h["counted"], h["last"])
            doubt.setdefault(h["asset"], f"{sym}: no live price to compare with the one on chain")
        elif close or now - q.at > Q.MAX_ACT_AGE:
            gain = OLD_GAIN if close or now - q.at > STALE_FOR else STALE_GAIN
            worth += h["held"] * live // 10**36 * gain // 100
            doubt[h["asset"]] = f"{sym}: no live price to compare with the one on chain"
        else:
            worth += h["held"] * live // 10**36
            gap = abs(h["price"] - live) / live
            if h["fresh"] and gap > MAX_GAP + PUSH_MOVE:
                doubt[h["asset"]] = f"{sym}: the price on chain is {gap:.1%} from the live one"
                _wanted_now.add((d.get("chain_id"), h["asset"].lower()))
            else:
                _wanted_now.discard((d.get("chain_id"), h["asset"].lower()))
    return worth, doubt


def _held_back(debt: int, worth: int, level: int, doubt: dict[str, str]) -> list[str]:
    ltv = f"{debt / worth:.1%}" if worth else "?"
    return [*sorted(doubt.values()), f"by the prices the keeper reads itself the LTV may be {ltv}, within {level / 100:.0f}%"]


def liquidate(d: dict[str, Any], key: int, loan_id: int, st: dict[str, Any], target_bps: int, matured: bool,
              now: float, prices: dict[str, Quote] | None = None, level: int = 0) -> dict[str, Any]:
    """Sells from the largest holding, or the next if that one can't be sold now. ``level``: what the LTV must be past."""
    loan_token = next(iter(d["loan_tokens"]))
    value, held = holdings(d, loan_id, loan_token, now)
    worth, doubt = judge(d, held, prices or {}, now, loan_token)
    if not matured and st["debt"] * 10_000 <= worth * level:
        return {"sale": "held back", "why": _held_back(st["debt"], worth, level, doubt)}
    ready = sorted((h for h in held if h["fresh"] and h["price"] and h["asset"] not in doubt), key=lambda h: -h["worth"])
    if not ready:
        return {"sale": "held back", "why": sorted(doubt.values())} if doubt else {"sale": "nothing to sell"}
    raise_ = sale_size(st["debt"], max(value, worth), target_bps, matured)
    if raise_ <= 0:
        return {"sale": "nothing to raise"}
    tried: list[dict[str, Any]] = []
    for h in ready:
        row = _sell_one(d, key, loan_id, h, raise_, matured, loan_token, now)
        if "liquidate_tx" in row:
            return {**row, **({"tried": tried} if tried else {})}
        tried.append(row)
    return {"sale": tried[0].get("sale", "refused"), "tried": tried}


def _sell_one(d: dict[str, Any], key: int, loan_id: int, h: dict[str, Any], raise_: int, matured: bool, loan_token: str,
              now: float) -> dict[str, Any]:
    asset, price, slip = h["asset"], h["price"], h["slippage_bps"]
    if matured:                                          # enough to clear the debt even at the floor; the rest is the borrower's
        raise_ = raise_ * 10_000 // (10_000 - slip)
    # a little under the most the contract allows: a small repayment in between doesn't void a maker's quote
    amount = min(h["held"], max(1, raise_ * 995 // 1000 * 10**36 // price))
    sell_value = amount * price // 10**36
    floor = sell_value * (10_000 - slip) // 10_000
    options = routes(d, key, asset, loan_token, amount, sell_value, now)
    row: dict[str, Any] = {"asset": asset, "amount": amount, "value": sell_value, "floor": floor,
                           "routes": [{k: r[k] for k in ("route", "out", "error") if k in r} for r in options]}
    refused: list[str] = []
    for r in options:
        if r.get("out", 0) < floor or not r.get("adapter"):
            continue
        try:
            if r["route"].startswith("market maker (test)"):
                _ensure_maker_allowance(d, key, loan_token, r["adapter"], r["out"])
            tx = rpc.send(d["rpc"], d["chain_id"], key, d["market"], liquidate_calldata(loan_id, asset, amount, r["adapter"], r["data"]))
            return {**row, "route": r["route"], "liquidate_tx": tx, **({"refused": refused} if refused else {})}
        except RuntimeError as exc:                      # a maker without the money, a pool that moved: the next route
            refused.append(f"{r['route']}: {str(exc)[:160]}")
        except OSError as exc:                           # it may have gone out: nothing more is sold until the next pass says
            return {**row, "route": r["route"], "liquidate_tx": None, "sale": f"no answer: {str(exc)[:160]}"}
    return {**row, "sale": "every route refused" if refused else "no route at or above the floor", "refused": refused}


def lookup_oracle(d: dict[str, Any], token: str) -> str | None:
    for k, v in (d.get("oracles") or {}).items():
        if k.lower() == token.lower():
            return str(v)
    return None


def _ltv(d: dict[str, Any], loan_id: int, view: str) -> int:
    return int.from_bytes(rpc.call(d["rpc"], d["market"], rpc.selector(view) + evm.encode((loan_id, "uint256")))[:32], "big")


def _patiently(read: Any, *args: Any) -> Any:
    """Three tries; the contract's own refusal at once."""
    for attempt in range(3):
        try:
            return read(*args)
        except rpc.Reverted:
            raise
        except (RuntimeError, OSError, IndexError):
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
    raise AssertionError("unreachable")


def loan_count(d: dict[str, Any]) -> int | None:
    """None: a market that can't say (before 25 Dec 2026)."""
    try:
        raw = _patiently(rpc.call, d["rpc"], d["market"], rpc.selector("loanCount()"))
    except rpc.Reverted:
        return None
    if len(raw) < 32:
        raise RuntimeError(f"loanCount: the network answered {len(raw)} bytes")
    return int.from_bytes(raw[:32], "big")


MOST_LOANS = 5_000                # read from a market that can't say how many it has
LOOK_AGAIN = 6 * 3600             # seconds: a network can take back a block that closed a loan
_compared: dict[tuple[str, int], float] = {}
_done: dict[tuple[str, str], dict[int, float]] = {}       # loans seen closed, and when


def check_loans(network: str, key: int, prices: dict[str, Quote] | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """Every open loan. One that can't be read is reported (``error``) and hides no other."""
    d = DEPLOYMENTS[network]
    out: list[dict[str, Any]] = []
    total, closed, failed, loan_id = loan_count(d), _done.setdefault((network, d["market"]), {}), 0, -1
    clock = time.time if now is None else (lambda: now)       # a long pass must not judge a quote by the time it began
    while loan_id + 1 < (MOST_LOANS if total is None else total):
        loan_id += 1
        if clock() - closed.get(loan_id, float("-inf")) < LOOK_AGAIN:
            continue
        try:
            st = _patiently(rpc.loan_state, d["rpc"], d["market"], loan_id)
        except Exception as exc:  # noqa: BLE001
            if total is None and isinstance(exc, rpc.Reverted):
                break                                    # past the last loan
            out.append({"network": network, "loan_id": loan_id, "error": f"not read: {type(exc).__name__}: {str(exc)[:200]}"})
            failed += 1
            if total is None and failed == 3:            # no telling where the loans end
                break
            continue
        failed = 0
        if not st["open"]:
            closed[loan_id] = clock()
            continue
        try:
            out.append(_check_loan(d, network, key, loan_id, st, prices or {}, clock()))
        except Exception as exc:  # noqa: BLE001 - this loan is reported, the others go on
            out.append({"network": network, "loan_id": loan_id, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    return out


def _check_loan(d: dict[str, Any], network: str, key: int, loan_id: int, st: dict[str, Any], prices: dict[str, Quote],
                now: float) -> dict[str, Any]:
    matured = bool(st.get("maturity")) and now > st["maturity"]
    try:
        # what the contract calls and sells by: one stopped price does not hold up the rest
        ltv = _patiently(_ltv, d, loan_id, "callLtvBps(uint256)" if d.get("price_updater") else "ltvBps(uint256)")
    except rpc.Reverted as exc:                          # an old price: this loan waits, the others don't
        if not matured:
            return {"network": network, "loan_id": loan_id, "unpriced": str(exc)[:200]}
        ltv = 0
    lv = _patiently(rpc.call, d["rpc"], d["market"], rpc.selector("levelsNow(uint256)") + evm.encode((loan_id, "uint256")))
    call_bps, liq_bps = int.from_bytes(lv[:32], "big"), int.from_bytes(lv[32:64], "big")
    target_bps = int.from_bytes(lv[64:96], "big")
    deadline = st.get("call_deadline") or 0
    # an unanswered call allows a sale for five days after its deadline; then the borrower is called again
    lapsed = bool(d.get("price_times")) and bool(deadline) and now > deadline + CALL_LIFE
    row: dict[str, Any] = {"network": network, "loan_id": loan_id, "ltv_bps": ltv, "call_bps": call_bps,
                           "liquidation_bps": liq_bps, "call_open": bool(deadline)}

    def send(field: str, call: str) -> None:
        try:
            row[f"{field}_tx"] = rpc.send(d["rpc"], d["chain_id"], key, d["market"], rpc.selector(call) + evm.encode((loan_id, "uint256")))
        except (RuntimeError, OSError) as exc:
            row[f"{field}_refused"] = str(exc)[:200]

    if deadline and 0 < ltv <= call_bps:                 # answered: clear it, or it would still count at the next fall
        if _clears(d, loan_id, st, call_bps):
            send("call_cleared", "refresh(uint256)")
    elif ltv > call_bps and (not deadline or lapsed):
        loan_token = next(iter(d["loan_tokens"]))
        worth, doubt = judge(d, holdings(d, loan_id, loan_token, now)[1], prices, now, loan_token)
        if st["debt"] * 10_000 <= worth * call_bps:
            row["margin_call_held_back"] = _held_back(st["debt"], worth, call_bps, doubt)
        else:
            send("margin_call", "marginCall(uint256)")
    seen_as = liq_bps if deadline and not lapsed else call_bps                    # the level that matters next
    if ltv <= seen_as and now - _compared.get((network, loan_id), float("-inf")) >= LOOK_WHILE_FINE:
        # a price kept too high hides a bad loan: nothing can be called on it, but it is said
        _compared[(network, loan_id)] = now
        try:                                             # what was done above is reported whatever happens here
            loan_token = next(iter(d["loan_tokens"]))
            worth, _ = judge(d, holdings(d, loan_id, loan_token, now)[1], prices, now, loan_token)
            if worth and st["debt"] * 10_000 > worth * seen_as:
                row["looks_better_on_chain"] = f"{st['debt'] / worth:.1%} by the live prices, {ltv / 100:.1f}% on chain"
        except Exception as exc:  # noqa: BLE001
            row["not_compared"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    called_out = bool(deadline) and not lapsed and now >= deadline and ltv > call_bps
    if ltv > liq_bps or called_out or matured:
        row["past_liquidation_level"] = ltv > liq_bps
        row["sale"] = liquidate(d, key, loan_id, st, target_bps, matured, now, prices, call_bps if called_out else liq_bps)
    return row


def _clears(d: dict[str, Any], loan_id: int, st: dict[str, Any], call_bps: int) -> bool:
    """Would refresh() clear the call? Only on fresh prices, and within the tighter level if a new one is waiting."""
    try:
        return _ltv(d, loan_id, "ltvBps(uint256)") <= min(call_bps, st.get("pending_call") or call_bps)
    except rpc.Reverted:
        return False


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


def _network_pass(items: list[tuple[str, dict[str, Any]]], prices: dict[str, Quote], key: int | None) -> dict[str, list[Any]]:
    """Every deployment on one chain, one after another: they share the keys' transaction numbers."""
    out: dict[str, list[Any]] = {"pushed": [], "loans": [], "allocated": [], "errors": []}
    done_oracles: set[str] = set()
    for network, d in items:
        pk = price_key(d, key or 0) if key is not None or d.get("price_updater") else None
        try:                                             # a failed push must not stop this network's margin calls
            oracles = {o.lower() for o in (d.get("oracles") or {}).values()}
            if role() == "sales":
                pass                                     # the watcher's, with its own key
            elif pk is None:
                out["errors"].append(f"{network}: no price key, so no prices were pushed")
            else:
                rows = [] if oracles <= done_oracles else push_prices(network, prices, pk)
                done_oracles |= oracles
                rows += push_stock_feeds(network, prices, pk)
                out["pushed"] += [r for r in rows if "error" not in r]
                out["errors"] += [f"{network}: price of {r.get('symbol') or 'stocks'} not pushed: {r['error']}" for r in rows if "error" in r]
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"{network}: prices not pushed: {type(exc).__name__}: {str(exc)[:200]}")
        if key is None or role() == "prices":
            continue
        try:
            loans = check_loans(network, key, prices)
            out["loans"] += loans
            out["errors"] += [f"{network}: loan {r['loan_id']}: {r['error']}" for r in loans if "error" in r]
            for r in loans:
                why = r.get("margin_call_held_back") or ((r.get("sale") or {}).get("why") if isinstance(r.get("sale"), dict) else None)
                if why:
                    out["errors"].append(f"{network}: loan {r['loan_id']} held back: {'; '.join(why)}")
                for f, what in (("margin_call_refused", "margin call"), ("call_cleared_refused", "clearing its margin call")):
                    if r.get(f):
                        out["errors"].append(f"{network}: loan {r['loan_id']} {what} refused: {r[f]}")
                sale = r.get("sale")
                if isinstance(sale, dict) and not sale.get("why") and not sale.get("liquidate_tx"):
                    tried = [x for t in sale.get("tried") or [] for x in t.get("refused") or []]
                    out["errors"].append(f"{network}: loan {r['loan_id']} should be sold and wasn't: {sale.get('sale')}"
                                         + (f" ({'; '.join(tried)[:300]})" if tried else ""))
                if r.get("not_compared"):
                    out["errors"].append(f"{network}: loan {r['loan_id']} not compared with live prices: {r['not_compared']}")
                if r.get("looks_better_on_chain"):
                    out["errors"].append(f"{network}: loan {r['loan_id']} is past its call level: {r['looks_better_on_chain']}")
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"{network}: loans not checked: {type(exc).__name__}: {str(exc)[:200]}")
        try:
            out["allocated"] += allocate(d, key)
            out["allocated"] += allocate_defi(d, key)
        except Exception as exc:  # noqa: BLE001 - one network's failure must not stop the rest
            out["errors"].append(f"{network}: {type(exc).__name__}: {str(exc)[:200]}")
    return out


def role() -> str:
    """CRI_MARKETS_ROLE: ``prices`` or ``sales`` where the two keys are on separate services, else ``all``."""
    return os.environ.get("CRI_MARKETS_ROLE") or "all"


def enabled() -> bool:
    return bool(keeper_key() is not None or (role() == "prices" and price_key({"price_updater": "own"}, 0) is not None))


TICK_WAIT = 45                    # seconds a tick waits for its networks; a slower one reports in a later tick
_pool: Any = None
_running: dict[int, Any] = {}


def tick(prices: dict[str, Quote]) -> dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor, wait
    global _pool
    if not enabled():
        return {"keeper": "no key"}
    key = keeper_key()
    chains: dict[int, list[tuple[str, dict[str, Any]]]] = {}
    for network, d in DEPLOYMENTS.items():
        if d.get("test_network") and d.get("chain") != "solana":
            chains.setdefault(int(d["chain_id"]), []).append((network, d))
    total: dict[str, Any] = {"pushed": [], "loans": [], "allocated": [], "errors": []}
    _pool = _pool or ThreadPoolExecutor(max_workers=32, thread_name_prefix="keeper")
    for cid, items in chains.items():                    # one pass at a time on each: a slow network delays only itself
        if cid not in _running:
            _running[cid] = _pool.submit(_network_pass, items, prices, key)
    wait(_running.values(), timeout=TICK_WAIT)
    for cid, f in list(_running.items()):
        if not f.done():
            total["errors"].append(f"{', '.join(n for n, _ in chains.get(cid, []))}: still busy with the last pass")
            continue
        del _running[cid]
        try:
            for k, v in f.result().items():
                total[k] += v
        except Exception as exc:  # noqa: BLE001 - the other networks' results still count
            total["errors"].append(f"network {cid}: {type(exc).__name__}: {str(exc)[:200]}")
    total["errors"] += stopped_prices(time.time())
    return total


def acted(out: dict[str, Any]) -> bool:
    """A pass worth a line in the log: something was pushed, went wrong, was called or was sold, also after a loan's end."""
    return bool(out.get("pushed") or out.get("errors") or out.get("allocated")
                or any(r.get("margin_call_tx") or r.get("past_liquidation_level") or r.get("sale") for r in out.get("loans") or []))


def stopped_prices(now: float) -> list[str]:
    """Assets without a new price. Coins trade all the time; a stock market can be closed for a long weekend. Nothing is
    sold or lent on an old price, so without this a feed that stopped would only look calm."""
    seen: dict[tuple[str, str], None] = {}
    for d in DEPLOYMENTS.values():
        if d.get("test_network") and d.get("chain") != "solana" and not d.get("superseded"):
            seen.update({(a.get("market", "US"), a["symbol"]): None for a in d["assets"].values() if a.get("symbol") and not a.get("independent")})
    out = []
    for market, sym in seen:
        q = Q.newest(market, sym, now)
        if q is None:
            out.append(f"prices: {sym} has had none since this service started")
        elif now - q.at > (Q.MAX_ACT_AGE if market == "CRYPTO" else STALE_FOR):
            out.append(f"prices: {sym} has had no new one for {(now - q.at) / 3600:.1f} hours")
    return out


def symbols() -> set[str]:
    """US symbols of every listed on-chain asset (the watcher subscribes to them)."""
    return ({a["symbol"] for d in DEPLOYMENTS.values() for a in d["assets"].values() if a.get("market") == "US"}
            | {m["symbol"] for d in DEPLOYMENTS.values() for m in d.get("stock_markets_opened") or []})
