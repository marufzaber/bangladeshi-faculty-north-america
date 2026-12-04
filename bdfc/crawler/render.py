"""Headless Chrome pool, safe for a weeks-long run on a small box (4 CPU / 7 GB).

- At most BDFC_CHROME_SLOTS (default 2) Chrome instances on the whole machine: slots are flock
  files under cache/locks/, shared by every process.
- Every Chrome runs in its own process group with a hard timeout; on timeout, cancellation or
  normal exit the whole group is SIGKILLed so helper processes can't linger.
- `setpriv --pdeathsig KILL` makes Chrome die if our process dies; stale profile dirs from crashed
  runs are swept.
"""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import shutil
import signal
import tempfile
import time
from pathlib import Path

log = logging.getLogger("bdfc.crawler.render")

CHROME = os.environ.get("BDFC_CHROME", "/usr/bin/google-chrome")
SETPRIV = shutil.which("setpriv")
PROFILE_PREFIX = "bdfc-chrome-"


def profile_root() -> str:
    """Where Chrome profiles live. RAM-backed /dev/shm by default: Chrome fsyncs its profile databases
    constantly, and on a disk that stalls every process on the box in jbd2 commit waits."""
    d = os.environ.get("BDFC_CHROME_TMP")
    if d:
        return d
    if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK):
        return "/dev/shm"
    return tempfile.gettempdir()
STALE_PROFILE_AGE = 3600.0


def slots() -> int:
    return max(1, int(os.environ.get("BDFC_CHROME_SLOTS", "2")))


async def _acquire_slot(lock_dir: Path) -> int:
    lock_dir.mkdir(parents=True, exist_ok=True)
    while True:
        for i in range(slots()):
            fd = os.open(lock_dir / f"_chrome-{i}.lock", os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                os.close(fd)
        await asyncio.sleep(0.5)


def _release_slot(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


_last_sweep = 0.0


def sweep_stale_profiles() -> int:
    """Remove Chrome profile dirs left behind by crashed runs (older than an hour)."""
    global _last_sweep
    _last_sweep = time.time()
    n = 0
    dirs = {Path(tempfile.gettempdir()), Path(profile_root())}
    for p in (q for d in dirs for q in d.glob(PROFILE_PREFIX + "*")):
        try:
            if p.is_dir() and time.time() - p.stat().st_mtime > STALE_PROFILE_AGE:
                shutil.rmtree(p, ignore_errors=True)
                n += 1
        except OSError:
            pass
    return n


def _killpg(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def chrome_args(url: str, profile: str, user_agent: str, timeout: float) -> list[str]:
    args = [CHROME, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-sync", "--disable-background-networking", "--mute-audio",
            "--hide-scrollbars", "--disable-dev-shm-usage", "--disable-breakpad",
            "--disable-component-update", "--password-store=basic", f"--disk-cache-dir={profile}/cache", "--blink-settings=imagesEnabled=false",
            f"--user-agent={user_agent}", f"--user-data-dir={profile}", "--virtual-time-budget=15000",
            f"--timeout={int(timeout * 1000 * 0.8)}", "--dump-dom", url]
    if os.geteuid() == 0:
        args.insert(1, "--no-sandbox")
    if SETPRIV:
        args = [SETPRIV, "--pdeathsig", "KILL", "--"] + args
    return args


async def render(url: str, *, user_agent: str, lock_dir: Path, timeout: float = 90.0) -> tuple[str | None, str | None]:
    """Return (dom_html, None) or (None, error)."""
    if time.time() - _last_sweep > STALE_PROFILE_AGE:
        sweep_stale_profiles()
    fd = await _acquire_slot(lock_dir)
    try:
        prof = tempfile.mkdtemp(prefix=PROFILE_PREFIX, dir=profile_root())
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *chrome_args(url, prof, user_agent, timeout), stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
            except OSError as e:
                return None, f"render_error: {e}"
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout)
            except asyncio.TimeoutError:
                return None, "render_timeout"
            finally:
                _killpg(proc.pid)          # always: timeout, cancellation, or stray helpers after exit
                if proc.returncode is None:
                    await asyncio.shield(proc.wait())
        finally:
            shutil.rmtree(prof, ignore_errors=True)
    finally:
        _release_slot(fd)
    if proc.returncode != 0 or not out.strip():
        return None, f"chrome exit {proc.returncode}"
    if b'id="main-frame-error"' in out or b"chrome-error://" in out[:5000]:
        return None, "chrome network error page"
    return out.decode("utf-8", errors="replace"), None
