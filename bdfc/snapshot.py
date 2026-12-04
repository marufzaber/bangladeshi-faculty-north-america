"""Export the working database to plain, sorted CSVs under data/harvest/ for periodic git commits.

Raw page text (cache/) is NOT exported: too large, and it is third-party content.
Per-institution files keep git diffs small: unchanged institutions produce identical files.
"""
import csv
import sqlite3
from pathlib import Path

from . import db, paths

HARVEST = paths.REPO / "data" / "harvest"

# table -> (order by, split per institution?)
TABLES = {
    "institutions": ("inst_id", False),
    "directories": ("inst_id, dir_url", False),
    "listings": ("inst_id, listing_id", True),
    "keyword_hits": ("url, hit_id", False),
    "candidates": ("cand_id", False),
    "verifications": ("cand_id", False),
    "persons": ("person_id", False),
    "throttle_log": ("ts", False),
}


def _write(path: Path, cols, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(cols)
        w.writerows(rows)
    tmp.replace(path)


def snapshot(con: sqlite3.Connection, out: Path = HARVEST) -> dict[str, int]:
    counts = {}
    existing = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    for table, (order, split) in TABLES.items():
        if table not in existing:
            continue
        cur = con.execute(f"select * from {table} order by {order}")
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        counts[table] = len(rows)
        if not split:
            _write(out / f"{table}.csv", cols, rows)
            continue
        by_inst: dict[str, list] = {}
        i = cols.index("inst_id")
        for r in rows:
            by_inst.setdefault(r[i] or "_none", []).append(r)
        for inst, rs in by_inst.items():
            _write(out / table / f"{inst}.csv", cols, rs)
    return counts


def main() -> None:
    if not paths.DB_PATH.exists():
        print("no database yet; nothing to snapshot")
        return
    counts = snapshot(db.connect())
    print(" ".join(f"{k}={v}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
