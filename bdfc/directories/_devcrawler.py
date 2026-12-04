"""DEV ONLY: minimal polite fetcher used before Agent 5's crawler lands (BDFC_DEV_CRAWLER=1).

Respects robots.txt (our UA and *), waits max(1s, Crawl-delay) per domain, sends the project UA,
refuses social/Scholar domains, caches raw bodies on disk so nothing is fetched twice.
Not used by the real run: everything goes through bdfc.crawler there.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
import urllib.robotparser
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from ..util import normalize_url
from .net import Page, is_blocked

UA = "bdfc-census/0.1 (academic research crawler; respects robots.txt)"
CACHE = Path(os.environ.get("BDFC_DEV_CACHE", "/home/isomux/bdfc-devcache"))
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
_last: dict[str, float] = {}
_client = None


def _cli():
    global _client
    if _client is None:
        _client = httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, timeout=30)
    return _client


def _key(url):
    return CACHE / hashlib.sha1(url.encode()).hexdigest()


def _wait(host, delay):
    dt = time.monotonic() - _last.get(host, 0)
    if dt < delay:
        time.sleep(delay - dt)
    _last[host] = time.monotonic()


def _rp(scheme, host):
    if host not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            _wait(host, 1.0)
            r = _cli().get(f"{scheme}://{host}/robots.txt")
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except httpx.HTTPError:
            rp.parse([])
        _robots[host] = rp
    return _robots[host]


def _render(url: str) -> str | None:
    import subprocess

    try:
        r = subprocess.run(["/usr/bin/google-chrome", "--headless=new", "--disable-gpu", "--no-sandbox",
                            f"--user-agent={UA}", "--virtual-time-budget=8000", "--dump-dom", url],
                           capture_output=True, timeout=90, cwd="/tmp")
        return r.stdout.decode("utf-8", "replace") or None
    except (subprocess.SubprocessError, OSError):
        return None


def fetch(url, page_type, inst_id=None, render=False) -> Page:
    url = normalize_url(url)
    if render:
        base = fetch(url, page_type, inst_id)  # robots check + delay bookkeeping
        if not base.ok:
            return base
        k = _key(url + "#render")
        if k.with_suffix(".gz").exists():
            return Page(url=url, final_url=base.final_url, status="ok", http_status=200,
                        content_type="text/html", html=gzip.decompress(k.with_suffix(".gz").read_bytes()).decode())
        s = urlsplit(url)
        _wait(s.hostname, 1.0)
        body = _render(url)
        if body:
            k.with_suffix(".gz").write_bytes(gzip.compress(body.encode()))
        return Page(url=url, final_url=base.final_url, status="ok" if body else "failed", http_status=200,
                    content_type="text/html", html=body)
    k = _key(url)
    if k.with_suffix(".json").exists():
        meta = json.loads(k.with_suffix(".json").read_text())
        body = gzip.decompress(k.with_suffix(".gz").read_bytes()).decode() if k.with_suffix(".gz").exists() else None
        return Page(**meta, html=body)
    CACHE.mkdir(parents=True, exist_ok=True)
    s = urlsplit(url)
    meta = dict(url=url, final_url=url, status="failed", http_status=None, content_type=None)
    body = None
    if is_blocked(url):
        meta["status"] = "robots_disallowed"
    else:
        rp = _rp(s.scheme, s.hostname)
        if not (rp.can_fetch(UA, url) and rp.can_fetch("*", url)):
            meta["status"] = "robots_disallowed"
        else:
            _wait(s.hostname, max(1.0, float(rp.crawl_delay(UA) or rp.crawl_delay("*") or 0)))
            try:
                r = _cli().get(url)
                meta.update(final_url=str(r.url), http_status=r.status_code,
                            content_type=r.headers.get("content-type"))
                ct = (meta["content_type"] or "").lower()
                if r.status_code >= 400:
                    meta["status"] = "http_error"
                elif "html" in ct or "xml" in ct or "text" in ct:
                    meta["status"] = "ok"
                    body = r.text
                else:
                    meta["status"] = "not_text"
            except httpx.HTTPError as e:
                meta["status"] = "failed"
                meta["content_type"] = type(e).__name__
    k.with_suffix(".json").write_text(json.dumps(meta))
    if body is not None:
        k.with_suffix(".gz").write_bytes(gzip.compress(body.encode()))
    return Page(**meta, html=body)


def read_text(url):
    p = fetch(url, "profile")
    if not p.html:
        return None
    from selectolax.parser import HTMLParser

    t = HTMLParser(p.html)
    for n in t.css("script,style,noscript"):
        n.decompose()
    return t.body.text(separator="\n") if t.body else None
