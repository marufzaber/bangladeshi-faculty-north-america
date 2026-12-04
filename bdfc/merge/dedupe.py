"""Dedupe verified candidates into `persons` (SPEC criterion 9).

Two candidates are the same person when any of these holds:
  * same ORCID id (candidates.orcid, or source_note.orcid for OpenAlex rows), same Wikidata QID;
  * same OpenAlex author id;
  * same institution and matching names (`same_name` = the shared bdfc.scholarly.gate.same_person_name);
  * different institutions, matching names and the same non-empty department (joint appointments),
    except for common names (3+ institutions), which need an ID link.
Never merged: two groups holding different ORCIDs or different Wikidata QIDs (namesakes).
The primary candidate is the one with the strongest verification (`rank`). Members at other
institutions become `other_appointments`. `persons` is rebuilt from scratch on each run: it is a
pure function of candidates + verifications, so a restart redoes no AI decision (criterion 18).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import unicodedata
from functools import lru_cache
from dataclasses import dataclass, field

from .. import db

log = logging.getLogger("bdfc.merge")

_ORCID = re.compile(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dX])")

CONF_RANK = {"High": 3, "Medium": 2, "Low": 1}
SOURCE_RANK = {"keyword": 4, "orcid": 3, "wikidata": 2, "dblp": 2, "openalex": 1}


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def same_name(a: str | None, b: str | None) -> bool:
    """The project's single person-name matcher (owned by Agent 4: bdfc.scholarly.gate.same_person_name)."""
    from ..scholarly.gate import same_person_name
    return bool(a and b and same_person_name(a, b))


def norm_dept(d: str | None) -> str:
    if not d:
        return ""
    d = _ascii(d).lower()
    d = re.sub(r"\b(department|dept|of|the|school|and|&)\b", " ", d)
    return re.sub(r"[^a-z]+", " ", d).strip()


def orcid_of(row) -> str | None:
    for v in (row["orcid"], _note(row).get("orcid")):
        if v and (m := _ORCID.search(str(v))):
            return m.group(1)
    return None


def _note(row) -> dict:
    try:
        n = json.loads(row["source_note"] or "{}")
        return n if isinstance(n, dict) else {}
    except (ValueError, TypeError):
        return {}


def owner_include(row) -> bool:
    """A person the Owner named (verifier rule:owner_seed with raw_json.owner_include=1): kept in faculty.csv
    whatever their title (Owner decision via Connsier)."""
    if row["model"] != "rule:owner_seed":
        return False
    try:
        return json.loads(row["raw_json"] or "{}").get("owner_include") in (1, True)
    except (ValueError, TypeError, AttributeError):
        return False


def abbrev_only(row) -> bool:
    """Closed by rule as an abbreviation-only keyword candidate (never a Bangladesh candidate at all)."""
    if row["model"] == "rule:abbrev_only":
        return True
    try:
        return json.loads(row["raw_json"] or "{}").get("reason") == "abbrev_only"
    except (ValueError, TypeError, AttributeError):
        return False


def rank(row) -> tuple:
    """Higher is stronger. Rows are joined candidates+verifications."""
    publishable = (row["verdict"] == "bd_origin" and row["confidence"] in ("High", "Medium")
                   and row["quote_verified"] == 1 and (row["role_type"] != "excluded" or owner_include(row)))
    return (publishable, owner_include(row), row["verdict"] == "bd_origin", CONF_RANK.get(row["confidence"], 0),
            row["quote_verified"] or 0, SOURCE_RANK.get(row["source"], 0), -row["cand_id"])


@dataclass
class Person:
    members: list = field(default_factory=list)   # joined rows, strongest first

    @property
    def primary(self):
        return self.members[0]


class _UF:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, i):
        while self.p[i] != i:
            self.p[i] = self.p[self.p[i]]
            i = self.p[i]
        return i

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


JOINED = """
SELECT c.cand_id, c.source, c.listing_id, c.name AS cand_name, c.inst_id, c.openalex_id, c.orcid, c.source_note,
       c.urls, v.verdict, v.confidence, v.origin_basis, v.name AS v_name, v.title, v.role_type, v.department,
       v.field, v.undergrad_institution, v.undergrad_country, v.undergrad_degree, v.undergrad_year,
       v.ms_institution, v.phd_institution, v.phd_year, v.joining_year, v.joining_year_source, v.homepage_url,
       v.linkedin_url, v.evidence_url, v.evidence_quote, v.quote_verified, v.model, v.raw_json, v.created_at,
       l.profile_url, l.title AS listing_title, l.title_class, l.department AS listing_department
FROM candidates c JOIN verifications v USING (cand_id)
LEFT JOIN listings l ON l.listing_id = c.listing_id
ORDER BY c.cand_id
"""


def ids_of(r) -> dict[str, str | None]:
    """Identity keys of a candidate row: ORCID, Wikidata QID, OpenAlex author id (short)."""
    note = _note(r)
    qid = note.get("wikidata") if r["source"] == "wikidata" else None
    oa = r["openalex_id"] or note.get("openalex")
    if isinstance(oa, str):
        oa = oa.rstrip("/").rsplit("/", 1)[-1] or None
    else:
        oa = None
    return {"orcid": orcid_of(r), "qid": qid if isinstance(qid, str) and qid else None, "openalex": oa}


def name_key(name: str | None) -> str:
    from ..scholarly.gate import name_tokens
    return " ".join(name_tokens(name or ""))


def common_names(con: sqlite3.Connection, min_insts: int = 3) -> set[str]:
    """Normalized names found at `min_insts`+ institutions among all candidates (identity audit rule 4)."""
    insts: dict[str, set] = {}
    for name, iid in con.execute("SELECT name, inst_id FROM candidates WHERE inst_id IS NOT NULL"):
        insts.setdefault(name_key(name), set()).add(iid)
    return {k for k, v in insts.items() if k and len(v) >= min_insts}


@lru_cache(maxsize=200_000)
def _full_givens(name: str | None) -> tuple[str, frozenset[str]]:
    """Spelled-out given-name tokens of a name (initials and 3-letter tokens, Md/Mohammad variants, parenthetical nicknames
    and the surname dropped); empty when the name has none ('Muhammad Rahman')."""
    raw = [t for t in re.split(r"[^A-Za-z]+", re.sub(r"\([^)]*\)", " ", _ascii(name or ""))) if t]
    toks = [t.lower() for t in raw if t.lower() not in _HONOR]
    initialish = {t.lower() for t in raw if 2 <= len(t) <= 3 and t.isupper()}   # "AHM", "AKM": run-together initials
    given = frozenset(t for t in toks[:-1] if len(t) >= 4 and t not in _MD and t not in initialish)   # <= 3 letters may be initials (Ahm)
    return (toks[-1] if toks else ""), given


def given_conflict(a: tuple[str, frozenset[str]], b: tuple[str, frozenset[str]]) -> bool:
    """Two names that each spell out a given name, and no given name of one matches one of the other
    (equal, Bengali-suffix variant like Tauhid/Tauhidul, or a 4+ letter prefix): different people."""
    from ..scholarly.names import tok_eq
    (sa, ga), (sb, gb) = a, b
    if sa != sb or not ga or not gb:   # different surname token (e.g. surname-first order): not this rule's business
        return False
    from rapidfuzz import fuzz
    return not any(tok_eq(x, y) or (min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x)))
                   or fuzz.ratio(x, y) >= 85 for x in ga for y in gb)   # fuzzy: Tauhdur / Tauhidur, Mahabubur / Mahbubur


class _IdUF(_UF):
    """Union-find that refuses to join groups holding different ORCIDs or different Wikidata QIDs
    (identity audit rule 1: those are namesakes, e.g. four 'Saifuddin Ahmed' at JHU)."""

    def __init__(self, ids: list[dict], names: list | None = None):
        super().__init__(len(ids))
        self.orcids = [{d["orcid"]} - {None} for d in ids]
        self.qids = [{d["qid"]} - {None} for d in ids]
        # per group: the full given-name token sets of its members (see given_conflict)
        self.givens = [({g} if (g := _full_givens(names[i]))[1] else set()) if names else set() for i in range(len(ids))]

    def union(self, a, b, force: bool = False) -> bool:
        """`force` joins even groups with different ORCIDs/QIDs: only for records that cite the SAME person page
        (a profile has one subject; OpenAlex then mis-attributes a namesake's ORCID to it)."""
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return True
        o, q = self.orcids[ra] | self.orcids[rb], self.qids[ra] | self.qids[rb]
        if (len(o) > 1 or len(q) > 1) and not force:
            return False
        if not force and any(given_conflict(x, y) for x in self.givens[ra] for y in self.givens[rb]):
            return False   # 'Muhammad Rahman' must not bridge 'Muhammad Mostafijur Rahman' and 'Muhammad Asadur Rahman'
        keep, gone = min(ra, rb), max(ra, rb)
        self.p[gone] = keep
        self.orcids[keep], self.qids[keep] = o, q
        self.givens[keep] = self.givens[ra] | self.givens[rb]
        return True


BEST_MARGIN = 5.0


def _field_of_row(r) -> str | None:
    from .fields import classify_text
    for t in (r["field"], r["department"], r["listing_department"]):
        if f := classify_text(t):
            return f
    return None


def _field_conflict(a, b) -> bool:
    fa, fb = _field_of_row(a), _field_of_row(b)
    return bool(fa and fb and fa != fb)


_MD = {"md", "mohammad", "mohammed", "muhammad", "mohd", "mo", "mohamed", "muhammed", "mohammod"}
_HONOR = {"dr", "prof", "professor", "phd", "mr", "ms", "mrs", "jr", "sr", "ii", "iii"}


@lru_cache(maxsize=200_000)
def _name_variants(name: str | None) -> tuple[frozenset[str], ...]:
    """Core token sets of a name: parentheticals both dropped ("Mizanur (Mizan) Rahman" -> mizanur rahman) and
    inlined ("Tauhid (Md Tauhidul) Islam" -> tauhid tauhidul islam); honorifics, Md/Mohammad variants and
    initials ignored; order ignored."""
    a = _ascii(name or "").lower()
    out = []
    for text in (re.sub(r"\([^)]*\)", " ", a), re.sub(r"[()]", " ", a)):
        toks = [t for t in re.split(r"[^a-z]+", text) if len(t) > 1 and t not in _MD and t not in _HONOR]
        if toks:
            out.append(frozenset(toks))
    return tuple(out)


def compatible_names(a: str | None, b: str | None, *, page: bool = False) -> bool:
    """Same-institution name compatibility (Connsier 2026-12-01). Strict: equal core token sets of >= 2 tokens
    (order, Md/Mohammad, initials, nicknames in parentheses ignored) or the shared matcher says same.
    With `page` (both rows cite the same person page) a core that contains the other's (>= 2 shared tokens) is
    accepted too: 'Abu Mohammed Naser Titu' / 'Abu Mohd Naser'."""
    if not (a and b):
        return False
    if same_name(a, b):
        return True
    for x in _name_variants(a):
        for y in _name_variants(b):
            if len(x & y) >= 2 and (x == y or (page and (x <= y or y <= x))):
                return True
    # one surname-like token left on both sides ("Mohammad T. H. Nutan" / "Mohammad T. Nutan"): same only when
    # both carry initials, the shorter initial set is contained in the longer, and Md-ness agrees
    xa, xb = _name_variants(a), _name_variants(b)
    if xa and xb and len(xa[0]) == len(xb[0]) == 1 and xa[0] == xb[0] and len(next(iter(xa[0]))) >= 5:
        ia, ib = _initials(a), _initials(b)
        if ia and ib and (ia <= ib or ib <= ia) and _has_md(a) == _has_md(b):
            return True
    return False


def same_page_person(a: str | None, b: str | None) -> bool:
    """Two names on the SAME person page: the same surname and compatible given names. Each given token of the
    shorter list must equal, abbreviate (initial / 3+ letter prefix) or be abbreviated by one of the other's;
    Md/Mohammad variants are ignored. 'M.A. Karim' ~ 'Md Abdul Karim', 'T.A. Siddiquee' ~
    'Tasneem Siddiquee', 'Mahbub R Choudhury' ~ 'Mahbuboor Rahman Choudhury'; 'Amran Hossain' !~ 'Motaher Hossain'."""
    def parts(n):
        toks = [t for t in re.split(r"[^a-z]+", re.sub(r"\([^)]*\)", " ", _ascii(n or "").lower())) if t and t not in _HONOR]
        toks = [t for t in toks if t not in _MD]   # Md/Mohammad variants carry no identity here
        return toks[:-1], (toks[-1] if toks else "")
    (ga, sa), (gb, sb) = parts(a), parts(b)
    if not sa or sa != sb or len(sa) < 4:
        return False
    short, long_ = (ga, gb) if len(ga) <= len(gb) else (gb, ga)
    free = list(long_)
    for t in short:
        hit = next((x for x in free if x == t or (len(t) == 1 and x[0] == t) or (len(x) == 1 and t[0] == x)
                    or (len(t) >= 3 and len(x) >= 3 and (x.startswith(t) or t.startswith(x)))), None)
        if hit is None:
            return False
        free.remove(hit)
    return True


def same_name_missing_initial(a: str | None, b: str | None) -> bool:
    """Same surname and the same full given names, differing only in middle initials or Md/Mohammad:
    'Mohammad Islam' ~ 'Mohammad K. Islam', 'Mohammed Jahed' ~ 'Mohammed A. Jahed'; not 'Mohammad Islam' ~
    'Tariqul Islam'. Looser than compatible_names: only for dropping a duplicate unconfirmed record (export X1)."""
    def parts(n):
        toks = [t for t in re.split(r"[^a-z]+", re.sub(r"\([^)]*\)", " ", _ascii(n or "").lower())) if t and t not in _HONOR]
        given = [t for t in toks[:-1] if t not in _MD]
        return {t for t in given if len(t) > 1}, (toks[-1] if toks else "")
    (fa, sa), (fb, sb) = parts(a), parts(b)
    return bool(sa) and sa == sb and len(sa) >= 4 and fa == fb


@lru_cache(maxsize=200_000)
def _initials(name: str) -> frozenset[str]:
    return frozenset(t for t in re.split(r"[^a-z]+", re.sub(r"\([^)]*\)", " ", _ascii(name).lower())) if len(t) == 1)


@lru_cache(maxsize=200_000)
def _has_md(name: str) -> bool:
    return any(t in _MD for t in re.split(r"[^a-z]+", _ascii(name).lower()))


def _urls(row) -> list[str]:
    """The URLs stored with a candidate (OpenAlex/ORCID researcher links): a person page there joins records."""
    try:
        v = json.loads(row["urls"] or "[]")
    except (ValueError, TypeError):
        return []
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def _page_keys(r) -> set[str]:
    """Normalized URLs of the pages one candidate row cites (evidence, listing profile, stored URLs)."""
    return {_norm_page(r["evidence_url"]), _norm_page(r["profile_url"]), *(_norm_page(x) for x in _urls(r))} - {""}


def _norm_page(u: str | None) -> str:
    u = (u or "").strip().lower().split("#")[0].rstrip("/")
    u = re.sub(r"^https?://(www\.)?", "", u)
    return re.sub(r"/profile-(?=[^/]+$)", "/", u)   # umanitoba.ca/.../profile-jane-doe = .../jane-doe


def _toks(name: str | None) -> set[str]:
    return {t for t in re.split(r"[^a-z]+", _ascii(name or "").lower()) if len(t) >= 2}


def group(rows: list, common: set[str] | None = None, person_pages: set[str] | None = None) -> list[Person]:
    n = len(rows)
    ids = [ids_of(r) for r in rows]
    uf = _IdUF(ids, [r["v_name"] or r["cand_name"] for r in rows])
    by_key: dict[tuple, int] = {}
    for i in range(n):
        for kind in ("orcid", "qid", "openalex"):
            k = (kind, ids[i][kind])
            if k[1]:
                if k in by_key:
                    uf.union(i, by_key[k])
                else:
                    by_key[k] = i
    names = [r["v_name"] or r["cand_name"] for r in rows]
    common = common or set()
    # same institution: matching names
    blocks: dict[tuple, list[int]] = {}
    for i, r in enumerate(rows):
        if r["inst_id"]:
            blocks.setdefault(("inst", r["inst_id"]), []).append(i)
    # across institutions: matching names + same department (joint appointments), but never for a common
    # name (3+ institutions): those need an ID link, handled above (identity audit rule 4)
    for i, r in enumerate(rows):
        d = norm_dept(r["department"] or r["listing_department"])
        if d and name_key(names[i]) not in common:
            blocks.setdefault(("dept", d), []).append(i)
    edges = []
    for key, idx in blocks.items():
        for x in range(len(idx)):
            for y in range(x + 1, len(idx)):
                if same_name(names[idx[x]], names[idx[y]]) or (
                        key[0] == "inst" and compatible_names(names[idx[x]], names[idx[y]])):
                    edges.append((idx[x], idx[y]))
    # same institution + the same PERSON page (profile/cv/homepage; never a directory/catalog page that lists
    # several people) + compatible names: one person, even if OpenAlex attached different ORCIDs to the rows
    pages_by: dict[tuple, list[int]] = {}
    person_pages = person_pages or set()
    for i, r in enumerate(rows):
        if not r["inst_id"]:
            continue
        for u in _page_keys(r):
            if u in person_pages:
                pages_by.setdefault((r["inst_id"], u), []).append(i)
    page_edges = []
    for idx in pages_by.values():
        for x in range(len(idx)):
            for y in range(x + 1, len(idx)):
                if compatible_names(names[idx[x]], names[idx[y]], page=True) or same_page_person(
                        names[idx[x]], names[idx[y]]):
                    page_edges.append((idx[x], idx[y]))
    holder = lambda i: bool(uf.orcids[uf.find(i)] or uf.qids[uf.find(i)])  # noqa: E731
    # phase A: floating-floating (neither group holds an ORCID/QID) and holder-holder (the union-find refuses
    # conflicting IDs)
    for a, b in edges:
        if holder(a) == holder(b):
            uf.union(a, b)
    for a, b in page_edges:
        uf.union(a, b, force=True)
    # phase B: a group without ORCID/QID that name-matches several ID-holding groups (e.g. "Chanchal Roy" vs
    # "Chanchal K. Roy" [ORCID A] and "Chanchal Kumar Roy" [ORCID B]) joins only the clearly best match
    # (name closeness, +margin, and not a different field); an ambiguous one stays on its own.
    from rapidfuzz import fuzz
    cands: dict[int, dict[int, tuple[float, bool]]] = {}
    for a, b in edges:
        if holder(a) != holder(b):
            f, h = (b, a) if holder(a) else (a, b)       # f floating row, h holder row
            score = fuzz.ratio(name_key(names[f]), name_key(names[h]))
            tgt = cands.setdefault(uf.find(f), {})
            rh = uf.find(h)
            prev = tgt.get(rh, (0.0, False))
            tgt[rh] = (max(prev[0], score), prev[1] or _field_conflict(rows[f], rows[h]))
    for froot, tgts in cands.items():
        if len(tgts) == 1:       # one possible owner of this record: take it (department labels are noisy)
            uf.union(froot, next(iter(tgts)))
            continue
        # several ID-holding candidates: not a different field, then clearly the closest name
        ranked = sorted(((r, sc) for r, (sc, fc) in tgts.items() if not fc), key=lambda kv: -kv[1])
        if ranked and (len(ranked) == 1 or ranked[0][1] - ranked[1][1] >= BEST_MARGIN):
            uf.union(froot, ranked[0][0])
    # Owner-named people (rule:owner_seed, owner_include) absorb same-name records at their previous institutions
    # (e.g. NMSU current + CU Boulder before): joins only for a non-common name and never across different IDs;
    # the owner row is primary (rank), the others become other_appointments.
    tok = [_toks(nm) for nm in names]
    for i, r in enumerate(rows):
        if not owner_include(r) or name_key(names[i]) in common:
            continue
        for j in range(n):
            # strict names only: the fuzzy matcher joins transliteration variants of DIFFERENT people across
            # institutions ('Nafisa Tasneem' StFX absorbed 'Nafisa Tanjeem' US-168430, 2026-12-04)
            if j != i and rows[j]["inst_id"] != r["inst_id"] and tok[i] & tok[j] and uf.find(i) != uf.find(j) \
                    and name_key(names[j]) not in common and owner_absorb_name_match(names[i], names[j]):
                uf.union(i, j)
    groups: dict[int, list] = {}
    for i in range(n):
        groups.setdefault(uf.find(i), []).append(rows[i])
    people = [Person(sorted(m, key=rank, reverse=True)) for m in groups.values()]
    people.sort(key=lambda p: p.primary["cand_id"])
    return people


def owner_absorb_name_match(a: str | None, b: str | None) -> bool:
    """Strict name test for Owner-named absorption: the same non-empty name key, or the same full given names and
    surname up to middle initials. name_key drops Md/Mohammad and common tokens, so 'Mohammad Yousuf' and
    'Mohammad Siddiquee' both key to '': an empty key never matches (2026-12-04, 18 people absorbed into one)."""
    ka, kb = name_key(a), name_key(b)
    return bool(ka) and ka == kb or same_name_missing_initial(a, b)


def other_appointments(con: sqlite3.Connection, p: Person) -> list[dict]:
    """Appointments at institutions other than the primary's (from other members and ORCID notes)."""
    prim = p.primary["inst_id"]
    out, seen = [], {prim}
    inst_name = lambda iid: (con.execute("SELECT name FROM institutions WHERE inst_id=?", (iid,)).fetchone()  # noqa: E731
                             or [iid])[0]
    for m in p.members[1:]:
        if m["inst_id"] and m["inst_id"] not in seen and m["role_type"] != "excluded":
            seen.add(m["inst_id"])
            out.append({"inst_id": m["inst_id"], "institution": inst_name(m["inst_id"]),
                        "title": m["title"] or m["listing_title"],
                        "department": m["department"] or m["listing_department"]})
    for m in p.members:
        for oc in _note(m).get("other_current") or []:
            # ORCID: {"aff": {"org", "role", "department", ...}, "inst_id": ...}
            if not isinstance(oc, dict):
                continue
            aff = oc.get("aff") if isinstance(oc.get("aff"), dict) else oc
            iid = oc.get("inst_id")
            if iid in seen:
                continue
            label = inst_name(iid) if iid else aff.get("org")
            if label and label not in {o["institution"] for o in out}:
                if iid:
                    seen.add(iid)
                out.append({"inst_id": iid, "institution": label,
                            "title": aff.get("role"), "department": aff.get("department")})
    return out


BATCH = 500
RETRY_DELAYS = (30, 60, 90, 120)   # seconds between write attempts (5 tries in total)


def _locked(e: sqlite3.OperationalError) -> bool:
    return "locked" in str(e).lower() or "busy" in str(e).lower()


def write_with_retry(con: sqlite3.Connection, write, *, delays=RETRY_DELAYS, sleep=time.sleep) -> None:
    """Run `write(con)` in one short BEGIN IMMEDIATE transaction; retry with backoff while other processes
    (weeks of crawling) hold the write lock past busy_timeout."""
    for attempt in range(len(delays) + 1):
        try:
            with db.tx(con):
                write(con)
            return
        except sqlite3.OperationalError as e:
            if not _locked(e) or attempt == len(delays):
                raise
            log.warning("persons write: database locked (attempt %d); retrying in %ss", attempt + 1, delays[attempt])
            sleep(delays[attempt])


def _person_pages(con: sqlite3.Connection, wanted: set[str] | None = None) -> set[str]:
    """Normalized URLs of fetched pages about one person (profile / cv / homepage). Directory and catalog pages
    list several people and are never a same-person signal. `wanted` = the only URLs anyone asks about: the
    ~800k-row pages table is streamed and just those are kept (the full set cost ~90 MB)."""
    out = set()
    for (url,) in con.execute("SELECT url FROM pages WHERE page_type IN ('profile','cv','homepage')"):
        n = _norm_page(url)
        if (wanted is None or n in wanted) and not re.search(
                r"(?i)(//(catalogs?|bulletins?)\.|/(catalogs?|bulletins?)(/|$)|faculty-roster)", url):
            out.add(n)
    return out


def build_persons(con: sqlite3.Connection, **retry) -> list[Person]:
    rows = con.execute(JOINED).fetchall()
    wanted = set().union(*(_page_keys(r) for r in rows if r["inst_id"]))
    people = group(rows, common_names(con), _person_pages(con, wanted))
    # everything is computed before the transaction, so the write lock is held only for the inserts
    values = [(pid, p.primary["cand_id"], json.dumps([m["cand_id"] for m in p.members]),
               json.dumps(other_appointments(con, p), ensure_ascii=False))
              for pid, p in enumerate(people, start=1)]

    # DB rule: bulk writes commit in batches of <= BATCH rows (short BEGIN IMMEDIATE ... COMMIT each), so the
    # crawlers never wait on us for long. persons is a pure function of candidates+verifications, rebuilt
    # every export; between batches readers may briefly see a partial table (only export/snapshot read it).
    write_with_retry(con, lambda c: c.execute("DELETE FROM persons"), **retry)
    for k in range(0, len(values), BATCH):
        chunk = values[k:k + BATCH]
        write_with_retry(con, lambda c, chunk=chunk: c.executemany(
            "INSERT INTO persons(person_id, primary_cand_id, member_cand_ids, other_appointments) VALUES (?,?,?,?)",
            chunk), **retry)
    return people
