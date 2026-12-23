"""Fail when the three numbers in the Overview differ from the Quality page (ADR 010).

The numbers come from a CI run and from the server, so no file in this repository can
prove them. This only keeps docs/overview.md and docs/quality.md equal.

    python scripts/check_overview_numbers.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OVERVIEW = "docs/overview.md"
QUALITY = "docs/quality.md"

OVERVIEW_LINE = re.compile(
    r"^\*\*(\d+)\*\* tests passed in CI\b.* · \*\*(\d+)\*\* backends in production\b.*"
    r" · \*\*(\d+)\*\* test markers found in ",
    re.MULTILINE,
)
# What the number is -> row label in the Quality page, and the number in its cells.
QUALITY_ROWS = {
    "Automated tests": ("Automated tests", re.compile(r"^(\d+) passed$")),
    "Backends in production": ("Backends in production", re.compile(r"^(\d+)$")),
    "Test markers found": ("Privacy", re.compile(r"^(\d+) markers found\b")),
}


def rows(markdown: str, label: str) -> list[list[str]]:
    """The cells after `label`, for every table row that starts with it."""
    cells = ([c.strip() for c in line.strip().strip("|").split("|")]
             for line in markdown.splitlines() if line.startswith("|"))
    return [row[1:] for row in cells if row[0] == label]


def problems(overview: str, quality: str) -> list[str]:
    """What is wrong, one line each. Empty when the numbers agree."""
    found: list[str] = []
    lines = OVERVIEW_LINE.findall(overview)
    if len(lines) != 1:
        found.append(f"{OVERVIEW}, line with the three numbers: expected once, found {len(lines)}")
    for position, (what, (label, number)) in enumerate(QUALITY_ROWS.items()):
        values = [m[1] for row in rows(quality, label) for cell in row if (m := number.match(cell))]
        if len(values) != 1:
            found.append(f"{QUALITY}, number in row '{label}': expected once, found {len(values)}")
        elif len(lines) == 1 and lines[0][position] != values[0]:
            found.append(f"{what}: {OVERVIEW} says {lines[0][position]}, {QUALITY} says {values[0]}")
    return found


def main(root: Path = ROOT) -> int:
    found = problems(*((root / name).read_text(encoding="utf-8") for name in (OVERVIEW, QUALITY)))
    for problem in found:
        print(f"FAIL {problem}", file=sys.stderr)
    if not found:
        print("PASS: the Overview numbers match the Quality page")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
