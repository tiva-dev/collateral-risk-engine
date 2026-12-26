"""The wallet API. ``/wallets/v1``: a partner, with its own key, sees and uses only its own wallets.
``/admin/wallets``: Tiva, across partners; the only way to debit."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.platform.context import require_principal
from app.wallets.service import WalletError, Wallets

_service: Wallets | None = None


def service() -> Wallets:
    global _service
    if _service is None:
        _service = Wallets()
    return _service


def use(s: Wallets | None) -> None:
    """Tests: a service on a made-up chain."""
    global _service
    _service = s


class WalletIn(BaseModel):
    kind: str = Field(..., pattern=r"^(user|treasury|child|connected)$")
    ref: str = Field(..., min_length=1, max_length=100)
    owner: str | None = Field(None, max_length=42)
    parent_id: str | None = Field(None, max_length=40)
    auto_sweep: bool = True
    spend_order: list[str] = Field(default_factory=list, max_length=20)


class TransferIn(BaseModel):
    network: str = Field(..., max_length=40)
    token: str = Field(..., max_length=42)
    amount: str = Field(..., min_length=1, max_length=60)
    to: str = Field(..., max_length=42)


class SignatureIn(BaseModel):
    signature: str = Field(..., max_length=4200)


class ConnectionIn(BaseModel):
    network: str = Field(..., max_length=40)
    daily_limit: str = Field(..., min_length=1, max_length=40, description="US dollars a day")


class MasterIn(BaseModel):
    ref: str = Field(..., min_length=1, max_length=100)
    owner: str = Field(..., max_length=42)


class DebitIn(BaseModel):
    amount: str = Field(..., min_length=1, max_length=40, description="US dollars, up to 6 decimals")
    reference: str = Field(..., min_length=1, max_length=100)
    to: str | None = Field(None, max_length=42)


class AllowIn(BaseModel):
    allowed: bool


def _do(f: Callable[..., dict[str, Any]], *a: Any, **k: Any) -> dict[str, Any]:
    try:
        return f(*a, **k)
    except WalletError as exc:
        soon = {"Retry-After": "3"} if exc.code in ("wallet_deploying", "payment_pending") else None
        raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}, headers=soon) from exc
    except (RuntimeError, OSError) as exc:                  # 503 undoes the whole request, so a retry is clean
        raise HTTPException(503, {"code": "network_unavailable", "message": "a network could not be read; try again"}) from exc


def build_wallets_router() -> APIRouter:
    r = APIRouter(prefix="/wallets/v1", tags=["wallets"])

    def me() -> str:
        return require_principal().tenant_id

    @r.get("/networks")
    def networks() -> dict[str, Any]:
        return {"networks": [{"network": n, "chain_id": d["chain_id"], "tokens": [
            {"symbol": t["symbol"], "token": t["token"], "decimals": t["decimals"]} for t in d["tokens"]]}
            for n, d in service().gw.networks().items()]}

    @r.post("/wallets", status_code=201)
    def create(b: WalletIn) -> dict[str, Any]:
        return _do(service().create, me(), b.kind, b.ref, b.owner, b.parent_id, b.auto_sweep, b.spend_order)

    @r.get("/wallets")
    def listing(kind: str | None = None, parent_id: str | None = None, limit: int = Query(50, ge=1, le=200),
                after: str | None = None) -> dict[str, Any]:
        return _do(service().listing, me(), kind, parent_id, limit, after)

    @r.get("/wallets/{wallet_id}")
    def one(wallet_id: str) -> dict[str, Any]:
        """The wallet, its balances on every network, and what it can pay for right now."""
        return _do(service().balances, wallet_id, me())

    @r.get("/transactions")
    def transactions(wallet_id: str | None = None, type: str | None = None, status: str | None = None,
                     limit: int = Query(50, ge=1, le=200), before: str | None = None) -> dict[str, Any]:
        return _do(service().transactions, me(), wallet_id, type, status, limit, before)

    @r.get("/transactions/{tx_id}")
    def transaction(tx_id: str) -> dict[str, Any]:
        return _do(service().transaction, tx_id, me())

    @r.post("/wallets/{wallet_id}/transfers", status_code=201)
    def transfer(wallet_id: str, b: TransferIn) -> dict[str, Any]:
        """Returns what the owner must sign (EIP-712). Then POST the signature."""
        return _do(service().transfer, wallet_id, me(), b.network, b.token, b.amount, b.to)

    @r.post("/transfers/{tx_id}/signature")
    def sign(tx_id: str, b: SignatureIn) -> dict[str, Any]:
        return _do(service().sign_transfer, tx_id, me(), b.signature)

    @r.post("/wallets/{wallet_id}/connections", status_code=201)
    def connect(wallet_id: str, b: ConnectionIn) -> dict[str, Any]:
        """A wallet of kind connected. Returns what the user must sign (EIP-712), once per network, and the approvals to
        send from their wallet. Then POST the signature."""
        return _do(service().connect, wallet_id, me(), b.network, b.daily_limit)

    @r.post("/connections/{tx_id}/signature")
    def sign_connection(tx_id: str, b: SignatureIn) -> dict[str, Any]:
        return _do(service().sign_connection, tx_id, me(), b.signature)

    @r.post("/wallets/{wallet_id}/disconnect")
    def disconnect(wallet_id: str) -> dict[str, Any]:
        """Payments stop at once, on every network."""
        return _do(service().disconnect, wallet_id, me())

    return r


def build_wallets_admin_router() -> APIRouter:
    r = APIRouter(prefix="/admin/wallets", tags=["wallets"])

    @r.post("/master", status_code=201)
    def master(b: MasterIn) -> dict[str, Any]:
        return _do(service().create, require_principal().tenant_id, "master", b.ref, b.owner)

    @r.get("/{wallet_id}")
    def one(wallet_id: str) -> dict[str, Any]:
        return _do(service().balances, wallet_id, None)

    @r.post("/{wallet_id}/debits")
    def debit(wallet_id: str, b: DebitIn) -> dict[str, Any]:
        """At any time, for any amount the wallet can cover. ``status`` is submitted or declined."""
        return _do(service().debit, wallet_id, b.amount, b.reference, b.to)

    @r.post("/{wallet_id}/transfers-allowed")
    def allow(wallet_id: str, b: AllowIn) -> dict[str, Any]:
        return _do(service().allow_transfers, wallet_id, b.allowed)

    return r
