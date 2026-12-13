"""RC2 market profiles: RC1's (app.markets.profiles, frozen) plus markets added for RC2.

CRYPTO (6 Dec 2026): crypto assets priced in US dollars, trading every calendar day around the
clock with no daily price limit. Data: Alpaca crypto bars (daily, from January 2021; volume is
Alpaca's own venue only, a small part of the global market, so liquidity is understated).
"""

from __future__ import annotations

from app.markets.profiles import PROFILES as RC1_PROFILES
from app.markets.profiles import MarketProfile
from app.markets.profiles import profile_for_exchange as _rc1_profile

CRYPTO = MarketProfile(
    code="CRYPTO",
    name="Crypto assets (USD pairs)",
    exchanges=("CRYPTO", "ALPACA_CRYPTO"),
    currency="USD",
    timezone="UTC",
    session_local=("00:00", "23:59"),
    settlement_days=0,
    daily_price_limit=None,
    max_participation_rate=0.10,
    spread_floor=0.0005,
    spread_fallback=0.002,
    currency_convertibility="free",
    volume_reported_from=None,
    provenance={
        "sessions": "configured: every calendar day (24/7 trading); one daily bar per UTC day",
        "settlement_days": "configured: on-chain or venue settlement within the session (T+0)",
        "daily_price_limit": "configured: none",
        "max_participation_rate": "assumption: CRI default 10% of the venue's volume",
        "volume": "observed: Alpaca crypto venue only (understates the global market)",
        "spread_floor": "assumption: research default",
    },
)

PROFILES: dict[str, MarketProfile] = {**RC1_PROFILES, CRYPTO.code: CRYPTO}
SESSIONS_PER_YEAR: dict[str, int] = {"US": 252, "NGX": 252, "CRYPTO": 365}


def profile_for_exchange(exchange: str) -> MarketProfile | None:
    p = _rc1_profile(exchange)
    if p is not None:
        return p
    return CRYPTO if (exchange or "").upper() in CRYPTO.exchanges else None


def sessions_per_year(market: str) -> int:
    return SESSIONS_PER_YEAR.get(market, 252)
