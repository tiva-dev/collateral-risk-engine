"""What a borrower's wallet needs from Lombard Markets (11 Dec 2026): the open offers, their vault
(address, balances, value, open loan) read from the chain, and ready-to-send transactions
(create the vault, borrow with signed terms, approve and repay). The wallet signs and sends;
Lombard never holds the borrower's keys. The page needs no contract encoding of its own."""
from __future__ import annotations

from typing import Any

from app.onchain import evm, rpc

BPS = 10_000


def _w(b: bytes, i: int) -> int:
    return int.from_bytes(b[32 * i:32 * i + 32], "big")


def _addr(b: bytes, i: int) -> str:
    return evm.checksum("0x" + b[32 * i + 12:32 * i + 32].hex())


def _bytes(b: bytes) -> bytes:
    return evm.encode((len(b), "uint256")) + b + b"\0" * (-len(b) % 32)


def _array(items: list[Any], typ: str) -> bytes:
    return evm.encode((len(items), "uint256"), *[(x, typ) for x in items])


def _tx(to: str, data: bytes, label: str) -> dict[str, Any]:
    return {"to": to, "data": "0x" + data.hex(), "value": "0x0", "label": label}


# ---------------------------------------------------------------------------- reads

def offers(d: dict[str, Any], max_offers: int = 200) -> list[dict[str, Any]]:
    out = []
    for i in range(max_offers):
        try:
            o = rpc.call(d["rpc"], d["market"], rpc.selector("offer(uint64)") + evm.encode((i, "uint64")))
        except (RuntimeError, OSError):
            break
        if len(o) < 320:
            break
        token = _addr(o, 1)
        info: dict[str, Any] = next((v for k, v in d["loan_tokens"].items() if k.lower() == token.lower()), {})
        dec = int(info.get("decimals", 6))
        out.append({"offer_id": i, "lender": _addr(o, 0), "loan_token": token, "currency": info.get("symbol", "?"),
                    "all_assets": bool(_w(o, 2)), "automatic": bool(_w(o, 3)), "open": bool(_w(o, 4)),
                    "max_ltv_bps": _w(o, 5), "rate_bps": _w(o, 6), "term_days": _w(o, 7) // 86_400,
                    "cure_hours": _w(o, 8) // 3600, "available": _w(o, 9) / 10**dec})
    # what each offer takes as collateral: every listed asset, or the lender's chosen ones
    listed = d.get("assets") or {}
    for of in out:
        if of["all_assets"]:
            of["accepts"] = [info["symbol"] for info in listed.values()]
            continue
        acc = []
        for token, info in listed.items():
            try:
                raw = rpc.call(d["rpc"], d["market"], rpc.selector("offerAccepts(uint64,address)")
                               + evm.encode((of["offer_id"], "uint64"), (token, "address")))
            except (RuntimeError, OSError):
                continue
            if _w(raw, 0):
                acc.append(info["symbol"])
        of["accepts"] = acc
    return out


def unit_price(d: dict[str, Any], token: str, decimals: int) -> float | None:
    """Lombard's price for one whole unit of a listed asset, in the loan currency (its on-chain oracle)."""
    p = _price(d, token)
    if not p:
        return None
    loan_dec = int(next(iter(d["loan_tokens"].values())).get("decimals", 6))
    return 10**decimals * p / 10**36 / 10**loan_dec


def assets(d: dict[str, Any]) -> list[dict[str, Any]]:
    """The assets Lombard lists on this network, with Lombard's price."""
    out = []
    for token, info in (d.get("assets") or {}).items():
        dec = int(info.get("decimals", 18))
        try:
            price = unit_price(d, token, dec)
        except (RuntimeError, OSError):
            price = None
        out.append({"symbol": info["symbol"], "token": token, "decimals": dec, "price": price})
    return out


def wallet_balances(d: dict[str, Any], holder: str) -> list[dict[str, Any]]:
    """What a connected wallet holds of the assets Lombard lists here (to move into the vault)."""
    out = []
    for token, info in (d.get("assets") or {}).items():
        bal = rpc.balance_of(d["rpc"], token, holder)
        if bal:
            dec = int(info.get("decimals", 18))
            out.append({"symbol": info["symbol"], "token": token, "decimals": dec, "amount": bal / 10**dec, "amount_raw": str(bal)})
    return out


def move_tx(token: str, vault: str, amount_raw: int, symbol: str) -> dict[str, Any]:
    """A plain token transfer from the connected wallet to the vault (the wallet signs it)."""
    return _tx(token, rpc.selector("transfer(address,uint256)") + evm.encode((vault, "address"), (int(amount_raw), "uint256")),
               f"Move {symbol} to your vault")


def _code(d: dict[str, Any], address: str) -> bool:
    return str(rpc.request(d["rpc"], "eth_getCode", [address, "latest"])) not in ("0x", "0x0", "")


def _price(d: dict[str, Any], token: str) -> int:
    oracle = next((v for k, v in (d.get("oracles") or {}).items() if k.lower() == token.lower()), None)
    if not oracle:
        return 0
    return _w(rpc.call(d["rpc"], oracle, rpc.selector("latest()")), 0)


def loan(d: dict[str, Any], loan_id: int) -> dict[str, Any]:
    st = rpc.loan_state(d["rpc"], d["market"], loan_id)
    ltv = _w(rpc.call(d["rpc"], d["market"], rpc.selector("ltvBps(uint256)") + evm.encode((loan_id, "uint256"))), 0)
    lv = rpc.call(d["rpc"], d["market"], rpc.selector("levelsNow(uint256)") + evm.encode((loan_id, "uint256")))
    dec = int(next(iter(d["loan_tokens"].values())).get("decimals", 6))
    return {"loan_id": loan_id, "open": st["open"], "debt": st["debt"] / 10**dec, "ltv_bps": ltv,
            "levels": {"call_bps": _w(lv, 0), "liquidation_bps": _w(lv, 1), "target_bps": _w(lv, 2)},
            "margin_call_deadline": st.get("call_deadline") or None, "maturity": st.get("maturity")}


def vault(d: dict[str, Any], owner: str) -> dict[str, Any]:
    """The borrower's vault: its address (known before it exists), whether it exists, what it
    holds at Lombard's prices, and its open loan or request."""
    v = _addr(rpc.call(d["rpc"], d["factory"], rpc.selector("vaultOf(address)") + evm.encode((owner, "address"))), 0)
    exists = _code(d, v)
    loan_dec = int(next(iter(d["loan_tokens"].values())).get("decimals", 6))
    holdings, total = [], 0.0
    native = 0
    if d.get("wrapped_native"):
        native = rpc.native_balance(d["rpc"], v)
    for token, info in d["assets"].items():
        bal = rpc.balance_of(d["rpc"], token, v)
        if info.get("native"):
            bal += native                                  # held as the coin or wrapped: it counts the same
        if not bal:
            continue
        value = bal * _price(d, token) / 10**36 / 10**loan_dec
        total += value
        holdings.append({"token": token, "symbol": info["symbol"], "amount": bal / 10 ** int(info.get("decimals", 18)),
                         "amount_raw": str(bal), "decimals": int(info.get("decimals", 18)), "value": round(value, 2),
                         **({"native": True, "name": info.get("name"), "unwrapped_raw": str(native)} if info.get("native") else {})})
    out: dict[str, Any] = {"owner": evm.checksum(owner), "vault": v, "exists": exists, "network": d.get("name"),
                           "chain_id": d["chain_id"], "holdings": holdings, "value": round(total, 2),
                           "solana_address": None, "loan": None, "request_id": None,
                           "loan_token": next(iter(d["loan_tokens"]))}
    if exists:
        lo = _w(rpc.call(d["rpc"], d["market"], rpc.selector("loanOf(address)") + evm.encode((v, "address"))), 0)
        rq = _w(rpc.call(d["rpc"], d["market"], rpc.selector("requestOf(address)") + evm.encode((v, "address"))), 0)
        out["loan"] = loan(d, lo - 1) if lo else None
        out["request_id"] = rq - 1 if rq else None
        if d.get("card_program"):
            out["card"] = card_state(d, v)
    else:
        out["create_tx"] = _tx(d["factory"], rpc.selector("create(address)") + evm.encode((owner, "address")),
                               "Create your vault")
    return out


# ---------------------------------------------------------------------------- transactions

BORROW_SIG = ("borrow((address,uint64,bytes32,uint256,uint16,(uint16,uint16,uint16),uint64,uint64),bytes,address,"
              "address[],uint256[],address)")


def borrow_tx(signed: dict[str, Any], receiver: str) -> dict[str, Any]:
    """The borrow transaction for signed vault terms (LombardMarketV2)."""
    t, lv = signed["terms"], signed["terms"]["levels"]
    head_terms = evm.encode((t["borrower"], "address"), (int(t["offerId"]), "uint256"),
                            (bytes.fromhex(t["portfolio"][2:]), "bytes32"), (int(t["amount"]), "uint256"),
                            (int(t["maxLtvBps"]), "uint256"), (lv["callBps"], "uint256"), (lv["liquidationBps"], "uint256"),
                            (lv["targetBps"], "uint256"), (int(t["nonce"]), "uint256"), (int(t["deadline"]), "uint256"))
    sig = bytes.fromhex(signed["signature"].removeprefix("0x"))
    assets = list(signed["assets"])
    amounts = [int(x) for x in signed["amounts"]]
    tail_sig = _bytes(sig)
    tail_assets = _array(assets, "address")
    head_len = len(head_terms) + 5 * 32
    o_sig = head_len
    o_assets = o_sig + len(tail_sig)
    o_amounts = o_assets + len(tail_assets)
    data = (rpc.selector(BORROW_SIG) + head_terms
            + evm.encode((o_sig, "uint256"), (signed["vault"], "address"), (o_assets, "uint256"), (o_amounts, "uint256"),
                         (receiver, "address"))
            + tail_sig + tail_assets + _array(amounts, "uint256"))
    return _tx(signed["market"], data, "Borrow")


def repay_txs(d: dict[str, Any], loan_id: int, amount: float) -> list[dict[str, Any]]:
    token = next(iter(d["loan_tokens"]))
    dec = int(d["loan_tokens"][token].get("decimals", 6))
    raw = round(amount * 10**dec)
    return [_tx(token, rpc.selector("approve(address,uint256)") + evm.encode((d["market"], "address"), (raw, "uint256")),
                f"Allow the market to take {amount:,.2f} {d['loan_tokens'][token].get('symbol', '')}"),
            _tx(d["market"], rpc.selector("repay(uint256,uint256)") + evm.encode((loan_id, "uint256"), (raw, "uint256")),
                "Repay")]


def withdraw_tx(d: dict[str, Any], signed: dict[str, Any], to: str) -> dict[str, Any]:
    """The withdrawal Lombard approved, to ``to`` (the owner or a saved address; the vault checks)."""
    w = signed["withdrawal"]
    sig = bytes.fromhex(signed["signature"].removeprefix("0x"))
    head = evm.encode((int(w["loanId"]), "uint256"), (w["asset"], "address"), (int(w["amount"]), "uint256"), (to, "address"),
                      (int(w["maxLtvBps"]), "uint256"), (int(w["nonce"]), "uint256"), (int(w["deadline"]), "uint256"), (8 * 32, "uint256"))
    data = rpc.selector("withdrawCollateral(uint256,address,uint256,address,uint16,uint64,uint64,bytes)") + head + _bytes(sig)
    return _tx(signed["market"], data, "Take part of the collateral back")


def saved_address_tx(vault: str, to: str, allowed: bool = True) -> dict[str, Any]:
    return _tx(vault, rpc.selector("setWithdrawalAddress(address,bool)") + evm.encode((to, "address"), (allowed, "bool")),
               "Save a withdrawal address" if allowed else "Remove a withdrawal address")



# ---------------------------------------------------------------------------- a borrower's vault on Aave and Morpho

def _mp(mp: dict[str, Any]) -> bytes:
    return evm.encode((mp["loan_token"], "address"), (mp["collateral_token"], "address"), (mp["oracle"], "address"),
                      (mp["irm"], "address"), (int(mp["lltv"]), "uint256"))


MP = "(address,address,address,address,uint256)"


def vault_defi_tx(vault: str, action: str, p: dict[str, Any]) -> dict[str, Any]:
    """One owner action on the vault's own DeFi position (the vault checks the protocol is listed,
    the collateral is not pledged to Lombard, and that borrowed money goes to a saved address)."""
    if action.startswith("morpho_"):
        morpho, mp = str(p["morpho"]), p["params"]
        head = evm.encode((morpho, "address")) + _mp(mp)
        if action == "morpho_supply":
            data = rpc.selector(f"morphoSupplyCollateral(address,{MP},uint256)") + head + evm.encode((int(p["assets"]), "uint256"))
            return _tx(vault, data, "Put collateral into the Morpho market")
        if action == "morpho_borrow":
            data = rpc.selector(f"morphoBorrow(address,{MP},uint256,address)") + head + evm.encode((int(p["assets"]), "uint256"),
                                                                                                    (str(p["receiver"]), "address"))
            return _tx(vault, data, "Borrow on Morpho")
        if action == "morpho_repay":
            data = rpc.selector(f"morphoRepay(address,{MP},uint256,uint256)") + head + evm.encode((int(p.get("assets") or 0), "uint256"),
                                                                                                   (int(p.get("shares") or 0), "uint256"))
            return _tx(vault, data, "Repay on Morpho")
        if action == "morpho_withdraw":
            data = rpc.selector(f"morphoWithdrawCollateral(address,{MP},uint256)") + head + evm.encode((int(p["assets"]), "uint256"))
            return _tx(vault, data, "Take collateral back from Morpho")
    if action.startswith("aave_"):
        pool, asset, amt = str(p["pool"]), str(p["asset"]), int(p["amount"])
        if action == "aave_supply":
            return _tx(vault, rpc.selector("aaveSupply(address,address,uint256)") + evm.encode((pool, "address"), (asset, "address"),
                                                                                               (amt, "uint256")), "Put collateral into Aave")
        if action == "aave_borrow":
            return _tx(vault, rpc.selector("aaveBorrow(address,address,uint256,address)") + evm.encode(
                (pool, "address"), (asset, "address"), (amt, "uint256"), (str(p["receiver"]), "address")), "Borrow on Aave")
        if action == "aave_repay":
            return _tx(vault, rpc.selector("aaveRepay(address,address,uint256)") + evm.encode((pool, "address"), (asset, "address"),
                                                                                              (amt, "uint256")), "Repay on Aave")
        if action == "aave_withdraw":
            return _tx(vault, rpc.selector("aaveWithdraw(address,address,uint256)") + evm.encode((pool, "address"), (asset, "address"),
                                                                                                 (amt, "uint256")), "Take collateral back from Aave")
    raise ValueError(f"unknown vault action {action}")


def refinance_to_lombard_tx(vault: str, morpho: str, mp: dict[str, Any], debt: int, collateral: int, signed: dict[str, Any]) -> dict[str, Any]:
    """Morpho to Lombard in one transaction, with Lombard's signed terms for the vault."""
    t, lv = signed["terms"], signed["terms"]["levels"]
    terms_words = evm.encode((t["borrower"], "address"), (int(t["offerId"]), "uint256"), (bytes.fromhex(t["portfolio"][2:]), "bytes32"),
                             (int(t["amount"]), "uint256"), (int(t["maxLtvBps"]), "uint256"), (lv["callBps"], "uint256"),
                             (lv["liquidationBps"], "uint256"), (lv["targetBps"], "uint256"), (int(t["nonce"]), "uint256"),
                             (int(t["deadline"]), "uint256"))
    sig = bytes.fromhex(signed["signature"].removeprefix("0x"))
    assets = list(signed["assets"])
    amounts = [int(x) for x in signed["amounts"]]
    head_len = 32 + 5 * 32 + 32 + 32 + len(terms_words) + 3 * 32
    tail_sig, tail_assets = _bytes(sig), _array(assets, "address")
    o_sig = head_len
    o_assets = o_sig + len(tail_sig)
    o_amounts = o_assets + len(tail_assets)
    data = (rpc.selector(f"refinanceMorphoToLombard(address,{MP},uint256,uint256,"
                         "(address,uint64,bytes32,uint256,uint16,(uint16,uint16,uint16),uint64,uint64),bytes,address[],uint256[])")
            + evm.encode((morpho, "address")) + _mp(mp) + evm.encode((debt, "uint256"), (collateral, "uint256")) + terms_words
            + evm.encode((o_sig, "uint256"), (o_assets, "uint256"), (o_amounts, "uint256"))
            + tail_sig + tail_assets + _array(amounts, "uint256"))
    return _tx(vault, data, "Move the Morpho loan to Lombard")



def morpho_position(rpc_url: str, morpho: str, mp: dict[str, Any], vault: str, reader: Any = None) -> dict[str, Any]:
    """The vault's position in a Morpho market: collateral, and the debt to repay rounded up with a
    0.1% margin for interest that accrues before the transaction lands (any excess stays in the vault)."""
    r = reader or rpc
    mid = evm.keccak256(_mp(mp))
    pos = r.call(rpc_url, morpho, r.selector("position(bytes32,address)") + evm.encode((mid, "bytes32"), (vault, "address")))
    mk = r.call(rpc_url, morpho, r.selector("market(bytes32)") + evm.encode((mid, "bytes32")))
    shares, collateral = int.from_bytes(pos[32:64], "big"), int.from_bytes(pos[64:96], "big")
    total_assets, total_shares = int.from_bytes(mk[64:96], "big"), int.from_bytes(mk[96:128], "big")
    debt = -(-shares * (total_assets + 1) // (total_shares + 10**6)) if shares else 0     # Morpho's virtual shares, rounded up
    return {"market_id": "0x" + mid.hex(), "collateral": collateral, "borrow_shares": shares, "debt": debt,
            "debt_with_margin": debt + -(-debt // 1000) if debt else 0}


# ---------------------------------------------------------------------------- vault v2: native coin, other networks, cards

def card_state(d: dict[str, Any], vault: str) -> dict[str, Any] | None:
    """The vault's card (vault v2): the program, its period and hold, and what it may still take per token."""
    try:
        prog = _addr(rpc.call(d["rpc"], vault, rpc.selector("cardProgram()")), 0)
    except Exception:  # noqa: BLE001 - a v1 vault has no card
        return None
    if int(prog, 16) == 0:
        return {"on": False}
    period = _w(rpc.call(d["rpc"], vault, rpc.selector("cardPeriod()")), 0)
    hold = _w(rpc.call(d["rpc"], vault, rpc.selector("cardHold()")), 0)
    avail = {}
    for token, info in list(d["assets"].items()) + list(d["loan_tokens"].items()):
        a = _w(rpc.call(d["rpc"], vault, rpc.selector("cardAvailable(address)") + evm.encode((token, "address"))), 0)
        if a:
            avail[info.get("name") or info["symbol"]] = {"token": token, "available_raw": str(a)}
    return {"on": True, "program": prog, "period_seconds": period, "hold_seconds": hold, "available": avail}


def wrap_native_tx(vault: str) -> dict[str, Any]:
    return _tx(vault, rpc.selector("wrapNative()"), "Wrap the coin your vault holds (it counts either way)")


def cctp_route(domain: int, fast: bool = False, max_fee: int = 0) -> bytes:
    """CctpAdapter's route: abi.encode(uint32 domain, uint256 maxFee, uint32 minFinalityThreshold)."""
    return evm.encode((int(domain), "uint32"), (int(max_fee) if fast else 0, "uint256"), (1000 if fast else 2000, "uint32"))


def bridge_calldata(adapter: str, token: str, amount: int, recipient: str, route: bytes) -> bytes:
    return (rpc.selector("bridge(address,address,uint256,address,bytes)")
            + evm.encode((adapter, "address"), (token, "address"), (int(amount), "uint256"), (recipient, "address"),
                         (5 * 32, "uint256"))
            + _bytes(route))


def queue_tx(vault: str, calldata: bytes, label: str) -> dict[str, Any]:
    """While a card is on: announce the exact call; it may run once the card's hold has passed."""
    return _tx(vault, rpc.selector("queue(bytes32)") + evm.keccak256(calldata), f"Start the card's hold: {label}")


def held_txs(d: dict[str, Any], vault: str, calldata: bytes, label: str) -> dict[str, Any]:
    """An owner call that sends value out: at once, or (with a card on) queued first and run after the hold."""
    st = card_state(d, vault) if d.get("card_program") else None
    tx = {"to": vault, "data": "0x" + calldata.hex(), "value": "0x0", "label": label}
    if st and st.get("on"):
        return {"transactions": [queue_tx(vault, calldata, label)], "after_hold": [tx],
                "hold_seconds": st["hold_seconds"],
                "note": "Your card is on, so anything leaving the vault waits the card's hold: send the first "
                        "transaction now and the second once the hold has passed."}
    return {"transactions": [tx]}


def card_setup_calldata(program: str, period: int, hold: int) -> bytes:
    return rpc.selector("setCard(address,uint32,uint32)") + evm.encode((program, "address"), (int(period), "uint32"),
                                                                        (int(hold), "uint32"))


def card_allowance_tx(vault: str, token: str, per_period: int, symbol: str) -> dict[str, Any]:
    return _tx(vault, rpc.selector("setCardAllowance(address,uint128)") + evm.encode((token, "address"), (int(per_period), "uint128")),
               f"Let the card take up to this much {symbol} per period")
