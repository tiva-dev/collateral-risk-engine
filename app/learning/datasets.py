"""Private, checksummed research datasets with an enforced information boundary.

Build (in the publishing workflow, from an Official Provider Validation Run):

    python -m app.learning.datasets build <evidence manifest> --market US \
        --source-run 45873299276 --snapshot-id cfa1e9c2... --out dataset/

* Reads the provider replay inputs with the same verified loader the official
  validation uses (per-file content checksums).
* **Physically cuts** every series at the examined-through boundary
  (2026-11-25): nothing from RC1's locked evaluation period is written.
* Writes ``bars.csv.gz``, ``fx.csv.gz`` and ``DATASET.json`` (sha256 and size
  of every file, row and instrument counts, first/last dates, provenance,
  licence terms, boundary).

Load (in research and training jobs): ``load_research_dataset(dir)`` refuses a
dataset whose files do not match the manifest, whose manifest boundary is later
than the examined-through date, or that contains any observation after it.
In GCP the jobs identity can read only the ``examined/`` prefix of the private
research-data bucket, so the boundary is enforced by access control as well as
by validation.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import threading
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from app.platform.governance.data_lock import EXAMINED_THROUGH

LICENCE = {
    "US": "Alpaca market data (SIP feed) obtained under the provider's terms for Tiva's internal research; "
          "not for redistribution; stored privately.",
    "NGX": "NGX end-of-day data obtained under the provider's terms for Tiva's internal research; "
           "not for redistribution; stored privately.",
    "CRYPTO": "Alpaca crypto market data (USD pairs, Alpaca's own venue volume) obtained under the provider's "
              "terms for Tiva's internal research; not for redistribution; stored privately.",
}
BAR_FIELDS = ["symbol", "date", "open", "high", "low", "close", "adj_close", "volume", "value_traded",
              "currency", "trade_status", "range_reported", "volume_reported", "quality"]


class DatasetError(ValueError):
    pass


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _d(ts: Any) -> date:
    return ts.date() if isinstance(ts, datetime) else ts


def _gz_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    # mtime=0 keeps the archive byte-identical for identical content
    with path.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(buf.getvalue().encode())


def build_research_dataset(evidence_manifest: Path, market: str, out: Path, *, source_run: str,
                           snapshot_id: str, boundary: date = EXAMINED_THROUGH) -> dict[str, Any]:
    from app.simulations.config.official_validation_universe import (
        NGX_UNIVERSE,
        US_UNIVERSE,
    )
    from app.simulations.run_official_validation import _load_replay_inputs

    manifest = json.loads(evidence_manifest.read_text())
    bars_by_symbol, fx = _load_replay_inputs(manifest)
    # Provider artifacts can contain several markets: keep only the requested
    # market's universe (and its listing currency), so rows are never mislabelled.
    universe = {"US": set(US_UNIVERSE), "NGX": set(NGX_UNIVERSE)}[market]
    currency = {"US": "USD", "NGX": "NGN"}[market]
    excluded = sorted(s for s in bars_by_symbol if s not in universe)
    bars_by_symbol = {s: [b for b in v if (b.currency or currency) == currency]
                      for s, v in bars_by_symbol.items() if s in universe}
    out.mkdir(parents=True, exist_ok=True)
    rows: list[list[Any]] = []
    cut_rows = 0
    first: date | None = None
    last: date | None = None
    for sym in sorted(bars_by_symbol):
        seen: set[date] = set()
        for b in sorted(bars_by_symbol[sym], key=lambda x: _d(x.timestamp)):
            d = _d(b.timestamp)
            if d > boundary:
                cut_rows += 1
                continue
            if d in seen:
                continue
            seen.add(d)
            prov = b.field_provenance or {}
            rows.append([sym, d.isoformat(), b.open, b.high, b.low, b.close,
                         "" if b.adjusted_close is None else b.adjusted_close, b.volume,
                         "" if b.value_traded is None else b.value_traded, b.currency, b.trade_status,
                         int(prov.get("high", "reported") == "reported" and prov.get("low", "reported") == "reported"),
                         int(prov.get("volume", "reported") == "reported"), b.data_quality_score])
            first = d if first is None or d < first else first
            last = d if last is None or d > last else last
    fx_rows: list[list[Any]] = []
    for (frm, to), rates in sorted(fx.items()):
        for r in rates:
            d = _d(r.timestamp)
            if d <= boundary:
                fx_rows.append([frm, to, d.isoformat(), r.rate])
            else:
                cut_rows += 1
    if not rows:
        raise DatasetError("no bars on or before the boundary")
    _gz_csv(out / "bars.csv.gz", BAR_FIELDS, rows)
    _gz_csv(out / "fx.csv.gz", ["from", "to", "date", "rate"], fx_rows)
    files = [{"name": n, "sha256": _sha256(out / n), "bytes": (out / n).stat().st_size}
             for n in ("bars.csv.gz", "fx.csv.gz")]
    ds_id = hashlib.sha256("".join(str(f["sha256"]) for f in files).encode()).hexdigest()[:16]
    meta = {"dataset_id": f"{market.lower()}-{ds_id}", "market": market, "evidence_class": "public_historical",
            "tier": "examined", "boundary": boundary.isoformat(), "first_date": first.isoformat() if first else None,
            "last_date": last.isoformat() if last else None, "rows": len(rows), "fx_rows": len(fx_rows),
            "instruments": len({r[0] for r in rows}), "rows_removed_after_boundary": cut_rows,
            "excluded_other_market_symbols": excluded,
            "source": {"provider_validation_run": source_run, "snapshot_id": snapshot_id,
                       "evidence_manifest": evidence_manifest.name},
            "licence": LICENCE.get(market, "provider terms; internal research only"),
            "files": files, "created_at": datetime.now(UTC).isoformat()}
    (out / "DATASET.json").write_text(json.dumps(meta, indent=2, sort_keys=True))
    return meta


def _write_dataset(market: str, out: Path, rows: list[list[Any]], cut_rows: int, source: dict[str, Any],
                   boundary: date, excluded: list[str] | None = None) -> dict[str, Any]:
    if not rows:
        raise DatasetError("no bars on or before the boundary")
    out.mkdir(parents=True, exist_ok=True)
    _gz_csv(out / "bars.csv.gz", BAR_FIELDS, rows)
    _gz_csv(out / "fx.csv.gz", ["from", "to", "date", "rate"], [])
    files = [{"name": n, "sha256": _sha256(out / n), "bytes": (out / n).stat().st_size}
             for n in ("bars.csv.gz", "fx.csv.gz")]
    ds_id = hashlib.sha256("".join(str(f["sha256"]) for f in files).encode()).hexdigest()[:16]
    dates = [r[1] for r in rows]
    meta = {"dataset_id": f"{market.lower()}-{ds_id}", "market": market, "evidence_class": "public_historical",
            "tier": "examined", "boundary": boundary.isoformat(), "first_date": min(dates), "last_date": max(dates),
            "rows": len(rows), "fx_rows": 0, "instruments": len({r[0] for r in rows}),
            "rows_removed_after_boundary": cut_rows, "excluded_other_market_symbols": excluded or [],
            "source": source, "licence": LICENCE.get(market, "provider terms; internal research only"),
            "files": files, "created_at": datetime.now(UTC).isoformat()}
    (out / "DATASET.json").write_text(json.dumps(meta, indent=2, sort_keys=True))
    return meta


def crypto_rows(series: dict[str, Any], boundary: date) -> tuple[list[list[Any]], int]:
    """Dataset rows from Alpaca crypto series (one bar per UTC day), cut at the boundary."""
    rows: list[list[Any]] = []
    cut = 0
    for sym in sorted(series):
        seen: set[date] = set()
        for b in sorted(series[sym].bars, key=lambda x: _d(x.timestamp)):
            d = _d(b.timestamp)
            if d > boundary:
                cut += 1
                continue
            if d in seen:
                continue
            seen.add(d)
            prov = b.field_provenance or {}
            rows.append([sym, d.isoformat(), b.open, b.high, b.low, b.close, "", b.volume, "", "USD", b.trade_status,
                         int(prov.get("high", "reported") == "reported" and prov.get("low", "reported") == "reported"),
                         int(prov.get("volume", "reported") == "reported"), b.data_quality_score])
    return rows, cut


def build_crypto_dataset(out: Path, *, start: date = date(2018, 1, 1), boundary: date = EXAMINED_THROUGH,
                         symbols: tuple[str, ...] | None = None, source: str = "alpha_vantage",
                         coinbase_extra: tuple[str, ...] | None = None) -> dict[str, Any]:
    """The crypto research dataset (daily USD bars), cut at the examined-through boundary like
    the US and NGX datasets. Source ``alpha_vantage`` (default): prices and the market's daily
    volume; ``alpaca``: Alpaca's own venue (its volume understates the market thousands of
    times, so it is not used for liquidity)."""
    from app.historical_data import alpaca_crypto as AC
    from app.historical_data import av_crypto as AV
    from app.historical_data import crypto_venues as CV
    syms = tuple(symbols or AC.UNIVERSE)
    series = (AV if source == "alpha_vantage" else AC).fetch_daily(syms, start, boundary)
    # Stablecoins (9 Dec 2026): Coinbase Exchange daily bars (Alpha Vantage's USDT series starts in
    # December 2024 and would miss the May 2022 de-peg).
    extra = tuple(CV.STABLECOINS if coinbase_extra is None else coinbase_extra)
    if extra:
        series.update(CV.fetch_daily(extra, start, boundary))
        syms = syms + tuple(x for x in extra if x not in syms)
    rows, cut = crypto_rows(series, boundary)
    label = ("Alpha Vantage DIGITAL_CURRENCY_DAILY (USD)" if source == "alpha_vantage"
             else "Alpaca crypto v1beta3 daily bars")
    return _write_dataset("CRYPTO", out, rows, cut, {
        "provider": label + (f"; {', '.join(extra)}: Coinbase Exchange daily candles (USD)" if extra else ""),
        "requested_symbols": list(syms), "start": start.isoformat(),
        "volume_scope": ("Alpha Vantage reported daily volume (venues not documented; a fraction of worldwide "
                         "trading)" if source == "alpha_vantage" else "Alpaca crypto venue only"),
        "warnings": {k: v.warnings for k, v in series.items() if v.warnings}}, boundary,
        sorted(s for s in syms if not series.get(s) or not series[s].bars))


def kraken_tokenized_pairs() -> dict[str, str]:
    """Kraken's tokenized stocks against USD (xStocks): {symbol: pair}, e.g. TSLAX -> TSLAxUSD.
    The SPV pairs mirror the x pairs (same trades) and are left out."""
    import urllib.request
    url = "https://api.kraken.com/0/public/AssetPairs?aclass_base=tokenized_asset"
    with urllib.request.urlopen(url, timeout=60) as r:  # nosec B310 - fixed public endpoint
        res = json.loads(r.read().decode())
    if res.get("error"):
        raise DatasetError(f"Kraken AssetPairs: {res['error']}")
    out = {}
    for k, v in res["result"].items():
        ws = str(v.get("wsname") or "")
        if ws.endswith("x/USD") and v.get("status", "online") == "online":
            out[ws.split("/")[0].upper()] = k
    return dict(sorted(out.items()))


def extend_crypto_tokenized(existing: Path, out: Path, *, boundary: date = EXAMINED_THROUGH,
                            pace: float = 1.1) -> dict[str, Any]:
    """Tokenized stocks (11 Dec 2026): Kraken's xStocks added to the crypto dataset. They trade
    on a crypto venue around the clock (24/5, the busiest 24/7), so they take the crypto
    market's calendar and method; their liquidity is the token's own volume on Kraken, not the
    share's. The existing instruments' rows and rates are kept byte for byte. Kraken's daily
    bars go back about two years (720 bars), cut at the boundary."""
    import csv
    import time
    import urllib.request
    with gzip.open(existing / "bars.csv.gz", "rt", newline="") as f:
        base = list(csv.reader(f))
    if base[0] != BAR_FIELDS:
        raise DatasetError("the existing dataset's columns differ")
    rows: list[list[Any]] = base[1:]
    have = {r[0] for r in rows}
    added: dict[str, dict[str, Any]] = {}
    failed: dict[str, str] = {}
    pairs = kraken_tokenized_pairs()
    for sym, pair in pairs.items():
        if sym in have:
            continue
        time.sleep(pace)
        url = f"https://api.kraken.com/0/public/OHLC?asset_class=tokenized_asset&pair={pair}&interval=1440"
        try:
            with urllib.request.urlopen(url, timeout=60) as r:  # nosec B310
                res = json.loads(r.read().decode())
            if res.get("error"):
                raise DatasetError(str(res["error"]))
            bars = next(v for k, v in res["result"].items() if k != "last")
        except Exception as exc:  # noqa: BLE001 - recorded, not fatal
            failed[sym] = str(exc)[:200]
            continue
        n = 0
        first = last = None
        for b in bars:
            d = datetime.fromtimestamp(int(b[0]), UTC).date()
            if d > boundary:
                continue
            o, hi, lo, c, vwap, vol = (float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5]), float(b[6]))
            if c <= 0:
                continue
            rows.append([sym, d.isoformat(), o, hi, lo, c, c, vol, round(vwap * vol, 2) if vwap > 0 else "",
                         "USD", "traded" if vol > 0 else "no_trade", 1, 1, 1.0])
            n += 1
            first = first or d.isoformat()
            last = d.isoformat()
        if n:
            added[sym] = {"sessions": n, "first": first, "last": last, "venue": "kraken", "pair": pair,
                          "kind": "tokenized_stock"}
        else:
            failed[sym] = "no bars on or before the boundary"
    out.mkdir(parents=True, exist_ok=True)
    _gz_csv(out / "bars.csv.gz", BAR_FIELDS, rows)
    (out / "fx.csv.gz").write_bytes((existing / "fx.csv.gz").read_bytes())
    files = [{"name": n_, "sha256": _sha256(out / n_), "bytes": (out / n_).stat().st_size}
             for n_ in ("bars.csv.gz", "fx.csv.gz")]
    ds_id = hashlib.sha256("".join(str(f["sha256"]) for f in files).encode()).hexdigest()[:16]
    old = json.loads((existing / "DATASET.json").read_text())
    dates = [r[1] for r in rows]
    meta = {**old, "dataset_id": f"crypto-{ds_id}", "first_date": min(dates), "last_date": max(dates),
            "rows": len(rows), "instruments": len({r[0] for r in rows}), "files": files,
            "created_at": datetime.now(UTC).isoformat(),
            "extends": {"dataset_id": old["dataset_id"], "instruments_kept_unchanged": sorted(have),
                        "provider": "Kraken xStocks daily bars (public market data)", "added": added,
                        "not_added": failed, "listed_tokenized": len(pairs)}}
    (out / "DATASET.json").write_text(json.dumps(meta, indent=2, sort_keys=True))
    return meta


def extend_ngx_dataset(existing: Path, out: Path, *, start: date = date(2018, 1, 1),
                       boundary: date = EXAMINED_THROUGH, symbols: list[str] | None = None,
                       pace: float = 1.2) -> dict[str, Any]:
    """Every NGX-listed company (10 Dec 2026, founder: the method tested on a subset is applied to
    every stock with data). The existing dataset's rows and exchange rates are kept unchanged, so
    the instruments already in Lombard keep their results; each listed company not yet in it is
    added with the history NGNMarket returns under Tiva's plan, cut at the same boundary. No
    instrument is screened out here: the data checks run at every valuation (rc2-eligibility)."""
    import csv
    import time

    from app.historical_data.ngnmarket import NGNMarketHistoricalProvider
    with gzip.open(existing / "bars.csv.gz", "rt", newline="") as f:
        base = list(csv.reader(f))
    if base[0] != BAR_FIELDS:
        raise DatasetError("the existing dataset's columns differ")
    rows: list[list[Any]] = base[1:]
    have = {r[0] for r in rows}
    prov = NGNMarketHistoricalProvider()
    listed = symbols or sorted({str(c.get("symbol") or "").upper() for c in prov.fetch_company_list(force_refresh=True)
                                if c.get("symbol")})
    added: dict[str, dict[str, Any]] = {}
    failed: dict[str, str] = {}
    cut = 0
    for sym in listed:
        if sym in have:
            continue
        ser = None
        for attempt in range(4):
            time.sleep(pace)                       # the plan's per-minute request limit (Hobby: 60)
            try:
                ser = prov.fetch_equity_history(sym, start, boundary, force_refresh=True)
                failed.pop(sym, None)
                break
            except Exception as exc:  # noqa: BLE001 - one company's failure is recorded, not fatal
                failed[sym] = str(exc)[:200]
                if "429" not in str(exc) and "RATE_LIMITED" not in str(exc):
                    break
                time.sleep(30 * (attempt + 1))
        if ser is None:
            continue
        seen: set[date] = set()
        n = 0
        for b in sorted(ser.bars, key=lambda x: _d(x.timestamp)):
            d = _d(b.timestamp)
            if d > boundary:
                cut += 1
                continue
            if d in seen or (b.currency or "NGN") != "NGN":
                continue
            seen.add(d)
            prov_f = b.field_provenance or {}
            rows.append([sym, d.isoformat(), b.open, b.high, b.low, b.close,
                         "" if b.adjusted_close is None else b.adjusted_close, b.volume,
                         "" if b.value_traded is None else b.value_traded, "NGN", b.trade_status,
                         int(prov_f.get("high", "reported") == "reported" and prov_f.get("low", "reported") == "reported"),
                         int(prov_f.get("volume", "reported") == "reported"), b.data_quality_score])
            n += 1
        if n:
            added[sym] = {"sessions": n, "first": min(seen).isoformat(), "last": max(seen).isoformat()}
        else:
            failed[sym] = "no sessions on or before the boundary"
    out.mkdir(parents=True, exist_ok=True)
    _gz_csv(out / "bars.csv.gz", BAR_FIELDS, rows)
    (out / "fx.csv.gz").write_bytes((existing / "fx.csv.gz").read_bytes())
    files = [{"name": n, "sha256": _sha256(out / n), "bytes": (out / n).stat().st_size}
             for n in ("bars.csv.gz", "fx.csv.gz")]
    ds_id = hashlib.sha256("".join(str(f["sha256"]) for f in files).encode()).hexdigest()[:16]
    old = json.loads((existing / "DATASET.json").read_text())
    dates = [r[1] for r in rows]
    meta = {**old, "dataset_id": f"ngx-{ds_id}", "first_date": min(dates), "last_date": max(dates),
            "rows": len(rows), "instruments": len({r[0] for r in rows}), "rows_removed_after_boundary":
            int(old.get("rows_removed_after_boundary") or 0) + cut, "files": files,
            "created_at": datetime.now(UTC).isoformat(),
            "extends": {"dataset_id": old["dataset_id"], "instruments_kept_unchanged": sorted(have),
                        "provider": "NGNMarket company list and price history (plan as reported by the API)",
                        "added": added, "not_added": failed, "listed_companies": len(listed)}}
    (out / "DATASET.json").write_text(json.dumps(meta, indent=2, sort_keys=True))
    return meta


US_LISTING_EXCHANGES = ("NASDAQ", "NYSE", "ARCA", "BATS", "AMEX")


def _alpaca_get(url: str) -> Any:
    import os
    import urllib.request
    hdr = {"APCA-API-KEY-ID": os.environ.get("ALPACA_API_KEY", ""),
           "APCA-API-SECRET-KEY": os.environ.get("ALPACA_SECRET_KEY", ""), "Accept": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=120) as r:  # nosec B310 - fixed hosts
        return json.loads(r.read().decode())


def us_listed_assets() -> list[dict[str, Any]]:
    """Active, tradable US-listed stocks and ETFs on the national exchanges (no OTC)."""
    assets = _alpaca_get("https://paper-api.alpaca.markets/v2/assets?status=active&asset_class=us_equity")
    return sorted((a for a in assets if a.get("tradable") and a.get("exchange") in US_LISTING_EXCHANGES),
                  key=lambda a: a["symbol"])


def alpaca_daily_bars(symbols: list[str], start: date, end: date, adjustment: str,
                      pace: float = 0.35) -> dict[str, list[dict[str, Any]]]:
    """Daily SIP bars for many symbols in one paged request."""
    import time
    out: dict[str, list[dict[str, Any]]] = {}
    token = None
    base = ("https://data.alpaca.markets/v2/stocks/bars?timeframe=1Day&feed=sip&limit=10000"
            f"&adjustment={adjustment}&start={start.isoformat()}&end={end.isoformat()}"
            f"&symbols={urllib.parse.quote(','.join(symbols), safe=',')}")
    for _ in range(10000):
        for attempt in range(5):
            time.sleep(pace)                     # Alpaca's 200 requests a minute
            try:
                page = _alpaca_get(base + (f"&page_token={urllib.parse.quote(token)}" if token else ""))
                break
            except Exception as exc:
                if attempt == 4:
                    raise
                time.sleep(15 * (attempt + 1) if "429" in str(exc) else 3)
        for sym, bars in (page.get("bars") or {}).items():
            out.setdefault(sym, []).extend(bars)
        token = page.get("next_page_token")
        if not token:
            break
    return out


def _us_asset_type(a: dict[str, Any]) -> str:
    name = f" {str(a.get('name') or '').upper()} "
    return "etf" if any(k in name for k in (" ETF ", " ETF,", " ETN ", " ETF-", " FUND ETF")) else "listed_equity"


def build_us_all(existing: Path, out: Path, *, start: date = date(2018, 1, 1), boundary: date = EXAMINED_THROUGH,
                 batch: int = 100, limit: int | None = None) -> dict[str, Any]:
    """Every US-listed stock and ETF as a sharded dataset (10 Dec 2026, founder: the method tested
    on a subset is applied to every stock with data). The existing US dataset's instruments are
    kept with their rows unchanged; every other active, tradable stock and ETF on the national
    exchanges is added from Alpaca's consolidated (SIP) daily bars: traded prices for valuation,
    split- and dividend-adjusted closes for returns. Asset type: ETF when Alpaca's name says
    ETF or ETN (Alpaca has no ETF flag), otherwise listed equity."""
    w = ShardedWriter("US", out)
    base = load_research_dataset(existing)
    kept = sorted(base.bars)
    for sym in kept:
        w.add(sym, [[sym, r["date"].isoformat(), r["open"], r["high"], r["low"], r["close"], r["adj_close"],
                     r["volume"], "" if r["value_traded"] is None else r["value_traded"], r["currency"],
                     r["trade_status"], int(r["range_reported"]), int(r["volume_reported"]), r["quality"]]
                    for r in base.bars[sym]], asset_type=("etf" if sym in {"SPY", "QQQ", "IWM", "TLT", "HYG"}
                                                          else "listed_equity"))
    assets = [a for a in us_listed_assets() if a["symbol"] not in set(kept)]
    if limit:
        assets = assets[:limit]
    added: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for i in range(0, len(assets), batch):
        chunk = assets[i:i + batch]
        syms = [a["symbol"] for a in chunk]
        raw = alpaca_daily_bars(syms, start, boundary, "raw")
        adj = alpaca_daily_bars(syms, start, boundary, "all")
        for a in chunk:
            sym = a["symbol"]
            adj_by = {str(b["t"])[:10]: float(b["c"]) for b in adj.get(sym, [])}
            rows = []
            seen = set()
            for b in raw.get(sym, []):
                d = str(b["t"])[:10]
                if d in seen or date.fromisoformat(d) > boundary:
                    continue
                seen.add(d)
                rows.append([sym, d, float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"]),
                             adj_by.get(d, float(b["c"])), float(b.get("v") or 0.0), "", "USD", "traded", 1, 1, 1.0])
            if not rows:
                missing.append(sym)
                continue
            vol_days = sum(1 for r in rows if r[7] > 0)
            w.add(sym, rows, asset_type=_us_asset_type(a), name=a.get("name"), exchange=a.get("exchange"),
                  last_close=rows[-1][5], volume_reported_sessions=vol_days)
            added[sym] = {"sessions": len(rows), "exchange": a.get("exchange")}
    return w.finish(existing / "fx.csv.gz", {
        "source": {"provider": "Alpaca SIP daily bars (raw for prices, adjustment=all for returns); listing "
                               "from Alpaca's active, tradable us_equity assets on " + ", ".join(US_LISTING_EXCHANGES)},
        "extends": {"dataset_id": base.meta["dataset_id"], "instruments_kept_unchanged": kept,
                    "added": added, "not_added": missing, "listed": len(assets) + len(kept)}}, boundary)


@dataclass
class ResearchDataset:
    meta: dict[str, Any]
    bars: Mapping[str, list[dict[str, Any]]]       # symbol -> chronologically ordered rows (lazy when sharded)
    fx: list[dict[str, Any]]


def load_research_dataset(directory: Path, boundary: date = EXAMINED_THROUGH) -> ResearchDataset:
    meta = json.loads((directory / "DATASET.json").read_text())
    if meta.get("tier") != "examined":
        raise DatasetError(f"dataset tier {meta.get('tier')!r} is not readable by research")
    if date.fromisoformat(meta["boundary"]) > boundary:
        raise DatasetError(f"dataset boundary {meta['boundary']} is later than {boundary}")
    for f in meta["files"]:
        p = directory / f["name"]
        if not p.exists() or _sha256(p) != f["sha256"] or p.stat().st_size != f["bytes"]:
            raise DatasetError(f"{f['name']} does not match the dataset manifest")
    if meta.get("format") == SHARDED:
        return ResearchDataset(meta, ShardedBars(directory, meta, boundary), _read_fx(directory, boundary))
    bars: dict[str, list[dict[str, Any]]] = {}
    with gzip.open(directory / "bars.csv.gz", "rt") as fh:
        for sym, row in _parse_bar_rows(fh, boundary):
            bars.setdefault(sym, []).append(row)
    fx = _read_fx(directory, boundary)
    for rows in bars.values():
        rows.sort(key=lambda x: x["date"])
    return ResearchDataset(meta, bars, fx)


def _parse_bar_rows(fh: Any, boundary: date) -> Iterator[tuple[str, dict[str, Any]]]:
    for r in csv.DictReader(fh):
        d = date.fromisoformat(r["date"])
        if d > boundary:
            raise DatasetError(f"observation {r['symbol']} {d} is after the boundary {boundary}")
        row: dict[str, Any] = {"date": d, "currency": r["currency"], "trade_status": r["trade_status"],
                               "range_reported": r["range_reported"] == "1",
                               "volume_reported": r["volume_reported"] == "1", "quality": float(r["quality"])}
        for k in ("open", "high", "low", "close", "volume"):
            row[k] = float(r[k])
        row["adj_close"] = float(r["adj_close"]) if r["adj_close"] else row["close"]
        row["value_traded"] = float(r["value_traded"]) if r["value_traded"] else None
        yield r["symbol"], row


def _read_fx(directory: Path, boundary: date) -> list[dict[str, Any]]:
    fx: list[dict[str, Any]] = []
    with gzip.open(directory / "fx.csv.gz", "rt") as fh:
        for r in csv.DictReader(fh):
            d = date.fromisoformat(r["date"])
            if d > boundary:
                raise DatasetError(f"fx observation {d} is after the boundary {boundary}")
            fx.append({"from": r["from"], "to": r["to"], "date": d, "rate": float(r["rate"])})
    return fx


# --------------------------------------------------------------------------- sharded datasets
# A market with thousands of instruments (every US-listed stock and ETF: about 26 million daily
# rows) cannot be held in each service's memory. A sharded dataset keeps one file per instrument
# under bars/, an index (first and last session, session count, asset type, file hash) and the
# market's session list; a service loads an instrument's rows only when it is valued.
SHARDED = "sharded-1"
SHARD_CACHE = 512                 # instruments kept in memory per process


def shard_name(symbol: str) -> str:
    return "bars/" + urllib.parse.quote(symbol, safe="") + ".csv.gz"


class ShardedBars(Mapping[str, list[dict[str, Any]]]):
    """{symbol: rows} over a sharded dataset: keys from the index, rows read on first use (and
    fetched by ``fetch`` when the shard is not on disk), checked against the index's hash."""

    def __init__(self, directory: Path, meta: dict[str, Any], boundary: date = EXAMINED_THROUGH,
                 fetch: Callable[[str, Path], None] | None = None) -> None:
        self.dir, self.boundary, self.fetch = directory, boundary, fetch
        with gzip.open(directory / "instruments.json.gz", "rt") as fh:
            self.index: dict[str, dict[str, Any]] = json.load(fh)
        self._cache: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        self._lock = threading.Lock()

    def __getitem__(self, sym: str) -> list[dict[str, Any]]:
        if sym not in self.index:
            raise KeyError(sym)
        with self._lock:
            if sym in self._cache:
                self._cache.move_to_end(sym)
                return self._cache[sym]
        p = self.dir / shard_name(sym)
        want = self.index[sym]
        if not p.exists() or _sha256(p) != want["sha256"]:
            if self.fetch is None:
                raise DatasetError(f"{sym}: shard missing or does not match the index")
            p.parent.mkdir(parents=True, exist_ok=True)
            self.fetch(shard_name(sym), p)
            if _sha256(p) != want["sha256"]:
                p.unlink(missing_ok=True)
                raise DatasetError(f"{sym}: fetched shard does not match the index")
        with gzip.open(p, "rt") as fh:
            rows = sorted((r for _, r in _parse_bar_rows(fh, self.boundary)), key=lambda x: x["date"])
        with self._lock:
            self._cache[sym] = rows
            while len(self._cache) > SHARD_CACHE:
                self._cache.popitem(last=False)
        return rows

    def __iter__(self) -> Iterator[str]:
        return iter(self.index)

    def __len__(self) -> int:
        return len(self.index)

    def __contains__(self, sym: object) -> bool:
        return sym in self.index


class ShardedWriter:
    """Writes a sharded dataset one instrument at a time (so a build never holds every row)."""

    def __init__(self, market: str, out: Path) -> None:
        self.market, self.out = market, out
        (out / "bars").mkdir(parents=True, exist_ok=True)
        self.index: dict[str, dict[str, Any]] = {}
        self.sessions: set[str] = set()

    def add(self, symbol: str, rows: list[list[Any]], **info: Any) -> None:
        if not rows:
            return
        rows = sorted(rows, key=lambda r: r[1])
        p = self.out / shard_name(symbol)
        _gz_csv(p, BAR_FIELDS, rows)
        self.sessions |= {r[1] for r in rows}
        self.index[symbol] = {"first": rows[0][1], "last": rows[-1][1], "sessions": len(rows),
                              "sha256": _sha256(p), "bytes": p.stat().st_size, **info}

    def finish(self, fx_rows_or_file: list[list[Any]] | Path, meta_extra: dict[str, Any], boundary: date
               ) -> dict[str, Any]:
        if not self.index:
            raise DatasetError("no instruments")
        _gz_json(self.out / "instruments.json.gz", dict(sorted(self.index.items())))
        _gz_json(self.out / "sessions.json.gz", sorted(self.sessions))
        if isinstance(fx_rows_or_file, Path):
            (self.out / "fx.csv.gz").write_bytes(fx_rows_or_file.read_bytes())
        else:
            _gz_csv(self.out / "fx.csv.gz", ["from", "to", "date", "rate"], fx_rows_or_file)
        files = [{"name": n, "sha256": _sha256(self.out / n), "bytes": (self.out / n).stat().st_size}
                 for n in ("instruments.json.gz", "sessions.json.gz", "fx.csv.gz")]
        ds_id = hashlib.sha256("".join(str(f["sha256"]) for f in files).encode()).hexdigest()[:16]
        meta = {"dataset_id": f"{self.market.lower()}-{ds_id}", "market": self.market, "format": SHARDED,
                "evidence_class": "public_historical", "tier": "examined", "boundary": boundary.isoformat(),
                "first_date": min(self.sessions), "last_date": max(self.sessions),
                "rows": sum(int(v["sessions"]) for v in self.index.values()), "fx_rows": None,
                "instruments": len(self.index), "files": files,
                "licence": LICENCE.get(self.market, "provider terms; internal research only"),
                "created_at": datetime.now(UTC).isoformat(), **meta_extra}
        (self.out / "DATASET.json").write_text(json.dumps(meta, indent=2, sort_keys=True))
        return meta


def _gz_json(path: Path, obj: Any) -> None:
    with path.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(json.dumps(obj, sort_keys=True).encode())


def sharded_sessions(directory: Path) -> list[date]:
    with gzip.open(directory / "sessions.json.gz", "rt") as fh:
        return [date.fromisoformat(x) for x in json.load(fh)]


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("manifest")
    b.add_argument("--market", required=True, choices=["US", "NGX"])
    c = sub.add_parser("build-crypto")
    c.add_argument("--out", required=True)
    c.add_argument("--source", default="alpha_vantage", choices=["alpha_vantage", "alpaca"])
    b.add_argument("--source-run", required=True)
    b.add_argument("--snapshot-id", required=True)
    b.add_argument("--out", required=True)
    e = sub.add_parser("extend-ngx")
    e.add_argument("existing")
    e.add_argument("--out", required=True)
    k = sub.add_parser("extend-crypto-tokenized")
    k.add_argument("existing")
    k.add_argument("--out", required=True)
    u = sub.add_parser("build-us-all")
    u.add_argument("existing")
    u.add_argument("--out", required=True)
    u.add_argument("--limit", type=int, default=None)
    v = sub.add_parser("verify")
    v.add_argument("dir")
    a = ap.parse_args()
    if a.cmd == "build":
        meta = build_research_dataset(Path(a.manifest), a.market, Path(a.out), source_run=a.source_run,
                                      snapshot_id=a.snapshot_id)
    elif a.cmd == "extend-crypto-tokenized":
        meta = extend_crypto_tokenized(Path(a.existing), Path(a.out))
    elif a.cmd == "build-us-all":
        meta = build_us_all(Path(a.existing), Path(a.out), limit=a.limit)
    elif a.cmd == "extend-ngx":
        meta = extend_ngx_dataset(Path(a.existing), Path(a.out))
    elif a.cmd == "build-crypto":
        meta = build_crypto_dataset(Path(a.out), source=a.source)
    else:
        meta = load_research_dataset(Path(a.dir)).meta
    print(json.dumps({k: meta.get(k) for k in ("dataset_id", "market", "rows", "instruments", "first_date",
                                            "last_date", "boundary", "rows_removed_after_boundary")}))


if __name__ == "__main__":
    main()
