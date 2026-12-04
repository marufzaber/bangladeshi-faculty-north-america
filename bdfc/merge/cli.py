"""`bdfc export`: dedupe candidates into persons and write data/out/{faculty,candidates_unconfirmed}.csv + summary.md."""
from pathlib import Path


def add_parser(sub) -> None:
    p = sub.add_parser("export", help="dedupe into persons; write faculty.csv, candidates_unconfirmed.csv, summary.md")
    p.add_argument("--out", type=Path, default=None, help="output directory (default data/out)")
    p.add_argument("--snapshot-date", default=None, help="YYYY-MM-DD (default today)")
    p.add_argument("--interim", action="store_true",
                   help="interim export into data/out/ (or --out) + data/work/dq.md + 5-line delta vs the previous interim")


def run(args) -> None:
    from .. import db
    from .export import export

    con = db.connect()
    db.init(con)
    if args.interim:
        from .quality import interim
        print(interim(con, args.out))
        return
    stats = export(con, args.out, snapshot_date=args.snapshot_date)
    print(" ".join(f"{k}={v}" for k, v in stats.items()))
    fast_exit()


def fast_exit() -> None:
    """Everything is committed and written: skip interpreter teardown. Freeing the export's ~1 GB of objects
    pages a swapped-out heap back in; on 2026-12-02 the process sat 10+ min in D state after printing its stats
    (host at 8 GB with 6 crawl shards + verify). SQLite data is committed (WAL); the OS releases file locks."""
    import os
    import sys
    if "pytest" in sys.modules:
        return
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
