"""Data-source study (9 Dec 2026): crypto liquidity by venue, and exchange-rate sources.

Crypto: for each instrument, the median daily USD volume over the last 90 days before the
examined-through boundary under each source (the published Alpha Vantage dataset, Alpaca's
venue, Coinbase, Kraken), the days needed to sell a position at CRI's 10% participation under
each, and today's order books on Coinbase and Kraken (depth near the mid and the cost of selling
at once). FX: the CBN NFEM rate (official), Alpha Vantage FX_DAILY and the ECB reference rates,
compared where they overlap. Prints ``DATASRC <section> <base64 gzip json>`` lines.

Research only; nothing here is used by the product.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import statistics
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any

BOUNDARY = date(2026, 11, 25)
SIZES_USD = (500_000.0, 2_500_000.0, 10_000_000.0)
PARTICIPATION = 0.10


def emit(section: str, obj: Any) -> None:
    blob = base64.b64encode(gzip.compress(json.dumps(obj, default=str).encode())).decode()
    print(f"DATASRC {section} {blob}", flush=True)


def _median_usd(bars: list[Any], lo: date, hi: date) -> float | None:
    v = [float(b.close) * float(b.volume) for b in bars if lo <= b.timestamp.date() <= hi and b.volume]
    return statistics.median(v) if len(v) >= 20 else None


def crypto(av_dir: str | None) -> dict[str, Any]:
    from app.historical_data import alpaca_crypto as AC
    from app.historical_data import crypto_venues as CV
    lo, hi = BOUNDARY - timedelta(days=89), BOUNDARY
    av: dict[str, list[Any]] = {}
    if av_dir and Path(av_dir, "DATASET.json").exists():
        from app.learning.datasets import load_research_dataset

        class _B:
            def __init__(self, r: dict[str, Any]) -> None:
                from datetime import UTC, datetime
                self.timestamp = datetime(r["date"].year, r["date"].month, r["date"].day, tzinfo=UTC)
                self.close, self.volume = r["close"], r["volume"]
        ds = load_research_dataset(Path(av_dir))
        av = {s: [_B(r) for r in rows] for s, rows in ds.bars.items()}
    try:
        alp = {k: v.bars for k, v in AC.fetch_daily(AC.UNIVERSE, lo, hi).items()}
    except Exception as exc:  # noqa: BLE001 - recorded
        alp, alp_err = {}, str(exc)[:200]
    else:
        alp_err = None
    out: dict[str, Any] = {"window": [lo, hi], "participation": PARTICIPATION, "alpaca_error": alp_err,
                           "instruments": {}}
    for s in AC.UNIVERSE:
        rec: dict[str, Any] = {}
        try:
            cb = CV.coinbase_daily(s, date(2015, 1, 1), BOUNDARY)
            rec["coinbase_history"] = {"bars": len(cb), "first": cb[0].timestamp.date() if cb else None}
        except Exception as exc:  # noqa: BLE001
            cb, rec["coinbase_error"] = [], str(exc)[:200]
        try:
            kr = CV.kraken_daily(s)
            rec["kraken_history"] = {"bars": len(kr), "first": kr[0].timestamp.date() if kr else None}
        except Exception as exc:  # noqa: BLE001
            kr, rec["kraken_error"] = [], str(exc)[:200]
        adv = {"alpha_vantage": _median_usd(av.get(s, []), lo, hi), "alpaca_venue": _median_usd(alp.get(s, []), lo, hi),
               "coinbase": _median_usd(cb, lo, hi), "kraken": _median_usd(kr, lo, hi)}
        if adv["coinbase"] and adv["kraken"]:
            adv["coinbase_plus_kraken"] = adv["coinbase"] + adv["kraken"]
        rec["median_daily_usd_volume"] = adv
        rec["days_to_sell"] = {src: ({str(int(z)): z / (PARTICIPATION * v) for z in SIZES_USD} if v else None)
                               for src, v in adv.items()}
        # Daily price agreement (Coinbase against the published dataset): a check that the
        # venues describe the same market.
        if av.get(s) and cb:
            a = {b.timestamp.date(): float(b.close) for b in av[s] if lo <= b.timestamp.date() <= hi}
            c = {b.timestamp.date(): float(b.close) for b in cb if lo <= b.timestamp.date() <= hi}
            common = sorted(set(a) & set(c))
            if common:
                diffs = [abs(c[d] / a[d] - 1) for d in common]
                rec["close_vs_alpha_vantage"] = {"days": len(common), "median_abs_diff": statistics.median(diffs),
                                                 "max_abs_diff": max(diffs)}
        for fn in (CV.coinbase_book, CV.kraken_book):
            try:
                b = fn(s)
                rec[f"{b['venue']}_book"] = b
            except Exception as exc:  # noqa: BLE001
                rec[f"{fn.__name__}_error"] = str(exc)[:200]
        for fn in (CV.coinbase_quote, CV.kraken_quote):
            try:
                q = fn(s)
                rec[f"{q['venue']}_quote"] = q
            except Exception as exc:  # noqa: BLE001
                rec[f"{fn.__name__}_error"] = str(exc)[:200]
        out["instruments"][s] = rec
        print(f"crypto {s}: " + json.dumps({k: (round(v) if v else v) for k, v in adv.items()}), flush=True)
    # Alpaca's Kraken feed (locations us-1 / eu-1), reachable with the existing key?
    try:
        from app.historical_data.alpaca import AlpacaTradingHistoricalProvider
        prov = AlpacaTradingHistoricalProvider()
        for loc in ("us-1", "eu-1"):
            try:
                p = prov._request_json(prov.config.alpaca_base_url.rstrip("/")
                                       + f"/v1beta3/crypto/{loc}/latest/quotes?symbols=BTC/USD,ETH/USD")
                out[f"alpaca_{loc}"] = p
            except Exception as exc:  # noqa: BLE001
                out[f"alpaca_{loc}"] = {"error": str(exc)[:200]}
    except Exception as exc:  # noqa: BLE001
        out["alpaca_kraken_feed"] = {"error": str(exc)[:200]}
    return out


def _http(url: str, accept: str = "*/*") -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "tiva-cri/1.0 (research)", "Accept": accept})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:  # nosec B310 - fixed research URLs
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:2000]
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"[:400]


def fx() -> dict[str, Any]:
    out: dict[str, Any] = {}
    # CBN: the rates pages load their tables from an API; find it from the page's scripts.
    pages = ["https://www.cbn.gov.ng/rates/ExchRateByCurrency.html", "https://www.cbn.gov.ng/rates/exrate.html",
             "https://www.cbn.gov.ng/rates/"]
    found: set[str] = set()
    probes: dict[str, Any] = {}
    for p in pages:
        code, body = _http(p)
        probes[p] = {"status": code, "bytes": len(body),
                     "scripts": re.findall(r'<script[^>]+src="([^"]+)"', body)[:20],
                     "api_refs": sorted(set(re.findall(r'["\'](/?api/[A-Za-z0-9_/\-?=&.]+)["\']', body)))[:20]}
        for src in probes[p]["scripts"]:
            u = src if src.startswith("http") else "https://www.cbn.gov.ng" + ("" if src.startswith("/") else "/rates/") + src
            if "cbn.gov.ng" not in u:
                continue
            c2, js = _http(u)
            refs = sorted(set(re.findall(r'["\'`](https?://[^"\'`]*api[^"\'`]*|/?api/[A-Za-z0-9_/\-]+)["\'`]', js)))
            probes.setdefault("scripts", {})[u] = {"status": c2, "bytes": len(js), "api_refs": refs[:30]}
            found |= set(refs)
    cands = {u if u.startswith("http") else "https://www.cbn.gov.ng/" + u.lstrip("/") for u in found}
    cands |= {"https://www.cbn.gov.ng/api/GetAllExchangeRates", "https://www.cbn.gov.ng/api/GetAllNFEMRates",
              "https://www.cbn.gov.ng/api/GetNFEMRates", "https://www.cbn.gov.ng/api/GetExchangeRates"}
    tries = {}
    for u in sorted(cands)[:25]:
        c3, b3 = _http(u, "application/json")
        tries[u] = {"status": c3, "bytes": len(b3), "head": b3[:600]}
    out["cbn"] = {"probes": probes, "api_tries": tries}
    # ECB reference rates (per EUR): USD, GBP, ZAR among others; no NGN.
    c4, b4 = _http("https://data-api.ecb.europa.eu/service/data/EXR/D.USD+GBP+ZAR.EUR.SP00.A"
                   f"?startPeriod={(BOUNDARY - timedelta(days=30)).isoformat()}&format=csvdata")
    out["ecb"] = {"status": c4, "head": b4[:1500], "lines": b4.count("\n")}
    # Alpha Vantage FX_DAILY (free), USD to NGN, ZAR, GBP, EUR.
    key = os.environ.get("ALPHA_VANTAGE_API_KEY")
    av: dict[str, Any] = {}
    if key:
        from app.historical_data.alpha_vantage import AlphaVantageHistoricalProvider
        prov = AlphaVantageHistoricalProvider()
        for to in ("NGN", "ZAR", "GBP", "EUR"):
            try:
                ser = prov.fetch_fx_history("USD", to, BOUNDARY - timedelta(days=120), BOUNDARY, force_refresh=True)
                rates = getattr(ser, "rates", None) or getattr(ser, "observations", None) or []
                av[to] = {"points": len(rates), "warnings": getattr(ser, "warnings", []),
                          "last": [(str(getattr(r, "date", getattr(r, "timestamp", ""))), getattr(r, "rate", None))
                                   for r in rates[-5:]]}
            except Exception as exc:  # noqa: BLE001
                av[to] = {"error": str(exc)[:200]}
    out["alpha_vantage_fx"] = av
    return out


STABLE = ("USDT", "USDC")
DEPEG_WINDOWS = {"usdc_mar_2023": (date(2023, 3, 9), date(2023, 3, 15)), "usdt_may_2022": (date(2022, 5, 10), date(2022, 5, 14))}


def _series_summary(bars: list[Any]) -> dict[str, Any]:
    if not bars:
        return {"bars": 0}
    d = [b.timestamp.date() for b in bars]
    out: dict[str, Any] = {"bars": len(bars), "first": d[0].isoformat(), "last": d[-1].isoformat(),
                           "min_low": min(float(b.low) for b in bars), "max_high": max(float(b.high) for b in bars),
                           "median_usd_volume_90d": _median_usd(bars, BOUNDARY - timedelta(days=89), BOUNDARY)}
    for k, (a, z) in DEPEG_WINDOWS.items():
        w = [float(b.low) for b in bars if a <= b.timestamp.date() <= z]
        out[k + "_low"] = min(w) if w else None
    return out


def stablecoins() -> dict[str, Any]:
    """Which sources carry USDT and USDC daily history (back to 2021, through the 2022 and 2023
    de-pegs), and their current liquidity, before stablecoins are accepted as collateral."""
    from app.historical_data import alpaca_crypto as AC
    from app.historical_data import av_crypto as AV
    from app.historical_data import crypto_venues as CV
    lo = date(2021, 1, 1)
    out: dict[str, Any] = {}
    for sym in STABLE:
        r: dict[str, Any] = {}
        for name, fn in (("coinbase", lambda s=sym: CV.coinbase_daily(s, lo, BOUNDARY)),
                         ("kraken", lambda s=sym: CV.kraken_daily(s)),
                         ("alpaca", lambda s=sym: AC.fetch_daily((s,), lo, BOUNDARY)[s].bars),
                         ("alpha_vantage", lambda s=sym: AV.fetch_daily((s,), lo, BOUNDARY)[s].bars)):
            try:
                r[name] = _series_summary(fn())
            except Exception as exc:  # noqa: BLE001 - recorded
                r[name] = {"error": str(exc)[:200]}
        for name, fn in (("coinbase_quote", lambda s=sym: CV.coinbase_quote(s)), ("kraken_quote", lambda s=sym: CV.kraken_quote(s)),
                         ("coinbase_book", lambda s=sym: CV.coinbase_book(s)), ("kraken_book", lambda s=sym: CV.kraken_book(s))):
            try:
                r[name] = fn()
            except Exception as exc:  # noqa: BLE001 - recorded
                r[name] = {"error": str(exc)[:200]}
        print(f"stablecoin {sym}: " + json.dumps({k: v for k, v in r.items() if "book" not in k}, default=str)[:3000], flush=True)
        out[sym] = r
    return out


STABLE_15M = ("USDT", "USDC", "USDG", "OUSD")
PROBE_DAYS = {"usdt_depeg_2022": date(2022, 5, 12), "usdc_depeg_2023": date(2023, 3, 11), "y2021": date(2021, 6, 1),
              "y2024": date(2024, 12, 2), "y2026_oct": date(2026, 10, 15), "y2026_nov": date(2026, 11, 20)}


def _http(url: str, timeout: float = 20.0) -> tuple[int, bytes]:
    import urllib.error
    req = urllib.request.Request(url, headers={"User-Agent": "cri-data-source-study/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:300]
    except Exception as exc:  # noqa: BLE001 - recorded
        return -1, str(exc)[:300].encode()


def _day_window(d: date) -> tuple[int, int]:
    import calendar as _cal
    t0 = _cal.timegm(d.timetuple())
    return t0, t0 + 86400


def stablecoins_15m() -> dict[str, Any]:
    """Which public sources carry 15-minute USD (or USDT) history for USDT, USDC, USDG and OUSD,
    on the days that matter (the May 2022 and March 2023 de-pegs, and recent days), before the
    de-peg method is tested on 15-minute prices."""
    out: dict[str, Any] = {}
    for sym in STABLE_15M:
        r: dict[str, Any] = {}
        for label, d in PROBE_DAYS.items():
            a, z = _day_window(d)
            cell: dict[str, Any] = {}
            # Coinbase Exchange, 15-minute candles against USD
            st, body = _http(f"https://api.exchange.coinbase.com/products/{sym}-USD/candles?granularity=900"
                             f"&start={a}&end={z - 1}")
            try:
                rows = json.loads(body) if st == 200 else []
                cell["coinbase"] = {"n": len(rows), "low": min((x[1] for x in rows), default=None)}
            except ValueError:
                cell["coinbase"] = {"status": st}
            if st != 200:
                cell["coinbase"] = {"status": st}
            # Bitstamp, 15-minute OHLC against USD
            st, body = _http(f"https://www.bitstamp.net/api/v2/ohlc/{sym.lower()}usd/?step=900&limit=96&start={a}")
            try:
                data = (json.loads(body).get("data") or {}).get("ohlc") or [] if st == 200 else []
                cell["bitstamp"] = {"n": len(data), "low": min((float(x["low"]) for x in data), default=None)} \
                    if st == 200 else {"status": st}
            except (ValueError, AttributeError):
                cell["bitstamp"] = {"status": st}
            # Binance public archive, 15-minute klines against USDT (monthly files)
            if sym != "USDT":
                ym = f"{d.year}-{d.month:02d}"
                st, _ = _http(f"https://data.binance.vision/data/spot/monthly/klines/{sym}USDT/15m/{sym}USDT-15m-{ym}.zip")
                cell["binance_archive"] = {"status": st}
                # OKX history candles against USDT
                st, body = _http(f"https://www.okx.com/api/v5/market/history-candles?instId={sym}-USDT&bar=15m"
                                 f"&after={z * 1000}&limit=100")
                try:
                    data = json.loads(body).get("data") or [] if st == 200 else []
                    cell["okx"] = {"n": len(data), "low": min((float(x[3]) for x in data), default=None)} \
                        if st == 200 else {"status": st}
                except (ValueError, AttributeError):
                    cell["okx"] = {"status": st}
            r[label] = cell
        # Kraken: pair exists and how far 15-minute OHLC goes back (720 intervals)
        st, body = _http(f"https://api.kraken.com/0/public/OHLC?pair={sym}USD&interval=15")
        try:
            res = json.loads(body).get("result") or {}
            k = next((v for kk, v in res.items() if kk != "last"), [])
            r["kraken"] = {"n": len(k), "first": k[0][0] if k else None, "errors": json.loads(body).get("error")}
        except (ValueError, AttributeError, StopIteration):
            r["kraken"] = {"status": st}
        print(f"stable15 {sym}: " + json.dumps(r, default=str)[:4000], flush=True)
        out[sym] = r
    return out


def universe() -> dict[str, Any]:
    """What 'every stock we have data for' means with today's plans (10 Dec 2026): NGNMarket's
    plan, quota and NGX company list, and whether a name outside Lombard's list returns full
    history; Alpaca's active US-listed assets and a many-symbol daily-bars request."""
    out: dict[str, Any] = {}
    from app.historical_data.ngnmarket import NGNMarketHistoricalProvider
    prov = NGNMarketHistoricalProvider()
    try:
        comps = prov.fetch_company_list(force_refresh=True)
        def sym(c: dict[str, Any]) -> str:
            return str(c.get("symbol") or c.get("ticker") or "").upper()
        kinds: dict[str, int] = {}
        for c in comps:
            k = str(c.get("type") or c.get("security_type") or c.get("sector") or "unknown")
            kinds[k] = kinds.get(k, 0) + 1
        out["ngx_companies"] = len(comps)
        out["ngx_company_fields"] = sorted(comps[0].keys()) if comps else []
        out["ngx_by_type_or_sector"] = dict(sorted(kinds.items(), key=lambda x: -x[1])[:25])
        out["ngx_quota_after_list"] = dict(prov.quota_metadata)
        known = {"MTNN", "AIRTELAFRI", "DANGCEM", "BUACEMENT", "BUAFOODS", "GTCO", "ZENITHBANK", "ACCESSCORP",
                 "UBA", "FIRSTHOLDCO", "SEPLAT", "OANDO", "NESTLE", "DANGSUGAR", "NB"}
        probe = [sym(c) for c in comps if sym(c) and sym(c) not in known][:3]
        hist = {}
        for s_ in probe:
            try:
                ser = prov.fetch_equity_history(s_, date(2018, 1, 1), date(2026, 12, 9), force_refresh=True)
                bars = sorted(ser.bars, key=lambda b: str(b.timestamp))
                hist[s_] = {"bars": len(bars), "first": str(bars[0].timestamp)[:10] if bars else None,
                            "last": str(bars[-1].timestamp)[:10] if bars else None,
                            "with_volume": sum(1 for b in bars if (b.volume or 0) > 0)}
            except Exception as exc:  # noqa: BLE001
                hist[s_] = {"error": str(exc)[:300]}
        out["ngx_history_probe"] = hist
        out["ngx_quota_after_probe"] = dict(prov.quota_metadata)
        out["ngx_calls_made"] = prov.total_api_call_count
    except Exception as exc:  # noqa: BLE001
        out["ngx_error"] = str(exc)[:400]
    key, sec = os.environ.get("ALPACA_API_KEY", ""), os.environ.get("ALPACA_SECRET_KEY", "")
    hdr = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec, "Accept": "application/json"}

    def get(url: str) -> tuple[int, Any]:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=60) as r:  # nosec B310
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode(errors="replace")[:300]
        except Exception as exc:  # noqa: BLE001
            return 0, str(exc)[:300]
    for host in ("https://paper-api.alpaca.markets", "https://api.alpaca.markets"):
        code, body = get(host + "/v2/assets?status=active&asset_class=us_equity")
        if code == 200 and isinstance(body, list):
            ex: dict[str, int] = {}
            for a in body:
                k = f"{a.get('exchange')}{' tradable' if a.get('tradable') else ''}"
                ex[k] = ex.get(k, 0) + 1
            out["us_assets"] = {"host": host.split("//")[1], "active": len(body), "by_exchange": ex,
                                "etf_flag_fields": sorted({k for a in body[:50] for k in a if "etf" in k.lower()}),
                                "attributes_seen": sorted({x for a in body for x in (a.get("attributes") or [])})}
            break
        out.setdefault("us_assets_errors", []).append({"host": host.split("//")[1], "status": code,
                                                         "body": str(body)[:200]})
    syms = ",".join(["AAPL", "MSFT", "F", "PLTR", "SOFI", "AMC", "GME", "BAC", "T", "KO"] * 1)
    code, body = get("https://data.alpaca.markets/v2/stocks/bars?timeframe=1Day&feed=sip&adjustment=raw&limit=10000"
                     f"&start=2026-11-01&end=2026-12-05&symbols={syms}")
    out["us_multi_symbol_bars"] = ({"status": code, "symbols_returned": len((body or {}).get("bars") or {}),
                                    "bars": sum(len(v) for v in ((body or {}).get("bars") or {}).values())}
                                   if code == 200 else {"status": code, "body": str(body)[:200]})
    return out


def main() -> None:
    req = json.loads(Path(sys.argv[1]).read_text()) if len(sys.argv) > 1 else {}
    parts = req.get("parts", ["crypto", "fx"])
    if "fx" in parts:
        emit("fx", fx())
    if "crypto" in parts:
        emit("crypto", crypto(os.environ.get("CRI_CRYPTO_DATASET_DIR")))
    if "stablecoins" in parts:
        emit("stablecoins", stablecoins())
    if "stablecoins_15m" in parts:
        emit("stablecoins_15m", stablecoins_15m())
    if "universe" in parts:
        emit("universe", universe())
    if "depeg" in parts:
        # The stablecoin de-peg method and its tests (docs/research/STABLECOIN_DEPEG_PROTOCOL.md).
        from research.methodology_lab import stablecoin_depeg
        emit("depeg", stablecoin_depeg.run())


if __name__ == "__main__":
    main()
