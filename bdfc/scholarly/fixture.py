"""Load institutions from a CSV (the hand-made test fixture, or Agent 2's data/ref/institutions.csv)."""
import csv
from pathlib import Path

from .. import paths
from ..db import tx

FIXTURE = paths.REPO / "tests" / "fixtures" / "scholarly" / "institutions.csv"


def load_institutions(con, path: Path | str = FIXTURE) -> int:
    """INSERT OR IGNORE every row, using the columns the CSV and the table have in common."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(institutions)")}
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    use = [c for c in rows[0] if c in cols] if rows else []
    with tx(con):
        for r in rows:
            u = [c for c in use if r[c] != ""]       # blanks -> column default / NULL
            con.execute(f"INSERT OR IGNORE INTO institutions({','.join(u)}) VALUES({','.join('?' * len(u))})",
                        [r[c] for c in u])
    return len(rows)
