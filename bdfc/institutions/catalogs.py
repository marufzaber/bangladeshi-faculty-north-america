"""Course-catalog faculty map -> data/ref/catalogs.csv (consumed by the directories --catalog pass).

For each institution (largest first) find the page(s) of its current course catalog that list the
faculty (Acalog "Faculty"/"Faculty and Administration", CourseLeaf /faculty/, SmartCatalog, a PDF
appendix, or a /catalog/**/faculty/ page on the main site).

Candidate catalog roots, cheapest first:
  1. links on the (cached or freshly fetched) homepage whose text says Catalog/Bulletin, any host
     (catches off-domain hosts such as <x>.smartcatalogiq.com or catalog.<other-domain>);
  2. catalog./catalogs./bulletin./bulletins. on the registrable domain, if DNS resolves.
From each root: links whose text names a faculty list, then a few well-known paths. A page counts
only if it looks like a faculty list (>= 10 "<degree>, <University...>" and >= 5 "Professor"
mentions; see looks_like_faculty_list). n_entries is what `bdfc.directories.parse.parse_catalog_text`
(the --catalog pass parser) gets from it; 0 there means the page needs a parser fix. Up to MAX_PER_INST validated URLs per institution are written
(e.g. undergraduate + graduate catalogs). Institutions with none get one row with kind 'none',
so a rerun skips them (resumable; delete the rows to retry).

All fetches go through bdfc.crawler (robots.txt, project UA, per-site pacing, cache) as page_type
'directory' with the inst_id, so the directories pass reuses the cache.
"""
from __future__ import annotations

import asyncio
import csv
import re
import socket
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .. import db, paths
from ..crawler.fetch import Crawler, read_html, read_links, read_text
from ..crawler.locks import registrable_domain
from ..util import now_iso
from .build import _weights

COLUMNS = ["inst_id", "catalog_faculty_url", "kind", "checked_at", "n_entries", "catalog_root"]
MIN_ENTRIES = 5
MAX_PER_INST = 3
MAX_ROOTS = 3
HOST_PREFIXES = ("catalog", "catalogs", "bulletin", "bulletins")
PATH_GUESSES = ("/faculty/", "/about/faculty/", "/general-information/faculty/")
BUDGET = 12  # fetches per institution
PDF_CATALOG = re.compile(r"(catalog|bulletin|faculty)", re.I)
SKIP_EXT = re.compile(r"\.(jpe?g|png|gif|svg|zip|docx?|xlsx?|pptx?|mp4|ics)$", re.I)
SECTION_TEXT = re.compile(r"(\b(undergraduate|graduate|current|academic)\s+(catalog|bulletin)|\b20\d\d\s*[-–/]\s*(20)?\d\d\b|"
                          r"\bpersonnel\b|\bdirectory\b|general information|\babout\b|administration|appendi|"
                          r"university (officers|faculty)|faculty (and|&) staff)", re.I)

CATALOG_TEXT = re.compile(r"^\W*((academic|university|undergraduate|graduate|course|current|online)\s+)?"
                          r"(catalogs?|catalogues?|bulletins?)(\s*(&|and)\s*\w+)?\W*$", re.I)
FACULTY_TEXT = re.compile(r"^\W*((the|university|full[- ]time|graduate|undergraduate|teaching|instructional|"
                          r"corps|academic)\s+)*(faculty|personnel|professeurs)"
                          r"(\s*(and|&|,)\s*(staff|administration|administrators|officers|emeriti|"
                          r"administrative officers|academic staff))*(\s+(listing|list|roster|directory|members))?\W*$",
                          re.I)


def csv_path() -> Path:
    return paths.REF_DIR / "catalogs.csv"


def kind_of(url: str, html: str | None) -> str:
    h = (urlsplit(url).hostname or "").lower()
    low = (html or "")[:200000].lower()
    if url.lower().split("?")[0].endswith(".pdf"):
        return "pdf"
    if "smartcatalogiq" in h or "smartcatalog" in low:
        return "smartcatalog"
    if "content.php" in url or "acalog" in low:
        return "acalog"
    if "courseleaf" in low:
        return "courseleaf"
    if "coursedog" in h or "coursedog" in low:
        return "coursedog"
    if h.split(".")[0] in HOST_PREFIXES:
        return "catalog-other"
    return "site"


def _links(url: str) -> list[tuple[str, str]]:
    out = []
    for l in read_links(url) or []:
        href = l.get("href") if isinstance(l, dict) else None
        if href:
            out.append((urljoin(url, href), (l.get("text") or "").strip()))
    return out


def _root_key(u: str) -> str:
    s = urlsplit(u)
    return (s.hostname or "").lower().removeprefix("www.") + s.path.rstrip("/")


async def _resolves(host: str) -> bool:
    try:
        await asyncio.get_running_loop().getaddrinfo(host, 443)
        return True
    except (OSError, socket.gaierror):
        return False


async def find(c: Crawler, inst: dict) -> list[dict]:
    iid = inst["inst_id"]
    get = lambda u: c.afetch(u, "directory", iid)
    roots: dict[str, str] = {}
    hp = await get(inst["homepage_url"])
    if hp.ok:
        for u, t in _links(hp.requested_url):
            if u.startswith("http") and (CATALOG_TEXT.match(t) or
                                         (urlsplit(u).hostname or "").split(".")[0] in HOST_PREFIXES):
                roots.setdefault(_root_key(u), u)
    reg = registrable_domain(inst["primary_domain"])
    for p in HOST_PREFIXES:
        h = f"{p}.{reg}"
        if not any(k.startswith(h) for k in roots) and await _resolves(h):
            roots.setdefault(h, f"https://{h}/")

    found: dict[str, dict] = {}
    waf: set[str] = set()
    seen: set[str] = set()
    hosts = {urlsplit(u).hostname for u in roots.values()}
    queue: list[tuple[int, int, str, str]] = []   # (priority, order, url, root)
    order = 0

    def push(prio: int, u: str, root: str):
        nonlocal order
        u = u.split("#")[0]
        pdf = u.lower().split("?")[0].endswith(".pdf")
        if u not in seen and (urlsplit(u).hostname in hosts or (pdf and registrable_domain(urlsplit(u).hostname or "") ==
                                                                 registrable_domain(inst["primary_domain"]))) \
                and not SKIP_EXT.search(u.split("?")[0]):
            seen.add(u)
            order += 1
            queue.append((prio, order, u, root))

    for u in list(roots.values())[:MAX_ROOTS]:
        push(1, u, u)
        sp = urlsplit(u)
        for g in PATH_GUESSES:
            push(3, f"{sp.scheme}://{sp.netloc}{g}", u)
    budget = BUDGET
    while queue and budget > 0 and len(found) < MAX_PER_INST:
        queue.sort()
        prio, _, u, root = queue.pop(0)
        budget -= 1
        p = await get(u)
        if not p.ok:
            continue
        hosts.add(urlsplit(p.url).hostname)
        text = read_text(p.requested_url) or ""
        if p.http_status == 202 and not text:  # AWS WAF JavaScript challenge (Acalog): not readable, not bypassed
            waf.add(root)
            continue
        if looks_like_faculty_list(text):
            found[p.url] = {"inst_id": iid, "catalog_faculty_url": p.url,
                            "kind": kind_of(p.url, read_html(p.requested_url)),
                            "n_entries": len(_parse(text)), "catalog_root": root}
            continue
        if prio >= 3:
            continue
        for v, t in _links(p.requested_url):
            if not v.startswith("http"):
                continue
            if FACULTY_TEXT.match(t) or (t.lower().startswith("faculty") and v.lower().endswith(".pdf")):
                push(0, v, root)
            elif v.lower().split("?")[0].endswith(".pdf") and PDF_CATALOG.search(t + " " + v):
                push(2, v, root)   # whole-catalog or faculty PDF (hosts check is relaxed for PDFs below)
            elif SECTION_TEXT.search(t) and prio < 2:
                push(2, v, root)
    ts = now_iso()
    rows = sorted(found.values(), key=lambda f: -f["n_entries"])
    for f in rows:
        f["checked_at"] = ts
    if not rows and waf:
        return [{"inst_id": iid, "catalog_faculty_url": "", "kind": "blocked_waf", "checked_at": ts,
                 "n_entries": 0, "catalog_root": " ".join(sorted(waf))}]
    return rows or [{"inst_id": iid, "catalog_faculty_url": "", "kind": "none", "checked_at": ts,
                     "n_entries": 0, "catalog_root": " ".join(list(roots.values())[:MAX_ROOTS])}]


_DEGREE_AT = re.compile(r"\b(Ph\.?\s?D|Ed\.?\s?D|D\.?\s?M\.?\s?A|M\.?\s?F\.?\s?A|J\.?\s?D|M\.?\s?D|D\.?\s?N\.?\s?P|"
                        r"Psy\.?\s?D|M\.?\s?S|M\.?\s?A|M\.?\s?B\.?\s?A|D\.?\s?Phil)\.?,?\s*(\(?\d{4}\)?,?\s*)?"
                        r"[^\n.;]{0,60}?\b(University|College|Institute|School|Universit[eé])\b")
_DEGREE = re.compile(r"\b(Ph\.?\s?D|Ed\.?\s?D|D\.?\s?N\.?\s?P|M\.?\s?F\.?\s?A|Psy\.?\s?D|D\.?\s?M\.?\s?A|D\.?\s?Phil)\b\.?")
_PROF = re.compile(r"\b(Professor|Lecturer|Instructor|Professeur)", re.I)
MIN_DEGREE_HITS = 10


def looks_like_faculty_list(text: str) -> bool:
    """A faculty appendix prints many 'Ph.D., University of X' and many 'Professor' (a list of
    degree programs, which also says 'BS'/'MS', does not)."""
    prof = len(_PROF.findall(text))
    if len(_DEGREE_AT.findall(text)) >= MIN_DEGREE_HITS and prof >= MIN_ENTRIES:
        return True
    # 'Connelly, Lauren, PhD, Humanities Division, Associate Professor' (no university named)
    return len(_DEGREE.findall(text)) >= MIN_DEGREE_HITS and prof >= 15


def _parse(text: str):
    from ..directories.parse import parse_catalog_text
    return parse_catalog_text(text)


def ordered_institutions(con, only: set[str] | None = None) -> list[dict]:
    rows = [dict(r) for r in con.execute(
        "SELECT inst_id, tier, est_faculty, has_med_school, primary_domain, homepage_url FROM institutions")]
    w = _weights(rows)
    rows.sort(key=lambda r: (-w[r["inst_id"]], r["inst_id"]))
    return [r for r in rows if not only or r["inst_id"] in only]


async def run(con, out: Path | None = None, limit: int | None = None, parallel: int = 40,
              only: set[str] | None = None) -> int:
    out = Path(out or csv_path())
    done = set()
    if out.exists():
        with open(out, encoding="utf-8") as f:
            done = {r["inst_id"] for r in csv.DictReader(f)}
    busy = {r[0] for r in con.execute("SELECT inst_id FROM institutions WHERE crawl_status='in_progress'")}
    todo = [r for r in ordered_institutions(con, only) if r["inst_id"] not in done]
    # institutions the directories crawl is working on hold their site locks: do them last
    todo = ([r for r in todo if r["inst_id"] not in busy] + [r for r in todo if r["inst_id"] in busy])[:limit]
    new = not out.exists()
    f = open(out, "a", encoding="utf-8", newline="")
    w = csv.DictWriter(f, COLUMNS)
    if new:
        w.writeheader()
    sem = asyncio.Semaphore(parallel)
    n = 0
    async with Crawler(concurrency=24) as c:
        async def one(inst):
            nonlocal n
            async with sem:
                try:
                    rows = await find(c, inst)
                except Exception as e:  # noqa: BLE001 - one site must not stop the run
                    print(inst["inst_id"], "error", type(e).__name__, e, file=sys.stderr, flush=True)
                    return
            w.writerows(rows)
            f.flush()
            n += 1
            print(inst["inst_id"], rows[0]["kind"], rows[0]["n_entries"], rows[0]["catalog_faculty_url"], flush=True)
        await asyncio.gather(*(one(i) for i in todo))
    f.close()
    return n


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="bdfc-catalogs")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--parallel", type=int, default=40)
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--out")
    ap.add_argument("--redo-none", action="store_true", help="drop kind=none/blocked_waf rows from the CSV and recheck them")
    a = ap.parse_args(argv)
    con = db.connect()
    if a.redo_none:
        p = Path(a.out or csv_path())
        keep = [r for r in csv.DictReader(open(p, encoding="utf-8")) if r["kind"] not in ("none", "blocked_waf")]
        with open(p, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, COLUMNS)
            w.writeheader()
            w.writerows(keep)
    print(asyncio.run(run(con, a.out, a.limit, a.parallel, set(a.only or []) or None)), "institutions checked")


if __name__ == "__main__":
    main()
