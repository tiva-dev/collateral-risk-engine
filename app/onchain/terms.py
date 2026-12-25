"""Lombard Markets terms (11 Dec 2026): the risk engine prices a borrower's portfolio and
Lombard's risk signer signs the levels LombardMarket enforces (app.onchain.evm).

Runs as a product job (kind "markets_terms") on the job runner, which holds the market data
and, on test networks, the signer key (Secret Manager, env CRI_MARKETS_RISK_SIGNER_KEY)."""
from __future__ import annotations

import json
import math
import os
import secrets
import time
from datetime import UTC, date, datetime
from typing import Any

from app.onchain import evm, rpc
from app.onchain.asked import by_owner
from app.onchain.deployments import deployment, lookup

BPS = 10_000
TERMS_TTL = 900                  # seconds a signed offer of terms stays valid
DEFAULT_MAX_LTV_BPS = 7_500      # LombardMarketV2: an asset's ceiling unless the owner set another
LEVEL_RANGE = 2_000              # and how far levels may move from those a loan opened with
MAX_APART = 0.10                 # between Lombard's value of the collateral and the chain's
DUST = 200                       # an asset worth less than one part in so many is left out when levels are looked at
TIGHTER = 100                    # basis points: levels this much lower than the loan's own matter


class TermsError(ValueError):
    pass


def _offer(d: dict[str, Any], offer_id: int, reader: Any) -> dict[str, Any]:
    """What the lender's offer itself says: its loan token and its own ceiling (0: none)."""
    raw = reader.call(d["rpc"], d["market"], reader.selector("offer(uint64)") + evm.encode((offer_id, "uint64")))
    if len(raw) < 6 * 32:
        raise TermsError("no such offer on this market")
    return {"loan_token": "0x" + raw[32 + 12:64].hex(), "max_ltv_bps": int.from_bytes(raw[5 * 32:6 * 32], "big")}


def _loan_token(d: dict[str, Any], address: str) -> dict[str, Any]:
    t = lookup(d["loan_tokens"], address)
    if t is None:
        raise TermsError("the offer's currency is not a loan currency on this network")
    return t


def _ceilings(d: dict[str, Any], assets: list[str], loan_token: str, lender_max: int, reader: Any) -> dict[str, int]:
    """The limits the contract holds every signature to, so that nothing is signed that it would refuse."""
    out = {"max_ltv_bps": lender_max or BPS, "liquidation_bps": BPS - 1}
    if not d.get("price_times"):                         # a market from before the ceilings (25 Dec 2026)
        return out
    for a in assets:
        raw = reader.call(d["rpc"], d["market"], reader.selector("assetConfig(address,address)")
                          + evm.encode((a, "address"), (loan_token, "address")))
        slip, own = int.from_bytes(raw[64:96], "big"), int.from_bytes(raw[128:160], "big")
        out["max_ltv_bps"] = min(out["max_ltv_bps"], own or DEFAULT_MAX_LTV_BPS)
        out["liquidation_bps"] = min(out["liquidation_bps"], BPS - slip - 1)
    return out


def _asked(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if v is not None}


OWN_APART = 0.03                 # a stored quote this far from the one the signer reads itself isn't used


def own_check(quotes: dict[str, Any], holdings: list[dict[str, Any]], market: str, now: float) -> dict[str, Any]:
    """The stored live quotes that agree with what the signer reads itself. The service that writes them holds the price
    key as well, so together they could make up both prices that are compared. A quote dropped here is no loss: the last
    close counts instead, and that service can't write closes."""
    from app.onchain import quotes as Q
    of = {str(h["symbol"]).upper(): str(h.get("market") or market) for h in holdings}
    out = {}
    for sym, q in quotes.items():
        try:
            seen = Q.live_coin(sym, now) if of.get(sym) == "CRYPTO" else Q.last_trade(sym, now)
            bid, ask = float(q["bid"]), float(q["ask"])
            mid = (bid + ask) / 2 if Q.tight(bid, ask) else 0.0                # a wide one has a true middle and a made-up cost of selling
        except Exception:  # noqa: BLE001 - no answer, or not a quote
            seen, mid = None, 0.0
        if seen is not None and seen.price > 0 and abs(mid / seen.price - 1) <= OWN_APART:
            out[sym] = q
    return out


def rebuild(kind: str, req: dict[str, Any]) -> dict[str, Any]:
    """The request as the chain has it now, from what was asked. The signer never takes holdings, a debt, ceilings or a
    policy from the queue: whoever could write there would otherwise have it sign anything."""
    from app.onchain.deployments import MARKETS_POLICY
    network, body = str((req.get("onchain") or {}).get("network") or ""), req.get("asked")
    if not isinstance(body, dict):
        raise TermsError("the job doesn't say what was asked")
    day = date.fromisoformat(str(req["as_of"]))
    if not -1 <= (datetime.now(UTC).date() - day).days <= 7:
        raise TermsError(f"the job is dated {day}")
    if kind == "terms":
        fresh = build_request(network, body, queued=True)
    elif kind == "withdrawal":
        fresh = build_withdrawal(network, body, queued=True)
    else:
        levels = build_levels(network, int(body["loan_id"]))
        if levels is None:
            raise TermsError("nothing to look at any more: the loan closed")
        fresh = levels
    if fresh["market"] != req.get("market"):
        raise TermsError("the collateral changed since; ask again")
    if fresh["onchain"].get("left_out"):
        print(json.dumps({"event": "levels_left_out", "network": network, "loan_id": fresh["onchain"].get("loan_id"),
                          "assets": fresh["onchain"]["left_out"]}), flush=True)
    return {**req, **fresh, "policy": MARKETS_POLICY}


def _chain_worth(d: dict[str, Any], asset: str, amount: int, loan_token: str, reader: Any, last: bool = False) -> int:
    """What the market's own oracle says it is worth, in units of the loan token. Zero: it gives no price (``last``: then
    the last one the market used)."""
    raw = reader.call(d["rpc"], d["market"], reader.selector("assetConfig(address,address)")
                      + evm.encode((asset, "address"), (loan_token, "address")))
    try:
        out = reader.call(d["rpc"], "0x" + raw[12:32].hex(), reader.selector("latest()"))
    except rpc.Reverted:
        out = b""
    price = int.from_bytes(out[:32], "big") or (int.from_bytes(raw[160:192], "big") if last else 0)
    return amount * price // 10**36


def _chain_value(d: dict[str, Any], held: list[tuple[str, int]], loan_token: str, decimals: int, reader: Any) -> float | None:
    """None if one of them has no price (the contract then opens nothing)."""
    worths = [_chain_worth(d, a, q, loan_token, reader) for a, q in held]
    return sum(worths) / 10**decimals if all(worths) else None


def _in_the_datasets(market: str, symbol: str) -> bool:
    from app.lab import data as labdata
    try:
        return bool(labdata.market_of_symbol(market, symbol))
    except labdata.LabDataError:
        return False


def _disagree(value: float, oc: dict[str, Any]) -> str | None:
    """Lombard's own prices and the chain's come from different places: far apart, one of them is wrong, and nothing is signed."""
    on_chain = oc.get("chain_value")
    if not on_chain or abs(value / on_chain - 1) <= MAX_APART:
        return None
    return f"Lombard's prices value the collateral at {value:,.2f} and the chain's at {on_chain:,.2f}; try again when they agree"


def build_request(network: str, body: dict[str, Any], reader: Any = None, queued: bool = False) -> dict[str, Any]:
    """Validate a borrower's request against the deployment and turn the tokens into holdings.
    Vault markets (version 2): Lombard prices what the borrower's vault holds, read from the chain;
    the request only names which of the vault's tokens to borrow against."""
    d = deployment(network)
    if d.get("chain") == "solana":
        return _build_solana(network, d, body)
    borrower = str(body.get("borrower") or "")
    if not borrower.startswith("0x") or len(borrower) != 42:
        raise TermsError("borrower must be a wallet address")
    if d.get("borrowers") is not None and borrower.lower() not in {b.lower() for b in d["borrowers"]}:
        raise TermsError("this wallet is not enabled on this network (test networks: invited wallets only; "
                         "KYC before real money)")
    loan_token = lookup(d["loan_tokens"], str(body.get("loan_token") or next(iter(d["loan_tokens"]))))
    if loan_token is None:
        raise TermsError("loan_token is not a loan currency on this network")
    assets = list(body.get("assets") or [])
    vault = None
    if int(d.get("version", 1)) >= 2:
        from app.onchain import rpc as R
        reader = reader or R
        vault = reader.vault_of(d["rpc"], d["factory"], borrower)
        amounts = []
        for a in assets:
            info = lookup(d["assets"], str(a))
            amt = reader.balance_of(d["rpc"], info["address"], vault) if info else 0
            if info and d.get("wrapped_native") and info["address"].lower() == d["wrapped_native"].lower():
                amt += reader.native_balance(d["rpc"], vault)      # the native coin counts as the wrapped token
            amounts.append(amt)
        # refinancing a Morpho loan: the collateral the vault has in that Morpho market comes back to
        # the vault in the same transaction, so it counts (read from Morpho, never from the request)
        rf = body.get("refinance_from") or None
        if rf:
            if str(rf.get("morpho") or "").lower() not in {str(m).lower() for m in [d.get("morpho"), *(d.get("morphos") or [])] if m}:
                raise TermsError("this network's listed Morpho only")
            mp = rf["params"]
            mid = evm.keccak256(evm.encode((mp["loan_token"], "address"), (mp["collateral_token"], "address"),
                                           (mp["oracle"], "address"), (mp["irm"], "address"), (int(mp["lltv"]), "uint256")))
            pos = reader.call(d["rpc"], rf["morpho"], reader.selector("position(bytes32,address)")
                              + evm.encode((mid, "bytes32"), (vault, "address")))
            in_morpho = int.from_bytes(pos[64:96], "big")
            for i, a in enumerate(assets):
                if str(a).lower() == str(mp["collateral_token"]).lower():
                    amounts[i] += in_morpho
    else:
        amounts = [int(str(x)) for x in body.get("amounts") or []]
    if not assets or len(assets) != len(amounts) or len(assets) > 16:
        raise TermsError("assets and amounts: one amount per asset, at most 16")
    holdings: list[dict[str, Any]] = []
    seen: set[str] = set()
    addrs: list[str] = []
    for a, q in zip(assets, amounts, strict=True):
        info = lookup(d["assets"], str(a))
        if info is None:
            raise TermsError(f"{a} is not listed on this network")
        if info["address"] in seen or q <= 0:
            raise TermsError("each asset once, with a positive amount" + (" (the vault holds none of "
                                                                         f"{info['symbol']})" if vault else ""))
        seen.add(info["address"])
        addrs.append(info["address"])
        holdings.append({"symbol": info["symbol"], "market": info["market"], "quantity": q / 10 ** info["decimals"]})
    amount = int(str(body.get("amount") or 0))
    if amount <= 0:
        raise TermsError("amount (in the loan token's smallest units) must be positive")
    ceilings = {"max_ltv_bps": BPS, "liquidation_bps": BPS - 1}
    more: dict[str, Any] = {}
    if vault and d.get("price_times"):                   # the offer's own currency and ceiling, not what the request says
        o = _offer(d, int(body.get("offer_id", 0)), reader)
        loan_token = _loan_token(d, o["loan_token"])
        ceilings = _ceilings(d, addrs, loan_token["address"], o["max_ltv_bps"], reader)
        more["chain_value"] = _chain_value(d, list(zip(addrs, amounts, strict=True)), loan_token["address"], int(loan_token["decimals"]), reader)
    markets = {h["market"] for h in holdings}
    return {"market": "US+CRYPTO" if len(markets) > 1 else markets.pop(), "holdings": holdings, "asked": _asked(body),
            "onchain": {**more, "network": network, "chain_id": d["chain_id"], "market": d["market"], "borrower": borrower, "ceilings": ceilings,
                        "by_owner": by_owner(d, network, "terms", body, borrower, reader, queued),
                        "offer_id": int(body.get("offer_id", 0)), "assets": addrs,
                        "amounts": [str(q) for q in amounts], "amount": str(amount),
                        "loan_token": loan_token["address"], "loan_decimals": loan_token["decimals"],
                        "version": int(d.get("version", 1)), "vault": vault}}


def _build_solana(network: str, d: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """Solana: Lombard prices what the borrower's vault holds, read from the chain."""
    from app.onchain import solana as SOL
    borrower = str(body.get("borrower") or "")
    try:
        SOL.key(borrower)
    except (ValueError, IndexError) as exc:
        raise TermsError("borrower must be a Solana wallet address") from exc
    if d.get("borrowers") is not None and borrower not in d["borrowers"]:
        raise TermsError("this wallet is not enabled on this network (test networks: invited wallets only; "
                         "KYC before real money)")
    usd = next(iter(d["loan_tokens"]))
    lt = d["loan_tokens"][usd]
    vault = SOL.vault_address(d["vault_program"], borrower)
    held = SOL.holdings(d["rpc"], vault)
    wanted = [str(a) for a in body.get("assets") or []] or [m for m in d["assets"] if m in held]
    holdings, mints, amounts, accounts = [], [], [], []
    for m in wanted:
        info = d["assets"].get(m)
        if info is None:
            raise TermsError(f"{m} is not listed on this network")
        h = held.get(m)
        if not h or h["amount"] <= 0:
            raise TermsError(f"the vault holds none of {info['symbol']}")
        mult = SOL.multiplier(d["rpc"], m)       # shares per token unit
        holdings.append({"symbol": info["symbol"], "market": info["market"], "quantity": h["amount"] * mult / 10 ** h["decimals"]})
        mints.append(m)
        amounts.append(str(h["amount"]))
        accounts.append(h["account"])
    if not holdings:
        raise TermsError("the vault holds no listed asset")
    amount = int(str(body.get("amount") or 0))
    if amount <= 0:
        raise TermsError("amount (in the loan token's smallest units) must be positive")
    offers = d.get("offers") or []
    offer = str(body.get("offer") or (offers[int(body.get("offer_id", 0))] if offers else ""))
    receiver = str(body.get("receiver") or SOL.associated_token_address(borrower, usd, lt.get("token_program", SOL.TOKEN)))
    markets = {h["market"] for h in holdings}
    return {"market": "US+CRYPTO" if len(markets) > 1 else markets.pop(), "holdings": holdings, "asked": _asked(body),
            "onchain": {"network": network, "chain": "solana", "borrower": borrower, "vault": vault, "offer": offer,
                        "assets": mints, "amounts": amounts, "collateral_accounts": accounts, "amount": str(amount),
                        "loan_token": usd, "loan_decimals": lt["decimals"], "receiver": receiver}}


def _sign_solana(oc: dict[str, Any], L: dict[str, Any]) -> dict[str, Any]:
    from app.onchain import solana as SOL
    sign = solana_signer()
    if sign is None:
        return {"outcome": "NO_SIGNER", "reason": "the Solana risk signer key is not available to this process"}
    d = deployment(oc["network"])
    t = {"program": d["loan_program"], "borrower": oc["borrower"], "vault": oc["vault"], "offer": oc["offer"], "amount": int(oc["amount"]),
         "max_ltv_bps": L["max_ltv_bps"],
         "levels": {"call_bps": L["call_bps"], "liquidation_bps": L["liquidation_bps"], "target_bps": L["target_bps"]},
         "collateral": [{"mint": m, "amount": int(q)} for m, q in zip(oc["assets"], oc["amounts"], strict=True)],
         "nonce": secrets.randbits(63), "deadline": int(time.time()) + TERMS_TTL}
    sig, pub = sign(SOL.terms_digest(d["loan_program"], t))
    return {"outcome": "SIGNED", "chain": "solana", "network": oc["network"], "loan_program": d["loan_program"],
            "vault": oc["vault"], "terms": {**t, "nonce": str(t["nonce"])}, "signature": SOL.b58encode(sig),
            "note": "send both instructions; a wallet may add its own (Lombard signs the terms' SHA-256, inline)",
            "signer": SOL.b58encode(pub),
            "instructions": SOL.borrow_instructions(d, t, sig, pub, oc["receiver"], oc["collateral_accounts"])}


def bps(x: float) -> int:
    return math.floor(float(x) * BPS)


def levels_from(lv: dict[str, Any], ceilings: dict[str, int] | None = None) -> dict[str, Any]:
    """Engine LTVs to the contract's basis points, ordered target < call < liquidation < 100%
    and the starting cap below the call level, with any adjustment stated. ``ceilings``: the contract's
    own limits for these assets and this lender."""
    target, call, liq, cap = bps(lv["target_ltv"]), bps(lv["call_ltv"]), bps(lv["liquidation_ltv"]), bps(lv["approved_ltv"])
    notes = []
    if not 0 < target < call:
        raise TermsError(f"the method gives no lending room for this portfolio (start {target} bps, call {call} bps)")
    if liq <= call:
        notes.append(f"liquidation level raised from {liq} to {call + 1} bps: an immediate sale already falls short "
                     "near the call level, so liquidation follows an unanswered call")
        liq = call + 1
    liq = min(liq, 9_900)
    if ceilings:
        if liq > ceilings["liquidation_bps"]:
            liq = ceilings["liquidation_bps"]
            notes.append(f"liquidation level held to {liq} bps, so that a sale there still covers the debt")
            call = min(call, liq - 1)
            target = min(target, call - 1)
        if cap > ceilings["max_ltv_bps"]:
            cap = ceilings["max_ltv_bps"]
            notes.append(f"held to the {cap} bps ceiling of the asset or the lender")
    if cap >= call:
        cap = call - 1
    return {"target_bps": target, "call_bps": call, "liquidation_bps": liq, "max_ltv_bps": cap, "notes": notes}


def signer_key() -> int | None:
    raw = os.environ.get("CRI_MARKETS_RISK_SIGNER_KEY")
    return evm.parse_private_key(raw) if raw and raw != "UNSET" else None


def evm_signer() -> tuple[Any, str] | None:
    """(sign(digest) -> Signature, address): the Cloud KMS key when configured, else the Secret Manager key."""
    from app.onchain import kms_signer
    k = kms_signer.evm_signer()
    if k is not None:
        return k.sign_digest, k.address
    key = signer_key()
    if key is None:
        return None
    return (lambda digest: evm.sign_digest(key, digest)), evm.address_of(key)


def solana_signer() -> Any:
    """sign(message) -> (signature, public key), from Cloud KMS when configured, else the Secret Manager seed."""
    from app.onchain import kms_signer
    from app.onchain import solana as SOL
    k = kms_signer.solana_signer()
    if k is not None:
        return k.sign
    seed = SOL.signer_seed()
    return None if seed is None else (lambda m: SOL.sign(seed, m))


def compute(req: dict[str, Any], levels_fn: Any) -> dict[str, Any]:
    """``levels_fn(req) -> lab.onchain_levels`` result. Returns signed terms or the reason none
    are given (unsupported data, too much asked, no signer)."""
    lv = levels_fn(req)
    if lv.get("status") != "LEVELS":
        return {"outcome": "UNSUPPORTED_DATA", "reason": lv.get("message") or lv.get("status"), "data": lv}
    oc = req["onchain"]
    L = levels_from(lv, oc.get("ceilings"))
    value = float(lv["collateral_value"])
    if apart := _disagree(value, oc):
        return {"outcome": "PRICES_DISAGREE", "reason": apart}
    asked = int(oc["amount"]) / 10 ** int(oc["loan_decimals"])
    most = value * L["max_ltv_bps"] / BPS
    out: dict[str, Any] = {
        "collateral_value": value, "approved_amount": most, "requested_amount": asked,
        "levels": {"call_bps": L["call_bps"], "liquidation_bps": L["liquidation_bps"], "target_bps": L["target_bps"]},
        "max_ltv_bps": L["max_ltv_bps"], "notes": L["notes"], "decision_status": lv.get("decision_status"),
        "qualification": lv.get("qualification"), "explanation": lv.get("explanation_lines"),
        "as_of": req.get("as_of")}
    if asked > most * 1.0001:
        return {**out, "outcome": "DECLINED", "reason": f"asked {asked:,.2f}; Lombard's limit for this portfolio is "
                                                          f"{most:,.2f} ({L['max_ltv_bps'] / 100:.2f}% of {value:,.2f})"}
    if oc.get("chain") == "solana":
        return {**out, **_sign_solana(oc, L)}
    signer = evm_signer()
    if signer is None:
        return {**out, "outcome": "NO_SIGNER", "reason": "the risk signer key is not available to this process"}
    nonce, deadline = secrets.randbits(63), int(time.time()) + TERMS_TTL
    lvl = (L["call_bps"], L["liquidation_bps"], L["target_bps"])
    version = int(oc.get("version", 1))
    q = [int(x) for x in oc["amounts"]]
    port = evm.portfolio_hash_vault(oc["vault"], oc["assets"], q) if version >= 2 else evm.portfolio_hash(oc["assets"], q)
    digest = evm.loan_terms_digest(int(oc["chain_id"]), oc["market"], borrower=oc["borrower"],
                                   offer_id=int(oc["offer_id"]), portfolio=port, amount=int(oc["amount"]),
                                   max_ltv_bps=L["max_ltv_bps"], levels=lvl, nonce=nonce, deadline=deadline,
                                   version=version)
    sig = signer[0](digest)
    terms = {"borrower": oc["borrower"], "offerId": int(oc["offer_id"]), "portfolio": "0x" + port.hex(),
             "amount": oc["amount"], "maxLtvBps": L["max_ltv_bps"],
             "levels": {"callBps": lvl[0], "liquidationBps": lvl[1], "targetBps": lvl[2]},
             "nonce": str(nonce), "deadline": deadline}
    return {**out, "outcome": "SIGNED", "network": oc["network"], "chain_id": oc["chain_id"], "market": oc["market"],
            "assets": oc["assets"], "amounts": oc["amounts"], "vault": oc.get("vault"), "version": version,
            "terms": terms, "signature": sig.hex(),
            "signer": signer[1], "digest": "0x" + digest.hex()}


# ---------------------------------------------------------------------------- withdrawals

def build_withdrawal(network: str, body: dict[str, Any], reader: Any = None, queued: bool = False) -> dict[str, Any]:
    """Part of a loan's collateral back to the borrower's saved address while the loan stays
    open. The loan's debt and collateral are read from the market contract, never taken from
    the request."""
    from app.onchain import rpc as R
    d = deployment(network)
    if d.get("chain") == "solana":
        return _build_solana_withdrawal(network, d, body)
    reader = reader or R
    loan_id = int(body.get("loan_id", -1))
    asset = lookup(d["assets"], str(body.get("asset") or ""))
    amount = int(str(body.get("amount") or 0))
    if loan_id < 0 or asset is None or amount <= 0:
        raise TermsError("loan_id, a listed asset and a positive amount are required")
    st = reader.loan_state(d["rpc"], d["market"], loan_id)
    if not st["open"]:
        raise TermsError("the loan is not open")
    assets, amounts = reader.collateral(d["rpc"], d["market"], loan_id)
    held = {a.lower(): q for a, q in zip(assets, amounts, strict=True)}
    have = held.get(asset["address"].lower(), 0)
    if amount > have:
        raise TermsError(f"the loan holds {have} of that asset; {amount} asked")
    after = []
    for a, q in zip(assets, amounts, strict=True):
        info = lookup(d["assets"], a)
        left = q - (amount if a.lower() == asset["address"].lower() else 0)
        if info is not None and left > 0:
            after.append({"symbol": info["symbol"], "market": info["market"], "quantity": left / 10 ** info["decimals"]})
    if not after:
        raise TermsError("withdrawing everything: repay the loan instead")
    lt = next(iter(d["loan_tokens"].values()))
    more: dict[str, Any] = {}
    if d.get("price_times"):
        o = _offer(d, st["offer_id"], reader)
        lt = _loan_token(d, o["loan_token"])
        left_in = [a for a in assets if lookup(d["assets"], a) is not None]
        more = {"ceilings": _ceilings(d, left_in, lt["address"], o["max_ltv_bps"], reader), "opened": list(st["opened"]),
                "levels": _levels_now(d, loan_id, reader), "withdrawals": st.get("withdrawals"),
                "chain_value": _chain_value(d, [(a, q - (amount if a.lower() == asset["address"].lower() else 0)) for a, q in
                                                zip(assets, amounts, strict=True) if lookup(d["assets"], a) is not None],
                                            lt["address"], int(lt["decimals"]), reader)}
    if int(d.get("version", 1)) >= 2 and body.get("signature"):
        owner = "0x" + reader.call(d["rpc"], st["owner_or_vault"], reader.selector("owner()"))[12:32].hex()
        more["by_owner"] = by_owner(d, network, "withdrawal", body, owner, reader, queued)
    markets = {h["market"] for h in after}
    return {"market": "US+CRYPTO" if len(markets) > 1 else markets.pop(), "holdings": after, "asked": _asked(body),
            "onchain": {**more, "network": network, "chain_id": d["chain_id"], "market": d["market"], "loan_id": loan_id,
                        "asset": asset["address"], "amount": str(amount), "debt": str(st["debt"]),
                        "loan_decimals": lt["decimals"], "version": int(d.get("version", 1))}}


def _build_solana_withdrawal(network: str, d: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """Solana: the loan, the vault's holdings and the debt read from the chain, never from the request."""
    import time as _t

    from app.onchain import solana as SOL
    owner, mint = str(body.get("owner") or ""), str(body.get("asset") or "")
    amount = int(str(body.get("amount") or 0))
    if mint not in d["assets"] or amount <= 0:
        raise TermsError("owner, a listed asset and a positive amount are required")
    try:
        vault = SOL.vault_address(d["vault_program"], owner)
    except (ValueError, IndexError) as exc:
        raise TermsError("owner must be a Solana wallet address") from exc
    loan_addr = SOL.find_program_address([b"loan", SOL.key(vault)], d["loan_program"])[0]
    raw = SOL.account_data(d["rpc"], loan_addr)
    if raw is None:
        raise TermsError("this vault has no open loan (withdraw from the vault directly)")
    loan = SOL.parse_loan(raw)
    held = SOL.holdings(d["rpc"], vault)
    have = (held.get(mint) or {}).get("amount", 0)
    if amount > have:
        raise TermsError(f"the vault holds {have} of that asset; {amount} asked")
    after, pairs = [], []
    for m in loan["collateral"]:
        h = held.get(m) or {"amount": 0, "decimals": 6, "account": SOL.associated_token_address(vault, m, SOL.TOKEN22)}
        left = h["amount"] - (amount if m == mint else 0)
        info = d["assets"].get(m)
        if info and left > 0:
            mult = SOL.multiplier(d["rpc"], m)
            after.append({"symbol": info["symbol"], "market": info["market"], "quantity": left * mult / 10 ** h["decimals"]})
        pairs.append((h["account"], SOL.price_account(d["loan_program"], m)))
    if not after:
        raise TermsError("withdrawing everything: repay the loan instead")
    lt = next(iter(d["loan_tokens"].values()))
    src = held[mint]
    markets = {h["market"] for h in after}
    return {"market": "US+CRYPTO" if len(markets) > 1 else markets.pop(), "holdings": after, "asked": _asked(body),
            "onchain": {"network": network, "chain": "solana", "owner": owner, "vault": vault, "loan": loan_addr, "asset": mint,
                        "amount": str(amount), "debt": str(SOL.debt_now(loan, _t.time())), "loan_decimals": lt["decimals"],
                        "source": src["account"], "token_program": src["token_program"], "decimals": src["decimals"],
                        "valuation": pairs, "call_bps": loan["levels"]["call_bps"]}}


def _sign_solana_withdrawal(oc: dict[str, Any], L: dict[str, Any]) -> dict[str, Any]:
    from app.onchain import solana as SOL
    sign = solana_signer()
    if sign is None:
        return {"outcome": "NO_SIGNER", "reason": "the Solana risk signer key is not available to this process"}
    d = deployment(oc["network"])
    w = {"program": d["loan_program"], "loan": oc["loan"], "mint": oc["asset"], "amount": int(oc["amount"]),
         "max_ltv_bps": min(L["max_ltv_bps"], int(oc["call_bps"]) - 1), "nonce": secrets.randbits(63),
         "deadline": int(time.time()) + TERMS_TTL}
    sig, pub = sign(SOL.withdrawal_digest(w))
    dest = SOL.associated_token_address(oc["owner"], oc["asset"], oc["token_program"])
    return {"outcome": "SIGNED", "chain": "solana", "network": oc["network"], "withdrawal": {**w, "nonce": str(w["nonce"])},
            "signature": SOL.b58encode(sig), "signer": SOL.b58encode(pub), "owner": oc["owner"], "destination": dest,
            "instructions": SOL.withdraw_instructions(d, w, sig, pub, oc["owner"], oc["vault"], oc["source"], dest,
                                                      oc["token_program"], int(oc["decimals"]), [tuple(x) for x in oc["valuation"]])}


def compute_withdrawal(req: dict[str, Any], levels_fn: Any) -> dict[str, Any]:
    """Approve when the debt is within what Lombard would lend today against what remains; sign
    that limit, which the contract re-checks after moving the tokens."""
    lv = levels_fn(req)
    if lv.get("status") != "LEVELS":
        return {"outcome": "UNSUPPORTED_DATA", "reason": lv.get("message") or lv.get("status"), "data": lv}
    oc = req["onchain"]
    L = levels_from(lv, oc.get("ceilings"))
    value_after = float(lv["collateral_value"])
    if apart := _disagree(value_after, oc):
        return {"outcome": "PRICES_DISAGREE", "reason": apart}
    debt = int(oc["debt"]) / 10 ** int(oc["loan_decimals"])
    limit = value_after * L["max_ltv_bps"] / BPS
    out: dict[str, Any] = {"value_after": value_after, "debt": debt, "limit_after": limit,
                           "ltv_after": debt / value_after if value_after else None, "max_ltv_bps": L["max_ltv_bps"],
                           "levels_after": {"call_bps": L["call_bps"], "liquidation_bps": L["liquidation_bps"],
                                            "target_bps": L["target_bps"]},
                           "explanation": lv.get("explanation_lines"), "as_of": req.get("as_of")}
    if debt > limit:
        return {**out, "outcome": "DECLINED",
                "reason": (f"after the withdrawal the debt ({debt:,.2f}) would exceed Lombard's limit for what remains "
                           f"({limit:,.2f}, {L['max_ltv_bps'] / 100:.2f}% of {value_after:,.2f}); withdraw less or "
                           "repay part of the loan first")}
    if oc.get("chain") == "solana":
        return {**out, **_sign_solana_withdrawal(oc, L)}
    signer = evm_signer()
    if signer is None:
        return {**out, "outcome": "NO_SIGNER", "reason": "the risk signer key is not available to this process"}
    if oc.get("levels") and L["call_bps"] < oc["levels"][0] - TIGHTER or oc.get("levels") and L["liquidation_bps"] < oc["levels"][1] - TIGHTER:
        # what stays behind needs an earlier margin call than the loan has: that must apply first
        # anyone could put the update to use, so only the owner is given it
        return {**out, "outcome": "LEVELS_FIRST", "network": oc["network"],
                **({"level_update": _sign_levels(oc, L, signer)} if oc.get("by_owner") else {}),
                "reason": ("what would remain needs tighter levels than this loan has; send the signed level update, and ask "
                           "again once it applies (after the loan's notice period)" if oc.get("by_owner") else
                           "what would remain needs tighter levels than this loan has; sign the request with the owner's wallet to be given them")}
    L["max_ltv_bps"] = min(L["max_ltv_bps"], oc["levels"][0] - 1) if oc.get("levels") else L["max_ltv_bps"]
    out["max_ltv_bps"] = L["max_ltv_bps"]
    nonce, deadline = secrets.randbits(63), int(time.time()) + TERMS_TTL
    digest = evm.withdrawal_digest(int(oc["chain_id"]), oc["market"], loan_id=int(oc["loan_id"]), asset=oc["asset"],
                                   amount=int(oc["amount"]), max_ltv_bps=L["max_ltv_bps"], nonce=nonce,
                                   deadline=deadline, version=int(oc.get("version", 1)), count=oc.get("withdrawals"))
    sig = signer[0](digest)
    return {**out, "outcome": "SIGNED", "network": oc["network"], "market": oc["market"],
            "withdrawal": {"loanId": int(oc["loan_id"]), "asset": oc["asset"], "amount": oc["amount"],
                           "maxLtvBps": L["max_ltv_bps"], "nonce": str(nonce), "deadline": deadline},
            "signature": sig.hex(), "signer": signer[1]}


# ---------------------------------------------------------------------------- the levels of an open loan

def _levels_now(d: dict[str, Any], loan_id: int, reader: Any) -> list[int]:
    raw = reader.call(d["rpc"], d["market"], reader.selector("levelsNow(uint256)") + evm.encode((loan_id, "uint256")))
    return [int.from_bytes(raw[32 * i:32 * i + 32], "big") for i in range(3)]


def _sign_levels(oc: dict[str, Any], L: dict[str, Any], signer: Any) -> dict[str, Any]:
    """Within LEVEL_RANGE of what the loan opened with, as the contract requires."""
    call, liq, target = (max(o - LEVEL_RANGE, min(o + LEVEL_RANGE, v)) for v, o in
                         zip((L["call_bps"], L["liquidation_bps"], L["target_bps"]), oc["opened"], strict=True))
    call = min(call, liq - 1)
    target = min(target, call - 1)
    nonce, deadline = secrets.randbits(63), int(time.time()) + TERMS_TTL
    digest = evm.level_update_digest(int(oc["chain_id"]), oc["market"], loan_id=int(oc["loan_id"]), levels=(call, liq, target),
                                     nonce=nonce, deadline=deadline, version=int(oc.get("version", 1)))
    return {"loanId": int(oc["loan_id"]), "levels": {"callBps": call, "liquidationBps": liq, "targetBps": target},
            "nonce": str(nonce), "deadline": deadline, "signature": signer[0](digest).hex(), "signer": signer[1]}


def build_levels(network: str, loan_id: int, reader: Any = None) -> dict[str, Any] | None:
    """An open loan's collateral as it is now, to see whether its levels still fit. None: nothing to look at."""
    from app.onchain import rpc as R
    d = deployment(network)
    reader = reader or R
    st = reader.loan_state(d["rpc"], d["market"], loan_id)
    if not st["open"] or not d.get("price_times"):
        return None
    assets, amounts = reader.collateral(d["rpc"], d["market"], loan_id)
    o = _offer(d, st["offer_id"], reader)
    lt = _loan_token(d, o["loan_token"])
    held = [(a, q, _chain_worth(d, a, q, lt["address"], reader, last=True), lookup(d["assets"], a)) for a, q in zip(assets, amounts, strict=True) if q > 0]
    total = sum(w for _, _, w, _ in held)
    holdings, known, left_out = [], [], []
    for a, q, w, info in held:
        # a crumb anyone can add must not stop the check of the rest: neither dust, nor something the engine has no data for
        if info is None or w * DUST <= total or not _in_the_datasets(info["market"], info["symbol"]):
            left_out.append({"asset": a, "symbol": (info or {}).get("symbol"), "part": round(w / total, 4) if total else 0.0})
            continue
        known.append((a, q))
        holdings.append({"symbol": info["symbol"], "market": info["market"], "quantity": q / 10 ** info["decimals"]})
    if not holdings:
        return None
    markets = {h["market"] for h in holdings}
    return {"market": "US+CRYPTO" if len(markets) > 1 else markets.pop(), "holdings": holdings, "asked": {"loan_id": loan_id},
            "onchain": {"network": network, "chain_id": d["chain_id"], "market": d["market"], "loan_id": loan_id,
                        "version": int(d.get("version", 1)), "opened": list(st["opened"]), "levels": _levels_now(d, loan_id, reader),
                        "pending": st.get("pending"),
                        "left_out": left_out, "worths": [_chain_worth(d, a, q, lt["address"], reader) / 10 ** int(lt["decimals"]) for a, q in known], "chain_value": _chain_value(d, known, lt["address"], int(lt["decimals"]), reader),
                        "ceilings": _ceilings(d, [a for a, _ in known], o["loan_token"], 0, reader)}}


def compute_levels(req: dict[str, Any], levels_fn: Any) -> dict[str, Any]:
    """Signs the levels the engine gives for the collateral today, if they differ enough from the loan's."""
    lv = levels_fn(req)
    if lv.get("status") != "LEVELS":
        return {"outcome": "UNSUPPORTED_DATA", "reason": lv.get("message") or lv.get("status")}
    oc = req["onchain"]
    if "chain_value" in oc and not oc["chain_value"]:        # terms and withdrawals then are refused by the contract; this isn't
        return {"outcome": "PRICES_DISAGREE", "reason": "an asset has no price on the network at the moment"}
    if lv.get("collateral_value") and (apart := _disagree(float(lv["collateral_value"]), oc)):
        return {"outcome": "PRICES_DISAGREE", "reason": apart}
    L = levels_from(lv, oc["ceilings"])
    want = [L["call_bps"], L["liquidation_bps"], L["target_bps"]]
    # tighter ones that wait are what the loan will have: they are compared too. Until their date nothing tighter still
    # can follow them, only something looser.
    then = oc.get("pending") or oc["levels"]
    if then != oc["levels"]:
        want = [max(a, b) for a, b in zip(want, then, strict=True)]
        L = {**L, "call_bps": want[0], "liquidation_bps": want[1], "target_bps": want[2]}
    out = {"network": oc["network"], "loan_id": oc["loan_id"], "levels_now": oc["levels"], "levels_wanted": want, "as_of": req.get("as_of")}
    if all(abs(a - b) <= TIGHTER for a, b in zip(want, then, strict=True)):
        return {**out, "outcome": "UNCHANGED"}
    signer = evm_signer()
    if signer is None:
        return {**out, "outcome": "NO_SIGNER", "reason": "the risk signer key is not available to this process"}
    return {**out, "outcome": "SIGNED", "level_update": _sign_levels(oc, L, signer)}
