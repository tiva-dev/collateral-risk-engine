"""Which of the keeper's troubles a person must hear about (found in the rehearsal of 26 Dec 2026: they only reached a log).

A network that fails once, or a price that is on its way to the chain, is over in minutes. What lasts LASTS is told once,
and again every AGAIN while it goes on. The watcher prints it as ``markets_alarm``; the alert policy emails that line."""
from __future__ import annotations

import re

LASTS = 15 * 60
AGAIN = 6 * 3600
GAP = 5 * 60                     # quiet for longer than this: it was over, and starts anew
MOST = 20

_since: dict[str, tuple[float, float, float, str]] = {}          # kind -> first seen, last seen, last told, its words


def _kind(error: str) -> str:
    """The same trouble worded with other figures is the same trouble. The loan's own number is kept."""
    head, sep, rest = error.partition(": ")
    who, sep2, why = rest.partition(" ") if not rest.startswith("loan ") else (rest[:rest.find(" ", 5)], " ", rest[rest.find(" ", 5) + 1:])
    return head + sep + who + sep2 + re.sub(r"0x[0-9a-fA-F]+|\d[\d.,:T+-]*", "#", why)[:100]


def due(errors: list[str], now: float) -> list[str]:
    """What to tell now, given this pass's errors."""
    for e in errors:
        k = _kind(e)
        first, last, told, _ = _since.get(k, (now, now, float("-inf"), e))
        if now - last > GAP:
            first, told = now, float("-inf")
        _since[k] = (first, now, told, e)
    out: list[str] = []
    for k, (first, last, told, words) in list(_since.items()):
        if now - last > GAP:
            del _since[k]
        elif last == now and now - first >= LASTS and now - told >= AGAIN and len(out) < MOST:
            _since[k] = (first, last, now, words)
            out.append(f"{words} (for {(now - first) / 60:.0f} minutes)")
    return out
