"""Market-data model for RC2 v0.3: evidence classes, calendar, returns, volume dynamics.

Market-data *quality* (what is observed, missing or inconsistent) is kept apart from
*economic* collateral risk (how prices and executable volume behave). Quality never
silently becomes risk: an instrument with insufficient execution evidence is evaluated
only under an explicit, labelled liquidity scenario.

Session classes (per instrument, on the exchange's rule calendar):

* ``traded``             reported volume > 0;
* ``zero_volume``        volume field reported and zero: a genuine session without trades;
* ``volume_missing``     a price row whose volume is not reported (NGX before 1 Aug 2025);
* ``missing``            a calendar session with no row for the instrument;
* ``suspected_suspension`` a run of 3 to 60 consecutive missing sessions (no confirmed source
                         of suspensions is available: these are *suspected*);
* ``data_gap``           a run of more than 60 missing sessions: a gap in data coverage (for
                         example SPY's 433-session gap in the validation snapshot), reported as
                         market-data quality and never treated as a suspension;
* ``limit_event``        |log return| within 0.25% of the daily price limit;
* ``off_calendar_traded`` a row with positive volume on a rule-calendar holiday: kept, and
                         flagged as a calendar discrepancy (the rule calendar omits ad hoc
                         and lunar closures and may misplace moved holidays);
* ``off_calendar_filler`` a row without volume on a rule-calendar holiday: dropped.

Volume dynamics (traded sessions only, never inferred from collateral size):

    x_t = log(V_t / median traded volume)
    x_t - mu = rho (x_{t-1} - mu) + beta (|z_t| - E|z|) + eta_t

estimated by least squares on consecutive traded sessions, with the dated residuals eta
kept for a joint bootstrap with returns (so the empirical return-volume-stress
relationship, cross-instrument dependence and fat tails are preserved). Zero-volume
sessions are kept by date and reproduced when their date is drawn. A positive but low
print is partial execution (participation x volume), never zero.
"""
from __future__ import annotations

import itertools
import math
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

import numpy as np

from app.historical_data.calendars import ngx_calendar, nyse_calendar
from app.markets.hierarchical import Prior
from app.rc2.bars import NGX_VOLUME_FROM

MIN_VOLUME_EVIDENCE = 60            # traded or zero-volume sessions needed for an evidence-based model
SUSPENSION_RUN = 3
DATA_GAP_RUN = 61          # longer runs of missing sessions are data-coverage gaps, not suspensions
LIMIT_TOL = 0.0025         # |log return| within 0.25% of the limit counts as a limit close


@dataclass
class SessionAudit:
    calendar_sessions: int = 0
    rows: int = 0
    traded: int = 0
    zero_volume: int = 0
    volume_missing: int = 0
    missing: int = 0
    suspected_suspension_sessions: int = 0
    suspected_suspension_spells: int = 0
    data_gap_sessions: int = 0
    data_gap_spells: int = 0
    limit_events: int = 0              # over all consecutive kept rows (prices only)
    limit_events_traded: int = 0       # consecutive sessions both with confirmed trading
    limit_down_traded: int = 0
    limit_up_traded: int = 0
    traded_return_pairs: int = 0       # denominator for the three counts above
    off_calendar_traded: int = 0
    off_calendar_filler_dropped: int = 0

    def as_dict(self) -> dict[str, int]:
        return dict(self.__dict__)


@dataclass
class VolumeModel:
    basis: str                       # "observed" | "scenario: <description>" | "none"
    evidence_sessions: int
    median_volume: float             # shares; scale of executable volume
    mu: float
    rho: float
    beta: float
    abs_z_mean: float
    eta_by_date: dict[date, float] = field(default_factory=dict)
    zero_by_date: dict[date, bool] = field(default_factory=dict)
    eta_pool: np.ndarray = field(default_factory=lambda: np.zeros(1))
    zero_share: float = 0.0
    x_last: float = 0.0
    se: dict[str, float] = field(default_factory=dict)
    limit_down: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        ld = {k: v for k, v in self.limit_down.items() if k != "ratios"}
        return {"basis": self.basis, "evidence_sessions": self.evidence_sessions, "median_volume": self.median_volume,
                "rho": self.rho, "beta_abs_return": self.beta, "eta_sd": float(np.std(self.eta_pool)),
                "zero_volume_share": self.zero_share, "x_last": self.x_last, "standard_errors": self.se,
                "limit_down_evidence": ld}


def calendar_for(market: str, start: date, end: date) -> Any:
    if market == "CRYPTO":
        # Crypto trades every calendar day (one daily bar per UTC day).
        from app.historical_data.calendars import SessionCalendar
        return SessionCalendar("CRYPTO-24x7", {}, weekends=True)
    return ngx_calendar(start, end) if market == "NGX" else nyse_calendar(start, end)


def classify(market: str, bars: list[dict[str, Any]], limit: float | None) -> tuple[list[dict[str, Any]], SessionAudit,
                                                                                 dict[date, str]]:
    """Return the bars kept (on calendar sessions, plus traded off-calendar rows), the audit
    and a per-date class map including missing calendar sessions."""
    a = SessionAudit()
    if not bars:
        return [], a, {}
    bars = sorted(bars, key=lambda b: b["bar_date"])
    cal = calendar_for(market, bars[0]["bar_date"], bars[-1]["bar_date"])
    by_date = {b["bar_date"]: b for b in bars}
    sessions = cal.sessions(bars[0]["bar_date"], bars[-1]["bar_date"])
    a.calendar_sessions = len(sessions)
    cls: dict[date, str] = {}
    kept = []
    for b in bars:
        d = b["bar_date"]
        src = b.get("volume_source", "observed" if b.get("volume_reported") else "missing")
        on = cal.is_session(d)
        if not on:
            if src == "observed" and float(b.get("volume") or 0) > 0:
                a.off_calendar_traded += 1
                cls[d] = "off_calendar_traded"
                kept.append(b)
            else:
                a.off_calendar_filler_dropped += 1
            continue
        kept.append(b)
        if src == "observed" and float(b.get("volume") or 0) > 0:
            cls[d], a.traded = "traded", a.traded + 1
        elif src == "observed_no_trade":
            cls[d], a.zero_volume = "zero_volume", a.zero_volume + 1
        else:
            cls[d], a.volume_missing = "volume_missing", a.volume_missing + 1
    a.rows = len(kept)
    run: list[date] = []
    for d in sessions + [None]:      # type: ignore[list-item]
        if d is not None and d not in by_date:
            run.append(d)
            continue
        kind = ("data_gap" if len(run) >= DATA_GAP_RUN else "suspected_suspension" if len(run) >= SUSPENSION_RUN
                else "missing")
        for x in run:
            cls[x] = kind
        if kind == "data_gap":
            a.data_gap_spells += 1
            a.data_gap_sessions += len(run)
        elif kind == "suspected_suspension":
            a.suspected_suspension_spells += 1
            a.suspected_suspension_sessions += len(run)
        else:
            a.missing += len(run)
        run = []
    traded_cls = ("traded", "off_calendar_traded")
    for p, c in itertools.pairwise(kept):
        if cls.get(p["bar_date"]) in traded_cls and cls.get(c["bar_date"]) in traded_cls:
            a.traded_return_pairs += 1
    if limit:
        up, dn = math.log(1 + limit), math.log(1 - limit)
        for p, c in itertools.pairwise(kept):
            r = math.log(max(c["close"], 1e-12) / max(p["close"], 1e-12))
            hit_up, hit_dn = r >= up - LIMIT_TOL, r <= dn + LIMIT_TOL
            if hit_up or hit_dn:
                a.limit_events += 1
                if cls.get(p["bar_date"]) in traded_cls and cls.get(c["bar_date"]) in traded_cls:
                    a.limit_events_traded += 1
                    a.limit_up_traded += int(hit_up)
                    a.limit_down_traded += int(hit_dn)
    return kept, a, cls


def limit_down_evidence(bars: list[dict[str, Any]], cls: dict[date, str], limit: float | None,
                        median_volume: float) -> dict[str, Any]:
    """Executable-volume evidence on sessions that closed at the lower price limit: the
    provider-reported volume on those sessions relative to the instrument's median traded
    volume (0 for a reported zero). A close at the limit is not, by itself, evidence of zero
    executable quantity; nor is a positive print a guaranteed fill (participation applies)."""
    if not limit or median_volume <= 0:
        return {"sessions": 0, "ratios": [], "basis": "no price limit" if not limit else "no volume evidence"}
    dn = math.log(1 - limit)
    ratios, dates_ = [], []
    for p, c in itertools.pairwise(bars):
        if cls.get(c["bar_date"]) not in ("traded", "zero_volume", "off_calendar_traded"):
            continue
        r = math.log(max(c["close"], 1e-12) / max(p["close"], 1e-12))
        if r <= dn + LIMIT_TOL:
            ratios.append(float(c["volume"]) / median_volume)
            dates_.append(c["bar_date"].isoformat())
    return {"sessions": len(ratios), "ratios": ratios, "dates": dates_,
            "zero_share": (sum(1 for x in ratios if x <= 0) / len(ratios)) if ratios else None,
            "median_ratio": float(np.median(ratios)) if ratios else None,
            "basis": "observed limit-down sessions with reported volume"}


@dataclass(frozen=True)
class MarketPrior(Prior):
    """RC1's group prior plus the market's record of trading on sessions that closed at the
    lower price limit (reported volume relative to each instrument's median), used for an
    instrument with no such session of its own (5 Dec). RC2 only; RC1's Prior is frozen."""
    limit_down_ratios: tuple[float, ...] = ()


def with_limit_down(p: Prior, ratios: tuple[float, ...]) -> MarketPrior:
    return MarketPrior(**{**asdict(p), "limit_down_ratios": tuple(ratios)})


def pooled_limit_down_ratios(bars_by_key: dict[str, list[dict[str, Any]]], limit: float | None,
                             window: int = 500) -> tuple[float, ...]:
    """Reported volume on sessions that closed at the lower price limit, relative to the
    instrument's median reported traded volume, across a market's instruments (5 Dec): the
    market's own record of trading at the limit. Only bars whose volume is reported count, and
    only one-session moves (consecutive business days)."""
    if not limit:
        return ()
    dn = math.log(1 - limit)
    out: list[float] = []
    for bars in bars_by_key.values():
        rep = [b for b in bars[-window - 1:] if b.get("volume_source", "observed" if b.get("volume_reported")
                                                                  else "missing") == "observed"]
        pos = [float(b["volume"]) for b in rep if float(b.get("volume") or 0) > 0]
        if len(pos) < 20:
            continue
        med = float(np.median(pos))
        for p_, c in itertools.pairwise(rep):
            if int(np.busday_count(p_["bar_date"], c["bar_date"])) != 1:
                continue
            if math.log(max(float(c["close"]), 1e-12) / max(float(p_["close"]), 1e-12)) <= dn + LIMIT_TOL:
                out.append(float(c.get("volume") or 0.0) / med)
    return tuple(out)


def estimate_volume(market: str, bars: list[dict[str, Any]], cls: dict[date, str], z_by_date: dict[date, float],
                    window: int = 500, limit: float | None = None) -> VolumeModel:
    """Volume dynamics from traded and zero-volume sessions only (see module docstring)."""
    rows = [b for b in bars if cls.get(b["bar_date"]) in ("traded", "zero_volume", "off_calendar_traded")]
    if market == "NGX":
        rows = [b for b in rows if b["bar_date"] >= NGX_VOLUME_FROM]
    rows = rows[-window:]
    n = len(rows)
    pos = np.array([float(b["volume"]) for b in rows if float(b["volume"]) > 0])
    if n < MIN_VOLUME_EVIDENCE or pos.size < MIN_VOLUME_EVIDENCE // 2:
        return VolumeModel("none", n, float(np.median(pos)) if pos.size else 0.0, 0.0, 0.0, 0.0, 0.8)
    med = float(np.median(pos))
    zero_by_date = {b["bar_date"]: float(b["volume"]) <= 0 for b in rows}
    xs = [(b["bar_date"], math.log(float(b["volume"]) / med)) for b in rows if float(b["volume"]) > 0]
    d_ = [d for d, _ in xs]
    x = np.array([v for _, v in xs])
    az = np.array([abs(z_by_date.get(d, 0.0)) for d in d_])
    mu = float(x.mean())
    az_m = float(az.mean()) if az.size else 0.8
    y, x1, a1 = x[1:] - mu, x[:-1] - mu, az[1:] - az_m
    X = np.column_stack([x1, a1])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    rho, beta = float(np.clip(coef[0], -0.2, 0.99)), float(coef[1])
    eta = y - X @ np.array([rho, beta])
    dof = max(1, y.size - 2)
    s2 = float(eta @ eta) / dof
    try:
        cov = s2 * np.linalg.inv(X.T @ X)
        se = {"rho": float(math.sqrt(max(cov[0, 0], 0))), "beta": float(math.sqrt(max(cov[1, 1], 0)))}
    except np.linalg.LinAlgError:
        se = {"rho": float("nan"), "beta": float("nan")}
    eta_by_date = dict(zip(d_[1:], (float(e) for e in eta), strict=True))
    vm = VolumeModel("observed", n, med, mu, rho, beta, az_m, eta_by_date, zero_by_date, eta.copy(),
                     float(np.mean(list(zero_by_date.values()))), float(x[-1]), se)
    ev_bars = [b for b in bars if market != "NGX" or b["bar_date"] >= NGX_VOLUME_FROM]
    vm.limit_down = limit_down_evidence(ev_bars[-window - 1:], cls, limit, med)
    return vm


def scenario_volume(pooled: VolumeModel, median_volume_shares: float, description: str) -> VolumeModel:
    """An explicit liquidity scenario for an instrument without execution evidence: the
    median executable volume is given independently (never from the collateral size), and
    the dynamics are borrowed from a pooled market model. Labelled as a scenario."""
    return VolumeModel(f"scenario: {description}", 0, float(median_volume_shares), pooled.mu, pooled.rho,
                       pooled.beta, pooled.abs_z_mean, {}, {}, pooled.eta_pool.copy(), pooled.zero_share,
                       pooled.mu, pooled.se)


def pool_models(models: list[VolumeModel]) -> VolumeModel | None:
    ok = [m for m in models if m.basis == "observed"]
    if not ok:
        return None
    w = np.array([m.evidence_sessions for m in ok], dtype=float)
    w /= w.sum()
    return VolumeModel("pooled", int(sum(m.evidence_sessions for m in ok)), float("nan"),
                       float(sum(wi * m.mu for wi, m in zip(w, ok, strict=True))),
                       float(sum(wi * m.rho for wi, m in zip(w, ok, strict=True))),
                       float(sum(wi * m.beta for wi, m in zip(w, ok, strict=True))),
                       float(sum(wi * m.abs_z_mean for wi, m in zip(w, ok, strict=True))), {}, {},
                       np.concatenate([m.eta_pool for m in ok]),
                       float(sum(wi * m.zero_share for wi, m in zip(w, ok, strict=True))))
