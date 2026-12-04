"""Which OpenAlex/ORCID candidates go to AI verification (Connsier's decisions, 2026-11-30, revised after pilot).

- ORCID: current title is a counted Professor title or blank.
- Wikidata: the employment/affiliation at the in-scope institution has no end date.
- openalex/wikidata/dblp (identity rule 2): a matching listing (rule a) passes first; otherwise, if ORCID
  (orcid_current_us_ca) lists current US/CA titles and all are non-faculty, reject. Rule 3 (re-homing to the
  institution of an ORCID Professor title) is applied to the rows beforehand by rehome.py.
- DBLP: the OpenAlex rules (a)/(b)/(c) below, at the institution of the DBLP primary affiliation.
- OpenAlex (one verification per person: duplicates point at their group's primary, see openalex.dedupe):
  (a) matches a crawled `tenure`/`rct`/`unknown`-title listing at the same institution (name or OpenAlex
      name alternative, surname + compatible initials; truncated given names like DePauw's "Nai Shifa"
      for "Naima Shifa" accepted), or
  (b) the institution's crawl is finished but not well covered: no_directory_found / blocked / failed, or
      done with `coverage=` in status_reason below 0.6, or a Canadian institution done without a coverage
      figure and with fewer than 300 in-scope (non-excluded) listings. (US done without a figure: covered.)
  (c) at a well-covered done institution: source_note.orcid_current_us_ca (from orcid-enrich) has a counted
      Professor title at the candidate's own institution.
  At a well-covered done institution only (a) and (c) apply. While the institution is pending / in_progress we
  defer (reason starts with "deferred"): the crawl may still find the person, unless the candidate already
  has a personal/faculty homepage in candidates.urls (fetched via --candidate-urls): then it passes now.
Candidates that don't pass stay `pending`. The last decision per candidate is kept in table
`scholarly_gate`; a rejection is appended to data/work/scholarly_gate.jsonl only when it changes.
Batch use (one pass of the verify queue): `decide_many(con)` -> {cand_id: (ok, reason)}.
"""
from __future__ import annotations

import functools
import json
import logging
import re
import sqlite3

from .. import paths
from .dbutil import write_batches
from ..util import now_iso
from .names import any_same, name_tokens, same_person_name  # noqa: F401 (re-exported)
from .orcid import faculty_role

log = logging.getLogger("bdfc.scholarly.gate")
MIN_COVERAGE = 0.6
UNSUCCESSFUL = ("no_directory_found", "blocked", "failed")
GATE_TABLE = """CREATE TABLE IF NOT EXISTS scholarly_gate (   -- last gate decision per candidate (module-owned)
  cand_id    INTEGER PRIMARY KEY REFERENCES candidates(cand_id),
  ok         INTEGER NOT NULL,
  reason     TEXT NOT NULL,
  updated_at TEXT NOT NULL)"""


def matching_listing(con: sqlite3.Connection, name: str, inst_id: str) -> int | None:
    return _match_in(_listings(con, [inst_id]).get(inst_id, []), name)


def _listings(con, inst_ids) -> dict[str, list[tuple[int, str]]]:
    """One query: tenure/rct listings of these institutions -> {inst_id: [(listing_id, name)]}."""
    out: dict[str, list[tuple[int, str]]] = {}
    ids = sorted({i for i in inst_ids if i})
    for k in range(0, len(ids), 500):
        chunk = ids[k:k + 500]
        for r in con.execute("SELECT inst_id, listing_id, name FROM listings WHERE title_class IN ('tenure','rct','unknown')"
                             f" AND inst_id IN ({','.join('?' * len(chunk))})", chunk):
            out.setdefault(r[0], _Listings()).append((r[1], r[2]))
    return out


@functools.lru_cache(maxsize=40_000)   # was 500k: ~145 MB resident for a 22% hit rate (Agent 7, memory pass)
def _surname_key(x: str) -> str | None:
    """Last token of the honorific-stripped name, or of the full core ("Md Hossain" has no given name left); pure, so cached:
    decide_many re-checks the same listing names for every candidate of an institution."""
    from .names import _core
    return (name_tokens(x) or _core(x) or [None])[-1]


class _Listings(list):
    """An institution's [(listing_id, name)] with a lazily built surname index, so decide_many looks at only the
    listings sharing a candidate's surname instead of scanning all of them per candidate."""
    _by_sur = None

    def by_surname(self) -> dict:
        if self._by_sur is None:
            d: dict = {}
            for pos, (lid, n) in enumerate(self):
                d.setdefault(_surname_key(n), []).append((pos, lid, n))
            self._by_sur = d
        return self._by_sur


def _match_in(rows, names) -> int | None:
    names = [names] if isinstance(names, str) else [n for n in names if n]
    surnames = {_surname_key(x) for x in names} - {None}
    if not surnames:
        return None
    if isinstance(rows, _Listings):
        by = rows.by_surname()
        # original listing order: the first matching listing wins
        cands = sorted((x for sn in surnames for x in by.get(sn, ())), key=lambda x: x[0])
        cands = [(lid, n) for _, lid, n in cands]
    else:
        cands = [(lid, n) for lid, n in rows if _surname_key(n) in surnames]
    for lid, n in cands:
        if any_same(names, [n], prefix_min=3):
            return lid
    return None


def coverage(status_reason: str | None) -> float | None:
    m = re.search(r"coverage=([0-9.]+)", status_reason or "")
    return float(m.group(1)) if m else None


_COLS = ("SELECT cand_id, source, name, inst_id, openalex_id, json_extract(source_note, '$.name_alternatives') AS alts,"
         " json_extract(source_note, '$.dup_primary_cand_id') AS dup_of,"
         " json_extract(source_note, '$.current.role') AS role,"
         " json_extract(source_note, '$.orcid_current_us_ca') AS orcid_cur,"
         " json_extract(source_note, '$.orcid_record_text') AS orcid_text,"
         " json_extract(source_note, '$.current_is_ongoing') AS wd_ongoing, urls,"
         " json_extract(source_note, '$.seed_evidence.source_url') AS seed_url,"
         " (SELECT 1 FROM verifications v WHERE v.cand_id = candidates.cand_id AND v.verdict = 'bd_origin') AS was_bd,"
         " json_extract(source_note, '$.inst_from') AS inst_from, json_extract(source_note, '$.inst_title') AS inst_title")
MIN_LISTINGS_NO_RATIO = 300
LISTINGS_CHUNK = 60        # institutions whose listings are in memory at once (decide_many)


def orcid_professor_here(c, matcher) -> str | None:
    """Rule (c): a counted Professor title in source_note.orcid_current_us_ca at the candidate's own institution
    (InstitutionMatcher.same_inst: match() as in bdfc/merge/export.py, plus a name check against
    that one institution). Returns the title or None."""
    for a in json.loads(c["orcid_cur"]) if c["orcid_cur"] else []:
        if not isinstance(a, dict) or faculty_role(a.get("role")) is not True:
            continue
        ror = a.get("org_id") if (a.get("org_id_source") or "").upper() == "ROR" else None
        if matcher.same_inst(c["inst_id"], ror=ror, name=a.get("org"), country=a.get("country")):
            return a["role"].strip()
    return None


STALE_YEARS = 5


def _fresh_role(a: dict, this_year: int | None = None) -> str | None:
    """An open-ended non-faculty ORCID entry started >= 5 years ago is likely stale (a 2019 PhD student who is
    faculty now and never updated ORCID): treat its title as blank."""
    from datetime import datetime, timezone
    this_year = this_year or datetime.now(timezone.utc).year
    role = a.get("role")
    if (faculty_role(role) is False and a.get("end") is None and a.get("start")
            and a["start"] <= this_year - STALE_YEARS):
        return None
    return role


_NOT_HOMEPAGE = ("orcid.org", "openalex.org", "wikidata.org", "wikipedia.org", "dblp.org", "linkedin.com",
                 "facebook.com", "x.com", "twitter.com", "instagram.com", "scholar.google.com", "doi.org")


def homepage_url(urls_json: str | None) -> str | None:
    """First candidate URL that is a personal/faculty page (not an ID record or a social/scholar profile)."""
    from urllib.parse import urlsplit
    for u in json.loads(urls_json or "[]"):
        host = (urlsplit(u).hostname or "").lower()
        if host and not any(host == d or host.endswith("." + d) for d in _NOT_HOMEPAGE):
            return u
    return None


def page_hit_cands(con: sqlite3.Connection, rows) -> set[int]:
    """cand_ids (openalex_name rows) with Bangladesh evidence in hand: a candidate URL whose cached page has a keyword hit, or a
    STRONG keyword hit in the person's own stored ORCID record text (Education/Employment lines fetched from ORCID, which
    is evidence of the person, not a name guess). The verifier still decides what the evidence means."""
    out: set[int] = set()
    todo = [r["cand_id"] for r in rows if r["source"] == "openalex_name"]
    for r in rows:
        if r["source"] != "openalex_name" or not r["urls"]:
            continue
        urls = [u for u in json.loads(r["urls"]) if "orcid.org" not in u and "openalex.org" not in u]
        if urls and con.execute(f"SELECT 1 FROM keyword_hits WHERE url IN ({','.join('?' * len(urls))}) LIMIT 1", urls).fetchone():
            out.add(r["cand_id"])
    rest = [i for i in todo if i not in out]
    if rest:
        from ..keywords.scan import scan
        for k in range(0, len(rest), 500):
            chunk = rest[k:k + 500]
            for cid, text in con.execute(
                    "SELECT cand_id, json_extract(source_note, '$.orcid_record_text') FROM candidates"
                    f" WHERE cand_id IN ({','.join('?' * len(chunk))}) AND json_extract(source_note, '$.orcid_record_text') IS NOT NULL",
                    chunk):
                if any(h.strength == "strong" for h in scan(text)):
                    out.add(cid)
    return out


_EMP_LINE = re.compile(r"^Employment: .*?\(([^()]*?)\)(?: \| [^|]*)?(?: \| ([0-9?]+)-([0-9]{4}|present))?$")


def foreign_only_employment(note_text: str | None, this_year: int | None = None) -> bool:
    """True when a stored ORCID record lists employment, every employment line names a country, none of them is US/CA (ever),
    and at least one is current: the ORCID owner works outside the US/Canada, so an ORCID/OpenAlex record alone cannot place
    this person at a US/CA institution (a namesake or a stale mapping)."""
    from datetime import datetime, timezone
    this_year = this_year or datetime.now(timezone.utc).year
    lines = [l for l in (note_text or "").splitlines() if l.startswith("Employment: ")]
    if not lines:
        return False
    current = False
    for l in lines:
        m = _EMP_LINE.match(l)
        if not m:
            return False
        cc = m.group(1).rsplit(",", 1)[-1].strip()
        if not re.fullmatch(r"[A-Z]{2}", cc) or cc in ("US", "CA"):
            return False
        end = m.group(3)
        if end is None or end == "present" or int(end) >= this_year - 1:
            current = True
    return current


_TOMB_FILES = ("namesake_removed.json", "foreign_only_removed.json")
_tomb_cache: dict = {}


def tombstones() -> tuple[set[str], set[str]]:
    """(openalex ids, orcids) of candidates removed as namesakes (the archives written by the removal passes). A harvest that
    re-creates such a row before its ORCID text is enriched must not get it verified again."""
    sig = tuple((p.stat().st_mtime_ns if p.exists() else 0) for p in (paths.HOME / "data" / "work" / f for f in _TOMB_FILES))
    if _tomb_cache.get("sig") != sig:
        oa: set[str] = set()
        orc: set[str] = set()
        for f in _TOMB_FILES:
            try:
                for c in json.loads((paths.HOME / "data" / "work" / f).read_text()).get("candidates", []):
                    if c.get("openalex_id"):
                        oa.add(c["openalex_id"])
                    if c.get("orcid"):
                        orc.add(c["orcid"].rsplit("/", 1)[-1])
            except (OSError, ValueError):
                continue
        _tomb_cache.update(sig=sig, val=(oa, orc))
    return _tomb_cache["val"]


def namesake_insts(con: sqlite3.Connection) -> set[str]:
    """US/CA institutions whose name is also (after normalizing case, hyphens and punctuation) the name or an alias of a
    Bangladeshi institution in data/ref/bd_institutions.csv / bd_schools.csv, e.g. East-West University (Chicago) vs East West
    University (Dhaka). OpenAlex and ORCID affiliation strings cannot tell the two apart, so a ROR/name match to such an
    institution proves nothing about a US/CA position."""
    import csv

    def norm(x: str) -> str:
        return re.sub(r"[^a-z]+", " ", (x or "").lower().replace("&", "and")).strip()
    bd: set[str] = set()
    for f in ("bd_institutions.csv", "bd_schools.csv"):
        try:
            with open(paths.REF_DIR / f, newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    bd |= {norm(a.lstrip("?")) for a in [r["canonical_name"]] + (r.get("aliases") or "").split("|") if a.strip()}
        except OSError:
            log.warning("namesake check: cannot read %s", f)
    bd.discard("")
    return {iid for iid, name in con.execute("SELECT inst_id, name FROM institutions")
            if norm(name) in bd or norm(re.sub(r"^the ", "", name, flags=re.I)) in bd}


def _own_domain_url(urls_json: str | None, domains) -> str | None:
    from urllib.parse import urlsplit
    for u in json.loads(urls_json or "[]"):
        host = (urlsplit(u).hostname or "").lower()
        if host and any(host == d or host.endswith("." + d) for d in domains if d):
            return u
    return None


def _decide_row(c, inst, listings, n_listings=None, matcher=None, hit_cands=frozenset(), namesakes=frozenset(),
                inst_domains=None, tombs=(frozenset(), frozenset())) -> tuple[bool, str]:
    if c["source"] == "keyword":
        return True, "keyword candidate (not gated here)"
    if c["dup_of"]:
        return False, f"duplicate of cand {c['dup_of']} (same person; verified with it)"
    if c["openalex_id"] in tombs[0] and c["openalex_id"]:
        return False, "removed earlier as a namesake / foreign-only record (tombstone); needs a manual decision to restore"
    if c["inst_id"] in namesakes and c["source"] != "orcid":
        # the name matches a Bangladeshi university: even a verified bd_origin needs a listing or an ORCID Professor title HERE
        names = [c["name"]] + (json.loads(c["alts"]) if c["alts"] else [])
        if (lid := _match_in(listings.get(c["inst_id"], []), names)):
            return True, f"matches tenure/rct/unknown listing {lid}"
        if matcher is not None and (title := orcid_professor_here(c, matcher)):
            return True, f"ORCID employment here as {title!r}"
        return False, ("namesake institution: this US/CA institution shares its name with a Bangladeshi one, and nothing"
                       " (listing, ORCID title here) places the person at the US/CA one")
    if c["source"] in ("openalex", "dblp", "wikidata", "openalex_name") and foreign_only_employment(c["orcid_text"]):
        # a name match to a listing is not enough here (the namesake of a listed professor has the same name); a page of the
        # US/CA institution's own domain among the candidate's URLs ties the identity to it (a stale ORCID of a new hire)
        if (dom := _own_domain_url(c["urls"], (inst_domains or {}).get(c["inst_id"], ()))):
            return True, f"ORCID employment is abroad but the candidate has a page on the institution's own domain ({dom[:60]})"
        st = (inst or (None,))[0]
        why = ("ORCID employment is all outside the US/Canada (current job abroad, no US/CA job ever): the record"
               " does not place this person at the US/CA institution; needs a page of the institution itself")
        return False, f"deferred: institution crawl {st}; {why}" if st in ("pending", "in_progress") else why
    if c["was_bd"]:
        return True, "previously verified bd_origin: never deferred or rejected (re-verify when sources change)"
    if c["source"] == "openalex_name":
        # name-lexicon discovery: no structured Bangladesh evidence, so wait for a fetched page (ORCID researcher
        # URL, homepage, or the matching faculty profile) that has a Bangladesh keyword hit
        if c["orcid_cur"] and all(faculty_role(_fresh_role(a)) is False for a in json.loads(c["orcid_cur"]) if isinstance(a, dict)) \
                and json.loads(c["orcid_cur"]):
            return False, "ORCID current US/CA titles are all non-faculty (name-discovery candidate)"
        if c["seed_url"]:
            return True, f"name discovery: matches a self-seed row with Bangladesh evidence ({c['seed_url'][:60]})"
        if c["cand_id"] in hit_cands:
            return True, "name discovery: a fetched page or the stored ORCID record of the candidate has a Bangladesh keyword hit"
        return False, "deferred: name discovery, no fetched page with a Bangladesh keyword hit yet"
    names = [c["name"]] + (json.loads(c["alts"]) if c["alts"] else [])
    lid = _match_in(listings.get(c["inst_id"], []), names) if c["inst_id"] and c["source"] != "orcid" else None
    if lid:
        return True, f"matches tenure/rct/unknown listing {lid}"
    if c["source"] != "orcid" and c["orcid_cur"]:
        roles = [_fresh_role(a) for a in json.loads(c["orcid_cur"]) if isinstance(a, dict)]
        if roles and all(faculty_role(r) is False for r in roles):
            st = (inst or (None,))[0]
            why = f"ORCID current US/CA titles are all non-faculty ({'; '.join(roles)[:80]})"
            # while the crawl may still produce a listing (rule a), keep asking: report as deferred
            return False, (f"deferred: institution crawl {st}; " + why) if st in ("pending", "in_progress") else why
    corroborated = c["source"] == "wikidata" and (c["inst_from"] == "orcid" or (
        matcher is not None and c["orcid_cur"] and any(
            isinstance(a, dict) and matcher.same_inst(
                c["inst_id"], ror=a.get("org_id") if (a.get("org_id_source") or "").upper() == "ROR" else None,
                name=a.get("org"), country=a.get("country")) for a in json.loads(c["orcid_cur"]))))
    if c["source"] == "wikidata" and c["inst_from"] == "orcid":
        return True, f"wikidata: re-homed to the institution of ORCID entry {c['inst_title'] or 'employment'!r}"
    if c["source"] == "wikidata" and corroborated:
        ongoing = c["wd_ongoing"]
        return bool(ongoing), ("wikidata: ongoing employment at the institution" if ongoing
                               else "wikidata: employment at the institution has ended")
    if c["source"] == "wikidata" and not corroborated:
        pass      # Wikidata employer not corroborated by ORCID or a listing: follow the OpenAlex crawl-status rules
    elif c["source"] == "orcid":
        role = c["role"]
        ok = faculty_role(role) is not False
        return ok, f"orcid title {role!r}" + ("" if ok else " is not a counted Professor title")
    # openalex / dblp
    status, reason, country = inst if inst else (None, None, None)
    if status in ("pending", "in_progress"):
        if (hp := homepage_url(c["urls"])):
            return True, f"has a personal homepage ({hp[:60]}); verified without waiting for the crawl of {status} institution"
        return False, f"deferred: institution crawl {status}"
    if status in UNSUCCESSFUL:
        return True, f"institution crawl {status}"
    if status == "done":
        cov = coverage(reason)
        if cov is not None and cov < MIN_COVERAGE:
            return True, f"institution crawl done but coverage {cov} < {MIN_COVERAGE}"
        n = (n_listings or {}).get(c["inst_id"], 0)
        if cov is None and country == "CA" and n < MIN_LISTINGS_NO_RATIO:
            return True, f"institution crawl done, no coverage ratio and only {n} in-scope listings (< {MIN_LISTINGS_NO_RATIO})"
        if matcher is not None and (title := orcid_professor_here(c, matcher)):
            return True, f"ORCID employment here as {title!r}"
        return False, (f"institution crawled (done, coverage {cov if cov is not None else f'n/a, {n} listings'})"
                       " and no tenure/rct/unknown listing matches the name")
    return False, f"institution unknown ({c['inst_id']})"


def decide_many(con: sqlite3.Connection, cand_ids=None, *, record: bool = True) -> dict[int, tuple[bool, str]]:
    """Gate decisions for many candidates in a few queries. cand_ids=None -> every pending openalex/orcid
    candidate. With record=True, a candidate whose decision or reason changed is saved in `scholarly_gate`
    and, if not passing, appended once to data/work/scholarly_gate.jsonl."""
    if cand_ids is None:
        rows = con.execute(_COLS + " FROM candidates"
                           " WHERE status='pending' AND source IN ('openalex','orcid','wikidata','dblp','openalex_name')").fetchall()
    else:
        ids, rows = list(cand_ids), []
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            rows += con.execute(_COLS + " FROM candidates"
                                f" WHERE cand_id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    insts = {r[0]: (r[1], r[2], r[3]) for r in con.execute(
        "SELECT inst_id, crawl_status, status_reason, country FROM institutions")}
    inst_domains = {r[0]: [r[1].lower()] + [d.lower() for d in json.loads(r[2] or "[]")] for r in con.execute(
        "SELECT inst_id, primary_domain, extra_domains FROM institutions")}
    namesakes = namesake_insts(con)
    tombs = tombstones()
    oa_insts = [r["inst_id"] for r in rows if r["source"] in ("openalex", "dblp", "wikidata", "openalex_name")
                or r["inst_id"] in namesakes]
    n_listings = {r[0]: r[1] for r in con.execute(
        "SELECT inst_id, count(*) FROM listings WHERE title_class != 'excluded' GROUP BY inst_id")}
    matcher = None
    if any(r["orcid_cur"] for r in rows):
        from .instmatch import InstitutionMatcher
        matcher = InstitutionMatcher(con)
    hit_cands = page_hit_cands(con, rows)
    # Listings (~800k name rows) are loaded a few institutions at a time, not all at once (~240 MB at peak).
    need = {i for i in oa_insts if i}
    by_inst: dict = {}
    for r in rows:
        by_inst.setdefault(r["inst_id"], []).append(r)
    decided: dict[int, tuple[bool, str]] = {}
    ids = sorted(by_inst, key=lambda i: (i is None, i or ""))
    for k in range(0, len(ids), LISTINGS_CHUNK):
        chunk = ids[k:k + LISTINGS_CHUNK]
        listings = _listings(con, [i for i in chunk if i in need])
        for i in chunk:
            for r in by_inst[i]:
                decided[r["cand_id"]] = _decide_row(r, insts.get(r["inst_id"]), listings, n_listings, matcher, hit_cands,
                                                    namesakes, inst_domains, tombs)
        del listings
    out = {r["cand_id"]: decided[r["cand_id"]] for r in rows}            # the order of `rows`, as before
    if cand_ids is not None:
        for i in cand_ids:
            out.setdefault(i, (False, "no such candidate"))
    if record:
        _record(con, {k: v for k, v in out.items() if v[1] != "no such candidate"})
    return out


def _record(con, decisions: dict[int, tuple[bool, str]]):
    con.execute(GATE_TABLE)
    prev = {}
    ids = list(decisions)
    for k in range(0, len(ids), 500):
        chunk = ids[k:k + 500]
        prev.update({r[0]: (bool(r[1]), r[2]) for r in con.execute(
            f"SELECT cand_id, ok, reason FROM scholarly_gate WHERE cand_id IN ({','.join('?' * len(chunk))})", chunk)})
    changed = {i: d for i, d in decisions.items() if prev.get(i) != d}
    if not changed:
        return
    ts = now_iso()
    # a candidate pruned/re-homed since the decision was made must not fail the FK: insert only existing ones
    write_batches(con, "INSERT INTO scholarly_gate(cand_id, ok, reason, updated_at)"
                       " SELECT ?,?,?,? WHERE EXISTS (SELECT 1 FROM candidates WHERE cand_id=?)"
                       " ON CONFLICT(cand_id) DO UPDATE SET ok=excluded.ok, reason=excluded.reason,"
                       " updated_at=excluded.updated_at",
                  [(i, int(ok), r, ts, i) for i, (ok, r) in changed.items()])
    lines = [json.dumps({"ts": ts, "cand_id": i, "ok": ok, "reason": r}) for i, (ok, r) in changed.items() if not ok]
    if lines:
        log.info("%d candidates newly not verified", len(lines))
        try:
            p = paths.HOME / "data" / "work" / "scholarly_gate.jsonl"
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a") as f:
                f.write("\n".join(lines) + "\n")
        except OSError:
            log.exception("could not write gate log")


def decide(con: sqlite3.Connection, cand_id: int) -> tuple[bool, str]:
    return decide_many(con, [cand_id], record=False)[cand_id]


def should_verify(con: sqlite3.Connection, cand_id: int) -> bool:
    return decide_many(con, [cand_id])[cand_id][0]


def regate_report(con: sqlite3.Connection) -> dict:
    """Backlog #3: one cache-only gate pass over pending scholarly candidates, compared with the previous
    pass (data/work/regate_last.json). Returns counts and the newly passing candidates."""
    from collections import Counter
    from .oaname import attach_seed_evidence
    attach_seed_evidence(con)
    d = decide_many(con, record=False)
    p = paths.HOME / "data" / "work" / "regate_last.json"
    prev = set(json.loads(p.read_text())) if p.exists() else set()
    now = {i for i, (ok, _) in d.items() if ok}
    new = sorted(now - prev)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(sorted(now)))
    names = {r[0]: (r[1], r[2], r[3]) for r in con.execute(
        f"SELECT cand_id, source, name, inst_id FROM candidates WHERE cand_id IN ({','.join(map(str, new)) or '0'})")}
    kinds = Counter(r.split(":")[0].split(" (")[0][:40] for ok, r in d.values())
    return {"pending": len(d), "pass": len(now), "newly_pass": len(new),
            "deferred": sum(r.startswith("deferred") for _, r in d.values()),
            "by_reason": dict(kinds.most_common(8)), "new": [names.get(i) for i in new[:40]]}
