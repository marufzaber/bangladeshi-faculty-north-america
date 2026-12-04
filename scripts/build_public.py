#!/usr/bin/env python3
"""Build the public release from data/out/faculty.csv.

Rows (Owner, 2026-12-04): High and Medium, professor/lecturer roles (role_type != excluded). Department and
undergrad fields stay blank when unknown (they are not a filter).
Columns (Owner): name, country, institution, department, title, profile_url (first of profile_url,
homepage_url, linkedin_url), undergrad_institution, undergrad_degree, evidence_url.

Writes <out>/data/faculty.csv, <out>/data/browse/ parts, <out>/data/stats.json, and the full-column copy of
the same rows to data/work/public_full.csv (private; read by scripts/public_charts.py).
Usage: python3 scripts/build_public.py <out_dir>
"""
import csv, io, json, re, sys
from collections import Counter
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
REQUIRED = ("name", "country", "institution")   # Owner 2026-12-04: keep rows with blank department/undergrad
COLS = ["name", "country", "institution", "department", "title", "profile_url",
        "undergrad_institution", "undergrad_degree", "evidence_url"]
MAX_BYTES = 450_000
BUET_SHORT = re.compile(r"Bangladesh\s+Univ(?:ersity|\.)?\s+(?:of\s+)?Eng")


def main(out: Path) -> int:
    with (HOME / "data/out/faculty.csv").open(newline="", encoding="utf-8") as f:
        src = list(csv.DictReader(f))
    rows = []
    for r in src:
        if r["confidence"] not in ("High", "Medium") or r["role_type"] == "excluded":
            continue
        # BUET written "Bangladesh Univ. (of) Eng..." was once normalized to "Bangladesh University" upstream
        if r["undergrad_institution"] == "Bangladesh University" and BUET_SHORT.search(" ".join(r["evidence_quote"].split())):
            r["undergrad_institution"] = "Bangladesh University of Engineering and Technology"
        if all(r[k].strip() for k in REQUIRED):
            rows.append(r)
    rows.sort(key=lambda r: (r["country"], r["institution"].casefold(), r["name"].casefold()))

    full = HOME / "data/work/public_full.csv"
    with full.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(src[0].keys())); w.writeheader(); w.writerows(rows)

    def pub(r):
        prof = r["profile_url"] or r["homepage_url"] or r["linkedin_url"]
        return [r["name"], r["country"], r["institution"], r["department"], r["title"], prof,
                r["undergrad_institution"], r["undergrad_degree"], r["evidence_url"]]

    def enc(rs):
        b = io.StringIO(); csv.writer(b, lineterminator="\n").writerows(rs); return b.getvalue().encode()

    (out / "data").mkdir(parents=True, exist_ok=True)
    head = enc([COLS]); body = [pub(r) for r in rows]
    (out / "data/faculty.csv").write_bytes(head + enc(body))
    parts, cur, size = [], [], len(head)
    for r in body:
        b = len(enc([r]))
        if cur and size + b > MAX_BYTES:
            parts.append(cur); cur, size = [], len(head)
        cur.append(r); size += b
    if cur: parts.append(cur)
    bd = out / "data/browse"; bd.mkdir(exist_ok=True)
    for old in bd.glob("faculty_part*.csv"): old.unlink()
    idx = []
    for i, p in enumerate(parts, 1):
        n = f"faculty_part{i:02d}.csv"; (bd / n).write_bytes(head + enc(p))
        idx.append((n, len(p), f"{p[0][1]} {p[0][2]}", f"{p[-1][1]} {p[-1][2]}"))
    stats = {"total": len(rows), "institutions": len({r["institution"] for r in rows}),
             "country": Counter(r["country"] for r in rows), "role_type": Counter(r["role_type"] for r in rows),
             "with_profile_url": sum(1 for r in body if r[5]), "browse": idx,
             "retrieved": [min(r["retrieved_date"] for r in rows if r["retrieved_date"]), max(r["retrieved_date"] for r in rows)]}
    (out / "data/stats.json").write_text(json.dumps(stats, indent=1))
    print(json.dumps({k: stats[k] for k in ("total", "institutions", "country", "role_type", "with_profile_url")}))
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
