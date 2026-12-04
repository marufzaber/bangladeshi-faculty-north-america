"""Re-scan cached pages whose stored hits include a weak abbreviation hit, after the abbreviation rules changed.
Reads only the page cache (no fetching) and writes in short transactions of <= BATCH rows (DB rule)."""
from __future__ import annotations

import json

from .. import db
from .scan import scan

BATCH = 500

SELECT_URLS = """
SELECT DISTINCT url FROM keyword_hits
WHERE kw_group='institution' AND strength='weak' AND matched GLOB '[A-Z][A-Z]*' AND matched NOT GLOB '* *'
ORDER BY url"""


def _read(url: str) -> str | None:
    from ..crawler import read_text
    return read_text(url)


def rescan_weak_abbrev(con, *, batch: int = BATCH, reader=_read, progress=None) -> dict:
    """Recompute keyword_hits/scanned.n_hits for every page with a weak abbreviation hit. Idempotent."""
    urls = [r[0] for r in con.execute(SELECT_URLS)]
    stats = {"pages": len(urls), "unreadable": 0, "now_zero": 0, "hits_before": 0, "hits_after": 0}
    pending: list[tuple[str, list]] = []
    rows = 0

    def flush():
        nonlocal pending, rows
        if not pending:
            return
        with db.tx(con):
            for url, hits in pending:
                con.execute("DELETE FROM keyword_hits WHERE url=?", (url,))
                con.executemany("INSERT INTO keyword_hits(url, kw_group, strength, term, matched, snippet) "
                                "VALUES (?,?,?,?,?,?)", [(url, *h) for h in hits])
                con.execute("UPDATE scanned SET n_hits=? WHERE url=?", (len(hits), url))
        pending, rows = [], 0

    for k, url in enumerate(urls):
        text = reader(url)
        if text is None:
            stats["unreadable"] += 1
            continue
        old = con.execute("SELECT count(*) FROM keyword_hits WHERE url=?", (url,)).fetchone()[0]
        hits = scan(text)
        stats["hits_before"] += old
        stats["hits_after"] += len(hits)
        stats["now_zero"] += not hits
        pending.append((url, hits))
        rows += len(hits) + old + 1
        if rows >= batch:
            flush()
        if progress and k % 2000 == 0:
            progress(k, len(urls), stats)
    flush()
    return stats


def candidates_with_zero_hits(con) -> dict:
    """Keyword candidates whose own pages (listing profile, candidate urls, directory page) now carry no hit and
    whose directory block (if any) has none either."""
    out = {"keyword_candidates": 0, "zero_hits": 0, "zero_ids": []}
    for c in con.execute("""SELECT c.cand_id, c.urls, c.source_note, l.profile_url FROM candidates c
                            LEFT JOIN listings l ON l.listing_id=c.listing_id WHERE c.source='keyword'"""):
        out["keyword_candidates"] += 1
        urls = set(json.loads(c["urls"] or "[]"))
        if c["profile_url"]:
            urls.add(c["profile_url"])
        block = None
        try:
            note = json.loads(c["source_note"] or "{}")
            if note.get("page"):
                urls.discard(note["page"])        # a directory page carries other people's hits
            block = note.get("block_text")
        except ValueError:
            pass
        n = sum(con.execute("SELECT count(*) FROM keyword_hits WHERE url=?", (u,)).fetchone()[0] for u in urls)
        if n == 0 and not (block and scan(block)):
            out["zero_hits"] += 1
            out["zero_ids"].append(c["cand_id"])
    return out
