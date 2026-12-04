#!/usr/bin/env python3
"""Build the public release folder from data/out/faculty.csv.

Public list = High-confidence rows with a professor title (role_type != excluded).
Drops internal/sensitive columns (linkedin_url, note). Writes faculty.csv, browse parts, stats.json.
Usage: python3 scripts/build_public.py <out_dir> [--include-medium]
"""
import csv, io, json, sys
from collections import Counter
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
DROP = {"linkedin_url", "note"}
MAX_BYTES = 450_000


def main(out: Path, include_medium: bool) -> int:
    with (HOME / "data/out/faculty.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    keep = {"High", "Medium"} if include_medium else {"High"}
    rows = [r for r in rows if r["confidence"] in keep and r["role_type"] != "excluded"]
    # BUET written as "Bangladesh Univ. (of) Eng..." was normalized to "Bangladesh University" upstream
    import re
    for r in rows:
        if r["undergrad_institution"] == "Bangladesh University" and re.search(
                r"Bangladesh\s+Univ(?:ersity|\.)?\s+(?:of\s+)?Eng", " ".join(r["evidence_quote"].split())):
            r["undergrad_institution"] = "Bangladesh University of Engineering and Technology"
    rows.sort(key=lambda r: (r["country"], r["institution"].casefold(), r["name"].casefold()))
    cols = [c for c in rows[0].keys() if c not in DROP]
    (out / "data").mkdir(parents=True, exist_ok=True)

    def enc(rs):
        b = io.StringIO(); w = csv.writer(b, lineterminator="\n"); w.writerows(rs); return b.getvalue().encode()

    head = enc([cols]); body = [[r[c] for c in cols] for r in rows]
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
    ci, ii = cols.index("country"), cols.index("institution")
    idx = []
    for i, p in enumerate(parts, 1):
        n = f"faculty_part{i:02d}.csv"; (bd / n).write_bytes(head + enc(p))
        idx.append((n, len(p), f"{p[0][ci]} {p[0][ii]}", f"{p[-1][ci]} {p[-1][ii]}"))
    C = Counter
    stats = {
        "total": len(rows), "institutions": len({r["institution"] for r in rows}),
        "country": C(r["country"] for r in rows), "confidence": C(r["confidence"] for r in rows),
        "role_type": C(r["role_type"] for r in rows), "origin_basis": C(r["origin_basis"] for r in rows),
        "field": C(r["field"] for r in rows).most_common(),
        "undergrad_top": [x for x in C(r["undergrad_institution"] for r in rows).most_common(11) if x[0]][:10],
        "retrieved": [min(r["retrieved_date"] for r in rows if r["retrieved_date"]), max(r["retrieved_date"] for r in rows)],
        "browse": idx,
    }
    (out / "data/stats.json").write_text(json.dumps(stats, indent=1))
    print(json.dumps({k: stats[k] for k in ("total", "institutions", "country", "confidence")}))
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), "--include-medium" in sys.argv))
