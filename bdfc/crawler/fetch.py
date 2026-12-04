"""The only way this project talks HTTP (INTERFACES ground rule 2).

    from bdfc.crawler import fetch, read_text, read_links, read_html
    r = fetch("https://cs.example.edu/people", "directory", "US-123")
    if r.ok: html = r.html or read_html(r.requested_url)

    async with Crawler(concurrency=16) as c:
        results = await c.fetch_many([(url, "profile", inst_id), ...])   # up to ~10k items
        async for r in c.crawl(huge_iterable_of_items, max_sites=300):    # streaming, any size
            ...

Guarantees: robots.txt (our UA and `*`) checked for every host and every redirect hop;
>= max(1 s, Crawl-delay) between requests to one host; one request at a time per host across
all processes (lock files in /dev/shm, see lock_dir()); blocked social domains never contacted; final results are never
refetched (criterion 18); every request is appended to cache/logs/requests-YYYYMMDD.jsonl.
"""
from __future__ import annotations

import asyncio
import email.utils
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import zlib
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .. import db, paths
from ..util import domain_of, normalize_url, now_iso
from . import aia, extract, hosts, render, store
from .locks import SiteLocks, site_key
from .robots import Robots

log = logging.getLogger("bdfc.crawler")

USER_AGENT = "bdfc-census/0.1 (academic research crawler; respects robots.txt)"
BLOCKED_DOMAINS = ("linkedin.com", "facebook.com", "x.com", "twitter.com", "instagram.com", "scholar.google.com")
PAGE_TYPES = ("directory", "profile", "cv", "homepage", "news")
FINAL_STATUSES = ("ok", "robots_disallowed", "not_text")

MAX_BYTES = 15 * 1024 * 1024
MIN_DELAY = 1.0
MAX_REDIRECTS = 5
MAX_RETRIES = 3              # for 429 / 5xx; transport errors get one retry
BACKOFF = 5.0                # seconds, doubled per retry unless Retry-After says otherwise
MAX_RETRY_WAIT = 300.0       # give up (and retry on a later run) rather than wait longer
REQUEST_DEADLINE = 120.0     # whole request incl. body
ROBOTS_TTL = 24 * 3600
ROBOTS_FAIL_TTL = 30 * 60    # 5xx/unreachable robots.txt: disallow-all now, try again later
ROBOTS_MAX_BYTES = 512 * 1024
# robots.txt fetch errors that mean "no server to ask" (DNS, TLS, refused, proxy could not connect, redirect loop):
# treated like a 4xx, i.e. no robots.txt -> allow (Owner 2026-12-02). Page fetches on such a host fail the same way.
# Timeouts, resets and pool timeouts stay 'unavailable' (disallow for now, retried): the server may be there.
ROBOTS_NO_SERVER_ERRORS = ("ConnectError", "ConnectTimeout", "ProxyError", "TooManyRedirects", "UnsupportedProtocol",
                           "InvalidURL", "ValueError", "LocalProtocolError")
SLOW_HOSTS_FILE = "slow_hosts.txt"   # data/ref: "<host-suffix> <seconds between requests>" per line
RENDER_TIMEOUT = 90.0
CHROME = render.CHROME
_SKIP_CT = ("image/", "video/", "audio/", "font/")


def cache_root() -> Path:
    """cache/ under BDFC_HOME, read at call time so tests can point it at a tmp dir."""
    return Path(os.environ.get("BDFC_HOME", paths.HOME)) / "cache"


# ------------------------------------------------------------------ results

@dataclass
class PageResult:
    url: str                       # final URL after redirects (== requested_url if none)
    requested_url: str             # normalized URL as asked for; the `pages` primary key
    status: str                    # ok | robots_disallowed | failed | http_error | not_text
    page_type: str
    inst_id: str | None = None
    http_status: int | None = None
    content_type: str | None = None
    text_path: str | None = None   # relative to cache/
    links_path: str | None = None
    error: str | None = None
    from_cache: bool = False
    html: str | None = field(default=None, repr=False)   # decoded HTML/XML body, fresh fetches only
    body: bytes | None = field(default=None, repr=False)  # raw body, fresh fetches only

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def text(self) -> str | None:
        return read_text(self.requested_url)

    def links(self) -> list[dict] | None:
        return read_links(self.requested_url)


# ------------------------------------------------------------------ cache files

def _hash(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


def _rel(kind: str, url: str) -> str:
    h = _hash(url)
    ext = {"text": "txt.gz", "links": "json.gz", "html": "html.gz"}[kind]
    return f"{kind}/{h[:2]}/{h}.{ext}"


def _read_blob_any(kind: str, url: str) -> bytes | None:
    c = canon_key(url)
    b = _read_blob(kind, c)
    if b is None:
        raw = normalize_url(url)
        if raw != c:
            b = _read_blob(kind, raw)
    return b


_BLOB_LRU: "OrderedDict[tuple, bytes]" = OrderedDict()
_BLOB_LRU_BYTES = [0]
_BLOB_LRU_MAX = 24 * 1024 * 1024
_blob_lock = threading.Lock()


def _read_blob(kind: str, url: str) -> bytes | None:
    """Blob read with a small in-memory LRU: discovery and extraction re-read the same directory pages."""
    root = cache_root()
    k = (str(root), kind, url)
    with _blob_lock:
        b = _BLOB_LRU.get(k)
        if b is not None:
            _BLOB_LRU.move_to_end(k)
            return b
    b = store.get(root, kind, url, _rel(kind, url))
    if b is not None and len(b) < _BLOB_LRU_MAX // 8:
        with _blob_lock:
            _BLOB_LRU[k] = b
            _BLOB_LRU_BYTES[0] += len(b)
            while _BLOB_LRU_BYTES[0] > _BLOB_LRU_MAX and _BLOB_LRU:
                _BLOB_LRU_BYTES[0] -= len(_BLOB_LRU.popitem(last=False)[1])
    return b


def _lru_evict(root: Path, url: str) -> None:
    with _blob_lock:
        for kind in ("text", "links", "html"):
            b = _BLOB_LRU.pop((str(root), kind, url), None)
            if b is not None:
                _BLOB_LRU_BYTES[0] -= len(b)


def lock_dir() -> Path:
    """Per-host lock files + Chrome slots. RAM-backed (/dev/shm) so the per-request timestamp writes
    never touch the disk journal; one directory per cache root so tests stay isolated.
    Every crawl process sharing a cache must run the same crawler version (same lock dir)."""
    d = os.environ.get("BDFC_LOCK_DIR")
    if d:
        return Path(d)
    root = cache_root()
    if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK):
        return Path("/dev/shm") / f"bdfc-locks-{_hash(str(root.resolve()))[:12]}"
    return root / "locks"


def read_text(url: str) -> str | None:
    """Extracted text of a fetched page (None if never fetched OK)."""
    b = _read_blob_any("text", url)
    return None if b is None else b.decode("utf-8")


def read_links(url: str) -> list[dict] | None:
    """[{href, text}] of a fetched page, absolute hrefs (None if never fetched OK)."""
    b = _read_blob_any("links", url)
    return None if b is None else json.loads(b)


def read_html(url: str) -> str | None:
    """Raw HTML/XML of a fetched *directory* page (None for other page types)."""
    b = _read_blob_any("html", url)
    return None if b is None else b.decode("utf-8")


def _log_request(url: str, purpose: str, code: int | None, err: str | None,
                 t0: float | None = None, t1: float | None = None) -> None:
    """Append-only audit log of every HTTP request we make (criteria 11, 19).
    t0/t1 = epoch seconds when the request was sent / finished (for exact pacing audits)."""
    d = cache_root() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    rec = {"ts": now_iso(), "pid": os.getpid(), "url": url, "purpose": purpose, "http_status": code}
    if t0 is not None:
        rec["t0"], rec["t1"] = round(t0, 3), round(t1 if t1 is not None else time.time(), 3)
    if err:
        rec["error"] = err[:300]
    with open(d / f"requests-{time.strftime('%Y%m%d', time.gmtime())}.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")


# ------------------------------------------------------------------ policy helpers

_TRACK = re.compile(r"^(utm_\w+|fbclid|gclid|dclid|msclkid|mc_cid|mc_eid|_ga|_gl|phpsessid|jsessionid)$", re.I)


def canon_key(url: str) -> str:
    """normalize_url plus duplicate-collapsing rules that never change what the server returns in practice:
    tracking params dropped, query pairs sorted, '//' in the path collapsed, %2E decoded to '.'. (http/https and
    trailing slashes are NOT merged: they can differ.) Used for new `pages` keys; lookups also try the plain
    normalized form so rows stored before this rule are still found."""
    u = normalize_url(url)
    s = urlsplit(u)
    path = re.sub(r"/{2,}", "/", s.path.replace("%2E", ".").replace("%2e", "."))
    q = s.query
    if q:
        parts = [p for p in q.split("&") if p and not _TRACK.match(p.split("=", 1)[0])]
        q = "&".join(sorted(parts))
    return urlunsplit((s.scheme, s.netloc, path or "/", q, ""))


def is_blocked(url: str) -> bool:
    host = domain_of(url)
    return any(host == d or host.endswith("." + d) for d in BLOCKED_DOMAINS)


def _origin(url: str) -> str:
    s = urlsplit(url)
    return f"{s.scheme}://{s.netloc}".lower()


_slow: tuple[float, float, list] = (0.0, 0.0, [])   # (file mtime, last check, [(suffix, seconds)])


def slow_host_delay(url: str) -> float:
    """Extra per-host delay for sites that asked us to slow down (429s): data/ref/slow_hosts.txt, reread when it
    changes. A host matches a line when it equals the suffix or ends with '.' + suffix."""
    global _slow
    now = time.time()
    mt, chk, rules = _slow
    if now - chk > 30:
        p = paths.REF_DIR / SLOW_HOSTS_FILE
        try:
            m = p.stat().st_mtime
        except OSError:
            m = -1.0
        if m != mt:
            rules = []
            if m >= 0:
                for line in p.read_text().splitlines():
                    parts = line.split("#")[0].split()
                    if len(parts) == 2:
                        try:
                            rules.append((parts[0].lower().lstrip("."), float(parts[1])))
                        except ValueError:
                            pass
            mt = m
        _slow = (mt, now, rules)
    host = (urlsplit(url).hostname or "").lower()
    return max((sec for suf, sec in rules if host == suf or host.endswith("." + suf)), default=0.0)


def _is_final(row) -> bool:
    if row["status"] in FINAL_STATUSES:
        return True
    hs = row["http_status"]
    if row["status"] == "http_error" and (row["error"] or "").startswith("bot_challenge"):
        return True   # a wall: never retried or bypassed (criterion 19)
    return row["status"] == "http_error" and hs is not None and 400 <= hs < 500 and hs not in (408, 429)


# Bot-challenge interstitials served with 2xx (AWS WAF answers 202 + a JS challenge, no content).
_CHALLENGE = re.compile(
    rb"awsWafCookieDomainList|gokuProps|captcha\.awswaf|/challenge\.js|cf-challenge|challenge-platform|cf_chl_|"
    rb"_incapsula_resource|px-captcha|captcha-delivery|datadome|checking your browser|verify you are (?:a )?human",
    re.I)


def is_challenge(code: int | None, body: bytes) -> bool:
    """2xx page that is a bot challenge, not content: a marker in a small body (202 is the AWS WAF tell)."""
    if not body or len(body) > 200_000:
        return False
    head = body[:60_000]
    return bool(_CHALLENGE.search(head)) and (code == 202 or len(body) < 20_000)


def _retry_after(headers) -> float | None:
    v = (headers or {}).get("retry-after")
    if not v:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(v)
            return max(0.0, dt.timestamp() - time.time())
        except (TypeError, ValueError):
            return None


# ------------------------------------------------------------------ DB

def _lookup(con: sqlite3.Connection, url: str, raw: str | None = None):
    """Row for the canonical key, else for the plain normalized form (rows stored before canon_key)."""
    row = con.execute("SELECT * FROM pages WHERE url = ?", (url,)).fetchone()
    if row is None and raw and raw != url:
        row = con.execute("SELECT * FROM pages WHERE url = ?", (raw,)).fetchone()
    return row


def _from_row(row) -> PageResult:
    keys = row.keys()
    final = row["final_url"] if "final_url" in keys and row["final_url"] else row["url"]
    return PageResult(url=final, requested_url=row["url"], status=row["status"], page_type=row["page_type"],
                      inst_id=row["inst_id"], http_status=row["http_status"], content_type=row["content_type"],
                      text_path=row["text_path"], links_path=row["links_path"], error=row["error"],
                      from_cache=True)


_HAS_FINAL: dict[str, bool] = {}


def _record(con: sqlite3.Connection, r: PageResult) -> None:
    dbfile = con.execute("PRAGMA database_list").fetchone()[2]
    if dbfile not in _HAS_FINAL:
        _HAS_FINAL[dbfile] = any(c[1] == "final_url" for c in con.execute("PRAGMA table_info(pages)"))
    cols = ["url", "domain", "page_type", "inst_id", "status", "http_status", "content_type",
            "fetched_at", "text_path", "links_path", "error"]
    vals = [r.requested_url, domain_of(r.requested_url), r.page_type, r.inst_id, r.status, r.http_status,
            r.content_type, now_iso(), r.text_path, r.links_path, r.error]
    if _HAS_FINAL[dbfile]:
        cols.append("final_url")
        vals.append(r.url if r.url != r.requested_url else None)
    upd = ", ".join(f"{c}=excluded.{c}" for c in cols[1:])
    con.execute(f"INSERT INTO pages ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                f"ON CONFLICT(url) DO UPDATE SET {upd}", vals)


def _tune(con: sqlite3.Connection) -> sqlite3.Connection:
    """Fewer, larger checkpoints and a bigger cache: hot index pages get written once per ~80 MB of WAL."""
    con.execute("PRAGMA cache_size=-16384")   # was 64 MB per connection: ~17 connections per shard process
    con.execute("PRAGMA mmap_size=268435456")
    con.execute("PRAGMA wal_autocheckpoint=20000")
    return con


LOCK_RETRIES = 6   # on top of the 60 s busy_timeout: another process held census.db's write lock longer


async def _arecord(con: sqlite3.Connection, r: PageResult) -> None:
    """_record with retries that don't block the event loop ('database is locked' under heavy writes)."""
    for attempt in range(LOCK_RETRIES):
        try:
            _record(con, r)
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or attempt == LOCK_RETRIES - 1:
                raise
            log.warning("census.db locked recording %s; retry %d", r.requested_url, attempt + 1)
            await asyncio.sleep(2 ** attempt)


_tls = threading.local()


def _default_con() -> sqlite3.Connection:
    c = getattr(_tls, "con", None)
    if c is None:
        c = _tls.con = _tune(db.connect())
    return c


# ------------------------------------------------------------------ crawler

@dataclass
class _Resp:
    code: int | None
    headers: dict
    body: bytes
    error: str | None = None
    rendered: str | None = None


class _TooLarge(Exception):
    pass


class Crawler:
    """Async crawler for many sites at once. Use `async with Crawler(...) as c`.

    `concurrency` caps simultaneous network requests; requests to one site are always serialized
    (also across processes). Waiting for a busy site does not use a concurrency slot.
    """

    def __init__(self, concurrency: int = 16, *, con: sqlite3.Connection | None = None,
                 min_delay: float | None = None, timeout: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.concurrency = concurrency
        self.min_delay = MIN_DELAY if min_delay is None else min_delay
        self._con = con
        self._sem: asyncio.Semaphore | None = None
        self.root = cache_root()
        self.locks = SiteLocks(lock_dir())
        self._robots: dict[str, tuple[Robots | None, float]] = {}
        self._inflight: dict[str, asyncio.Future] = {}
        self._client_kw = dict(
            headers={"User-Agent": USER_AGENT,
                     "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,text/plain;q=0.8,*/*;q=0.5",
                     "Accept-Language": "en"},
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=max(10, concurrency * 2), max_keepalive_connections=concurrency),
        )
        self.client = httpx.AsyncClient(**self._client_kw, transport=transport)  # transport: tests/benchmarks only
        self._custom_transport = transport is not None
        self._aia_client: httpx.AsyncClient | None = None   # certifi + cached intermediates (see aia.py)
        self._aia_hosts: set[str] = set()                   # hosts that send an incomplete certificate chain
        self._aia_tried: set[str] = set()

    async def __aenter__(self) -> "Crawler":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self.client.aclose()
        if self._aia_client is not None:
            await self._aia_client.aclose()

    def _client_for(self, url: str) -> httpx.AsyncClient:
        if self._aia_client is not None and (urlsplit(url).hostname or "").lower() in self._aia_hosts:
            return self._aia_client
        return self.client

    async def _tls_fallback(self, url: str, exc: BaseException) -> bool:
        """After an 'unable to get local issuer certificate' error: fetch the host's missing intermediate (once per
        host and process) and switch the host to the intermediate-aware client. True means: retry the request."""
        host = (urlsplit(url).hostname or "").lower()
        if self._custom_transport or not host or not aia.is_issuer_error(exc):
            return False
        if host in self._aia_hosts:
            return False   # already on the aia client and it still failed: genuine problem
        if host not in self._aia_tried:
            self._aia_tried.add(host)
            n = await aia.learn(host, cache_root() / "intermediates")
            log.info("aia: %s: %d intermediate(s)", host, n)
            if n:
                old = self._aia_client
                self._aia_client = httpx.AsyncClient(**self._client_kw, verify=aia.context(cache_root() / "intermediates"))
                if old is not None:
                    await old.aclose()
            else:
                return False
        elif self._aia_client is None:
            return False
        self._aia_hosts.add(host)
        return True

    @property
    def con(self) -> sqlite3.Connection:
        if self._con is None:
            self._con = _tune(db.connect())
        return self._con

    @property
    def sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.concurrency)
        return self._sem

    # -------------------------------------------------------------- public

    async def afetch(self, url: str, page_type: str, inst_id: str | None = None, *,
                     render: bool = False, force: bool = False) -> PageResult:
        _check_type(page_type)
        raw = normalize_url(url)
        url = canon_key(url)
        if is_blocked(url):
            return _blocked(url, page_type, inst_id)
        row = _lookup(self.con, url, raw)
        if row is not None and not force and _is_final(row):
            return _from_row(row)
        tk = hosts.check(url)
        if tk:
            return hosts.tripped_result(url, page_type, inst_id, tk)
        fut = self._inflight.get(url)
        if fut is not None:  # same URL already being fetched in this process
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        self._inflight[url] = fut
        try:
            res = await self._download(url, page_type, render)
            res.inst_id = inst_id
            hosts.observe(res, inst_id, self.con)
            await _arecord(self.con, res)
            fut.set_result(res)
            return res
        except BaseException as e:
            fut.set_exception(e)
            fut.exception()  # mark retrieved
            raise
        finally:
            self._inflight.pop(url, None)

    async def _one(self, it) -> PageResult:
        if isinstance(it, dict):
            return await self.afetch(it["url"], it["page_type"], it.get("inst_id"), render=it.get("render", False))
        return await self.afetch(*it)

    async def fetch_many(self, items) -> list[PageResult]:
        """items: iterable of (url, page_type[, inst_id]) tuples or dicts with those keys (+ render).
        Returns results in order. Launches one task per item, so pass at most ~10k at a time;
        for big queues use `crawl()`."""
        return await asyncio.gather(*(self._one(it) for it in items))

    async def crawl(self, items, *, max_sites: int = 300, max_buffered: int = 20000):
        """Stream results (in completion order) for an arbitrarily large iterable of items.

        One worker coroutine per active site (at most `max_sites`), each draining that site's items
        in order; at most `max_buffered` items are held in memory. Per-item errors become
        PageResult(status='failed', error='internal: ...') so one bad item never stops the crawl.

            async with Crawler(concurrency=64) as c:
                async for r in c.crawl(rows_from_db()):
                    ...
        """
        queues: dict[str, deque] = {}     # site -> items not started yet
        ready: deque[str] = deque()       # sites with items but no worker yet
        results: asyncio.Queue = asyncio.Queue()
        wake = asyncio.Event()
        workers: set[asyncio.Task] = set()
        st = {"active": 0, "buffered": 0, "fed": 0}
        FED = object()

        def start_ready():
            while ready and st["active"] < max_sites:
                key = ready.popleft()
                st["active"] += 1
                t = asyncio.create_task(worker(key))
                workers.add(t)
                t.add_done_callback(workers.discard)

        async def worker(key):
            try:
                q = queues[key]
                while q:
                    it = q.popleft()
                    try:
                        r = await self._one(it)
                    except Exception as e:  # noqa: BLE001 - keep the crawl going
                        log.exception("crawl item failed: %r", it)
                        u = it["url"] if isinstance(it, dict) else it[0]
                        r = PageResult(url=u, requested_url=u, status="failed",
                                       page_type=(it["page_type"] if isinstance(it, dict) else it[1]),
                                       error=f"internal: {type(e).__name__}: {e}"[:300])
                    results.put_nowait(r)
            finally:
                queues.pop(key, None)
                st["active"] -= 1
                start_ready()

        async def feeder():
            try:
                for it in items:
                    while st["buffered"] >= max_buffered:
                        wake.clear()
                        await wake.wait()
                    u = it["url"] if isinstance(it, dict) else it[0]
                    key = site_key(urlsplit(u).hostname or "")
                    st["buffered"] += 1
                    st["fed"] += 1
                    if key in queues:
                        queues[key].append(it)
                    else:
                        queues[key] = deque([it])
                        ready.append(key)
                        start_ready()
                    if st["fed"] % 256 == 0:
                        await asyncio.sleep(0)
                results.put_nowait(FED)
            except BaseException as e:  # surface iterator errors to the consumer
                results.put_nowait(e)
                raise

        feed = asyncio.create_task(feeder())
        total, yielded = None, 0
        try:
            while total is None or yielded < total:
                r = await results.get()
                if r is FED:
                    total = st["fed"]
                    continue
                if isinstance(r, BaseException):
                    raise r
                yielded += 1
                st["buffered"] -= 1
                wake.set()
                yield r
        finally:
            for t in [feed, *workers]:
                t.cancel()
            await asyncio.gather(feed, *workers, return_exceptions=True)

    async def robots_sitemaps(self, url: str) -> list[str]:
        """Absolute `Sitemap:` URLs from the robots.txt of url's host (fetching robots.txt if needed)."""
        url = normalize_url(url)
        if is_blocked(url):
            return []
        async with self.locks.hold(site_key(urlsplit(url).hostname or "")) as slot:
            robots = await self._robots_for(url, slot)
        base = _origin(url) + "/"
        return [normalize_url(urljoin(base, s)) for s in (robots.sitemaps if robots else [])]

    # -------------------------------------------------------------- core (no DB)

    async def _download(self, url: str, page_type: str, render: bool = False) -> PageResult:
        res = PageResult(url=url, requested_url=url, status="failed", page_type=page_type)
        cur = url
        for _hop in range(MAX_REDIRECTS + 1):
            res.url = cur
            if urlsplit(cur).scheme not in ("http", "https") or not urlsplit(cur).hostname:
                res.error = f"unsupported scheme: {cur[:100]}"
                return res
            if is_blocked(cur):
                res.error = "blocked_domain (redirect target)"
                return res
            async with self.locks.hold(site_key(urlsplit(cur).hostname or "")) as slot:
                robots = await self._robots_for(cur, slot)
                if robots is None:
                    res.error = f"robots_unavailable: {_origin(cur)}/robots.txt"
                    return res
                if not robots.allowed(cur):
                    res.status = "robots_disallowed"
                    res.error = None if cur == url else f"redirect target disallowed: {cur}"
                    return res
                delay = max(self.min_delay, robots.crawl_delay or 0.0, slow_host_delay(cur))
                resp = await self._get(cur, slot, delay, page_type)
                if render and resp.code is not None and 200 <= resp.code < 300 and \
                        extract.kind_of(resp.headers.get("content-type"), resp.body) == "html":
                    resp.rendered, rerr = await self._render(cur, slot, delay)
                    if rerr:
                        log.warning("render failed for %s: %s (using plain HTML)", cur, rerr)
            if resp.code is not None and 300 <= resp.code < 400 and resp.headers.get("location"):
                cur = normalize_url(urljoin(cur, resp.headers["location"]))
                continue
            break
        else:
            res.error = "too_many_redirects"
            return res
        await self._finish(res, resp)
        return res

    async def _finish(self, res: PageResult, resp: _Resp) -> None:
        res.http_status = resp.code
        res.content_type = resp.headers.get("content-type")
        if resp.code is None:
            res.status, res.error = "failed", resp.error
            return
        if resp.error == "too_large" or resp.error == "skipped_content_type":
            res.status, res.error = "not_text", resp.error
            return
        if not (200 <= resp.code < 300):
            res.status, res.error = "http_error", resp.error or f"HTTP {resp.code}"
            return
        if is_challenge(resp.code, resp.body):
            res.status, res.error = "http_error", f"bot_challenge (HTTP {resp.code})"
            return
        if resp.body[:2] == b"\x1f\x8b":  # gzipped file served as-is, e.g. sitemap.xml.gz
            try:
                resp.body = _gunzip(resp.body)
            except (OSError, EOFError, zlib.error, _TooLarge) as e:
                res.status, res.error = "not_text", f"gunzip: {type(e).__name__}"
                return
            if "gzip" in (res.content_type or "") or "octet-stream" in (res.content_type or ""):
                resp.headers["content-type"] = ""
        kind = extract.kind_of(resp.headers.get("content-type"), resp.body)
        if kind == "other":
            res.status, res.error = "not_text", f"content-type {res.content_type}"
            return
        try:
            text, links, raw = await asyncio.to_thread(_extract, kind, resp, res.url)
        except Exception as e:  # noqa: BLE001 - broken PDFs etc.
            res.status, res.error = "not_text", f"extract_error: {type(e).__name__}: {e}"[:300]
            return
        u = res.requested_url
        res.text_path, res.links_path = _rel("text", u), _rel("links", u)
        blobs = [("text", u, text.encode("utf-8")),
                 ("links", u, json.dumps(links, ensure_ascii=False).encode("utf-8"))]
        if res.page_type == "directory" and raw is not None:
            blobs.append(("html", u, raw.encode("utf-8")))
        store.put_many(self.root, blobs)
        _lru_evict(self.root, u)   # a re-fetch (--rescan) must not read back the old payload
        res.status, res.error = "ok", None
        res.html, res.body = raw, resp.body

    # -------------------------------------------------------------- network

    async def _get(self, url: str, slot, delay: float, purpose: str) -> _Resp:
        attempt = 0
        while True:
            await slot.wait(delay)
            t0 = time.time()
            try:
                async with self.sem:
                    t0 = time.time()
                    resp = await asyncio.wait_for(self._raw_get(url), REQUEST_DEADLINE)
            except _TooLarge:
                resp = _Resp(200, {}, b"", "too_large")
            except (httpx.HTTPError, asyncio.TimeoutError, OSError, ValueError) as e:  # ValueError: httpx/urllib on a hostless URL
                resp = _Resp(None, {}, b"", f"{type(e).__name__}: {e}"[:300] or type(e).__name__)
            finally:
                slot.mark()
            _log_request(url, purpose, resp.code, resp.error, t0, slot.last)
            if resp.code is None:
                retryable, limit = True, 1
            else:
                retryable, limit = resp.code == 429 or resp.code >= 500, MAX_RETRIES
            if not retryable or attempt >= limit:
                return resp
            wait = _retry_after(resp.headers)
            if wait is None:
                wait = BACKOFF * (2 ** attempt)
            if wait > MAX_RETRY_WAIT:
                resp.error = f"retry-after {wait:.0f}s too long"
                return resp
            attempt += 1
            log.info("retry %d for %s in %.0fs (%s)", attempt, url, wait, resp.code or resp.error)
            await asyncio.sleep(wait)

    async def _raw_get(self, url: str) -> _Resp:
        try:
            return await self._raw_get_with(self._client_for(url), url)
        except httpx.ConnectError as e:
            if not await self._tls_fallback(url, e):
                raise
            return await self._raw_get_with(self._client_for(url), url)

    async def _raw_get_with(self, client: httpx.AsyncClient, url: str) -> _Resp:
        async with client.stream("GET", url) as r:
            headers = {k.lower(): v for k, v in r.headers.items()}
            if r.status_code >= 300:
                return _Resp(r.status_code, headers, b"")
            ct = headers.get("content-type", "").lower()
            if ct.startswith(_SKIP_CT):
                return _Resp(r.status_code, headers, b"", "skipped_content_type")
            cl = headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > MAX_BYTES:
                raise _TooLarge
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) > MAX_BYTES:
                    raise _TooLarge
            return _Resp(r.status_code, headers, bytes(buf))

    async def _robots_for(self, url: str, slot) -> Robots | None:
        """Robots policy for the URL's origin; None means 'unavailable, do not fetch now'."""
        origin = _origin(url)
        now = time.time()
        ent = self._robots.get(origin)
        if ent and ent[1] > now:
            return ent[0]
        p = self.root / "robots" / f"{_hash(origin)}.json"
        rec = None
        try:
            rec = json.loads(p.read_text())
            if rec.get("expires", 0) <= now:
                rec = None
        except (FileNotFoundError, ValueError):
            rec = None
        if rec is None:
            rec = await self._fetch_robots(origin, slot)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(rec))
            os.replace(tmp, p)
        mode = rec["mode"]
        robots = Robots(rec["body"]) if mode == "parsed" else Robots.allow_all() if mode == "allow_all" else None
        self._robots[origin] = (robots, rec["expires"])
        return robots

    async def _fetch_robots(self, origin: str, slot) -> dict:
        url = origin + "/robots.txt"
        await slot.wait(self.min_delay)
        code, body, err = None, "", None
        t0 = time.time()
        try:
            async with self.sem:
                t0 = time.time()
                try:
                    r = await asyncio.wait_for(self._client_for(url).get(url, follow_redirects=True), 60)
                except httpx.ConnectError as e:
                    if not await self._tls_fallback(url, e):
                        raise
                    r = await asyncio.wait_for(self._client_for(url).get(url, follow_redirects=True), 60)
            code = r.status_code
            body = r.content[:ROBOTS_MAX_BYTES].decode("utf-8", errors="replace")
        except (httpx.HTTPError, asyncio.TimeoutError, OSError, ValueError) as e:  # ValueError: httpx/urllib on a hostless URL
            err = f"{type(e).__name__}: {e}"[:300]
        finally:
            slot.mark()
        _log_request(url, "robots", code, err, t0, slot.last)
        now = time.time()
        if code is not None and 200 <= code < 300:
            mode, ttl = "parsed", ROBOTS_TTL
        elif code is not None and 400 <= code < 500 and code != 429:
            mode, ttl, body = "allow_all", ROBOTS_TTL, ""   # RFC 9309 2.3.1.3: unavailable -> allow
        elif err and err.split(":", 1)[0] in ROBOTS_NO_SERVER_ERRORS:
            mode, ttl, body = "allow_all", ROBOTS_FAIL_TTL, ""   # no server to ask: allow, re-check soon
        else:
            mode, ttl, body = "unavailable", ROBOTS_FAIL_TTL, ""  # 5xx / 429 / timeout -> disallow for now
        return {"origin": origin, "mode": mode, "http_status": code, "error": err, "body": body,
                "fetched_at": now_iso(), "expires": now + ttl}

    async def _render(self, url: str, slot, delay: float) -> tuple[str | None, str | None]:
        """Headless Chrome DOM dump (machine-wide pool, see render.py). Same site lock and delay."""
        await slot.wait(delay)
        t0 = time.time()
        try:
            out, err = await render.render(url, user_agent=USER_AGENT, lock_dir=self.locks.dir,
                                           timeout=RENDER_TIMEOUT)
        finally:
            slot.mark()
        _log_request(url, "render", None if err else 200, err, t0, slot.last)
        return out, err


def _gunzip(data: bytes) -> bytes:
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(data, 4 * MAX_BYTES)
    if d.unconsumed_tail:
        raise _TooLarge
    return out


def _extract(kind: str, resp: _Resp, base: str) -> tuple[str, list[dict], str | None]:
    ct = resp.headers.get("content-type")
    if kind == "pdf":
        text, links = extract.pdf_to_text_links(resp.body)
        return text, links, None
    raw = resp.rendered if resp.rendered is not None else extract.decode(resp.body, ct)
    if kind == "html":
        text, links = extract.html_to_text_links(raw, base)
    elif kind == "xml":
        text, links = extract.xml_to_text_links(raw, base)
    else:
        text, links = extract.clean_lines(raw), []
    return text, links, raw


def _check_type(page_type: str) -> None:
    if page_type not in PAGE_TYPES:
        raise ValueError(f"page_type must be one of {PAGE_TYPES}, got {page_type!r}")


def _blocked(url: str, page_type: str, inst_id: str | None) -> PageResult:
    log.info("refusing blocked domain: %s", url)
    return PageResult(url=url, requested_url=url, status="failed", page_type=page_type, inst_id=inst_id,
                      error="blocked_domain")


# ------------------------------------------------------------------ sync API

class _Runner:
    """A background event loop thread holding one Crawler, so sync callers reuse connections."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="bdfc-crawler", daemon=True)
        self.thread.start()
        self.crawler: Crawler | None = None

    def call(self, method: str, *args):
        async def go():
            if self.crawler is None or self.crawler.root != cache_root():
                if self.crawler is not None:
                    await self.crawler.aclose()
                self.crawler = Crawler(concurrency=8)
            return await getattr(self.crawler, method)(*args)
        return asyncio.run_coroutine_threadsafe(go(), self.loop).result()


_runner: _Runner | None = None
_runner_lock = threading.Lock()


def _get_runner() -> _Runner:
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = _Runner()
        return _runner


def fetch(url: str, page_type: str, inst_id: str | None = None, *, render: bool = False,
          force: bool = False, con: sqlite3.Connection | None = None) -> PageResult:
    """Fetch one page (or return its cached result). Thread-safe; blocks while the site is busy."""
    _check_type(page_type)
    raw = normalize_url(url)
    url = canon_key(url)
    if is_blocked(url):
        return _blocked(url, page_type, inst_id)
    con = con or _default_con()
    row = _lookup(con, url, raw)
    if row is not None and not force and _is_final(row):
        return _from_row(row)
    tk = hosts.check(url)
    if tk:
        return hosts.tripped_result(url, page_type, inst_id, tk)
    res = _get_runner().call("_download", url, page_type, render)
    res.inst_id = inst_id
    hosts.observe(res, inst_id, con)
    for attempt in range(LOCK_RETRIES):
        try:
            _record(con, res)
            break
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or attempt == LOCK_RETRIES - 1:
                raise
            time.sleep(2 ** attempt)
    return res


async def afetch(url: str, page_type: str, inst_id: str | None = None, *, render: bool = False,
                 force: bool = False, con: sqlite3.Connection | None = None) -> PageResult:
    """One-off async fetch. For many pages, keep one `Crawler` open instead."""
    async with Crawler(concurrency=4, con=con or _default_con()) as c:
        return await c.afetch(url, page_type, inst_id, render=render, force=force)


def robots_sitemaps(url: str) -> list[str]:
    """Sync: absolute `Sitemap:` URLs listed in the robots.txt of url's host."""
    return _get_runner().call("robots_sitemaps", url)


def backfill_challenges(con: sqlite3.Connection, dry_run: bool = False) -> int:
    """One-off: re-classify challenge pages stored as 'ok' before is_challenge existed.
    A 202 'ok' row is a challenge when its stored HTML has a marker, or (no HTML kept) its text is empty."""
    n = 0
    for row in con.execute("SELECT url, text_path FROM pages WHERE status='ok' AND http_status=202").fetchall():
        html = read_html(row["url"])
        text = read_text(row["url"]) or ""
        if (html and is_challenge(202, html.encode("utf-8", "replace"))) or (not html and len(text.strip()) < 50):
            n += 1
            if not dry_run:
                con.execute("UPDATE pages SET status='http_error', error='bot_challenge (HTTP 202)' WHERE url=?",
                            (row["url"],))
    return n
