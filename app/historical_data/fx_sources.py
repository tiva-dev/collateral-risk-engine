"""Exchange-rate sources for Lombard's default rates (9 Dec 2026). All free, none needs an account.

* **CBN NFEM** (``cbn_nfem``): the Central Bank of Nigeria's official USD/NGN rate, the
  volume-weighted average of the day's Nigerian Foreign Exchange Market trades, with the day's
  high, low, close and turnover. Published on cbn.gov.ng (reuse with attribution).
* **CBN central rates** (``cbn_central``): the CBN's daily buying, central and selling rates of
  the naira against other currencies (GBP, EUR, ZAR, CNY and others).
* **ECB reference rates** (``ecb``): the European Central Bank's daily reference rates (per EUR)
  for the major currencies; no naira.
* **Alpha Vantage FX_DAILY** (``alpha_vantage_fx``): daily rates on the existing free key
  (shares its 25 requests a day); a cross-check.

Rates are returned as records for ``app.product.datasources.ingest_fx``: ``base``, ``quote``,
``rate_date``, ``rate`` (units of quote per unit of base), ``kind``.
"""

from __future__ import annotations

import csv
import io
import json
import urllib.request
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .providers import ProviderError, validate_provider_url

CBN = "https://www.cbn.gov.ng/api"
ECB = "https://data-api.ecb.europa.eu/service/data/EXR"
HOSTS = {"www.cbn.gov.ng", "data-api.ecb.europa.eu"}
USER_AGENT = "tiva-cri/1.0 (exchange rates)"
CBN_CURRENCY = {"US DOLLAR": "USD", "POUNDS STERLING": "GBP", "EURO": "EUR", "SOUTH AFRICAN RAND": "ZAR",
                "YEN": "JPY", "YUAN/RENMINBI": "CNY", "SWISS FRANC": "CHF", "CFA": "XOF", "DANISH KRONA": "DKK",
                "RIYAL": "SAR", "WAUA": "XUA", "SDR": "XDR"}
ECB_CURRENCIES = ("USD", "GBP", "ZAR", "JPY", "CHF", "CNY")


def _get(url: str, accept: str = "application/json") -> str:
    validate_provider_url(url, HOSTS)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    last: Exception | None = None
    for _ in range(3):
        try:
            # URL scheme and host are validated above.
            with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310
                return r.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - retried, then raised
            last = exc
    raise ProviderError(f"exchange-rate request failed: {type(last).__name__}", provider="fx")


def _num(x: Any) -> float | None:
    try:
        v = float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _cbn_date(x: Any) -> str | None:
    s = str(x or "").strip()
    for fmt in ("%Y-%m-%d", "%B-%d-%Y", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s[:10] if fmt == "%Y-%m-%d" else s, fmt).replace(tzinfo=UTC).date().isoformat()
        except ValueError:
            continue
    return None


def parse_cbn_nfem(payload: Any, since: date | None = None) -> list[dict[str, Any]]:
    out = []
    for r in payload if isinstance(payload, list) else []:
        if not isinstance(r, dict):
            continue
        d, rate = _cbn_date(r.get("ratedate")), _num(r.get("weightedAvgRate"))
        if not d or rate is None or (since and d < since.isoformat()):
            continue
        out.append({"base": "USD", "quote": "NGN", "rate_date": d, "rate": rate, "kind": "official",
                    "detail": {"closing": _num(r.get("closingrate")), "high": _num(r.get("highestrate")),
                               "low": _num(r.get("lowestrate")),
                               "turnover_usd": _num(r.get("nfeM_Total_Turnover")),
                               "deals": _num(r.get("noOfDeals"))}})
    return sorted(out, key=lambda x: x["rate_date"])


def parse_cbn_central(payload: Any, since: date | None = None) -> list[dict[str, Any]]:
    out = []
    for r in payload if isinstance(payload, list) else []:
        if not isinstance(r, dict):
            continue
        ccy = CBN_CURRENCY.get(str(r.get("currency", "")).strip().upper())
        d, rate = _cbn_date(r.get("ratedate")), _num(r.get("centralrate"))
        if not ccy or not d or rate is None or (since and d < since.isoformat()):
            continue
        out.append({"base": ccy, "quote": "NGN", "rate_date": d, "rate": rate, "kind": "official"})
    return sorted(out, key=lambda x: (x["rate_date"], x["base"]))


def parse_ecb_csv(text: str) -> list[dict[str, Any]]:
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        rate = _num(r.get("OBS_VALUE"))
        ccy = str(r.get("CURRENCY") or "").upper()
        d = str(r.get("TIME_PERIOD") or "")[:10]
        if rate is None or len(ccy) != 3 or len(d) != 10:
            continue
        out.append({"base": "EUR", "quote": ccy, "rate_date": d, "rate": rate, "kind": "reference"})
    return sorted(out, key=lambda x: (x["rate_date"], x["quote"]))


def cbn_nfem(since: date | None = None) -> list[dict[str, Any]]:
    return parse_cbn_nfem(json.loads(_get(f"{CBN}/GetAllNFEM_Rates")), since)


def cbn_central(since: date | None = None) -> list[dict[str, Any]]:
    return parse_cbn_central(json.loads(_get(f"{CBN}/GetAllExchangeRates")), since)


def ecb(since: date, currencies: tuple[str, ...] = ECB_CURRENCIES) -> list[dict[str, Any]]:
    url = f"{ECB}/D.{'+'.join(currencies)}.EUR.SP00.A?startPeriod={since.isoformat()}&format=csvdata"
    return parse_ecb_csv(_get(url, "text/csv"))


def daily_lombard(days: int = 10) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    """The last ``days`` of each source, keyed by source name, with errors."""
    since = datetime.now(UTC).date() - timedelta(days=days)
    out: dict[str, list[dict[str, Any]]] = {}
    errors = []
    for name, fn in (("cbn_nfem", lambda: cbn_nfem(since)), ("cbn_central", lambda: cbn_central(since)),
                     ("ecb", lambda: ecb(since))):
        try:
            out[name] = [{k: v for k, v in r.items() if k != "detail"} for r in fn()]
        except Exception as exc:  # noqa: BLE001 - reported with the ingestion run
            errors.append({"instrument": f"fx:{name}", "error": str(exc)[:300]})
    return out, errors
