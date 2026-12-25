"""What an institution's wallet needs from Lombard Markets (12 Dec 2026): its offers, the borrow
requests waiting on them, its open loans, and its liquidity vault, read from the chain; and ready-
made transactions for every lender action (the wallet signs and sends; Lombard holds no keys).

Funding modes (founder, 11 Dec): automatic, money pre-funded into an offer or the institution's
liquidity vault, lends at once; manual, the institution keeps its cash and pays when it approves
a request (the market takes it from the institution's wallet at that moment)."""
from __future__ import annotations

from typing import Any

from app.onchain import evm, rpc
from app.onchain.wallet import _addr, _array, _tx, _w, newest, offers

APPROVAL_WINDOW = 24 * 3600


def _call(d: dict[str, Any], to: str, sig: str, *args: tuple[Any, str]) -> bytes:
    return rpc.call(d["rpc"], to, rpc.selector(sig) + evm.encode(*args))


def requests(d: dict[str, Any], max_n: int = 500) -> list[dict[str, Any]]:
    """Every request (approval offers) with its decoded fields; newest last."""
    out = []
    for i in newest(d, "requestCount()", max_n):
        try:
            raw = _call(d, d["market"], "request(uint256)", (i, "uint256"))
        except rpc.Reverted:
            break
        t = raw[_w(raw, 0):]
        a_off = _w(t, 9)
        n = _w(t[a_off:], 0)
        assets = [_addr(t[a_off + 32:], k) for k in range(n)]
        out.append({"request_id": i, "offer_id": _w(t, 0), "vault": _addr(t, 1), "receiver": _addr(t, 2), "created_at": _w(t, 3),
                    "pending": bool(_w(t, 4)), "levels": {"call_bps": _w(t, 5), "liquidation_bps": _w(t, 6), "target_bps": _w(t, 7)},
                    "amount_raw": _w(t, 8), "assets": assets})
    return out


def _price(d: dict[str, Any], token: str) -> int:
    oracle = next((v for k, v in (d.get("oracles") or {}).items() if k.lower() == token.lower()), None)
    return _w(rpc.call(d["rpc"], oracle, rpc.selector("latest()")), 0) if oracle else 0


def _vault_value(d: dict[str, Any], vault: str, assets: list[str]) -> float:
    dec = int(next(iter(d["loan_tokens"].values())).get("decimals", 6))
    return sum(rpc.balance_of(d["rpc"], a, vault) * _price(d, a) for a in assets) / 10**36 / 10**dec


def loans(d: dict[str, Any], offer_ids: set[int], max_n: int = 500) -> list[dict[str, Any]]:
    dec = int(next(iter(d["loan_tokens"].values())).get("decimals", 6))
    out = []
    for i in newest(d, "loanCount()", max_n):
        try:
            st = rpc.loan_state(d["rpc"], d["market"], i)
        except (rpc.Reverted, IndexError):
            break
        if st["offer_id"] not in offer_ids:
            continue
        try:
            ltv = _w(_call(d, d["market"], "ltvBps(uint256)", (i, "uint256")), 0) if st["open"] else None
        except rpc.Reverted:            # a price is too old to say; the loan is still listed
            ltv = None
        out.append({"loan_id": i, "offer_id": st["offer_id"], "vault": st["owner_or_vault"], "open": st["open"],
                    "debt": st["debt"] / 10**dec, "ltv_bps": ltv, "call_deadline": st.get("call_deadline") or None,
                    "maturity": st.get("maturity"),
                    "levels": dict(zip(("call_bps", "liquidation_bps", "target_bps"), st["levels"], strict=True))})
    return out


def liquidity_vault(d: dict[str, Any], owner: str) -> dict[str, Any] | None:
    f = d.get("liquidity_factory")
    if not f:
        return None
    vault = _addr(_call(d, f, "vaultOf(address)", (owner, "address")), 0)
    exists = vault != "0x" + "0" * 40
    if not exists:
        vault = _addr(_call(d, f, "predict(address)", (owner, "address")), 0)
    token = next(iter(d["loan_tokens"]))
    dec = int(d["loan_tokens"][token].get("decimals", 6))
    out: dict[str, Any] = {"vault": vault, "exists": exists, "idle": rpc.balance_of(d["rpc"], token, vault) / 10**dec}
    if exists:
        out["allocator"] = _addr(_call(d, vault, "allocator()"), 0)
        out["max_lltv"] = _w(_call(d, vault, "maxLltv()"), 0) / 1e18
        out["max_term_days"] = _w(_call(d, vault, "maxTerm()"), 0) / 86_400
        out["defi_cap"] = _w(_call(d, vault, "defiCap(address)", (token, "address")), 0) / 10**dec
        out["in_defi"] = _w(_call(d, vault, "inDefi(address)", (token, "address")), 0) / 10**dec
        out["lombard_market_allowed"] = bool(_w(_call(d, vault, "venue(address)", (d["market"], "address")), 0))
    else:
        out["create_tx"] = _tx(f, rpc.selector("create()"), "Create your liquidity vault")
    return out


def view(d: dict[str, Any], lender: str) -> dict[str, Any]:
    """Everything for one institution's wallet on this network."""
    token = next(iter(d["loan_tokens"]))
    info = d["loan_tokens"][token]
    dec = int(info.get("decimals", 6))
    lv = liquidity_vault(d, lender)
    mine = {lender.lower()} | ({lv["vault"].lower()} if lv and lv.get("exists") else set())
    all_offers = offers(d)
    own = [o for o in all_offers if o["lender"].lower() in mine]
    ids = {o["offer_id"] for o in own}
    reqs = [r for r in requests(d) if r["offer_id"] in ids]
    now = rpc.request(d["rpc"], "eth_getBlockByNumber", ["latest", False])
    ts = int(now["timestamp"], 16)
    for r in reqs:
        r["amount"] = r.pop("amount_raw") / 10**dec
        r["expires_at"] = r["created_at"] + APPROVAL_WINDOW
        r["live"] = r["pending"] and ts <= r["expires_at"]
        r["vault_value_now"] = round(_vault_value(d, r["vault"], r["assets"]), 2)
        r["ltv_now_bps"] = round(r["amount"] / r["vault_value_now"] * 10_000) if r["vault_value_now"] else None
    allowance = _w(_call(d, token, "allowance(address,address)", (lender, "address"), (d["market"], "address")), 0)
    return {"lender": evm.checksum(lender), "network": d.get("name"), "market": d["market"], "currency": info.get("symbol"),
            "loan_token": token, "wallet_balance": rpc.balance_of(d["rpc"], token, lender) / 10**dec,
            "allowance_to_market": allowance / 10**dec, "offers": own, "requests": reqs, "loans": loans(d, ids),
            "liquidity_vault": lv, "chain_time": ts}


# ---------------------------------------------------------------------------- transactions

def _raw(d: dict[str, Any], amount: float) -> int:
    token = next(iter(d["loan_tokens"]))
    return round(amount * 10 ** int(d["loan_tokens"][token].get("decimals", 6)))


def approve_tx(d: dict[str, Any], spender: str, amount: float) -> dict[str, Any]:
    token = next(iter(d["loan_tokens"]))
    sym = d["loan_tokens"][token].get("symbol", "")
    return _tx(token, rpc.selector("approve(address,uint256)") + evm.encode((spender, "address"), (_raw(d, amount), "uint256")),
               f"Allow {amount:,.2f} {sym}")


def transactions(d: dict[str, Any], action: str, p: dict[str, Any]) -> list[dict[str, Any]]:
    """The transactions for one lender action, in order."""
    m, token = d["market"], next(iter(d["loan_tokens"]))
    if action == "post_offer":
        assets = [str(a) for a in p.get("assets") or []]
        all_assets = not assets
        automatic = bool(p.get("automatic", True))
        amount = _raw(d, float(p.get("amount") or 0))
        head = evm.encode((token, "address"), (all_assets, "bool"), (9 * 32, "uint256"), (int(p.get("max_ltv_bps") or 0), "uint256"),
                          (int(p["rate_bps"]), "uint256"), (int(p["term_days"]) * 86_400, "uint256"),
                          (int(p.get("cure_hours") or 24) * 3600, "uint256"), (automatic, "bool"),
                          (amount if automatic else _raw(d, float(p.get("amount") or 0)), "uint256"))
        data = rpc.selector("postOffer(address,bool,address[],uint16,uint16,uint32,uint32,bool,uint256)") + head + _array(assets, "address")
        txs = [approve_tx(d, m, float(p.get("amount") or 0))] if automatic and amount else []
        return txs + [_tx(m, data, "Post the offer")]
    if action == "fund_offer":
        return [approve_tx(d, m, float(p["amount"])),
                _tx(m, rpc.selector("fundOffer(uint64,uint256)") + evm.encode((int(p["offer_id"]), "uint64"), (_raw(d, float(p["amount"])), "uint256")),
                    "Add to the offer")]
    if action == "withdraw_offer":
        return [_tx(m, rpc.selector("withdrawOffer(uint64,uint256)") + evm.encode((int(p["offer_id"]), "uint64"),
                                                                                     (_raw(d, float(p["amount"])), "uint256")),
                    "Take back unlent money")]
    if action == "close_offer":
        return [_tx(m, rpc.selector("closeOffer(uint64)") + evm.encode((int(p["offer_id"]), "uint64")), "Close the offer")]
    if action == "approve_request":
        # manual funding: the market takes the amount from the institution's wallet as it approves
        return [approve_tx(d, m, float(p["amount"])),
                _tx(m, rpc.selector("approveRequest(uint256)") + evm.encode((int(p["request_id"]), "uint256")), "Approve and pay")]
    if action == "cancel_request":
        return [_tx(m, rpc.selector("cancelRequest(uint256)") + evm.encode((int(p["request_id"]), "uint256")), "Decline the request")]
    lv = str(p.get("vault") or "")
    if action == "vault_deposit":
        return [_tx(token, rpc.selector("transfer(address,uint256)") + evm.encode((lv, "address"), (_raw(d, float(p["amount"])), "uint256")),
                    "Send money to your liquidity vault")]
    if action == "vault_withdraw":
        return [_tx(lv, rpc.selector("withdraw(address,uint256,address)") + evm.encode((token, "address"), (_raw(d, float(p["amount"])), "uint256"),
                                                                                       (str(p["to"]), "address")),
                    "Take money out of your liquidity vault")]
    if action == "vault_rules":
        txs = [_tx(lv, rpc.selector("setVenue(address,bool)") + evm.encode((m, "address"), (True, "bool")), "Let it lend through Lombard")]
        if p.get("defi_cap") is not None:
            txs.append(_tx(lv, rpc.selector("setDefiCap(address,uint256)") + evm.encode((token, "address"), (_raw(d, float(p["defi_cap"])), "uint256")),
                           "Most it may place in DeFi"))
        if p.get("max_lltv") is not None or p.get("max_term_days") is not None:
            txs.append(_tx(lv, rpc.selector("setLimits(uint256,uint256)") + evm.encode((round(float(p.get("max_lltv") or 0) * 1e18), "uint256"),
                                                                                         (int(p.get("max_term_days") or 0) * 86_400, "uint256")),
                           "Riskiest DeFi market and longest term"))
        return txs
    if action == "vault_post_offer":
        assets = [str(a) for a in p.get("assets") or []]
        head = evm.encode((m, "address"), (token, "address"), (not assets, "bool"), (9 * 32, "uint256"),
                          (int(p.get("max_ltv_bps") or 0), "uint256"), (int(p["rate_bps"]), "uint256"),
                          (int(p["term_days"]) * 86_400, "uint256"), (int(p.get("cure_hours") or 24) * 3600, "uint256"),
                          (_raw(d, float(p["amount"])), "uint256"))
        sig = "postLombardOffer(address,address,bool,address[],uint16,uint16,uint32,uint32,uint256)"
        return [_tx(lv, rpc.selector(sig) + head + _array(assets, "address"), "Lend from your liquidity vault")]
    raise ValueError(f"unknown action {action}")
