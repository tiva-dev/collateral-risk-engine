"""Engine calls for the product layer: loan evaluation, advisory monitoring, recovery plan
and market bars. Pure functions of their request (no database), so a job is reproducible
from its stored request."""

from __future__ import annotations

import json
import time
from contextvars import ContextVar
from datetime import UTC, date, datetime
from typing import Any

from app.lab import data as labdata
from app.lab import service as lab

PROFILE_FIELDS = ("obligation", "expected_loss_lifetime", "expected_loss_currency", "expected_loss_se", "loss_es",
                  "p_loss", "loss_severity_given_loss", "principal_loss_mean", "interest_fee_loss_mean", "p_warning",
                  "p_escalation", "p_margin_call", "p_first_call_5_sessions", "p_first_sale_5_sessions",
                  "p_repeated_call", "mean_calls", "p_sale", "p_in_term_sale", "p_maturity_sale",
                  "p_full_recovery_order", "p_complete_liquidation", "p_settled_repayment", "p_restoration_failed",
                  "mean_recovery_duration_sessions", "expected_sale_gross", "recovery_cost", "borrower_execution_cost",
                  "excess_collateral_sold", "retained_collateral_value", "interest_income", "fee_income",
                  "funding_cost", "net_income", "return_on_capital_annualised", "maturity", "unresolved_paths")


def overlay_map(rows: list[dict[str, Any]]) -> dict[str, list[tuple[date, float]]]:
    """Active overlays -> {symbol: [(effective_on, multiplier), ...]}: each multiplier applies
    from its own effective date (``labdata.apply_overlay``)."""
    out: dict[str, list[tuple[date, float]]] = {}
    for r in rows:
        out.setdefault(str(r["symbol"]).upper(), []).append((date.fromisoformat(r["effective_on"]),
                                                              float(r["multiplier"])))
    return {s: sorted(v) for s, v in out.items()}


def parse_overlay(js: dict[str, Any] | None) -> dict[str, list[tuple[date, float]]]:
    return {k: [(date.fromisoformat(d), float(m)) for d, m in v] for k, v in (js or {}).items()}


def _feed(market: str, symbol: str, on: date, exact: bool) -> dict[str, Any] | None:
    """The latest ingested revision (F11) when a database transaction is active."""
    from app.platform.db import current_connection, has_transaction
    if not has_transaction():
        return None
    try:
        from app.product import datasources
        return datasources.latest_bar(current_connection(), market, symbol, on, exact=exact)
    except Exception:  # noqa: BLE001 - no feed table (older schema): the examined dataset applies
        return None


def holding_market(market: str, h: dict[str, Any]) -> str:
    """A holding's market: the one it gives (multi-market collateral records it), else as
    ``sym_market`` resolves it."""
    base = labdata.split_market(market)[0]
    given = str(h.get("market") or "").upper()
    if base in labdata.COMPOSITES and given in labdata.COMPOSITES[base]:
        return given
    return sym_market(market, str(h["symbol"]).upper())


def sym_market(market: str, symbol: str) -> str:
    """The market of one holding: the loan's market, or for multi-market collateral the
    component market listing the symbol."""
    base = labdata.split_market(market)[0]
    if base in labdata.COMPOSITES:
        try:
            return labdata.market_of_symbol(base, symbol)
        except labdata.LabDataError:
            return labdata.GRID[base]
    return base


def fx_rate(market: str, on: date) -> float:
    """1, or for a loan in another currency the official rate on or before ``on``."""
    if labdata.split_market(market)[1] is None:
        return 1.0
    hist = fx_history(market)
    if not hist:
        raise labdata.LabDataError(f"{market}: no official exchange-rate history")
    prior = [k for k in hist if k <= on.isoformat()]
    if not prior:
        raise labdata.LabDataError(f"{market}: no official exchange rate on or before {on.isoformat()}")
    return float(hist[max(prior)])


def bar(market: str, symbol: str, on: date, overlay: dict[str, list[tuple[date, float]]] | None
        ) -> dict[str, Any] | None:
    """A session's bar; for a loan in another currency, prices in the loan's currency."""
    k = fx_rate(market, on)
    b = _bar(market, symbol, on, overlay)
    if b is None or k == 1.0:
        return b
    return {**b, **{f: float(b[f]) * k for f in ("open", "high", "low", "close", "adj_close")
                    if b.get(f) not in (None, "")}, "fx_rate": k}


def _bar(market: str, symbol: str, on: date, overlay: dict[str, list[tuple[date, float]]] | None
         ) -> dict[str, Any] | None:
    market = sym_market(market, symbol)
    fb = _feed(market, symbol, on, exact=True)
    if fb is not None:
        mult = 1.0
        for d_, m_ in sorted((overlay or {}).get(symbol.upper(), [])):
            if d_ <= on:
                mult *= float(m_)
        susp = fb["trading_status"] in ("suspended", "halted")
        return {"date": on.isoformat(), "close": float(fb["close"]) * mult, "adjusted_close": None,
                "volume": (None if susp or fb["volume_status"] == "not_reported" else
                           0.0 if fb["volume_status"] == "no_trade" else float(fb["volume"])),
                "trading_status": fb["trading_status"], "source": f"{fb['source']} rev {fb['revision']}"}
    rows = labdata.dataset(market)["bars"].get(symbol.upper()) or []
    rows = labdata.apply_overlay(rows, (overlay or {}).get(symbol.upper()))
    r = next((x for x in rows if x["date"] == on), None)
    if r is None:
        return None
    vol_ok = not (market == "NGX" and on < labdata.NGX_VOLUME_FROM)
    # F10: the actual traded close (adjusted closes are a return series, not prices).
    return {"date": on.isoformat(), "close": float(r.get("close") or r["adj_close"]),
            "adjusted_close": (float(r["adj_close"]) if r.get("adj_close") else None),
            "volume": (float(r["volume"]) if (vol_ok and r.get("volume") is not None) else None)}


def calendar(market: str) -> list[date]:
    """Exchange sessions (F13): the authoritative calendar (XNSA for NGX, XNYS for US, every
    calendar day for crypto) over
    the span of the recorded data, plus any recorded session it does not list (observed
    trading is evidence of a session). A session without data stays a session (missing
    observations never compress notice periods, grace or settlement); valuation then uses
    the last actual close and the data gate judges its freshness."""
    from app.historical_data.calendars import ngx_calendar, nyse_calendar
    base = labdata.split_market(market)[0]
    if base != market:                       # a loan in another currency: its collateral's calendar
        return calendar(base)
    if market in labdata.COMPOSITES:
        # Multi-market collateral runs on the grid exchange's sessions.
        return calendar(labdata.GRID[market])
    bars = labdata.dataset(market)["bars"]
    data = set(labdata.sessions_of(market))
    if not data:
        return []
    lo, hi = min(data), max(data)
    # Lombard's price store (10 Dec 2026): sessions ingested after the examined dataset extend
    # the calendar, so the current session is today once most instruments have today's prices.
    # The market's reference instruments (those the method was tested on) decide when a session
    # is the market's: instruments added later (every listed stock, 10 Dec 2026) are priced
    # once a day after the close and many trade rarely, so they neither hold the date back nor
    # move it on their own.
    added = set((labdata.dataset(market)["meta"].get("extends") or {}).get("added") or {})
    ref = tuple(sorted(x for x in bars if x not in added)[:200]) if added else ()
    fed = _feed_sessions(market, hi, len(bars) if not ref else len(ref), ref)
    if fed:
        data |= set(fed)
        hi = max(hi, max(fed))
    key = (market, lo, hi, len(data))
    hit = _CAL_CACHE.get(key)
    if hit is None:
        from app.rc2.v3.market import calendar_for
        cal = (calendar_for("CRYPTO", lo, hi) if market == "CRYPTO"
               else (ngx_calendar if market == "NGX" else nyse_calendar)(lo, hi))
        hit = sorted(set(cal.sessions(lo, hi)) | data)
        if len(_CAL_CACHE) > 16:
            _CAL_CACHE.clear()
        _CAL_CACHE[key] = hit
    return list(hit)


_CAL_CACHE: dict[tuple[Any, ...], list[date]] = {}


FEED_COVERAGE = 0.5         # a session counts once at least half the priced instruments have it
FEED_MIN_REFERENCE = 10


_FEED_CACHE: dict[tuple[str, date, int, tuple[str, ...]], tuple[float, list[date]]] = {}
FEED_CACHE_SECONDS = 60.0


def _feed_sessions(market: str, after: date, instruments: int, ref: tuple[str, ...] = ()) -> list[date]:
    """Sessions after ``after`` in Lombard's price store that at least half the market's eligible
    instruments have (a session one instrument alone reports is not yet the market's). Read at
    most once a minute per market and process: the calendar is consulted many times a request."""
    from app.platform.db import has_transaction
    if not has_transaction():
        return []
    key = (market, after, instruments, ref)
    hit = _FEED_CACHE.get(key)
    if hit is not None and time.monotonic() - hit[0] < FEED_CACHE_SECONDS:
        return hit[1]
    out = _feed_sessions_uncached(market, after, instruments, ref)
    _FEED_CACHE[key] = (time.monotonic(), out)
    return out


def _feed_sessions_uncached(market: str, after: date, instruments: int, ref: tuple[str, ...] = ()) -> list[date]:
    from app.platform.db import current_connection
    try:
        conn = current_connection()
        if ref:
            marks = ",".join(["%s"] * len(ref))
            rows = conn.fetchall("SELECT bar_date, COUNT(DISTINCT symbol) AS n FROM product_market_bars WHERE "  # nosec B608 - placeholders only
                                 f"market=%s AND bar_date > %s AND symbol IN ({marks}) GROUP BY bar_date",
                                 (market, after.isoformat(), *ref))
        else:
            rows = conn.fetchall("SELECT bar_date, COUNT(DISTINCT symbol) AS n FROM product_market_bars WHERE "
                                 "market=%s AND bar_date > %s GROUP BY bar_date", (market, after.isoformat()))
    except Exception:  # noqa: BLE001 - no database in this context (research, tests): the dataset alone
        return []
    today = datetime.now(UTC).date()
    # Half of the instruments the feed actually prices (its busiest session since the dataset),
    # not of every instrument in the dataset: with every NGX-listed company (10 Dec 2026) many
    # thinly traded names have no bar on a normal day. At least FEED_MIN_REFERENCE instruments
    # (or the whole dataset when smaller) set the bar, so one held stock cannot move the date.
    busiest = max((int(r["n"]) for r in rows), default=0)
    need = max(1.0, FEED_COVERAGE * min(instruments, max(busiest, FEED_MIN_REFERENCE)))
    return sorted(d for d in (date.fromisoformat(str(r["bar_date"])[:10]) for r in rows if int(r["n"]) >= need)
                  if d <= today)


def values(market: str, holdings: list[dict[str, Any]], on: date,
           overlay: dict[str, list[tuple[date, float]]] | None) -> dict[str, float]:
    """Holding values at ``on`` in the loan's currency (converted at the official rate when the
    loan is in another currency)."""
    k = fx_rate(market, on)
    lccy = labdata.split_market(market)[1]
    if k == 1.0 or lccy is None:
        return _values(market, holdings, on, overlay)
    # All markets (11 Dec 2026): only holdings priced in another currency are converted (NGX shares
    # in a naira loan are already in naira).
    own = {str(h["symbol"]).upper(): labdata.CCY[holding_market(market, h)] == lccy for h in holdings}
    return {s_: v if own.get(s_) else v * k for s_, v in _values(market, holdings, on, overlay).items()}


def _values(market: str, holdings: list[dict[str, Any]], on: date,
            overlay: dict[str, list[tuple[date, float]]] | None) -> dict[str, float]:
    out = {}
    for h in holdings:
        b = None
        mk_ = holding_market(market, h)
        rows = labdata.dataset(mk_)["bars"].get(str(h["symbol"]).upper()) or []
        rows = labdata.apply_overlay(rows, (overlay or {}).get(str(h["symbol"]).upper()))
        for r in rows:
            if r["date"] <= on:
                b = r
            else:
                break
        fb = _feed(mk_, str(h["symbol"]).upper(), on, exact=False)
        if fb is not None and (b is None or date.fromisoformat(fb["bar_date"]) >= b["date"]):
            mult = 1.0
            for d_, m_ in sorted((overlay or {}).get(str(h["symbol"]).upper(), [])):
                if d_ <= on:
                    mult *= float(m_)
            out[str(h["symbol"]).upper()] = float(h["quantity"]) * float(fb["close"]) * mult
            continue
        if b is not None:
            out[str(h["symbol"]).upper()] = float(h["quantity"]) * float(b.get("close") or b["adj_close"])
    return out


def eligibility(market: str, holdings: list[dict[str, Any]], on: date,
                overlay: dict[str, list[tuple[date, float]]] | None,
                supplement: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    """Per-holding eligibility under the data contract (rc2-eligibility-1.0) at ``on``. Each
    holding is checked on its own data (11 Dec 2026: one holding without a recent price must
    not make the others look stale)."""
    from app.candidate.engine import data_key
    from app.lab.service import LabDataError
    from app.rc2.eligibility import check_instrument
    if len(holdings) > 1:
        return [e for h in holdings for e in eligibility(market, [h], on, overlay, supplement)]
    try:
        pos = labdata.build_position(market, [{"symbol": h["symbol"], "quantity": h["quantity"],
                                               **({"market": h["market"]} if h.get("market") else {})}
                                              for h in holdings], on, price_overlay=overlay or None,
                                     supplement=supplement, fx_history=fx_history(market))
    except LabDataError as exc:
        return [{"instrument": h["symbol"], "eligible": False, "reasons": [{"code": "no_data", "detail": str(exc)}]}
                for h in holdings]
    from app.markets.rc2_profiles import profile_for_exchange
    return [check_instrument(h.asset_id, getattr(profile_for_exchange(h.exchange), "code", None) or market,
                             pos.bars.get(data_key(h), []), pos.decision_date, h.currency, pos.currency,
                             calendar_market=pos.grid_market).as_dict() for h in pos.holdings]


# The ingested market-data sessions of the request being computed (F11), set by
# ``with_supplement`` around a job's computation.
_SUPPLEMENT: ContextVar[dict[str, Any] | None] = ContextVar("cri_feed_supplement", default=None)
_QUOTES: ContextVar[dict[str, Any] | None] = ContextVar("cri_feed_quotes", default=None)
_FX: ContextVar[dict[str, Any] | None] = ContextVar("cri_fx_history", default=None)


def with_supplement(req: dict[str, Any], fn: Any) -> Any:
    tok = _SUPPLEMENT.set(req.get("feed_supplement") or None)
    tq = _QUOTES.set(req.get("feed_quotes") or None)
    tf = _FX.set(req.get("fx_history") or None)
    try:
        return fn(req)
    finally:
        _SUPPLEMENT.reset(tok)
        _QUOTES.reset(tq)
        _FX.reset(tf)


def _lab_request(policy: dict[str, Any], market: str, holdings: list[dict[str, Any]], cash: float, as_of: date,
                 mode: str) -> dict[str, Any]:
    sim = policy.get("simulation") or {}
    return {"market": market, "positions": [{"symbol": h["symbol"], "quantity": h["quantity"]} for h in holdings],
            "as_of": as_of.isoformat(), "contract": dict(policy.get("contract") or {}),
            "policy": dict(policy.get("lender_policy") or {}), "monitoring": dict(policy.get("monitoring") or {}),
            "borrower": dict(policy.get("borrower") or {}), "economics": dict(policy.get("economics") or {}),
            "appetite": dict(policy.get("appetite") or {}), "n_paths": int(sim.get("paths", 1000)),
            "seed": int(sim.get("seed", 20261129)), "cash": cash, "mode": mode,
            "allow_partial_collateral": bool(policy.get("allow_partial_collateral", False)),
            "feed_supplement": _SUPPLEMENT.get(), "quotes": _QUOTES.get(), "fx_history": fx_history(market),
            "currency_conversion": policy.get("currency_conversion")}


def fx_history(market: str) -> dict[str, float] | None:
    """A loan in another currency: the official rate history of its currency pair (the
    institution's chosen exchange-rate source, else Lombard's), by ISO date. None otherwise."""
    lccy = labdata.split_market(market)[1]
    if lccy is None:
        return None
    if _FX.get():
        return _FX.get()            # bound into a job's request
    try:
        from app.platform.db import current_connection
        from app.product import datasources
        return datasources.fx_series(current_connection(), labdata.CCY[labdata.components(market)[0]], lccy) or None
    except Exception:  # noqa: BLE001 - the Lab then says the rate history is missing
        return None


def markets_terms(req: dict[str, Any]) -> dict[str, Any]:
    """Lombard Markets (11 Dec 2026): levels for an on-chain loan from the time-to-cash method,
    signed by Lombard's risk signer (app.onchain.terms)."""
    from app.onchain import terms
    pol = req["policy"]
    lr = _lab_request(pol, req["market"], req["holdings"], 0.0, date.fromisoformat(req["as_of"]), "admissible")
    lr["time_to_cash"] = pol.get("time_to_cash") or {}
    t0 = time.perf_counter()
    out = terms.compute(req, lambda _r: lab.onchain_levels(lr))
    return {**out, "seconds": time.perf_counter() - t0}


def markets_withdrawal(req: dict[str, Any]) -> dict[str, Any]:
    """Lombard Markets: Lombard's check on part of an on-chain loan's collateral going back to
    the borrower (the same question as a collateral change in Lombard)."""
    from app.onchain import terms
    pol = req["policy"]
    lr = _lab_request(pol, req["market"], req["holdings"], 0.0, date.fromisoformat(req["as_of"]), "admissible")
    lr["time_to_cash"] = pol.get("time_to_cash") or {}
    t0 = time.perf_counter()
    out = terms.compute_withdrawal(req, lambda _r: lab.onchain_levels(lr))
    return {**out, "seconds": time.perf_counter() - t0}


MOST_OF_IT = 0.8                 # of a loan's collateral has to be something the engine can judge


def markets_levels(req: dict[str, Any]) -> dict[str, Any]:
    """Lombard Markets: an open loan's margin-call and sale levels for the collateral it has today."""
    from app.onchain import terms
    pol = req["policy"]
    dropped: list[str] = []

    def levels(held: list[dict[str, Any]]) -> dict[str, Any]:
        lr = _lab_request(pol, req["market"], held, 0.0, date.fromisoformat(req["as_of"]), "admissible")
        lr["time_to_cash"] = pol.get("time_to_cash") or {}
        try:
            return dict(lab.onchain_levels(lr))
        except labdata.LabDataError as exc:
            return {"status": "UNSUPPORTED", "message": str(exc)}
    worths = req["onchain"].get("worths") or [1.0] * len(req["holdings"])
    held = list(zip(worths, req["holdings"], strict=True))
    lv = levels(req["holdings"])
    if lv.get("status") != "LEVELS" and len(held) > 1:
        # a small part that the engine can't lend against, which any borrower can add, doesn't stop the check of the rest
        good = [(w, h) for w, h in held if levels([h]).get("status") == "LEVELS"]
        if good and len(good) < len(held) and sum(w for w, _ in good) >= MOST_OF_IT * sum(worths):
            dropped = [h["symbol"] for w, h in held if (w, h) not in good]
            held, lv = good, levels([h for _, h in good])
    if dropped and lv.get("status") == "LEVELS":
        req = {**req, "onchain": {**req["onchain"], "chain_value": sum(w for w, _ in held) if req["onchain"].get("chain_value") else None}}
    return {**terms.compute_levels(req, lambda _r: lv), **({"left_out": dropped} if dropped else {})}


def markets_view(req: dict[str, Any]) -> dict[str, Any]:
    """Lombard Markets (12 Dec 2026): Lombard's own view of each collateral that Aave and Morpho
    markets lend against, where Lombard covers it: the most it would lend, its margin-call and
    sale levels, for a $100,000 position (sized from Lombard's price). Shown next to each
    protocol's fixed liquidation LTV."""
    from app.onchain import terms
    pol = req["policy"]
    by_market = req.get("as_of_by_market") or {}
    t0 = time.perf_counter()
    views: dict[str, Any] = {}
    for it in req["items"]:
        as_of = date.fromisoformat(by_market.get(it["market"]) or req["as_of"])     # crypto: today; US: last session

        rows = (req.get("supplements") or {}).get(it["key"])

        def levels(qty: float, it: dict[str, Any] = it, as_of: date = as_of, rows: Any = rows) -> dict[str, Any]:
            tok = _SUPPLEMENT.set({it["symbol"].upper(): rows} if rows else None)    # this collateral's recent sessions
            try:
                lr = _lab_request(pol, it["market"], [{"symbol": it["symbol"], "quantity": qty}], 0.0, as_of, "admissible")
            finally:
                _SUPPLEMENT.reset(tok)
            lr["time_to_cash"] = pol.get("time_to_cash") or {}
            return lab.onchain_levels(lr)
        try:
            first = levels(1.0)
            if first.get("status") != "LEVELS" or not float(first.get("collateral_value") or 0):
                # keep the engine's own reasons (e.g. the last close and the session it is measured against)
                detail = json.dumps({k: v for k, v in first.items() if k not in ("explanation_lines",)}, default=str)[:900]
                views[it["key"]] = {"status": first.get("message") or first.get("status") or "not covered",
                                    "as_of": as_of.isoformat(), "detail": detail}
                continue
            qty = 100_000.0 / float(first["collateral_value"])
            lv = levels(qty)
            if lv.get("status") != "LEVELS":
                views[it["key"]] = {"status": lv.get("message") or lv.get("status")}
                continue
            L = terms.levels_from(lv)
            views[it["key"]] = {"status": "assessed", "symbol": it["symbol"], "market": it["market"],
                                "price": float(first["collateral_value"]), "position_usd": 100_000,
                                "max_ltv": L["max_ltv_bps"] / 10_000, "call_ltv": L["call_bps"] / 10_000,
                                "sale_ltv": L["liquidation_bps"] / 10_000}
        except Exception as exc:  # noqa: BLE001 - one symbol's failure must not hide the rest
            views[it["key"]] = {"status": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return {"outcome": "ASSESSED", "views": views, "as_of": req["as_of"], "as_of_by_market": by_market,
            "seconds": time.perf_counter() - t0}


def evaluate(req: dict[str, Any]) -> dict[str, Any]:
    """Loan evaluation (origination decision) under the pinned policy version."""
    t0 = time.perf_counter()
    pol = req["policy"]
    overlay = parse_overlay(req.get("overlay"))
    lr = _lab_request(pol, req["market"], req["holdings"], float(req.get("cash", 0.0)),
                      date.fromisoformat(req["as_of"]), "hypothetical_stress" if overlay else "admissible")
    lr["requested_amount"] = req.get("requested_amount")
    if str(pol.get("decision_method", "time_to_cash")) == "time_to_cash":
        lr["time_to_cash"] = pol.get("time_to_cash") or {}
        out = lab.ttc_decision(lr, price_overlay=overlay or None)
        secs = time.perf_counter() - t0
        if out.get("status") == "UNSUPPORTED_DATA":
            return {"outcome": "UNSUPPORTED_DATA", "decision_status": "UNSUPPORTED_DATA", "recommended_amount": 0.0,
                    "data": out, "seconds": secs, "explanation": [out.get("message", "unsupported data")],
                    "assessment_outcome": {"code": "INSUFFICIENT_EVIDENCE",
                                           "meaning": "the data contract is not met (history, prices or volumes "
                                                      "insufficient to assess)",
                                           "reason": out.get("message", "unsupported data")}}
        return {"outcome": "EVALUATED", **summarise(out, req.get("requested_amount")), "seconds": secs,
                "method": "time_to_cash", "time_to_cash": out.get("time_to_cash"),
                "qualification": out.get("qualification", "qualified"),
                "call_outlook": out.get("call_outlook"), "full": _trim(out)}
    sim = pol.get("simulation") or {}
    lr["options"] = {"frontier": False, "compare": False, "comparators": bool(sim.get("comparators", False)),
                     "recovery_validation": False, "independent_verification": True, "precision_escalation": True,
                     "surface_paths": int(sim.get("surface_paths", 1000))}
    out = lab.v3_decision(lr, price_overlay=overlay or None)
    secs = time.perf_counter() - t0
    if out.get("status") == "UNSUPPORTED_DATA":
        return {"outcome": "UNSUPPORTED_DATA", "decision_status": "UNSUPPORTED_DATA", "recommended_amount": 0.0,
                "data": out, "seconds": secs, "explanation": [out.get("message", "unsupported data")],
                "assessment_outcome": {"code": "INSUFFICIENT_EVIDENCE",
                                       "meaning": "the data contract is not met (history, prices or volumes "
                                                  "insufficient to assess)",
                                       "reason": out.get("message", "unsupported data")}}
    return {"outcome": "EVALUATED", **summarise(out, req.get("requested_amount")), "seconds": secs,
            "full": _trim(out)}


def summarise(out: dict[str, Any], requested: float | None) -> dict[str, Any]:
    """The explainable assessment shown to the institution: the independent CRI amount, the
    institutional maximum and the approved amount = MIN of the two, each with its LTV on
    market value, the binding constraint and comparable risk profiles at each exposure."""
    final = float(out.get("approved_amount", out.get("final_amount")) or 0.0)
    value = float(out.get("collateral_value") or 0.0)
    ceiling = float(out.get("institutional_maximum", out.get("institutional_ceiling")) or 0.0)
    cri = float(out.get("cri_amount") or 0.0)
    status = out.get("decision_status", "UNVERIFIED")
    cons = (out.get("constraint_satisfaction") or {}).get("constraints") or {}
    prof = out.get("profiles") or {}

    def pick(label: str) -> dict[str, Any] | None:
        e = prof.get(label) or {}
        p = (e.get("policies") or {}).get("selected")
        if not p:
            return None
        return {"amount": e["amount"], "ltv": e["ltv"], "hypothetical": e.get("hypothetical", False),
                "label": e.get("label"), "provenance": e.get("provenance"), **{k: p.get(k) for k in PROFILE_FIELDS},
                "uncertainty": p.get("uncertainty"),
                "incidence": p.get("incidence")}
    why = list(out.get("explanation_lines") or [])
    why += [f"independent CRI amount {cri:,.0f} ({cri / max(value, 1e-12):.2%} of market value {value:,.0f})",
           f"institutional maximum {ceiling:,.0f} ({ceiling / max(value, 1e-12):.2%})",
           (f"approved = MIN(CRI, institutional maximum) = {final:,.0f} ({final / max(value, 1e-12):.2%}); "
            f"binding: {out.get('binding')}")]
    res = (out.get("approval") or {}).get("resolution")
    if res:
        why.append(f"the institutional maximum {res['ceiling_amount']:,.0f} failed the appetite (non-monotone risk): "
                   f"approved the largest feasible amount below it, {res['resolved_amount']:,.0f}")
    for k, v in cons.items():
        why.append(f"{k} at the approved amount: {v.get('value')} against limit {v.get('limit')} "
                   f"({'ok' if v.get('ok') else 'BREACH'})")
    if requested is not None:
        why.append(f"requested {float(requested):,.0f}: " + ("within the approved amount" if float(requested) <= final + 1e-6
                                                             else "ABOVE the approved amount (its profile is "
                                                                  "hypothetical, outside approved limits)"))
    if not str(status).startswith("CONFIRMED"):
        why.append(f"decision status {status}: not a lending recommendation")
    at = out.get("at_final") or {}
    ood = at.get("surface_out_of_domain_share")
    bey = at.get("surface_beyond_grid_share")
    if bey:
        fb = at.get("direct_fallback") or {}
        why.append(f"{bey:.1%} of lifecycle recovery evaluations lay beyond the surface grid: resolved directly "
                   f"({fb.get('direct', 0)} computed, {fb.get('bracket_decided', 0)} decided by the surface bracket, "
                   f"{fb.get('unresolved', 0)} unresolved)")
    vres = out.get("verification_resolution")
    if vres:
        why.append(f"independent paths did not confirm the escalated amount {vres['start']:,.0f}: the largest "
                   f"independently confirmed amount is {vres['amount']:,.0f} (binding: statistical verification)")
    ao = out.get("assessment_outcome") or {}
    ok = str(status).startswith("CONFIRMED")
    return {"decision_status": status, "recommended_amount": final if ok else 0.0, "approved_amount": final if ok else 0.0,
            "engine_amount": final, "collateral_value": value, "collateral_market_value": value,
            "valuation": out.get("valuation"),
            "cri_amount": cri, "cri_ltv": cri / max(value, 1e-12),
            "recommended_ltv": final / max(value, 1e-12), "approved_ltv": final / max(value, 1e-12),
            "institutional_maximum": ceiling, "institutional_maximum_ltv": ceiling / max(value, 1e-12),
            "institutional_ceiling": ceiling, "institutional_ceiling_ltv": ceiling / max(value, 1e-12),
            "risk_capacity": out.get("cri_amount"), "risk_capacity_ltv": out.get("cri_ltv"),
            "risk_capacity_sup": out.get("risk_capacity_sup"),
            "binding_constraint": out.get("binding"), "approval_resolution": res,
            "constraints_at_recommendation": cons,
            "profile_at_cri_capacity": pick("cri_capacity"), "profile_at_requested": pick("requested"),
            "profile_at_institutional_maximum": pick("institutional_maximum"), "profile_at_approved": pick("approved"),
            "profile_at_recommendation": pick("approved"), "profile_at_ceiling": pick("institutional_maximum"),
            "requested_amount": requested,
            "requested_within_recommendation": (None if requested is None else float(requested) <= final + 1e-6),
            "monitoring_reference": out.get("monitoring_reference"),
            "low_ltv_explanation": out.get("low_ltv_explanation"),
            "surface_out_of_domain_share": ood, "surface_beyond_grid_share": bey, "status_text": out.get("status"),
            "assessment_outcome": ao, "verification_resolution": vres, "model_binding": out.get("model_binding"),
            "cri_capacity_verified_amount": out.get("cri_capacity_verified_amount"),
            "cri_capacity_verification": out.get("cri_capacity_verification"),
            "eligibility": out.get("eligibility"), "excluded_collateral": out.get("excluded_collateral"),
            "reproducibility": out.get("reproducibility"), "mode": out.get("mode"), "explanation": why}


def _trim(out: dict[str, Any]) -> dict[str, Any]:
    drop = ("evidence", "session_audit", "search", "scenario_process")
    return {k: v for k, v in out.items() if k not in drop}


def monitor(req: dict[str, Any]) -> dict[str, Any]:
    """Advisory monitoring pass of one loan (direct estimator at the exact state; no
    conditional lifecycle, so it is fast enough for recurring passes)."""
    t0 = time.perf_counter()
    pol = req["policy"]
    overlay = parse_overlay(req.get("overlay"))
    lr = _lab_request(pol, req["market"], req["holdings"], float(req.get("cash", 0.0)),
                      date.fromisoformat(req["as_of"]), "hypothetical_stress" if overlay else "admissible")
    lr.update({"debt": req["debt"], "remaining_days": req["remaining_days"], "open_call": req.get("open_call", False),
               "call_age_sessions": req.get("call_age_sessions", 0), "pending_proceeds": req.get("pending_proceeds", 0),
               "origination_capacity": req.get("origination_capacity"),
               "origination_recoverable": req.get("origination_recoverable"),
               "current_capacity": req.get("current_capacity"),
               "current_capacity_as_of": req.get("current_capacity_as_of"),
               "conditional": bool(req.get("conditional", False)),
               "initial_state": req.get("initial_state"),
               "method": str(req.get("method_override") or pol.get("decision_method", "time_to_cash")),
               "recovery_target": str(pol.get("recovery_target") or "notice"),
               "time_to_cash": pol.get("time_to_cash") or {},
               "volume_multipliers": req.get("volume_multipliers")})
    lr["n_paths"] = min(int(lr["n_paths"]), 1000)
    out = lab.v3_monitor(lr, price_overlay=overlay or None)
    out["seconds"] = time.perf_counter() - t0
    return out


def recovery_plan(req: dict[str, Any]) -> dict[str, Any]:
    """Order sizing by the lifecycle's unified planner at the monitoring state."""
    from dataclasses import replace

    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    t0 = time.perf_counter()
    pol = req["policy"]
    overlay = parse_overlay(req.get("overlay"))
    lr = _lab_request(pol, req["market"], req["holdings"], float(req.get("cash", 0.0)),
                      date.fromisoformat(req["as_of"]), "hypothetical_stress" if overlay else "admissible")
    (_mk, pos, c, lp, n_paths, seed, mode, _b, policy, _e, liq, cash, partial) = lab._v3_inputs(lr, overlay or None)
    c = replace(c, tenor_days=max(1, int(req["remaining_days"])))
    sim = pol.get("simulation") or {}
    ttc_method = str(pol.get("decision_method", "time_to_cash")) == "time_to_cash"
    try:
        m = lab._v3_model(pos, c, lp, min(n_paths, 1000), seed, cash, liq, mode, partial, policy,
                          surface_paths=int(sim.get("surface_paths", 1000)), surfaces=not ttc_method)
    except UnsupportedData as exc:
        return {"order_needed": False, "status": "UNSUPPORTED_DATA", "data": exc.payload(),
                "reason": "no recovery plan on unsupported data: plan on the last reliable data (data review)"}
    if ttc_method:
        # Time-to-cash recovery (6 Dec, approved): the least collateral that brings the loan back
        # to the level where the 5-day notice clears; what to sell is chosen, not pro rata.
        from app.rc2.v3 import ttc_recovery as TR
        out = TR.plan(m, float(req["debt"]), policy.delays(c), str(req.get("kind", "restore")),
                      float(req.get("pending_proceeds", 0.0)), lab._ttc_policy({"time_to_cash": pol.get("time_to_cash")
                                                                                or {}}),
                      target=str(pol.get("recovery_target") or "notice"))
    else:
        out = V3.recovery_plan(m, float(req["debt"]), policy, str(req.get("kind", "restore")),
                               float(req.get("pending_proceeds", 0.0)))
    # Engine instrument keys -> the portfolio's symbols.
    from app.candidate.engine import data_key
    sym = {data_key(h): h.asset_id for h in pos.holdings}
    for k in ("order_quantity", "execution_parameters"):
        if isinstance(out.get(k), dict):
            out[k] = {sym.get(i, i): v for i, v in out[k].items()}
    for row in out.get("expected_schedule_central_path") or []:
        row["fills"] = {sym.get(i, i): v for i, v in row["fills"].items()}
    out["seconds"] = time.perf_counter() - t0
    out["as_of"] = req["as_of"]
    return lab._sanitize(out)


RISK_INCREASING = ("drawdown", "initial_drawdown", "collateral_withdrawal", "substitution", "release",
                   "portfolio_trade", "transfer", "refinancing", "resizing")


def assess_transaction(req: dict[str, Any]) -> dict[str, Any]:
    """Successor transaction-control assessment (F27, F17): the financial state that would
    result from a proposed transaction, assessed by the same engine as origination before it
    is authorised.

    The resulting obligation (including fees, from the single accounting model) on the
    resulting collateral is evaluated over the remaining term: the institution's appetite
    must hold in-sample AND on independent path sets at that exact obligation (feasibility is
    not assumed monotone: a smaller amount is verified, not presumed safe), and the CRI
    monitoring decision at the resulting state must be stage 0 (performing). Risk-reducing
    transactions (repayment, collateral addition) are not refused; their resulting state is
    reported. A full release requires a zero obligation."""
    from dataclasses import replace

    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import schema as SCH
    t0 = time.perf_counter()
    pol = req["policy"]
    kind = req["kind"]
    ob = float(req["obligation_after"])
    base = {"kind": kind, "obligation_after": ob, "obligation_before": req.get("obligation_before"),
            "holdings_after": req["holdings_after"],
            "cash_after": float(req.get("cash_after", 0.0)), "as_of": req["as_of"], "engine": V3.ENGINE}
    if kind == "release":
        ok = ob <= 1e-6
        return {**base, "authorized": ok, "risk_increasing": True, "seconds": time.perf_counter() - t0,
                "reason": "release with no outstanding obligation" if ok else
                          "collateral cannot be released while an obligation is outstanding"}
    held = [h for h in req["holdings_after"] if float(h["quantity"]) > 0]
    if ob <= 1e-6:
        return {**base, "authorized": True, "risk_increasing": kind in RISK_INCREASING,
                "reason": "no obligation remains after the transaction", "seconds": time.perf_counter() - t0}
    if not held and float(req.get("cash_after", 0.0)) < ob:
        return {**base, "authorized": False, "risk_increasing": kind in RISK_INCREASING,
                "reason": "no collateral would secure the remaining obligation", "seconds": time.perf_counter() - t0}
    overlay = parse_overlay(req.get("overlay"))
    lr = _lab_request(pol, req["market"], held, float(req.get("cash_after", 0.0)), date.fromisoformat(req["as_of"]),
                      "hypothetical_stress" if overlay else "admissible")
    try:
        (_mk, pos, c, lp, n_paths, seed, mode, borrower, policy, econ, liq, cash, partial) = lab._v3_inputs(
            lr, overlay or None)
    except (UnsupportedData, ValueError) as exc:
        # The resulting collateral cannot be valued (for example an instrument with no current
        # price): the change is declined with the reason, never assumed safe.
        return {**base, "authorized": False, "risk_increasing": kind in RISK_INCREASING,
                "assessment_outcome": {"code": "INSUFFICIENT_EVIDENCE", "reason": str(exc)[:300]},
                "reason": f"the resulting collateral cannot be valued: {str(exc)[:200]}",
                "seconds": time.perf_counter() - t0}
    if req.get("remaining_days"):
        c = replace(c, tenor_days=max(1, int(req["remaining_days"])))
    if str(pol.get("decision_method", "time_to_cash")) == "time_to_cash":
        return _ttc_transaction(base, kind, ob, pos, c, lp, seed, cash, liq, mode, partial, policy, pol, t0)
    appetite = SCH.appetite(pol.get("appetite"))
    sim = pol.get("simulation") or {}
    try:
        m = lab._v3_model(pos, c, lp, n_paths, seed, cash, liq, mode, partial, policy,
                          surface_paths=int(sim.get("surface_paths", 1000)))
    except UnsupportedData as exc:
        return {**base, "authorized": False, "risk_increasing": kind in RISK_INCREASING,
                "assessment_outcome": {"code": "INSUFFICIENT_EVIDENCE", "reason": str(exc)[:300]},
                "reason": "the resulting collateral fails the data contract", "seconds": time.perf_counter() - t0}
    s = V3.evaluate(m, ob, borrower, policy, econ, baseline=appetite.p_avoidable_intervention is not None)
    chk = appetite.check(s)
    iv = V3.verify_independent(m, ob, appetite, borrower, policy, econ, seeds=(61, 62))
    mon = V3.monitor(m, ob, policy, borrower, econ, conditional=False)
    in_sample = all(x["ok"] for x in chk.values())
    independent = bool(iv.get("all_satisfied_pooled"))
    stage = int(mon.get("stage", 9))
    risk_up = kind in RISK_INCREASING
    authorized = (in_sample and independent and stage == 0) if risk_up else True
    why = []
    if not in_sample:
        why.append("the appetite is not met at the resulting obligation: " + ", ".join(
            f"{k} {v['value']} > {v['limit']}" for k, v in chk.items() if not v["ok"]))
    if in_sample and not independent:
        why.append("independent path sets do not confirm the resulting obligation")
    if stage != 0:
        why.append(f"the resulting state would be at monitoring stage {stage} ({mon.get('stage_label')})")
    return {**base, "authorized": authorized, "risk_increasing": risk_up,
            "reason": ("all checks passed at the exact resulting obligation" if authorized and risk_up else
                       "risk-reducing transaction: processed; resulting state reported" if not risk_up else
                       "; ".join(why)),
            "constraints": chk, "independent_verification": {k: v for k, v in iv.items() if k != "runs"},
            "monitoring_stage": stage, "monitoring_stage_label": mon.get("stage_label"),
            "profile": {k: s.get(k) for k in PROFILE_FIELDS if k in s},
            "conditional_basis": ("resulting obligation and collateral over the remaining term; accrued history is "
                                  "carried in the obligation (the conditional lifecycle restarts contract "
                                  "accrual at the resulting state)"),
            "seconds": time.perf_counter() - t0}


def _ttc_transaction(base: dict[str, Any], kind: str, ob: float, pos: Any, c: Any, lp: Any, seed: Any, cash: float,
                     liq: Any, mode: str, partial: bool, policy: Any, pol: dict[str, Any], t0: float) -> dict[str, Any]:
    """A risk-increasing transaction is authorised when the resulting obligation is within the
    time-to-cash starting amount of the resulting collateral over the remaining term (confirmed
    by the independent resampling) and the resulting state is performing (monitoring stage 0)."""
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import engine as V3
    from app.rc2.v3 import ttc as T
    risk_up = kind in RISK_INCREASING
    try:
        m = lab._v3_model(pos, c, lp, 200, seed, cash, liq, mode, partial, policy, surfaces=False)
    except UnsupportedData as exc:
        return {**base, "authorized": False, "risk_increasing": risk_up,
                "assessment_outcome": {"code": "INSUFFICIENT_EVIDENCE", "reason": str(exc)[:300]},
                "reason": "the resulting collateral fails the data contract", "seconds": time.perf_counter() - t0}
    tp = lab._ttc_policy({"time_to_cash": pol.get("time_to_cash") or {}})
    delay = int(policy.delays(c)["call_and_grace"])
    t = T.assess(m, tp, action_delay=delay)
    prep = T.prepare(m, delay)

    def rec_fn(ds: list[int]) -> dict[int, float]:
        r = T.recoverable(prep, list(ds), tp)
        return {d: r[d]["recoverable"] for d in ds}
    mon = V3.monitor(m, ob, policy, conditional=False, current_capacity=t["starting_amount"],
                     current_capacity_as_of="resulting state (time-to-cash)", recoverable_fn=rec_fn)
    within = ob <= t["starting_amount"] + 1e-6
    confirmed = bool(t["independent_rerun"]["confirmed"])
    # The loan after the change, as the lender reads it: LTV, how far the collateral could fall
    # before a margin call, and the chance of one over the rest of the term.
    value_after = float(t.get("value") or 0.0)
    after: dict[str, Any] = {"collateral_value_after": value_after, "capacity_after": float(t["starting_amount"]),
                             "ltv_after": ob / value_after if value_after > 0 else None, "call_ltv": t.get("call_ltv")}
    try:
        co = T.call_outlook(prep, ob, float(t["call_ltv"]))
        after["call_outlook_after"] = {k: co.get(k) for k in ("ltv_now", "fall_to_call", "p_call_during_term",
                                                               "p_call_within", "sessions")}
    except Exception as exc:  # noqa: BLE001 - the decision stands without the outlook
        after["call_outlook_after"] = {"error": str(exc)[:200]}
    stage = int(mon.get("stage", 9))
    authorized = (within and confirmed and stage == 0) if risk_up else True
    why = []
    if not within:
        why.append(f"the resulting obligation {ob:,.0f} exceeds the time-to-cash starting amount "
                   f"{t['starting_amount']:,.0f} of the resulting collateral")
    if not confirmed:
        why.append("the independent resampling did not confirm the starting amount")
    if stage != 0:
        why.append(f"the resulting state would be at monitoring stage {stage} ({mon.get('stage_label')})")
    return {**base, "authorized": authorized, "risk_increasing": risk_up, "method": T.METHOD,
            "reason": ("within the time-to-cash starting amount of the resulting collateral; performing"
                       if authorized and risk_up else
                       "risk-reducing transaction: processed; resulting state reported" if not risk_up else
                       "; ".join(why)),
            "time_to_cash": t, "monitoring_stage": stage, "monitoring_stage_label": mon.get("stage_label"),
            "explanation_lines": T.explain(t), **after, "seconds": time.perf_counter() - t0}


def what_if(req: dict[str, Any]) -> dict[str, Any]:
    """What changes with the LTV (6 Dec): for each LTV the lender types, the fall in the
    collateral that would trigger a margin call, the chance of a call within a week, a month,
    three months and over the term (with when it is likely), the interest over the term, the room
    for new borrowing and whether the loan would start with a warning. Time-to-cash on the
    collateral as it stands; seconds; nothing is stored."""
    from app.rc2.eligibility import UnsupportedData
    from app.rc2.v3 import ttc as T
    t0 = time.perf_counter()
    pol = req["policy"]
    overlay = parse_overlay(req.get("overlay"))
    lr = _lab_request(pol, req["market"], req["holdings"], float(req.get("cash", 0.0)),
                      date.fromisoformat(req["as_of"]), "hypothetical_stress" if overlay else "admissible")
    (_mk, pos, c, lp, _n_paths, seed, mode, _b, policy, _e, liq, cash, partial) = lab._v3_inputs(lr, overlay or None)
    try:
        m = lab._v3_model(pos, c, lp, 200, seed, cash, liq, mode, partial, policy, surfaces=False)
    except UnsupportedData as exc:
        return {"status": "UNSUPPORTED_DATA", "data": exc.payload()}
    tp = lab._ttc_policy({"time_to_cash": pol.get("time_to_cash") or {}})
    delay = int(policy.delays(c)["call_and_grace"])
    a = T.assess(m, tp, action_delay=delay)
    p = T.prepare(m, delay)
    v = a["value"]
    days = int(req.get("remaining_days") or c.tenor_days)
    sessions = max(1, round(days * p.spy / 365))
    rows = []
    for ltv in req["ltvs"]:
        debt = float(ltv) * v
        o = T.call_outlook(p, debt, a["call_ltv"], sessions=sessions)
        rows.append({"ltv": float(ltv), "amount": debt, "fall_to_call": o["fall_to_call"],
                     "p_call_within": o.get("p_call_within"), "p_call_during_term": o["p_call_during_term"],
                     "when_called": o.get("when_called"), "interest_over_term": debt * c.annual_rate * days / 365,
                     "room_for_new_borrowing": max(0.0, a["starting_amount"] - debt),
                     "starts_with_warning": debt > a["starting_amount"] + 1e-6,
                     "above_margin_call_level": debt > a["call_amount"] + 1e-6, "plain": o["plain"]})
    return lab._sanitize({"collateral_value": v, "cri_starting_ltv": a["starting_ltv"], "call_ltv": a["call_ltv"],
                          "term_days": days, "rows": rows, "method": T.METHOD,
                          "seconds": time.perf_counter() - t0})
