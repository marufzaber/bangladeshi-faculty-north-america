"""robots.txt parsing and matching (RFC 9309), conservative for this project.

Policy (SPEC criterion 19): a path is allowed only if it is allowed by the group for our
user agent (if any) AND by the `*` group (if any). Crawl-delay = the larger of the two.
"""
from __future__ import annotations

import re
from functools import lru_cache
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

UA_TOKENS = ("bdfc-census", "bdfc")


@dataclass
class Group:
    rules: list[tuple[bool, str]] = field(default_factory=list)  # (allow, pattern)
    crawl_delay: float | None = None


def _norm(s: str) -> str:
    # Compare decoded forms so /a%20b and /a b match the same rule.
    try:
        return unquote(s, errors="strict")
    except UnicodeDecodeError:
        return s


@lru_cache(maxsize=4096)
def _pattern_regex(pat: str) -> re.Pattern:
    anchored = pat.endswith("$")
    if anchored:
        pat = pat[:-1]
    rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in _norm(pat))
    return re.compile(rx + ("$" if anchored else ""), re.S)


class Robots:
    """Parsed robots.txt. `Robots.allow_all()` / `Robots.disallow_all()` for status-derived policies."""

    def __init__(self, text: str = "", *, mode: str = "parsed"):
        self.mode = mode  # 'parsed' | 'allow_all' | 'disallow_all'
        self.ours: Group | None = None
        self.star: Group | None = None
        self.sitemaps: list[str] = []   # raw `Sitemap:` values (may be relative)
        if mode == "parsed":
            self._parse(text)

    @classmethod
    def allow_all(cls) -> "Robots":
        return cls(mode="allow_all")

    @classmethod
    def disallow_all(cls) -> "Robots":
        return cls(mode="disallow_all")

    def _parse(self, text: str) -> None:
        groups: list[tuple[list[str], Group]] = []
        agents: list[str] = []
        cur: Group | None = None
        last_was_agent = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, _, val = line.partition(":")
            key, val = key.strip().lower(), val.strip()
            if key == "sitemap":
                v = raw.strip().split(":", 1)[1].strip()  # keep '#' inside URLs
                if v and v not in self.sitemaps:
                    self.sitemaps.append(v)
                continue
            if key in ("user-agent", "useragent", "user agent"):
                if not last_was_agent:
                    agents, cur = [], Group()
                    groups.append((agents, cur))
                agents.append(val.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if cur is None:
                continue
            if key in ("allow", "disallow"):
                if val == "":
                    continue  # empty Disallow = allow everything; empty Allow = no-op
                cur.rules.append((key == "allow", val))
            elif key in ("crawl-delay", "crawldelay"):
                try:
                    d = float(val)
                    if d >= 0:
                        cur.crawl_delay = max(cur.crawl_delay or 0.0, d)
                except ValueError:
                    pass
        for ags, g in groups:
            for a in ags:
                if a == "*":
                    self.star = _merge(self.star, g)
                elif a in UA_TOKENS:
                    self.ours = _merge(self.ours, g)

    def allowed(self, url_or_path: str) -> bool:
        if self.mode != "parsed":
            return self.mode == "allow_all"
        s = urlsplit(url_or_path)
        path = (s.path or "/") + (f"?{s.query}" if s.query else "")
        if s.path == "/robots.txt":
            return True
        path = _norm(path)
        return all(_group_allows(g, path) for g in (self.ours, self.star) if g is not None)

    @property
    def crawl_delay(self) -> float | None:
        ds = [g.crawl_delay for g in (self.ours, self.star) if g is not None and g.crawl_delay is not None]
        return max(ds) if ds else None


def _merge(a: Group | None, b: Group) -> Group:
    if a is None:
        return Group(list(b.rules), b.crawl_delay)
    delays = [d for d in (a.crawl_delay, b.crawl_delay) if d is not None]
    return Group(a.rules + b.rules, max(delays) if delays else None)


def _group_allows(g: Group, path: str) -> bool:
    best_len, best_allow = -1, True
    for allow, pat in g.rules:
        if _pattern_regex(pat).match(path):
            n = len(pat)
            if n > best_len or (n == best_len and allow):
                best_len, best_allow = n, allow
    return best_allow
