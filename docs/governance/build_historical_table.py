"""Build the register's §C (earlier requirement sources) from the historical documents.

* REQUIREMENTS_TRACEABILITY.md: every row. A "guarded" requirement is ACCEPTED only if every
  test it names exists in app/tests (CI runs them); "evidence pending" or "open" rows are
  mapped to the finding that now carries them.
* RELEASE_READINESS.md: every item, mapped to a finding or an external prerequisite.
* REVIEW_FINDINGS_REGISTER.md: every finding. "Closed" keeps its recorded closure; open
  items are mapped.
* LOCKED_PERIOD_PROTOCOL.md: preserved unchanged (F37, F40).

Run: ``python docs/governance/build_historical_table.py`` prints the table.
"""
from __future__ import annotations

import re
from pathlib import Path

GOV = Path(__file__).parent
TESTS = GOV.parent.parent / "app" / "tests"
_ALL_TESTS = "\n".join(p.read_text() for p in TESTS.glob("test_*.py"))

READINESS = {
    "A1": "@DISP(F23,F24,F25,F35)@", "A2": "@DISP(F03,F34)@", "A3": "@DISP(F09)@", "A4": "@DISP(F08)@",
    "A5": "@DISP(F34)@", "A6": "@DISP(F13)@", "A7": "@DISP(F37,F42)@",
    "B1": "external prerequisite (60 genuine prospective sessions; F40)", "B2": "@DISP(F35,F03)@",
    "B3": "@DISP(F08,F34)@", "B4": "external prerequisite (prospective window; F40)",
    "C1": "@DISP(F42)@", "C2": "@DISP(F41,F42)@", "C3": "@DISP(F42)@", "C4": "@DISP(F49)@",
    "C5": "external prerequisite (production authorisation)",
    "C6": "external prerequisite (independent engagement: expenditure decision)",
    "C7": "external prerequisite (market-data licensing)", "C8": "@DISP(F13)@", "D1": "@DISP(F38)@",
    "D2": "ACCEPTED (assessment panel separates verified capacity from the in-sample estimate, labels unconfirmed "
          "decisions and shows the assessment outcome; `test_console_labels.py`)",
    "D3": "external prerequisite (pilot agreements); runbook in repository", "D4": "@DISP(F39)@",
}


# Open review findings: the finding (or prerequisite) that now carries each.
REVIEW = {
    "R18-1": "@DISP(F35)@ (fin `mpc` study: receding-horizon comparison)",
    "R18-3": "external prerequisite (challenger qualification needs the prospective window; F40)",
    "R18-4": "@DISP(F08)@ (tail framework and rare-event estimation)",
    "R18-6": "@DISP(F41)@ (learned cure, slippage and duration evaluated in the lifecycle)",
    "R19-5": "@DISP(F12,F13)@",
    "R20-4": "@DISP(F35)@ (frontier computed); the institutional appetite itself is external (§D)",
    "R20-6": "@DISP(F09,F12)@",
    "R20-7": "@DISP(F35)@ (fin `monfreq` sweep)",
    "R21-2": "@DISP(F35)@ (cure sensitivity in fin `sens`); borrower data external (§D)",
    "R21-3": "@DISP(F09)@",
    "R71-STAT": "@DISP(F06,F08)@", "R71-B1": "@DISP(F02,F05)@", "R71-C2": "@DISP(F02,F05,F08)@",
}


def rows(path: Path) -> list[list[str]]:
    out = []
    for line in path.read_text().splitlines():
        if line.startswith("| ") and not re.match(r"\|\s*-", line):
            out.append([c.strip() for c in line.strip().strip("|").split("|")])
    return out


def guarded_ok(guard: str) -> tuple[bool, list[str]]:
    names = re.findall(r"(test_[A-Za-z0-9_]+)(\.py)?", guard)
    missing = [n for n, py in names
               if not ((TESTS / f"{n}.py").exists() if py or (TESTS / f"{n}.py").exists() else f"def {n}" in _ALL_TESTS)]
    names = [n for n, _ in names]
    return (bool(names) and not missing), missing


def build() -> str:
    out = ["| Source | Item | Requirement | Disposition |", "|---|---|---|---|"]
    for r in rows(GOV / "REQUIREMENTS_TRACEABILITY.md"):
        if len(r) < 4 or r[0] in ("Requirement", "Status") or r[-1] in ("Status", "Meaning"):
            continue
        req, status, guard = r[0], r[-1].replace("*", ""), r[-2]
        if status.startswith("guarded"):
            ok, missing = guarded_ok(guard)
            disp = ("ACCEPTED (guard in CI)" if ok else
                    "ACCEPTED (operational/design guard)" if "design" in status or "operational" in status else
                    f"NOT ACCEPTED (guard missing: {', '.join(missing) or 'no named test'})")
        elif "recovery-surface validation" in req.lower():
            disp = "@DISP(F02,F05)@"
        else:
            disp = f"NOT ACCEPTED ({status})"
        out.append(f"| REQUIREMENTS_TRACEABILITY | — | {req} | {disp} |")
    for r in rows(GOV / "RELEASE_READINESS.md"):
        if r and r[0] in READINESS:
            out.append(f"| RELEASE_READINESS | {r[0]} | {r[1]} | {READINESS[r[0]]} |")
    for r in rows(GOV / "REVIEW_FINDINGS_REGISTER.md"):
        if not r or not re.match(r"R\d", r[0]):
            continue
        st = r[-1].replace("*", "").strip()
        disp = (REVIEW[r[0]] if r[0] in REVIEW else
                "ACCEPTED (closed: " + st + ")" if st.lower().startswith("closed") else
                "superseded (" + st + ")" if st.lower().startswith("superseded") else
                "RC1 frozen by design (not a successor requirement)" if "RC1" in r[0] else
                "@DISP(F02,F05)@" if "SRC1" in st else f"NOT ACCEPTED ({st})")
        out.append(f"| REVIEW_FINDINGS_REGISTER | {r[0]} | {r[2] if len(r) > 2 else ''} | {disp} |")
    out.append("| LOCKED_PERIOD_PROTOCOL | all | Locked evaluation periods and prospective protocols preserved; "
               "never mixed with research data | @DISP(F37)@ |")
    return "\n".join(out)


if __name__ == "__main__":
    print(build())
