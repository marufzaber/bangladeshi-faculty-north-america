"""Export data/out/faculty.csv, candidates_unconfirmed.csv and summary.md (SPEC criteria 4-11, 20).

faculty.csv holds a person when their primary verification has verdict 'bd_origin', confidence High or
Medium, a verified evidence quote that is re-found verbatim in the cached copy (criterion 4), and an
in-scope role (criteria 6, 7). Every other 'bd_origin' or 'insufficient' person goes to
candidates_unconfirmed.csv with a `reason`. Rejections ('not_bd', 'topic_only') are not exported.
No name score, religion or ethnicity field is ever written (criterion 10).
"""
from __future__ import annotations

import contextlib
from collections import OrderedDict
from functools import lru_cache
import csv
import json
import time
import os
import re
import sqlite3
import sys
import threading
from datetime import date
from pathlib import Path

from .. import paths
from ..verify.verify import EXCLUDED_TITLE, find_verbatim, role_from_title
from . import dedupe, enrich, fills
from .fields import field_of
from .quality import NONFACULTY_TITLE, clean_department, clean_title, dept_from_title, is_sentence_title

FACULTY_COLS = ["name", "country", "institution", "department", "field", "title", "role_type", "profile_url",
                "homepage_url", "linkedin_url", "joining_year", "joining_year_source", "undergrad_institution",
                "undergrad_degree", "undergrad_year", "ms_institution", "phd_institution", "phd_year",
                "origin_basis", "confidence", "evidence_url", "evidence_quote", "other_appointments",
                "retrieved_date", "note"]
UNCONFIRMED_COLS = FACULTY_COLS + ["verdict", "reason"]
FORBIDDEN_COL = re.compile(r"(?i)religio|ethnic|name_?score|lexicon|caste")
ROLE_TYPES = {"tenure-track/tenured", "research/clinical/teaching"}
ORIGIN_BASES = {"bd_undergrad", "bd_masters", "born_raised_bd", "both", "indirect"}  # SPEC criterion 7
TITLE_CLASS_ROLE = {"tenure": "tenure-track/tenured", "rct": "research/clinical/teaching"}
FILL = ["department", "field", "title", "homepage_url", "linkedin_url", "undergrad_institution", "undergrad_degree",
        "undergrad_year", "ms_institution", "phd_institution", "phd_year"]


def _read_text(url: str) -> str | None:
    """Cached page text (crawler). Tests monkeypatch this."""
    from ..crawler import read_text
    return read_text(url)


def _note_texts(m) -> list[str]:
    """The cached copies of an OpenAlex/ORCID record: the raw note and the pretty form shown to the verifier."""
    raw = m["source_note"]
    if not raw:
        return []
    out = [raw]
    try:
        out.append(json.dumps(json.loads(raw), ensure_ascii=False, indent=1))
    except ValueError:
        pass
    return out


def _orcid_url(v) -> str | None:
    m = dedupe._ORCID.search(str(v or ""))
    return f"https://orcid.org/{m.group(1)}" if m else None


def note_sources(m) -> list[tuple[str, list[str]]]:
    """(URL, cached copies) for the API records attached to a candidate (criterion 4):
    ORCID/OpenAlex rows -> the note itself; wikidata/dblp rows -> source_note.evidence_url + record_text;
    an ORCID found for an OpenAlex author (orcid-enrich) -> orcid.org/<id> + orcid_record_text."""
    note = dedupe._note(m)
    out: list[tuple[str, list[str]]] = []
    if m["orcid"]:
        out.append((_orcid_url(m["orcid"]) or f"https://orcid.org/{m['orcid']}", _note_texts(m)))
    if m["openalex_id"]:
        o = m["openalex_id"]
        out.append((o if o.startswith("http") else f"https://openalex.org/{o}", _note_texts(m)))
    if note.get("evidence_url") and note.get("record_text"):
        out.append((note["evidence_url"], [note["record_text"]]))
    if note.get("orcid_record_text") and (ou := _orcid_url(note.get("orcid"))):
        out.append((ou, [note["orcid_record_text"]]))
    return out


def _norm_url(u: str) -> str:
    return u.strip().rstrip("/").replace("http://", "https://")


def quote_in_cache(p: dedupe.Person, url: str | None, quote: str | None) -> bool:
    """Criterion 4: the quote appears word for word (up to whitespace/typographic quotes) in the cached copy
    of `url`: an API record's text for ORCID/OpenAlex/Wikidata/DBLP URLs, else the crawler's page cache."""
    if not url or not quote:
        return False
    for m in p.members:
        for src, texts in note_sources(m):
            if _norm_url(src) == _norm_url(url) and any(find_verbatim(quote, t) for t in texts):
                return True
    text = _read_text(url)
    return bool(text and find_verbatim(quote, text))


MIN_REPAIRED_QUOTE = 40


BLOCK_QUOTE_MAX = 400
BLOCK_RADIUS = 180


def _block_quote(block: str | None, page_text: str) -> str | None:
    """Agent 6's source_note.block_text (the person's block, verbatim from the page) as the quote: whole if
    short, else a window around its first strong Bangladesh hit, cut at whitespace. Must be on the page."""
    if not block or not block.strip():
        return None
    from ..keywords import scan
    hits = scan(block)
    if not hits:
        return None
    q = block.strip()
    if len(q) > BLOCK_QUOTE_MAX:
        h = next((h for h in hits if h.strength == "strong"), hits[0])
        i = q.find(h.matched)
        a, b = max(0, i - BLOCK_RADIUS), min(len(q), i + len(h.matched) + BLOCK_RADIUS)
        while a > 0 and not q[a - 1].isspace():
            a += 1
        while b < len(q) and not q[b].isspace():
            b -= 1
        q = q[a:b].strip()
    return find_verbatim(q, page_text)


def directory_evidence(p: dedupe.Person, url: str | None, quote: str | None) -> tuple[str, str] | None:
    """Keyword candidates found in a directory/catalog block carry source_note {"listing_line", "page"}.
    The verifier cites them as 'keyword-note' and quotes the reconstructed listing_line, which is not
    always verbatim on the page (e.g. "Warda Ashraf Assistant Professor ..." vs the PDF's
    "Ashraf, Warda Assistant Professor ..."). Return (page URL, quote verbatim from the cached page):
    the whole quote if it is there, else its longest suffix that is there, is at least
    MIN_REPAIRED_QUOTE chars and still has a Bangladesh keyword hit. Order: whole quote, the person's
    block_text (verbatim, from Agent 6), then the suffix. None if none of these is on the page."""
    if not quote:
        return None
    from ..keywords import scan
    for m in p.members:
        page = dedupe._note(m).get("page")
        if not page or url not in ("keyword-note", page):
            continue
        text = _read_text(page)
        if not text:
            return None
        if exact := find_verbatim(quote, text):
            return page, exact
        if q := _block_quote(dedupe._note(m).get("block_text"), text):
            return page, q
        words = quote.split()
        for i in range(1, len(words)):
            tail = " ".join(words[i:])
            if len(tail) < MIN_REPAIRED_QUOTE:
                break
            if (exact := find_verbatim(tail, text)) and scan(exact):
                return page, exact
        return None
    return None


def _role(m, lst: dict | None = None, orcid: str | None = None) -> str | None:
    """role_type from the verifier, else from the best title we have (verifier, listing, ORCID)."""
    lst = lst or {}
    rt = m["role_type"]
    if is_placeholder(m["title"]):
        rt = None  # the verifier derived 'excluded' from a placeholder, not from a real title
    best = real_title(m["title"]) or m["listing_title"] or lst.get("title") or orcid
    title_rt = role_from_title(best)
    if title_rt == "excluded" or (best and NONFACULTY_TITLE.search(best)):
        return "excluded"
    if rt == "excluded" and not best:   # a model label with no readable title behind it; a real title decides
        return "excluded"
    if rt == "excluded":
        return title_rt
    return rt or title_rt or TITLE_CLASS_ROLE.get(m["title_class"] or lst.get("title_class"))


PLACEHOLDER = re.compile(r"^\s*\[[^\]]*no role title[^\]]*\]")


def is_placeholder(title: str | None) -> bool:
    """The verifier writes '[ORCID: no role title] <org>' when an ORCID record states no role."""
    return bool(title and (PLACEHOLDER.match(title) or is_sentence_title(title)))


def real_title(title: str | None) -> str | None:
    return None if is_placeholder(title) else title


def orcid_title(p: dedupe.Person) -> str | None:
    """Current employment role-title from an ORCID record (source_note.current.role), if any member has one."""
    for m in p.members:
        role = (dedupe._note(m).get("current") or {}).get("role")
        if isinstance(role, str) and role.strip():
            return role.strip()
    return None


_MATCHERS: dict[int, object] = {}


def _inst_matcher(con: sqlite3.Connection):
    """Agent 4's institution matcher (ROR / name), built once per connection."""
    if id(con) not in _MATCHERS:
        from ..scholarly.instmatch import InstitutionMatcher
        _MATCHERS.clear()
        _MATCHERS[id(con)] = InstitutionMatcher(con)
    return _MATCHERS[id(con)]


def _same_inst(m, inst_id: str, *, ror=None, name=None, country=None) -> bool:
    """Agent 4's InstitutionMatcher.same_inst (same rule as the scholarly gate); match() on older code."""
    if hasattr(m, "same_inst"):
        return m.same_inst(inst_id, ror=ror, name=name, country=country)
    return m.match(ror=ror, name=name, country=country)[0] == inst_id


def orcid_us_ca_role(con: sqlite3.Connection, p: dedupe.Person) -> dict | None:
    """Role title + department from an ORCID employment at the person's own institution, taken from
    source_note.orcid_current_us_ca (added to OpenAlex candidates by `bdfc scholarly orcid-enrich`)."""
    prim = p.primary["inst_id"]
    if not prim:
        return None
    own = []
    for m in p.members:
        for a in dedupe._note(m).get("orcid_current_us_ca") or []:
            if not isinstance(a, dict) or not (a.get("role") or "").strip():
                continue
            ror = a.get("org_id") if (a.get("org_id_source") or "").upper() == "ROR" else None
            if _same_inst(_inst_matcher(con), prim, ror=ror, name=a.get("org"), country=a.get("country")):
                own.append(a)
    if not own:
        return None
    # ORCID is used only when its NEWEST dated entry here is a faculty title (a later GRA/postdoc entry,
    # or an older faculty entry under a newer student one, must not give a faculty title)
    newest = max(own, key=lambda a: a.get("start") or 0)
    from ..scholarly.orcid import faculty_role
    if faculty_role(newest["role"]) is not True:
        return None
    return {"title": newest["role"].strip(), "department": newest.get("department")}


def orcid_roles(p: dedupe.Person) -> set[str]:
    """Every ORCID employment role string attached to the person's records (lower-cased)."""
    out = set()
    for m in p.members:
        n = dedupe._note(m)
        for a in n.get("orcid_current_us_ca") or []:
            if isinstance(a, dict) and (a.get("role") or "").strip():
                out.add(a["role"].strip().lower())
        r = (n.get("current") or {}).get("role") if isinstance(n.get("current"), dict) else None
        if isinstance(r, str) and r.strip():
            out.add(r.strip().lower())
    return out


def listing_faculty_title(p: dedupe.Person, lst: dict) -> tuple[str, str | None] | None:
    """A current listing/profile title that is a counted faculty title: (title, department)."""
    for m in p.members:
        if m["listing_title"] and role_from_title(m["listing_title"]) in ROLE_TYPES:
            return m["listing_title"], m["listing_department"]
    if lst.get("title") and role_from_title(lst["title"]) in ROLE_TYPES:
        return lst["title"], lst.get("department")
    return None


def rehome(con: sqlite3.Connection, p: dedupe.Person) -> dict | None:
    """ORCID (source_note.orcid_current_us_ca) gives a counted Professor title at ANOTHER in-scope institution:
    the person is there now (self-reported, usually newer than OpenAlex's last-known institution).
    The latest such appointment wins. Only used when nothing places them at our institution."""
    from ..scholarly.orcid import faculty_role
    prim = p.primary["inst_id"]
    best = None
    for m in p.members:
        for a in dedupe._note(m).get("orcid_current_us_ca") or []:
            if not isinstance(a, dict) or faculty_role(a.get("role")) is not True:
                continue
            ror = a.get("org_id") if (a.get("org_id_source") or "").upper() == "ROR" else None
            iid, _ = _inst_matcher(con).match(ror=ror, name=a.get("org"), country=a.get("country"))
            if iid and iid != prim and (best is None or (a.get("start") or 0) > (best[1].get("start") or 0)):
                best = (iid, a)
    if not best:
        return None
    iid, a = best
    return {"inst_id": iid, "title": a["role"].strip(), "department": a.get("department")}


_LISTINGS: "OrderedDict[str, list]" = OrderedDict()  # per export: LRU of the last few institutions' listings
_LISTINGS_KEEP = 8   # listings has ~950k rows: caching every institution cost ~1 GB of the export's 1.2 GB peak


@lru_cache(maxsize=50_000)
def _name_tokens(name: str | None) -> frozenset[str]:
    import unicodedata
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return frozenset(x for x in re.split(r"[^a-z]+", t) if len(x) >= 2)


def _inst_listings(con: sqlite3.Connection, inst_id: str) -> list:
    """Listings of one institution with precomputed name tokens; the last _LISTINGS_KEEP institutions stay cached
    (the indexed lookup `listings_inst`, created on the export snapshot, makes a reload cheap)."""
    if inst_id in _LISTINGS:
        _LISTINGS.move_to_end(inst_id)
        return _LISTINGS[inst_id]
    rows = [(dict(r), _name_tokens(r["name"])) for r in con.execute(
        "SELECT listing_id, name, title, department, profile_url, title_class FROM listings WHERE inst_id=?",
        (inst_id,))]
    _LISTINGS[inst_id] = rows
    while len(_LISTINGS) > _LISTINGS_KEEP:
        _LISTINGS.popitem(last=False)
    return rows


def listing_fallback(con: sqlite3.Connection, p: dedupe.Person) -> dict | None:
    """For a person found only via OpenAlex/ORCID: the one crawled listing at the same institution whose name
    matches (title, department, profile URL). None if no member lacks listing data or the match is not unique.
    A listing is compared only when it shares a name token with the person (same pre-check as the gate)."""
    prim = p.primary
    if not prim["inst_id"] or any(m["listing_id"] for m in p.members):
        return None
    names = {m["v_name"] or m["cand_name"] for m in p.members}
    toks = set().union(*(_name_tokens(n) for n in names))
    found = {}
    for row, rt in _inst_listings(con, prim["inst_id"]):
        if rt & toks and any(dedupe.same_name(n, row["name"]) for n in names):
            found[row["profile_url"] or row["listing_id"]] = row
    return next(iter(found.values())) if len(found) == 1 else None


def _basis(p: dedupe.Person, undergrad: str | None = None) -> str | None:
    """`undergrad`: the row's own undergrad_institution. A member's bd_undergrad only counts toward "both" when the
    row's undergrad is blank or Bangladeshi (QA F5: Saleh Tanveer, BA Pomona, is born_raised_bd, not both)."""
    prim = p.primary
    bases = {m["origin_basis"] for m in p.members if m["verdict"] == "bd_origin" and m["confidence"] == "High"
             and m["quote_verified"] == 1}
    if prim["confidence"] != "High":
        return prim["origin_basis"]
    bases |= {prim["origin_basis"]}
    if {"bd_undergrad", "born_raised_bd"} <= bases:
        if undergrad and not _bd_institution(undergrad):
            return "born_raised_bd"
        return "both"
    if prim["origin_basis"] == "bd_masters" and "bd_undergrad" in bases:
        return "bd_undergrad"   # another record names the BD undergrad: the stronger basis wins
    return prim["origin_basis"]


def demote_both(rows: list[dict]) -> int:
    """origin_basis 'both' (Bangladeshi undergrad + born/raised) needs the row's final undergrad_institution to be
    Bangladeshi: undergrad fields are filled after _basis runs (page enrichment, field fills, row merges), so the
    check is repeated on the finished rows (QA: Saleh Tanveer, BA Pomona)."""
    n = 0
    for r in rows:
        ug = r.get("undergrad_institution")
        if r.get("origin_basis") == "both" and ug and not _bd_institution(ug):
            r["origin_basis"] = "born_raised_bd"
            n += 1
    return n


def _bd_institution(name: str) -> bool:
    from ..keywords import canonical_bd_institution
    return bool(canonical_bd_institution(name))


_PAGES: dict[str, tuple | None] = {}   # url -> (page_type, fetched_at) | None, preloaded for every URL the export asks about


def _evidence_urls(p: dedupe.Person) -> list[str]:
    """Pages the classify step reads for a person that can reach faculty.csv: the evidence page, the directory page
    named in the note, the listing's profile page."""
    prim = p.primary
    if prim["verdict"] != "bd_origin" or prim["confidence"] not in ("High", "Medium"):
        return []
    out = []
    for m in p.members:
        for u in (m["evidence_url"], dedupe._note(m).get("page"), m["profile_url"]):
            if isinstance(u, str) and u.startswith("http") and not u.startswith(
                    ("https://orcid.org", "https://www.wikidata.org", "https://openalex.org")):
                out.append(u)
    return out


def prefetch_texts(urls: list[str], workers: int = 4) -> "threading.Event":
    """Read the cached text of `urls` on a few daemon threads, ahead of the main loop, so its own reads hit the OS
    page cache instead of the cold disk. Results are discarded; failures ignored. Set the returned event to stop."""
    stop = threading.Event()
    seen: set[str] = set()
    todo = [u for u in urls if not (u in seen or seen.add(u))]

    def work(chunk):
        for u in chunk:
            if stop.is_set():
                return
            try:
                _read_text(u)
            except Exception:  # noqa: BLE001 - prefetch is best effort
                pass

    for k in range(workers):
        threading.Thread(target=work, args=(todo[k::workers],), daemon=True).start()
    return stop


def preload_page_meta(con: sqlite3.Connection, people: list) -> None:
    """One sequential pass over `pages` instead of ~5 random-IO lookups per person (each ~15 ms on a cold disk,
    ~10 min per export). Only the URLs the candidates cite are kept; an absent URL is remembered as None."""
    wanted: set[str] = set()
    for p in people:
        for m in p.members:
            wanted.update(x for x in (m["evidence_url"], m["profile_url"], dedupe._note(m).get("page")) if x)
            wanted.update(enrich.member_urls(m))
    _PAGES.clear()

    def keep(url, ptype, fetched):
        if url in wanted:
            _PAGES[url] = (ptype, fetched)
    from . import summary   # the same pass also yields the summary's page statistics (no second read of `pages`)
    summary.PAGE_STATS[id(con)] = summary._page_stats(con, on_row=keep)
    for u in wanted:
        _PAGES.setdefault(u, None)
    phase(f"page meta preloaded: {len(wanted)} urls")


def page_meta(con: sqlite3.Connection, url: str | None) -> tuple | None:
    """(page_type, fetched_at) of a fetched page, from the preload if it covers the URL."""
    if not url:
        return None
    if url in _PAGES:
        return _PAGES[url]
    row = con.execute("SELECT page_type, fetched_at FROM pages WHERE url=?", (url,)).fetchone()
    return (row[0], row[1]) if row else None


def _retrieved(con, url: str | None, fallback: str | None) -> str:
    row = page_meta(con, url)
    ts = (row and row[1]) or fallback or ""
    return ts[:10]


def _fmt_appts(appts: list[dict]) -> str:
    return "; ".join(", ".join(x for x in (a.get("title"), a.get("department"), a.get("institution")) if x)
                     for a in appts)


_T0 = [time.time()]


def phase(msg: str) -> None:
    """Progress line on stderr (the watchdog keeps it in export_watchdog.log): where an export's minutes go."""
    print(f"[export +{time.time() - _T0[0]:.0f}s] {msg}", file=sys.stderr, flush=True)


def buet_continues(url: str | None, quote: str | None) -> bool:
    """The evidence quote ends at 'Bangladesh University' because the page wraps the name onto the next line; the
    page itself continues 'of Engineering ...' (BUET, not the private Bangladesh University)."""
    if not url or not quote or not re.search(r"(?i)Bangladesh\s+Univ(?:ersity|\.)?[\s,;.]*\d{0,4}[\s,;.]*$", quote.strip()):
        return False
    text = _read_text(url)
    if not text:
        return False
    i = text.find(quote.strip())
    return i >= 0 and bool(re.match(r"(?is)^[\s,;.]*(?:of\s+)?Eng", text[i + len(quote.strip()):i + len(quote.strip()) + 40]))


def person_name(p: dedupe.Person) -> str:
    """The primary's verified/candidate name; when it has none (an ORCID record with a private name), the
    first non-empty name among the other members, then the name line of an ORCID record text."""
    for m in p.members:
        for n in (m["v_name"], m["cand_name"]):
            if n and n.strip():
                return n.strip()
    for m in p.members:
        for t in (dedupe._note(m).get("orcid_record_text"), dedupe._note(m).get("record_text")):
            first = (t or "").split("\n", 1)[0]
            if first.startswith("ORCID record ") and ": " in first and first.split(": ", 1)[1].strip():
                return first.split(": ", 1)[1].strip()
    return ""


def _person_pages(con: sqlite3.Connection, p: dedupe.Person, urls: list[str | None]) -> list[str]:
    """Cached text of this person's own profile / CV / homepage pages (never directory or catalog pages)."""
    seen, texts = set(), []
    for u in urls:
        if not u or u in seen or u.startswith(("https://orcid.org", "https://www.wikidata.org", "https://openalex.org")):
            continue
        seen.add(u)
        row = page_meta(con, u)
        if not row or row[0] not in ("profile", "cv", "homepage"):
            continue
        t = _read_text(u)
        if t:
            texts.append(t)
    return texts


def enrich_pages(con: sqlite3.Connection, p: dedupe.Person, row: dict) -> None:
    """Second enrichment pass for rows that will be in faculty.csv (~1k of ~13k persons): degree lines on the
    person's cached profile / CV / homepage pages fill what ORCID, Wikidata and the quote left empty. Reads the page
    cache, so it is not run for unconfirmed people."""
    cols = ("undergrad_institution", "undergrad_year", "ms_institution", "phd_institution", "phd_year")
    if all(row.get(c) for c in cols):
        return
    names = {m["v_name"] or m["cand_name"] for m in p.members} - {None, ""}
    entries = []
    for t in _person_pages(con, p, [row.get("evidence_url"), row.get("profile_url"), row.get("homepage_url")]
                           + [u for m in p.members for u in enrich.member_urls(m)]):
        if enrich.mentions_person(t, names):
            entries += enrich.page_education(t) + enrich.bd_degrees(t)
    enrich.fill_degrees(row, entries)


def enrich_row(con: sqlite3.Connection, p: dedupe.Person, r: dict, inst_id: str | None, ev_url: str | None,
               profile: str | None, need_jy: bool) -> tuple[str | None, int | None, str | None]:
    """Fill the still-empty columns of `r` (verifier values are never replaced); returns the profile URL and
    (joining_year, source) found. See enrich.py for the sources."""
    names = {m["v_name"] or m["cand_name"] for m in p.members} - {None, ""}
    toks = set().union(*(_name_tokens(n) for n in names))
    urls = enrich.find_urls(con, p, inst_id, toks)
    if not profile:
        profile = urls.get("profile_url")
    if not profile and ev_url and enrich.name_in_url(toks, ev_url) \
            and (row := page_meta(con, ev_url)) and row[0] == "profile":
        profile = ev_url
    for k in ("homepage_url", "linkedin_url"):
        if not r.get(k) and urls.get(k):
            r[k] = urls[k]
    entries = enrich.orcid_education(p) + enrich.wikidata_education(p)
    if r.get("evidence_quote"):
        entries += enrich.bd_degrees(r["evidence_quote"], source="quote")
    enrich.fill_degrees(r, entries)
    jy = None
    if need_jy and inst_id:
        jy = enrich.joining_year_from_orcid(
            con, p, inst_id, lambda iid, name=None, country=None: _same_inst(_inst_matcher(con), iid, name=name,
                                                                              country=country))
    return profile, jy, ("stated" if jy else None)


_INST_LABELS: dict[str, str] = {}   # inst_id -> "Name (ST)" for institutions whose name another institution shares


def inst_labels(con: sqlite3.Connection) -> dict[str, str]:
    """Institutions that share a name (Lincoln University MO/PA, York University NE/ON) get the state/province in
    parentheses, so two people at different institutions never read as one in faculty.csv. Unique names stay as is."""
    if not _INST_LABELS:
        rows = con.execute("SELECT inst_id, name, state_prov, city FROM institutions").fetchall()
        count: dict[str, int] = {}
        for r in rows:
            count[r["name"]] = count.get(r["name"], 0) + 1
        seen: dict[str, set] = {}
        for r in rows:
            if count[r["name"]] > 1:
                lab = f"{r['name']} ({r['state_prov']})" if r["state_prov"] else f"{r['name']} ({r['inst_id']})"
                if lab in seen.setdefault(r["name"], set()):   # same state too: the city tells them apart
                    lab = f"{r['name']} ({r['state_prov']}, {r['city'] or r['inst_id']})"
                seen[r["name"]].add(lab)
                _INST_LABELS[r["inst_id"]] = lab
        _INST_LABELS[""] = ""   # marks the map as built even when no name collides
    return _INST_LABELS


def canonical_inst(con: sqlite3.Connection, inst_id: str | None, profile: str | None) -> str | None:
    """QA 2026-12-10: (a) an IPEDS '<Parent>-Online' unit sharing the parent's domain is the parent; (b) a row whose
    profile page sits on another institution's domain belongs to that institution (Suman Kundu: his PhD school was
    the row's home, the profile is kwu.edu)."""
    if not inst_id:
        return inst_id
    m = _inst_matcher(con)
    name = m.names.get(inst_id, "")
    if name.endswith(" online"):
        parent = m.by_name.get(name[: -len(" online")])
        if parent and parent != inst_id and m.domains.get(parent) and m.domains.get(parent) == m.domains.get(inst_id):
            inst_id = parent
    if profile:
        other = m.match_domain(profile)
        if other and other != inst_id and not (m.domains.get(inst_id, set()) & m.domains.get(other, set())):
            inst_id = other
    return inst_id


def person_row(con: sqlite3.Connection, p: dedupe.Person, appts: list[dict]) -> dict:
    prim = p.primary
    inst = con.execute("SELECT name, country FROM institutions WHERE inst_id=?", (prim["inst_id"],)).fetchone()
    r = {k: prim[k] for k in FILL}
    placeholder = r["title"] if is_placeholder(r["title"]) and not is_sentence_title(r["title"]) else None
    if is_placeholder(r["title"]):   # a sentence scraped as a title is dropped; a placeholder is a last resort
        r["title"] = None
    for k in FILL:  # fill gaps from the other members' accepted verifications
        if r[k] in (None, ""):
            for m in p.members[1:]:
                if m["verdict"] == "bd_origin" and m[k] not in (None, "") and not (k == "title" and is_placeholder(m[k])):
                    r[k] = m[k]
                    break
    lst = listing_fallback(con, p) or {}
    ous = {} if lst else (orcid_us_ca_role(con, p) or {})
    rh = {} if (lst or ous or prim["listing_id"]) else (rehome(con, p) or {})
    inst_id = rh.get("inst_id") or prim["inst_id"]
    if rh:  # identity audit rule 3: ORCID says Professor at another in-scope institution -> export them there
        inst = con.execute("SELECT name, country FROM institutions WHERE inst_id=?", (inst_id,)).fetchone()
        r["title"], r["department"] = rh["title"], rh.get("department") or r["department"]
    # A faculty title from a current listing/profile beats a verifier title that merely echoes ORCID
    # (e.g. 'Graduate Research Assistant' from an older ORCID entry while the directory says Assistant Professor).
    lt = listing_faculty_title(p, lst)
    listing_wins = bool(lt and r["title"] and not is_placeholder(r["title"])
                        and r["title"].strip().lower() in orcid_roles(p)
                        and (r["title"] or "").strip().lower() != lt[0].strip().lower())
    if listing_wins:
        r["title"], r["department"] = lt[0], lt[1] or r["department"]
    # a placeholder is kept only as a last resort, so the hand-checker sees the ORCID employment
    r["title"] = (r["title"] or prim["listing_title"] or lst.get("title") or ous.get("title") or orcid_title(p)
                  or placeholder)
    r["title"] = clean_title(r["title"])
    # best real department: the primary's, any other accepted member's, the listing's, the ORCID role's; a directory
    # label ("Faculty and Staff Directory") is no department; a blank is read from the ORCID employment line at this
    # institution, then from a "Professor of <Dept>" title
    dept_cands = [r["department"]] + [m["department"] for m in p.members[1:] if m["verdict"] == "bd_origin"] \
        + [prim["listing_department"], lst.get("department"), ous.get("department")]
    r["department"] = next((d for d in map(clean_department, dept_cands) if d), None)
    if not r["department"]:
        r["department"] = clean_department(enrich.orcid_department(
            p, inst_id, lambda iid, name=None, country=None: _same_inst(_inst_matcher(con), iid, name=name,
                                                                         country=country))) \
            or dept_from_title(r["title"])
    # `field` = chart-ready taxonomy value; the verifier's free-text field survives in `department` if empty
    raw_field = r["field"]
    r["field"] = field_of(raw_field, r["department"], real_title(r["title"]))
    r["department"] = r["department"] or raw_field
    jy, js = prim["joining_year"], prim["joining_year_source"]
    if jy is None:
        for m in p.members[1:]:
            if m["verdict"] == "bd_origin" and m["joining_year"] and m["joining_year_source"]:
                jy, js = m["joining_year"], m["joining_year_source"]
                break
    if jy is None or js not in ("stated", "estimated"):  # criterion 8
        jy, js = None, None
    ug = r["undergrad_institution"]
    if ug:
        from ..keywords import canonical_bd_institution
        bd = (prim["undergrad_country"] or "").lower() in ("bangladesh", "bd", "east pakistan")
        r["undergrad_institution"] = canonical_bd_institution(ug, assume_bd=bd) or ug
    ev_url, ev_quote = prim["evidence_url"], prim["evidence_quote"]
    if prim["verdict"] == "bd_origin" and (fixed := directory_evidence(p, ev_url, ev_quote)):
        ev_url, ev_quote = fixed
    if r["undergrad_institution"] == "Bangladesh University" and buet_continues(ev_url, ev_quote):
        r["undergrad_institution"] = "Bangladesh University of Engineering and Technology"
    # a listing of a member at this institution only (a member kept for another institution has its own page)
    profile = next((m["profile_url"] for m in p.members if m["profile_url"] and m["inst_id"] == inst_id), None) \
        or lst.get("profile_url")
    profile_before, jy_before = bool(profile), jy is not None
    pre = {k for k in enrich.ENRICHED if r.get(k) not in (None, "")}  # fill before enrichment, for summary.md
    profile, ejy, ejs = enrich_row(con, p, r, inst_id, ev_url, profile, need_jy=jy is None)
    if jy is None and ejy:
        jy, js = ejy, ejs
    new_id = canonical_inst(con, inst_id, profile)
    if new_id != inst_id:
        inst_id = new_id
        inst = con.execute("SELECT name, country FROM institutions WHERE inst_id=?", (inst_id,)).fetchone()
    r.update(
        name=person_name(p),
        country=inst["country"] if inst else "",
        role_type=(role_from_title(rh["title"]) if rh else role_from_title(r["title"]) if listing_wins
                   else _role(prim, lst, ous.get("title") or orcid_title(p))
                   or role_from_title(real_title(r["title"]))),  # title filled from another member (QA 2026-12-02)
        institution=inst_labels(con).get(inst_id) or inst["name"] if inst else (inst_id or ""),
        profile_url=profile,
        joining_year=jy, joining_year_source=js,
        origin_basis=_basis(p, r.get("undergrad_institution")),
        confidence=prim["confidence"],
        evidence_url=ev_url, evidence_quote=ev_quote,
        other_appointments=_fmt_appts(appts),
        retrieved_date=_retrieved(con, ev_url, prim["created_at"]),
        note="Owner-named: kept in faculty.csv whatever the title (role_type classifies the title found)"
        if dedupe.owner_include(prim) else "",
    )
    if enrich.is_roster_url(r.get("homepage_url")):   # a catalog/calendar/directory page is evidence, not a homepage
        r["homepage_url"] = None
    out = {k: ("" if r.get(k) is None else r[k]) for k in FACULTY_COLS}
    fills.apply(out)   # researched values for blank department / undergrad fields (data/seed/field_fills.csv)
    out["_inst_id"] = inst_id  # internal (summary by tier); not written
    out["_orcids"] = person_orcids(p)  # internal (identical-name merge); not written
    if profile_before:
        pre.add("profile_url")
    if jy_before:
        pre |= {"joining_year", "joining_year_source"}
    out["_pre"] = pre  # internal (summary: column coverage before enrichment); not written
    return out


def person_orcids(p: dedupe.Person) -> set[str]:
    """Every ORCID a person's records carry (the orcid column, the note, or an orcid.org URL among its URLs)."""
    ids: set[str] = set()
    for m in p.members:
        if (o := dedupe.orcid_of(m)):
            ids.add(o)
        try:
            urls = json.loads(m["urls"] or "[]")
        except (ValueError, TypeError):
            urls = []
        ids.update(x.group(1) for u in urls if "orcid.org" in str(u) and (x := dedupe._ORCID.search(str(u))))
    return ids


def _inst_key(s: str | None) -> str:
    return " ".join(w for w in re.split(r"[^a-z0-9]+", (dedupe._ascii(s or "")).lower()) if w and w not in ("the", "of", "at", "and"))


def _facts_conflict(a: dict, b: dict) -> bool:
    """Two same-named rows that disagree on a fact are different people (two 'Mohammad Rahman' at one big
    university): a different non-empty phd/ms/undergrad institution, or a very different department."""
    from rapidfuzz import fuzz
    for k in ("phd_institution", "ms_institution", "undergrad_institution"):
        x, y = _inst_key(a.get(k)), _inst_key(b.get(k))
        if x and y and fuzz.token_set_ratio(x, y) < 90:
            return True
    x, y = _inst_key(a.get("department")), _inst_key(b.get("department"))
    return bool(x and y and fuzz.token_set_ratio(x, y) < 50)


IDENTICAL_COLS = ["keep_name", "keep_institution", "drop_name", "drop_institution", "reason", "evidence_url"]
_BASIS_RANK = {"both": 4, "bd_undergrad": 3, "born_raised_bd": 2, "bd_masters": 1, "indirect": 0}


def merge_identical_names(faculty: list[dict], out: Path) -> tuple[list[dict], int]:
    """Two rows with the very same name at the very same institution are one person (QA F4: Shubhra Kanti Karmaker
    twice, two OpenAlex ids), unless their ORCIDs differ. The row with a university profile page stays; its blanks
    are filled from the other row, and the stronger origin_basis wins."""
    groups: dict[tuple, list[dict]] = {}
    by_page: dict[tuple, tuple] = {}   # (institution, profile page) -> the group key of its first row
    for r in faculty:
        page = (r["profile_url"] or "").strip().rstrip("/").lower()
        key = (r["name"], r["institution"])
        if page:   # same institution + same person page + compatible names: one person under two spellings
            first = by_page.setdefault((r["institution"], page), key)
            if first != key and dedupe.compatible_names(first[0], r["name"], page=True):
                key = first
        groups.setdefault(key, []).append(r)
    gone, log = set(), []
    for rows in groups.values():
        if len(rows) < 2:
            continue
        rows = sorted(rows, key=lambda r: (not r.get("profile_url"), r.get("confidence") != "High",
                                           -sum(1 for k in FACULTY_COLS if r.get(k))))
        keep = rows[0]
        for d in rows[1:]:
            ko, do = keep.get("_orcids") or set(), d.get("_orcids") or set()
            if ko and do and not (ko & do):
                continue   # two ORCIDs: two people who share a name
            if _facts_conflict(keep, d):
                continue   # different degrees or department: stays for review
            for k in FACULTY_COLS:
                if k not in ("origin_basis", "confidence", "evidence_url", "evidence_quote", "retrieved_date") \
                        and not keep.get(k) and d.get(k):
                    keep[k] = d[k]
            if _BASIS_RANK.get(d["origin_basis"], -1) > _BASIS_RANK.get(keep["origin_basis"], -1):
                keep["origin_basis"] = d["origin_basis"]
            keep["_orcids"] = ko | do
            gone.add(id(d))
            log.append({"keep_name": keep["name"], "keep_institution": keep["institution"], "drop_name": d["name"],
                        "drop_institution": d["institution"],
                        "reason": "identical name and institution, no conflicting ORCID",
                        "evidence_url": d.get("evidence_url", "")})
    _write_csv(out, IDENTICAL_COLS, log)
    return [r for r in faculty if id(r) not in gone], len(log)


def blank_shared_homepages(rows: list[dict]) -> None:
    """A homepage_url that two or more different people carry is a page about several people (roster, lab list),
    not anyone's homepage; it stays only as evidence_url."""
    users: dict[str, set] = {}
    for r in rows:
        if r.get("homepage_url"):
            users.setdefault(r["homepage_url"], set()).add((r["name"], r["institution"]))
    shared = {u for u, who in users.items() if len(who) >= 2}
    for r in rows:
        if r.get("homepage_url") in shared:
            r["homepage_url"] = ""


SAME_PERSON_COLS = ["keep_name", "keep_institution", "drop_name", "drop_institution", "reason", "evidence_url"]


def apply_same_person(faculty: list[dict], seed: Path, out: Path) -> tuple[list[dict], int]:
    """Reviewed duplicates (data/seed/same_person.csv: one person listed twice, e.g. a mover still listed at the old
    university, or two spellings at one university). The `drop` row leaves faculty.csv, and its title and
    institution go into the kept row's other_appointments. Pairs are by exact name + institution; a pair whose rows
    are not both present is skipped. Every applied merge is listed in `out`."""
    if not seed.exists():
        return faculty, 0
    pairs = list(csv.DictReader(seed.open(newline="", encoding="utf-8")))
    idx = {(r["name"], r["institution"]): r for r in faculty}
    gone, log = set(), []
    for pr in pairs:
        k, d = (pr["keep_name"], pr["keep_institution"]), (pr["drop_name"], pr["drop_institution"])
        if k == d or k not in idx or d not in idx or id(idx[k]) in gone or id(idx[d]) in gone:
            continue
        kr, dr = idx[k], idx[d]
        extra = ", ".join(x for x in (dr.get("title"), dr.get("department"), dr.get("institution")) if x)
        if d[1] != k[1] and extra and extra not in (kr.get("other_appointments") or ""):
            kr["other_appointments"] = "; ".join(x for x in (kr.get("other_appointments"), extra) if x)
        gone.add(id(dr))
        log.append(dict(pr))
    _write_csv(out, SAME_PERSON_COLS, log)
    return [r for r in faculty if id(r) not in gone], len(log)


def drop_faculty_namesakes(faculty: list[dict], unconfirmed: list[dict], reasons: dict,
                           dropped: list | None = None) -> tuple[list[dict], int]:
    """An unconfirmed row whose name is compatible with a faculty.csv row at the same institution (Md/Mohammad,
    initials, order ignored) is another record of that person that dedupe could not merge (QA X1): one person
    must not be in both files. Only unconfirmed rows are dropped; faculty rows and IDs are never merged here."""
    by_inst: dict[str, list[str]] = {}
    for r in faculty:
        by_inst.setdefault(r["_inst_id"], []).append(r["name"])
    keep, n = [], 0
    for r in unconfirmed:
        if any(dedupe.compatible_names(r["name"], f) or dedupe.same_name_missing_initial(r["name"], f)
               for f in by_inst.get(r["_inst_id"], ())):
            n += 1
            reasons[r["reason"]] = reasons.get(r["reason"], 1) - 1
            if dropped is not None:
                dropped.append(r)
            continue
        keep.append(r)
    return keep, n


MERGED_COLS = ["cand_id", "source", "name", "institution", "listed_as", "destination"]


def write_merged_records(path: Path, people: list, done: dict, namesakes: list[dict]) -> int:
    """Accounting for every bd_origin candidate that has no row of its own: a record merged into a person listed
    under another name spelling, and an unconfirmed person left out as a namesake of a faculty row. Each line names
    where the record went, so no verified candidate vanishes silently (the Owner can search this file by cand_id)."""
    out: list[dict] = []
    gone = {r["_cand"]: r for r in namesakes if "_cand" in r}
    for i, p in enumerate(people):
        kind, why, row = done[i]
        if kind != "row" or why == "rejected":
            continue
        dest = "faculty.csv" if why is None else f"candidates_unconfirmed.csv ({why})"
        if p.primary["cand_id"] in gone:
            dest = f"not listed: namesake of a faculty.csv person at the same institution ({why})"
            out.append({"cand_id": p.primary["cand_id"], "source": p.primary["source"], "name": row["name"],
                        "institution": row["institution"], "listed_as": "", "destination": dest})
        for m in p.members[1:]:
            nm = m["v_name"] or m["cand_name"] or ""
            if m["verdict"] == "bd_origin" and nm.strip().lower() != row["name"].strip().lower():
                out.append({"cand_id": m["cand_id"], "source": m["source"], "name": nm, "institution": row["institution"],
                            "listed_as": row["name"], "destination": dest})
    out.sort(key=lambda r: (r["institution"], r["name"], r["cand_id"]))
    _write_csv(path, MERGED_COLS, out)
    return len(out)


def classify(p: dedupe.Person, row: dict) -> str | None:
    """None = goes to faculty.csv; otherwise the reason it is unconfirmed; 'rejected' = not exported."""
    prim = p.primary
    if prim["verdict"] in ("not_bd", "topic_only"):
        return "rejected"
    if prim["verdict"] == "insufficient":
        return "insufficient_evidence"
    if row["confidence"] not in ("High", "Medium"):
        return "low_confidence"
    owner = dedupe.owner_include(prim)   # the Owner named this person: keep whatever the title/role says
    if not owner and (row["role_type"] == "excluded" or EXCLUDED_TITLE.search(row["title"] or "")
                      or NONFACULTY_TITLE.search(row["title"] or "")):
        return "excluded_title"
    if not owner and row["role_type"] not in ROLE_TYPES:
        return "role_unknown"
    if row["origin_basis"] not in ORIGIN_BASES:
        return "origin_basis_missing"
    if prim["quote_verified"] != 1 or not row["evidence_url"] or not row["evidence_quote"]:
        return "quote_not_verified"
    if not quote_in_cache(p, row["evidence_url"], row["evidence_quote"]):
        return "quote_not_in_cache"
    return None


def _write_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    assert not any(FORBIDDEN_COL.search(c) for c in cols), cols  # criterion 10
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


SHRINK_LIMIT = 0.02


def _read_faculty(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def dropped_rows(con: sqlite3.Connection, prev: list[dict], faculty: list[dict], unconfirmed: list[dict]) -> list[dict]:
    """Rows of the previous faculty.csv that are not in the new one, each with its state in the DB."""
    key = lambda r: (r["name"], r["institution"])  # noqa: E731
    new_keys = {key(r) for r in faculty}
    unc = {key(r): r["reason"] for r in unconfirmed}
    out = []
    for r in prev:
        if key(r) in new_keys:
            continue
        if key(r) in unc:
            state = f"now unconfirmed: {unc[key(r)]}"
        else:
            rows = con.execute(
                "SELECT c.cand_id, c.source, c.status, v.verdict, v.confidence, v.role_type, v.quote_verified, v.created_at"
                " FROM candidates c LEFT JOIN verifications v USING(cand_id) WHERE c.name = ? OR v.name = ?",
                (r["name"], r["name"])).fetchall()
            state = ("; ".join(f"cand {x['cand_id']} {x['source']}/{x['status']} verdict={x['verdict']} "
                               f"conf={x['confidence']} role={x['role_type']} qv={x['quote_verified']} "
                               f"verified_at={x['created_at']}" for x in rows[:3])
                     or "no candidate with this name in the DB (renamed or removed)")
        out.append({"name": r["name"], "institution": r["institution"], "state": state})
    return out


def snapshot_db(con: sqlite3.Connection, dest: Path) -> sqlite3.Connection:
    """Consistent copy of the live database (sqlite3 backup API: one read transaction of a few seconds, no
    long-held snapshot blocking WAL checkpoints), returned as a new connection. The export reads for minutes
    while the verifier rewrites rows; on a live connection it would see a torn state."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    snap = sqlite3.connect(dest)
    snap.row_factory = sqlite3.Row
    con.backup(snap)
    return snap


@contextlib.contextmanager
def file_lock(name: str, timeout: float = 1800.0, poll: float = 1.0):
    """Exclusive advisory lock on data/work/<name> (released by the OS if the process dies).
    Raises TimeoutError after `timeout` s."""
    import fcntl
    path = Path(paths.HOME) / "data" / "work" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"another export holds {path} for > {timeout}s")
                time.sleep(poll)
        yield
    finally:
        f.close()


def persons_lock(timeout: float = 1800.0, poll: float = 1.0):
    """Only one export publishes `persons` at a time."""
    return file_lock("export.lock", timeout, poll)


def run_lock(timeout: float = 3600.0, poll: float = 5.0):
    """Only one export RUNS at a time (overlapping exports slow each other down and, before unique snapshots,
    destroyed each other's work). A second export waits here, up to `timeout` s."""
    return file_lock("export-run.lock", timeout, poll)


def _copy_persons_back(snap: sqlite3.Connection, con: sqlite3.Connection) -> None:
    """The export rebuilds `persons` in the snapshot; publish it to the live DB in <=500-row batches."""
    from .dedupe import BATCH, write_with_retry
    rows = [tuple(r) for r in snap.execute(
        "SELECT person_id, primary_cand_id, member_cand_ids, other_appointments FROM persons ORDER BY person_id")]
    live = {r[0] for r in con.execute("SELECT cand_id FROM candidates")}
    rows = [r for r in rows if r[1] in live]   # a candidate removed from the live DB since the snapshot (FK)
    write_with_retry(con, lambda c: c.execute("DELETE FROM persons"))
    for k in range(0, len(rows), BATCH):
        write_with_retry(con, lambda c, ch=rows[k:k + BATCH]: c.executemany(
            "INSERT INTO persons(person_id, primary_cand_id, member_cand_ids, other_appointments) VALUES (?,?,?,?)", ch))


def export(con: sqlite3.Connection, out_dir: Path | None = None, *, snapshot_date: str | None = None,
           snapshot: bool = True) -> dict:
    """Export on a consistent snapshot of the DB (default), so a verifier rewriting rows mid-export cannot
    tear the result. `snapshot=False` reads the live connection (tests, in-memory DBs)."""
    db_file = con.execute("PRAGMA database_list").fetchone()["file"] if snapshot else ""
    if not db_file:
        return _export(con, out_dir, snapshot_date)
    with run_lock():
        return _export_snapshot(con, out_dir, snapshot_date)


def _export_snapshot(con: sqlite3.Connection, out_dir: Path | None, snapshot_date: str | None) -> dict:
    # unique per run (pid + time): concurrent exports must never share or delete each other's snapshot
    snap_path = Path(paths.HOME) / "data" / "work" / f"export-snapshot-{os.getpid()}-{int(time.time() * 1000)}.db"
    for old in snap_path.parent.glob("export-snapshot-*.db*"):   # left by an export that crashed or was killed
        m = re.match(r"export-snapshot-(\d+)-\d+\.db", old.name)
        if m and not Path(f"/proc/{m.group(1)}").exists():
            old.unlink(missing_ok=True)
    _T0[0] = time.time()
    snap = snapshot_db(con, snap_path)
    phase("snapshot copied")
    try:
        stats = _export(snap, out_dir, snapshot_date)
        phase("export done; copying persons back")
        with persons_lock():
            _copy_persons_back(snap, con)
        phase("persons copied back")
    finally:
        snap.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(snap_path) + suffix).unlink(missing_ok=True)
    return stats


CATALOG_URL = re.compile(r"(?i)(//(catalogs?|bulletins?)\.|/(catalogs?|bulletins?)(/|$)|faculty-roster)")


def is_catalog_url(u: str | None) -> bool:
    return bool(u and CATALOG_URL.search(u))


def _dir_is_catalog(con: sqlite3.Connection, dir_url: str | None) -> bool:
    if not dir_url:
        return False
    r = con.execute("SELECT unit, discovered_by FROM directories WHERE dir_url=?", (dir_url,)).fetchone()
    return bool(is_catalog_url(dir_url) or (r and ((r["unit"] or "").lower().startswith("course catalog")
                                                    or r["discovered_by"] == "catalog")))


def provenance(con: sqlite3.Connection, p: dedupe.Person, row: dict | None = None) -> str | None:
    """'news' or 'catalog' when the person rests only on an announcement or a course-catalog roster, i.e. there
    is no corroborating non-catalog directory listing / profile page and no current ORCID faculty entry
    (SPEC 2026-12-01: new-faculty announcements count only with directory/ORCID corroboration)."""
    news = catalog = False
    corroborated = orcid_us_ca_role(con, p) is not None
    # the person's own profile page at this institution (a member's listing there, or the name-matched listing of
    # the institution's directory) that is not a catalog/roster: they are in the current directory (recall audit
    # 2026-12-04: 30 of 55 catalog_only rows, e.g. UTA's catalog rows all have uta.edu/academics/faculty/profile)
    prof = (row or {}).get("profile_url")
    if prof and not is_catalog_url(prof) and not enrich.is_roster_url(prof):
        corroborated = True
    for m in p.members:
        n = dedupe._note(m)
        page = n.get("page")
        if n.get("news") or (page and (page_meta(con, page) or (None,))[0] == "news"):
            news = True
        elif m["source"] == "keyword":
            lst_dir = con.execute("SELECT dir_url FROM listings WHERE listing_id=?", (m["listing_id"],)).fetchone() \
                if m["listing_id"] else None
            if is_catalog_url(page) or (lst_dir and _dir_is_catalog(con, lst_dir[0])):
                catalog = True
            elif m["listing_id"] or m["verdict"] == "bd_origin":
                corroborated = True       # a directory listing / profile page outside the catalog
    if corroborated:
        return None
    return "news" if news else "catalog" if catalog else None


def _failed_sites(con: sqlite3.Connection, path: Path) -> str | None:
    """data/out/failed_sites.csv from the crawler's host tracking (Agent 5: bdfc.crawler.hosts). Read-only on
    `con` (the snapshot). A failure here must not stop the export: the summary just says it is unavailable."""
    try:
        from ..crawler import hosts
        return hosts.summary_line(hosts.export(con, path))
    except Exception as e:  # noqa: BLE001
        return f"Failed sites: unavailable ({type(e).__name__}: {str(e)[:100]})"


def _export(con: sqlite3.Connection, out_dir: Path | None = None, snapshot_date: str | None = None) -> dict:
    out_dir = Path(out_dir or paths.OUT_DIR)
    prev = _read_faculty(out_dir / "faculty.csv")
    _MATCHERS.clear()
    _INST_LABELS.clear()
    from . import summary
    summary.PAGE_STATS.clear()
    _LISTINGS.clear()  # rebuilt per export: institutions may change, and id(con) can be reused
    try:   # a private snapshot (or a test DB): an index makes the per-institution listing lookups cheap
        con.execute("CREATE INDEX IF NOT EXISTS listings_inst ON listings(inst_id)")
    except sqlite3.OperationalError:
        pass   # read-only connection: the lookup falls back to a scan
    phase("listings index ready")
    people = dedupe.build_persons(con)
    phase(f"persons built: {len(people)}")
    appts = {r["primary_cand_id"]: json.loads(r["other_appointments"])
             for r in con.execute("SELECT primary_cand_id, other_appointments FROM persons")}
    faculty, unconfirmed, reasons = [], [], {"news_only": 0, "catalog_only": 0}
    abbrev_removed = 0
    preload_page_meta(con, people)
    # Work through the people institution by institution (the listing cache then loads each institution once, not
    # once per person) while a few threads read their evidence pages ahead of the loop (cold random IO); the
    # results are then assembled in the original order, so the output is identical to a plain loop.
    order = sorted(range(len(people)), key=lambda i: people[i].primary["inst_id"] or "")
    stop = prefetch_texts([u for i in order for u in _evidence_urls(people[i])])
    done: dict[int, tuple] = {}
    try:
        for i in order:
            p = people[i]
            row = person_row(con, p, appts.get(p.primary["cand_id"], []))
            if all(dedupe.abbrev_only(m) for m in p.members):   # never BD candidates: not listed anywhere
                done[i] = ("abbrev", None, None)
                continue
            why = classify(p, row)
            if why is None and not dedupe.owner_include(p.primary) and (prov := provenance(con, p, row)):
                why = f"{prov}_only"
            if why is None:
                enrich_pages(con, p, row)
            done[i] = ("row", why, row)
    finally:
        stop.set()
    for i, p in enumerate(people):
        kind, why, row = done[i]
        if kind == "abbrev":
            abbrev_removed += 1
        elif why == "rejected":
            continue
        elif why is None:
            faculty.append(row)
        else:
            reasons[why] = reasons.get(why, 0) + 1
            unconfirmed.append({**row, "verdict": p.primary["verdict"], "reason": why, "_cand": p.primary["cand_id"]})
    phase(f"rows classified: faculty {len(faculty)}, unconfirmed {len(unconfirmed)}")
    blank_shared_homepages(faculty + unconfirmed)
    namesakes: list[dict] = []
    unconfirmed, n_dup = drop_faculty_namesakes(faculty, unconfirmed, reasons, namesakes)
    faculty, n_ident = merge_identical_names(faculty, out_dir / "identical_name_merged.csv")
    phase(f"identical-name rows merged: {n_ident}")
    faculty, n_same = apply_same_person(faculty, Path(paths.HOME) / "data" / "seed" / "same_person.csv",
                                        out_dir / "same_person_merged.csv")
    phase(f"reviewed duplicates merged: {n_same}")
    write_merged_records(out_dir / "merged_records.csv", people, done, namesakes)
    phase(f"'both' demoted (undergrad not Bangladeshi): {demote_both(faculty)}")
    key = lambda r: (r["country"], r["institution"], r["name"])  # noqa: E731
    faculty.sort(key=key)
    unconfirmed.sort(key=key)
    dropped = dropped_rows(con, prev, faculty, unconfirmed)
    failed_line = _failed_sites(con, out_dir / "failed_sites.csv")
    _write_csv(out_dir / "faculty.csv", FACULTY_COLS, faculty)
    _write_csv(out_dir / "candidates_unconfirmed.csv", UNCONFIRMED_COLS, unconfirmed)
    phase("csv written")
    from .summary import write_summary
    stats = {"persons": len(people), "faculty": len(faculty), "unconfirmed": len(unconfirmed),
             "unconfirmed_reasons": reasons, "previous_faculty": len(prev), "abbrev_only_removed": abbrev_removed, "faculty_namesakes_dropped": n_dup, "failed_sites": failed_line,
             "dropped": dropped if prev and len(dropped) / len(prev) > SHRINK_LIMIT
             and len(faculty) < len(prev) else []}
    write_summary(con, out_dir / "summary.md", faculty, stats, snapshot_date or date.today().isoformat())
    phase("summary written")
    return stats
