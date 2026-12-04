"""One-off helper: find medical-school sites that live outside an institution's primary_domain.

For each institution with has_med_school=1 it fetches the homepage (robots.txt + project UA + >=1s per
host, via sources._polite_get) and, if no medicine link is there, one 'schools/colleges/academics'
page. It collects hosts of links whose text or URL mention medicine and that are not primary_domain,
a subdomain of it, or already in extra_domains. For institutions whose primary_domain is itself a
subdomain (indianapolis.iu.edu) it also DNS-probes medicine./med./som. on the parent domain.
The output is a candidate list for **manual review**. Curated results go into
ipeds.EXTRA_DOMAINS / canada.EXTRA_DOMAINS. build() never runs this.
"""
from __future__ import annotations

import json
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import host_domain
from .sources import _client, _polite_get

MED_RE = re.compile(r"\b(school|college|faculty|department)s? of (osteopathic )?medicine\b|\bmedical (school|college|center)\b"
                    r"|\bmedicine\b|\bhealth sciences?\b|\bfacult[eé] de m[eé]decine\b", re.I)
MED_HREF_RE = re.compile(r"(medicine|medical|/med\b|//med\.|//som\.|medschool|osteopath)", re.I)
HUB_RE = re.compile(r"\b(schools|colleges|academics|faculties|schools (and|&) colleges)\b", re.I)
PROBE = ("medicine", "med", "som")


def _under(host: str, dom: str) -> bool:
    return host == dom or host.endswith("." + dom)


def _links(html: str, base: str):
    for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
        href = urljoin(base, a["href"].strip())
        if href.startswith("http"):
            yield a.get_text(" ", strip=True)[:120], href


def sweep_one(r: dict) -> dict:
    dom = r["primary_domain"]
    have = [dom, *json.loads(r["extra_domains"] or "[]")]
    out = {"inst_id": r["inst_id"], "name": r["name"], "primary_domain": dom, "candidates": {}, "error": None}

    def collect(html, base):
        n = 0
        for text, href in _links(html, base):
            h = host_domain(href)
            if (MED_RE.search(text) or MED_HREF_RE.search(href)) and h and not any(_under(h, d) for d in have):
                out["candidates"].setdefault(h, []).append(f"{text} -> {href}"[:200])
            n += bool(MED_RE.search(text) or MED_HREF_RE.search(href))
        return n

    try:
        with _client() as c:
            resp = _polite_get(c, r["homepage_url"])
            html, base = resp.text, str(resp.url)
            if collect(html, base) == 0:
                hub = next((href for text, href in _links(html, base) if HUB_RE.search(text)), None)
                if hub:
                    resp = _polite_get(c, hub)
                    collect(resp.text, str(resp.url))
    except Exception as e:  # noqa: BLE001 - report and move on
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    labels = dom.split(".")
    if len(labels) > 2 and not dom.endswith((".edu.pr",)):
        parent = ".".join(labels[-2:])
        for p in PROBE:
            h = f"{p}.{parent}"
            try:
                socket.getaddrinfo(h, 443)
                out["candidates"].setdefault(h, []).append("dns-probe")
            except OSError:
                pass
    return out


def sweep(rows: list[dict], workers: int = 8) -> list[dict]:
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(sweep_one, rows))
