"""Map free-text department / field / title to a small, chart-ready field taxonomy (Owner request).

FIELDS is fixed; the rules live in data/ref/field_taxonomy.csv (order, field, regex) so they can be tuned
without code changes. Rules are tried in `order`, first match wins, case-insensitive. Each source text is
tried in turn (verifier field, department, title); the first one that matches decides. No match -> 'Other'.
"""
from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path

from .. import paths

FIELDS = ("Engineering", "Computer Science", "Natural Sciences", "Medicine & Health", "Social Sciences",
          "Business", "Humanities", "Education", "Law", "Other")


@lru_cache(maxsize=1)
def rules() -> tuple[tuple[str, re.Pattern], ...]:
    with open(Path(paths.REF_DIR) / "field_taxonomy.csv", newline="", encoding="utf-8") as f:
        rows = sorted(csv.DictReader(f), key=lambda r: int(r["order"]))
    out = []
    for r in rows:
        if r["field"] not in FIELDS:
            raise ValueError(f"field_taxonomy.csv: unknown field {r['field']!r}")
        out.append((r["field"], re.compile(r["pattern"], re.IGNORECASE)))
    return tuple(out)


def classify_text(text: str | None) -> str | None:
    if not text or not text.strip():
        return None
    t = text.replace("’", "'")
    for field, rx in rules():
        if rx.search(t):
            return field
    return None


def field_of(*texts: str | None) -> str:
    """Taxonomy field from the first source text that matches a rule; 'Other' if none does."""
    for t in texts:
        if f := classify_text(t):
            return f
    return "Other"
