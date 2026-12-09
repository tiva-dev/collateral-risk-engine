"""Lending Lab data: point-in-time positions from the examined research datasets.

Historical and latest-session assessments read the published examined-tier
datasets (immutable, SHA-256 verified on load, boundary-checked; the RC1 locked
period is not in them and is not readable by this service). A live assessment
uses the platform's own ingested daily bars when every instrument has enough of
them; the response always states which source was used.

Observed and assumed data are kept apart: NGX volume is reported only from
1 August 2025. Each session's volume is observed, an observed session without
trades, missing, or (only if requested) a stated assumption scenario
(``app/rc2/bars.py``). The default is observed volume only; a result that uses an
assumption is labelled "assumption scenario", never evidence.
"""
from __future__ import annotations

import math
import os
import shutil
import tempfile
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from app.candidate.config import CandidateConfig
from app.candidate.engine import data_key
from app.candidate.estimation import group_prior, raw_daily_vol
from app.core.enums import AssetType
from app.core.models import Holding
from app.rc2.assess import Position
from app.rc2.bars import engine_bars, volume_evidence

DATASETS = {"US": "examined/US/us-7e52490d642809f8", "NGX": "examined/NGX/ngx-4715f9503c941403",
            # Crypto (USD pairs, Alpaca): published by the research-dataset-publish workflow.
            "CRYPTO": os.environ.get("CRI_CRYPTO_DATASET", "examined/CRYPTO/crypto-23afd5d4f95684a5")}
CCY = {"US": "USD", "NGX": "NGN", "CRYPTO": "USD", "US+CRYPTO": "USD"}
# Multi-market collateral, step 1 (9 Dec 2026; docs/research/MULTI_MARKET_PROTOCOL.md): markets
# of one currency in one loan. Crypto is aggregated onto the exchange's session calendar (the
# grid): weekend and holiday moves and volume count at the next session. Cross-currency
# collateral stays unsupported until separately validated.
COMPOSITES = {"US+CRYPTO": ("US", "CRYPTO")}
GRID = {"US+CRYPTO": "US"}


def components(market: str) -> tuple[str, ...]:
    return COMPOSITES.get(market, (market,))


def market_of_symbol(market: str, symbol: str) -> str:
    """The component market whose dataset holds ``symbol`` (symbols are unique across a
    composite's markets)."""
    s = symbol.upper()
    hits = [m for m in components(market) if s in dataset(m)["bars"]]
    if len(hits) != 1:
        raise LabDataError(f"{s} is not in the {' or '.join(components(market))} datasets" if not hits else
                           f"{s} is listed in several markets of {market}: give the market")
    return hits[0]


def aggregate_to_grid(rows: list[dict[str, Any]], sessions: list[date]) -> list[dict[str, Any]]:
    """Daily rows (every calendar day) onto exchange sessions: the close on or before each
    session, the high and low since the previous session, and the volume summed over it
    (volume is reported only when every day in the span reported it)."""
    out: list[dict[str, Any]] = []
    k, n = 0, len(rows)
    for g in sessions:
        span = []
        while k < n and rows[k]["date"] <= g:
            span.append(rows[k])
            k += 1
        if not span:
            continue
        last = span[-1]
        highs = [float(r["high"]) for r in span if r.get("high")]
        lows = [float(r["low"]) for r in span if r.get("low")]
        rep = all(bool(r.get("volume_reported", r.get("volume") is not None)) for r in span)
        out.append({**last, "date": g, "open": span[0].get("open") or last.get("open"),
                    "high": max(highs) if highs else last.get("high"), "low": min(lows) if lows else last.get("low"),
                    "volume": float(sum(float(r.get("volume") or 0.0) for r in span)), "volume_reported": rep,
                    "aggregated_days": len(span)})
    return out


def grid_sessions(grid: str, lo: date, hi: date) -> list[date]:
    from app.rc2.v3.market import calendar_for
    return list(calendar_for(grid, lo, hi).sessions(lo, hi))
EXCH = {"US": "NYSE", "NGX": "NGX", "CRYPTO": "CRYPTO"}
US_ETF = {"SPY", "QQQ", "IWM", "TLT", "HYG"}
NGX_VOLUME_FROM = date(2025, 8, 1)
PRIOR_CFG = CandidateConfig(n_paths=400)       # as the validation runs (prior estimation only)
# The validation runner pools its volatility prior over its own instruments; the Lab does
# the same so that its numbers reproduce the evidence runs.
PRIOR_UNIVERSE = {"US": ("AAPL", "JPM", "MSFT", "NVDA", "QQQ", "SPY", "TLT", "TSLA", "XOM"),
                  "NGX": ("ACCESSCORP", "AIRTELAFRI", "DANGCEM", "GTCO", "MTNN", "SEPLAT", "UBA", "ZENITHBANK"),
                  "CRYPTO": ("BTC", "ETH", "SOL", "XRP", "DOGE", "LTC", "BCH", "LINK", "AVAX", "DOT", "UNI", "AAVE")}
_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {}


class LabDataError(ValueError):
    pass


def _dataset_dir(market: str) -> Path:
    local = os.environ.get("CRI_LAB_DATASET_DIR")
    if local:
        return Path(local) / market
    bucket = os.environ.get("CRI_RESEARCH_DATA_BUCKET")
    if not bucket:
        raise LabDataError("no research dataset is configured for the Lab on this service")
    from app.intelligence.benchmark import _gcs_download
    root = Path(tempfile.gettempdir()) / "cri-lab"
    dest = root / market
    if not all((dest / n).exists() for n in ("DATASET.json", "bars.csv.gz", "fx.csv.gz")):
        # Download into a fresh directory and promote it only when complete: a failed
        # download never leaves a partial cache that later requests would trust.
        root.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f"{market}-", dir=root))
        try:
            _gcs_download(f"gs://{bucket}/{DATASETS[market]}", tmp)
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
    return dest


def dataset(market: str) -> dict[str, Any]:
    """{symbol: [rows]} plus metadata, loaded once per process."""
    if market not in DATASETS:
        raise LabDataError(f"market must be one of {sorted(DATASETS)}")
    with _LOCK:
        if market not in _CACHE:
            from app.learning.datasets import load_research_dataset
            ds = load_research_dataset(_dataset_dir(market))
            _CACHE[market] = {"bars": ds.bars, "meta": ds.meta}
    return _CACHE[market]


def instruments(market: str) -> list[dict[str, Any]]:
    d = dataset(market)
    out = []
    for s, rows in sorted(d["bars"].items()):
        vol = [r for r in rows if r["volume"] > 0 and not (market == "NGX" and r["date"] < NGX_VOLUME_FROM)]
        out.append({"symbol": s, "first": rows[0]["date"].isoformat(), "last": rows[-1]["date"].isoformat(),
                    "sessions": len(rows), "volume_reported_sessions": len(vol),
                    "last_close": rows[-1]["close"] or rows[-1]["adj_close"], "asset_type": asset_type(market, s).value})
    return out


def asset_type(market: str, symbol: str) -> AssetType:
    if market == "CRYPTO":
        return AssetType.CRYPTO
    return AssetType.ETF if symbol in US_ETF else AssetType.LISTED_EQUITY


def _priors(market: str, all_rows: dict[str, list[dict[str, Any]]], d: date) -> dict[str, Any]:
    lv = []
    for rows in all_rows.values():
        vis = [{"bar_date": r["date"], "close": float(r["adj_close"] or r["close"])} for r in rows if r["date"] <= d]
        x = raw_daily_vol(vis[-501:], PRIOR_CFG)
        if x:
            lv.append(math.log(x))
    p = group_prior(lv, f"{market} dataset instruments with >= 250 sessions to {d}")
    if p and market == "NGX":

        from app.rc2.v3.market import pooled_limit_down_ratios, with_limit_down
        bars = {k: [{"bar_date": r["date"], "close": float(r["close"]), "volume": float(r.get("volume") or 0.0),
                     "volume_reported": bool(r.get("volume_reported"))} for r in rows if r["date"] <= d]
                for k, rows in all_rows.items()}
        p = with_limit_down(p, pooled_limit_down_ratios(bars, 0.10))
    return {market: p} if p else {}


def apply_overlay(rows: list[dict[str, Any]], overlay: list[tuple[date, float]] | tuple[date, float] | None
                  ) -> list[dict[str, Any]]:
    """Sandbox market overlay: each multiplier applies to prices on and after its own
    effective date (several compose only where they overlap); volumes unchanged. Copies rows;
    the cached dataset is never modified. Results on overlaid prices are hypothetical
    (sandbox simulation), never evidence."""
    if not overlay:
        return rows
    steps = sorted([overlay] if isinstance(overlay, tuple) else overlay)
    out = []
    for r in rows:
        k = 1.0
        for d0, mult in steps:
            if r["date"] >= d0:
                k *= mult
        if k != 1.0:
            r = dict(r)
            for f in ("open", "high", "low", "close", "adj_close"):
                if r.get(f) is not None:
                    r[f] = float(r[f]) * k
        out.append(r)
    return out


def merge_supplement(bars_all: dict[str, list[dict[str, Any]]], supplement: dict[str, list[dict[str, Any]]] | None
                     ) -> dict[str, list[dict[str, Any]]]:
    """Merge the successor's ingested sessions (F11; ``app.product.marketfeed`` rows, latest
    revision) into the examined dataset rows: a session present in both takes the ingested
    revision; a verified suspension or halt is left out (a missing session is a suspected
    suspension, never a trade); volume not reported carries no execution evidence. The
    adjusted series continues the dataset's last adjustment factor (no corporate action is
    known inside the supplement period: stated)."""
    if not supplement:
        return bars_all
    out = dict(bars_all)
    for sym, rows in supplement.items():
        base = list(out.get(sym, []))
        if not base:
            continue
        tmpl = base[-1]
        f = float(tmpl.get("adj_close") or tmpl["close"]) / float(tmpl["close"] or tmpl["adj_close"])
        by = {r["date"]: r for r in base}
        for fr in rows:
            d = date.fromisoformat(str(fr["bar_date"]))
            if fr["trading_status"] in ("suspended", "halted"):
                by.pop(d, None)
                continue
            vs = fr["volume_status"]
            close = float(fr["close"])
            by[d] = {**tmpl, "date": d, "open": float(fr.get("open") or close), "high": float(fr.get("high") or close),
                     "low": float(fr.get("low") or close), "close": close, "adj_close": close * f,
                     "volume": float(fr.get("volume") or 0.0) if vs == "reported" else 0.0,
                     "volume_reported": vs in ("reported", "no_trade"),
                     "trade_status": "no_trade" if vs == "no_trade" else "traded",
                     "range_reported": fr.get("high") is not None and fr.get("low") is not None,
                     "quality": 1.0, "value_traded": None, "feed_revision": fr.get("revision")}
        out[sym] = [by[d] for d in sorted(by)]
    return out


def build_position(market: str, legs: list[dict[str, Any]], decision_date: date | None,
                   volume_assumption: str = "observed_only", volume_multiplier: float = 1.0,
                   value_scale: float = 1.0, price_overlay: dict[str, Any] | None = None,
                   supplement: dict[str, list[dict[str, Any]]] | None = None,
                   quotes: dict[str, dict[str, Any]] | None = None,
                   volume_multipliers: dict[str, float] | None = None) -> Position:
    """legs: [{"symbol", "quantity"} | {"symbol", "market_value"}] (a composite market's legs
    may give their "market"). decision_date None: the latest session common to every leg.
    ``price_overlay``: sandbox price multipliers by symbol (see ``apply_overlay``).
    ``supplement``: ingested sessions (``merge_supplement``)."""
    if not legs:
        raise LabDataError("at least one security is required")
    syms = [str(x["symbol"]).upper() for x in legs]
    if market in COMPOSITES:
        mk_of = {}
        for s_, x in zip(syms, legs, strict=True):
            m_ = str(x.get("market") or "").upper() or market_of_symbol(market, s_)
            if m_ not in COMPOSITES[market]:
                raise LabDataError(f"{s_}: market {m_} is not part of {market}")
            mk_of[s_] = m_
    else:
        mk_of = {s_: market for s_ in syms}
    bars_all: dict[str, list[dict[str, Any]]] = {}
    metas = {}
    for m_ in components(market):
        ds_m = dataset(m_)
        metas[m_] = ds_m["meta"]
        sup_m = {k: v for k, v in (supplement or {}).items() if k in ds_m["bars"]} if supplement else None
        merged = merge_supplement(ds_m["bars"], sup_m)
        for k, v in merged.items():
            if market not in COMPOSITES or mk_of.get(k, m_) == m_ or k in PRIOR_UNIVERSE[m_]:
                bars_all.setdefault(k, v)
    ds = {"meta": metas[components(market)[0]]}
    if price_overlay:
        bars_all = {s: apply_overlay(rows, price_overlay.get(s)) for s, rows in bars_all.items()}
    grid = GRID.get(market)
    if grid:
        # Daily (every-day) markets onto the exchange's sessions.
        lo = min(rows[0]["date"] for s_, rows in bars_all.items() if rows)
        hi = max(rows[-1]["date"] for s_, rows in bars_all.items() if rows)
        sessions = grid_sessions(grid, lo, hi)
        for s_ in list(bars_all):
            m_ = mk_of.get(s_) or next((m for m in components(market) if s_ in PRIOR_UNIVERSE[m]), grid)
            if m_ != grid:
                bars_all[s_] = aggregate_to_grid(bars_all[s_], sessions)
    for s in syms:
        if s not in bars_all:
            raise LabDataError(f"{s} is not in the {market} dataset")
    if len(set(syms)) != len(syms):
        raise LabDataError("each security may appear once")
    common = sorted(set.intersection(*[{r["date"] for r in bars_all[s]} for s in syms]))
    if not common:
        raise LabDataError("the securities have no common session")
    if decision_date is None:
        d = common[-1]
    else:
        prior = [x for x in common if x <= decision_date]
        if not prior:
            raise LabDataError(f"no common session on or before {decision_date}")
        d = prior[-1]
    # F10: valuation at the ACTUAL traded close of the decision date (quantities are actual
    # share counts); adjusted closes serve only the return series (app.rc2.bars).
    prices = {s: next(float(r["close"] or r["adj_close"]) for r in reversed(bars_all[s]) if r["date"] <= d)
              for s in syms}
    # Live quotes (7 Dec): a fresh quote on or after the decision session values the position at
    # the mid; the engine sells at the bid with the quoted spread.
    live: dict[str, dict[str, Any]] = {}
    for s in syms:
        lq = (quotes or {}).get(s)
        if (lq and float(lq.get("bid") or 0) > 0 and float(lq.get("ask") or 0) >= float(lq["bid"])
                and str(lq.get("quoted_at", ""))[:10] >= d.isoformat()):
            live[s] = lq
            prices[s] = (float(lq["bid"]) + float(lq["ask"])) / 2
    qty = {}
    for s, x in zip(syms, legs, strict=True):
        if x.get("quantity") not in (None, ""):
            q = float(x["quantity"])
        elif x.get("market_value") not in (None, ""):
            q = float(x["market_value"]) / prices[s]
        else:
            raise LabDataError(f"{s}: give a quantity or a market value")
        if not (q > 0 and math.isfinite(q)):
            raise LabDataError(f"{s}: quantity must be positive")
        qty[s] = q * value_scale
    assume = None if volume_assumption == "observed_only" else int(volume_assumption.removeprefix("assume_")
                                                                         .removesuffix("d"))
    holdings = [Holding(s, asset_type(mk_of[s], s), qty[s], CCY[mk_of[s]], EXCH[mk_of[s]]) for s in syms]
    bars: dict[str, list[dict[str, Any]]] = {}
    notes: dict[str, Any] = {"source": f"examined dataset {ds['meta'].get('dataset_id')}",
                             "price_overlay": ({k: [[d0.isoformat(), m] for d0, m in
                                                    ([v] if isinstance(v, tuple) else v)]
                                                for k, v in price_overlay.items() if k in syms} or None)
                             if price_overlay else None,
                             "dataset_boundary": ds["meta"].get("boundary"), "decision_date": d.isoformat(),
                             "volume_assumption": volume_assumption, "volume_multiplier": volume_multiplier,
                             "instruments": {}}
    for h in holdings:
        rows = [r for r in bars_all[h.asset_id] if r["date"] <= d]
        vm = volume_multiplier * float((volume_multipliers or {}).get(h.asset_id, 1.0))   # scenario: per instrument
        b = engine_bars(mk_of[h.asset_id], rows, assume, qty[h.asset_id] * prices[h.asset_id], vm)
        bars[data_key(h)] = b
        last60 = b[-60:]
        obs = [x for x in last60 if x["volume_source"] == "observed"]
        stale = sum(1 for a, c in zip(b[-61:-1], b[-60:], strict=False) if abs(a["close"] - c["close"]) < 1e-12)
        ve = volume_evidence(b)
        notes["instruments"][h.asset_id] = {
            "last_bar": b[-1]["bar_date"].isoformat(), "price": prices[h.asset_id],
            "market_value": qty[h.asset_id] * prices[h.asset_id],
            "observed_volume_sessions_last60": ve["observed"],
            "observed_no_trade_sessions_last60": ve["observed_no_trade"],
            "missing_volume_sessions_last60": ve["missing"],
            "assumed_volume_sessions_last60": ve["assumption"],
            "evidence_basis": ve["evidence_basis"],
            "median_observed_volume_last60": (sorted(x["volume"] for x in obs)[len(obs) // 2] if obs else None),
            "unchanged_close_sessions_last60": stale}
    notes["evidence_basis"] = ("observed" if all(x["evidence_basis"] == "observed"
                                                 for x in notes["instruments"].values())
                               else "assumption scenario" if any(x["evidence_basis"] == "assumption scenario"
                                                                 for x in notes["instruments"].values())
                               else "insufficient volume evidence")
    # #69: freshness is measured against the REQUESTED decision date. When one leg is stale the
    # last common session is earlier than the requested date; valuing at that session is
    # fine, but eligibility must still see the requested date, or stale data would pass.
    notes["valuation_date"] = d.isoformat()
    notes["requested_decision_date"] = decision_date.isoformat() if decision_date else None
    elig_date = decision_date if decision_date is not None else d
    notes["decision_date"] = elig_date.isoformat()
    priors: dict[str, Any] = {}
    for m_ in sorted(set(mk_of.values())):
        priors.update(_priors(m_, {s: bars_all[s] for s in PRIOR_UNIVERSE[m_] if s in bars_all}, d))
    if grid:
        notes["grid"] = {"market": market, "calendar": grid, "aggregated": sorted(s for s in syms if mk_of[s] != grid),
                         "rule": "every-day markets aggregated onto the exchange's sessions (close on or before the "
                                 "session; high, low and volume since the previous session)"}
        notes["markets"] = mk_of
    return Position(holdings=holdings, bars=bars, prices=prices, decision_date=elig_date,
                    priors=priors, currency=CCY[market], grid_market=grid,
                    data_notes={**notes, "live_quotes": {s: {k: lq.get(k) for k in ("bid", "ask", "quoted_at", "source")}
                                                         for s, lq in live.items()} or None},
                    quotes={s: {"bid": float(lq["bid"]), "ask": float(lq["ask"]), "quoted_at": lq.get("quoted_at"),
                                "source": lq.get("source")} for s, lq in live.items()})


def now_utc() -> datetime:
    return datetime.now(UTC)
