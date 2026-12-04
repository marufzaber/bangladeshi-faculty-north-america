"""Page blobs (text / links / raw directory HTML): append-only pack files + a small SQLite index.

Why: one SQLite row (or file) per blob rewrote every payload twice (WAL, then checkpoint) and dirtied
random B-tree leaves; that was ~100 KB written per fetched page. Now the compressed payload is appended
once to a per-process pack file (cache/packs/<pid>-<start>.pack, sequential writes), and cache/pages.db
only holds a ~100-byte index row per blob, keyed by reversed host so one site's pages share leaves.

Crash safety: the pack bytes are written before the index row is committed, and the caller records the
`pages` row after put_many returns, so a crash can leave an orphan pack record, never a row without data.

Reads fall back to the older layouts (blobs table keyed by relative path, then per-file gzip), copying
files into a pack on first read. Cross-process: readers open any pack named in the index.
"""
from __future__ import annotations

import gzip
import os
import sqlite3
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import urlsplit

LEVEL = 6
CACHE_KB = 8192           # per-connection page cache for pidx.db (8 MB; was 64 MB x 5 threads = ~300 MB RSS per shard)
AUTOCHECKPOINT = 20000    # pages (~80 MB WAL) between checkpoints: hot index pages are written once per many commits
_tls = threading.local()
_packs: dict[tuple[str, int], "_Pack"] = {}
_packs_lock = threading.Lock()
_STAMP = f"{os.getpid()}-{int(time.time())}"


class _Pack:
    """This process's append-only pack file (opened lazily per cache root)."""

    def __init__(self, root: Path):
        d = root / "packs"
        d.mkdir(parents=True, exist_ok=True)
        self.name = f"{_STAMP}.pack"
        self.fd = os.open(d / self.name, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        self.size = os.fstat(self.fd).st_size
        self.lock = threading.Lock()

    def append(self, data: bytes) -> tuple[int, int]:
        with self.lock:
            off = self.size
            n = os.write(self.fd, data)
            while n < len(data):            # short write (rare)
                n += os.write(self.fd, data[n:])
            self.size += len(data)
            return off, len(data)


def _pack(root: Path) -> _Pack:
    k = (str(root), os.getpid())            # a forked child must not share the parent's file offset state
    with _packs_lock:
        p = _packs.get(k)
        if p is None:
            p = _packs[k] = _Pack(root)
        return p


def _con(root: Path) -> sqlite3.Connection:
    cons = getattr(_tls, "cons", None)
    if cons is None:
        cons = _tls.cons = {}
    c = cons.get(str(root))
    if c is None:
        root.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(root / "pidx.db", timeout=60, isolation_level=None)
        c.execute("PRAGMA busy_timeout=60000")
        c.execute("PRAGMA page_size=1024")     # no-op once the file exists; small pages: a commit dirties ~4x fewer bytes
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute(f"PRAGMA cache_size=-{CACHE_KB}")
        c.execute("PRAGMA mmap_size=268435456")
        c.execute(f"PRAGMA wal_autocheckpoint={AUTOCHECKPOINT}")
        c.execute("CREATE TABLE IF NOT EXISTS idx (k TEXT PRIMARY KEY, pack TEXT NOT NULL, off INTEGER NOT NULL, "
                  "len INTEGER NOT NULL) WITHOUT ROWID")
        cons[str(root)] = c
    return c


def _legacy_con(root: Path) -> sqlite3.Connection | None:
    """Read-only handle on the earlier cache/pages.db (blobs keyed by relative path), if it exists."""
    cons = getattr(_tls, "legacy", None)
    if cons is None:
        cons = _tls.legacy = {}
    k = str(root)
    if k not in cons:
        p = root / "pages.db"
        cons[k] = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=60) if p.exists() else None
    return cons[k]


def index_key(kind: str, url: str) -> str:
    """Reversed host first, so pages of one site are adjacent in the index."""
    host = (urlsplit(url).hostname or "").lower()
    return ".".join(reversed(host.split("."))) + "\x00" + kind + "\x00" + url


def put_many(root: Path, items: list[tuple[str, str, bytes]]) -> None:
    """Store blobs [(kind, url, raw_bytes)]: payloads appended to this process's pack, one index commit."""
    pk = _pack(root)
    rows = []
    for kind, url, raw in items:
        off, n = pk.append(zlib.compress(raw, LEVEL))
        rows.append((index_key(kind, url), pk.name, off, n))
    c = _con(root)
    c.execute("BEGIN IMMEDIATE")
    try:
        c.executemany("INSERT OR REPLACE INTO idx (k, pack, off, len) VALUES (?, ?, ?, ?)", rows)
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


_rfds: dict[tuple[str, str], int] = {}


def _pread(root: Path, pack: str, off: int, n: int) -> bytes:
    key = (str(root), pack)
    fd = _rfds.get(key)
    if fd is None:
        fd = _rfds[key] = os.open(root / "packs" / pack, os.O_RDONLY)
    return os.pread(fd, n, off)


def get(root: Path, kind: str, url: str, legacy_rel: str) -> bytes | None:
    c = _con(root)
    row = c.execute("SELECT pack, off, len FROM idx WHERE k = ?", (index_key(kind, url),)).fetchone()
    if row is not None:
        return zlib.decompress(_pread(root, *row))
    old = _legacy_con(root)                                                               # previous layout
    row = old.execute("SELECT data FROM blobs WHERE key = ?", (legacy_rel,)).fetchone() if old else None
    if row is not None:
        return zlib.decompress(row[0])
    try:                                                                                  # first layout
        raw = gzip.decompress((root / legacy_rel).read_bytes())
    except FileNotFoundError:
        return None
    try:
        put_many(root, [(kind, url, raw)])
    except sqlite3.Error:
        pass
    return raw
