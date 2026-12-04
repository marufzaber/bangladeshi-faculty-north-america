"""Field-fill overlay: values researched on public pages for people whose department / undergraduate degree was blank.

data/seed/field_fills.csv (name, institution, field, value, source_url, quote) is built from the researchers'
data/work/gapfill/part*_results.csv by `python -m bdfc.merge.fills` and committed. The export applies a fill ONLY to
a blank department / undergrad_institution / undergrad_degree of the person with that name at that institution and
never overwrites a value the pipeline already has. source_url and quote stay in the seed file (the audit trail).
"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

from .. import paths
from . import dedupe

FIELDS = ("department", "undergrad_institution", "undergrad_degree")
COLS = ["name", "institution", "field", "value", "source_url", "quote"]
FORBIDDEN_HOST = re.compile(r"(?i)linkedin\.|facebook\.|twitter\.com|//x\.com|instagram\.|scholar\.google|researchgate\.")

_CACHE: dict = {}   # (path, mtime) -> {(name key, institution): {field: value}}


def seed_path() -> Path:
    return Path(paths.SEED_DIR) / "field_fills.csv"


def _key(name: str, institution: str) -> tuple[str, str]:
    return (dedupe.name_key(name) or (name or "").strip().lower(), (institution or "").strip().lower())


def load(path: Path | None = None) -> dict:
    p = Path(path or seed_path())
    if not p.exists():
        return {}
    ck = (str(p), p.stat().st_mtime_ns)
    if ck not in _CACHE:
        _CACHE.clear()
        out: dict = {}
        with open(p, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("field") in FIELDS and (r.get("value") or "").strip():
                    out.setdefault(_key(r["name"], r["institution"]), {}).setdefault(r["field"], r["value"].strip())
        _CACHE[ck] = out
    return _CACHE[ck]


def apply(row: dict, path: Path | None = None) -> list[str]:
    """Fill the blank department / undergrad_institution / undergrad_degree of an export row in place. -> fields filled."""
    fills = load(path).get(_key(row.get("name", ""), row.get("institution", "")))
    if not fills:
        return []
    from ..keywords import canonical_bd_institution
    from .fields import field_of
    from .quality import clean_department
    done = []
    for f, v in fills.items():
        if row.get(f) not in (None, ""):
            continue                      # never overwrite a value the pipeline has
        if f == "department":
            v = clean_department(v)
        elif f == "undergrad_institution":
            v = canonical_bd_institution(v) or v
        if v:
            row[f] = v
            done.append(f)
    if "department" in done and row.get("field") in (None, "", "Other"):
        row["field"] = field_of(row["department"], row.get("title"))
    return done


def build_seed(work_dir: Path | None = None, out: Path | None = None) -> int:
    """Merge data/work/gapfill/part*_results.csv into the seed file (first value per name+institution+field wins;
    rows without an http(s) source, a quote or a value, or from a forbidden host, are dropped). -> rows written."""
    work = Path(work_dir or Path(paths.REPO) / "data" / "work" / "gapfill")
    rows, seen = [], set()
    for f in sorted(work.glob("part*_results.csv")):
        with open(f, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                v, src, q = (r.get("value") or "").strip(), (r.get("source_url") or "").strip(), (r.get("quote") or "").strip()
                if (r.get("field") not in FIELDS or not v or not q or not re.match(r"https?://", src)
                        or FORBIDDEN_HOST.search(src)):
                    continue
                k = (_key(r["name"], r["institution"]), r["field"])
                if k in seen:
                    continue
                seen.add(k)
                rows.append({c: (r.get(c) or "").strip() for c in COLS})
    dest = Path(out or seed_path())
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(dest)
    return len(rows)


if __name__ == "__main__":
    print(f"{build_seed()} fills written to {seed_path()}", file=sys.stderr)
