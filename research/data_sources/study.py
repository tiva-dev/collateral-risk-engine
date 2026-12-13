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


def tokenized() -> dict[str, Any]:
    """Tokenized stocks on Kraken (xStocks, 11 Dec 2026): which pairs trade, their daily and
    15-minute prices, order-book depth near the price, and the token's premium or discount to
    the underlying share's consolidated (SIP) close; separately for weekdays and weekends."""
    import itertools
    import statistics
    from datetime import UTC, datetime

    from app.historical_data.crypto_venues import KRAKEN
    out: dict[str, Any] = {}

    def kget(path: str) -> Any:
        code, body = _http(f"{KRAKEN}/{path}")
        if code != 200:
            raise RuntimeError(f"{path}: HTTP {code}")
        j = json.loads(body)
        if j.get("error"):
            raise RuntimeError(f"{path}: {j['error']}")
        return j["result"]
    pairs = kget("AssetPairs?aclass_base=tokenized_asset")
    usd = {k: v for k, v in pairs.items() if str(v.get("quote", "")).endswith("USD") and v.get("status", "online") == "online"}
    out["pairs_total"] = len(pairs)
    out["usd_pairs"] = len(usd)
    out["sample_pairs"] = sorted(v.get("wsname") or k for k, v in usd.items())[:400]
    tick: dict[str, Any] = {}
    names = list(usd)
    for i in range(0, len(names), 40):
        try:
            tick.update(kget("Ticker?asset_class=tokenized_asset&pair=" + ",".join(names[i:i + 40])))
        except Exception as exc:  # noqa: BLE001 - record and continue
            out.setdefault("ticker_errors", []).append(str(exc)[-200:])
    vols = sorted(((float(v["v"][1]) * float(v["c"][0]), k) for k, v in tick.items()), reverse=True)
    out["top_by_24h_usd_volume"] = [{"pair": usd.get(k, {}).get("wsname", k), "usd_24h": round(x)} for x, k in vols[:25]]
    key, sec = os.environ.get("ALPACA_API_KEY", ""), os.environ.get("ALPACA_SECRET_KEY", "")
    hdr = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec}
    detail = {}
    for usd_24h, k in vols[:12]:
        ws = usd.get(k, {}).get("wsname") or k
        base = ws.split("/")[0]
        under = base.removesuffix("x")
        d: dict[str, Any] = {"pair": ws, "underlying": under, "usd_24h": round(usd_24h)}
        try:
            daily = kget(f"OHLC?asset_class=tokenized_asset&pair={k}&interval=1440")
            rows = next(v for kk, v in daily.items() if kk != "last")
            d["daily_bars"] = len(rows)
            d["first_day"] = datetime.fromtimestamp(int(rows[0][0]), UTC).date().isoformat() if rows else None
            q = kget(f"OHLC?asset_class=tokenized_asset&pair={k}&interval=15")
            r15 = next(v for kk, v in q.items() if kk != "last")
            moves = [abs(float(b[4]) / float(a[4]) - 1) for a, b in itertools.pairwise(r15) if float(a[4]) > 0]
            hours = [abs(float(r15[i + 4][4]) / float(r15[i][4]) - 1) for i in range(len(r15) - 4) if float(r15[i][4]) > 0]
            d["bars_15m"] = len(r15)
            d["worst_1h_move_15m"] = round(max(hours), 4) if hours else None
            d["median_15m_move"] = round(statistics.median(moves), 5) if moves else None
            book = kget(f"Depth?asset_class=tokenized_asset&pair={k}&count=200")
            bk = next(iter(book.values()))
            bids = [(float(px), float(qty)) for px, qty, *_ in bk["bids"]]
            asks = [(float(px), float(qty)) for px, qty, *_ in bk["asks"]]
            if bids and asks:
                mid = (bids[0][0] + asks[0][0]) / 2
                d["spread_bps"] = round((asks[0][0] - bids[0][0]) / mid * 1e4, 1)
                for band in (0.005, 0.01, 0.02):
                    d[f"bid_usd_within_{int(band * 1000) / 10}pct"] = round(sum(p_ * q_ for p_, q_ in bids if p_ >= mid * (1 - band)))
            # premium or discount to the share's SIP close, by day of week
            start = datetime.fromtimestamp(int(rows[0][0]), UTC).date().isoformat()
            url = (f"https://data.alpaca.markets/v2/stocks/{under}/bars?timeframe=1Day&feed=sip&adjustment=raw"
                   f"&start={start}&limit=10000")
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310
                sbars = json.loads(resp.read().decode()).get("bars") or []
            share = {str(b["t"])[:10]: float(b["c"]) for b in sbars}
            prem_wd, prem_we = [], []
            last_share = None
            for b in rows:
                day = datetime.fromtimestamp(int(b[0]), UTC).date()
                px = float(b[4])
                if day.isoformat() in share:
                    last_share = share[day.isoformat()]
                    prem_wd.append(px / last_share - 1)
                elif last_share:
                    prem_we.append(px / last_share - 1)       # weekend/holiday close vs the last share close
            def summ(xs: list[float]) -> dict[str, Any] | None:
                if not xs:
                    return None
                ys = sorted(xs)
                return {"n": len(ys), "median": round(statistics.median(ys), 5), "p01": round(ys[int(0.01 * (len(ys) - 1))], 4),
                        "p99": round(ys[int(0.99 * (len(ys) - 1))], 4), "worst_abs": round(max(abs(x) for x in ys), 4)}
            d["premium_trading_days"] = summ(prem_wd)
            d["drift_non_trading_days"] = summ(prem_we)
        except Exception as exc:  # noqa: BLE001
            d["error"] = str(exc)[:300]
        detail[ws] = d
    out["detail"] = detail
    return out


def chains() -> dict[str, Any]:
    """Where tokenized stocks trade (11 Dec 2026): CoinGecko's tokenized-stock categories, the
    chains each token is issued on, and its last-24h volume by venue grouped into chains (DEX
    venues) and centralised exchanges. Public CoinGecko API, paced for its free limit."""
    import time
    base = "https://api.coingecko.com/api/v3"

    def get(path: str) -> Any:
        for attempt in range(4):
            code, body = _http(f"{base}/{path}", timeout=60)
            if code == 200:
                return json.loads(body)
            time.sleep(20 * (attempt + 1))
        raise RuntimeError(f"{path}: HTTP {code}")
    cats = [c for c in get("coins/categories/list") if "stock" in c["category_id"] or "stock" in c["name"].lower()]
    out: dict[str, Any] = {"categories": cats}
    coins: dict[str, dict[str, Any]] = {}
    for c in cats:
        time.sleep(3)
        try:
            for m in get(f"coins/markets?vs_currency=usd&category={c['category_id']}&order=volume_desc&per_page=100&page=1"):
                coins.setdefault(m["id"], {"id": m["id"], "symbol": m["symbol"], "name": m["name"],
                                           "volume_24h": m.get("total_volume") or 0, "market_cap": m.get("market_cap") or 0,
                                           "category": c["category_id"]})
        except Exception as exc:  # noqa: BLE001
            out.setdefault("errors", []).append(f"{c['category_id']}: {exc}"[:200])
    top = sorted(coins.values(), key=lambda x: -x["volume_24h"])[:60]
    def chain_of(market: str) -> str:
        m = market.lower()
        for k, v in (("raydium", "Solana"), ("orca", "Solana"), ("meteora", "Solana"), ("jupiter", "Solana"),
                     ("phoenix", "Solana"), ("solana", "Solana"), ("pancakeswap", "BNB Chain"), ("bsc", "BNB Chain"),
                     ("bnb", "BNB Chain"), ("(ethereum)", "Ethereum"), ("ethereum", "Ethereum"), ("(base)", "Base"),
                     ("aerodrome", "Base"), ("(arbitrum", "Arbitrum"), ("camelot", "Arbitrum"), ("ink", "Ink"),
                     ("robinhood", "Robinhood Chain"), ("(polygon", "Polygon"), ("ston", "TON"), ("dedust", "TON")):
            if k in m:
                return v
        return "CEX"
    by_chain: dict[str, float] = {}
    issued: dict[str, int] = {}
    detail = []
    for c in top:
        time.sleep(4)
        try:
            d = get(f"coins/{c['id']}?localization=false&tickers=true&market_data=false&community_data=false&developer_data=false")
        except Exception as exc:  # noqa: BLE001
            detail.append({**c, "error": str(exc)[:200]})
            continue
        plat = sorted(k for k, v in (d.get("platforms") or {}).items() if k and v)
        for k in plat:
            issued[k] = issued.get(k, 0) + 1
        vol: dict[str, float] = {}
        for t in d.get("tickers") or []:
            v = float((t.get("converted_volume") or {}).get("usd") or 0)
            ch = chain_of(str((t.get("market") or {}).get("name") or ""))
            vol[ch] = vol.get(ch, 0) + v
            by_chain[ch] = by_chain.get(ch, 0) + v
        detail.append({"symbol": c["symbol"], "name": c["name"], "category": c["category"], "issued_on": plat,
                       "volume_by_venue_kind": {k: round(v) for k, v in sorted(vol.items(), key=lambda x: -x[1])}})
    out["tokens_examined"] = len(detail)
    out["volume_24h_by_chain"] = {k: round(v) for k, v in sorted(by_chain.items(), key=lambda x: -x[1])}
    out["issued_on_count"] = dict(sorted(issued.items(), key=lambda x: -x[1]))
    out["detail"] = detail
    return out


def protocols() -> dict[str, Any]:
    """Aave and Morpho (founder, 11 Dec 2026): every market either protocol offers, read-only:
    collateral, loan token, liquidation LTV, size and rate, per chain; Morpho Midnight's public
    order books (open borrow and lend offers). First pass: what each public API returns."""
    def post(url: str, query: str, variables: dict[str, Any] | None = None) -> tuple[int, Any]:
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        req = urllib.request.Request(url, data=body, headers={"content-type": "application/json",
                                                               "User-Agent": "tiva-cri/1.0 (research)"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310 - fixed research URLs
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")[:1500]
        except Exception as exc:  # noqa: BLE001
            return -1, f"{type(exc).__name__}: {exc}"[:400]

    out: dict[str, Any] = {}
    # Morpho Blue (variable rate): every listed market on every chain.
    q = """query($skip:Int){ markets(first: 1000, skip: $skip, where: {listed: true}) {
      pageInfo { countTotal }
      items { marketId lltv morphoBlue { chain { id network } }
              loanAsset { symbol address } collateralAsset { symbol address }
              state { supplyAssetsUsd borrowAssetsUsd liquidityAssetsUsd borrowApy utilization } } } }"""
    items: list[Any] = []
    for skip in range(0, 5000, 1000):
        code, js = post("https://blue-api.morpho.org/graphql", q, {"skip": skip})
        if code != 200 or not isinstance(js, dict) or "data" not in js:
            out["morpho_blue_error"] = {"code": code, "body": str(js)[:800]}
            break
        page = ((js.get("data") or {}).get("markets") or {}).get("items") or []
        items += page
        if len(page) < 1000:
            break
    if items:
        by_chain: dict[str, Any] = {}
        for m in items:
            ch = ((m.get("morphoBlue") or {}).get("chain") or {}).get("network") or "?"
            c = by_chain.setdefault(ch, {"markets": 0, "collaterals": set(), "borrow_usd": 0.0, "supply_usd": 0.0})
            c["markets"] += 1
            if m.get("collateralAsset"):
                c["collaterals"].add(m["collateralAsset"]["symbol"])
            st = m.get("state") or {}
            c["borrow_usd"] += float(st.get("borrowAssetsUsd") or 0)
            c["supply_usd"] += float(st.get("supplyAssetsUsd") or 0)
        out["morpho_blue"] = {"markets": len(items), "by_chain": {
            k: {**v, "collaterals": len(v["collaterals"]), "sample": sorted(v["collaterals"])[:40],
                "borrow_usd": round(v["borrow_usd"]), "supply_usd": round(v["supply_usd"])}
            for k, v in sorted(by_chain.items(), key=lambda kv: -kv[1]["borrow_usd"])},
            "example": items[0]}
    # Morpho Midnight (fixed rate): markets and public books.
    # every Midnight book with open offers (asks = borrowers' offers, bids = lenders')
    open_books = []
    for chain in (1, 8453, 42161, 10, 137, 130, 747474, 4663):
        data, cursor, code, err = [], None, 0, None
        for _ in range(100):
            url = f"https://api.morpho.org/v0/midnight/books?chain_ids={chain}&limit=20" + (f"&cursor={cursor}" if cursor else "")
            code, raw = _http(url)
            try:
                js = json.loads(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw))
            except (ValueError, AttributeError):
                js = {}
            if code != 200:
                err = str(js)[:300]
                break
            data += js.get("data") or []
            cursor = js.get("cursor") or (js.get("pagination") or {}).get("next_cursor") or (js.get("meta") or {}).get("next_cursor")
            if not cursor:
                break
        for b in data:
            if b.get("asks") or b.get("bids"):
                open_books.append({"chain": chain, "market": b.get("market_id"), "loan": b.get("loan_token"),
                                   "collaterals": [c.get("token") for c in b.get("collaterals") or []],
                                   "maturity": b.get("maturity"), "asks": (b.get("asks") or [])[:3],
                                   "bids": (b.get("bids") or [])[:3]})
        out[f"midnight books chain {chain}"] = {"code": code, "books": len(data), "error": err}
    with_asks = [b for b in open_books if b["asks"]]
    out["midnight_open_books"] = {"count": len(open_books), "with_borrow_offers": len(with_asks),
                                  "with_lend_offers": sum(1 for b in open_books if b["bids"]),
                                  "by_chain": {c: sum(1 for b in open_books if b["chain"] == c)
                                               for c in sorted({b["chain"] for b in open_books})},
                                  "borrow_offer_sample": with_asks[:6], "sample": open_books[:3]}
    for path in ("/v0/midnight/markets",):
        code, raw = _http("https://api.morpho.org" + path)
        body = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        try:
            js = json.loads(body)
            data = js.get("data") if isinstance(js, dict) else js
            out[f"midnight {path}"] = {"code": code, "count": len(data) if isinstance(data, list) else None,
                                       "first": (data[0] if isinstance(data, list) and data else data)}
        except ValueError:
            out[f"midnight {path}"] = {"code": code, "body": body[:600]}
    # Aave: the public API (markets and reserves on every chain).
    aq = """query { markets(request: {chainIds: [1, 8453, 42161, 10, 137, 56, 43114, 100, 59144, 324, 534352, 1088, 5000, 146, 57073, 9745, 4326]}) {
      name address chain { chainId name }
      reserves { underlyingToken { symbol address }
                 supplyInfo { maxLTV { value } liquidationThreshold { value } canBeCollateral }
                 borrowInfo { borrowingState }
                 size { usd } } } }"""
    code, js = post("https://api.v3.aave.com/graphql", aq)
    if code == 200 and isinstance(js, dict) and js.get("data"):
        mk = js["data"].get("markets") or []
        rows = []
        for m in mk:
            col = [r["underlyingToken"]["symbol"] for r in m.get("reserves") or []
                   if (r.get("supplyInfo") or {}).get("canBeCollateral")]
            rows.append({"market": m.get("name"), "chain": (m.get("chain") or {}).get("name"),
                         "reserves": len(m.get("reserves") or []), "collaterals": len(col), "sample": col[:40]})
        out["aave"] = {"markets": len(mk), "by_market": rows, "errors": js.get("errors")}
    else:
        out["aave_error"] = {"code": code, "body": str(js)[:1500]}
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
    if "chains" in parts:
        emit("chains", chains())
    if "protocols" in parts:
        emit("protocols", protocols())
    if "tokenized" in parts:
        emit("tokenized", tokenized())
    if "universe" in parts:
        emit("universe", universe())
    if "depeg" in parts:
        # The stablecoin de-peg method and its tests (docs/research/STABLECOIN_DEPEG_PROTOCOL.md).
        from research.methodology_lab import stablecoin_depeg
        emit("depeg", stablecoin_depeg.run())


if __name__ == "__main__":
    main()
