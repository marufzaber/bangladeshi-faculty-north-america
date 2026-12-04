"""Phase-3 shard runner: `bdfc crawl --shard N [--parallel K]`.

K institutions are crawled at once in one process, one worker thread each (every thread has its own DB
connection and event loops; the crawler's per-host flock locks keep one request per site at a time across
threads and processes). Order (Owner): `in_progress` first (resume), then largest est_faculty (tier median
when NULL), then most pending scholarly candidates waiting on the institution as a tie-breaker. `failed` institutions are skipped unless retry_failed,
except network-level homepage failures ('homepage failed'), which are retried at the tail of each run.

Each institution gets a wall cap (WALL_CAP, 2x the tier's discovery cap): when it passes, the rest of its
profiles stay unfetched and the next run resumes them (crawl.crawl_institution). Network pages/s for the
whole process are capped by net.set_max_rate.

Lifecycle (INTERFACES "Long-running runners"): launch with `exec`; the runner dies with its parent
(PR_SET_PDEATHSIG), turns SIGTERM into a clean exit, and holds `cache/locks/crawl_shard_<N>.lock` (with
its pid) so two runners for one shard never overlap. `bdfc crawl stop --shard N` SIGTERMs that pid.
Institutions in flight at exit stay `in_progress` and are resumed by the next run.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import logging
import os
import queue
import signal
import statistics
import threading
import time

from .. import db, paths
from . import net
from .crawl import DEFAULT_MAX_RATE, DEFAULT_PARALLEL, crawl_institution
from .discover import MAX_SECONDS

log = logging.getLogger("bdfc.directories.runner")
WALL_CAP = {tier: 2 * s for tier, s in MAX_SECONDS.items()}
_DEFAULT_CAP = 2 * 1200


def lock_path(shard: int):
    return paths.CACHE_DIR / "locks" / f"crawl_shard_{shard}.lock"


def runner_pid(shard: int) -> int | None:
    """PID of the live runner of this shard (from its lock file); None if no runner holds the lock."""
    p = lock_path(shard)
    if not p.exists():
        return None
    with open(p, "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            txt = f.read().strip()
            return int(txt) if txt.isdigit() else None
        fcntl.flock(f, fcntl.LOCK_UN)
        return None


def stop_shard(shard: int, timeout_s: float = 120) -> str:
    """SIGTERM the shard's runner (only if its cmdline is a crawl runner) and wait for it to release the lock."""
    pid = runner_pid(shard)
    if pid is None:
        return "no runner"
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return f"pid {pid} not found"
    if "crawl" not in cmd or "--shard" not in cmd:
        return f"pid {pid} is not a crawl runner ({cmd[:80]!r}); not signalled"
    os.kill(pid, signal.SIGTERM)
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if runner_pid(shard) is None:
            return f"stopped pid {pid}"
        time.sleep(0.5)
    return f"pid {pid} still holds the lock after {timeout_s}s"


def die_with_parent() -> None:
    """Linux: get SIGTERM when the parent process dies (e.g. 'uv run' killed by a tool's time limit)."""
    import ctypes

    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, int(signal.SIGTERM))   # PR_SET_PDEATHSIG = 1
    except (OSError, AttributeError):
        pass
    if os.getppid() == 1:
        os.kill(os.getpid(), signal.SIGTERM)


HOMEPAGE_RETRY_COOLDOWN = 6 * 3600


def shard_queue(con, shard: int, *, retry_failed: bool = False) -> list[tuple[str, str | None]]:
    """[(inst_id, tier)] to crawl: in_progress first, then by est_faculty desc (tier median when NULL)."""
    statuses = ("pending", "in_progress") + (("failed",) if retry_failed else ())
    # a homepage that failed at the network level (timeout, robots.txt unreachable) is retried at the tail
    # of a run, at most once per HOMEPAGE_RETRY_COOLDOWN (a shard with only these left would otherwise be
    # relaunched by the watchdog every 5 min and re-fail them): often transient under load. HTTP refusals
    # (403/401/429) are never retried.
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=HOMEPAGE_RETRY_COOLDOWN)).isoformat(timespec="seconds")
    rows = con.execute(
        f"SELECT inst_id, tier, est_faculty, crawl_status, status_reason FROM institutions WHERE shard=? "
        f"AND (crawl_status IN ({','.join('?' * len(statuses))}) "
        f"OR (crawl_status='failed' AND status_reason LIKE 'homepage failed%' AND (updated_at IS NULL OR updated_at < ?)))",
        (shard, *statuses, cutoff)).fetchall()
    med: dict = {}
    for r in con.execute("SELECT tier, est_faculty FROM institutions WHERE est_faculty IS NOT NULL"):
        med.setdefault(r["tier"], []).append(r["est_faculty"])
    med = {t: statistics.median(v) for t, v in med.items()}
    # scholarly candidates (OpenAlex/ORCID/Wikidata/DBLP) still pending at each institution: they wait on its crawl
    waiting = dict(con.execute(
        "SELECT inst_id, count(*) FROM candidates WHERE source != 'keyword' AND status='pending' "
        "AND inst_id IS NOT NULL GROUP BY inst_id").fetchall())

    def key(r):
        size = r["est_faculty"] if r["est_faculty"] is not None else med.get(r["tier"], 0)
        tail = r["crawl_status"] == "failed" and not retry_failed
        return (tail, r["crawl_status"] != "in_progress", -size, -waiting.get(r["inst_id"], 0), r["inst_id"])

    return [(r["inst_id"], r["tier"]) for r in sorted(rows, key=key)]


def run_shard(shard: int, *, parallel: int | None = None, retry_failed: bool = False, profiles: bool = True,
              max_rate: float | None = None, crawl=crawl_institution, install_signals: bool = True,
              detached: bool = False) -> int:
    """Crawl the shard's institutions K at a time. Returns 0 when the queue is drained, 3 if another runner
    holds the shard, 128+signal on SIGTERM."""
    k = max(1, parallel or DEFAULT_PARALLEL)
    lp = lock_path(shard)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lk = open(lp, "a+")    # "a+": never truncate the holder's pid
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lk.close()
        msg = f"another crawl runner holds shard {shard} (pid {runner_pid(shard)}); exiting"
        log.warning(msg)
        print(msg, flush=True)
        return 3
    lk.seek(0)
    lk.truncate()
    lk.write(str(os.getpid()))
    lk.flush()

    stop = threading.Event()
    code = 0
    if install_signals:
        def _term(signum, _frame):
            raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, _term)
        if not detached:   # detached runners (setsid) outlive the launching job; stop them with `crawl stop`
            die_with_parent()
    net.set_max_rate(max_rate if max_rate is not None else DEFAULT_MAX_RATE)
    con = db.connect()
    todo = shard_queue(con, shard, retry_failed=retry_failed)
    con.close()
    q: queue.Queue = queue.Queue()
    for it in todo:
        q.put(it)
    log.info("shard %d runner pid %d: %d institutions, parallel=%d, max_rate=%s",
             shard, os.getpid(), len(todo), k, max_rate if max_rate is not None else DEFAULT_MAX_RATE)
    print(json.dumps({"shard": shard, "pid": os.getpid(), "queued": len(todo), "parallel": k}), flush=True)
    done = {"n": 0}
    out_lock = threading.Lock()

    def worker():
        wcon = db.connect()
        try:
            while not stop.is_set():
                try:
                    iid, tier = q.get_nowait()
                except queue.Empty:
                    return
                t0 = time.monotonic()
                net.set_deadline(t0 + WALL_CAP.get(tier, _DEFAULT_CAP))
                try:
                    res = crawl(wcon, iid, profiles=profiles)
                except Exception as e:  # noqa: BLE001  crawl_institution records its own failures
                    log.exception("crawl %s raised", iid)
                    res = {"error": f"{type(e).__name__}: {e}"}
                finally:
                    net.set_deadline(None)
                if res.get("skipped") == "owned":   # a live one-off run (or another runner) has it
                    with out_lock:
                        print(json.dumps({"inst": iid, "skipped": "owned", "pid": res.get("pid")}), flush=True)
                    continue
                st = wcon.execute("SELECT crawl_status FROM institutions WHERE inst_id=?", (iid,)).fetchone()
                with out_lock:
                    done["n"] += 1
                    print(json.dumps({"inst": iid, "status": st[0] if st else None,
                                      "secs": round(time.monotonic() - t0), "n": done["n"], "of": len(todo),
                                      **{k2: v for k2, v in res.items() if k2 != "error"},
                                      **({"error": str(res["error"])[-300:]} if "error" in res else {})},
                                     default=str), flush=True)
        finally:
            wcon.close()

    threads = [threading.Thread(target=worker, name=f"crawl-{shard}-{i}", daemon=True)
               for i in range(min(k, len(todo)))]
    try:
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(timeout=1.0)   # short joins: the main thread stays responsive to SIGTERM
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
        stop.set()
    except BaseException:
        code = 1
        stop.set()
        raise
    finally:
        net.set_max_rate(None)
        log.info("shard %d runner pid %d exiting (code %s): %d/%d institutions finished",
                 shard, os.getpid(), code, done["n"], len(todo))
        print(json.dumps({"shard": shard, "pid": os.getpid(), "exit": code, "finished": done["n"],
                          "queued": len(todo)}), flush=True)
        fcntl.flock(lk, fcntl.LOCK_UN)
        lk.close()
    return code
