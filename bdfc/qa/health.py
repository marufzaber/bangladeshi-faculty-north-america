"""Pipeline health (read-only): runners alive, throttle not stuck, queue moving, nothing stuck, deferrals that
can never clear.

    BDFC_HOME=/home/isomux/bd-faculty-census .venv/bin/python -m bdfc.qa.health [--json]

Exit 0 = healthy, 1 = at least one error-level finding. Each check is a function over plain inputs (the watchdog
status dict, log lines, a read-only DB connection, `now`), so tests run on fixtures.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ERROR, WARN, OK = "error", "warn", "ok"
WATCHDOG_URL = "http://localhost:21001"
SHARDS = range(2, 8)
STUCK_IN_PROGRESS = timedelta(hours=2)
PAUSED_TOO_LONG = timedelta(minutes=30)
NO_PROGRESS = timedelta(hours=1)


@dataclass
class H:
    check: str
    severity: str
    detail: str


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ runners

def drained_shards(work: Path) -> set[int]:
    """Shards whose runner's last JSON line is a clean exit with nothing queued: drained since the watchdog's last
    5-minute check (which then lists them idle). A crash leaves no exit line and stays 'down'."""
    out = set()
    for n in SHARDS:
        log = work / f"crawl_shard_{n}.log"
        if not log.exists():
            continue
        with open(log, "rb") as f:
            f.seek(max(0, log.stat().st_size - 4000))
            tail = f.read().decode("utf-8", "replace").splitlines()
        last = next((ln for ln in reversed(tail) if ln.startswith("{")), None)
        try:
            d = json.loads(last) if last else {}
        except ValueError:
            d = {}
        if d.get("exit") == 0 and d.get("queued") == 0:
            out.add(n)
    return out


def check_watchdog(status: dict | None, now: datetime, drained: set[int] = frozenset()) -> list[H]:
    if status is None:
        return [H("watchdog_down", ERROR, f"no answer from {WATCHDOG_URL}")]
    out = []
    checked = _ts(status.get("checked"))
    if not checked or now - checked > timedelta(minutes=15):
        out.append(H("watchdog_stale", ERROR, f"last check {status.get('checked')}"))
    # paused (export window) and idle (drained: exit 0, queued 0) shards are down on purpose
    expected = set(status.get("paused") or []) | set(status.get("shards_idle") or [])
    missing = sorted(set(SHARDS) - set(status.get("shards_alive") or []) - expected - set(drained))
    if missing:
        out.append(H("shards_down", ERROR, f"shards not alive: {missing}"))
    if status.get("verify") != "running":
        out.append(H("verify_down", ERROR, f"verify={status.get('verify')!r}; last_log={status.get('last_log')!r}"))
    return out or [H("runners", OK, f"shards {sorted(status.get('shards_alive') or [])}"
                                     + (f" (paused {sorted(status['paused'])})" if status.get("paused") else "")
                                     + (f" (idle {sorted(status['shards_idle'])})" if status.get("shards_idle") else "")
                                     + ", verify running")]


# verify_run.log lines: "2026-12-02 11:27:54,565 bdfc.verify.throttle throttle paused (...)". Local time.
_LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (\S+) (.*)$")


def check_verify_log(lines: list[str], now_local: datetime, runner_alive: bool = False) -> list[H]:
    """Stuck paused: the tail is only throttle-pause lines for > PAUSED_TOO_LONG. 'token not set' = the runner can
    never resume by itself (2026-12-02: 2 h silent pause after moving under the watchdog)."""
    parsed = [(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"), m.group(2), m.group(3))
              for l in lines if (m := _LOG_LINE.match(l))]
    if not parsed:
        return [H("verify_log_empty", WARN, "no parsable lines")]
    out = []
    last_t = parsed[-1][0]
    if now_local - last_t > timedelta(minutes=20):
        out.append(H("verify_log_silent", WARN, f"last line {last_t:%H:%M} local ({parsed[-1][2][:80]})"))
    run_start = None
    for t, _, msg in reversed(parsed):
        if "throttle" in msg and ("paused" in msg or "TOKEN not set" in msg):
            run_start = t
        else:
            break
    if run_start and last_t - run_start >= PAUSED_TOO_LONG:
        tok = any("TOKEN not set" in m for _, _, m in parsed[-5:])
        out.append(H("throttle_stuck_paused", ERROR,
                     f"paused since {run_start:%H:%M} local" + (" — ISOMUX_AGENT_TOKEN not set: it can never resume"
                                                                if tok else "")))
    # the log's last line is an exit, unless a relaunched runner (alive per the watchdog's lock-pid check) has not
    # logged yet (Agent 7's stop/reverify/reapply/run sequence, 2026-12-04 08:34Z)
    if not runner_alive and (m := next((m for _, _, m in reversed(parsed) if "exiting (code" in m), None)) \
            and parsed[-1][2] == m:
        out.append(H("verify_exited", ERROR, m[:120]))
    return out


# ------------------------------------------------------------------ DB

def check_throttle_log(con: sqlite3.Connection, now: datetime, verify_running: bool) -> list[H]:
    out = []
    s = con.execute("SELECT max(ts) FROM throttle_log WHERE event='sample'").fetchone()[0]
    if verify_running and (not _ts(s) or now - _ts(s) > timedelta(minutes=15)):
        out.append(H("throttle_no_fresh_sample", WARN, f"last usage sample {s} (the throttle pauses without one)"))
    last = con.execute("SELECT ts, event, window_label, used_percent FROM throttle_log WHERE event!='sample' "
                       "ORDER BY ts DESC LIMIT 1").fetchone()
    if last and last[1] == "pause" and now - _ts(last[0]) > PAUSED_TOO_LONG:
        out.append(H("throttle_paused", WARN if last[2] and "@" in last[2] else ERROR,
                     f"paused since {last[0]} ({last[2]} {last[3]}%)"))
    return out


def check_queue(con: sqlite3.Connection, now: datetime) -> list[H]:
    out = []
    since = (now - NO_PROGRESS).isoformat(timespec="seconds")
    n_recent = con.execute("SELECT count(*) FROM verifications WHERE created_at >= ?", (since,)).fetchone()[0]
    n_ready = con.execute("SELECT count(*) FROM candidates c LEFT JOIN scholarly_gate g USING(cand_id) "
                          "WHERE c.status='pending' AND (c.source='keyword' OR g.ok=1)").fetchone()[0]
    if n_ready and not n_recent:
        out.append(H("queue_not_moving", ERROR, f"{n_ready} ready candidates, no verification in {NO_PROGRESS}"))
    else:
        out.append(H("queue", OK, f"{n_recent} verifications in the last {NO_PROGRESS}; {n_ready} ready"))
    old = (now - STUCK_IN_PROGRESS).isoformat(timespec="seconds")
    stuck = con.execute("SELECT cand_id, source, name, created_at FROM candidates WHERE status='in_progress' "
                        "AND created_at < ?", (old,)).fetchall()
    # created_at is the candidate's age, not the claim's; >1 day old and in_progress = an orphaned claim
    stuck = [r for r in stuck if now - _ts(r[3]) > timedelta(days=1)]
    if stuck:
        out.append(H("in_progress_orphans", WARN, f"{len(stuck)} in_progress since creation >1 day: "
                     + ", ".join(f"{r[0]} {r[2]}" for r in stuck[:5]) + " (reverify-stale should reset them)"))
    kw_old = con.execute("SELECT count(*) FROM candidates WHERE status='pending' AND source='keyword' AND created_at < ?",
                         ((now - timedelta(hours=6)).isoformat(timespec="seconds"),)).fetchone()[0]
    if kw_old:
        out.append(H("keyword_pending_6h", WARN, f"{kw_old} keyword candidates pending > 6 h (keyword cands are never gated)"))
    return out


def check_gate(con: sqlite3.Connection) -> list[H]:
    """Deferrals that can never clear."""
    from ..keywords import scan
    out = []
    rows = con.execute("SELECT c.source, g.reason, i.crawl_status FROM candidates c JOIN scholarly_gate g USING(cand_id) "
                       "LEFT JOIN institutions i USING(inst_id) WHERE c.status='pending' AND g.reason LIKE 'deferred:%'"
                       ).fetchall()
    stale = Counter()
    for src, reason, st in rows:
        m = re.match(r"deferred: institution crawl (\w+)", reason)
        if m and st and st != m.group(1) and st not in ("pending", "in_progress"):
            stale[(src, m.group(1), st)] += 1
    if stale:
        out.append(H("gate_stale_deferral", WARN, "deferred on a crawl state that has changed (re-gate on the next "
                     "pass): " + ", ".join(f"{k[0]} {k[1]}->{k[2]}: {v}" for k, v in stale.most_common(5))))
    # name-discovery deferrals whose own stored record already shows Bangladesh: the page-hit rule ignores it
    n = 0
    for (note,) in con.execute("SELECT c.source_note FROM candidates c JOIN scholarly_gate g USING(cand_id) WHERE "
                               "c.status='pending' AND c.source='openalex_name' AND g.reason LIKE 'deferred: name discovery%'"):
        try:
            d = json.loads(note or "{}")
        except ValueError:
            continue
        if any(h.strength == "strong" for k in ("record_text", "orcid_record_text") for h in scan(d.get(k) or "")):
            n += 1
    if n:
        out.append(H("gate_deferral_ignores_bd_record", ERROR,
                     f"{n} openalex_name cands deferred for 'no fetched page with a BD hit' although their stored "
                     "ORCID/OpenAlex record text has a strong BD hit (Bangladesh-first)"))
    total = Counter(r[1].split(";")[0][:60] for r in rows)
    out.append(H("gate_deferred", OK, "; ".join(f"{k}: {v}" for k, v in total.most_common(4))))
    return out


_CODE_ERROR = re.compile(r"^(OperationalError|ValueError|TypeError|KeyError|AttributeError|IndexError|RuntimeError|"
                         r"AssertionError|UnicodeError|IntegrityError|sqlite3\.\w+|Traceback)\b")
TIER_BAR = {"R1": 0.9, "R2": 0.9, "U15": 0.9}       # SPEC criterion 2


def check_crawl(con: sqlite3.Connection) -> list[H]:
    """Institutions failed by our own code (an exception, not the site), and criterion 2 coverage."""
    out = []
    bad = [(r[0], r[1], r[2]) for r in con.execute(
        "SELECT name, tier, status_reason FROM institutions WHERE crawl_status='failed'")
        if _CODE_ERROR.match(r[2] or "")]
    if bad:
        kinds = Counter((reason or "").split(":")[0] for _, _, reason in bad)
        top = [f"{n} ({t})" for n, t, _ in sorted(bad, key=lambda b: (b[1] not in TIER_BAR, b[0]))[:6]]
        out.append(H("crawl_failed_on_code_error", ERROR, f"{len(bad)} institutions failed on our exceptions "
                     f"({dict(kinds)}), never retried: " + ", ".join(top)))
    for tier, bar in TIER_BAR.items():
        n, done, open_ = con.execute("SELECT count(*), sum(crawl_status='done'), sum(crawl_status IN "
                                     "('pending','in_progress')) FROM institutions WHERE tier=?", (tier,)).fetchone()
        if n and (done or 0) / n < bar:
            out.append(H("coverage_below_bar", WARN, f"{tier}: {done}/{n} done ({100 * done / n:.0f}% < "
                         f"{100 * bar:.0f}%), {open_} still open"))
    return out


# ------------------------------------------------------------------ driver

def _get_status() -> dict | None:
    for attempt in range(3):                  # a busy status page is not a dead watchdog
        try:
            with urllib.request.urlopen(WATCHDOG_URL, timeout=10) as r:
                return json.loads(r.read())
        except Exception:
            time.sleep(2 * attempt)
    return None


def active_units(shards) -> set[int]:
    """Shards whose systemd unit is active now: the watchdog's status is up to 5 minutes old (a shard resumed
    after an export window shows as not alive until its next check)."""
    out = set()
    for n in shards:
        try:
            r = subprocess.run(["systemctl", "--user", "is-active", f"bdfc-shard-{n}"], capture_output=True,
                               text=True, timeout=10)
        except Exception:
            continue
        if r.stdout.strip() in ("active", "activating"):
            out.add(n)
    return out


def run_all(home: Path, db: Path, now: datetime | None = None) -> list[H]:
    now = now or datetime.now(timezone.utc)
    status = _get_status()
    out = check_watchdog(status, now, drained_shards(home / "data" / "work") | active_units(SHARDS))
    log = home / "data" / "work" / "verify_run.log"
    if log.exists():
        with open(log, "rb") as f:
            f.seek(max(0, log.stat().st_size - 200_000))
            lines = f.read().decode("utf-8", "replace").splitlines()[1:]
        out += check_verify_log(lines, datetime.now(), bool(status and status.get("verify") == "running"))
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=60)
    out += check_throttle_log(con, now, bool(status and status.get("verify") == "running"))
    out += check_queue(con, now)
    out += check_gate(con)
    out += check_crawl(con)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bdfc.qa.health")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    home = Path(os.environ.get("BDFC_HOME", Path(__file__).resolve().parents[2]))
    hs = run_all(home, Path(os.environ.get("BDFC_DB", home / "data" / "census.db")))
    for h in sorted(hs, key=lambda h: (h.severity != ERROR, h.severity != WARN)):
        print(json.dumps(h.__dict__, ensure_ascii=False) if a.json else f"[{h.severity:5}] {h.check}: {h.detail}")
    return 1 if any(h.severity == ERROR for h in hs) else 0


if __name__ == "__main__":
    sys.exit(main())
