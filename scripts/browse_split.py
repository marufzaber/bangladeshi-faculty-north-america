#!/usr/bin/env python3
"""Split data/out/faculty.csv into GitHub-viewable parts.

GitHub shows a CSV as a table only when the file is under 512 KiB; faculty.csv outgrew that on Dec 2
(534 KB). This writes data/out/browse/faculty_partNN.csv (all columns, sorted by country, institution,
name, each part under MAX_BYTES) plus data/out/browse/README.md linking them. faculty.csv itself is
unchanged and stays the canonical file. Run after every export (the watchdog does).
"""
import csv
import io
import sys
from pathlib import Path

MAX_BYTES = 450_000


def main(out_dir: Path) -> int:
    src = out_dir / "faculty.csv"
    dst = out_dir / "browse"
    with src.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        rows = list(reader)
    col = {k: i for i, k in enumerate(header)}
    rows.sort(key=lambda r: (r[col["country"]], r[col["institution"]].casefold(), r[col["name"]].casefold()))

    def encode(rs):
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerows(rs)
        return buf.getvalue().encode("utf-8")

    head = encode([header])
    parts, cur, size = [], [], len(head)
    for r in rows:
        b = len(encode([r]))
        if cur and size + b > MAX_BYTES:
            parts.append(cur)
            cur, size = [], len(head)
        cur.append(r)
        size += b
    if cur:
        parts.append(cur)

    dst.mkdir(exist_ok=True)
    for old in dst.glob("faculty_part*.csv"):
        old.unlink()
    lines = ["# faculty.csv, split for viewing on GitHub", "",
             "GitHub shows a CSV as a table only under 512 KB, so the full list is split here, sorted by "
             "country, institution, name. Same columns as `../faculty.csv`, which stays the complete file.", "",
             "| Part | People | From | To |", "|---|---|---|---|"]
    for i, p in enumerate(parts, 1):
        name = f"faculty_part{i:02d}.csv"
        (dst / name).write_bytes(head + encode(p))
        first, last = p[0], p[-1]
        lines.append(f"| [{name}]({name}) | {len(p)} | {first[col['country']]} {first[col['institution']]} "
                     f"| {last[col['country']]} {last[col['institution']]} |")
    lines += ["", f"Total: {len(rows)} people in {len(parts)} parts."]
    (dst / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"browse: {len(rows)} rows -> {len(parts)} parts")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "data/out")))
