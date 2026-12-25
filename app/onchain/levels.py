"""Keeps the margin-call and sale levels of open on-chain loans fitted to the collateral they have now.

Once a day (and after a restart) each open loan's collateral goes to the risk engine as a job. If the levels it gives
differ from the loan's, the risk signer signs an update, which this module sends: the contract takes looser levels
at once and tighter ones after the loan's notice period, and never moves them far from those the loan opened with.
The signer works in the job, not here.
"""
from __future__ import annotations

import time
from typing import Any

from app.onchain import evm, rpc, terms
from app.onchain.deployments import DEPLOYMENTS, MARKETS_POLICY, MARKETS_TENANT
from app.platform.context import Principal, reset_principal, set_principal

EVERY = 86_400                   # seconds between looks at one loan
RETRY = 3_600                    # after a look that failed
PATIENCE = 3_600                 # for a job's answer
PRINCIPAL = Principal(tenant_id=MARKETS_TENANT, role="system", key_id="markets-levels", tenant_kind="internal")
_looked: dict[tuple[str, int], float] = {}
_jobs: dict[tuple[str, int], tuple[str, float]] = {}


def calldata(u: dict[str, Any]) -> bytes:
    lv, sig = u["levels"], bytes.fromhex(str(u["signature"]).removeprefix("0x"))
    return (rpc.selector("updateLevels(uint256,(uint16,uint16,uint16),uint64,uint64,bytes)")
            + evm.encode((int(u["loanId"]), "uint256"), (lv["callBps"], "uint16"), (lv["liquidationBps"], "uint16"), (lv["targetBps"], "uint16"),
                         (int(u["nonce"]), "uint64"), (int(u["deadline"]), "uint64"), (7 * 32, "uint256"), (len(sig), "uint256"))
            + sig + b"\0" * (-len(sig) % 32))


def step(db: Any, open_loans: dict[str, list[int]], key: int, now: float | None = None) -> list[dict[str, Any]]:
    """``open_loans``: network -> ids, from the keeper's last pass."""
    from app.product import service as S
    now = now or time.time()
    out: list[dict[str, Any]] = []
    token = set_principal(PRINCIPAL)
    try:
        for (network, loan_id), (job_id, asked) in list(_jobs.items()):
            try:
                with db.transaction(MARKETS_TENANT):
                    j = S.get_job(job_id)
            except S.NotFound:                             # lost: asked again tomorrow, and the others go on
                del _jobs[(network, loan_id)]
                continue
            if j["status"] in ("queued", "running") and now - asked < PATIENCE:
                continue
            del _jobs[(network, loan_id)]
            res = j.get("result") or {}
            row = {"network": network, "loan_id": loan_id, "levels": res.get("outcome") or j["status"]}
            if res.get("outcome") == "SIGNED":
                d = DEPLOYMENTS[network]
                try:
                    row["tx"] = rpc.send(d["rpc"], d["chain_id"], key, d["market"], calldata(res["level_update"]))
                except (RuntimeError, OSError) as exc:     # a tighter one still waits, or the signature ran out: tomorrow
                    row["refused"] = str(exc)[:200]
            out.append(row)
        for network, ids in open_loans.items():
            if not DEPLOYMENTS[network].get("price_times"):
                continue
            for loan_id in ids:
                k = (network, loan_id)
                if k in _jobs or now - _looked.get(k, float("-inf")) < EVERY:
                    continue
                _looked[k] = now - EVERY + RETRY           # it counts as looked at only once its job is there
                try:
                    req = terms.build_levels(network, loan_id)
                    if req is not None:
                        with db.transaction(MARKETS_TENANT):
                            job = S.create_job("markets_levels", None, {**req, "policy": MARKETS_POLICY,
                                                                         "as_of": S.clock(req["market"]).isoformat()})
                        _jobs[k] = (job["job_id"], now)
                    _looked[k] = now
                except Exception as exc:  # noqa: BLE001 - reported, tried again in an hour, and the other loans go on
                    out.append({"network": network, "loan_id": loan_id, "levels": f"not asked: {type(exc).__name__}: {str(exc)[:160]}"})
    finally:
        reset_principal(token)
    return out


def open_loans_of(rows: list[dict[str, Any]]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for r in rows:
        if "error" not in r:
            out.setdefault(r["network"], []).append(int(r["loan_id"]))
    return out


__all__ = ["calldata", "open_loans_of", "step"]
