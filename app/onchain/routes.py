"""Lombard Markets API (11 Dec 2026): a borrower's wallet asks for signed terms, Lombard's risk
engine prices the portfolio on the job runner and the risk signer signs; the wallet then submits
the terms to LombardMarket. No API key: on test networks only invited wallets get terms (KYC
before real money)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.onchain import terms
from app.onchain.deployments import DEPLOYMENTS, MARKETS_POLICY, MARKETS_TENANT
from app.platform.context import Principal, reset_principal, set_principal

PRINCIPAL = Principal(tenant_id=MARKETS_TENANT, role="system", key_id="markets-api", tenant_kind="internal")


class TermsIn(BaseModel):
    borrower: str = Field(..., min_length=42, max_length=42)
    offer_id: int = Field(0, ge=0)
    assets: list[str] = Field(..., min_length=1, max_length=16)
    amounts: list[str] = Field(..., min_length=1, max_length=16)
    amount: str = Field(..., min_length=1, max_length=40)
    loan_token: str | None = None


def build_markets_router(platform: Any) -> APIRouter:
    r = APIRouter(prefix="/markets/v1", tags=["markets"])

    def _tenant() -> None:
        with platform.db.transaction("*") as conn:
            conn.execute("INSERT INTO tenants (tenant_id, name, kind, status, created_at) VALUES "
                         "(%s, 'Lombard Markets', 'internal', 'active', now()::text) ON CONFLICT (tenant_id) DO NOTHING",
                         (MARKETS_TENANT,))

    @r.get("/deployments")
    def deployments() -> dict[str, Any]:
        return {"deployments": {k: {x: v[x] for x in ("chain_id", "test_network", "market", "loan_tokens", "assets")}
                                for k, v in DEPLOYMENTS.items()},
                "test_networks_only": True}

    @r.post("/terms/{network}", status_code=202)
    def request_terms(network: str, body: TermsIn) -> dict[str, Any]:
        from app.product import service as S
        try:
            req = terms.build_request(network, body.model_dump())
        except (KeyError, ValueError) as exc:
            raise HTTPException(422, str(exc).strip("'")) from exc
        _tenant()
        token = set_principal(PRINCIPAL)
        try:
            with platform.db.transaction(MARKETS_TENANT):
                req = {**req, "policy": MARKETS_POLICY, "as_of": S.clock(req["market"]).isoformat()}
                job = S.create_job("markets_terms", None, req)
                st = platform.settings
                if st.gcp_project:
                    from app.platform import gcp
                    try:
                        gcp.run_job(st.gcp_project, st.gcp_region, "cri-product", None)
                    except Exception as exc:  # noqa: BLE001 - the recurring sweep runs it
                        job["execution"] = f"not started: {type(exc).__name__}"
            return {"job_id": job["job_id"], "status": "queued", "poll": f"/markets/v1/terms/{network}/{job['job_id']}"}
        finally:
            reset_principal(token)

    @r.get("/terms/{network}/{job_id}")
    def get_terms(network: str, job_id: str) -> dict[str, Any]:
        from app.product import service as S
        token = set_principal(PRINCIPAL)
        try:
            with platform.db.transaction(MARKETS_TENANT):
                try:
                    j = S.get_job(job_id)
                except S.ProductError as exc:
                    raise HTTPException(exc.status, str(exc)) from exc
            if j["kind"] != "markets_terms" or (j["request"].get("onchain") or {}).get("network") != network:
                raise HTTPException(404, "not found")
            return {"job_id": job_id, "status": j["status"], "error": j.get("error"), "result": j.get("result")}
        finally:
            reset_principal(token)

    return r
