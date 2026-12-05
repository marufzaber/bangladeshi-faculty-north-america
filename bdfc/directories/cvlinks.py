"""CV / vita / résumé follow-up for people whose own profile page we hold but who are not (yet) verified bd_origin.

For every candidate that is not verified `bd_origin`, take the candidate's fetched person pages (the listing's profile
URL, plus any `profile` page already among the candidate's urls), pick the CV / vita / résumé links on them (anchor text
or URL path contains cv, vita, vitae, resume, curriculum), fetch each ONE hop through the shared crawler (same robots,
UA, per-host rate limit; PDFs included) and keyword-scan it. A CV with a Bangladesh keyword hit is attached to the
candidate's `urls`; a candidate that was `verified`/`error` is set back to `pending` so the verifier reads the CV.
CVs without a hit are not attached (nothing for the verifier to learn); they stay cached and scanned.

`python -m bdfc.directories.cvlinks [--limit N] [--inst ID] [--dry-run] [--max-cvs-per-page 2]`
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import defaultdict
from urllib.parse import urlsplit

from .. import db
from . import net
from .parse import unwrap
from .profiles import _JUNK_LINK, _kw, _norm
from ..util import domain_of

_CV_TEXT = re.compile(r"\b(cv|c\.v\.?|curriculum[\s\-]+vit\w*|vitae?|r[ée]sum[ée]|resume)\b", re.I)
_CV_PATH = re.compile(r"(^|[/_\-.~])(cv|c\.v|vita|vitae|resume|r[ée]sum[ée]|curriculum[_\-]?vitae?)([/_\-.\d]|$)", re.I)
# career-services / HR / generic site pages are not a person's CV
_NOT_PERSON = re.compile(r"(career|jobs?|employment|human-?resources|/hr/|writing|template|sample|tips|workshop|"
                         r"apply|admission|recruit|handshake)", re.I)
_DOC_EXT = re.compile(r"\.(pdf|docx?|rtf|txt)$", re.I)


_GENERIC = {"people", "person", "faculty", "profile", "profiles", "staff", "directory", "about", "home", "index",
            "html", "php", "aspx", "www", "users", "user", "bio"}


def cv_links(links: list | None, profile_url: str, max_links: int = 2, name: str = "") -> list[str]:
    """CV links on a person's page. A page listing many CV links (a lab roster) is not one person's CV: those are
    kept only when the link text or URL repeats a name-like token of the profile URL; otherwise skipped."""
    from .discover import NON_ACADEMIC_HOST

    found: list[tuple[str, str]] = []
    for l in links or []:
        href, text = unwrap(l.get("href") or ""), (l.get("text") or "").strip()
        if not href.startswith("http") or _JUNK_LINK.search(text):
            continue
        try:
            sp = urlsplit(href)
            sp.port
        except ValueError:
            continue
        if net.is_blocked(href) or NON_ACADEMIC_HOST.match((sp.hostname or "").lower().removeprefix("www.")):
            continue
        if _norm(href) is None or _norm(href) == _norm(profile_url):
            continue
        if not (_CV_TEXT.search(text) or _CV_PATH.search(sp.path)):
            continue
        if _NOT_PERSON.search(sp.path) or _NOT_PERSON.search(text):
            continue
        found.append((_norm(href), text))
    uniq = list(dict.fromkeys(found))
    if len(uniq) > max_links:
        toks = [t for t in re.split(r"[^a-z]+", (urlsplit(profile_url).path + " " + name).lower())
                if len(t) >= 3 and t not in _GENERIC]
        uniq = [(h, t) for h, t in uniq if any(k in h.lower() or k in t.lower() for k in toks)]
    return [h for h, _ in uniq[:max_links]]


def _targets(con, inst: str | None = None, limit: int | None = None):
    """(cand_id, name, inst_id, status, urls[list], [profile page urls]) for non-bd_origin candidates with a fetched
    person page that has a links file."""
    q = """SELECT c.cand_id, c.name, c.inst_id, c.status, c.urls, l.profile_url
           FROM candidates c LEFT JOIN listings l ON l.listing_id = c.listing_id
           LEFT JOIN verifications v ON v.cand_id = c.cand_id
           WHERE coalesce(v.verdict, '') != 'bd_origin'""" + (" AND c.inst_id = ?" if inst else "")
    rows = con.execute(q, (inst,) if inst else ()).fetchall()
    cand_pages: dict[int, list[str]] = {}
    want: set[str] = set()
    for r in rows:
        urls = json.loads(r["urls"] or "[]")
        cp = [u for u in [r["profile_url"], *urls] if u and not u.startswith("https://orcid.org")]
        cand_pages[r["cand_id"]] = cp
        want.update(cp)
    ok: set[str] = set()
    want_l = sorted(want)
    for i in range(0, len(want_l), 500):
        chunk = want_l[i:i + 500]
        for (u,) in con.execute("SELECT url FROM pages WHERE status='ok' AND links_path IS NOT NULL AND "
                                f"page_type IN ('profile','homepage') AND url IN ({','.join('?' * len(chunk))})", chunk):
            ok.add(u)
    out = []
    for r in rows:
        pp = [u for u in dict.fromkeys(cand_pages[r["cand_id"]]) if u in ok]
        if pp:
            out.append((r["cand_id"], r["name"], r["inst_id"], r["status"], json.loads(r["urls"] or "[]"), pp))
        if limit and len(out) >= limit:
            break
    return out


def attach(con, cand_id: int, new_urls: list[str]) -> bool:
    """Merge URLs into candidates.urls; verified/error candidates go back to pending. True if newly set pending."""
    row = con.execute("SELECT urls, status FROM candidates WHERE cand_id=?", (cand_id,)).fetchone()
    old = json.loads(row["urls"] or "[]")
    merged = old + [u for u in new_urls if u not in old]
    if merged == old:
        return False
    status = "pending" if row["status"] in ("verified", "error") else row["status"]
    with db.tx(con):
        con.execute("UPDATE candidates SET urls=?, status=? WHERE cand_id=?", (json.dumps(merged), status, cand_id))
    return status == "pending" and row["status"] != "pending"


async def _fetch_all(items) -> dict:
    out = {}
    async for p in net.astream(items):
        out[p.url] = p
    return out


def run(con, *, inst: str | None = None, limit: int | None = None, dry_run: bool = False, max_per_page: int = 2,
        kw=None) -> dict:
    kw = kw or _kw()
    st = defaultdict(int)
    tg = _targets(con, inst, limit)
    st["candidates"] = len(tg)
    plan: dict[str, list[int]] = defaultdict(list)       # cv url -> cand_ids
    cand_inst: dict[str, str | None] = {}
    for cand_id, name, inst_id, status, urls, pages in tg:
        found = []
        for pu in pages:
            found += cv_links(net.read_links(pu), pu, max_per_page, name)
        found = [u for u in dict.fromkeys(found) if u not in urls][:max_per_page]
        if found:
            st["candidates_with_cv_link"] += 1
        for u in found:
            plan[u].append(cand_id)
            cand_inst.setdefault(u, inst_id)
    st["cvs_found"] = len(plan)
    if dry_run or not plan:
        return dict(st)
    pages = asyncio.run(_fetch_all([(u, "cv", cand_inst[u]) for u in plan]))
    newly: set[int] = set()
    hit_cands: set[int] = set()
    for u, cands in plan.items():
        p = pages.get(u) or pages.get(_norm(u))
        if p is None:
            st["cv_not_returned"] += 1
            continue
        st[f"cv_{p.status}"] += 1
        if not p.ok:
            continue
        st["cvs_fetched"] += 1
        if kw.scan_page(con, p.url) > 0:
            st["cvs_with_bd_hits"] += 1
            for cid in cands:
                hit_cands.add(cid)
                if attach(con, cid, [p.url]):
                    newly.add(cid)
    st["candidates_with_bd_cv"] = len(hit_cands)
    st["candidates_newly_pending"] = len(newly)
    return dict(st)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m bdfc.directories.cvlinks")
    ap.add_argument("--inst")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-cvs-per-page", type=int, default=2)
    a = ap.parse_args(argv)
    con = db.connect()
    print(json.dumps(run(con, inst=a.inst, limit=a.limit, dry_run=a.dry_run, max_per_page=a.max_cvs_per_page)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
