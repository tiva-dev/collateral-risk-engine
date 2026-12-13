"""Lending Lab: advisory, research-only origination experiments on the actual engines.

Nothing here lends, liquidates or writes tenant data. Every figure returned is an
engine output (``app/rc2/assess.py``) with the seed, configuration hash, contract,
lender policy and input-data hash needed to reproduce it.
"""
from __future__ import annotations

import math
from dataclasses import fields, replace
from datetime import date
from typing import Any

import numpy as np

from app.lab.data import (
    CCY,
    COMPOSITES,
    DATASETS,
    LabDataError,
    build_position,
    dataset,
    instruments,
)
from app.rc2.assess import (
    FIXED_RULES,
    METHODS,
    SENSITIVITY_KNOBS,
    LenderPolicy,
    assess,
    attribution,
)
from app.rc2.contract import INTEREST_TREATMENTS, ContractTerms

MAX_PATHS = 2000
MAX_METHODS = 7
MAX_SENS_POINTS = 8
NGX_SIZES = (500e3, 1e6, 5e6, 10e6, 50e6, 100e6, 2e9)
US_SIZES = (25e3, 250e3, 2.5e6, 25e6, 250e6)
PRESETS = {
    "US": {"single": ["AAPL", "MSFT", "JPM", "XOM", "NVDA", "TSLA", "SPY", "QQQ", "TLT"],
           "portfolios": {"diversified": {"AAPL": .2, "MSFT": .2, "JPM": .2, "XOM": .2, "SPY": .2},
                          "etf": {"SPY": .5, "QQQ": .3, "TLT": .2}}},
    "NGX": {"single": ["GTCO", "ZENITHBANK", "ACCESSCORP", "UBA", "MTNN", "DANGCEM", "SEPLAT", "AIRTELAFRI"],
            "portfolios": {"banks": {"GTCO": .25, "ZENITHBANK": .25, "ACCESSCORP": .25, "UBA": .25},
                           "mixed": {"MTNN": .25, "DANGCEM": .25, "GTCO": .25, "SEPLAT": .25},
                           "telco": {"MTNN": .6, "AIRTELAFRI": .4}}},
    "CRYPTO": {"single": ["BTC", "ETH", "SOL", "XRP", "LTC"],
               "portfolios": {"majors": {"BTC": .6, "ETH": .4}, "basket": {"BTC": .4, "ETH": .3, "SOL": .15,
                                                                          "XRP": .15}}},
}
CONTRACT_TEMPLATES = {
    "one_year_capitalised": {"tenor_days": 365, "interest_treatment": "capitalised"},
    "short_term_serviced": {"tenor_days": 90, "interest_treatment": "serviced"},
    "one_year_prepaid": {"tenor_days": 365, "interest_treatment": "prepaid"},
    "one_year_simple_at_maturity": {"tenor_days": 365, "interest_treatment": "accrued_simple"},
}
INPUT_EFFECTS = [
    ("Collateral size", ("Changes the participation-capped exit: larger positions take longer to sell, which "
     "raises the stressed recovery haircut and the margin-call level.")),
    ("Interest treatment and rate", ("Set the obligation path. Two channels: (1) the margin-call level discounts "
     "recovery proceeds by obligation growth over the exit, so for slow exits (large or thin positions) "
     "capitalised interest and higher rates lower capacity materially, while a fast exit is barely "
     "affected; (2) the term intervention profile (margin-call probability over 1 and 3 months, and the "
     "date the margin call is reached on obligation growth alone): capitalised interest drifts towards "
     "the margin call, serviced interest does not.")),
    ("Loan duration", ("Determines the term over which obligation growth and the drift date are measured; "
     "capacity itself is set by the room before an intervention is needed now and by the recovery value.")),
    ("Fees and prepaid interest", ("Change cash disbursed for a given obligation (financed fees, prepaid "
     "interest); a periodic fee accrues like interest.")),
    ("Grace, execution delay, settlement", ("Enter the recovery simulation: longer grace or settlement lowers "
     "margin-call and forced levels and therefore capacity.")),
    ("Participation rate", ("Caps sales per session; lower participation lengthens the exit.")),
    ("Institutional ceiling", ("A lender limit applied after risk capacity; it never raises risk capacity.")),
    ("Borrower cure, refinancing", ("Lifecycle-validation scenario inputs; they do not change origination "
     "capacity, which is set before any borrower response.")),
    ("Methodology", ("RC1 is frozen. RC2 corrects the first-passage liquidity state and uses the actual "
     "contract path. Fixed rules are public references whose risk is measured by the RC2 engine.")),
]


def _num(x: Any, name: str, lo: float, hi: float) -> float:
    # Strict types (F46): booleans, numeric strings and other coercible values are rejected.
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise LabDataError(f"{name} must be a number (got {type(x).__name__})")
    v = float(x)
    if not (math.isfinite(v) and lo <= v <= hi):
        raise LabDataError(f"{name} must be between {lo} and {hi}")
    return v


def parse_contract(d: dict[str, Any] | None, market: str) -> ContractTerms:
    d = dict(d or {})
    ngn = market == "NGX" or market.endswith("@NGN")          # naira loans
    base: dict[str, Any] = {"annual_rate": 0.25 if ngn else 0.10}
    if d.get("template"):
        if d["template"] not in CONTRACT_TEMPLATES:
            raise LabDataError(f"template must be one of {sorted(CONTRACT_TEMPLATES)}")
        base.update(CONTRACT_TEMPLATES[d.pop("template")])
    names = {f.name for f in fields(ContractTerms)}
    unknown = set(d) - names
    if unknown:
        raise LabDataError(f"unknown contract inputs: {sorted(unknown)}")
    base.update({k: v for k, v in d.items() if v not in (None, "")})
    if base.get("interest_treatment") and base["interest_treatment"] not in INTEREST_TREATMENTS:
        raise LabDataError(f"interest_treatment must be one of {INTEREST_TREATMENTS}")
    for k in ("tenor_days", "accrual_period_days", "margin_call_grace_sessions", "liquidation_delay_sessions",
              "settlement_days"):
        if k in base:
            x = _num(base[k], k, 0 if k != "tenor_days" else 1, 3650)
            if x != int(x):
                raise LabDataError(f"{k} must be a whole number")
            base[k] = int(x)
    for k in ("annual_rate", "upfront_fee_rate", "periodic_fee_rate"):
        if k in base:
            base[k] = _num(base[k], k, 0, 2)
    for k in ("servicing_reliability", "cure_probability"):
        if k in base:
            base[k] = _num(base[k], k, 0, 1)
    for k in ("fee_financed", "refinancing_allowed"):
        if k in base and not isinstance(base[k], bool):
            raise LabDataError(f"{k} must be true or false")
    try:
        return ContractTerms(**base)
    except (TypeError, ValueError) as exc:
        raise LabDataError(str(exc)) from exc


def parse_policy(d: dict[str, Any] | None) -> LenderPolicy:
    d = dict(d or {})
    lp = LenderPolicy()
    for k in ("listed_equity_ltv", "etf_ltv", "crypto_ltv", "portfolio_cap", "capacity_utilisation", "lifetime_el_budget",
              "max_intervention_probability_term"):
        if d.get(k) not in (None, ""):
            lp = replace(lp, **{k: _num(d[k], k, 0, 1)})
    if d.get("max_participation_rate") not in (None, ""):
        lp = replace(lp, max_participation_rate=_num(d["max_participation_rate"], "max_participation_rate", 0.001, 1))
    return lp


def _date(x: Any) -> date | None:
    if x in (None, "", "latest"):
        return None
    try:
        return date.fromisoformat(str(x))
    except ValueError as exc:
        raise LabDataError("as_of must be YYYY-MM-DD or 'latest'") from exc


def _vols(v: Any) -> dict[str, float] | None:
    """Per-instrument volume multipliers of a hypothetical scenario (0.01 to 100)."""
    if not v:
        return None
    if not isinstance(v, dict) or len(v) > 100:
        raise LabDataError("volume_multipliers must map at most 100 symbols to multipliers")
    return {str(k).upper(): _num(x, f"volume_multipliers[{k}]", 0.01, 100) for k, x in v.items()}


def _common(req: dict[str, Any], price_overlay: dict[str, Any] | None = None
            ) -> tuple[str, Any, ContractTerms, LenderPolicy, int, int | None]:
    market = str(req.get("market", "")).upper()
    from app.lab.data import is_market
    if not is_market(market):
        raise LabDataError(f"market must be one of {sorted(DATASETS) + sorted(COMPOSITES)}, or a dollar market with "
                           "@NGN for a naira loan")
    va = str(req.get("volume_assumption", "observed_only"))
    if va != "observed_only" and not (va.startswith("assume_") and va.endswith("d")
                                       and va[7:-1].isdigit() and 1 <= int(va[7:-1]) <= 250):
        raise LabDataError("volume_assumption must be observed_only or assume_<N>d (N sessions at 10%)")
    pos = build_position(market, list(req.get("positions") or []), _date(req.get("as_of")), va,
                         _num(req.get("volume_multiplier", 1.0), "volume_multiplier", 0.01, 100),
                         price_overlay=price_overlay, supplement=req.get("feed_supplement"),
                         quotes=req.get("quotes"), volume_multipliers=_vols(req.get("volume_multipliers")),
                         fx_history=req.get("fx_history"), currency_conversion=req.get("currency_conversion"))
    n_paths = int(_num(req.get("n_paths", 1000), "n_paths", 200, MAX_PATHS))
    seed = None if req.get("seed") in (None, "") else int(_num(req["seed"], "seed", 0, 2**62))
    return market, pos, parse_contract(req.get("contract"), market), parse_policy(req.get("policy")), n_paths, seed


def meta() -> dict[str, Any]:
    return {"markets": {m: {"dataset": DATASETS[m], "currency": CCY[m],
                            "sizes": NGX_SIZES if m == "NGX" else US_SIZES, "presets": PRESETS[m]} for m in DATASETS},
            "methods": list(METHODS), "fixed_rules": {k: {"initial_ltv": a, "maintenance_ltv": b, "label": c}
                                                      for k, (a, b, c) in FIXED_RULES.items()},
            "contract_defaults": ContractTerms().to_dict(), "contract_templates": CONTRACT_TEMPLATES,
            "interest_treatments": list(INTEREST_TREATMENTS), "lender_policy_defaults": vars(LenderPolicy()),
            "sensitivity_knobs": SENSITIVITY_KNOBS, "input_effects": [{"input": a, "effect": b} for a, b in INPUT_EFFECTS],
            "limits": {"max_paths": MAX_PATHS, "max_methods": MAX_METHODS, "max_sensitivity_points": MAX_SENS_POINTS},
            "status": "advisory research only: no lending, no liquidation, no tenant data"}


def list_instruments(market: str) -> dict[str, Any]:
    m = market.upper()
    if m not in DATASETS:
        raise LabDataError(f"market must be one of {sorted(DATASETS)}")
    return {"market": m, "dataset": dataset(m)["meta"], "instruments": instruments(m)}


# Gate #69 / F7: the v0.2 methods (RC1, RC2 v0.2, fixed rules) are research comparators,
# quarantined behind operator-only routes. Their outputs are never lending decisions; the
# decision surface is RC2 v0.4.0 (``v3_decision``) and the institutional product.
LEGACY_LABEL = ("QUARANTINED LEGACY RESEARCH SURFACE (v0.2 methods, operator-only): not a lending decision; "
                "the decision engine is RC2 v0.4.0")


def evaluate(req: dict[str, Any]) -> dict[str, Any]:
    _market, pos, c, lp, n_paths, seed = _common(req)
    methods = list(req.get("methods") or ["rc1", "rc2", "fixed_regT_50"])
    if not methods or len(methods) > MAX_METHODS or any(m not in METHODS for m in methods):
        raise LabDataError(f"methods: 1 to {MAX_METHODS} of {list(METHODS)}")
    results = [assess(pos, m, c, lp, n_paths=n_paths, seed=seed, trace=True) for m in methods]
    adm = admission(req, pos)
    for r in results:
        _admit(r, adm)
    return {"position": pos.data_notes, "results": results, "admission": adm,
            "status": "advisory research only: no lending, no liquidation",
            "legacy_surface": LEGACY_LABEL}


def admission(req: dict[str, Any], pos: Any) -> dict[str, Any]:
    """Gate #69 at the v0.2 Lab boundary. Assumed or scaled volume is a hypothetical stress
    input; otherwise each holding is checked against the eligibility contract."""
    from app.candidate.engine import data_key
    from app.rc2.eligibility import check_instrument
    va = str(req.get("volume_assumption", "observed_only"))
    vm = float(req.get("volume_multiplier", 1.0))
    if va != "observed_only" or vm != 1.0:
        return {"admissible": False, "mode": "hypothetical_stress",
                "reason": f"volume assumption {va}, multiplier {vm}: hypothetical inputs, not evidence"}
    from app.markets.rc2_profiles import profile_for_exchange
    market = str(req.get("market", "")).upper()
    el = [check_instrument(h.asset_id, getattr(profile_for_exchange(h.exchange), "code", None) or market,
                           pos.bars.get(data_key(h), []), pos.decision_date, h.currency, pos.currency,
                           calendar_market=pos.grid_market).as_dict() for h in pos.holdings]
    return {"admissible": all(e["eligible"] for e in el), "mode": "admissible", "eligibility": el}


def _admit(r: dict[str, Any], adm: dict[str, Any]) -> None:
    """Successor (RC2) results are withheld when the data is unsupported; frozen RC1 and the
    public fixed rules keep their reproducible numbers, labelled."""
    r["admissible"] = adm["admissible"]
    if adm["admissible"]:
        return
    if r.get("method", "").startswith("rc2"):
        keep = {k: r.get(k) for k in ("method", "decision_date", "collateral_value", "currency")}
        r.clear()
        r.update(keep)
        r["status"] = ("UNSUPPORTED_DATA" if adm["mode"] == "admissible" else "HYPOTHETICAL_STRESS")
        r["admissible"] = False
        r["note"] = ("no numerical capacity for unsupported data (gate #69)" if adm["mode"] == "admissible" else
                     "hypothetical volume: run the v0.3 decision in hypothetical_stress mode for labelled scenarios")
    else:
        r["label"] = ("frozen reference reproduction; not an admissible assessment under gate #69"
                      if r.get("method") == "rc1" else "public fixed rule; not an admissible assessment under gate #69")


def run_attribution(req: dict[str, Any]) -> dict[str, Any]:
    _market, pos, c, lp, n_paths, seed = _common(req)
    method = str(req.get("method", "rc1"))
    if method not in METHODS:
        raise LabDataError(f"method must be one of {list(METHODS)}")
    return {"position": pos.data_notes, "attribution": attribution(pos, method, c, lp, n_paths=min(n_paths, 1000),
                                                                    seed=seed), "legacy_surface": LEGACY_LABEL}


def sensitivity(req: dict[str, Any]) -> dict[str, Any]:
    knob = str(req.get("knob", ""))
    if knob not in SENSITIVITY_KNOBS:
        raise LabDataError(f"knob must be one of {sorted(SENSITIVITY_KNOBS)}")
    values = list(req.get("values") or [])
    if not 1 <= len(values) <= MAX_SENS_POINTS:
        raise LabDataError(f"give 1 to {MAX_SENS_POINTS} values")
    methods = list(req.get("methods") or ["rc1", "rc2"])
    if any(m not in METHODS for m in methods) or len(methods) > 3:
        raise LabDataError("up to 3 methods")
    rows = []
    for x in values:
        r = dict(req)
        r["contract"] = dict(req.get("contract") or {})
        r["policy"] = dict(req.get("policy") or {})
        cfg_over: dict[str, Any] = {}
        scale = 1.0
        if knob == "position_value":
            legs = list(req.get("positions") or [])
            if not legs or any(p.get("market_value") in (None, "") for p in legs):
                raise LabDataError("position_value sensitivity needs every security given by market value")
            base = sum(float(p["market_value"]) for p in legs)
            if base <= 0:
                raise LabDataError("position_value sensitivity needs positive market values")
            scale = _num(x, knob, 1, 1e13) / base
        elif knob in ("annual_rate", "tenor_days"):
            r["contract"][knob] = x
        elif knob == "max_participation_rate":
            r["policy"][knob] = x
        elif knob == "lender_max_ltv":
            r["policy"]["listed_equity_ltv"] = x
        elif knob == "volume_multiplier":
            r["volume_multiplier"] = x
        else:
            lo, hi = {"headroom_sessions": (1, 60), "headroom_confidence": (0.5, 0.999),
                      "margin_call_confidence": (0.5, 0.999), "no_fill_share_of_stale": (0, 1)}[knob]
            v = _num(x, knob, lo, hi)
            cfg_over = {knob: int(v)} if knob == "headroom_sessions" else {knob: v}
            if knob == "headroom_sessions":
                cfg_over["headroom_mode"] = "fixed"
        _market, pos, c, lp, n_paths, seed = _common(r)
        if scale != 1.0:
            pos = build_position(_market, [dict(p, market_value=float(p["market_value"]) * scale)
                                           for p in req["positions"]], _date(req.get("as_of")),
                                 str(req.get("volume_assumption", "observed_only")),
                                 float(r.get("volume_multiplier", 1.0)))
        row: dict[str, Any] = {"value": x}
        for m in methods:
            res = assess(pos, m, c, lp, n_paths=n_paths, seed=seed, trace=False, cfg_over=cfg_over or None)
            row[m] = {k: res.get(k) for k in ("approved_ltv", "risk_supported_ltv", "institutional_ceiling_ltv",
                                              "binding", "error")}
            row[m]["p_margin_call_within"] = (res.get("intervention") or {}).get("p_margin_call_within")
            row[m]["sessions_to_margin_call_on_obligation_growth_alone"] = (res.get("intervention") or {}).get(
                "sessions_to_margin_call_on_obligation_growth_alone")
        rows.append(row)
    return {"knob": knob, "label": SENSITIVITY_KNOBS[knob], "rows": rows, "legacy_surface": LEGACY_LABEL,
            "note": "Each value is a full engine re-evaluation with the same seed and data; "
                    "engine parameters changed here are experiments, not RC1 or RC2 settings."}



# ------------------------------------------------------------------ RC2 v0.3 decision

def _sanitize(x: Any) -> Any:
    import numpy as np
    if isinstance(x, dict):
        return {str(k): _sanitize(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_sanitize(v) for v in x]
    if isinstance(x, np.bool_):
        return bool(x)
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, np.floating):
        v = float(x)
        return v if math.isfinite(v) else None
    if isinstance(x, float) and not math.isfinite(x):
        return None
    if isinstance(x, np.ndarray):
        return _sanitize(x.tolist())
    if isinstance(x, date):
        return x.isoformat()
    return x


def _v3_inputs(req: dict[str, Any], price_overlay: dict[str, Any] | None = None) -> tuple[Any, ...]:
    market, pos, c, lp, n_paths, seed = _common(req, price_overlay)
    mode = str(req.get("mode", "admissible"))
    if mode not in ("admissible", "hypothetical_stress"):
        raise LabDataError("mode must be admissible or hypothetical_stress")
    if pos.data_notes.get("price_overlay") and mode == "admissible":
        raise LabDataError("prices under a sandbox market overlay are hypothetical: set mode to hypothetical_stress")
    if mode == "admissible" and (str(req.get("volume_assumption", "observed_only")) != "observed_only"
                                 or float(req.get("volume_multiplier", 1.0)) != 1.0):
        raise LabDataError("assumed or scaled volume is a hypothetical stress input: set mode to hypothetical_stress "
                           "(results are never lending decisions)")
    from app.rc2.v3 import schema as SCH
    try:
        borrower = SCH.borrower(req.get("borrower"))
        policy = SCH.policy(req.get("monitoring"), admissible=(mode == "admissible"))
        from app.lab.data import loan_currency
        econ = SCH.economics(req.get("economics") or {"funding_rate": 0.20 if loan_currency(market) == "NGN"
                                                      else 0.05})
    except SCH.InputError as exc:
        raise LabDataError(str(exc)) from exc
    liquidity = {str(k).upper(): _num(v, f"liquidity[{k}]", 1, 1e13) for k, v in (req.get("liquidity") or {}).items()}
    cash = _num(req.get("cash", 0.0), "cash", 0, 1e13)
    partial = bool(req.get("allow_partial_collateral", False))
    return market, pos, c, lp, n_paths, seed, mode, borrower, policy, econ, liquidity, cash, partial


def _v3_model(pos: Any, c: Any, lp: Any, n_paths: int, seed: int | None, cash: float, liquidity: dict[str, float],
              mode: str, partial: bool, policy: Any, surfaces: bool = True, surface_paths: int = 1000) -> Any:
    from app.rc2.v3 import engine as V3
    return V3.build(pos, c, lp, paths=min(n_paths, MAX_PATHS), seed=seed, cash=cash, liquidity=liquidity or None,
                    mode=mode, allow_partial_collateral=partial, policy=policy, build_surfaces=surfaces,
                    surface_paths=surface_paths)


def v3_decision(req: dict[str, Any], price_overlay: dict[str, Any] | None = None) -> dict[str, Any]:
    """RC2 v0.3.1 lending decision under the institution-selected policy (default: the
    approved CRI five-stage policy), with labelled comparators, profiles at the recommended,
    requested and ceiling amounts, independent-path verification, the frontier and
    controlled comparisons. Unsupported data returns UNSUPPORTED_DATA (no numbers)."""
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    (_market, pos, c, lp, n_paths, seed, mode, borrower, policy, econ, liquidity, cash,
     partial) = _v3_inputs(req, price_overlay)
    from app.rc2.v3 import schema as SCH
    try:
        appetite = SCH.appetite(req.get("appetite"))
    except SCH.InputError as exc:
        raise LabDataError(str(exc)) from exc
    opts = dict(req.get("options") or {})
    requested = req.get("requested_amount")
    try:
        m = _v3_model(pos, c, lp, n_paths, seed, cash, liquidity, mode, partial, policy,
                      surface_paths=int(_num(opts.get("surface_paths", 1000), "surface_paths", 100, 4000)))
    except UnsupportedData as exc:
        return _sanitize({**exc.payload(), "position": pos.data_notes,
                          "advisory": "advisory research only: no lending, no liquidation"})
    except ValueError as exc:
        raise LabDataError(str(exc)) from exc
    out = V3.decision(m, appetite, borrower, policy, econ, lp,
                      rounding=(None if req.get("rounding") in (None, "") else _num(req["rounding"], "rounding", 1, 1e9)),
                      with_frontier=bool(opts.get("frontier", True)), with_compare=bool(opts.get("compare", True)),
                      requested_amount=(None if requested in (None, "") else
                                        _num(requested, "requested_amount", 0, 1e13)),
                      with_comparators=bool(opts.get("comparators", True)),
                      verify=bool(opts.get("independent_verification", True)),
                      escalate=bool(opts.get("precision_escalation", True)))
    if opts.get("recovery_validation", True):
        rv = V3.recovery_validation(m, k=8, m_direct=1500, policy=policy if policy.monitoring == "cri" else None)
        out["recovery_validation"] = {k: ({q: w for q, w in v.items() if q != "rows"} if isinstance(v, dict) else v)
                                      for k, v in rv.items()}
    out["position"] = pos.data_notes
    out["liquidity_scenario"] = liquidity or None
    out["advisory"] = "advisory research only: no lending, no liquidation"
    return _sanitize(out)


def _ttc_policy(req: dict[str, Any]) -> Any:
    from app.rc2.v3 import ttc as T
    js = dict(req.get("time_to_cash") or {})
    bad = sorted(set(js) - {"confidence", "first_month_call_share"})
    if bad:
        raise LabDataError(f"unknown time_to_cash fields: {bad}")
    return T.TTCPolicy(confidence=_num(js.get("confidence", 0.99), "time_to_cash.confidence", 0.9, 0.999),
                       first_month_call_share=_num(js.get("first_month_call_share", 0.10),
                                                   "time_to_cash.first_month_call_share", 0.01, 0.5))


# Empirical qualification of the time-to-cash method by market: a market is "qualified" once its
# backtest and calibration on real history have passed; until then decisions say so.
# Markets not listed here are qualified (US, NGX, US+CRYPTO and the naira loans on dollar
# collateral; approvals and their evidence: docs/governance/MARKET_QUALIFICATIONS.md).
MARKET_QUALIFICATION = {
                        "CRYPTO": "provisional: replayed on real prices from 2021 to 2026 with monitoring every 15 "
                                  "minutes, 1 of 2,278 loans lost money (3.9% of the loan, a 15-minute crash in June "
                                  "2023 after a warning 5 days earlier); in the March 2020 crash (daily prices only) "
                                  "6 of 480 did; a side-by-side with a fixed 50% lender under the same monitoring is "
                                  "pending"}


# Instruments accepted before their own validation is approved: any decision holding one says
# "provisional" with this evidence (9 Dec 2026; docs/research/STABLECOIN_PROTOCOL.md).
INSTRUMENT_QUALIFICATION = {
    "USDT": ("provisional: USDT (a dollar stablecoin) failed the engine's own bad-case check on 9 Dec 2026 (its "
             "real 5-session low beat the model's 1-in-100 on 3.2% of dates, limit 2%); a de-peg method tested on "
             "15-minute prices on 10 Dec 2026 passed for USDT, and awaits approval and building into the engine"),
    "USDG": ("provisional: USDG (Paxos Global Dollar) passed the de-peg method's tests on 15-minute prices on "
             "10 Dec 2026 (55 dates, 247 loans, none lost) on 15 months of history with no de-peg of its own; the "
             "method awaits approval and building into the engine, which still uses its own bad case"),
    "USDC": ("provisional: USDC failed the de-peg method's replay on 15-minute prices on 10 Dec 2026: a loan "
             "opened during its March 2023 de-peg lost 9.3% (1 of 1,944 loans)"),
    "OUSD": ("provisional: OUSD (Open USD, launched 30 Sep 2026) has too little price history to be tested")}


def method_applied(market: str, symbols: list[str]) -> list[str]:
    """Instruments added to a market's dataset after the method was tested (the dataset records
    them under ``extends.added``): the same method is applied to each one's own data (founder,
    10 Dec 2026: test on a subset, apply across stocks and markets); decisions say so instead of
    calling them tested."""
    from app.lab.data import components, dataset
    added: dict[str, set[str]] = {}
    for m_ in components(market):
        try:
            added[m_] = set(((dataset(m_).get("meta") or {}).get("extends") or {}).get("added") or {})
        except Exception:  # noqa: BLE001, S112 - no dataset for this market on this service
            continue
    out: set[str] = set()
    for x in symbols:
        exch, _, sym = x.rpartition(":")
        # the holding's market from its exchange (crypto "BTC" is not the US trust "BTC")
        hm = ("CRYPTO" if exch.upper() in ("CRYPTO", "ALPACA_CRYPTO") else "NGX" if exch.upper() == "NGX"
              else "US" if exch else None)
        cands = [hm] if hm else list(added)
        if any(sym in added.get(c, set()) for c in cands):
            out.add(sym)
    return sorted(out)


def qualification(market: str, symbols: list[str]) -> str:
    """The decision's qualification: the market's, or an instrument's provisional evidence. The
    method is the market's; instruments added after it was tested are recorded in the decision's
    evidence (``instruments_added_after_validation``), not as a label (founder, 11 Dec 2026)."""
    q = MARKET_QUALIFICATION.get(market, "qualified")
    extra = [INSTRUMENT_QUALIFICATION[s_.split(":")[1] if ":" in s_ else s_] for s_ in symbols
             if (s_.split(":")[1] if ":" in s_ else s_) in INSTRUMENT_QUALIFICATION]
    if not extra:
        return q
    return "; ".join(dict.fromkeys(([q] if q != "qualified" else []) + extra))


def ttc_decision(req: dict[str, Any], price_overlay: dict[str, Any] | None = None) -> dict[str, Any]:
    """CRI's lending decision by time-to-cash (adopted 6 Dec 2026): the starting amount and
    the margin-call level from the time the collateral takes to turn into cash, the bad-case
    fall over that time, selling costs and interest; the approved amount is the lower of that
    and the institution's maximum. Unsupported data returns UNSUPPORTED_DATA (no numbers)."""
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import ttc as T
    (market, pos, c, lp, n_paths, seed, mode, _borrower, policy, _econ, liquidity, cash,
     partial) = _v3_inputs(req, price_overlay)
    tp = _ttc_policy(req)
    requested = req.get("requested_amount")
    try:
        m = _v3_model(pos, c, lp, min(n_paths, 200), seed, cash, liquidity, mode, partial, policy, surfaces=False)
    except UnsupportedData as exc:
        return _sanitize({**exc.payload(), "position": pos.data_notes,
                          "advisory": "advisory research only: no lending, no liquidation"})
    except ValueError as exc:
        raise LabDataError(str(exc)) from exc
    delay = int(policy.delays(c)["call_and_grace"])
    t = T.assess(m, tp, action_delay=delay)
    # Amounts are rounded down to the lending unit (as the simulation's search: 1,000 by default).
    unit = 1000.0 if req.get("rounding") in (None, "") else _num(req["rounding"], "rounding", 1, 1e9)
    start = math.floor(float(t["starting_amount"]) / unit) * unit
    ceiling = math.floor(float(m.ceiling) / unit) * unit
    approved = min(start, ceiling)
    binding = "time-to-cash starting amount" if start <= ceiling else "institutional maximum"
    confirmed = bool(t["independent_rerun"]["confirmed"])
    out: dict[str, Any] = {
        "method": T.METHOD, "engine": V3.ENGINE, "mode": mode, "market": market,
        "decision_status": "CONFIRMED" if confirmed else "UNCONFIRMED",
        "status": ("time-to-cash decision; confirmed by an independent resampling" if confirmed else
                   "time-to-cash decision: the independent resampling disagreed beyond the tolerance"),
        "collateral_value": m.mv, "cri_amount": start, "cri_ltv": start / max(m.mv, 1e-12),
        "cri_capacity_verified_amount": start if confirmed else None,
        "cri_capacity_verification": {"method": "independent resampling", **t["independent_rerun"]},
        "institutional_maximum": ceiling, "approved_amount": approved, "final_amount": approved,
        "binding": binding, "time_to_cash": t,
        "monitoring_reference": {"origination_capacity": start, "origination_recoverable": t["call_amount"],
                                 "call_amount": t["call_amount"], "call_ltv": t["call_ltv"],
                                 "use": "margin call when the obligation exceeds the time-to-cash call amount "
                                        "recomputed at the current state; new draws restricted above the starting "
                                        "amount recomputed at the current state"},
        "constraint_satisfaction": {"constraints": {
            "first_month_call_share": {"value": tp.first_month_call_share, "limit": tp.first_month_call_share,
                                       "ok": True},
            "independent_resampling": {"value": t["independent_rerun"]["difference"],
                                       "limit": t["independent_rerun"]["tolerance"], "ok": confirmed}}},
        "explanation_lines": T.explain(t, CCY.get(market, "")),
        "low_ltv_explanation": T.explain(t, CCY.get(market, "")) if start / max(m.mv, 1e-12) < 0.3 else None,
        "eligibility": getattr(m, "eligibility", None), "excluded_collateral": getattr(m, "excluded", None),
        "position": pos.data_notes, "advisory": "advisory research only: no lending, no liquidation",
        "qualification": qualification(market, [f"{h.exchange}:{h.asset_id}" for h in pos.holdings]),
        "instruments_added_after_validation": method_applied(market, [f"{h.exchange}:{h.asset_id}" for h in pos.holdings])}
    if requested not in (None, ""):
        out["requested_amount"] = _num(requested, "requested_amount", 0, 1e13)
    # The lender's view of margin calls over the term: at the approved amount, at the requested
    # amount when one is given, and across starting LTVs.
    prep = T.prepare(m, delay)
    grid = [round(x, 2) for x in np.arange(0.10, min(0.95, t["call_ltv"]) + 1e-9, 0.05)]
    out["call_outlook"] = {"at_approved": T.call_outlook(prep, approved, t["call_ltv"], ltv_grid=grid)}
    if out.get("requested_amount"):
        out["call_outlook"]["at_requested"] = T.call_outlook(prep, float(out["requested_amount"]), t["call_ltv"])
    out["assessment_outcome"] = V3.assessment_outcome(out)
    return _sanitize(out)


def _initial_state(js: Any, _unused: Any, m: Any) -> dict[str, Any] | None:
    """Validate an existing loan's state (F19) and map per-symbol order quantities onto the
    model's instrument order. Strict types; unknown keys are refused."""
    if not js:
        return None
    if not isinstance(js, dict):
        raise LabDataError("initial_state must be an object")
    bad = sorted(set(js) - {"principal", "accrued", "arrears", "days_elapsed", "pending", "open_order"})
    if bad:
        raise LabDataError(f"unknown initial_state fields: {bad}")
    out: dict[str, Any] = {}
    for k in ("principal", "accrued", "arrears", "days_elapsed"):
        if k in js:
            out[k] = _num(js[k], f"initial_state.{k}", 0, 1e13)
    out["pending"] = [[int(_num(a, "initial_state.pending sessions", 1, 60)), _num(b, "initial_state.pending amount",
                                                                                     0, 1e13)]
                      for a, b in (js.get("pending") or [])]
    oo = js.get("open_order")
    if oo:
        names = [str(i.key).upper() for i in m.ins]

        def vec(d: dict[str, Any]) -> list[float]:
            v = [0.0] * len(names)
            for sym, qv in (d or {}).items():
                hit = [j for j, nm in enumerate(names) if str(sym).upper() in nm.replace(":", " ").replace("|", " ").split()]
                if not hit:
                    raise LabDataError(f"initial_state.open_order: {sym} is not in the collateral")
                v[hit[0]] = _num(qv, "initial_state.open_order quantity", 0, 1e13)
            return v
        mode = oo.get("mode", 1)
        if mode not in (1, 2, 3):
            raise LabDataError("initial_state.open_order.mode must be 1, 2 or 3")
        out["open_order"] = {"live": vec(oo.get("live") or {}), "mode": mode,
                             "scheduled": [[int(_num(k, "scheduled sessions", 1, 60)), vec(d)]
                                           for k, d in (oo.get("scheduled") or [])]}
    return out


def onchain_levels(req: dict[str, Any], price_overlay: dict[str, Any] | None = None) -> dict[str, Any]:
    """Lombard Markets (11 Dec 2026): the levels Lombard signs for a loan held in the market
    contract, from the same time-to-cash method as every Lombard decision:
      - target: the starting LTV (a liquidation sells only enough to restore it);
      - call: the margin-call LTV (past it the time to turn the collateral into cash, during the
        borrower's cure window, no longer covers the debt in the bad case);
      - liquidation: the LTV at which a sale started at once recovers the debt in the bad case
        (no waiting: past it, every day lowers what a sale recovers below the debt);
      - start cap: the approved LTV (the lower of the starting amount and the institution's maximum).
    Unsupported data returns UNSUPPORTED_DATA and no levels."""
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import ttc as T
    (market, pos, c, lp, n_paths, seed, mode, _borrower, policy, _econ, liquidity, cash,
     partial) = _v3_inputs(req, price_overlay)
    tp = _ttc_policy(req)
    try:
        m = _v3_model(pos, c, lp, min(n_paths, 200), seed, cash, liquidity, mode, partial, policy, surfaces=False)
    except UnsupportedData as exc:
        return _sanitize({**exc.payload(), "position": pos.data_notes})
    except ValueError as exc:
        raise LabDataError(str(exc)) from exc
    delay = int(policy.delays(c)["call_and_grace"])
    t = T.assess(m, tp, action_delay=delay)
    prep = T.prepare(m, delay)
    now = T.recoverable(prep, [0], tp)[0]
    mv = max(float(m.mv), 1e-12)
    start = float(t["starting_amount"])
    approved = min(start, float(m.ceiling))
    out = {"status": "LEVELS", "market": market, "collateral_value": float(m.mv),
           "target_ltv": start / mv, "call_ltv": float(t["call_ltv"]),
           "liquidation_ltv": min(float(now["recoverable"]) / mv, 0.99), "approved_ltv": approved / mv,
           "approved_amount": approved, "binding": ("time-to-cash starting amount" if start <= float(m.ceiling)
                                                    else "institutional maximum"),
           "decision_status": "CONFIRMED" if bool(t["independent_rerun"]["confirmed"]) else "UNCONFIRMED",
           "bad_case_fall_now": float(now["bad_case_fall"]),
           "explanation_lines": T.explain(t, CCY.get(market, "")),
           "qualification": qualification(market, [f"{h.exchange}:{h.asset_id}" for h in pos.holdings]),
           "position": pos.data_notes}
    return _sanitize(out)


def v3_monitor(req: dict[str, Any], price_overlay: dict[str, Any] | None = None) -> dict[str, Any]:
    """Advisory monitoring of an existing loan under the approved CRI policy: stage, safe
    waiting duration, conditional time to call and sale. Data that fails the eligibility
    contract is a data outage: restrict new borrowing, escalate for review, no automatic
    sale; recovery planning on the last reliable information is labelled as such."""
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    (_market, pos, c, lp, n_paths, seed, mode, borrower, policy, econ, liquidity, cash,
     partial) = _v3_inputs(req, price_overlay)
    debt = _num(req.get("debt"), "debt", 0, 1e13)
    conditional = bool(req.get("conditional", True))
    pending = _num(req.get("pending_proceeds", 0.0), "pending_proceeds", 0, 1e13)
    ccap = req.get("current_capacity")
    remaining = int(_num(req.get("remaining_days", c.tenor_days), "remaining_days", 1, 730))
    c = replace(c, tenor_days=remaining)
    cap = req.get("origination_capacity")
    rec0 = req.get("origination_recoverable")
    try:
        m = _v3_model(pos, c, lp, min(n_paths, 1000), seed, cash, liquidity, mode, partial, policy,
                      surfaces=conditional)
    except UnsupportedData as exc:
        return _sanitize({"status": "DATA_REVIEW", "data": exc.payload(),
                          "actions": ["restrict new borrowing", "escalate for data review",
                                      ("no automatic liquidation: missing data alone does not trigger a sale and "
                                       "does not imply the debt is safe")],
                          "recovery_planning": ("if a recovery becomes necessary, plan on the last reliable data, "
                                                "labelled as such (hypothetical_stress mode on the last eligible "
                                                "date)"),
                          "advisory": "advisory research only: no lending, no liquidation"})
    except ValueError as exc:
        raise LabDataError(str(exc)) from exc
    rec_fn = None
    restore_fn = None
    ttc_now = None
    if str(req.get("method", "time_to_cash")) == "time_to_cash":
        from app.rc2.v3 import ttc as T
        tp = _ttc_policy(req)
        ttc_now = T.assess(m, tp, action_delay=int(policy.delays(c)["call_and_grace"]))
        prep = T.prepare(m, int(policy.delays(c)["call_and_grace"]))

        def rec_fn(ds: list[int]) -> dict[int, float]:
            r = T.recoverable(prep, list(ds), tp)
            return {d: r[d]["recoverable"] for d in ds}

        target = str(req.get("recovery_target") or "notice")

        def restore_fn(call_threshold: float) -> float:
            # The restoration level of the institution's recovery target (policy recovery_target).
            if target == "escalation":
                d_esc = int(policy.delays(c)["escalation"])
                return float(T.recoverable(prep, [d_esc], tp)[d_esc]["recoverable"])
            return T.notice_clear_level(prep, call_threshold, quantile=0.10 if target == "notice_1in10" else 0.01,
                                        pol=tp)
        # New draws are restricted above the starting amount recomputed now (no stale capacity).
        ccap = ttc_now["starting_amount"]
        req = {**req, "current_capacity_as_of": f"{pos.decision_date} (time-to-cash, this pass)"}
    out = V3.monitor(m, debt, policy, borrower, econ,
                     None if cap in (None, "") else _num(cap, "origination_capacity", 0, 1e13),
                     None if rec0 in (None, "") else _num(rec0, "origination_recoverable", 0, 1e13),
                     bool(req.get("open_call", False)),
                     int(_num(req.get("call_age_sessions", 0), "call_age_sessions", 0, 250)),
                     pending_proceeds=pending,
                     current_capacity=None if ccap in (None, "") else _num(ccap, "current_capacity", 0, 1e13),
                     current_capacity_as_of=req.get("current_capacity_as_of"), conditional=conditional,
                     initial_state=_initial_state(req.get("initial_state"), None, m), recoverable_fn=rec_fn,
                     restoration_fn=restore_fn if rec_fn is not None else None)
    if ttc_now is not None:
        out["time_to_cash"] = ttc_now
        out["explanation_lines"] = T.explain(ttc_now)
        out["margin_call_warning"] = T.advance_warning(prep, float(out.get("obligation_used", debt)),
                                                       float(out["call_threshold"]), int(out.get("stage", 0)), pol=tp)
        rem = int(req.get("remaining_days") or c.tenor_days)
        out["call_outlook"] = T.call_outlook(prep, float(out.get("obligation_used", debt)), ttc_now["call_ltv"],
                                             sessions=max(1, round(rem * prep.spy / 365)))
    out["status"] = "MONITORED"
    out["position"] = pos.data_notes
    out["advisory"] = "advisory research only: no orders are placed"
    return _sanitize(out)
