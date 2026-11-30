"""Model registry with stage gates, champion/challenger and rollback.

Stages (one direction, except rollback/retire):

    research -> shadow -> candidate -> approved
                                  \\-> rejected
    approved -> retired (rollback restores the previous approved version)

* ``research`` and ``shadow`` outputs are advisory and never feed a credit
  decision. ``shadow`` runs alongside the champion and is only compared.
* ``approved`` requires a recorded human approval (approver id, reason,
  evidence references). Code paths, federated rounds and automated pipelines
  cannot approve: ``promote(..., Stage.APPROVED)`` raises without an approval.
* Federated results enter as ``research`` like every other learned artefact.

The registry is an append-only JSONL event log, so lineage and every
transition are auditable and the current state is a pure function of the log.
"""

from __future__ import annotations

import fcntl
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from app.platform.governance.data_lock import EXAMINED_THROUGH


class Stage(str, Enum):
    RESEARCH = "research"
    SHADOW = "shadow"
    CANDIDATE = "candidate"
    APPROVED = "approved"
    REJECTED = "rejected"
    RETIRED = "retired"


_ALLOWED = {
    Stage.RESEARCH: {Stage.SHADOW, Stage.REJECTED},
    Stage.SHADOW: {Stage.CANDIDATE, Stage.REJECTED, Stage.RESEARCH},
    Stage.CANDIDATE: {Stage.APPROVED, Stage.REJECTED, Stage.SHADOW},
    Stage.APPROVED: {Stage.RETIRED},
    Stage.REJECTED: set(),
    Stage.RETIRED: set(),
}


class ApprovalRequired(PermissionError):
    pass


class LockedDataError(PermissionError):
    pass


def assert_research_window(last_observation: date | str) -> None:
    """AI and federated research never consume RC1's locked evaluation period.

    Unlike backtests there is no authorisation path: the locked period is
    reserved for the one-time formal evaluation of the frozen candidate."""
    d = date.fromisoformat(str(last_observation)[:10])
    if d > EXAMINED_THROUGH:
        raise LockedDataError(f"research data must end on or before {EXAMINED_THROUGH} (got {d})")


@dataclass
class ModelRecord:
    model_id: str            # e.g. "intelligence.forward_vol"
    version: str             # e.g. "0.1.0+ab12cd34"
    component: str           # intelligence | optimizer | federation | analyst
    task: str
    config_hash: str
    dataset_hashes: list[str]
    data_through: str        # last observation date used (provenance)
    metrics: dict[str, Any] = field(default_factory=dict)
    parent: str | None = None          # lineage: previous version
    origin: str = "central"            # central | federated | personalised
    stage: Stage = Stage.RESEARCH
    approvals: list[dict[str, Any]] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.model_id}@{self.version}"


class ModelRegistry:
    def __init__(self, path: str | Path | None = None, approvers: Any = None, stream: Any = None):
        """``approvers``: an ``app.learning.approvals.ApproverRegistry``. Without one,
        no model can be approved or rolled back (there is no authenticated authority).

        Storage: a JSONL file (``path``; research and tests) or, for the integrated
        platform, a persistent hash-chained database stream (``stream``: an
        ``app.learning.store.Stream``) shared by every service instance."""
        if (path is None) == (stream is None):
            raise ValueError("give exactly one of path or stream")
        self.stream = stream
        self.path = Path(path) if path is not None else None
        self.approvers = approvers
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Serialise read-modify-write transitions across threads, processes and instances."""
        if self.stream is not None:
            with self._lock, self.stream.exclusive():
                yield
            return
        assert self.path is not None
        with self._lock, (self.path.parent / (self.path.name + ".lock")).open("a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    # ------------------------------------------------------------- log

    def _append(self, event: dict[str, Any]) -> None:
        event = {"at": datetime.now(UTC).isoformat(), **event}
        if self.stream is not None:
            self.stream.append(json.loads(json.dumps(event, sort_keys=True, default=str)))
            return
        assert self.path is not None
        with self._lock, self.path.open("a") as f:
            f.write(json.dumps(event, sort_keys=True, default=str) + "\n")

    def events(self) -> list[dict[str, Any]]:
        if self.stream is not None:
            return [{k: v for k, v in e.items()} for e in self.stream.events()]
        assert self.path is not None
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]

    def records(self) -> dict[str, ModelRecord]:
        out: dict[str, ModelRecord] = {}
        for e in self.events():
            if e["event"] == "register":
                r = dict(e["record"])
                r["stage"] = Stage(r["stage"])
                out[e["key"]] = ModelRecord(**r)
            elif e["event"] == "transition":
                rec = out[e["key"]]
                rec.stage = Stage(e["to"])
                if e.get("approval"):
                    rec.approvals.append(e["approval"])
            elif e["event"] == "metrics":
                out[e["key"]].metrics.update(e["metrics"])
        return out

    # ------------------------------------------------------- operations

    def register(self, rec: ModelRecord) -> ModelRecord:
        with self._exclusive():
            return self._register(rec)

    def _register(self, rec: ModelRecord) -> ModelRecord:
        assert_research_window(rec.data_through)
        if rec.key in self.records():
            raise ValueError(f"{rec.key} already registered (versions are immutable)")
        if rec.parent == rec.version:
            raise ValueError(f"{rec.key} cannot be its own parent")
        if rec.stage is not Stage.RESEARCH:
            raise ApprovalRequired("new models always enter at the research stage")
        self._append({"event": "register", "key": rec.key, "record": {**asdict(rec), "stage": rec.stage.value}})
        return rec

    def add_metrics(self, key: str, metrics: dict[str, Any]) -> None:
        self._get(key)
        self._append({"event": "metrics", "key": key, "metrics": metrics})

    def promote(self, key: str, to: Stage, *, actor: str, reason: str,
                approval: dict[str, Any] | None = None) -> ModelRecord:
        with self._exclusive():
            return self._promote(key, to, actor=actor, reason=reason, approval=approval)

    def _promote(self, key: str, to: Stage, *, actor: str, reason: str,
                 approval: dict[str, Any] | None) -> ModelRecord:
        rec = self._get(key)
        if to not in _ALLOWED[rec.stage]:
            raise ValueError(f"{key}: {rec.stage.value} -> {to.value} is not an allowed transition")
        if to is Stage.APPROVED:
            if actor.startswith(("federation:", "pipeline:", "agent:", "analyst:")):
                raise ApprovalRequired(f"{actor} cannot approve models")
            approval = self._verified(approval, key, "approve")
            # one approved version per model id: the previous champion is retired
            for other in self.records().values():
                if other.model_id == rec.model_id and other.stage is Stage.APPROVED:
                    self._append({"event": "transition", "key": other.key, "from": "approved", "to": "retired",
                                  "actor": actor, "reason": f"superseded by {key}"})
        self._append({"event": "transition", "key": key, "from": rec.stage.value, "to": to.value,
                      "actor": actor, "reason": reason, "approval": approval})
        return self._get(key)

    def _verified(self, approval: dict[str, Any] | None, key: str, decision: str) -> dict[str, Any]:
        """Authenticated human authorisation: a signed token from a registered approver."""
        if self.approvers is None:
            raise ApprovalRequired("no approver registry configured: approvals and rollbacks are disabled")
        if not approval or "token" not in approval or "signature" not in approval:
            raise ApprovalRequired("approval requires a signed approver token")
        from app.learning.approvals import ApprovalInvalid
        try:
            who = self.approvers.verify(approval["token"], bytes.fromhex(approval["signature"]),
                                        model_key=key, decision=decision)
        except (ApprovalInvalid, ValueError) as e:
            raise ApprovalRequired(str(e)) from e
        return {**approval["token"], "verified_approver": who, "signature": approval["signature"]}

    def rollback(self, model_id: str, *, actor: str, reason: str,
                 approval: dict[str, Any] | None = None) -> ModelRecord | None:
        """Retire the approved version and restore its approved parent, if any.
        Requires a signed rollback token for the version being retired."""
        with self._exclusive():
            return self._rollback(model_id, actor=actor, reason=reason, approval=approval)

    def _rollback(self, model_id: str, *, actor: str, reason: str,
                  approval: dict[str, Any] | None) -> ModelRecord | None:
        recs = self.records()
        cur = next((r for r in recs.values() if r.model_id == model_id and r.stage is Stage.APPROVED), None)
        if cur is None:
            raise ValueError(f"no approved version of {model_id}")
        verified = self._verified(approval, cur.key, "rollback")
        self._append({"event": "transition", "key": cur.key, "from": "approved", "to": "retired",
                      "actor": actor, "reason": f"rollback: {reason}", "approval": verified})
        parent = recs.get(f"{model_id}@{cur.parent}") if cur.parent else None
        if parent and parent.approvals:
            self._append({"event": "transition", "key": parent.key, "from": "retired", "to": "approved",
                          "actor": actor, "reason": f"restored by rollback of {cur.key}",
                          "approval": {**parent.approvals[-1], "restored": True}})
            return self._get(parent.key)
        return None

    def champion(self, model_id: str) -> ModelRecord | None:
        return next((r for r in self.records().values() if r.model_id == model_id and r.stage is Stage.APPROVED), None)

    def challengers(self, model_id: str) -> list[ModelRecord]:
        return [r for r in self.records().values()
                if r.model_id == model_id and r.stage in (Stage.SHADOW, Stage.CANDIDATE)]

    def lineage(self, key: str) -> list[str]:
        recs, out = self.records(), []
        cur = recs.get(key)
        while cur is not None and cur.key not in out:          # cycle-safe
            out.append(cur.key)
            cur = recs.get(f"{cur.model_id}@{cur.parent}") if cur.parent else None
        return out

    def _get(self, key: str) -> ModelRecord:
        recs = self.records()
        if key not in recs:
            raise KeyError(key)
        return recs[key]
