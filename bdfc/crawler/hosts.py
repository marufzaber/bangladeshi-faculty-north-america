"""Per-host circuit breaker + failed-site tracking.

After TRIP_AFTER consecutive failures on one host (timeouts, connection errors, 5xx, unavailable robots.txt,
401/403/429 and bot challenges), further requests to that host are refused without touching the network
(PageResult status 'failed', error 'host_tripped: ...', no `pages` row) until `release(inst_id)` is called
(the end of the institution's run), which re-arms the host so ONE more failure trips it again. A success
(2xx, or a 404/410 on a guessed URL) resets the count. Trips are recorded in the census DB table
`host_trips`; `failed_sites.csv` is derived from `pages` rows plus those trips (see export()).

Walls (401/403/429, bot challenges) are counted apart from errors and are never bypassed.
"""
from __future__ import annotations

import csv
import json
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

from ..util import now_iso
from .locks import site_key

TRIP_AFTER = 10
TRIP_TTL = 6 * 3600          # a trip expires by itself after this long (shards live for days)
WALL_CODES = (401, 403, 429)

_lock = threading.Lock()
_state: dict[str, dict] = {}   # host -> {n, kind, inst, tripped_at (epoch|None), url}

DDL = """CREATE TABLE IF NOT EXISTS host_trips (
  host TEXT NOT NULL, inst_id TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, tripped_at TEXT NOT NULL,
  released_at TEXT, retry_failed INTEGER, sample_url TEXT, referrer TEXT, PRIMARY KEY (host, inst_id, tripped_at))"""


def classify(res) -> tuple[str, str] | None:
    """('ok'|'fail', kind) for results that say something about the host; None for neutral ones."""
    st, code, err = res.status, res.http_status, (res.error or "")
    if st == "ok":
        return "ok", ""
    if st == "http_error":
        if err.startswith("bot_challenge") or code in WALL_CODES:
            return "fail", "wall"
        if code in (404, 410):
            return "ok", ""
        if code is not None and 300 <= code < 400:
            return None
        return "fail", "error"
    if st == "failed":
        if err.startswith(("blocked_domain", "host_tripped", "unsupported scheme", "too_many_redirects")):
            return None
        return "fail", "error"
    return None             # robots_disallowed, not_text: policy/content, not host health


def host_of(url: str) -> str:
    from urllib.parse import urlsplit
    return site_key(urlsplit(url).hostname or "")


def tripped_result(url: str, page_type: str, inst_id: str | None, kind: str):
    from .fetch import PageResult
    return PageResult(url=url, requested_url=url, status="failed", page_type=page_type, inst_id=inst_id,
                      error=f"host_tripped: {kind}")


def check(url: str) -> str | None:
    """Kind ('error'|'wall') if the host is currently tripped, else None."""
    h = host_of(url)
    with _lock:
        s = _state.get(h)
        if s and s["tripped_at"]:
            if time.time() - s["tripped_at"] > TRIP_TTL:
                s["tripped_at"], s["n"] = None, 0
                return None
            return s["kind"]
    return None


def observe(res, inst_id: str | None, con: sqlite3.Connection | None) -> bool:
    """Feed one network result in. Returns True if this result tripped the host."""
    c = classify(res)
    if c is None:
        return False
    h = host_of(res.url or res.requested_url)
    with _lock:
        s = _state.setdefault(h, {"n": 0, "kind": "error", "inst": inst_id or "", "tripped_at": None, "url": ""})
        if c[0] == "ok":
            if not s["tripped_at"]:
                s["n"] = 0
            return False
        s["n"] += 1
        s["kind"], s["inst"], s["url"] = c[1], inst_id or s["inst"], res.requested_url
        if s["tripped_at"] or s["n"] < TRIP_AFTER:
            return False
        s["tripped_at"] = time.time()
        kind, inst, url = s["kind"], s["inst"], s["url"]
    _persist_trip(con, h, inst, kind, url)
    return True


def _persist_trip(con, host: str, inst: str, kind: str, url: str) -> None:
    if con is None:
        return
    try:
        con.execute(DDL)
        con.execute("INSERT OR IGNORE INTO host_trips (host, inst_id, kind, tripped_at, sample_url) VALUES (?,?,?,?,?)",
                    (host, inst, kind, now_iso(), url))
    except sqlite3.Error:
        pass


def release(inst_id: str | None = None, con: sqlite3.Connection | None = None) -> list[str]:
    """End of an institution's run: re-arm its tripped hosts (all if inst_id is None) so they get one more
    try; a single further failure trips them again. Returns the released hosts."""
    out = []
    with _lock:
        for h, s in _state.items():
            if s["tripped_at"] and (inst_id is None or s["inst"] == inst_id):
                s["tripped_at"], s["n"] = None, TRIP_AFTER - 1
                out.append(h)
    if con is not None and out:
        try:
            con.execute(DDL)
            for h in out:
                con.execute("UPDATE host_trips SET released_at=? WHERE host=? AND released_at IS NULL", (now_iso(), h))
        except sqlite3.Error:
            pass
    return out


def tripped(inst_id: str | None = None) -> list[str]:
    with _lock:
        return sorted(h for h, s in _state.items() if s["tripped_at"] and (inst_id is None or s["inst"] == inst_id))


def note_retry_result(host: str, con: sqlite3.Connection | None) -> None:
    """Called after a released host tripped again: remember that the end-of-run retry failed too."""
    if con is not None:
        try:
            con.execute(DDL)
            con.execute("UPDATE host_trips SET retry_failed=1 WHERE host=? AND released_at IS NOT NULL", (host,))
        except sqlite3.Error:
            pass


# ------------------------------------------------------------------------------------------ export

CSV_COLS = ["host", "inst_id", "institution", "category", "reason", "tripped", "ok_pages", "failures",
            "failure_kinds", "http_codes", "first_seen", "last_seen", "last_url", "sample_urls", "linked_from"]


def _kind_of_row(status: str, code, err: str) -> str | None:
    err = err or ""
    if status == "http_error":
        if err.startswith("bot_challenge"):
            return "bot_challenge"
        if code in (404, 410):
            return None
        if code in WALL_CODES:
            return f"http_{code}"
        return f"http_{code}" if code else "http_error"
    if status == "failed":
        if err.startswith(("blocked_domain", "host_tripped")):
            return None
        for key in ("robots_unavailable", "ReadTimeout", "ConnectTimeout", "ConnectError", "ProxyError",
                    "RemoteProtocolError", "too_many_redirects", "ReadError", "PoolTimeout"):
            if err.startswith(key):
                return key
        return "other_failure"
    return None


def export(con: sqlite3.Connection, out: Path, *, min_failures: int = TRIP_AFTER, max_scan_pages: int = 40,
           scan_seconds: float = 120.0) -> dict:
    """Write failed_sites.csv. A host is listed when it tripped, has >= min_failures failure rows, or has >= 3
    and never succeeded. Returns {'hosts', 'wall_hosts', 'error_hosts', 'tripped', 'failures'}."""
    ok, ok_last = Counter(), {}
    for dom, inst, n, last in con.execute(
            "SELECT domain, coalesce(inst_id,''), count(*), max(fetched_at) FROM pages WHERE status='ok' GROUP BY 1,2"):
        ok[(dom, inst)], ok_last[(dom, inst)] = n, last
    agg: dict[tuple, dict] = {}
    for url, dom, inst, st, code, err, at in con.execute(
            "SELECT url, domain, coalesce(inst_id,''), status, http_status, error, fetched_at FROM pages "
            "WHERE status IN ('failed','http_error')"):
        k = _kind_of_row(st, code, err)
        if k is None:
            continue
        a = agg.setdefault((dom, inst), {"kinds": Counter(), "codes": Counter(), "first": at, "last": at, "urls": [],
                                         "last_url": url})
        if at >= a["last"]:
            a["last_url"] = url
        a["kinds"][k] += 1
        if code:
            a["codes"][code] += 1
        a["first"], a["last"] = min(a["first"], at), max(a["last"], at)
        if len(a["urls"]) < 3:
            a["urls"].append(url)
    trips: dict[tuple, str] = {}
    try:
        for host, inst, kind in con.execute("SELECT host, inst_id, kind FROM host_trips"):
            trips[(host, inst)] = kind
    except sqlite3.OperationalError:
        pass
    for key in trips:
        agg.setdefault(key, {"kinds": Counter(), "codes": Counter(), "first": "", "last": "", "urls": [], "last_url": ""})
    names = dict(con.execute("SELECT inst_id, name FROM institutions"))
    rows = []
    for (dom, inst), a in agg.items():
        n = sum(a["kinds"].values())
        okn = ok.get((dom, inst), 0)
        if not ((dom, inst) in trips or n >= min_failures or (n >= 3 and okn == 0)):
            continue
        if (dom, inst) not in trips and ok_last.get((dom, inst), "") > a["last"]:
            continue   # current state only: the host answered after its last failure
        wall = sum(v for k, v in a["kinds"].items() if k.startswith(("http_401", "http_403", "http_429", "bot_challenge")))
        category = "wall" if wall * 2 >= n and n else "error"
        if trips.get((dom, inst)) == "wall" and not n:
            category = "wall"
        rows.append({"host": dom, "inst_id": inst, "institution": names.get(inst, ""), "category": category,
                     "reason": (a["kinds"].most_common(1) or [("tripped", 0)])[0][0],
                     "tripped": int((dom, inst) in trips), "ok_pages": okn, "failures": n,
                     "failure_kinds": "; ".join(f"{k}={v}" for k, v in a["kinds"].most_common()),
                     "http_codes": "; ".join(f"{k}={v}" for k, v in sorted(a["codes"].items())),
                     "first_seen": a["first"], "last_seen": a["last"], "last_url": a["last_url"], "sample_urls": " | ".join(a["urls"]),
                     "linked_from": ""})
    _fill_referrers(con, rows, max_scan_pages, scan_seconds)
    rows.sort(key=lambda r: (-r["failures"], r["host"]))
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, CSV_COLS)
        w.writeheader()
        w.writerows(rows)
    return {"hosts": len(rows), "wall_hosts": sum(r["category"] == "wall" for r in rows),
            "error_hosts": sum(r["category"] == "error" for r in rows), "tripped": sum(r["tripped"] for r in rows),
            "failures": sum(r["failures"] for r in rows)}


def _fill_referrers(con, rows: list[dict], max_pages: int, budget: float) -> None:
    """Up to 3 pages of the same institution whose stored links point at the host (bounded scan of its
    directory pages, then profiles)."""
    from . import read_links
    deadline = time.time() + budget
    by_inst = defaultdict(list)
    for r in rows:
        by_inst[r["inst_id"]].append(r)
    for inst, rs in by_inst.items():
        if time.time() > deadline:
            break
        want = {r["host"]: r for r in rs}
        found: dict[str, list] = defaultdict(list)
        pages = con.execute(
            "SELECT url FROM pages WHERE inst_id=? AND status='ok' ORDER BY page_type='directory' DESC, fetched_at LIMIT ?",
            (inst, max_pages)).fetchall()
        for (purl,) in pages:
            links = read_links(purl) or []
            for l in links:
                h = host_of(l["href"]) if l["href"].startswith("http") else ""
                if h in want and len(found[h]) < 3 and purl not in found[h]:
                    found[h].append(purl)
            if all(len(found[h]) >= 3 for h in want):
                break
        for h, r in want.items():
            r["linked_from"] = " | ".join(found[h])


def summary_line(stats: dict) -> str:
    return (f"Failed sites: {stats['hosts']} hosts ({stats['tripped']} tripped by the circuit breaker); "
            f"{stats['wall_hosts']} walls (401/403/429/bot challenge, never bypassed), {stats['error_hosts']} errors "
            f"(timeouts, 5xx, unreachable). Details: data/out/failed_sites.csv")
