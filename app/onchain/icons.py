"""Official marks next to what comes from elsewhere (Morpho, Aave, a network, a token), served from
Lombard's own address so the pages keep allowing images from Lombard alone. Fetched from
DefiLlama's public icon service, which carries each project's published logo; only names on the
lists below, only bitmap images (never SVG), at most 200 KB, cached a day."""
from __future__ import annotations

import re
import time
import urllib.request
from typing import Any

PROTOCOLS = {"morpho": "morpho", "aave": "aave", "uniswap": "uniswap", "aerodrome": "aerodrome", "circle": "circle",
             "usdt0": "usdt0", "chainalysis": "chainalysis"}
CHAINS = {"ethereum": "rsz_ethereum", "base": "rsz_base", "arbitrum": "rsz_arbitrum", "optimism": "rsz_optimism",
          "polygon": "rsz_polygon", "bsc": "rsz_binance", "avalanche": "rsz_avalanche", "solana": "rsz_solana",
          "robinhood": "rsz_robinhood", "unichain": "rsz_unichain", "ink": "rsz_ink", "monad": "rsz_monad",
          "plasma": "rsz_plasma", "xlayer": "rsz_xlayer", "arc": "rsz_arc", "stable": "rsz_stable",
          "tempo": "rsz_tempo"}
OK_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
MAX_BYTES = 200_000
TTL = 86_400
_cache: dict[str, tuple[float, bytes | None, str]] = {}


def url_for(kind: str, a: str, b: str = "") -> str | None:
    if kind == "protocol" and a in PROTOCOLS:
        return f"https://icons.llamao.fi/icons/protocols/{PROTOCOLS[a]}?w=64&h=64"
    if kind == "chain" and a in CHAINS:
        return f"https://icons.llamao.fi/icons/chains/{CHAINS[a]}?w=64&h=64"
    if kind == "token" and a.isdigit() and len(a) <= 10 and re.fullmatch(r"0x[0-9a-fA-F]{40}", b or ""):
        return f"https://token-icons.llamao.fi/icons/tokens/{int(a)}/{b.lower()}?h=64&w=64"
    return None


def _fetch(url: str) -> tuple[bytes | None, str]:
    req = urllib.request.Request(url, headers={"user-agent": "rpc-client/1.0", "accept": "image/png,image/webp,image/*"})
    with urllib.request.urlopen(req, timeout=10) as r:  # nosec B310 - fixed https hosts built above
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        body = r.read(MAX_BYTES + 1)
    if ctype not in OK_TYPES or len(body) > MAX_BYTES:
        return None, ""
    return body, ctype


def icon(kind: str, a: str, b: str = "", fetch: Any = _fetch) -> tuple[bytes | None, str]:
    """(image bytes, content type), or (None, "") when there is no allowed icon."""
    url = url_for(kind, a.lower() if kind != "token" else a, b)
    if not url:
        return None, ""
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < TTL:
        return hit[1], hit[2]
    try:
        body, ctype = fetch(url)
    except Exception:  # noqa: BLE001 - no icon: the page shows the name's initial instead
        body, ctype = None, ""
    _cache[url] = (time.time() if body else time.time() - TTL + 600, body, ctype)   # a miss is retried in 10 minutes
    return body, ctype
