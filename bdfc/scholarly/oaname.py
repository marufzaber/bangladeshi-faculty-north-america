"""Name-based discovery (heuristic #8): OpenAlex authors at in-scope US/CA institutions whose NAME is in the
Bangladeshi lexicon but who have no (real) Bangladeshi affiliation, so no structured source flags them.

Narrow set: surname term of weight >= 0.8 in name_lexicon.csv AND at least one other name token of weight >= 0.8,
works_count >= 5, a paper in 2023 or later (counts_by_year), last-known institution in our list.
Names are used only to pick WHOM to look at; they're never stored as evidence or scored into the DB. Evidence must come
from a fetched profile/homepage/ORCID, so these candidates stay gate-deferred until a page with a Bangladesh keyword
hit is cached (see gate.py).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone

from ..keywords.names import lexicon
from ..util import now_iso
from . import openalex as OA
from .client import ApiClient
from .dbutil import write_batches
from .instmatch import InstitutionMatcher
from .names import name_parts

MIN_W = 0.8
FIELDS = "id,display_name,orcid,works_count,affiliations,last_known_institutions,counts_by_year"
SOURCE = "openalex_name"


def surname_terms(min_w: float = MIN_W) -> list[str]:
    import csv
    from .. import paths
    with open(paths.REF_DIR / "name_lexicon.csv", newline="", encoding="utf-8") as f:
        return sorted({r["name"].lower() for r in csv.DictReader(f)
                       if r["part"] == "surname" and float(r["weight"]) >= min_w and re.fullmatch(r"[A-Za-z]{3,}", r["name"])})


_NOT_QUE = {"antique", "boutique", "critique", "mystique", "statique", "pratique", "technique", "unique", "physique"}
_QUE_SEEDS = ["ishtiaque", "ishtiyaque", "ishtiak", "ashique", "rafique", "shafique", "tawfique", "tofique", "asique", "nasique",
              "mushfique", "mustafique", "zafique", "shafiqe"]
PATTERN_W = 0.85


def pattern_weight(tok: str) -> float:
    """Bangladeshi transliteration patterns as name signals (beyond the word list): -que/-ique endings
    (Ishtiaque, Rafique, Shafique, Tawfique), -uzzaman/-unnesa, -ul/-ur compounds, Mst/Mosammat/Mohd."""
    from ..keywords.names import _suffix_weight
    t = tok.lower().replace("'", "")
    w = _suffix_weight(t)                                       # -uzzaman, -unnesa, -ul, -ur, -uddin, ...
    if t.endswith("que") and len(t) >= 6 and t not in _NOT_QUE and re.search(r"(iaque|iyaque|fique|shique|sique|tique|mique)$", t):
        w = max(w, PATTERN_W)
    if t in ("mst", "mosammat", "mosa", "mohd"):
        w = max(w, 0.9)
    return w


def token_weight(tok: str) -> float:
    lex = lexicon()
    t = tok.lower()
    return max(lex.get(t, 0.0), lex.get(t.replace("'", ""), 0.0), pattern_weight(t))


def name_qualifies(name: str, min_w: float = MIN_W) -> bool:
    """Narrow set. Either (A) the last token and another token have weight >= min_w, or (B) a token of weight >= 0.7, a second token of
    weight >= 0.3 and a noisy-or score >= 0.85 ("Ishtiyaque Ahmad": 0.85 + 0.3 -> 0.895; "Habibur Rahman":
    0.7 + 0.6 -> 0.88). Names select whom to look at; they are never evidence."""
    toks = [t for t in re.findall(r"[A-Za-z']+", name or "") if t.lower() not in ("dr", "prof", "phd", "jr", "sr") and len(t) > 1]
    if len(toks) < 2:
        return False
    w = [token_weight(t) for t in toks]
    if w[-1] >= min_w and any(x >= min_w for x in w[:-1]):
        return True
    top = sorted(w, reverse=True)
    miss = 1.0
    for x in w:
        miss *= 1.0 - min(x, 0.99)
    # both a strong token and a second token with some signal: "Ishtiyaque Ahmad", "Habibur Rahman"; not "John Hossain"
    return top[0] >= 0.7 and top[1] >= 0.3 and (1.0 - miss) >= 0.85


def search_terms(include_given: bool = True, min_w: float = MIN_W) -> list[str]:
    """OpenAlex display_name.search terms: hi-weight surnames, plus hi-weight given names and -que seeds."""
    import csv
    from .. import paths
    out = set(surname_terms(min_w))
    if include_given:
        with open(paths.REF_DIR / "name_lexicon.csv", newline="", encoding="utf-8") as f:
            out |= {r["name"].lower() for r in csv.DictReader(f)
                    if r["part"] == "given" and float(r["weight"]) >= min_w and re.fullmatch(r"[A-Za-z]{4,}", r["name"])}
        out |= set(_QUE_SEEDS)
    return sorted(out)


def recent(author: dict, since: int = 2023) -> bool:
    return any((y.get("year") or 0) >= since and (y.get("works_count") or 0) > 0 for y in author.get("counts_by_year") or [])


def iter_candidates(c: ApiClient, batch: int = 100, limit_pages: int | None = None, min_w: float = MIN_W):
    """Surname batches first (same batches as the first run: their pages are cached), then given-name / -que seed batches."""
    sur = surname_terms(MIN_W)                   # the narrow batches first: their pages are cached
    rest = [t for t in search_terms(min_w=MIN_W) if t not in set(sur)]
    if min_w < MIN_W:                            # wider set: extra surname / given-name terms, appended after the cached ones
        have = set(sur) | set(rest)
        rest += [t for t in surname_terms(min_w) + search_terms(min_w=min_w) if t not in have and not have.add(t)]
    for terms in ([sur[i:i + batch] for i in range(0, len(sur), batch)] + [rest[i:i + batch] for i in range(0, len(rest), batch)]):
        flt = "last_known_institutions.country_code:US|CA,works_count:>4,display_name.search:" + "|".join(terms)
        yield from OA._pages(c, "authors", {"filter": flt, "select": FIELDS}, limit_pages and limit_pages * OA.PER_PAGE)


def build_row(a: dict, imap, discovery: str = "name lexicon (selection only, not evidence)", extra: dict | None = None):
    """-> (row tuple | None, reason). Matches the author's last-known US/CA institution to ours."""
    iid = how = cur = None
    for i in a.get("last_known_institutions") or []:
        if i.get("country_code") in ("US", "CA"):
            iid, how = imap.match(OA.short_id(i["id"]))
            if iid:
                cur = i
                break
    if not iid:
        return None, "no_inst"
    note = {"source": SOURCE, "openalex_author": a["id"], "evidence_url": a["id"], "orcid": a.get("orcid"),
            "works_count": a.get("works_count"), "discovery": discovery,
            "current": {"openalex_id": OA.short_id(cur["id"]), "name": cur.get("display_name"), "matched_by": how},
            "record_text": OA.record_text(a)} | (extra or {})
    return (a["display_name"], iid, OA.short_id(a["id"]), json.dumps(note), json.dumps([a["orcid"]] if a.get("orcid") else []),
            now_iso()), None


def harvest(con: sqlite3.Connection, c: ApiClient | None = None, *, limit: int | None = None, count_only: bool = False,
            reserve: int = 100, min_w: float = MIN_W) -> dict:
    c = c or OA.client()
    if c.min_remaining is None:
        c.min_remaining = reserve          # keep credits for re-gate / re-home; resumable via the page cache
    imap = OA.OpenAlexInstMap(c, InstitutionMatcher(con))
    st = {"seen": 0, "name_ok": 0, "has_bd_affiliation": 0, "not_recent": 0, "no_inst": 0, "already": 0, "inserted": 0}
    existing_oa = {r[0] for r in con.execute("SELECT openalex_id FROM candidates WHERE openalex_id IS NOT NULL")}
    buf: list[dict] = []

    def flush():
        imap.prefetch({OA.short_id(i["id"]) for a in buf for i in a.get("last_known_institutions") or [] if i.get("country_code") in ("US", "CA")})
        rows = []
        for a in buf:
            iid = how = cur = None
            for i in a.get("last_known_institutions") or []:
                if i.get("country_code") in ("US", "CA"):
                    iid, how = imap.match(OA.short_id(i["id"]))
                    if iid:
                        cur = i
                        break
            if not iid:
                st["no_inst"] += 1
                continue
            oid = OA.short_id(a["id"])
            if count_only:
                st["inserted"] += 1
                continue
            urls = [a["orcid"]] if a.get("orcid") else []
            note = {"source": SOURCE, "openalex_author": a["id"], "evidence_url": a["id"], "orcid": a.get("orcid"),
                    "works_count": a.get("works_count"), "discovery": "name lexicon (selection only, not evidence)",
                    "current": {"openalex_id": OA.short_id(cur["id"]), "name": cur.get("display_name"), "matched_by": how},
                    "record_text": OA.record_text(a)}
            rows.append((a["display_name"], iid, oid, json.dumps(note), json.dumps(urls), now_iso()))
        if rows:
            before = con.total_changes
            write_batches(con, "INSERT OR IGNORE INTO candidates(source,name,inst_id,openalex_id,source_note,urls,created_at)"
                               f" VALUES('{SOURCE}',?,?,?,?,?,?)", rows)
            st["inserted"] += con.total_changes - before
            st["already"] += len(rows) - (con.total_changes - before)
        buf.clear()

    seen_ids: set[str] = set()
    from .client import BudgetExhausted
    try:
        _loop(c, st, seen_ids, existing_oa, buf, flush, limit, min_w)
    except (BudgetExhausted, LookupError):          # LookupError: offline run reached an uncached page
        st["budget_stopped"] = True
    c.min_remaining = reserve // 2                  # the last flush may still need institution lookups
    try:
        flush()
    except (BudgetExhausted, LookupError):
        st["budget_stopped"] = True
    if not count_only:
        st["profile_urls_attached"] = attach_profiles(con)
    st["live_calls"], st["cache_hits"] = c.live_calls, c.cache_hits
    return st


def _loop(c, st, seen_ids, existing_oa, buf, flush, limit, min_w=MIN_W):
    for a in iter_candidates(c, min_w=min_w):
        oid = OA.short_id(a["id"])
        if oid in seen_ids:                     # an author can match several surname batches
            continue
        seen_ids.add(oid)
        st["seen"] += 1
        if OA.bd_affiliations(a) and oid not in existing_oa:
            st["has_bd_affiliation"] += 1          # BD evidence beats the name filter: the main harvest takes these
            continue
        if not name_qualifies(a["display_name"], min_w):
            continue
        st["name_ok"] += 1
        if oid in existing_oa:
            st["already"] += 1
            continue
        if not recent(a):
            st["not_recent"] += 1
            continue
        buf.append(a)
        if len(buf) >= 200:
            flush()
        if limit and st["seen"] >= limit:
            break


def attach_profiles(con: sqlite3.Connection) -> int:
    """Add the matching faculty-listing profile URL (same institution, compatible name) to each pending candidate's
    urls, so the crawler's fetched+scanned profile can release it through the gate. Idempotent."""
    from .gate import _listings, _match_in
    rows = con.execute("SELECT cand_id, name, inst_id, urls, source_note FROM candidates WHERE source=? AND status='pending'",
                       (SOURCE,)).fetchall()
    by_inst = _listings(con, [r["inst_id"] for r in rows])
    pu = {r[0]: r[1] for r in con.execute("SELECT listing_id, profile_url FROM listings WHERE profile_url IS NOT NULL AND inst_id IN"
                                           f" ({','.join('?' * len({r['inst_id'] for r in rows})) or 'NULL'})",
                                           list({r["inst_id"] for r in rows}))}
    updates = []
    for r in rows:
        alts = [r["name"]]
        lid = _match_in(by_inst.get(r["inst_id"], []), alts)
        url = pu.get(lid) if lid else None
        urls = json.loads(r["urls"] or "[]")
        if url and url not in urls:
            updates.append((json.dumps(urls + [url]), r["cand_id"]))
    write_batches(con, "UPDATE candidates SET urls=? WHERE cand_id=?", updates)
    return len(updates)


def attach_seed_evidence(con: sqlite3.Connection) -> int:
    """Pending openalex_name candidates that are the same person (name + institution) as a row of data/seed/self.csv: that row
    carries real Bangladesh evidence (a catalog / profile page + the quoted degree). Record it as source_note.seed_evidence and
    put the page in `urls`, so the gate clears the candidate and the verifier fetches that page. Idempotent."""
    import csv
    from collections import defaultdict
    from .. import paths
    from .names import same_person_name
    try:
        with open(paths.SEED_DIR / "self.csv", newline="", encoding="utf-8") as f:
            seeds = [r for r in csv.DictReader(f) if (r.get("source_url") or "").startswith("http") and (r.get("origin_basis") or "").strip()]
    except OSError:
        return 0
    by_name = {}
    for iid, nm in con.execute("SELECT inst_id, name FROM institutions"):
        by_name.setdefault(nm.lower(), iid)
    by_inst: dict[str, list] = defaultdict(list)
    for r in seeds:
        iid = r.get("inst_id") or by_name.get((r.get("institution") or "").lower())
        if iid:
            by_inst[iid].append(r)
    rows = []
    for cid, name, iid, note, urls in con.execute(
            "SELECT cand_id, name, inst_id, source_note, urls FROM candidates WHERE source='openalex_name' AND status='pending'"):
        for r in by_inst.get(iid, ()):
            if same_person_name(name, r["name"]):
                n = json.loads(note or "{}")
                if n.get("seed_evidence"):
                    break
                n["seed_evidence"] = {"source_url": r["source_url"], "origin_basis": r["origin_basis"], "notes": (r.get("notes") or "")[:300]}
                u = json.loads(urls or "[]")
                if r["source_url"] not in u:
                    u.append(r["source_url"])
                rows.append((json.dumps(n), json.dumps(u), cid))
                break
    write_batches(con, "UPDATE candidates SET source_note=?, urls=? WHERE cand_id=?", rows)
    return len(rows)
