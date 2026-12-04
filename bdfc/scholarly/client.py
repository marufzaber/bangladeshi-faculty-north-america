"""Cached, rate-limited JSON client for the OpenAlex and ORCID public APIs.

These two APIs are the only HTTP that bypasses bdfc.crawler (INTERFACES ground rule 2).
Every raw response is stored gzip-compressed under cache/<api>/ so re-runs cost nothing.
No API key, no mailto/email is ever sent: only the project User-Agent.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx

from .. import paths

USER_AGENT = "bdfc-census/0.1 (academic research crawler; respects robots.txt)"
BLOCKED = ("linkedin.com", "facebook.com", "x.com", "twitter.com", "instagram.com", "scholar.google.com")


def cache_root() -> Path:
    return paths.CACHE_DIR


class BudgetExhausted(RuntimeError):
    """Raised before a live call when the remaining API credits are at or below `min_remaining`."""


class ApiClient:
    """GET JSON with an on-disk cache, a minimum interval between live calls, and 429/5xx retry."""

    def __init__(self, api: str, base: str, *, min_interval: float = 0.25, headers: dict | None = None,
                 transport: httpx.BaseTransport | None = None, offline: bool = False, max_retries: int = 5,
                 secret_params: dict | None = None):
        self.api, self.base = api, base.rstrip("/")
        self.min_interval, self.offline, self.max_retries = min_interval, offline, max_retries
        self.cache_dir = cache_root() / api
        self._http = httpx.Client(headers={"User-Agent": USER_AGENT, **(headers or {})}, timeout=60,
                                  follow_redirects=True, transport=transport)
        self._last = 0.0
        self._secret = {k: v for k, v in (secret_params or {}).items() if v}   # never cached, never logged
        self._hdr_secrets = [v.split()[-1] for k, v in (headers or {}).items() if k.lower() == "authorization"]
        self.rate_remaining: int | None = None     # last X-RateLimit-Remaining seen (OpenAlex credits)
        self.min_remaining: int | None = None      # stop live calls (BudgetExhausted) at or below this
        self.max_age_days: float | None = None     # ignore cache entries older than this (refresh a snapshot)
        self.live_calls = 0
        self.cache_hits = 0

    def url(self, path: str, params: dict | None = None) -> str:
        q = urlencode(sorted((params or {}).items()))
        return f"{self.base}/{path.lstrip('/')}" + (f"?{q}" if q else "")

    def _cache_path(self, url: str) -> Path:
        h = hashlib.sha1(url.encode()).hexdigest()
        return self.cache_dir / h[:2] / f"{h}.json.gz"

    def cached(self, path: str, params: dict | None = None) -> bool:
        return self._cache_path(self.url(path, params)).exists()

    def get(self, path: str, params: dict | None = None, *, trim=None) -> dict:
        """Return parsed JSON. `trim(obj) -> obj` shrinks the payload before caching (e.g. drop ORCID works)."""
        url = self.url(path, params)
        host = (urlsplit(url).hostname or "").lower()
        if any(host == b or host.endswith("." + b) for b in BLOCKED):
            raise ValueError(f"refusing blocked domain {host}")
        cp = self._cache_path(url)
        if cp.exists():
            with gzip.open(cp, "rt", encoding="utf-8") as f:
                blob = json.load(f)
            if self.max_age_days is None or self.offline or time.time() - blob.get("fetched_at", 0) <= self.max_age_days * 86400:
                self.cache_hits += 1
                return blob["body"]
        if self.offline:
            raise LookupError(f"not cached (offline): {url}")
        if self.min_remaining is not None and self.rate_remaining is not None and self.rate_remaining <= self.min_remaining:
            raise BudgetExhausted(f"rate_remaining {self.rate_remaining} <= {self.min_remaining}")
        body = self._fetch(url + (("&" if "?" in url else "?") + urlencode(self._secret) if self._secret else ""))
        if trim:
            body = trim(body)
        cp.parent.mkdir(parents=True, exist_ok=True)
        tmp = cp.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump({"url": url, "fetched_at": time.time(), "body": body}, f)
        tmp.replace(cp)
        return body

    def _fetch(self, url: str) -> dict:
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.live_calls += 1
            try:
                r = self._http.get(url)
            except httpx.TransportError:
                if attempt == self.max_retries:
                    raise
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == self.max_retries:
                    raise ApiError(r.status_code, self._redact(r.text[:300]))
                ra = r.headers.get("Retry-After")
                time.sleep(min(float(ra), 300) if ra and ra.replace(".", "").isdigit() else 2 ** (attempt + 1))
                continue
            rem = r.headers.get("x-ratelimit-remaining")
            if rem and rem.isdigit():
                self.rate_remaining = int(rem)
            if r.status_code >= 400:
                raise ApiError(r.status_code, self._redact(r.text[:300]))
            return r.json()
        raise RuntimeError("unreachable")

    def _redact(self, s: str) -> str:
        for v in [*self._secret.values(), *self._hdr_secrets]:
            s = s.replace(str(v), "***")
        return s


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
