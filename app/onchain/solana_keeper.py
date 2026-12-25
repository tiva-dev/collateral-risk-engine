"""Lombard Markets keeper on Solana (12 Dec 2026): the Solana counterpart of keeper.py, run by the
live watcher every minute when CRI_MARKETS_SOLANA_KEEPER_KEY is set (test networks only).

- Pushes Lombard's live prices to each listed token's price account (0.5% move or 6 hours).
- Reads every open loan of the loan program; past the call level it opens a margin call (the
  borrower has the offer's cure window); back under it, the call is cleared.
- Past the liquidation level, after an uncured call, or after maturity, it sells enough of the
  largest holding to bring the loan back to its target (all of the debt after maturity) to a
  market maker who co-signs the transaction and pays the lender at once. On test networks the
  keeper stands in as the market maker (test dollars, no value). The program refuses any sale
  under Lombard's price less the token's slippage, or above the target.
"""
from __future__ import annotations

import base64
import json
import os
import struct
import time
from typing import Any

from app.onchain import solana as SOL
from app.onchain.deployments import DEPLOYMENTS
from app.onchain.quotes import MAX_ACT_AGE, Quote

PUSH_MOVE = 0.005
PUSH_AGE = 6 * 3600
TEST_MAKER_DISCOUNT_BPS = 50


def keeper_seed() -> bytes | None:
    raw = os.environ.get("CRI_MARKETS_SOLANA_KEEPER_KEY")
    if not raw or raw == "UNSET":
        return None
    return bytes(json.loads(raw)[:32])


def _acct(p: str, s: bool = False, w: bool = False) -> dict[str, Any]:
    return {"pubkey": p, "signer": s, "writable": w}


def wanted_price(d: dict[str, Any], mint: str, dollars: float) -> int:
    """Loan-token base units per base unit of the token, x1e18."""
    loan_dec = int(next(iter(d["loan_tokens"].values()))["decimals"])
    dec = int(d["assets"][mint].get("decimals", 6))
    # a token unit is ``multiplier`` shares (Token-2022 scaled UI amount): the program values raw
    # amounts, so the price per raw unit carries the multiplier
    m = SOL.multiplier(d["rpc"], mint)
    return round(dollars * m * 10**loan_dec * 10**18 / 10**dec)


def push_prices(d: dict[str, Any], prices: dict[str, Quote], seed: bytes, now: float) -> list[dict[str, Any]]:
    me = SOL.address_of(seed)
    prog = d["loan_program"]
    cfg = SOL.find_program_address([b"market"], prog)[0]
    out = []
    for mint, info in d["assets"].items():
        from app.onchain.keeper import MAX_JUMP, price_of
        q = price_of(info, prices, now=now)
        if q is None or now - q.at > MAX_ACT_AGE:
            continue                                     # the program stamps a price itself: only a live one may go
        px = q.price
        acct = SOL.price_account(prog, mint)
        raw = SOL.account_data(d["rpc"], acct)
        if raw is None:
            continue                                     # not listed yet (the admin lists tokens)
        have, at, _ = SOL.parse_price(raw)
        want = wanted_price(d, mint, px)
        moved = abs(want - have) / have if have else 1.0
        if have and moved > MAX_JUMP:
            out.append({"symbol": info["symbol"], "error": f"{moved:.0%} from the price on chain: a split or a mistake, so the owner sets it"})
            continue
        if moved < PUSH_MOVE and now - at < PUSH_AGE:
            continue
        ix = {"program": prog, "accounts": [_acct(me, True), _acct(cfg), _acct(acct, w=True)],
              "data": base64.b64encode(bytes([6]) + want.to_bytes(16, "little")).decode()}
        out.append({"symbol": info["symbol"], "price": px, "moved": round(moved, 5), "tx": SOL.send(d["rpc"], {me: seed}, me, [ix])})
    return out


def open_loans(d: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    res = SOL._rpc(d["rpc"], "getProgramAccounts", [d["loan_program"], {"encoding": "base64", "commitment": "confirmed",
                                                                         "filters": [{"dataSize": SOL.LOAN_LEN}]}])
    loans = [(r["pubkey"], SOL.parse_loan(base64.b64decode(r["account"]["data"][0]))) for r in res]
    return [(a, lo) for a, lo in loans if lo["open"]]


def valuation(d: dict[str, Any], loan: dict[str, Any], now: float) -> tuple[int, list[dict[str, Any]]]:
    """Value at Lombard's pushed prices (as the program sees it), and each holding."""
    held = SOL.holdings(d["rpc"], loan["vault"])
    total, each = 0, []
    for mint in loan["collateral"]:
        h = held.get(mint) or {"amount": 0, "account": SOL.associated_token_address(loan["vault"], mint, SOL.TOKEN22),
                               "token_program": SOL.TOKEN22, "decimals": 6}
        raw = SOL.account_data(d["rpc"], SOL.price_account(d["loan_program"], mint))
        price, at, slip = SOL.parse_price(raw) if raw else (0, 0, 0)
        value = h["amount"] * price // 10**18
        total += value
        each.append({"mint": mint, **h, "price_e18": price, "price_at": at, "slippage_bps": slip, "value": value})
    return total, each


def _valuation_accounts(d: dict[str, Any], each: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for h in each:
        out += [_acct(h["account"]), _acct(SOL.price_account(d["loan_program"], h["mint"]))]
    return out


def margin_call_ix(d: dict[str, Any], me: str, loan_addr: str, loan: dict[str, Any], each: list[dict[str, Any]]) -> dict[str, Any]:
    prog = d["loan_program"]
    return {"program": prog, "data": base64.b64encode(bytes([8])).decode(),
            "accounts": [_acct(me, True), _acct(SOL.find_program_address([b"market"], prog)[0]), _acct(loan_addr, w=True),
                         _acct(loan["offer"])] + _valuation_accounts(d, each)}


def sale_size(debt: int, value: int, target_bps: int, matured: bool) -> int:
    if matured:
        return debt
    keep = value * target_bps // 10_000
    return 0 if debt <= keep else (debt - keep) * 10_000 // (10_000 - target_bps)


def liquidate_ix(d: dict[str, Any], keeper: str, maker: str, loan_addr: str, loan: dict[str, Any], each: list[dict[str, Any]],
                 sold: dict[str, Any], amount_in: int, amount_out: int) -> dict[str, Any]:
    prog, vprog = d["loan_program"], d["vault_program"]
    usd = next(iter(d["loan_tokens"]))
    lt = d["loan_tokens"][usd]
    tp = lt.get("token_program", SOL.TOKEN)
    lender = SOL.b58encode((SOL.account_data(d["rpc"], loan["offer"]) or bytes(32))[:32])
    data = bytes([9]) + struct.pack("<QQBB", amount_in, amount_out, int(sold["decimals"]), int(lt["decimals"]))
    return {"program": prog, "data": base64.b64encode(data).decode(), "accounts": [
        _acct(keeper, True), _acct(maker, True), _acct(SOL.find_program_address([b"market"], prog)[0]), _acct(loan_addr, w=True),
        _acct(loan["offer"]), _acct(SOL.associated_token_address(lender, usd, tp), w=True),
        _acct(SOL.associated_token_address(maker, usd, tp), w=True), _acct(usd), _acct(tp), _acct(loan["vault"], w=True),
        _acct(vprog), _acct(SOL.find_program_address([b"config"], vprog)[0]), _acct(SOL.find_program_address([b"authority"], prog)[0]),
        _acct(sold["account"], w=True), _acct(sold["mint"]),
        _acct(SOL.associated_token_address(maker, sold["mint"], sold["token_program"]), w=True), _acct(sold["token_program"]),
        _acct(loan["borrower"], w=True)] + _valuation_accounts(d, each)}


def maker_account_ix(payer: str, owner: str, mint: str, token_program: str) -> dict[str, Any]:
    """Create the maker's account for a token if it does not exist (idempotent)."""
    return {"program": "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL", "data": base64.b64encode(bytes([1])).decode(),
            "accounts": [_acct(payer, True, True), _acct(SOL.associated_token_address(owner, mint, token_program), w=True),
                         _acct(owner), _acct(mint), _acct(SOL.SYSTEM), _acct(token_program)]}


def check_loans(d: dict[str, Any], seed: bytes, now: float) -> list[dict[str, Any]]:
    me = SOL.address_of(seed)
    out = []
    for addr, loan in open_loans(d):
        value, each = valuation(d, loan, now)
        owed = SOL.debt_now(loan, now)
        ltv = owed * 10_000 // value if value else 10**9
        lv = loan["levels"]
        row: dict[str, Any] = {"loan": addr, "ltv_bps": ltv, **lv, "call_deadline": loan["call_deadline"]}
        stale = any(now - h["price_at"] > 4 * 24 * 3600 for h in each)
        if stale:
            row["note"] = "a price is older than 4 days: the program refuses calls and sales until it is pushed"
            out.append(row)
            continue
        try:
            if (ltv > lv["call_bps"]) != bool(loan["call_deadline"]):
                row["margin_call_tx" if ltv > lv["call_bps"] else "cured_tx"] = SOL.send(
                    d["rpc"], {me: seed}, me, [margin_call_ix(d, me, addr, loan, each)])
            matured = now > loan["maturity"]
            called_out = bool(loan["call_deadline"]) and now >= loan["call_deadline"] and ltv > lv["call_bps"]
            if ltv > lv["liquidation_bps"] or called_out or matured:
                raise_ = sale_size(owed, value, lv["target_bps"], matured)
                sold = max(each, key=lambda h: h["value"])
                amount_in = min(sold["amount"], raise_ * 10**18 // sold["price_e18"]) if sold["price_e18"] else 0
                fair = amount_in * sold["price_e18"] // 10**18
                amount_out = min(fair * (10_000 - TEST_MAKER_DISCOUNT_BPS) // 10_000, owed)   # the test market maker's price
                if amount_in and amount_out and d.get("test_network"):
                    ixs = [maker_account_ix(me, me, sold["mint"], sold["token_program"]),
                           liquidate_ix(d, me, me, addr, loan, each, sold, amount_in, amount_out)]
                    row["sale"] = {"mint": sold["mint"], "amount_in": amount_in, "amount_out": amount_out,
                                   "tx": SOL.send(d["rpc"], {me: seed}, me, ixs)}
        except (RuntimeError, OSError) as exc:
            row["refused"] = str(exc)[:200]
        out.append(row)
    return out


def tick(prices: dict[str, Quote]) -> dict[str, Any]:
    seed = keeper_seed()
    if seed is None:
        return {}
    now = time.time()
    out: dict[str, Any] = {"pushed": [], "loans": [], "errors": []}
    for network, d in DEPLOYMENTS.items():
        if d.get("chain") != "solana" or not d.get("test_network"):
            continue
        try:                                             # a failed push must not stop the margin calls
            rows = push_prices(d, prices, seed, now)
            out["pushed"] += [r for r in rows if "error" not in r]
            out["errors"] += [f"{network}: price of {r['symbol']} not pushed: {r['error']}" for r in rows if "error" in r]
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"{network}: prices not pushed: {type(exc).__name__}: {str(exc)[:200]}")
        try:
            out["loans"] += check_loans(d, seed, now)
        except Exception as exc:  # noqa: BLE001 - one network's failure must not stop the rest
            out["errors"].append(f"{network}: {type(exc).__name__}: {str(exc)[:200]}")
    return out
