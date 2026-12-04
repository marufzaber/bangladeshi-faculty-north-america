"""Per-host politeness lock shared by every process on the machine (criterion 22).

One lock file per site under cache/locks/. Holding the flock means "I am the only one talking
to this site right now"; the file also stores the time of the last request so the minimum delay
between requests holds across processes too.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import re
import time
from pathlib import Path

# Multi-tenant hosts where each subdomain is a different owner: lock per subdomain.
_TENANT_SUFFIXES = {
    "github.io", "gitlab.io", "netlify.app", "pages.dev", "vercel.app", "herokuapp.com",
    "wordpress.com", "blogspot.com", "wixsite.com", "weebly.com", "squarespace.com",
    "readthedocs.io", "substack.com", "medium.com", "googleusercontent.com", "azurewebsites.net",
    "web.app", "firebaseapp.com", "neocities.org", "tumblr.com",
}
_SLD = {"ac", "co", "com", "edu", "gov", "net", "org", "or", "ne", "go", "res", "nic", "gob", "mil"}
POLL = 0.1  # seconds between tries for a site lock held by another process
_IP = re.compile(r"^[\d.]+$|:")


def site_key(host: str) -> str:
    """Politeness/lock key = hostname without 'www.': 'www.cs.utexas.edu' -> 'cs.utexas.edu'.

    One request at a time and >= max(1 s, Crawl-delay) per key, across all processes (criterion 22).
    www.x.edu and x.edu share a key (almost always the same server)."""
    return (host or "").lower().rstrip(".").removeprefix("www.") or "_"


def registrable_domain(host: str) -> str:
    """Registrable-domain approximation: 'cs.utexas.edu' -> 'utexas.edu', 'x.ac.uk' kept at 3 labels.
    For grouping/reporting only; locking is per host (site_key)."""
    host = (host or "").lower().rstrip(".").removeprefix("www.")
    if not host or _IP.search(host):
        return host or "_"
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    last2 = ".".join(labels[-2:])
    if last2 in _TENANT_SUFFIXES:
        return ".".join(labels[-3:])
    if len(labels[-1]) == 2 and labels[-2] in _SLD:
        return ".".join(labels[-3:])
    return last2


def _fname(key: str) -> str:
    return re.sub(r"[^a-z0-9.\-_]", "_", key)[:200] + ".lock"


class SiteLocks:
    """`async with locks.hold(key) as slot:` -> exclusive (in-process + cross-process) access to a site."""

    def __init__(self, lock_dir: Path):
        self.dir = lock_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self._local: dict[str, asyncio.Lock] = {}

    def hold(self, key: str) -> "Slot":
        lk = self._local.get(key)
        if lk is None:
            lk = self._local[key] = asyncio.Lock()
        return Slot(self.dir / _fname(key), lk)


class Slot:
    def __init__(self, path: Path, local: asyncio.Lock):
        self.path = path
        self.local = local
        self.fd: int | None = None
        self.last = 0.0

    async def __aenter__(self) -> "Slot":
        await self.local.acquire()
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(POLL)
            except BaseException:  # incl. cancellation while waiting
                os.close(fd)
                raise
            self.fd = fd
            raw = os.pread(fd, 64, 0)
            try:
                self.last = float(raw.decode().strip() or 0)
            except ValueError:
                self.last = 0.0
        except BaseException:
            self.local.release()
            raise
        return self

    async def wait(self, delay: float) -> None:
        """Sleep until at least `delay` seconds have passed since the site's last request."""
        remaining = self.last + delay - time.time()
        if remaining > 0:
            await asyncio.sleep(remaining)

    def mark(self) -> None:
        """Record that a request to this site just finished."""
        self.last = time.time()
        if self.fd is not None:
            data = f"{self.last:.3f}".encode()
            os.pwrite(self.fd, data.ljust(32), 0)

    async def __aexit__(self, *exc) -> None:
        try:
            if self.fd is not None:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
                os.close(self.fd)
                self.fd = None
        finally:
            self.local.release()
