"""Single entry point to the shared SQLite database. Safe for many concurrent processes."""
import sqlite3
from pathlib import Path

from . import paths


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    p = Path(db_path or paths.DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=60, isolation_level=None)  # autocommit; use `with tx(con):` for multi-statement writes
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=60000")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA cache_size=-16384")           # 16 MB per connection (default 2 MB)
    con.execute("PRAGMA mmap_size=268435456")
    con.execute("PRAGMA wal_autocheckpoint=20000")    # ~20 MB WAL with 1 KB pages: fewer, larger checkpoints
    return con


def init(con: sqlite3.Connection) -> None:
    con.executescript(paths.SCHEMA.read_text())


class tx:
    """`with tx(con): ...` -> BEGIN IMMEDIATE / COMMIT (ROLLBACK on error)."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con

    def __enter__(self):
        self.con.execute("BEGIN IMMEDIATE")
        return self.con

    def __exit__(self, exc_type, *_):
        self.con.execute("ROLLBACK" if exc_type else "COMMIT")
        return False
