"""`bdfc crawler stats` — crawl progress from the pages table, robots cache and request audit log."""
from __future__ import annotations

import json
import time
from collections import Counter
from datetime import datetime, timezone

from .. import db
from .fetch import cache_root, is_blocked


def add_parser(sub) -> None:
    p = sub.add_parser("crawler", help="crawler core tools")
    csub = p.add_subparsers(dest="crawler_cmd", required=True)
    f = csub.add_parser("failed-sites", help="write failed_sites.csv (hosts that tripped the breaker / keep failing)")
    f.add_argument("--out", default=None, help="default: data/out/failed_sites.csv in the repo")
    csub.add_parser("compact-db", help="one-off: rewrite census.db with 1 KB pages (stop all other DB users first)")
    s = csub.add_parser("stats", help="pages by status/type, robots-blocked sites, requests/hour")
    s.add_argument("--hours", type=int, default=24, help="request-log window (default 24)")
    s.add_argument("--inst", help="limit page counts to one institution")
    s.add_argument("--top", type=int, default=15, help="rows in the top-N lists")
    s.add_argument("--robots", action="store_true", help="also summarize the robots.txt cache (reads ~1 file per host)")


def _openers(path: str) -> list[str]:
    import os
    me, out = os.getpid(), []
    for p in os.listdir("/proc"):
        if p.isdigit() and int(p) != me:
            try:
                if any(os.readlink(f"/proc/{p}/fd/{f}").startswith(path) for f in os.listdir(f"/proc/{p}/fd")):
                    out.append(f"{p} " + open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode()[:100])
            except OSError:
                pass
    return out


def compact_db(db_path: str, page_size: int = 1024) -> str:
    """Rewrite census.db with small pages (a commit dirties ~4x fewer bytes in the WAL). ~2 min for 200 MB.
    Needs every other process off the DB."""
    import sqlite3
    others = _openers(db_path)
    if others:
        raise SystemExit("census.db is open in other processes, stop them first:\n  " + "\n  ".join(others))
    c = sqlite3.connect(db_path, timeout=5, isolation_level=None)
    before = c.execute("PRAGMA page_size").fetchone()[0]
    if before == page_size:
        return f"page_size already {page_size}"
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.execute("PRAGMA journal_mode=DELETE")
    c.execute(f"PRAGMA page_size={page_size}")
    c.execute("VACUUM")
    c.execute("PRAGMA journal_mode=WAL")
    ok = c.execute("PRAGMA quick_check").fetchone()[0]
    return f"page_size {before} -> {c.execute('PRAGMA page_size').fetchone()[0]}, quick_check {ok}"


def run(args) -> None:
    if args.crawler_cmd == "failed-sites":
        from .. import paths
        from . import hosts
        st = hosts.export(db.connect(), args.out or paths.OUT_DIR / "failed_sites.csv")
        print(hosts.summary_line(st))
    elif args.crawler_cmd == "compact-db":
        from .. import paths
        print(compact_db(str(paths.DB_PATH)))
    elif args.crawler_cmd == "stats":
        print(stats(db.connect(), hours=args.hours, inst=args.inst, top=args.top, robots=args.robots))


def _table(rows, headers) -> str:
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    line = lambda r: "  ".join(c.rjust(w[i]) if i else c.ljust(w[i]) for i, c in enumerate(r))  # noqa: E731
    return "\n".join([line(headers), line(["-" * x for x in w])] + [line(r) for r in rows])


def stats(con, *, hours: int = 24, inst: str | None = None, top: int = 15, robots: bool = False) -> str:
    """Counts come from the DB and the request log only; the page cache is never walked."""
    out = []
    where, params = ("WHERE inst_id = ?", (inst,)) if inst else ("", ())

    # pages by status x page_type
    types = ["directory", "profile", "cv", "homepage"]
    grid: dict[str, Counter] = {}
    for st, pt, n in con.execute(f"SELECT status, page_type, count(*) FROM pages {where} GROUP BY 1, 2", params):
        grid.setdefault(st, Counter())[pt] = n
    rows = [[st] + [grid[st][t] for t in types] + [sum(grid[st].values())] for st in sorted(grid)]
    rows.append(["TOTAL"] + [sum(grid[s][t] for s in grid) for t in types] + [sum(sum(c.values()) for c in grid.values())])
    out += [f"# Pages{' for ' + inst if inst else ''}", _table(rows, ["status"] + types + ["all"]), ""]

    # robots_disallowed by domain
    w2 = f"{where} {'AND' if where else 'WHERE'} status = 'robots_disallowed'"
    rd = con.execute(f"SELECT domain, count(*) FROM pages {w2} GROUP BY 1 ORDER BY 2 DESC", params).fetchall()
    out += [f"# robots_disallowed: {sum(r[1] for r in rd)} pages on {len(rd)} domains"]
    if rd:
        out += [_table([list(r) for r in rd[:top]], ["domain", "pages"])]
    out.append("")

    # top failure reasons
    w3 = f"{where} {'AND' if where else 'WHERE'} status IN ('failed','http_error','not_text')"
    errs = Counter()
    for status, hs, err in con.execute(f"SELECT status, http_status, error FROM pages {w3}", params):
        reason = (err or "").split(":")[0][:60] if status != "http_error" else f"HTTP {hs}"
        errs[f"{status}: {reason}"] += 1
    if errs:
        out += ["# Top non-ok reasons", _table([[k, v] for k, v in errs.most_common(top)], ["reason", "pages"]), ""]

    # robots cache modes
    modes = Counter()
    unavailable = []
    for p in ((cache_root() / "robots").glob("*.json") if robots else ()):
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        modes[rec.get("mode")] += 1
        if rec.get("mode") == "unavailable":
            unavailable.append(rec.get("origin"))
    if modes:
        out += ["# robots.txt cache: " + ", ".join(f"{k}={v}" for k, v in sorted(modes.items())),
                *(f"  unavailable: {o}" for o in sorted(unavailable)[:top]), ""]

    # requests per hour from the audit log
    since = time.time() - hours * 3600
    per_hour: dict[str, Counter] = {}
    blocked_hits = 0
    total = 0
    logdir = cache_root() / "logs"
    days = sorted(logdir.glob("requests-*.jsonl"))
    for f in days:
        day = f.stem.split("-")[1]
        if datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp() < since - 86400:
            continue
        with open(f) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    ts = datetime.fromisoformat(r["ts"]).timestamp()
                except (ValueError, KeyError):
                    continue
                if ts < since:
                    continue
                total += 1
                if is_blocked(r.get("url", "")):
                    blocked_hits += 1
                hr = r["ts"][:13] + ":00"
                per_hour.setdefault(hr, Counter())[r.get("purpose", "?")] += 1
    purposes = ["robots", "directory", "profile", "cv", "homepage", "render"]
    rows = [[h] + [per_hour[h][p] for p in purposes] + [sum(per_hour[h].values())] for h in sorted(per_hour)]
    out += [f"# Requests in the last {hours} h: {total} "
            f"(to blocked social domains: {blocked_hits})"]
    if rows:
        out.append(_table(rows, ["hour (UTC)"] + purposes + ["all"]))
    return "\n".join(out).rstrip() + "\n"
