"""Validated input domains for RC2 v0.4.0 policy, borrower, economics and appetite inputs.

One schema is shared by the Lending Lab and the institutional product API, so the same
input is either accepted with the same meaning everywhere or rejected with a clear error.
Every field has a declared type and domain; enumerations are checked by value; integers
must be whole numbers; attribution-only switches are rejected in admissible mode.
"""
from __future__ import annotations

import math
from dataclasses import fields
from typing import Any

from app.rc2.v3 import lifecycle as lc

SCHEMA_VERSION = "rc2-v0.4.0-inputs-1"


class InputError(ValueError):
    """An input outside its declared domain."""


# kind, domain
_POLICY: dict[str, tuple[str, Any]] = {
    "monitoring": ("enum", ("cri", "cri_fixed_grace", "conventional", "none")),
    "recovery": ("enum", ("selective", "sell_all")),
    "maintenance_ltv": ("float", (0.01, 0.99)),
    "restore_ltv": ("float_or_none", (0.01, 0.99)),
    "restore_ratio": ("float", (0.01, 1.0)),
    "restore_to": ("enum", ("call_clear", "escalation_clear", "warning_clear")),
    "monitor_every": ("int", (1, 21)),
    "escalation_lead": ("int", (1, 63)),
    "warning_horizon": ("int", (1, 252)),
    "immediate_threshold": ("bool", None),
    "origination_capacity": ("float_or_none", (0.0, 1e13)),
    "legacy_v03_restoration": ("attribution", None),
    "legacy_v031_scheduler": ("attribution", None),
    "wait_grid": ("int_tuple", (1, 252)),
}
_BORROWER: dict[str, tuple[str, Any]] = {f.name: (("str", 200) if f.name == "label" else ("float", (0.0, 1.0)))
                                         for f in fields(lc.Borrower)}
_ECON: dict[str, tuple[str, Any]] = {
    "funding_rate": ("float", (0.0, 1.0)), "servicing_rate": ("float", (0.0, 0.2)),
    "recovery_cost_rate": ("float", (0.0, 0.2)), "capital_ratio": ("float_or_none", (0.0001, 1.0)),
    "label": ("str", 200)}


def _num(v: Any, name: str) -> float:
    # Strict types (F46): a boolean, a numeric string or any other coercible value is
    # rejected rather than reinterpreted.
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise InputError(f"{name} must be a number (got {type(v).__name__})")
    x = float(v)
    if not math.isfinite(x):
        raise InputError(f"{name} must be finite")
    return x


def _parse(spec: dict[str, tuple[str, Any]], d: dict[str, Any] | None, name: str, admissible: bool) -> dict[str, Any]:
    d = dict(d or {})
    bad = sorted(set(d) - set(spec))
    if bad:
        raise InputError(f"unknown {name} inputs: {bad}")
    out: dict[str, Any] = {}
    for k, v in d.items():
        kind, dom = spec[k]
        if v is None or v == "":
            if kind.endswith("or_none"):
                out[k] = None
            continue
        if kind == "enum":
            if not isinstance(v, str) or v not in dom:
                raise InputError(f"{name}.{k} must be one of {list(dom)}")
            out[k] = v
        elif kind in ("bool", "attribution"):
            if not isinstance(v, bool):
                raise InputError(f"{name}.{k} must be true or false")
            if kind == "attribution" and v and admissible:
                raise InputError(f"{name}.{k} reproduces a corrected defect for attribution only; it is not "
                                 "allowed in admissible mode")
            out[k] = v
        elif kind == "int":
            x = _num(v, f"{name}.{k}")
            if x != int(x):
                raise InputError(f"{name}.{k} must be a whole number")
            if not dom[0] <= x <= dom[1]:
                raise InputError(f"{name}.{k} must be between {dom[0]} and {dom[1]}")
            out[k] = int(x)
        elif kind == "int_tuple":
            if not isinstance(v, (list, tuple)) or not v:
                raise InputError(f"{name}.{k} must be a non-empty list of whole numbers")
            vals = []
            for i in v:
                x = _num(i, f"{name}.{k}")
                if x != int(x) or not dom[0] <= x <= dom[1]:
                    raise InputError(f"{name}.{k} entries must be whole numbers between {dom[0]} and {dom[1]}")
                vals.append(int(x))
            out[k] = tuple(sorted(set(vals)))
        elif kind == "str":
            out[k] = str(v)[:dom]
        else:
            x = _num(v, f"{name}.{k}")
            if not dom[0] <= x <= dom[1]:
                raise InputError(f"{name}.{k} must be between {dom[0]} and {dom[1]}")
            out[k] = x
    return out


def policy(d: dict[str, Any] | None, admissible: bool = True) -> lc.Policy:
    return lc.Policy(**_parse(_POLICY, d, "monitoring", admissible))


def borrower(d: dict[str, Any] | None) -> lc.Borrower:
    b = lc.Borrower(**_parse(_BORROWER, d, "borrower", True))
    if b.p_cure_full + b.p_cure_partial > 1 + 1e-12:
        raise InputError("borrower.p_cure_full + p_cure_partial must not exceed 1")
    if b.p_repay_maturity + b.p_refinance_maturity + b.p_paydown_refinance > 1 + 1e-12:
        raise InputError("borrower maturity probabilities must not sum above 1")
    return b


def economics(d: dict[str, Any] | None) -> lc.Economics:
    return lc.Economics(**_parse(_ECON, d, "economics", True))


def appetite(d: dict[str, Any] | None) -> Any:
    from app.rc2.v3.engine import Appetite
    spec: dict[str, tuple[str, Any]] = {f.name: ("float_or_none", (0.0, 1.0)) for f in fields(Appetite)}
    spec["approved"] = ("bool", None)
    spec["label"] = ("str", 200)
    return Appetite(**_parse(spec, d, "appetite", True))


def describe() -> dict[str, Any]:
    """Machine-readable schema (published in the API documentation)."""
    def j(spec: dict[str, tuple[str, Any]]) -> dict[str, Any]:
        return {k: {"type": kind, "domain": (list(dom) if isinstance(dom, tuple) else dom)} for k, (kind, dom) in
                spec.items()}
    from app.rc2.v3.engine import Appetite
    return {"version": SCHEMA_VERSION, "monitoring": j(_POLICY), "borrower": j(_BORROWER), "economics": j(_ECON),
            "appetite": {**{f.name: {"type": "float_or_none", "domain": [0.0, 1.0]} for f in fields(Appetite)
                            if f.name not in ("approved", "label")},
                         "approved": {"type": "bool"}, "label": {"type": "str"}},
            "attribution_only": ["legacy_v03_restoration", "legacy_v031_scheduler"]}
