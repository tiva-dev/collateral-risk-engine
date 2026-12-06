"""Integrated intelligence governance on the platform database (sandbox).

* ``registry(db)``          the model registry on the persistent ``registry`` stream, with the
                            authenticated approver registry from configuration (public keys
                            only; ``CRI_MODEL_APPROVERS``). Without configured approvers no
                            model can be approved or rolled back.
* ``record_artifact``       immutable model artifacts: a key maps to exactly one SHA-256.
* ``track``                 experiment runs (configuration hash, dataset hashes, seed, metrics).
* ``run_cycle``             the scheduled learning and challenger workflow (daily, idempotent,
                            retried once, failures recorded): a federated round set on the
                            synthetic institutions (cure, slippage, recovery duration) with the
                            persistent signed transcript and privacy ledger; the research-data
                            boundary; lifecycle transitions research -> shadow by the pipeline;
                            an automated approval attempt that must be refused; and a check that
                            no lending parameter of the successor engine changed.

Nothing here can approve a model: approval requires a signed token from a registered
human approver (``app.learning.approvals``), submitted through the admin API.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any

from app.learning.governance import (
    ApprovalRequired,
    ModelRegistry,
    Stage,
    assert_research_window,
)
from app.learning.store import Stream, canonical

INTERNAL_TENANT = "tiva"
WORKFLOW = "intelligence-cycle"
WORKFLOW_VERSION = "1.0.0"


def approvers_from_env() -> Any:
    """``CRI_MODEL_APPROVERS``: JSON ``{"name": {"public_key": hex, "roles": [...]}}`` - public
    keys only; private keys stay with the human approvers."""
    raw = os.environ.get("CRI_MODEL_APPROVERS", "").strip()
    if not raw:
        return None
    from app.learning.approvals import ApproverRegistry
    reg = ApproverRegistry()
    for name, v in json.loads(raw).items():
        reg.add(name, bytes.fromhex(v["public_key"]), set(v.get("roles") or []))
    return reg


def stream(db: Any, name: str) -> Stream:
    return Stream(db, INTERNAL_TENANT, name)


def registry(db: Any, approvers: Any = None) -> ModelRegistry:
    return ModelRegistry(stream=stream(db, "registry"), approvers=approvers if approvers is not None
                         else approvers_from_env())


def record_artifact(db: Any, key: str, content: bytes, location: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Register an immutable artifact. Re-registering a key with different content is refused."""
    sha = hashlib.sha256(content).hexdigest()
    st = stream(db, "artifacts")
    with st.exclusive():
        for e in st.events():
            if e["key"] == key:
                if e["sha256"] != sha:
                    raise ValueError(f"artifact {key} is immutable: content hash differs from the registered one")
                return e
        return st.append({"key": key, "sha256": sha, "bytes": len(content), "location": location,
                          **(meta or {})})


def track(db: Any, run: dict[str, Any]) -> dict[str, Any]:
    cfg = run.get("config") or {}
    return stream(db, "experiments").append({**run, "config_sha256": hashlib.sha256(canonical(cfg).encode()).hexdigest()})


def lending_parameter_fingerprint() -> str:
    """Every input that determines an origination or monitoring decision of the successor
    engine by default. A learning workflow must leave it unchanged."""
    from app.rc2.v3 import engine as E
    from app.rc2.v3 import lifecycle as lc
    body = {"engine": E.ENGINE, "surface": E.SURFACE_VERSION, "borrower": asdict(lc.Borrower()),
            "policy": {k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(lc.Policy()).items()
                       if isinstance(v, (int, float, str, bool, tuple, type(None)))},
            "economics": asdict(lc.Economics())}
    return hashlib.sha256(canonical(body).encode()).hexdigest()


def _cycle_body(db: Any, seed: int, rounds: int, noise: float, eps_limit: float) -> dict[str, Any]:
    from app.federation.simulate import run
    from app.platform.governance.data_lock import EXAMINED_THROUGH
    # Research-data boundary: synthetic institutional data stamped with the examined window;
    # the RC1 locked evaluation period is never consumed.
    data_through = EXAMINED_THROUGH.isoformat()
    assert_research_window(data_through)
    before = lending_parameter_fingerprint()
    reg = registry(db)
    demo = run(seed=seed, rounds=rounds, noise_multiplier=noise, eps_limit=eps_limit, weight_cap=1,
               registry=reg, transcript=stream(db, "federation"), ledger_stream=stream(db, "privacy:coordinator"))
    # Lifecycle: the pipeline may move research results to shadow; it can never approve.
    moved, refusals = [], []
    for r in reg.records().values():
        if r.origin == "federated" and r.stage is Stage.RESEARCH and r.key.endswith(f"@{max_version(reg, r.model_id)}"):
            reg.promote(r.key, Stage.SHADOW, actor=f"pipeline:{WORKFLOW}", reason="scheduled cycle: shadow only")
            moved.append(r.key)
    for key in moved[:1]:
        reg.promote(key, Stage.CANDIDATE, actor=f"pipeline:{WORKFLOW}", reason="shadow complete")
        for actor in (f"pipeline:{WORKFLOW}", "federation:coordinator", "agent:learning", "analyst:session"):
            try:
                reg.promote(key, Stage.APPROVED, actor=actor, reason="automated approval attempt (must fail)")
                refusals.append({"actor": actor, "result": "ACCEPTED"})
            except ApprovalRequired as e:
                refusals.append({"actor": actor, "result": f"refused: {e}"})
    after = lending_parameter_fingerprint()
    stats = demo.get("statistics") or {}
    cure_versions = sorted((r for r in reg.records().values() if r.model_id == "federation.cure_logistic_v1"),
                           key=lambda r: [int(x) for x in r.version.split(".")])
    from app.rc2.v3 import lifecycle as lc
    research = {
        "cure": {"federated_model_version": cure_versions[-1].key if cure_versions else None,
                 "engine_assumption_p_cure_full": lc.Borrower().p_cure_full,
                 "comparison_basis": "federated logistic cure model at the reference borrower vs the engine's "
                                     "conditional scenario parameter (research only)"},
        "slippage": {k: stats.get("slippage_ols_v1", {}).get(k) for k in ("rows", "beta", "residual_sd", "privacy")},
        "recovery_duration": {k: stats.get("duration_ols_v1", {}).get(k) for k in ("rows", "beta", "residual_sd",
                                                                                     "privacy")},
        "learned_parameters": demo.get("learned_parameters"),
        "financial_evaluation": _financial_evaluation(demo.get("learned_parameters")),
        "influence_on_lending": "none: research/shadow artefacts are never read by the origination, monitoring "
                                "or recovery engine; any use requires a new methodology version, independent "
                                "validation and a signed human approval"}
    return {"seed": seed, "rounds": rounds, "noise_multiplier": noise, "epsilon_limit": eps_limit,
            "data_through": data_through, "registration": demo.get("1_registration"),
            "forged_registration_accepted": demo.get("1_forged_registration_accepted"),
            "hijack_registration_accepted": demo.get("1_hijack_registration_accepted"),
            "rounds_run": demo.get("2_4_rounds"), "stopped": demo.get("2_4_stopped"),
            "privacy": demo.get("privacy"), "registry": demo.get("7_registry"),
            "release_accepted": demo.get("8_release_accepted"),
            "tampered_release_accepted": demo.get("8_tampered_release_accepted"),
            "withdrawal": demo.get("9_withdrawal"), "security": demo.get("10_security"),
            "comparison_mean_log_loss": (demo.get("5_6_comparison") or {}).get("_mean_log_loss"),
            "research_estimates": research, "moved_to_shadow": moved, "automated_approval_attempts": refusals,
            "lending_parameters": {"before": before, "after": after, "unchanged": before == after}}


def _financial_evaluation(learned: dict[str, Any] | None) -> dict[str, Any]:
    """F41: the learned parameters through the successor engine on an isolated research
    scenario (examined NGX data, GTCO NGN 100m); never changes a lending parameter."""
    if not learned:
        return {"status": "not run: no learned parameters"}
    try:
        from app.federation.financial import financial_effect_ttc
        from app.lab import data as labdata
        from app.platform.governance.data_lock import EXAMINED_THROUGH
        from app.rc2.assess import LenderPolicy
        from app.rc2.contract import ContractTerms
        from app.rc2.v3 import engine as V3
        pos = labdata.build_position("NGX", [{"symbol": "GTCO", "market_value": 100e6}], EXAMINED_THROUGH,
                                     "observed_only")
        # Through CRI's decision method (time-to-cash): seconds, no recovery surfaces. The
        # simulation's lifecycle search took most of the cycle and ran past the service's
        # 900-second request limit (staging E2E, 6 Dec).
        m = V3.build(pos, ContractTerms(annual_rate=0.25, margin_call_grace_sessions=5), LenderPolicy(), paths=200,
                     build_surfaces=False)
        return financial_effect_ttc(m, learned)
    except Exception as exc:  # noqa: BLE001 - reported, never fatal to the cycle
        return {"status": f"not run: {type(exc).__name__}: {str(exc)[:200]}"}


def max_version(reg: ModelRegistry, model_id: str) -> str:
    vs = [r.version for r in reg.records().values() if r.model_id == model_id]
    return max(vs, key=lambda v: [int(x) for x in v.split(".")]) if vs else ""


def run_cycle(db: Any, today: date | None = None, force: bool = False, seed: int | None = None,
              rounds: int = 3, noise: float = 1.0, eps_limit: float = 400.0) -> dict[str, Any]:
    """The scheduled workflow. Idempotent per day; retried once; every attempt is recorded."""
    today = today or datetime.now(UTC).date()
    wf = stream(db, "workflows")
    if not force and any(e.get("workflow") == WORKFLOW and e.get("day") == today.isoformat()
                         and e.get("status") == "succeeded" for e in wf.events()):
        return {"skipped": f"{WORKFLOW} already succeeded on {today}"}
    seed = int(seed if seed is not None else int(today.strftime("%Y%m%d")) % 100000)
    config = {"workflow": WORKFLOW, "version": WORKFLOW_VERSION, "seed": seed, "rounds": rounds,
              "noise_multiplier": noise, "epsilon_limit": eps_limit}
    cfg_sha = hashlib.sha256(canonical(config).encode()).hexdigest()
    last: dict[str, Any] = {}
    for attempt in (1, 2):
        try:
            body = _cycle_body(db, seed, rounds, noise, eps_limit)
            digest = hashlib.sha256(canonical({k: body[k] for k in ("registration", "forged_registration_accepted",
                                                                     "tampered_release_accepted", "security",
                                                                     "lending_parameters")}).encode()).hexdigest()
            track(db, {"workflow": WORKFLOW, "day": today.isoformat(), "config": config, "seed": seed,
                       "datasets": [f"synthetic-institutions-seed-{seed}"], "data_through": body["data_through"],
                       "metrics": {"comparison_mean_log_loss": body["comparison_mean_log_loss"],
                                   "privacy": body["privacy"]}})
            last = wf.append({"workflow": WORKFLOW, "day": today.isoformat(), "attempt": attempt,
                              "status": "succeeded", "config_sha256": cfg_sha, "deterministic_digest": digest,
                              "lending_parameters_unchanged": body["lending_parameters"]["unchanged"],
                              "moved_to_shadow": body["moved_to_shadow"]})
            if not body["lending_parameters"]["unchanged"]:
                raise RuntimeError("a learning workflow changed a lending parameter")
            return {"status": "succeeded", "attempt": attempt, "record": last, "result": body}
        except Exception as exc:  # noqa: BLE001 - recorded; retried once; never a silent failure
            last = wf.append({"workflow": WORKFLOW, "day": today.isoformat(), "attempt": attempt, "status": "failed",
                              "config_sha256": cfg_sha, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
    return {"status": "failed", "record": last}


def status(db: Any) -> dict[str, Any]:
    """Governance overview: registry state, chain heads and integrity, workflow history."""
    out: dict[str, Any] = {"streams": {}}
    for name in ("registry", "artifacts", "experiments", "federation", "privacy:coordinator", "workflows"):
        st = stream(db, name)
        try:
            st.events(verify=True)
            out["streams"][name] = {**st.head(), "integrity": "verified"}
        except Exception as exc:  # noqa: BLE001 - reported
            out["streams"][name] = {**st.head(), "integrity": f"FAILED: {exc}"}
    reg = registry(db)
    out["models"] = [{"key": r.key, "stage": r.stage.value, "origin": r.origin, "component": r.component,
                      "data_through": r.data_through, "approvals": len(r.approvals)} for r in reg.records().values()]
    out["approvers_configured"] = reg.approvers is not None
    out["workflows"] = stream(db, "workflows").events()[-10:]
    out["lending_parameter_fingerprint"] = lending_parameter_fingerprint()
    return out


CHALLENGER_WORKFLOW = "challenger-forecast"


def challenger_tick(db: Any, project: str, region: str, now: datetime | None = None,
                    launcher: Any = None) -> dict[str, Any]:
    """Daily prospective challenger record: after the US close and SIP daily-bar
    availability (22:30 UTC, weekdays) start the ``cri-challenger`` job once per day.
    Launches and failures are recorded in the ``workflows`` stream; a failed launch is
    retried on the next tick (at most three attempts per day). The job's records are
    create-only, so a duplicate launch cannot change an existing record."""
    now = now or datetime.now(UTC)
    if not project:
        return {"skipped": "no cloud project (local)"}
    if now.weekday() >= 5 or (now.hour, now.minute) < (22, 30):
        return {"skipped": "outside the daily window (weekdays after 22:30 UTC)"}
    day = now.date().isoformat()
    wf = stream(db, "workflows")
    today = [e for e in wf.events() if e.get("workflow") == CHALLENGER_WORKFLOW and e.get("day") == day]
    if any(e.get("status") == "launched" for e in today):
        return {"skipped": f"already launched on {day}"}
    if len(today) >= 3:
        return {"skipped": f"three failed launches on {day}; recorded for review"}
    if launcher is None:
        from app.platform import gcp
        launcher = gcp.run_job
    try:
        op = launcher(project, region, "cri-challenger", None)
        rec = wf.append({"workflow": CHALLENGER_WORKFLOW, "day": day, "attempt": len(today) + 1, "status": "launched",
                         "execution": (op.get("metadata") or {}).get("name") or op.get("name")})
    except Exception as exc:  # noqa: BLE001 - recorded; retried on the next tick
        rec = wf.append({"workflow": CHALLENGER_WORKFLOW, "day": day, "attempt": len(today) + 1, "status": "failed",
                         "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
    return rec
