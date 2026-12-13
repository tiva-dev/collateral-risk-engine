"""Point-in-time market-data eligibility contract for admissible RC2 assessments (#69).

When the data a methodology needs is unavailable or insufficient, the instrument (on that
date) is UNSUPPORTED. It is never evaluated with manufactured inputs: no volume derived from
the collateral size or a hypothetical liquidation horizon, no execution probability derived
from unchanged closes, and no explicit liquidity override. Those remain available only in a
labelled hypothetical stress mode whose results are never lending decisions.

The contract (version ``ELIGIBILITY_VERSION``) is evaluated per instrument at the decision
date, using only rows visible on or before it. Each requirement is set by what the RC2 v0.3
estimators consume:

=====================  ================================================================
Requirement            Reason
=====================  ================================================================
venue calendar         session classes, suspension and gap detection need the venue's
                       rule calendar (US, NGX)
settlement schedule    point-in-time settlement cycle (``app.rc2.settlement``)
currency               collateral currency equals the loan currency (cross-currency lending
                       is unsupported until independently validated)
fresh price            the last stored close is on the latest venue session on or before
                       the decision date, or the one before it (a decision during a session uses
                       the previous close); anything older is a stale price
price history          >= 250 venue sessions with a stored close in the 300 sessions before
                       the decision date: the return model uses a 252-session long-run
                       volatility, a 60-session EWMA burn-in and >= 60 standardised residuals
no recent data gap     no run of more than 60 consecutive missing venue sessions in the
                       last 252 sessions (a coverage gap, not a suspension)
volume evidence        >= 60 sessions whose volume field was reported by the provider
                       (positive, or a reported zero) in the 120 venue sessions before the
                       decision date: the volume-dynamics estimator needs 60 sessions
fresh volume           a provider-reported volume within the last 5 venue sessions
volume provenance      only provider-reported volume counts; ``assumption_*`` sources are
                       inadmissible
=====================  ================================================================

Classes reported for every instrument: ``missing_data`` (unsupported), ``observed_zero_volume``
(evidence, admissible), ``suspected_restriction`` (inferred from missing runs; no confirmed
source exists, so it is reported, not used to exclude), ``confirmed_restriction`` (only from
an explicit source; none is connected), and ``economically_non_lendable`` (data adequate,
risk capacity zero: a numerical result, not unsupported).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from app.rc2.settlement import SCHEDULES

ELIGIBILITY_VERSION = "rc2-eligibility-1.0"
UNSUPPORTED = "UNSUPPORTED_DATA"
MIN_PRICE_SESSIONS = 250
MAX_PRICE_LAG_SESSIONS = 1          # a decision during a session uses the previous session's close
PRICE_WINDOW = 300
GAP_WINDOW = 252
MAX_GAP_RUN = 60
MIN_VOLUME_REPORTED = 60
VOLUME_WINDOW = 120
VOLUME_FRESH_SESSIONS = 5
EVIDENCE_SOURCES = ("observed", "observed_no_trade")
SUPPORTED_MARKETS = ("US", "NGX", "CRYPTO")


@dataclass
class InstrumentEligibility:
    instrument: str
    market: str
    decision_date: str
    eligible: bool
    reasons: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, Any] = field(default_factory=dict)
    classes: list[str] = field(default_factory=list)
    version: str = ELIGIBILITY_VERSION

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class UnsupportedData(Exception):
    """Raised by admissible assessments when required data is missing or inadequate."""

    def __init__(self, results: list[InstrumentEligibility], message: str | None = None) -> None:
        self.results = results
        bad = [r for r in results if not r.eligible]
        super().__init__(message or "; ".join(
            f"{r.instrument}: " + ", ".join(x["code"] for x in r.reasons) for r in bad))

    def payload(self) -> dict[str, Any]:
        return {"status": UNSUPPORTED, "version": ELIGIBILITY_VERSION, "message": str(self),
                "instruments": [r.as_dict() for r in self.results],
                "note": "no numerical lending capacity is reported for unsupported data"}


def _sessions(market: str, start: date, end: date) -> list[date]:
    from app.rc2.v3.market import calendar_for
    cal = calendar_for(market, start, end)
    return list(cal.sessions(start, end))


def check_instrument(instrument: str, market: str, bars: list[dict[str, Any]], decision_date: date,
                     collateral_currency: str | None = None, loan_currency: str | None = None,
                     calendar_market: str | None = None) -> InstrumentEligibility:
    """``bars``: engine bars (``app.rc2.bars.engine_bars``), any dates (only those on or before
    the decision date are used). ``calendar_market``: multi-market collateral judges sessions on
    the grid exchange's calendar (every-day markets are aggregated onto it)."""
    res = InstrumentEligibility(instrument, market, decision_date.isoformat(), True)

    def fail(code: str, **detail: Any) -> None:
        res.eligible = False
        res.reasons.append({"code": code, **detail})

    if market not in SUPPORTED_MARKETS:
        fail("no_venue_calendar", market=market)
        return res
    if market not in SCHEDULES:
        fail("no_settlement_schedule", market=market)
    if collateral_currency and loan_currency and collateral_currency != loan_currency:
        fail("cross_currency_unsupported", collateral=collateral_currency, loan=loan_currency)
    rows = sorted((b for b in bars if b["bar_date"] <= decision_date), key=lambda b: b["bar_date"])
    if not rows:
        fail("no_price_history")
        return res
    start = date(decision_date.year - 2, 1, 1)
    sess = [d for d in _sessions(calendar_market or market, start, decision_date) if d <= decision_date]
    if not sess:
        fail("no_venue_sessions")
        return res
    by_date = {b["bar_date"]: b for b in rows}
    latest = sess[-1]
    # Freshness is measured on venue sessions: the latest session *with a close*, so an
    # off-calendar row cannot stand in for a missing current-session close.
    on_cal = [d for d in sess if d in by_date and by_date[d].get("close")]
    last_on = on_cal[-1] if on_cal else None
    lag = sum(1 for d in sess if last_on is None or d > last_on)
    res.counts["price_sessions_behind"] = lag
    if lag > MAX_PRICE_LAG_SESSIONS:
        fail("stale_price", last_close=last_on.isoformat() if last_on else None, latest_session=latest.isoformat(),
             sessions_behind=lag, allowed=MAX_PRICE_LAG_SESSIONS)
    win = sess[-PRICE_WINDOW:]
    have = [d for d in win if d in by_date and by_date[d].get("close")]
    res.counts["price_sessions_in_window"] = len(have)
    res.counts["price_window_sessions"] = len(win)
    if len(have) < MIN_PRICE_SESSIONS:
        fail("insufficient_price_history", sessions=len(have), required=MIN_PRICE_SESSIONS, window=len(win))
    run = longest = 0
    for d in sess[-GAP_WINDOW:]:
        run = run + 1 if d not in by_date else 0
        longest = max(longest, run)
    res.counts["longest_missing_run_last252"] = longest
    if longest > MAX_GAP_RUN:
        fail("provider_data_gap", longest_missing_run=longest, limit=MAX_GAP_RUN)
    elif longest >= 3:
        res.classes.append("suspected_restriction")
    vwin = sess[-VOLUME_WINDOW:]
    srcs = [str(by_date[d].get("volume_source", "missing")) if d in by_date else "no_row" for d in vwin]
    reported = [s for s in srcs if s in EVIDENCE_SOURCES]
    assumed = [s for s in srcs if s.startswith("assumption")]
    res.counts.update({"volume_reported_in_window": len(reported), "volume_window_sessions": len(vwin),
                       "observed_zero_volume_in_window": srcs.count("observed_no_trade"),
                       "volume_missing_in_window": srcs.count("missing"),
                       "volume_assumed_in_window": len(assumed)})
    if srcs.count("observed_no_trade"):
        res.classes.append("observed_zero_volume")
    if assumed:
        fail("assumed_volume_inadmissible", sessions=len(assumed))
    if len(reported) < MIN_VOLUME_REPORTED:
        fail("insufficient_volume_evidence", reported=len(reported), required=MIN_VOLUME_REPORTED,
             window=len(vwin))
    recent = srcs[-VOLUME_FRESH_SESSIONS:]
    if not any(s in EVIDENCE_SOURCES for s in recent):
        fail("stale_volume", last_sessions=recent)
    if not res.eligible:
        res.classes.append("missing_data")
    return res


def check_position(market: str, legs: list[tuple[str, list[dict[str, Any]], str | None]], decision_date: date,
                   loan_currency: str | None) -> list[InstrumentEligibility]:
    return [check_instrument(sym, market, bars, decision_date, ccy, loan_currency) for sym, bars, ccy in legs]
