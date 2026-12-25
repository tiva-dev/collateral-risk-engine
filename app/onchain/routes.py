"""Lombard Markets API (11 Dec 2026): a borrower's wallet asks for signed terms, Lombard's risk
engine prices the portfolio on the job runner and the risk signer signs; the wallet then submits
the terms to LombardMarket. No API key: on test networks only invited wallets get terms (KYC
before real money)."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.onchain import (
    bridges,
    defi,
    evm,
    lender,
    lenders,
    rpc,
    screening,
    solana,
    terms,
    wallet,
)
from app.onchain.deployments import DEPLOYMENTS, MARKETS_POLICY, MARKETS_TENANT
from app.platform.context import Principal, reset_principal, set_principal
from app.platform.db import current_connection

PRINCIPAL = Principal(tenant_id=MARKETS_TENANT, role="system", key_id="markets-api", tenant_kind="internal")


MAX_FOR_ONE = 3                  # and how many of them about one borrower or loan
MAX_WAITING = 40                 # jobs Lombard Markets may have waiting at once
_asked: dict[str, tuple[str, float]] = {}


class TermsIn(BaseModel):
    borrower: str = Field(..., min_length=32, max_length=44)   # EVM 0x… (checked) or a Solana address
    offer_id: int = Field(0, ge=0)
    offer: str | None = Field(None, max_length=44)              # Solana: the offer account
    receiver: str | None = Field(None, max_length=44)           # Solana: the token account the loan is paid to
    refinance_from: dict[str, Any] | None = None                 # EVM: {morpho, params}: count the vault's Morpho collateral
    assets: list[str] = Field(..., min_length=1, max_length=16)
    amounts: list[str] = Field(default_factory=list, max_length=16)   # vault markets read the vault instead
    amount: str = Field(..., min_length=1, max_length=40)
    loan_token: str | None = None
    signature: str | None = Field(None, max_length=2_000)        # the borrower's, over app.onchain.asked.message
    issued_at: int | None = None


class RepayIn(BaseModel):
    loan_id: int = Field(..., ge=0)
    amount: float = Field(..., gt=0)


class SavedAddressIn(BaseModel):
    address: str = Field(..., min_length=42, max_length=42)
    allowed: bool = True


class BridgeIn(BaseModel):
    src: str = Field(..., max_length=20)
    dst: str = Field(..., max_length=20)
    amount: str = Field(..., min_length=1, max_length=30)       # smallest units (6 decimals for USDC and USDT)
    sender: str = Field(..., max_length=44)
    recipient: str = Field(..., max_length=44)
    fast: bool = False                                           # CCTP: fast transfer (Circle's fee) or standard


class LenderSettingsIn(BaseModel):
    sanctions_screening: bool
    issued_at: int
    signature: str = Field(..., max_length=140)


class LenderTxIn(BaseModel):
    action: str = Field(..., max_length=40)
    params: dict[str, Any] = Field(default_factory=dict)


class MoveIn(BaseModel):
    owner: str = Field(..., min_length=32, max_length=44)       # the connected wallet (EVM 0x… or Solana)
    asset: str = Field(..., min_length=32, max_length=44)       # token address or mint
    amount_raw: str = Field(..., min_length=1, max_length=40)   # smallest units


class SolanaRepayIn(BaseModel):
    owner: str = Field(..., min_length=32, max_length=44)
    amount: float = Field(..., gt=0)


class VaultSendIn(BaseModel):
    to_network: str = Field(..., max_length=40)
    amount_raw: str = Field(..., min_length=1, max_length=40)   # USDC smallest units
    recipient: str | None = Field(None, min_length=42, max_length=42)   # default: the vault's own address there
    fast: bool = False


class DepositIn(BaseModel):
    origin: str = Field(..., max_length=20)                     # bitcoin, solana, tron...
    origin_symbol: str = Field(..., max_length=20)              # BTC, SOL, USDT...
    origin_contract: str | None = Field(None, max_length=64)    # a token on the origin network (USDT on Tron)
    amount_raw: str = Field(..., min_length=1, max_length=40)
    to_network: str = Field(..., max_length=20)                 # the main network the vault receives on
    to_token: str = Field(..., min_length=42, max_length=42)     # what the vault receives (cbBTC, USDC...)
    refund_to: str = Field(..., min_length=20, max_length=100)   # on the origin network


class StockBorrowIn(BaseModel):
    collateral_token: str = Field(..., min_length=42, max_length=42)
    collateral_raw: str = Field(..., min_length=1, max_length=40)
    borrow_raw: str = Field(..., min_length=1, max_length=40)
    receiver: str | None = Field(None, min_length=42, max_length=42)    # a saved address; default the owner
    market: dict[str, Any] | None = None                                 # a row from /stocks/{symbol}/markets


class VaultActionIn(BaseModel):
    action: str = Field(..., max_length=30)
    params: dict[str, Any] = Field(default_factory=dict)


class WithdrawalIn(BaseModel):
    loan_id: int = Field(0, ge=0)                                # EVM: the loan
    owner: str | None = Field(None, max_length=44)              # Solana: the vault's owner
    asset: str = Field(..., min_length=32, max_length=44)
    amount: str = Field(..., min_length=1, max_length=40)
    signature: str | None = Field(None, max_length=2_000)        # the owner's, over app.onchain.asked.message
    issued_at: int | None = None


def _epoch(t: Any) -> float:
    from datetime import datetime
    if isinstance(t, (int, float)):
        return float(t)
    if isinstance(t, datetime):
        return t.timestamp()
    return datetime.fromisoformat(str(t)).timestamp()


def build_markets_router(platform: Any) -> APIRouter:
    r = APIRouter(prefix="/markets/v1", tags=["markets"])

    def _tenant() -> None:
        from app.platform.keys import create_tenant
        with platform.db.transaction("*") as conn:
            if conn.fetchone("SELECT tenant_id FROM tenants WHERE tenant_id=%s", (MARKETS_TENANT,)) is None:
                create_tenant(conn, MARKETS_TENANT, "Lombard Markets", "internal")

    @r.get("/deployments")
    def deployments() -> dict[str, Any]:
        keep = ("chain", "chain_id", "test_network", "market", "factory", "vault_program", "loan_program", "offers",
                "loan_tokens", "assets")
        return {"deployments": {k: {x: v[x] for x in keep if x in v} for k, v in DEPLOYMENTS.items()},
                "test_networks_only": True}

    @r.get("/networks")
    def networks() -> dict[str, Any]:
        """Where a borrower's vault lives: every EVM test network with Lombard's vault contracts (one
        vault address on all of them) and Solana, with what a wallet needs to add the network."""
        from app.onchain.deployments import NETWORK_LABELS
        out = []
        for k, d in DEPLOYMENTS.items():
            if not (d.get("factory") or d.get("chain") == "solana"):
                continue
            lab = NETWORK_LABELS.get(k, {})
            if lab.get("superseded"):
                continue
            out.append({"key": k, "family": "solana" if d.get("chain") == "solana" else "evm", "chain_id": d.get("chain_id"),
                        "label": lab.get("label", k), "mark": lab.get("mark", k.split("-")[0]), "gas": lab.get("gas"),
                        "rpc": d.get("rpc") if d.get("chain") != "solana" else None, "explorer": lab.get("explorer"),
                        "factory": d.get("factory"), "order": lab.get("order", 50),
                        "vault_v2": bool(d.get("vault_impl")), "cctp": d.get("cctp_domain") is not None and bool(d.get("cctp_adapter")),
                        "native_counts": bool(d.get("wrapped_native"))})
        out.sort(key=lambda x: (x["family"] == "solana", x["order"], x["label"]))
        return {"networks": out, "test_networks_only": True}

    def _room(kind: str, network: str, req: dict[str, Any]) -> None:
        """Anyone may ask, without a key. A few questions about one borrower or loan wait at once, and so many in all;
        those the owner signed are counted apart, so that strangers' can't keep an owner out."""
        def who(r: dict[str, Any]) -> tuple[Any, ...]:
            oc = r.get("onchain") or {}
            return oc.get("network"), str(oc.get("borrower") or oc.get("owner") or oc.get("loan_id")).lower()
        rows = current_connection().fetchall("SELECT kind, request FROM product_jobs WHERE tenant_id=%s AND status='queued'", (MARKETS_TENANT,))
        waiting = [(r["kind"], json.loads(r["request"]) if isinstance(r["request"], str) else r["request"]) for r in rows]
        signed = bool((req.get("onchain") or {}).get("by_owner"))
        alike = [(k, r) for k, r in waiting if k != "markets_levels" and bool((r.get("onchain") or {}).get("by_owner")) == signed]
        if len(alike) >= MAX_WAITING or sum(k == kind and who(r) == who(req) for k, r in alike) >= MAX_FOR_ONE:
            raise HTTPException(429, "many requests are being worked on; try again in a minute"
                                + ("" if signed else ", or sign this one with the owner's wallet"), headers={"Retry-After": "60"})

    def _queue(kind: str, network: str, req: dict[str, Any], poll: str) -> dict[str, Any]:
        from app.product import service as S
        _tenant()
        token = set_principal(PRINCIPAL)
        try:
            with platform.db.transaction(MARKETS_TENANT):
                req = {**req, "policy": MARKETS_POLICY, "as_of": S.clock(req["market"]).isoformat()}
                # anyone may ask, without a key: the same question gets the same job, and only so many wait
                same = {k: v for k, v in req.items() if k != "asked"}
                fp = hashlib.sha256(json.dumps([kind, same], sort_keys=True, default=str).encode()).hexdigest()
                if (known := _asked.get(fp)) and time.time() - known[1] < 60:
                    return {"job_id": known[0], "status": "queued", "poll": f"/markets/v1/{poll}/{network}/{known[0]}"}
                _room(kind, network, req)
                job = S.create_job(kind, None, req)
                current_connection().after_commit(lambda: _asked.__setitem__(fp, (job["job_id"], time.time())))      # not a job that was undone
                for k in [k for k, (_, at) in _asked.items() if time.time() - at > 60]:
                    del _asked[k]
                st = platform.settings
                if st.gcp_project:
                    from app.platform import gcp
                    try:
                        gcp.run_job(st.gcp_project, st.gcp_region, "cri-product", None)
                    except Exception as exc:  # noqa: BLE001 - the recurring sweep runs it
                        job["execution"] = f"not started: {type(exc).__name__}"
            return {"job_id": job["job_id"], "status": "queued", "poll": f"/markets/v1/{poll}/{network}/{job['job_id']}"}
        finally:
            reset_principal(token)

    def _result(kind: str, network: str, job_id: str) -> dict[str, Any]:
        from app.product import service as S
        token = set_principal(PRINCIPAL)
        try:
            with platform.db.transaction(MARKETS_TENANT):
                try:
                    j = S.get_job(job_id)
                except S.ProductError as exc:
                    raise HTTPException(exc.status, str(exc)) from exc
            if j["kind"] != kind or (j["request"].get("onchain") or {}).get("network") != network:
                raise HTTPException(404, "not found")
            return {"job_id": job_id, "status": j["status"], "error": j.get("error"), "result": j.get("result")}
        finally:
            reset_principal(token)

    def _settings(network: str, lender: str) -> dict[str, Any]:
        _tenant()
        with platform.db.transaction(MARKETS_TENANT) as conn:
            return screening.load(conn, network, lender)

    def _offer_lender(d: dict[str, Any], oc: dict[str, Any]) -> str | None:
        if d.get("chain") == "solana":
            return next((o["lender"] for o in solana.offers(d) if o["offer"] == oc.get("offer")), None)
        o = rpc.call(d["rpc"], d["market"], rpc.selector("offer(uint64)") + evm.encode((int(oc["offer_id"]), "uint64")))
        return "0x" + o[12:32].hex() if len(o) >= 32 else None

    @r.post("/terms/{network}", status_code=202)
    def request_terms(network: str, body: TermsIn) -> dict[str, Any]:
        try:
            req = terms.build_request(network, body.model_dump())
            d = _chain(network)
            lender = _offer_lender(d, req["onchain"])
        except (KeyError, ValueError) as exc:
            raise HTTPException(422, str(exc).strip("'")) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(503, f"could not read the vault from the network: {type(exc).__name__}: {str(exc)[:200]}") from exc
        if lender:
            reason = screening.check(req["onchain"]["borrower"], _settings(network, lender)["sanctions_screening"])
            if reason:
                raise HTTPException(403, reason)
        return _queue("markets_terms", network, req, "terms")

    def _mainnet_routes() -> None:
        import os
        if os.environ.get("CRI_MARKETS_MAINNET_ROUTES") != "true":
            raise HTTPException(403, "moving dollars between main networks opens with Lombard Markets' launch "
                                     "(after the security audit and the legal view)")

    @r.post("/bridges/cctp")
    def bridge_cctp(body: BridgeIn) -> dict[str, Any]:
        """USDC between chains with Circle's CCTP: the wallet approves and burns; after Circle's
        attestation, GET /bridges/cctp/{src}/{tx_hash} gives the receive transaction."""
        _mainnet_routes()
        try:
            fee = _read(bridges.cctp_fee, body.src, body.dst, body.fast)
            return {"route": "CCTP", "fee_bps": fee["bps"], "finality": "fast" if body.fast else "standard",
                    "transactions": bridges.cctp_burn_txs(body.src, body.dst, int(body.amount), body.recipient, body.fast, fee["bps"])}
        except (KeyError, ValueError) as exc:
            raise HTTPException(422, f"CCTP: {exc}") from exc

    @r.get("/bridges/cctp/{src}/{tx_hash}")
    def bridge_cctp_receive(src: str, tx_hash: str) -> dict[str, Any]:
        _mainnet_routes()
        if src not in bridges.CCTP_DOMAIN or len(tx_hash) != 66:
            raise HTTPException(422, "a CCTP chain and a transaction hash")
        att = _read(bridges.cctp_attestation, src, tx_hash)
        if att is None:
            return {"status": "pending", "note": "Circle has not attested yet: standard transfers wait for finality"}
        return {"status": "ready", "transaction": bridges.cctp_receive_tx(att["message"], att["attestation"])}

    @r.post("/bridges/usdt0")
    def bridge_usdt0(body: BridgeIn) -> dict[str, Any]:
        """USDT between chains with USDT0 (on Ethereum: Tether's USDT, locked by USDT0's adapter)."""
        _mainnet_routes()
        try:
            return {"route": "USDT0", "transactions": _read(bridges.usdt0_send, body.src, body.dst,
                                                            int(body.amount), body.sender, body.recipient)}
        except (KeyError, ValueError) as exc:
            raise HTTPException(422, f"USDT0: {exc}") from exc

    @r.get("/lenders/{network}/{lender}/settings")
    def lender_settings(network: str, lender: str) -> dict[str, Any]:
        _chain(network)
        return {"network": network, "lender": lender, **_settings(network, lender),
                "message_to_sign": screening.settings_message(network, lender, True, 0).rsplit("\n", 1)[0] + "\nIssued at: <unix seconds>",
                "source": "Chainalysis sanctions oracle on Ethereum"}

    @r.post("/lenders/{network}/{lender}/settings")
    def set_lender_settings(network: str, lender: str, body: LenderSettingsIn) -> dict[str, Any]:
        """Screening on or off for one lender, with the lender's signature (or its vault owner's)."""
        d = _chain(network)
        if d.get("chain") == "solana":
            raise HTTPException(422, "lender settings: EVM networks for now (Solana borrowers can't be screened on-chain)")

        def owner_of(a: str) -> str | None:
            try:
                o = rpc.call(d["rpc"], a, rpc.selector("owner()"))
                return "0x" + o[12:32].hex() if len(o) >= 32 else None
            except (OSError, RuntimeError):
                return None
        try:
            signer = screening.verify(network, lender, body.sanctions_screening, body.issued_at, body.signature, owner_of)
        except screening.ScreeningError as exc:
            raise HTTPException(403, str(exc)) from exc
        _tenant()
        msg = screening.settings_message(network, lender, body.sanctions_screening, body.issued_at)
        with platform.db.transaction(MARKETS_TENANT) as conn:
            try:
                screening.save(conn, MARKETS_TENANT, network, lender, body.sanctions_screening, signer, msg, body.signature)
            except screening.ScreeningError as exc:
                raise HTTPException(409, str(exc)) from exc
            from app.platform.audit import append_audit
            append_audit("markets_lender_settings_changed", {"network": network, "lender": lender.lower(),
                                                             "sanctions_screening": body.sanctions_screening},
                         tenant_id=MARKETS_TENANT, actor=signer)
        return {"network": network, "lender": lender, **_settings(network, lender)}

    @r.get("/terms/{network}/{job_id}")
    def get_terms(network: str, job_id: str, receiver: str | None = None) -> dict[str, Any]:
        """Signed vault terms come with the borrow transaction for the wallet to send; the loan is
        paid to ``receiver`` (an exchange deposit address, say), or to the borrower."""
        out = _result("markets_terms", network, job_id)
        res = out.get("result") or {}
        if res.get("outcome") == "SIGNED" and res.get("chain") == "solana":
            # the whole transaction, with a fresh blockhash: the wallet only signs and sends it
            from app.onchain import solana as SOL
            d = _chain(network)
            SOL.only_ours(d, res["instructions"])
            out["transaction"] = _read(SOL.unsigned_transaction, d["rpc"], res["terms"]["borrower"], res["instructions"])
            return out
        if res.get("outcome") == "SIGNED" and int(res.get("version") or 1) >= 2:
            to = receiver or res["terms"]["borrower"]
            if len(to) != 42 or not to.startswith("0x"):
                raise HTTPException(422, "receiver must be an address")
            out["borrow_tx"] = wallet.borrow_tx(res, to)
        return out

    # ------------------------------------------------------------------ the borrower's wallet

    cache: dict[tuple[str, str], tuple[float, Any]] = {}

    def _chain(network: str) -> dict[str, Any]:
        d = DEPLOYMENTS.get(network)
        if d is None:
            raise HTTPException(404, f"not deployed on {network}")
        return {**d, "name": network}

    def _read(fn: Any, *args: Any) -> Any:
        try:
            return fn(*args)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(503, f"could not read the network: {str(exc)[:200]}") from exc

    @r.get("/offers/{network}")
    def offers(network: str) -> dict[str, Any]:
        """Open lender offers, read from the market contract (cached 30 seconds)."""
        d = _chain(network)
        hit = cache.get(("offers", network))
        if d.get("chain") == "solana":
            from app.onchain import solana as SOL
            if hit and time.time() - hit[0] < 30:
                return hit[1]
            sol = {"network": network, "loan_program": d["loan_program"],
                   "offers": [{**o, "lender_profile": lenders.profile(o["lender"])} for o in _read(SOL.offers, d) if o["open"]]}
            cache[("offers", network)] = (time.time(), sol)
            return sol
        if hit and time.time() - hit[0] < 30:
            return hit[1]
        out = {"network": network, "market": d["market"],
               "offers": [{**o, "lender_profile": lenders.profile(o["lender"])} for o in _read(wallet.offers, d) if o["open"]]}
        cache[("offers", network)] = (time.time(), out)
        return out

    def _own_vault(d: dict[str, Any], owner: str) -> dict[str, Any]:
        v: dict[str, Any] = _read(wallet.vault, d, owner)
        if v.get("transferred_to"):
            raise HTTPException(409, "this vault was transferred to another owner: do not send anything to its address")
        return v

    @r.get("/vaults/{network}/{owner}")
    def vault(network: str, owner: str) -> dict[str, Any]:
        """A borrower's vault: address (the same before it exists), holdings at Lombard's prices,
        open loan, and the transaction that creates it if it does not exist yet."""
        d = _chain(network)
        if d.get("chain") == "solana":
            from app.onchain import solana as SOL
            try:
                v = SOL.vault_address(d["vault_program"], owner)
                held = _read(SOL.holdings, d["rpc"], v)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            loan_addr = SOL.find_program_address([b"loan", SOL.key(v)], d["loan_program"])[0]
            raw = _read(SOL.account_data, d["rpc"], loan_addr)
            loan = None
            if raw:
                lo = SOL.parse_loan(raw)
                dec = int(next(iter(d["loan_tokens"].values()))["decimals"])
                loan = {"loan": loan_addr, "debt": SOL.debt_now(lo, time.time()) / 10**dec, "levels": lo["levels"],
                        "margin_call_deadline": lo["call_deadline"] or None, "maturity": lo["maturity"], "collateral": lo["collateral"]}
            px = _prices()
            hs = []
            for m, h_ in held.items():
                sym = (d["assets"].get(m) or {}).get("symbol")
                q = h_["amount"] / 10 ** h_["decimals"]
                each = _sol_price(d, m)          # Lombard's on-chain price for this mint, per base unit
                value = (h_["amount"] * each if each is not None else (q * px[sym] if sym in px else None))
                hs.append({"mint": m, "symbol": sym, "amount": q, "decimals": h_["decimals"], "amount_raw": str(h_["amount"]),
                           "listed": m in d["assets"], "value": round(value, 2) if value is not None else None})
            return {"owner": owner, "vault": v, "network": network, "chain": "solana", "loan": loan,
                    "holdings": hs, "value": round(sum(x["value"] or 0 for x in hs), 2)}
        if "factory" not in d:
            raise HTTPException(404, f"{network} has no vaults (use the vault version)")
        if len(owner) != 42 or not owner.startswith("0x"):
            raise HTTPException(422, "owner must be an address")
        return _read(wallet.vault, d, owner)

    def _prices() -> dict[str, float]:
        """Lombard's price per whole unit by symbol, from the EVM test network's oracles (cached a minute);
        the Solana test assets carry the same symbols."""
        hit = cache.get(("prices", ""))
        if hit and time.time() - hit[0] < 60:
            return dict(hit[1])
        out: dict[str, float] = {}
        for d in DEPLOYMENTS.values():
            if d.get("chain") == "solana" or "factory" not in d:
                continue
            try:
                for a in wallet.assets(d):
                    if a["price"]:
                        out.setdefault(a["symbol"], a["price"])
            except (RuntimeError, OSError):
                continue
        cache[("prices", "")] = (time.time(), out)
        return out

    def _sol_price(d: dict[str, Any], mint: str) -> float | None:
        """Dollars per base unit of a Solana asset from Lombard's price account (cached a minute)."""
        from app.onchain import solana as SOL
        if mint not in (d.get("assets") or {}):
            return None
        hit = cache.get(("solpx", mint))
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        try:
            raw = SOL.account_data(d["rpc"], SOL.price_account(d["loan_program"], mint))
            loan_dec = int(next(iter(d["loan_tokens"].values()))["decimals"])
            out = (SOL.parse_price(raw)[0] / 10**18 / 10**loan_dec) if raw else None
        except (OSError, RuntimeError, ValueError):
            out = None
        cache[("solpx", mint)] = (time.time(), out)
        return out

    @r.get("/assets/{network}")
    def listed_assets(network: str) -> dict[str, Any]:
        """The assets Lombard lists on a network, with Lombard's price per whole unit."""
        d = _chain(network)
        px = _prices()
        if d.get("chain") == "solana":
            items = []
            for m, i in d["assets"].items():
                dec = (i or {}).get("decimals")
                each = _sol_price(d, m)
                items.append({"symbol": (i or {}).get("symbol"), "mint": m, "decimals": dec,
                              "price": each * 10 ** int(dec) if each is not None and dec is not None else px.get((i or {}).get("symbol") or "")})
        else:
            items = [{"symbol": i["symbol"], "token": t, "decimals": int(i.get("decimals", 18)), "price": px.get(i["symbol"])}
                     for t, i in d["assets"].items()]
        return {"network": network, "chain": d.get("chain", "evm"), "chain_id": d.get("chain_id"), "assets": items}

    @r.get("/wallet/{network}/{address}")
    def wallet_holdings(network: str, address: str) -> dict[str, Any]:
        """What a connected wallet holds of the listed assets, ready to move into the vault."""
        d = _chain(network)
        if d.get("chain") == "solana":
            from app.onchain import solana as SOL
            try:
                held = _read(SOL.holdings, d["rpc"], address)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return {"network": network, "holdings": [
                {"symbol": d["assets"][m].get("symbol"), "mint": m, "decimals": h["decimals"], "amount": h["amount"] / 10 ** h["decimals"],
                 "amount_raw": str(h["amount"])} for m, h in held.items() if m in d["assets"] and h["amount"] > 0]}
        if len(address) != 42 or not address.startswith("0x"):
            raise HTTPException(422, "address must be an EVM address")
        return {"network": network, "holdings": _read(wallet.wallet_balances, d, address)}

    @r.post("/move/{network}")
    def move_to_vault(network: str, body: MoveIn) -> dict[str, Any]:
        """The transaction that moves a listed asset from the connected wallet into its owner's vault
        (unsigned: the wallet signs it). Only listed assets, only to the owner's own vault."""
        d = _chain(network)
        if d.get("chain") == "solana":
            from app.onchain import solana as SOL
            if body.asset not in d["assets"]:
                raise HTTPException(422, "Lombard does not list this asset here")
            try:
                v = SOL.vault_address(d["vault_program"], body.owner)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            src = _read(SOL.holdings, d["rpc"], body.owner).get(body.asset)
            if not src or src["amount"] < int(body.amount_raw):
                raise HTTPException(422, "the wallet does not hold that much")
            ix = SOL.move_instructions(body.owner, v, body.asset, int(body.amount_raw), src["decimals"], src["token_program"], src["account"])
            return {"network": network, "vault": v, "transaction": _read(SOL.unsigned_transaction, d["rpc"], body.owner, ix)}
        if "factory" not in d:
            raise HTTPException(404, f"{network} has no vaults")
        info = next((i for t, i in d["assets"].items() if t.lower() == body.asset.lower()), None)
        if info is None or not body.owner.startswith("0x") or len(body.owner) != 42:
            raise HTTPException(422, "Lombard does not list this asset here, or the owner is not an EVM address")
        v = _read(rpc.vault_of, d["rpc"], d["factory"], body.owner)
        token = next(t for t in d["assets"] if t.lower() == body.asset.lower())
        return {"network": network, "vault": v, "transaction": wallet.move_tx(token, v, int(body.amount_raw), info["symbol"])}

    def _lombard_views() -> dict[str, Any]:
        """The latest Lombard view of DeFi collateral (a markets_view job); queues a fresh one when
        the latest is more than a day old or missing. Never blocks the feed."""
        from app.platform.db import current_connection
        from app.product import service as S
        hit = cache.get(("views", ""))
        if hit and time.time() - hit[0] < 600:
            return dict(hit[1])
        views: dict[str, Any] = {}
        try:
            _tenant()
            token = set_principal(PRINCIPAL)
            try:
                with platform.db.transaction(MARKETS_TENANT):
                    p = S.require_principal()
                    row = current_connection().fetchone(
                        "SELECT job_id, status, result, created_at FROM product_jobs WHERE tenant_id=%s AND kind='markets_view' "
                        "ORDER BY created_at DESC LIMIT 1", (p.tenant_id,))
                    res = (S._load(row["result"]) or {}) if row and row.get("result") else {}
                    views = res.get("views") or {}
                    stale = row is None or (time.time() - _epoch(row["created_at"]) > 86_400) \
                        or (row["status"] == "succeeded" and "as_of_by_market" not in res) \
                        or (not any(x.get("status") == "assessed" for x in views.values())
                            and time.time() - _epoch(row["created_at"]) > 3600)    # nothing assessed: retry hourly
                    if stale:
                        items = defi.view_items()
                        if items:
                            # each collateral on its own market's date (crypto trades at weekends)
                            dates = {m: S.clock(m).isoformat() for m in sorted({it["market"] for it in items})}
                            # each collateral's ingested sessions since the examined dataset, by its own
                            # market (the crypto BTC is not the US bitcoin trust), bound into the request
                            from app.product import datasources
                            sup = {}
                            for it in items:
                                rows = datasources.supplement_rows(current_connection(), it["market"], it["symbol"],
                                                                   dates[it["market"]])
                                if rows:
                                    sup[it["key"]] = rows
                            # the hour makes a retry a new job (identical requests return the existing job)
                            _queue("markets_view", "defi", {"market": "US", "holdings": [], "items": items,
                                                            "as_of_by_market": dates, "supplements": sup,
                                                            "hour": int(time.time() // 3600)}, "defi-views")
            finally:
                reset_principal(token)
        except Exception as exc:  # noqa: BLE001 - the feed still works without Lombard's view
            views = {"_error": str(exc)[:200]}
        # an empty view (first job still running, or an error) is retried after a minute, not ten
        cache[("views", "")] = (time.time() - (540 if not any(not k.startswith("_") for k in views) else 0), views)
        return {k: v for k, v in views.items() if not k.startswith("_")}

    @r.get("/defi/views")
    def defi_views() -> dict[str, Any]:
        """Where Lombard's view of DeFi collateral stands: the latest job, when, and each collateral's outcome."""
        from app.platform.db import current_connection
        from app.product import service as S
        _tenant()
        token = set_principal(PRINCIPAL)
        try:
            with platform.db.transaction(MARKETS_TENANT):
                p = S.require_principal()
                rows = current_connection().fetchall(
                    "SELECT job_id, status, error, result, created_at FROM product_jobs WHERE tenant_id=%s AND kind='markets_view' "
                    "ORDER BY created_at DESC LIMIT 3", (p.tenant_id,))
        finally:
            reset_principal(token)
        out = []
        for row in rows:
            res = S._load(row.get("result")) or {}
            v = res.get("views") or {}
            out.append({"job_id": row["job_id"], "status": row["status"], "created_at": str(row["created_at"]),
                        "error": (row.get("error") or "")[:300] or None, "as_of": res.get("as_of"),
                        "assessed": sorted(k for k, x in v.items() if x.get("status") == "assessed"),
                        "as_of_by_market": res.get("as_of_by_market"),
                        "not_assessed": {k: x.get("status") for k, x in v.items() if x.get("status") != "assessed"},
                        "detail": {k: x.get("detail") for k, x in v.items() if x.get("detail") and k.startswith("CRYPTO:")}})
        return {"jobs": out}

    @r.get("/defi/markets")
    def defi_markets(collateral: str = "", loan: str | None = None, limit: int = 100, sort: str = "relevant") -> dict[str, Any]:
        """Aave and Morpho markets that lend against these assets (comma-separated symbols; any
        issuer's version of a stock counts): dollar loans with money available first, or
        ``sort=cheapest``. Lombard's own view beside each where it covers the collateral."""
        syms = [x for x in collateral.split(",") if x.strip()][:20]
        out = defi.markets(syms, loan, max(1, min(limit, 500)), views=_lombard_views(),
                           sort="cheapest" if sort == "cheapest" else "relevant")
        opened = _lombard_opened_rows({s.strip().upper() for s in syms})
        out["markets"] = opened + out["markets"]
        out["lombard_opened"] = len(opened)
        return out

    def _lombard_opened_rows(want: set[str]) -> list[dict[str, Any]]:
        """The Morpho markets Lombard opened for tokenized stocks, as rows like Aave's and Morpho's own."""
        rows = []
        for key, d in DEPLOYMENTS.items():
            for m in d.get("stock_markets_opened") or []:
                if want and m["symbol"] not in want:
                    continue
                rows.append({"protocol": "Morpho", "kind": "variable rate", "opened_by_lombard": True, "network": key,
                             "chain_id": d.get("chain_id"), "chain": d.get("label", key), "test": bool(d.get("test_network")),
                             "market": f"{key}:{m['collateral_token']}", "collateral": m.get("token_symbol") or m["symbol"],
                             "collateral_address": m["collateral_token"], "loan": m.get("loan", "tUSD"),
                             "loan_address": m["loan_address"], "max_ltv": m.get("max_ltv"), "liquidation_ltv": m.get("liquidation_ltv"),
                             "borrow_apy": m.get("borrow_apy", 0.08), "available_usd": None, "borrowed_usd": None,
                             "morpho": m["morpho"], "params": m["params"],
                             "lombard_view": "Lombard opened this market for the stock and prices it"})
        return rows

    @r.get("/icons/{kind}/{a}")
    @r.get("/icons/{kind}/{a}/{b}")
    def icon_image(kind: str, a: str, b: str = "") -> Any:
        """An official mark (protocol, network or token), served from Lombard's own address."""
        from fastapi.responses import Response

        from app.onchain import icons
        body, ctype = icons.icon(kind, a, b)
        if not body:
            raise HTTPException(404, "no icon")
        return Response(body, media_type=ctype, headers={"Cache-Control": "public, max-age=86400",
                                                         "X-Content-Type-Options": "nosniff",
                                                         "Content-Security-Policy": "default-src 'none'"})

    @r.get("/defi/borrow-requests")
    def defi_borrow_requests() -> dict[str, Any]:
        """DeFi borrowers' open requests (Morpho Midnight order books)."""
        return defi.borrow_requests()

    # ------------------------------------------------------------------ the institution's wallet

    @r.get("/lenders/{network}/{address}")
    def lender_view(network: str, address: str) -> dict[str, Any]:
        """An institution's offers, the requests waiting on them, its loans and its liquidity vault."""
        d = _chain(network)
        if d.get("chain") == "solana" or "factory" not in d:
            raise HTTPException(404, "lender view: vault markets on EVM networks")
        if len(address) != 42 or not address.startswith("0x"):
            raise HTTPException(422, "address must be an EVM address")
        return _read(lender.view, d, address)

    @r.post("/tx/{network}")
    def lender_tx(network: str, body: LenderTxIn) -> dict[str, Any]:
        """Ready-made transactions for one lender action; the wallet signs and sends them in order."""
        d = _chain(network)
        if d.get("chain") == "solana":
            from app.onchain import solana as SOL
            who = str(body.params.get("lender") or "")
            try:
                params = dict(body.params)
                if body.action == "post_offer" and "offer_id" not in params:
                    params["offer_id"] = _read(SOL.next_offer_id, d, who)
                ixs = SOL.lender_instructions(d, body.action, who, params)
            except (KeyError, ValueError, TypeError) as exc:
                raise HTTPException(422, f"{body.action}: {exc}") from exc
            return {"network": network, "action": body.action, "transaction": _read(SOL.unsigned_transaction, d["rpc"], who, ixs)}
        try:
            return {"network": network, "action": body.action, "transactions": lender.transactions(d, body.action, body.params)}
        except (KeyError, ValueError, TypeError) as exc:
            raise HTTPException(422, f"{body.action}: {exc}") from exc

    @r.post("/solana/repay/{network}")
    def solana_repay(network: str, body: SolanaRepayIn) -> dict[str, Any]:
        """The transaction that repays a Solana loan from the owner's wallet (unsigned, fresh blockhash)."""
        from app.onchain import solana as SOL
        d = _chain(network)
        if d.get("chain") != "solana":
            raise HTTPException(404, "not a Solana network")
        try:
            v = SOL.vault_address(d["vault_program"], body.owner)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        raw = _read(SOL.account_data, d["rpc"], SOL.find_program_address([b"loan", SOL.key(v)], d["loan_program"])[0])
        if not raw:
            raise HTTPException(404, "this vault has no open loan")
        loan = SOL.parse_loan(raw)
        dec = int(next(iter(d["loan_tokens"].values()))["decimals"])
        ix = _read(SOL.repay_instruction, d, loan, body.owner, round(body.amount * 10**dec))
        return {"network": network, "transaction": _read(SOL.unsigned_transaction, d["rpc"], body.owner, [ix])}

    @r.post("/repay/{network}")
    def repay(network: str, body: RepayIn) -> dict[str, Any]:
        """The transactions that repay a loan from the borrower's wallet: allow, then repay."""
        d = _chain(network)
        return {"network": network, "transactions": wallet.repay_txs(d, body.loan_id, body.amount)}

    @r.post("/withdrawals/{network}", status_code=202)
    def request_withdrawal(network: str, body: WithdrawalIn) -> dict[str, Any]:
        """Lombard's check on part of a loan's collateral going back to the borrower: the loan is
        read from the market contract; the signed approval only works for the loan's owner and
        only to the vault's saved addresses (v2) or the borrower (v1)."""
        try:
            req = terms.build_withdrawal(network, body.model_dump())
        except (KeyError, ValueError) as exc:
            raise HTTPException(422, str(exc).strip("'")) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(503, f"could not read the loan from the network: {str(exc)[:200]}") from exc
        return _queue("markets_withdrawal", network, req, "withdrawals")

    @r.get("/withdrawals/{network}/{job_id}")
    def get_withdrawal(network: str, job_id: str, to: str | None = None) -> dict[str, Any]:
        """Approved withdrawals come with the transaction: Solana to the owner's token account; EVM to
        ``to`` (the owner, by default the vault checks it is the owner or a saved address)."""
        out = _result("markets_withdrawal", network, job_id)
        res = out.get("result") or {}
        if res.get("outcome") != "SIGNED":
            return out
        d = _chain(network)
        if res.get("chain") == "solana":
            from app.onchain import solana as SOL
            SOL.only_ours(d, res["instructions"])
            out["transaction"] = _read(SOL.unsigned_transaction, d["rpc"], res["owner"], res["instructions"])
        elif to:
            if len(to) != 42 or not to.startswith("0x"):
                raise HTTPException(422, "to must be an address")
            out["withdraw_tx"] = wallet.withdraw_tx(d, res, to)
        return out

    @r.post("/vaults/{network}/{owner}/defi")
    def vault_defi(network: str, owner: str, body: LenderTxIn) -> dict[str, Any]:
        """The vault owner's own position on Morpho or Aave (where Lombard is deployed with those
        protocols listed), or moving a Morpho loan to Lombard with signed terms (``terms_job``)."""
        d = _chain(network)
        if d.get("chain") == "solana" or "factory" not in d:
            raise HTTPException(404, "vault DeFi: vault markets on EVM networks")
        v = _own_vault(d, owner)
        p = body.params
        try:
            if body.action == "refinance_to_lombard":
                res = (_result("markets_terms", network, str(p["terms_job"])).get("result") or {})
                if res.get("outcome") != "SIGNED":
                    raise HTTPException(409, "the terms are not signed yet")
                tx = wallet.refinance_to_lombard_tx(v["vault"], str(p["morpho"]), p["params"], int(p["debt"]), int(p["collateral"]), res)
            else:
                tx = wallet.vault_defi_tx(v["vault"], body.action, p)
        except (KeyError, ValueError, TypeError) as exc:
            raise HTTPException(422, f"{body.action}: {exc}") from exc
        return {"network": network, "vault": v["vault"], "transactions": [tx],
                "note": "Your vault checks the protocol is on Lombard's list, the collateral is not pledged to a Lombard loan, "
                        "and that borrowed money goes to a saved address."}

    @r.post("/vaults/{network}/{owner}/morpho-position")
    def vault_morpho_position(network: str, owner: str, body: LenderTxIn) -> dict[str, Any]:
        """What the owner's vault has in one Morpho market (params: {morpho, params})."""
        d = _chain(network)
        if d.get("chain") == "solana" or "factory" not in d:
            raise HTTPException(404, "Morpho positions: vault markets on EVM networks")
        v = _own_vault(d, owner)
        try:
            return {"network": network, "vault": v["vault"],
                    **_read(wallet.morpho_position, d["rpc"], str(body.params["morpho"]), body.params["params"], v["vault"])}
        except (KeyError, TypeError) as exc:
            raise HTTPException(422, f"morpho position: {exc}") from exc

    @r.post("/vaults/{network}/{owner}/saved-address")
    def saved_address(network: str, owner: str, body: SavedAddressIn) -> dict[str, Any]:
        """The transaction that saves (or removes) a withdrawal address on the owner's vault."""
        d = _chain(network)
        if d.get("chain") == "solana":
            raise HTTPException(404, "Solana: use the vault program's AddWithdrawalAddress")
        v = _own_vault(d, owner)
        return {"network": network, "transactions": [wallet.saved_address_tx(v["vault"], body.address, body.allowed)]}

    # ------------------------------------------------------------------ vault v2 (16 Dec 2026)

    def _v2(network: str, owner: str) -> tuple[dict[str, Any], dict[str, Any]]:
        d = _chain(network)
        if d.get("chain") == "solana" or "factory" not in d:
            raise HTTPException(404, "vault v2: vault markets on EVM networks")
        if not d.get("vault_impl"):
            raise HTTPException(409, f"{network} still runs the first vault version (no native coin or sends)")
        return d, _own_vault(d, owner)

    @r.post("/vaults/{network}/{owner}/send")
    def vault_send(network: str, owner: str, body: VaultSendIn) -> dict[str, Any]:
        """USDC from the vault to another network, to the vault's own address there (the same address,
        the same owner) or one of its saved addresses: Circle's CCTP burns here and mints there once
        Circle attests (GET /vaults/{network}/send/{tx_hash} gives the receive transaction)."""
        d, v = _v2(network, owner)
        dst = _chain(body.to_network)
        if not d.get("cctp_adapter") or dst.get("cctp_domain") is None or not dst.get("vault_impl"):
            raise HTTPException(422, "Circle's CCTP does not connect these two networks' vaults")
        if body.to_network == network:
            raise HTTPException(422, "the vault is already on this network")
        to = body.recipient or v["vault"]
        if to.lower() == v["vault"].lower():
            # the same address there is the same owner's unless they handed that vault over: ask that network
            there = _read(wallet.vault_owner, dst, v["vault"])
            if there and there.lower() != owner.lower():
                raise HTTPException(409, f"the vault at this address on {body.to_network} belongs to someone else now; send to a saved address")
        try:
            data = wallet.bridge_calldata(d["cctp_adapter"], d["cctp_usdc"], int(body.amount_raw), to,
                                          wallet.cctp_route(int(dst["cctp_domain"]), body.fast))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        out = {"transactions": [{"to": v["vault"], "data": "0x" + data.hex(), "value": "0x0",
                                 "label": f"Send USDC to {body.to_network}"}]}
        return {"network": network, "to_network": body.to_network, "vault": v["vault"], "recipient": to,
                "route": "CCTP", **out,
                "note": "The vault sends only to its own address or a saved address, and never pledged collateral."}

    @r.get("/vaults/{network}/send/{tx_hash}")
    def vault_send_status(network: str, tx_hash: str, to_network: str) -> dict[str, Any]:
        d, dst = _chain(network), _chain(to_network)
        if d.get("cctp_domain") is None or len(tx_hash) != 66:
            raise HTTPException(422, "a CCTP network and a transaction hash")
        att = _read(bridges.cctp_attestation_by_domain, int(d["cctp_domain"]), tx_hash, bool(d.get("test_network")))
        if att is None:
            return {"status": "pending", "note": "Circle has not attested yet: standard transfers wait for finality"}
        return {"status": "ready", "to_network": to_network, "chain_id": dst["chain_id"],
                "transaction": bridges.cctp_receive_tx(att["message"], att["attestation"], bool(d.get("test_network")))}

    @r.post("/deposits/{owner}")
    def deposit_from_elsewhere(owner: str, body: DepositIn) -> dict[str, Any]:
        """A deposit address on Bitcoin, Solana, Tron... for the owner's vault: whatever arrives is converted
        by NEAR Intents' 1Click and delivered to the vault (the same address on every EVM network);
        refunded to ``refund_to`` if it can't be. Main networks, once Lombard Markets opens on them."""
        from app.onchain import deposits
        _mainnet_routes()
        d = next((x for x in DEPLOYMENTS.values() if x.get("vault_impl")), None)
        if d is None or not owner.startswith("0x") or len(owner) != 42:
            raise HTTPException(422, "an EVM owner, and the v2 vault factory deployed")
        vault = _read(rpc.vault_of, d["rpc"], d["factory"], owner)
        try:
            return _read(lambda: deposits.quote(body.origin, body.origin_symbol, int(body.amount_raw), body.to_network,
                                                body.to_token, vault, body.refund_to, origin_contract=body.origin_contract))
        except deposits.DepositError as exc:
            raise HTTPException(422, str(exc)) from exc

    @r.get("/deposits/status/{deposit_address}")
    def deposit_status(deposit_address: str) -> dict[str, Any]:
        from app.onchain import deposits
        _mainnet_routes()
        try:
            return _read(deposits.status, deposit_address)
        except deposits.DepositError as exc:
            raise HTTPException(422, str(exc)) from exc

    # ------------------------------------------------------------------ every tokenized stock (23 Dec 2026)

    @r.get("/stocks")
    def tokenized_stocks(underlying: str | None = None, network: str | None = None) -> dict[str, Any]:
        """Every tokenized stock Lombard lends against: each issuer's token on each network, and the US
        stock it tracks (CoinGecko's tokenized-stock categories; refreshed daily)."""
        from app.onchain import stocks
        rows = stocks.cached(stocks.is_us_stock)
        if rows is None:
            return {"status": "building", "error": stocks._building.get("error"),
                    "note": "The list of every tokenized stock is being read from CoinGecko; try again in a few minutes."}
        out = [r for r in rows if (not underlying or r["underlying"] == underlying.upper()) and (not network or r["network"] == network)]
        return {"summary": stocks.summary(rows), "tokens": out[:2000]}

    @r.get("/stocks/{symbol}/markets")
    def stock_markets(symbol: str, chain_id: int | None = None) -> dict[str, Any]:
        """Where a borrower can borrow against ``symbol`` (any issuer's token): Aave and Morpho markets
        that already accept it, and the Morpho markets Lombard opened for it, with what each lends."""
        from app.onchain import defi as D
        sym = symbol.upper()
        rows = [r for r in D.markets(collateral=[sym], limit=500)["markets"] if chain_id is None or r.get("chain_id") == chain_id]
        lombard = []
        for key, d in DEPLOYMENTS.items():
            for m in d.get("stock_markets_opened") or []:
                if m.get("symbol") == sym and (chain_id is None or d.get("chain_id") == chain_id):
                    lombard.append({"protocol": "Morpho (opened by Lombard)", "network": key, "chain_id": d.get("chain_id"),
                                    **m})
        return {"symbol": sym, "markets": lombard + rows, "lombard_opened": len(lombard), "existing": len(rows),
                "note": "Lombard opens a Morpho market for any tokenized stock that has none; a market lends only once "
                        "lenders' money is in it."}

    @r.post("/vaults/{network}/{owner}/borrow-stock")
    def vault_borrow_stock(network: str, owner: str, body: StockBorrowIn) -> dict[str, Any]:
        """Borrow against a tokenized stock in the vault: put it into the chosen Morpho or Aave market
        (the deepest one that takes it when none is chosen), then borrow, in the vault's name."""
        d = _chain(network)
        if d.get("chain") == "solana" or "factory" not in d:
            raise HTTPException(404, "stock borrowing: vault markets on EVM networks")
        v = _own_vault(d, owner)
        tok = body.collateral_token.lower()
        m = body.market
        if m is None:
            cands = [x for x in d.get("stock_markets_opened") or [] if x["collateral_token"].lower() == tok]
            if not cands:
                from app.onchain import defi as D
                cands = sorted([x for x in D.markets(limit=5000)["markets"] if (x.get("collateral_address") or "").lower() == tok
                                and x.get("chain_id") == d.get("chain_id") and str(x.get("loan") or "").upper() in D.DOLLARS],
                               key=lambda x: -(x.get("available_usd") or 0))
            if not cands:
                raise HTTPException(409, "no market takes this token on this network yet: Lombard opens one (POST "
                                         "/markets/v1/stocks/open) or the vault moves it to a network with one")
            m = cands[0]
        recv = body.receiver or owner
        try:
            if m.get("pool"):                                   # Aave
                txs = [wallet.vault_defi_tx(v["vault"], "aave_supply", {"pool": m["pool"], "asset": body.collateral_token,
                                                                        "amount": body.collateral_raw}),
                       wallet.vault_defi_tx(v["vault"], "aave_borrow", {"pool": m["pool"], "asset": m["loan_address"],
                                                                        "amount": body.borrow_raw, "receiver": recv})]
            else:                                               # Morpho
                txs = [wallet.vault_defi_tx(v["vault"], "morpho_supply", {"morpho": m["morpho"], "params": m["params"],
                                                                          "assets": body.collateral_raw}),
                       wallet.vault_defi_tx(v["vault"], "morpho_borrow", {"morpho": m["morpho"], "params": m["params"],
                                                                          "assets": body.borrow_raw, "receiver": recv})]
        except (KeyError, ValueError, TypeError) as exc:
            raise HTTPException(422, f"borrow-stock: {exc}") from exc
        return {"network": network, "vault": v["vault"], "market": m, "transactions": txs,
                "note": "Your vault puts the stock into the market and borrows in its own name; the loan goes to a saved address."}

    @r.post("/vaults/{network}/{owner}/action")
    def vault_action(network: str, owner: str, body: VaultActionIn) -> dict[str, Any]:
        """Vault v2 owner actions: ``wrap`` (the native coin into its token)."""
        _, v = _v2(network, owner)
        if body.action == "wrap":
            return {"network": network, "transactions": [wallet.wrap_native_tx(v["vault"])]}
        raise HTTPException(422, f"unknown action {body.action}")

    return r
