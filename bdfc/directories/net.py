"""Thin facade over bdfc.crawler so the directories module has one place that does I/O.

Backends:
- default: `bdfc.crawler` (Agent 5): fetch / read_html / read_text / read_links.
- `BDFC_DEV_CRAWLER=1`: `_devcrawler` (robots-respecting, 1 req/s/domain, project UA) for
  development before the crawler lands. Never used in the real run.
- tests: `set_backend(fake)`.
"""
from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from typing import Callable

from ..util import domain_of, normalize_url


@dataclass
class Page:
    url: str                       # requested URL (normalized)
    final_url: str                 # after redirects
    status: str                    # 'ok','robots_disallowed','failed','http_error','not_text'
    http_status: int | None = None
    content_type: str | None = None
    html: str | None = None        # raw body; directory pages only
    error: str | None = None       # crawler error text, e.g. 'host_tripped: wall' (circuit breaker)
    _text: str | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


Backend = Callable[..., Page]
_backend: Backend | None = None
_text_reader: Callable[[str], str | None] | None = None
_links_reader: Callable[[str], list | None] | None = None


# ------------------------------------------------------------------ shard runner limits
# Process-wide network pace (pages/s, shared by every worker thread) and a per-thread deadline
# (the institution's wall cap). Both are off unless the shard runner sets them.
_pace_lock = threading.Lock()
_pace = {"rate": 0.0, "next": 0.0}
_tls = threading.local()


def set_max_rate(pages_per_s: float | None) -> None:
    with _pace_lock:
        _pace["rate"], _pace["next"] = float(pages_per_s or 0), 0.0


def _reserve() -> float:
    """Seconds to wait before the next network request so the process stays under max_rate."""
    with _pace_lock:
        r = _pace["rate"]
        if r <= 0:
            return 0.0
        now = time.monotonic()
        t = max(now, _pace["next"])
        _pace["next"] = t + 1.0 / r
        return t - now


def set_deadline(t: float | None) -> None:
    """Wall-clock (time.monotonic) deadline for this thread's institution; None clears it."""
    _tls.deadline = t


def past_deadline() -> bool:
    d = getattr(_tls, "deadline", None)
    return d is not None and time.monotonic() >= d


def _new_crawler(concurrency: int):
    """A Crawler whose network requests (not cache hits) obey the process-wide pace."""
    from bdfc.crawler import Crawler

    class _Paced(Crawler):
        async def _download(self, *a, **k):
            d = _reserve()
            if d > 0:
                await asyncio.sleep(d)
            return await super()._download(*a, **k)

    return _Paced(concurrency=concurrency)


def set_backend(fetch: Backend | None, read_text=None, read_links=None) -> None:
    global _backend, _text_reader, _links_reader
    _backend, _text_reader, _links_reader = fetch, read_text, read_links


def _to_page(r, page_type: str) -> Page:
    html = r.html
    if html is None and page_type == "directory" and r.ok:
        from bdfc import crawler

        html = crawler.read_html(r.requested_url)
    return Page(url=r.requested_url, final_url=r.url or r.requested_url, status=r.status,
                http_status=r.http_status, content_type=r.content_type, html=html, error=getattr(r, "error", None))


def tripped(p: Page) -> bool:
    """Skipped by the crawler's host circuit breaker (no request made, no pages row): retry after release."""
    return p.status == "failed" and (p.error or "").startswith("host_tripped")


async def astream(items, *, concurrency: int = 64, max_sites: int = 300):
    """Fetch (url, page_type, inst_id) items; yield Pages in completion order.
    Real crawler: Crawler.crawl (one worker per host, bounded memory). Test/dev backends: sequential."""
    if _backend is not None or os.environ.get("BDFC_DEV_CRAWLER") == "1":
        for url, pt, iid in items:
            if past_deadline():
                return
            try:
                yield get(url, pt, iid)
            except Exception as e:  # noqa: BLE001
                yield Page(url=normalize_url(url), final_url=url, status="failed", content_type=type(e).__name__)
        return
    bad: list[str] = []

    def valid(its):
        for it in its:   # a malformed URL ('http://doi.org:10.1214/...') would abort the crawler's feeder
            try:
                urlsplit(it[0]).port
            except ValueError:
                bad.append(it[0])
                continue
            yield it

    async with _new_crawler(concurrency) as c:
        async for r in c.crawl(valid(items), max_sites=max_sites):
            yield _to_page(r, r.page_type)
            if past_deadline():  # wall cap: the rest stays unfetched (profile_fetched=0) for the next run
                break
    for u in bad:
        yield Page(url=u, final_url=u, status="failed", content_type="invalid_url")


class Session:
    """Async fetching for one long-lived loop: a persistent Crawler (real) or the sync test/dev backend."""

    def __init__(self, concurrency: int = 64):
        self.concurrency = concurrency
        self.c = None

    async def __aenter__(self):
        if _backend is None and os.environ.get("BDFC_DEV_CRAWLER") != "1":
            self.c = _new_crawler(self.concurrency)
            await self.c.__aenter__()
        return self

    async def __aexit__(self, *exc):
        if self.c is not None:
            await self.c.__aexit__(*exc)

    async def get(self, url: str, page_type: str, inst_id: str | None = None, *, render: bool = False) -> Page:
        if self.c is None:
            return get(url, page_type, inst_id, render=render)
        # render is only asked after a plain 200 fetch gave no people: bypass the cache (force)
        r = await self.c.afetch(url, page_type, inst_id, render=render, force=render)
        return _to_page(r, page_type)


def get_many(items) -> list[Page]:
    """Fetch (url, page_type, inst_id) items concurrently (per-host serialized); results in input order."""
    import asyncio

    async def run():
        out = {}
        async for p in astream(items):
            out[p.url] = p
        return out

    got = asyncio.run(run())
    res = []
    for url, pt, iid in items:
        u = normalize_url(url)
        res.append(got.get(u) or Page(url=u, final_url=u, status="failed", content_type="missing_result"))
    return res


def _crawler_backend(url, page_type, inst_id=None, render=False) -> Page:
    from bdfc import crawler  # noqa: PLC0415

    # render=True is only asked after a plain fetch of the same URL gave no people, so it must bypass
    # the cache (force). The rendered body replaces the cached one, so a restart re-reads it as is.
    r = crawler.fetch(url, page_type, inst_id, render=render, force=render)
    html = r.html
    if html is None and page_type == "directory" and r.ok:
        html = crawler.read_html(r.requested_url)
    return Page(url=r.requested_url, final_url=r.url or r.requested_url, status=r.status,
                http_status=r.http_status, content_type=r.content_type, html=html, error=getattr(r, "error", None))


def robots_sitemaps(url: str) -> list[str]:
    if _backend is not None or os.environ.get("BDFC_DEV_CRAWLER") == "1":
        return []
    from bdfc import crawler

    try:
        return crawler.robots_sitemaps(url)
    except Exception:  # noqa: BLE001  robots unreachable: fall back to /sitemap.xml
        return []


def _resolve():
    if _backend is not None:
        return _backend, _text_reader, _links_reader
    if os.environ.get("BDFC_DEV_CRAWLER") == "1":
        from . import _devcrawler as d

        return d.fetch, d.read_text, None
    from bdfc import crawler

    return _crawler_backend, crawler.read_text, getattr(crawler, "read_links", None)


def get(url: str, page_type: str, inst_id: str | None = None, *, render: bool = False) -> Page:
    fetch, _, _ = _resolve()
    return fetch(url, page_type, inst_id, render=render)


def read_text(url: str) -> str | None:
    _, rt, _ = _resolve()
    return rt(url) if rt else None


def read_links(url: str) -> list | None:
    _, _, rl = _resolve()
    return rl(url) if rl else None


_MISS = object()
_CHALLENGE = re.compile(  # matched against lowercased text (no re.I: ~10x faster on 30 KB)
    r"(cf-challenge|challenge-platform|cf_chl_|just a moment\.\.\.|attention required! \| cloudflare|"
    r"_incapsula_resource|incapsula incident|px-captcha|perimeterx|captcha-delivery|datadome|"
    r"distil_r_captcha|are you a robot|verify you are (a )?human|checking your browser|"
    r"access denied</title>|request unsuccessful\. incapsula|akamai.{0,40}reference #|bot detection)")


def wall_reason(p: Page) -> str | None:
    """'http_403' / 'http_401' / 'http_429' / 'bot_challenge' when a site refuses us, else None.
    Such pages are never retried, rendered or fetched another way (SPEC criterion 19)."""
    if p.http_status in (401, 403, 429):
        return f"http_{p.http_status}"
    if not p.html:
        return None
    w = p.__dict__.get("_wall", _MISS)       # memo: called several times per page
    if w is _MISS:
        w = p.__dict__["_wall"] = "bot_challenge" if _CHALLENGE.search(p.html[:30000].lower()) else None
    return w


_render_off = {"on": False}


def set_no_render(off: bool) -> None:
    """Full run: never start Chrome; JS-built directories are marked status 'needs_render' instead and
    rendered later, one at a time, by `bdfc crawl --render-pass`."""
    _render_off["on"] = bool(off)


def render_deferred() -> bool:
    return _render_off["on"]


def may_render(p: Page) -> bool:
    """Only a plain 200 page whose content is built by JavaScript may be rendered."""
    return p.ok and p.http_status in (200, None) and wall_reason(p) is None


BLOCKED = ("linkedin.com", "facebook.com", "x.com", "twitter.com", "instagram.com", "scholar.google.com")


def is_blocked(url: str) -> bool:
    d = domain_of(url)
    return any(d == b or d.endswith("." + b) for b in BLOCKED)
