"""Download the reference files (IPEDS, Universities Canada) once, politely, into data/work/raw/.

These are one-off downloads of public reference data, not crawl pages, so they don't go
through bdfc.crawler (whose page_type set is directory/profile/cv/homepage). We still
send the project User-Agent, honour robots.txt and its Crawl-delay, and cache on disk:
a file that is already present is never fetched again.
"""
from __future__ import annotations

import io
import time
import urllib.robotparser
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .. import paths

UA = "bdfc-census/0.1 (academic research crawler; respects robots.txt)"

# Pinned for a reproducible one-time snapshot (latest final releases available 2026-11-30).
HD_YEAR = 2024    # IPEDS Institutional Characteristics/Directory (has Carnegie 2025 columns)
C_YEAR = 2024     # IPEDS Completions by CIP (MD/DO programs -> has_med_school)
SIS_YEAR = 2023   # IPEDS HR: full-time instructional staff by rank (S2024_SIS not published yet)

IPEDS_BASE = "https://nces.ed.gov/ipeds/datacenter/data/"
UNIVCAN_URL = "https://univcan.ca/about-universities-canada/our-members/"

_last_hit: dict[str, float] = {}


def raw_dir(source: str) -> Path:
    d = paths.HOME / "data" / "work" / "raw" / source
    d.mkdir(parents=True, exist_ok=True)
    return d


def _polite_get(client: httpx.Client, url: str) -> httpx.Response:
    s = urlsplit(url)
    rp = urllib.robotparser.RobotFileParser()
    r = client.get(f"{s.scheme}://{s.netloc}/robots.txt")
    rp.parse(r.text.splitlines() if r.status_code == 200 else [])
    if not rp.can_fetch(UA, url):
        raise PermissionError(f"robots.txt disallows {url}")
    delay = max(1.0, float(rp.crawl_delay(UA) or 0))
    wait = _last_hit.get(s.netloc, 0) + delay - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    try:
        resp = client.get(url)
    finally:
        _last_hit[s.netloc] = time.monotonic()
    resp.raise_for_status()
    return resp


def _client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, timeout=120)


def ipeds_csv(table: str) -> Path:
    """Return the path of IPEDS table `table` (e.g. 'HD2024'), downloading + unzipping if absent.
    Prefers the revised file (`*_rv.csv`) when the zip has one."""
    d = raw_dir("ipeds")
    have = sorted(p for p in d.glob("*.csv") if p.stem.lower().removesuffix("_rv") == table.lower())
    if not have:
        with _client() as c:
            resp = _polite_get(c, IPEDS_BASE + table + ".zip")
        if "zip" not in resp.headers.get("content-type", ""):
            raise FileNotFoundError(f"IPEDS table {table} not published (got {resp.headers.get('content-type')})")
        with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
            for n in z.namelist():
                if n.lower().endswith(".csv") and "/" not in n:
                    (d / n).write_bytes(z.read(n))
        have = sorted(p for p in d.glob("*.csv") if p.stem.lower().removesuffix("_rv") == table.lower())
    rv = [p for p in have if p.stem.lower().endswith("_rv")]
    return (rv or have)[0]


def univcan_html() -> Path:
    p = raw_dir("univcan") / "our-members.html"
    if not p.exists():
        with _client() as c:
            p.write_bytes(_polite_get(c, UNIVCAN_URL).content)
    return p


# ROR data dump v2.16 (2026-11-19), Zenodo record 24378467. zenodo.org robots.txt disallows /api
# except /api/records/*/files, which is the only path used here (Crawl-delay 10 honoured).
ROR_URL = "https://zenodo.org/api/records/24378467/files/v2.16-2026-11-19-ror-data.zip/content"


def ror_csv() -> Path:
    d = raw_dir("ror")
    have = sorted(d.glob("*ror-data.csv"))
    if not have:
        z = d / "ror.zip"
        if not z.exists():
            with _client() as c:
                z.write_bytes(_polite_get(c, ROR_URL).content)
        with zipfile.ZipFile(z) as zf:
            for n in zf.namelist():
                if n.endswith("ror-data.csv") and "/" not in n:
                    (d / n).write_bytes(zf.read(n))
        have = sorted(d.glob("*ror-data.csv"))
    return have[-1]
