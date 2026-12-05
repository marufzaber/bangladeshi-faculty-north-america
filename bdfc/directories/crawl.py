"""crawl_institution(con, inst_id): discover -> extract -> fetch_profiles, and set institutions.crawl_status.

Status rules (criterion 1, 19): `blocked` when the homepage or every directory found is robots-disallowed;
`no_directory_found` when discovery finds nothing; `failed` (with reason) on errors or when every
directory failed; otherwise `done`. Re-running is cheap: fetched pages come from the crawler cache.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
import traceback

from ..util import now_iso
from . import net
from .discover import discover, load_inst
from .listings import extract
from .profiles import fetch_profiles

log = logging.getLogger(__name__)
DEFAULT_PARALLEL = 20     # institutions at once per shard process
DEFAULT_MAX_RATE = 15.0   # network pages/s per shard process: 6 shards = 90/s, under the ~120/s CPU ceiling (Agent 5)


def _set(con, inst_id, status, reason=None):
    con.execute("UPDATE institutions SET crawl_status=?, status_reason=?, updated_at=? WHERE inst_id=?",
                (status, reason, now_iso(), inst_id))


DB_LOCK_RETRY_WAITS = (30, 120, 300)   # seconds before the 1st, 2nd, 3rd rerun of an institution after a lock error
WALL_CAP_PREFIX = "wall_cap"
PROFILES_PHASE = "phase=profiles"


def _inst_lock_path(inst_id: str):
    from .. import paths

    d = paths.CACHE_DIR / "locks" / "inst"
    d.mkdir(parents=True, exist_ok=True)
    return d / (re.sub(r"[^\w.-]", "_", inst_id) + ".lock")


def owner_pid(inst_id: str) -> int | None:
    """PID of the live process crawling this institution (shard runner or one-off), else None."""
    import fcntl

    p = _inst_lock_path(inst_id)
    if not p.exists():
        return None
    with open(p, "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            txt = f.read().strip()
            return int(txt) if txt.isdigit() else -1
        fcntl.flock(f, fcntl.LOCK_UN)
    return None


def crawl_institution(con, inst_id: str, *, profiles: bool = True) -> dict:
    """Crawl one institution while holding its ownership lock (cache/locks/inst/<id>.lock, with the pid), so a
    shard runner never works on an institution that a live one-off run or another runner already owns.
    Returns {'skipped': 'owned', 'pid': N} when it is owned."""
    import fcntl
    import os

    f = open(_inst_lock_path(inst_id), "a+")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            txt = f.read().strip()
            return {"skipped": "owned", "pid": int(txt) if txt.isdigit() else None}
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        res = _crawl_institution(con, inst_id, profiles=profiles)
        # census.db write-lock timeouts are transient (a big export or scholarly batch held the lock): rerun
        # the institution (everything fetched is cached) with growing pauses; _fail leaves it `pending` at worst
        for wait in DB_LOCK_RETRY_WAITS:
            if not res.get("db_locked"):
                break
            log.warning("%s: database locked; retrying in %ds", inst_id, wait)
            time.sleep(wait)
            res = _crawl_institution(con, inst_id, profiles=profiles)
        return res
    finally:
        f.close()   # closing releases the flock


def _crawl_institution(con, inst_id: str, *, profiles: bool = True) -> dict:
    """Under the shard runner a thread deadline (net.set_deadline) caps the whole institution: profiles not
    fetched by then stay profile_fetched=0, the status stays `in_progress` with reason 'wall_cap ...', and
    the next run resumes with the profile fetch only (discovery and extraction are already done)."""
    prev = con.execute("SELECT crawl_status, status_reason FROM institutions WHERE inst_id=?", (inst_id,)).fetchone()
    if (profiles and prev and prev["crawl_status"] == "in_progress"
            and (prev["status_reason"] or "").startswith((WALL_CAP_PREFIX, PROFILES_PHASE))):
        return _resume_profiles(con, inst_id)
    _set(con, inst_id, "in_progress")
    try:
        inst = load_inst(con, inst_id)
        dead: set[str] = set()
        walls: dict[str, str] = {}
        hp_status: list = [None]
        n_dirs = discover(con, inst_id, dead_hosts=dead, walls=walls, homepage_status=hp_status)
        total_dirs = con.execute("SELECT count(*) FROM directories WHERE inst_id=?", (inst_id,)).fetchone()[0]
        if total_dirs == 0:
            hp = net.get(inst.homepage, "directory", inst_id)
            if hp.status == "robots_disallowed":
                _set(con, inst_id, "blocked", "homepage robots_disallowed")
            elif not hp.ok:   # nothing reachable anywhere: the other hosts were tried too (seeds, subdomains, ...)
                _set(con, inst_id, "failed",
                     (f"homepage {hp.status} {hp.http_status or ''}".strip() + " no directory on other hosts "
                      + _walls_note(walls)).strip())
            elif walls:  # nothing found because sites refused us: that's a failure to report, not an absence
                _set(con, inst_id, "failed", f"refused on {len(walls)} hosts: " + _walls_note(walls)[:250])
            else:
                _set(con, inst_id, "no_directory_found")
            return {"directories": 0}
        n_list = extract(con, inst_id)
        st = dict(con.execute("SELECT status, count(*) FROM directories WHERE inst_id=? GROUP BY status",
                              (inst_id,)).fetchall())
        n_render = st.get("needs_render", 0)
        if st.get("done", 0) == 0 and n_render:
            _set(con, inst_id, "done", f"needs_render={n_render} listings=0 dirs={total_dirs} " + _walls_note(walls))
            return {"directories": total_dirs, "listings": n_list, "needs_render": n_render}
        if st.get("done", 0) == 0:
            if st.get("robots_disallowed", 0) and st.get("robots_disallowed") == total_dirs:
                _set(con, inst_id, "blocked", "all directories robots_disallowed")
            else:
                _set(con, inst_id, "failed", f"no directory yielded listings: {st} " + _walls_note(walls))
            return {"directories": total_dirs, "listings": n_list}
        reason = coverage_note(con, inst_id, total_dirs, dead - set(walls), walls)
        if hp_status[0] not in (None, "ok"):
            reason += f" homepage={hp_status[0]}"
        if n_render:
            reason += f" needs_render={n_render}"
        if profiles:   # discovery + extraction done: a restart resumes with the profile fetch only
            _set(con, inst_id, "in_progress", f"{PROFILES_PHASE} {reason}")
        pstats = fetch_profiles(con, inst_id) if profiles else {}
        if profiles:
            pstats.update(_retry_tripped(con, inst_id))
        reason = coverage_note(con, inst_id, total_dirs, dead - set(walls), walls)
        if hp_status[0] not in (None, "ok"):
            reason += f" homepage={hp_status[0]}"
        if n_render:
            reason += f" needs_render={n_render}"
        left = _profiles_left(con, inst_id) if profiles and net.past_deadline() else 0
        if left:
            _set(con, inst_id, "in_progress", f"{WALL_CAP_PREFIX} profiles_left={left} " + reason)
        else:
            _set(con, inst_id, "done" if profiles else "in_progress", reason)
        return {"directories": total_dirs, "new_directories": n_dirs, "listings": n_list, "note": reason,
                **pstats, **({"profiles_left": left} if left else {})}
    except Exception as e:  # noqa: BLE001
        log.exception("crawl %s failed", inst_id)
        _fail(con, inst_id, e)
        return {"error": traceback.format_exc(limit=3), "db_locked": _is_locked(e)}


def _is_locked(e: Exception) -> bool:
    return isinstance(e, sqlite3.OperationalError) and ("locked" in str(e) or "busy" in str(e))


def _fail(con, inst_id: str, e: Exception) -> None:
    """A write-lock timeout (another process held census.db > busy_timeout) is ours, not the site's: put the
    institution back to `pending` (discovery, extraction and fetched pages are cached) so the next run resumes it,
    instead of marking it failed for good."""
    if _is_locked(e):
        for _ in range(5):
            try:
                _set(con, inst_id, "pending", "db_locked: retry")
                return
            except sqlite3.OperationalError:
                time.sleep(10)
    _set(con, inst_id, "failed", f"{type(e).__name__}: {e}"[:300])


def render_pass(con, inst_ids: list[str] | None = None) -> dict:
    """Render, one page at a time (one Chrome), the directories the no-render full run marked
    'needs_render', extract them, fetch the new listings' profiles, and refresh the coverage note."""
    from .adapters import get as adapter
    from .listings import extract_directory

    q = "SELECT DISTINCT inst_id FROM directories WHERE status='needs_render'"
    ids = [r[0] for r in con.execute(q)]
    if inst_ids is not None:
        ids = [i for i in ids if i in set(inst_ids)]
    out: dict = {}
    for iid in ids:
        inst = load_inst(con, iid)
        n_new = 0
        dirs = con.execute("SELECT * FROM directories WHERE inst_id=? AND status='needs_render'", (iid,)).fetchall()
        for d in dirs:
            n, status = extract_directory(con, inst, d, adapter(iid), force_render=True)
            con.execute("UPDATE directories SET status=? WHERE dir_url=?",
                        ("empty" if status == "needs_render" else status, d["dir_url"]))
            n_new += n
        pstats = fetch_profiles(con, iid) if n_new else {}
        total = con.execute("SELECT count(*) FROM directories WHERE inst_id=?", (iid,)).fetchone()[0]
        old = con.execute("SELECT status_reason FROM institutions WHERE inst_id=?", (iid,)).fetchone()[0] or ""
        keep = " ".join(w for w in old.split() if w.startswith(("unreachable=", "http_", "bot_", "homepage=")))
        _set(con, iid, "done", (coverage_note(con, iid, total) + " " + keep).strip())
        out[iid] = {"rendered_dirs": len(dirs), "new_listings": n_new, **pstats}
        print(iid, out[iid], flush=True)
    return out


def replay_pass(con, inst_ids: list[str] | None = None, statuses=("needs_render", "empty")) -> dict:
    """Re-extract directories parked as needs_render/empty from their CACHED plain HTML with the current parser
    (no Chrome, no new directory fetches): many were parked only because an older parser found no people in
    markup that is perfectly static (widget cards). Directories that still yield nothing keep their status.
    New listings get their profiles fetched and the coverage note refreshed."""
    from .adapters import get as adapter
    from .listings import extract_directory

    net.set_no_render(True)
    marks = ",".join("?" * len(statuses))
    ids = [r[0] for r in con.execute(f"SELECT DISTINCT inst_id FROM directories WHERE status IN ({marks})", statuses)]
    if inst_ids is not None:
        ids = [i for i in ids if i in set(inst_ids)]
    out: dict = {}
    for iid in ids:
        inst = load_inst(con, iid)
        n_new = n_fixed = 0
        dirs = con.execute(f"SELECT * FROM directories WHERE inst_id=? AND status IN ({marks})", (iid, *statuses)).fetchall()
        for d in dirs:
            n, status = extract_directory(con, inst, d, adapter(iid))
            if status in ("done", "student_directory"):
                n_fixed += 1
                con.execute("UPDATE directories SET status=? WHERE dir_url=?", (status, d["dir_url"]))
            n_new += n
        if not n_new:
            continue
        pstats = fetch_profiles(con, iid)
        total = con.execute("SELECT count(*) FROM directories WHERE inst_id=?", (iid,)).fetchone()[0]
        old = con.execute("SELECT status_reason FROM institutions WHERE inst_id=?", (iid,)).fetchone()[0] or ""
        keep = " ".join(w for w in old.split() if w.startswith(("unreachable=", "http_", "bot_", "homepage=")))
        n_render = con.execute("SELECT count(*) FROM directories WHERE inst_id=? AND status='needs_render'", (iid,)).fetchone()[0]
        if n_render:
            keep += f" needs_render={n_render}"
        _set(con, iid, "done", (coverage_note(con, iid, total) + " " + keep).strip())
        out[iid] = {"dirs_fixed": n_fixed, "new_listings": n_new, **pstats}
        print(iid, out[iid], flush=True)
    return out


def _retry_tripped(con, inst_id: str) -> dict:
    """Agent 5's host circuit breaker skips URLs on a host after 10 straight failures. At the end of the
    institution, release its tripped hosts and retry the skipped directories and profiles once (a released
    host re-trips on its first further failure)."""
    try:
        from bdfc.crawler import release_tripped
    except ImportError:
        return {}
    if net._backend is not None:   # tests / dev backend: no breaker
        return {}
    hosts = release_tripped(inst_id, con)
    if not hosts:
        return {}
    n = extract(con, inst_id)   # directories left 'pending' by a trip
    st = fetch_profiles(con, inst_id)
    return {"tripped_hosts_released": len(hosts), "retry_new_listings": n,
            "retry_profiles": st.get("profiles_fetched", 0)}


def _profiles_left(con, inst_id: str) -> int:
    return con.execute("SELECT count(*) FROM listings WHERE inst_id=? AND title_class!='excluded' "
                       "AND profile_fetched=0 AND profile_url IS NOT NULL", (inst_id,)).fetchone()[0]


def _resume_profiles(con, inst_id: str) -> dict:
    """Continue an institution stopped by its wall cap: fetch the remaining profiles only."""
    try:
        old = con.execute("SELECT status_reason FROM institutions WHERE inst_id=?", (inst_id,)).fetchone()[0] or ""
        note = " ".join(w for w in old.split()
                        if not w.startswith((WALL_CAP_PREFIX, "profiles_left=", PROFILES_PHASE)))
        pstats = fetch_profiles(con, inst_id)
        pstats.update(_retry_tripped(con, inst_id))
        left = _profiles_left(con, inst_id) if net.past_deadline() else 0
        if left:
            _set(con, inst_id, "in_progress", f"{WALL_CAP_PREFIX} profiles_left={left} {note}".strip())
        else:
            _set(con, inst_id, "done", note)
        return {"resumed": True, **pstats, **({"profiles_left": left} if left else {})}
    except Exception as e:  # noqa: BLE001
        log.exception("crawl %s failed", inst_id)
        _fail(con, inst_id, e)
        return {"error": traceback.format_exc(limit=3), "db_locked": _is_locked(e)}


def _walls_note(walls: dict[str, str]) -> str:
    by: dict[str, list] = {}
    for h, r in sorted(walls.items()):
        by.setdefault(r, []).append(h)
    return " ".join(f"{r}={','.join(hs)}" for r, hs in sorted(by.items()))


def coverage_note(con, inst_id: str, n_dirs: int, dead: set[str] = frozenset(), walls: dict | None = None) -> str:
    """'coverage=0.42 dirs=98 [unreachable=a,b]': in-scope listings (deduped by name) / IPEDS est_faculty.
    Logged as a warning below 0.5 so phase 3 can triage which sites need adapters."""
    n = con.execute("SELECT count(DISTINCT lower(name)) FROM listings WHERE inst_id=? AND title_class!='excluded'",
                    (inst_id,)).fetchone()[0]
    est = con.execute("SELECT est_faculty FROM institutions WHERE inst_id=?", (inst_id,)).fetchone()[0]
    parts = []
    if est:
        cov = n / est
        parts.append(f"coverage={cov:.2f}")
        if cov < 0.5:
            log.warning("%s: low coverage %.2f (%d in-scope listings / est_faculty %d)", inst_id, cov, n, est)
    parts.append(f"listings={n} dirs={n_dirs}")
    if dead:
        parts.append("unreachable=" + ",".join(sorted(dead)))
    if walls:
        parts.append(_walls_note(walls))
    return " ".join(parts)


def crawl_shard(con, shard: int, *, profiles: bool = True, parallel: int | None = None,
                retry_failed: bool = False, max_rate: float | None = None, detached: bool = False) -> int:
    from .runner import run_shard

    return run_shard(shard, parallel=parallel, retry_failed=retry_failed, profiles=profiles, max_rate=max_rate,
                     detached=detached)


def add_cli(sub) -> None:
    p = sub.add_parser("crawl", help="discover directories, extract listings, fetch every profile")
    p.add_argument("action", nargs="?", choices=["stop"],
                   help="'stop': SIGTERM the runner of --shard N (from its lock file) and wait for it to exit")
    g = p.add_mutually_exclusive_group(required=False)
    g.add_argument("--inst", action="append", help="institution id (repeatable)")
    g.add_argument("--shard", type=int)
    p.add_argument("--no-profiles", action="store_true", help="stop after listings (milestone/debug)")
    p.add_argument("--catalog", action="store_true",
                   help="only discover + extract course-catalog faculty appendices (for already crawled institutions)")
    p.add_argument("--candidate-urls", action="store_true",
                   help="fetch homepages listed on gate-passing OpenAlex/ORCID candidates (all, or --inst/--shard)")
    p.add_argument("--parallel", type=int, default=None, metavar="K",
                   help="--shard: institutions crawled at once in this process (default %d)" % DEFAULT_PARALLEL)
    p.add_argument("--retry-failed", action="store_true", help="--shard: also retry institutions marked failed")
    p.add_argument("--max-rate", type=float, default=None, metavar="PAGES_PER_S",
                   help="--shard: network pages/s for the whole process (default %g)" % DEFAULT_MAX_RATE)
    p.add_argument("--detached", action="store_true",
                   help="--shard: don't die with the parent (launch with setsid; stop with `bdfc crawl stop --shard N`)")
    p.add_argument("--no-gate", action="store_true",
                   help="--candidate-urls: all non-keyword candidates with uncached URLs (verified too), not only gate-passing")
    p.add_argument("--no-render", action="store_true",
                   help="never start Chrome: JS-built directories get status needs_render (full run)")
    p.add_argument("--insufficient-followup", action="store_true",
                   help="verified-'insufficient' scholarly candidates with a tenure/rct listing: fetch homepage + linked CV")
    p.add_argument("--render-pass", action="store_true",
                   help="render + extract the needs_render directories one at a time (all, or --inst/--shard)")
    p.add_argument("--replay", action="store_true",
                   help="re-extract needs_render/empty directories from the cached plain HTML with the current parser "
                        "(no Chrome), then fetch the new listings' profiles (all, or --inst/--shard)")
    p.add_argument("--alt-hosts", action="store_true",
                   help="walled/failed main hosts: probe people./faculty./personal./... hosts on the same domain and the "
                        "candidates' personal-site paths (never touches the walled host)")
    p.add_argument("--await-profile", action="store_true",
                   help="fetch the uncached URLs of candidates the verifier parked as await_profile (standing job; "
                        "failed URLs retried after 24 h)")
    p.add_argument("--rescan", action="store_true",
                   help="only re-run directory-block scan + thin-profile follow-ups on already crawled listings")


def run_cli(args, con) -> None:
    if args.action == "stop":
        from .runner import stop_shard

        if args.shard is None:
            raise SystemExit("bdfc crawl stop: give --shard N")
        print(stop_shard(args.shard), flush=True)
        return
    if args.candidate_urls:
        from .profiles import fetch_candidate_urls

        ids = args.inst or ([r[0] for r in con.execute("SELECT inst_id FROM institutions WHERE shard=?", (args.shard,))]
                            if args.shard is not None else None)
        net.set_max_rate(args.max_rate if args.max_rate is not None else 2.0)   # low priority next to the shards
        print(fetch_candidate_urls(con, ids, gate=not args.no_gate), flush=True)
        return
    if args.no_render:
        net.set_no_render(True)
    if args.insufficient_followup:
        from .profiles import followup_insufficient

        ids = args.inst or ([r[0] for r in con.execute("SELECT inst_id FROM institutions WHERE shard=?", (args.shard,))]
                            if args.shard is not None else None)
        net.set_max_rate(args.max_rate if args.max_rate is not None else 2.0)
        print(followup_insufficient(con, ids), flush=True)
        return
    if args.alt_hosts:
        from .althost import fetch_alt_host_pages

        net.set_max_rate(args.max_rate if args.max_rate is not None else 3.0)
        print(fetch_alt_host_pages(con, args.inst or None), flush=True)
        return
    if args.await_profile:
        from .profiles import fetch_await_profile

        net.set_max_rate(args.max_rate if args.max_rate is not None else 3.0)
        print(fetch_await_profile(con), flush=True)
        return
    if args.replay:
        ids = args.inst or ([r[0] for r in con.execute("SELECT inst_id FROM institutions WHERE shard=?", (args.shard,))]
                            if args.shard is not None else None)
        net.set_max_rate(args.max_rate if args.max_rate is not None else 3.0)
        replay_pass(con, ids)
        return
    if args.render_pass:
        ids = args.inst or ([r[0] for r in con.execute("SELECT inst_id FROM institutions WHERE shard=?", (args.shard,))]
                            if args.shard is not None else None)
        render_pass(con, ids)
        return
    if not args.inst and args.shard is None:
        raise SystemExit("bdfc crawl: give --inst or --shard")
    if args.catalog:
        from .listings import extract

        ids = args.inst or [r[0] for r in con.execute("SELECT inst_id FROM institutions WHERE shard=?", (args.shard,))]
        for iid in ids:
            nd = discover(con, iid, catalog_only=True)
            print(iid, {"catalog_dirs": nd, "new_listings": extract(con, iid)}, flush=True)
        return
    if args.rescan:
        from .profiles import rescan

        net.set_max_rate(args.max_rate if args.max_rate is not None else 3.0)   # runs next to the shards

        ids = args.inst or [r[0] for r in con.execute("SELECT inst_id FROM institutions WHERE shard=?", (args.shard,))]
        for iid in ids:
            print(iid, rescan(con, iid), flush=True)
        return
    if args.shard is not None:
        import os
        import sys

        try:   # fewer glibc malloc arenas: a many-threaded shard otherwise fragments to several hundred MB
            import ctypes

            ctypes.CDLL("libc.so.6").mallopt(-8, 2)   # M_ARENA_MAX
        except Exception:  # noqa: BLE001
            pass

        logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        logging.getLogger("bdfc.directories.runner").setLevel(logging.INFO)
        code = crawl_shard(con, args.shard, profiles=not args.no_profiles, parallel=args.parallel,
                           retry_failed=args.retry_failed, max_rate=args.max_rate, detached=args.detached)
        sys.stdout.flush()
        sys.stderr.flush()
        logging.shutdown()
        os._exit(code)   # don't wait on worker threads still inside a fetch (their institutions stay in_progress)
    else:
        for iid in args.inst:
            print(iid, crawl_institution(con, iid, profiles=not args.no_profiles), flush=True)
