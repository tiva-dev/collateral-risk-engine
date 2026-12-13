"""Derive the register's §B and §C dispositions from the §A finding rows.

A requirement row carries ``@DISP(F05,F06)@``. Its disposition is ACCEPTED only when every
named finding's row in §A ends in ACCEPTED; otherwise NOT ACCEPTED, naming the findings
that are not. Run: ``python docs/governance/derive_dispositions.py`` (prints the resolved
register; ``--write`` replaces the tokens in place, leaving placeholders that still need
evidence untouched).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REGISTER = Path(__file__).with_name("CONSOLIDATED_REGISTER_V050.md")


def finding_status(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        m = re.match(r"\| (F\d\d) \|", line)
        if m:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            out[m.group(1)] = cells[-1]
    return out


def resolve(text: str) -> str:
    st = finding_status(text)

    def disp(m: re.Match[str]) -> str:
        ids = [x.strip() for x in m.group(1).split(",") if x.strip()]
        missing = [f for f in ids if f not in st]
        if missing:
            raise SystemExit(f"unknown findings {missing}")
        pending = [f for f in ids if "{{" in st[f]]
        if pending:
            return f"pending evidence ({', '.join(pending)})"
        bad = [f for f in ids if not st[f].startswith("ACCEPTED")]
        return "ACCEPTED" if not bad else f"NOT ACCEPTED ({', '.join(bad)})"
    return re.sub(r"@DISP\(([^)]*)\)@", disp, text)


if __name__ == "__main__":
    out = resolve(REGISTER.read_text())
    if "--write" in sys.argv:
        REGISTER.write_text(out)
    else:
        sys.stdout.write(out)
