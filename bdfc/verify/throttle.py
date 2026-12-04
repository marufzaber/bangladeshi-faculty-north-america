"""Shared plan-usage throttle (SPEC criteria 17 and 22).

Every AI call in the project goes through `wait_if_needed()`. It reads the office usage route
(`GET localhost:4000/api/agents/<id>/subscription`), which reports the Claude plan's limit windows.
All room agents share one plan, so any agent's reading works: we take the freshest one. The reading
is cached in a small JSON file for ~60 s so many processes share one lookup, and a file lock makes
sure only one process refreshes it at a time.

Rules:
- Pause while the "5-hour" or "Weekly" window has usedPercent >= its cap. Caps come from
  $BDFC_HOME/data/ref/throttle.json (re-read on every refresh): a default per window, overridden during daily
  local-time windows (e.g. 04:00-12:00 America/Los_Angeles, end exclusive, DST-aware via zoneinfo).
  Model-specific windows such as "Weekly (Fable)" count only when the verifier model is that family
  (their cap is their own entry, else the Weekly cap).
- When the CLI reports a usage limit, `report_limit_hit()` blocks everyone until the window resets.
- Fail safe: with no reading fresher than 15 minutes, treat as paused.
- The process that refreshes the reading and sees the state flip writes `pause`/`resume` to
  `throttle_log` (once per flip, not once per process). A `sample` row is written at most every
  10 minutes.

The bearer token comes from env ISOMUX_AGENT_TOKEN and is never logged or written anywhere.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, time as dtime, timezone
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx

from .. import db, paths
from ..util import now_iso

log = logging.getLogger("bdfc.verify.throttle")

API = os.environ.get("BDFC_OFFICE_API", "http://localhost:4000")
ROOM_AGENT_IDS = [  # Misc room, all on the Owner's plan
    "agent-1796026251333-a4r9",  # Connsier
    "agent-1796027411915-tk0k",  # Agent 7
    "agent-1796027393588-jkob",
    "agent-1796027396637-vsw5",
    "agent-1796027399077-9391",
    "agent-1796027407467-emix",
    "agent-1796027409776-8y8y",
    "agent-1796027415035-kf3j",
]
BASE_WINDOWS = ("5-hour", "Weekly")
CACHE_TTL_S = 60
FRESH_MAX_AGE_S = 15 * 60
SAMPLE_EVERY_S = 10 * 60


DEFAULT_CAPS = {"default": {"5-hour": 60, "Weekly": 60}, "windows": []}
CAPS_FILE = paths.REF_DIR / "throttle.json"     # the committed copy in this checkout


def caps_file() -> Path:
    """The live caps: $BDFC_HOME/data/ref/throttle.json (the main checkout, where Connsier edits them), not the
    copy in a module worktree, which lags until rebased. Falls back to this checkout's copy."""
    live = paths.HOME / "data" / "ref" / "throttle.json"
    return live if live.exists() else CAPS_FILE


def load_caps_config(path: Path | None = None) -> dict:
    try:
        cfg = json.loads(Path(path or os.environ.get("BDFC_THROTTLE_CAPS") or caps_file()).read_text())
        assert isinstance(cfg.get("default"), dict)
        return cfg
    except (OSError, ValueError, AssertionError):
        log.error("throttle caps file unreadable; using built-in 60/60")
        return DEFAULT_CAPS


def caps_at(cfg: dict, when: datetime) -> dict[str, int]:
    """Caps in force at `when` (aware datetime). Later matching windows override earlier ones."""
    caps = {k: int(v) for k, v in cfg.get("default", {}).items()}
    for w in cfg.get("windows", []):
        local = when.astimezone(ZoneInfo(w["tz"])).time()
        start, end = dtime.fromisoformat(w["start"]), dtime.fromisoformat(w["end"])
        inside = start <= local < end if start <= end else (local >= start or local < end)
        if inside:
            caps.update({k: int(v) for k, v in w.get("caps", {}).items()})
    return caps


def _agent_ids() -> list[str]:
    raw = os.environ.get("BDFC_THROTTLE_AGENT_IDS", "")
    ids = [x.strip() for x in raw.split(",") if x.strip()]
    return ids or ROOM_AGENT_IDS


def relevant_windows(windows: list[dict], model: str) -> list[dict]:
    """Base windows always; a 'Label (Family)' window only if Family appears in the model id."""
    out = []
    m = (model or "").lower()
    for w in windows:
        label = str(w.get("label", ""))
        fam = re.search(r"\(([^)]+)\)", label)
        if fam:
            if fam.group(1).strip().lower() in m:
                out.append(w)
        elif label in BASE_WINDOWS:
            out.append(w)
    return out


@dataclass
class Decision:
    paused: bool
    reason: str                       # 'ok' | 'over_limit' | 'no_fresh_reading' | 'usage_limit'
    window_label: str | None = None   # with the cap in force, e.g. '5-hour@100'
    used_percent: int | None = None
    windows: list[dict] = field(default_factory=list)
    caps: dict = field(default_factory=dict)


def _cap_for(label: str, caps: dict) -> int:
    if label in caps:
        return caps[label]
    return caps.get("Weekly", 60) if label.startswith("Weekly") else 60


def decide(reading: dict | None, *, model: str, caps: dict, now_ms: int, blocked_until_ms: int = 0) -> Decision:
    if now_ms < blocked_until_ms:
        return Decision(True, "usage_limit", f"limit-until-{blocked_until_ms}", 100, caps=caps)
    if not reading or now_ms - int(reading.get("observed_ms", 0)) > FRESH_MAX_AGE_S * 1000:
        return Decision(True, "no_fresh_reading", caps=caps)
    wins = relevant_windows(reading.get("windows", []), model)
    if not any(w.get("label") in BASE_WINDOWS for w in wins):
        return Decision(True, "no_fresh_reading", windows=wins, caps=caps)   # shape changed: fail safe
    # the window closest to (or furthest over) its cap decides
    worst = max(wins, key=lambda w: int(w.get("usedPercent", 100)) - _cap_for(w["label"], caps))
    pct, cap = int(worst.get("usedPercent", 100)), _cap_for(worst["label"], caps)
    label = f"{worst['label']}@{cap}"
    if pct >= cap:
        return Decision(True, "over_limit", label, pct, wins, caps)
    return Decision(False, "ok", label, pct, wins, caps)


def fetch_reading(agent_ids: list[str] | None = None, *, client: httpx.Client | None = None,
                  now_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> dict | None:
    """Return the freshest reading among the agents: {observed_ms, windows, agent_id}, or None."""
    token = os.environ.get("ISOMUX_AGENT_TOKEN", "")
    if not token:
        log.warning("ISOMUX_AGENT_TOKEN not set; throttle stays paused")
        return None
    best = None
    own = client is None
    client = client or httpx.Client(timeout=10)
    try:
        for aid in agent_ids or _agent_ids():
            try:
                r = client.get(f"{API}/api/agents/{aid}/subscription",
                               headers={"Authorization": f"Bearer {token}"})
                if r.status_code != 200:
                    continue
                d = r.json()
            except (httpx.HTTPError, ValueError) as e:
                log.debug("subscription read failed for %s: %s", aid, type(e).__name__)
                continue
            if not d.get("available") or not isinstance(d.get("windows"), list):
                continue
            age = d.get("ageMs")
            if age is None:
                continue
            obs = now_ms() - int(age)
            if best is None or obs > best["observed_ms"]:
                best = {"observed_ms": obs, "windows": d["windows"], "agent_id": aid}
            if int(age) < CACHE_TTL_S * 1000:
                break  # fresh enough; no need to ask the others
    finally:
        if own:
            client.close()
    return best


class Throttle:
    def __init__(self, *, model: str = "", caps_config: dict | Path | None = None,
                 state_path: Path | None = None, db_path: Path | str | None = None,
                 fetcher: Callable[[], dict | None] = fetch_reading,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 poll_s: float = 60):
        self.model = model
        self.caps_config = caps_config      # dict (tests), path, or None = data/ref/throttle.json
        self.state_path = Path(state_path or os.environ.get("BDFC_THROTTLE_STATE") or paths.CACHE_DIR / "throttle" / "state.json")
        self.db_path = db_path
        self.fetcher = fetcher
        self.clock = clock
        self.sleep = sleep
        self.poll_s = poll_s

    # -- shared state file ------------------------------------------------
    def _load(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}

    def _store(self, st: dict) -> None:
        tmp = self.state_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st))
        os.replace(tmp, self.state_path)

    def _log(self, rows: list[tuple]) -> None:
        if not rows:
            return
        try:
            con = db.connect(self.db_path)
            try:
                if not con.execute("SELECT 1 FROM sqlite_master WHERE name='throttle_log'").fetchone():
                    db.init(con)        # fresh/uninitialized DB (e.g. an eval run outside BDFC_HOME)
                con.executemany("INSERT INTO throttle_log(ts,event,window_label,used_percent) VALUES (?,?,?,?)", rows)
            finally:
                con.close()
        except sqlite3.Error as e:  # logging must never unblock or crash the workers
            log.error("throttle_log write failed: %s", e)

    def _caps(self, now: float) -> dict:
        cfg = self.caps_config if isinstance(self.caps_config, dict) else load_caps_config(self.caps_config)
        return caps_at(cfg, datetime.fromtimestamp(now, timezone.utc))

    def _decide(self, st: dict, now: float) -> Decision:
        return decide(st.get("reading"), model=self.model, caps=self._caps(now), now_ms=int(now * 1000),
                      blocked_until_ms=int(st.get("blocked_until_ms", 0)))

    def report_limit_hit(self) -> None:
        """The CLI said the plan limit is reached: block every worker until the 5-hour window resets
        (from the last reading's resetsAtMs; 15 minutes if unknown)."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        now = self.clock()
        with open(self.state_path.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            st = self._load()
            resets = [int(w["resetsAtMs"]) for w in (st.get("reading") or {}).get("windows", [])
                      if w.get("label") in BASE_WINDOWS and int(w.get("resetsAtMs") or 0) > now * 1000
                      and int(w.get("usedPercent", 0)) >= 95]
            until = min(resets) if resets else int((now + 15 * 60) * 1000)
            if until > int(st.get("blocked_until_ms", 0)):
                st.update(blocked_until_ms=until, paused=True)
                self._store(st)
                reset = datetime.fromtimestamp(until / 1000, timezone.utc).isoformat(timespec="seconds")
                # always logged (even if already paused): the CLI-reported limit and when it resets
                self._log([(now_iso(), "pause", f"usage-limit-until-{reset}", 100)])

    def check(self) -> Decision:
        """Current decision, refreshing the shared reading if it is older than CACHE_TTL_S."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        now = self.clock()
        st = self._load()
        if now - st.get("checked_at", 0) >= CACHE_TTL_S:
            with open(self.state_path.with_suffix(".lock"), "w") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                st = self._load()
                if now - st.get("checked_at", 0) >= CACHE_TTL_S:   # nobody refreshed while we waited
                    reading = None
                    try:
                        reading = self.fetcher()
                    except Exception as e:  # noqa: BLE001 - fail safe on anything
                        log.error("usage reading failed: %s", type(e).__name__)
                    if reading is None:
                        reading = st.get("reading")            # keep last; decide() ages it out
                    st["reading"] = reading
                    dec = self._decide(st, now)
                    rows = []
                    ts = now_iso()
                    prev = st.get("paused")
                    if prev is None or prev != dec.paused:
                        if dec.paused:
                            rows.append((ts, "pause", dec.window_label or dec.reason, dec.used_percent))
                        elif prev is not None:
                            rows.append((ts, "resume", dec.window_label, dec.used_percent))
                    if now - st.get("sampled_at", 0) >= SAMPLE_EVERY_S and dec.reason != "no_fresh_reading":
                        for w in dec.windows:
                            rows.append((ts, "sample", w.get("label"), int(w.get("usedPercent", 0))))
                        st["sampled_at"] = now
                    st.update(checked_at=now, reading=reading, paused=dec.paused)
                    self._store(st)
                    self._log(rows)
                    return dec
        dec = self._decide(st, now)
        if dec.paused != st.get("paused", dec.paused):
            st["checked_at"] = 0      # cap window or limit block changed the state: refresh so it is logged
            self._store(st)
            return self.check()
        return dec

    def wait_if_needed(self, stop: Callable[[], bool] = lambda: False) -> Decision:
        """Block until AI calls are allowed (or `stop()` turns true). Returns the final decision."""
        dec = self.check()
        while dec.paused and not stop():
            log.info("throttle paused (%s %s %s%%); sleeping %ss", dec.reason, dec.window_label, dec.used_percent, self.poll_s)
            self.sleep(self.poll_s)
            dec = self.check()
        return dec


_default: Throttle | None = None


def wait_if_needed(model: str | None = None) -> Decision:
    """Module-level entry point used by every AI caller."""
    global _default
    m = model or os.environ.get("BDFC_VERIFY_MODEL", "claude-haiku-5-5")
    if _default is None or _default.model != m:
        _default = Throttle(model=m)
    return _default.wait_if_needed()
