"""Fetch announcement pages for an institution, scan them, and queue per-person candidates."""
from __future__ import annotations

import json

from .. import crawler
import importlib

from ..keywords.names import name_score
from ..util import now_iso
from . import discover as D
from . import extract as X

kw = importlib.import_module("bdfc.keywords.scan")   # the module (the package re-exports a function named scan)
PAGE_TYPE = "news"      # needs 'news' in schema.sql's pages.page_type CHECK and crawler.PAGE_TYPES


def _candidate_exists(con, name: str, inst_id: str, url: str) -> bool:
    return con.execute("SELECT 1 FROM candidates WHERE source='keyword' AND listing_id IS NULL AND name=? AND inst_id=? "
                       "AND urls LIKE ?", (name, inst_id, f'%{url}%')).fetchone() is not None


def crawl_news(con, inst_id: str, budget: int = 30, page_type: str = PAGE_TYPE, urls: list[str] | None = None) -> dict:
    inst = con.execute("SELECT primary_domain FROM institutions WHERE inst_id=?", (inst_id,)).fetchone()
    stats = {"urls": 0, "pages_ok": 0, "people": 0, "with_hits": 0, "leads": 0, "candidates": 0}
    urls = urls if urls is not None else D.discover(con, inst_id, inst["primary_domain"], budget)
    stats["urls"] = len(urls)
    for u in urls:
        try:
            r = crawler.fetch(u, page_type, inst_id, con=con)
        except Exception:  # noqa: BLE001 - one bad URL must not kill a 80-institution run
            continue
        if not r.ok:
            continue
        text = r.text() or ""
        y = X.published_year(text)
        if y and y < D.MIN_YEAR:
            continue
        stats["pages_ok"] += 1
        try:
            kw.scan_page(con, r.requested_url)
        except Exception:  # noqa: BLE001 - FK/page_type problems must not stop the run
            pass
        for p in X.people(text):
            stats["people"] += 1
            # Weak hits alone (e.g. "KU" = University of Kansas on a Kansas page) don't make a news candidate.
            hits = [h for h in kw.scan(p.text) if h.strength == "strong"]
            lead = False
            if not hits:
                # A ranked person whose name matches the lexicon is a lead even without a degree line (resolved
                # later via ORCID/OpenAlex or their lab/CV page). The score itself is never stored.
                if not (p.rank and name_score(p.name) >= 0.5):
                    continue
                lead = True
            else:
                stats["with_hits"] += 1
            stats["leads"] += lead
            if _candidate_exists(con, p.name, inst_id, r.requested_url):
                continue
            note = {"news": {"title": X.article_title(text), "rank": p.rank, "department": p.department,
                             "degrees_text": p.degrees, "published": y, "kind": p.kind,
                             "hits": sorted({h[2] for h in hits})[:8]}}
            con.execute("INSERT INTO candidates(source, listing_id, name, inst_id, urls, source_note, created_at) "
                        "VALUES ('keyword', NULL, ?, ?, ?, ?, ?)",
                        (p.name, inst_id, json.dumps([r.requested_url]), json.dumps(note), now_iso()))
            stats["candidates"] += 1
    return stats
