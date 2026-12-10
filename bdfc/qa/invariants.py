"""Data invariants on data/out after an export (SPEC §3, §4 criteria 4-10). Read-only: never writes the DB.

    BDFC_HOME=/home/isomux/bd-faculty-census .venv/bin/python -m bdfc.qa.invariants [--out DIR] [--prev-ref REF]
        [--report PATH] [--json]

Exit code 0 = no error-level violation, 1 = at least one. Each check is a pure function over CSV rows plus a
small `Ctx` (page text, API record text, institutions, previous export), so tests run on fixtures.

The checks are written independently of bdfc.merge on purpose: they re-derive each rule from SPEC rather than
reusing the exporter's helpers, so an exporter bug can't hide itself.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

ERROR, WARN = "error", "warn"

# ------------------------------------------------------------------ text helpers

_QUOTES = str.maketrans({"‘": "'", "’": "'", "‛": "'", "′": "'", "“": '"', "”": '"',
                         "‟": '"', "″": '"', " ": " ", "–": "-", "—": "-", "‐": "-",
                         "‑": "-", "­": None, "​": None})


def norm_text(s: str) -> str:
    """Whitespace, typographic quotes/dashes and Unicode form are the only differences allowed (criterion 4)."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", s).translate(_QUOTES)).strip()


def fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


HONORIFICS = {"dr", "prof", "professor", "mr", "mrs", "ms", "md", "mohd", "mr", "phd", "jr", "sr", "pe", "frcp",
              "mbbs", "facs", "fache", "mph", "msc", "ms"}


# quoted nicknames only: a parenthesised token can be a real given name ("Mohammad (Imran) Hossain" is not
# "Mohammad Hossain" at Bradley)
_NICKS = re.compile(r"(?:(?<=\s)|^)['\"‘’“”][A-Za-z .\-]+['\"‘’“”](?=\s|$)")


def name_tokens(name: str | None) -> list[str]:
    """Significant name tokens: folded, honorifics, initials and quoted nicknames dropped
    ("Dr. Md. A. K. M. Rahman" -> [rahman]; "Md Tariqul Islam 'Pavel'" -> [tariqul, islam])."""
    toks = re.findall(r"[a-z][a-z']*", fold(_NICKS.sub(" ", name or "")))
    return [t.strip("'") for t in toks if len(t.strip("'")) >= 2 and t.strip("'") not in HONORIFICS]


_MUHAMMAD = re.compile(r"^(mu?h?a?m+[ae]d|mohammad|mohammed|muhammed|mohamed)$")


def name_key(name: str | None) -> str:
    """Duplicate key: sorted significant tokens; Md./Muhammad/Mohammad... dropped like an honorific unless that
    leaves fewer than two tokens ("Md. Sazzad Rahman" == "Mohammad Sazzad Rahman")."""
    toks = name_tokens(name)
    core = [t for t in toks if not _MUHAMMAD.match(t)]
    return " ".join(sorted(core if len(core) >= 2 else ["muhammad" if _MUHAMMAD.match(t) else t for t in toks]))


# ------------------------------------------------------------------ SPEC rules, restated

# SPEC §3 "Not counted" + criterion 6. Lecturers count (Owner 2026-12-01) unless part-time/sessional/guest/
# adjunct/visiting/affiliate.
EXCLUDED_TITLE = re.compile(r"(?i)\b(emerit\w*|instructor|adjunct|visiting|post-?doc\w*|postdoctoral|part-?\s?time|"
                            r"sessional|guest|affiliate)\b")
FACULTY_TITLE = re.compile(r"(?i)^(?!.*['’]s\b).*(professor|professeur|lecturer|research faculty|teaching faculty)")
ROLE_TYPES = {"tenure-track/tenured", "research/clinical/teaching"}
ORIGIN_BASES = {"bd_undergrad", "bd_masters", "born_raised_bd", "both", "indirect"}
BORN_RAISED = re.compile(r"(?i)\b(born|birth|raised|grew up|growing up|homeland|native|native of|hails? from|hometown|childhood|"
                         r"emigrated|immigrated|moved (to|from)|originally from|son of|daughter of)\b")
API_HOSTS = ("orcid.org", "openalex.org", "wikidata.org")
OWNER_NOTE = re.compile(r"(?i)^owner-named")
UNCONFIRMED_REASONS = {"insufficient_evidence", "role_unknown", "excluded_title", "catalog_only", "news_only",
                       "quote_not_verified", "quote_not_in_cache", "low_confidence", "origin_basis_missing"}
FORBIDDEN_COL = re.compile(r"(?i)religio|ethnic|name_?score|lexicon|caste")

# A line that looks like a person's name heading on a multi-person page ("Sazadur Rahman").
_NAME_HEADING = re.compile(r"^(?:(?:Dr|Prof)\.?\s+)?(?:[A-Z]\.\s*|[A-Z][A-Za-z'\-]+\s+)(?:(?:[A-Z]\.\s*|[A-Z][A-Za-z'\-]+)\s*){1,5}$")
# ... and a roster heading is followed within two lines by a role line
_ROLE_LINE = re.compile(r"^\s*(?:[A-Za-z.,&'\- ]{0,50}\s)?(?:professor|lecturer|director|dean|chair|scientist|researcher|"
                        r"fellow|postdoc\w*|ph\.?d\.? (?:student|candidate)|instructor|emerit\w*)\b[^\n]{0,70}$", re.I)
_HEADING_STOP = set("""research interests interest education biography bio about contact department school college
university institute center centre laboratory lab publications selected teaching courses awards honors news events
office phone email faculty staff people directory professor assistant associate distinguished emeritus chair program
engineering science sciences computer electrical mechanical medicine health of and the for in at home menu search
overview profile background experience appointments service grants students team members alumni bangladesh degrees
recent professional affiliations positions current previous academic career expertise areas links""".split())
HEADING_LOOKBACK = 3000     # chars searched back from the quote for the block's heading


def roster_headings(text: str) -> list[tuple[int, str]]:
    """(offset, name) of each person block on a roster page: a name-like line followed within two lines by a
    short title line ("Sazadur Rahman" / "Assistant Professor | UCF")."""
    out, pos, lines = [], 0, text.split("\n")
    for n, line in enumerate(lines):
        if is_name_heading(line) and any(_ROLE_LINE.match(x) for x in lines[n + 1:n + 3]):
            out.append((pos, line.strip()))
        pos += len(line) + 1
    return out


_NICK = re.compile(r"\s*\(([A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-]+)?)\)\s*$")   # "Faizaa Fariya Hridi (Hridi)"


_STUDENT_ROLE = re.compile(r"^\s*(?:(?:ph\.?\s?d\.?|graduate|doctoral|master'?s|m\.?s\.?|undergraduate)\s+(?:student|candidate)|"
                           r"postdoc|postdoctoral\s+(?:fellow|scholar|researcher|associate))(?:\s*$|\s*[,;:(|]|\s+in\s)", re.I)
# ("PhD Student, Environmental and Energy Policy" yes; nav item "Postdoctoral Professionals" no)


def _person_block(text: str, heading: str, before: int) -> bool:
    """The heading's very next line is a student/postdoc role ("PhD Student"): a student's block on a roster, even
    when the name is not in the lexicon ("Faizaa Fariya Hridi (Hridi)", cand 27802). Students only: label lines
    like "Job Title" / "Professor" on single profiles would match a faculty role."""
    k = text.rfind(heading + "\n", 0, before)
    if k < 0:
        return False
    nxt = text[k + len(heading) + 1:].split("\n", 1)[0]
    return bool(_STUDENT_ROLE.match(nxt))


def is_name_heading(line: str) -> bool:
    line = _NICK.sub("", line.strip())
    if not (5 <= len(line) <= 45) or not _NAME_HEADING.match(line):
        return False
    words = [w.strip(".,").lower() for w in line.split()]
    return not any(w in _HEADING_STOP for w in words)


def bd_institution(text: str | None) -> str | None:
    if not text:
        return None
    from ..keywords import canonical_bd_institution
    return canonical_bd_institution(text, assume_bd=True)


def bd_hit(text: str) -> bool:
    """Unambiguous Bangladesh evidence: a strong keyword hit or a BD institution recognised without assuming BD
    ("Premier University" / "National University" alone are ambiguous: see F5_quote_bd_name_ambiguous)."""
    from ..keywords import canonical_bd_institution, scan
    return any(h.strength == "strong" for h in scan(text)) or bool(canonical_bd_institution(text))


# ------------------------------------------------------------------ context

@dataclass
class Ctx:
    page_text: Callable[[str], str | None] = lambda url: None          # crawler cache
    api_texts: Callable[[str], list[str]] = lambda url: []              # ORCID/OpenAlex/Wikidata record copies
    institutions: set[tuple[str, str]] = field(default_factory=set)    # (name, country)
    inst_domains: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    prev_faculty: list[dict] | None = None
    prev_label: str = ""
    removed_names: set[str] = field(default_factory=set)   # name_key of candidates removed on purpose (archives)


@dataclass
class V:
    check: str
    severity: str
    who: str
    detail: str = ""


def _who(r: dict) -> str:
    return f"{r.get('name', '')} @ {r.get('institution', '')}"


def is_api_url(url: str) -> bool:
    return any(h in url for h in API_HOSTS)


def find_quote(ctx: Ctx, url: str, quote: str) -> tuple[str | None, str | None, list[tuple[int, int]]]:
    """(source 'api'|'page'|None, text, [(start, end)] of every occurrence of the quote). The page text keeps its
    line breaks (whitespace inside the quote may differ from the page's). source None = not found; text None =
    not cached."""
    nq = norm_text(quote)
    for t in ctx.api_texts(url):
        if nq in norm_text(t):
            return "api", t, []
    t = ctx.page_text(url)
    if t is None:
        return None, None, []
    lt = unicodedata.normalize("NFC", t).translate(_QUOTES)
    pat = r"\s+".join(re.escape(w) for w in nq.split(" "))
    spans = [(m.start(), m.end()) for m in re.finditer(pat, lt)]
    return ("page" if spans else None), lt, spans


# ------------------------------------------------------------------ faculty.csv checks

def check_titles(rows: list[dict]) -> Iterable[V]:
    for r in rows:
        owner = bool(OWNER_NOTE.match(r.get("note") or ""))
        t = r.get("title") or ""
        if not owner and (m := EXCLUDED_TITLE.search(t)):
            yield V("F1_excluded_title", ERROR, _who(r), f"title={t!r} ({m.group(0)})")
        if not owner and r.get("role_type") not in ROLE_TYPES:
            yield V("F1_role_type", ERROR, _who(r), f"role_type={r.get('role_type')!r}")
        if not owner and not FACULTY_TITLE.search(t):
            yield V("F1_title_not_faculty", ERROR, _who(r), f"title={t!r}")


def check_quotes(rows: list[dict], ctx: Ctx) -> Iterable[V]:
    """Criterion 4 (verbatim) + ownership: the quote is about this person, not a neighbour on the same page."""
    for r in rows:
        url, q = (r.get("evidence_url") or "").strip(), (r.get("evidence_quote") or "").strip()
        if not url or not q:
            yield V("F2_evidence_missing", ERROR, _who(r), f"url={url!r} quote={q[:60]!r}")
            continue
        kind, text, spans = find_quote(ctx, url, q)
        if kind is None:
            yield V("F2_quote_not_on_page" if text is not None else "F2_page_not_cached", ERROR, _who(r),
                    f"{url} :: {q[:100]!r}")
            continue
        if not bd_hit(q):
            from ..keywords import canonical_bd_institution
            if (amb := canonical_bd_institution(q, assume_bd=True)):     # "Premier University", "National University"
                yield V("F5_quote_bd_name_ambiguous", WARN, _who(r), f"{amb} (also a non-BD name) :: {q[:100]!r}")
            elif (r.get("note") or "").startswith("Owner-named") and r.get("origin_basis") == "indirect":
                # the Owner's own pick (owner.csv, e.g. a lead list such as the UNM BSA faculty page): the quote
                # names the person; the Bangladesh link is the Owner's, so a warning, not an error
                yield V("F5_owner_named_quote_lacks_bd", WARN, _who(r), f"{q[:120]!r}")
            else:
                yield V("F5_quote_lacks_bd_evidence", ERROR, _who(r), f"{q[:120]!r}")
        if kind == "api":
            continue        # an ORCID/OpenAlex record is the person's own (identity match is the gate's job)
        yield from _ownership(r, text, spans, url)


def _ownership(r: dict, text: str, spans: list[tuple[int, int]], url: str) -> Iterable[V]:
    """The quote must sit in this person's part of the page. Several occurrences (a roster where two people
    share a degree line): fine if any one of them is in the person's block."""
    toks = set(name_tokens(r.get("name")))
    if not toks:
        return
    # the name as words, or run together as in the profile's own e-mail/handle ("AsifIshtiaque@MissouriState.edu")
    if not any(re.search(rf"\b{re.escape(t)}\b", fold(text)) for t in toks) \
            and not (len(toks) >= 2 and re.search("".join(map(re.escape, name_tokens(r.get("name")))), fold(text).replace(" ", ""))):
        yield V("F3_name_not_on_page", ERROR, _who(r), url)
        return
    blocks = roster_headings(text)
    # A quote that opens with the person's own name ("Ziarat Hossain\nProfessor\n...") is their own card, whatever
    # heading the roster parser put before it (bsa.unm.edu: card names are not headings, so the previous one is)
    first = (r.get("evidence_quote") or "").strip().split("\n")[0]
    if len(set(name_tokens(first)) & toks) >= min(2, len(toks)):
        blocks = []
    problems = [_span_problems(text, i, j, toks, blocks) for i, j in spans]
    if all(problems):
        for check, sev, d in problems[0]:
            yield V(check, sev, _who(r), f"{d} :: {url}")


def _span_problems(text: str, i: int, j: int, toks: set[str], blocks) -> list[tuple[str, str, str]]:
    out = []
    # Nearest roster heading before the quote (directories, lab/center rosters). A mention of our person between
    # that heading and the quote ("under the supervision of Prof. X") does not make the block theirs
    # (cand 14342: Tehranipoor credited with Sazadur Rahman's BUET B.Sc.).
    if len(blocks) >= 2:
        prev = [h for at, h in blocks if at < i]
        if prev and not set(name_tokens(prev[-1])) & toks:
            # Flag only when that heading reads as a Bangladeshi name: a Bangladeshi degree line credited to a
            # BD-named neighbour's block. (A QA flag only: names never decide inclusion, SPEC §3.)
            from ..keywords import NAME_THRESHOLD, name_score
            if name_score(prev[-1]) >= NAME_THRESHOLD or _person_block(text, prev[-1], i):
                out.append(("F3_quote_in_other_persons_block", ERROR, f"heading={prev[-1]!r}"))
    # The quote's sentence names someone else as its subject ("Earlier, Sazadur received the B.Sc. ...").
    k = max(text.rfind(". ", 0, i), text.rfind("\n", 0, i)) + 1
    sentence = text[k:j]
    subj = re.match(r"\s*(?:[A-Z][a-z]+,\s+)?(?:(?:Dr|Prof)\.?\s+)?([A-Z][a-z]{2,})(?:\s+[A-Z][a-z]+)?\s+(?:also\s+)?"
                    r"(?:received|earned|obtained|completed|holds|graduated|did|got|was born|grew up)\b", sentence)
    if subj and fold(subj.group(1)) not in toks and subj.group(1) not in _PRONOUNS:
        out.append(("F3_sentence_subject_other", WARN, f"subject={subj.group(1)!r} :: {sentence.strip()[:140]!r}"))
    return out


_PRONOUNS = {"He", "She", "They", "The", "This", "His", "Her", "Their", "After", "Before", "Earlier", "Then", "Later"}


_BACHELOR = re.compile(r"\b(?:B\.?\s?S\.?c?|B\.?\s?Sc|B\.?\s?A|B\.?\s?Eng|bachelor\w*|undergrad\w*)\b", re.I)


def _quote_says_bd(q: str) -> bool:
    return bool(re.search(r"\bBD\)|Bangladesh", q)) or bd_hit(q)


def check_basis(rows: list[dict]) -> Iterable[V]:
    """Criteria 5, 7, 8."""
    for r in rows:
        c, b = r.get("confidence"), r.get("origin_basis")
        if c not in ("High", "Medium"):
            yield V("F5_confidence", ERROR, _who(r), f"confidence={c!r}")
        if b not in ORIGIN_BASES:
            yield V("F5_origin_basis", ERROR, _who(r), f"origin_basis={b!r}")
            continue
        if (b == "indirect") != (c == "Medium"):
            yield V("F5_indirect_iff_medium", ERROR, _who(r), f"{c}/{b}")
        ug, ms = r.get("undergrad_institution") or "", r.get("ms_institution") or ""
        q = r.get("evidence_quote") or ""
        if b in ("bd_undergrad", "both") and not bd_institution(ug):
            if ug and fold(ug) in fold(q) and _quote_says_bd(q):     # BD per the record, but not in the BD institution list: a list gap
                yield V("F5_undergrad_not_in_bd_list", WARN, _who(r), f"undergrad_institution={ug!r}")
            elif not ug and _BACHELOR.search(q) and _quote_says_bd(q):   # "BS ... from Bangladesh": no school named
                yield V("F5_undergrad_institution_unnamed", WARN, _who(r), "quote names the country, not the school")
            else:
                yield V("F5_undergrad_not_bd", ERROR, _who(r), f"{b} but undergrad_institution={ug!r}")
        if b == "bd_masters":
            if not bd_institution(ms):
                if _quote_says_bd(q):        # the BD master's is quoted; ms_institution holds a later one
                    yield V("F5_bd_masters_not_in_ms_column", WARN, _who(r), f"ms_institution={ms!r}")
                else:
                    yield V("F5_masters_not_bd", ERROR, _who(r), f"bd_masters but ms_institution={ms!r}")
            if bd_institution(ug):
                yield V("F5_masters_but_bd_undergrad", WARN, _who(r), f"undergrad={ug!r} should be bd_undergrad/both")
        if b in ("born_raised_bd", "both") and not BORN_RAISED.search(r.get("evidence_quote") or ""):
            yield V("F5_born_raised_unquoted", WARN, _who(r), f"{(r.get('evidence_quote') or '')[:120]!r}")
        if b == "bd_undergrad" and ug and bd_institution(ug) and not bd_institution(r.get("evidence_quote") or ""):
            yield V("F5_undergrad_not_in_quote", WARN, _who(r), f"undergrad={ug!r} quote={(r.get('evidence_quote') or '')[:100]!r}")
        jy, js = r.get("joining_year") or "", r.get("joining_year_source") or ""
        if bool(jy) != bool(js) or (js and js not in ("stated", "estimated")):
            yield V("F5_joining_year_source", ERROR, _who(r), f"joining_year={jy!r} source={js!r}")
        li = r.get("linkedin_url") or ""
        if li and "linkedin.com" not in li:
            yield V("F5_linkedin_url", WARN, _who(r), li)


def check_institutions(rows: list[dict], ctx: Ctx) -> Iterable[V]:
    for r in rows:
        if r.get("country") not in ("US", "CA"):
            yield V("F6_country", ERROR, _who(r), f"country={r.get('country')!r}")
        elif ctx.institutions and (r.get("institution"), r.get("country")) not in ctx.institutions \
                and (re.sub(r" \([A-Z]{2}\)$", "", r.get("institution") or ""), r.get("country")) not in ctx.institutions:
            # (a name shared by several institutions carries the state/province, "Lincoln University (MO)", e3b26e0)
            yield V("F6_institution_unknown", ERROR, _who(r), f"{r.get('institution')!r}/{r.get('country')}")


BD_HOST = re.compile(r"(?i)^https?://[^/]*\.bd(?::\d+)?(?:/|$)")


def check_bd_hosted(rows: list[dict]) -> Iterable[V]:
    """A US/CA professor whose profile/homepage is on a .bd host is probably a BD faculty member matched to a
    US/CA namesake institution (East West University Dhaka -> East-West University Chicago)."""
    for r in rows:
        if BD_HOST.match(r.get("profile_url") or ""):
            yield V("F6_profile_on_bd_host", ERROR, _who(r), f"profile_url={r['profile_url']}")
        elif BD_HOST.match(r.get("homepage_url") or ""):     # may be an old BD lecturer page: check by hand
            yield V("F6_homepage_on_bd_host", WARN, _who(r), f"homepage_url={r['homepage_url']}")


def _host(u: str) -> str:
    m = re.match(r"(?i)^https?://([^/:]+)", (u or "").strip())
    return m.group(1).lower() if m else ""


def check_inst_link(rows: list[dict], ctx: Ctx) -> Iterable[V]:
    """Web evidence should tie the person to the institution: a profile, homepage or evidence page on one of its
    domains. Off-domain everywhere (and no ORCID/OpenAlex record) suggests a namesake institution match
    (Shamim Ripon, ewubd.edu = East West University Dhaka, exported at East-West University Chicago)."""
    if not ctx.inst_domains:
        return
    for r in rows:
        doms = ctx.inst_domains.get((r.get("institution"), r.get("country")))
        if not doms or is_api_url(r.get("evidence_url") or ""):
            continue
        hosts = {_host(r.get(k) or "") for k in ("profile_url", "homepage_url", "evidence_url")} - {""}
        if not any(h == d or h.endswith("." + d) for h in hosts for d in doms):
            yield V("F6_no_link_to_institution", WARN, _who(r), f"hosts={sorted(hosts)} inst_domains={sorted(doms)[:3]}")


def _identity_urls(r: dict) -> set[str]:
    out = set()
    for k in ("profile_url", "evidence_url", "homepage_url"):
        u = (r.get(k) or "").strip().rstrip("/").lower().replace("http://", "https://").replace("://www.", "://")
        if u and re.search(r"//[^/]+/.", u) and (k != "evidence_url" or is_api_url(u)):     # an evidence page may list many people
            out.add(u)
    return out


def check_duplicates(rows: list[dict]) -> Iterable[V]:
    """Criterion 9: each person once. Strong keys: same normalized name, same profile/identity URL.
    Weak: same institution + same surname + same first-token initial (name variants: "Md. A. Rahman")."""
    by_name, by_name_any, by_url, by_weak = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for n, r in enumerate(rows):
        if k := name_key(r.get("name")):
            by_name[(k, r.get("institution"))].append(n)
            by_name_any[k].append(n)
        for u in _identity_urls(r):
            by_url[u].append(n)
        toks = name_tokens(r.get("name"))
        if len(toks) >= 2:
            by_weak[(r.get("institution"), toks[-1], toks[0][0])].append(n)
    seen: set[frozenset] = set()
    for check, groups, sev in (("F4_dup_same_name", by_name, ERROR), ("F4_dup_same_url", by_url, ERROR),
                               ("F4_dup_name_variant", by_weak, WARN), ("F4_same_name_other_inst", by_name_any, WARN)):
        for key, ns in groups.items():
            ids = frozenset(ns)
            if len(ids) < 2 or ids in seen:
                continue
            seen.add(ids)
            people = "; ".join(_who(rows[n]) for n in sorted(ids))
            yield V(check, sev, people, f"key={key}")


_EMPLOY = re.compile(r"Employment: (?P<org>[^|\n]+?) \((?P<loc>[^()]*)\)(?: \| (?P<role>[^|\n]*?))?"
                     r"(?: \| (?P<start>\d{4}|\?)-(?P<end>\d{4}|present)?)?(?= \||\n|$)")


def record_employments(text: str) -> list[dict]:
    """Employment entries of a stored ORCID record summary ("Employment: Org (City, Region, CC) | role | 2016-")."""
    out = []
    for m in _EMPLOY.finditer(text or ""):
        cc = m.group("loc").split(",")[-1].strip().upper()
        end = m.group("end")
        out.append({"org": m.group("org").strip(), "cc": cc, "role": (m.group("role") or "").strip(),
                    "current": end in (None, "present") or int(end) >= 2025})
    return out


def check_identity(rows: list[dict], ctx: Ctx) -> Iterable[V]:
    """ORCID/OpenAlex evidence: the record must be this US/CA professor's. A record whose current jobs are all
    outside the US/Canada is a namesake (cand 8250: a Comilla University professor exported at NDSU; cand 20446:
    a Dhaka physiotherapist / Glasgow PhD student exported at Cornell)."""
    for r in rows:
        url = r.get("evidence_url") or ""
        if not is_api_url(url):
            continue
        emps = [e for t in ctx.api_texts(url) for e in record_employments(t)]
        cur = [e for e in emps if e["current"]]
        if cur and not any(e["cc"] in ("US", "CA") for e in cur):
            yield V("F7_record_current_job_outside_us_ca", ERROR, _who(r),
                    "; ".join(f"{e['org']} ({e['cc']}) {e['role'][:40]}" for e in cur[:2]) + f" :: {url}")


_RANGE_END = re.compile(r"\b(?:19|20)\d\d\s*[-–]\s*((?:19|20)\d\d)\b")
_SENIOR = re.compile(r"(?i)\b(associate|full|distinguished|chair|endowed)\b|^\s*professor\b")


def undergrad_end_year(r: dict) -> int | None:
    """Year the BD bachelor's ended: undergrad_year, else the end of a 'YYYY-YYYY' range in a bachelor quote."""
    y = (r.get("undergrad_year") or "").strip()
    if y.isdigit():
        return int(y)
    q = r.get("evidence_quote") or ""
    if r.get("origin_basis") in ("bd_undergrad", "both") and re.search(r"(?i)bachelor|\bB\.?\s?Sc|\bB\.?S\b|\bBBA|MBBS|B\.?\s?Pharm", q):
        ends = [int(m.group(1)) for m in _RANGE_END.finditer(q)]
        return max(ends) if ends else None
    return None


def check_timeline(rows: list[dict], this_year: int | None = None) -> Iterable[V]:
    """A professor needs a PhD after the bachelor's: a tenure-track title < 5 years after the BD bachelor's (senior
    titles < 9) is a namesake match more often than a prodigy (rehome_by_listing moved a 2017-2022 AUST BSc to an
    Assistant Professor of IT, cand 19454)."""
    from datetime import date
    this_year = this_year or date.today().year
    for r in rows:
        y = undergrad_end_year(r)
        if not y:
            continue
        t = r.get("title") or ""
        gap = this_year - y
        if r.get("role_type") == "tenure-track/tenured" and (gap < 5 or (_SENIOR.search(t) and gap < 9)):
            yield V("F8_timeline_implausible", WARN, _who(r), f"bachelor's ended {y}, now {t!r} :: {r.get('evidence_url')}")


# A navigation / directory label, not a department ("Department Website", "Faculty and Staff Directory",
# "UTEP Faculty Profiles", "About", "Visit X's website"): the link text that led the crawler to a directory page.
JUNK_DEPT = re.compile(r"(?i)\b(website|directory|directories|profiles?|faculty\s*(?:and|&|/)\s*staff|staff|people of|"
                       r"our people|our team|members|employee|login|contact|news|events|search|menu|listing|learn about|"
                       r"explore|visit|click|home ?page)\b|^\s*(about|home|people|faculty|certificate|index|overview)\s*$")


def check_departments(rows: list[dict]) -> Iterable[V]:
    for r in rows:
        d = (r.get("department") or "").strip()
        if d and JUNK_DEPT.search(d):
            yield V("F9_department_junk", ERROR, _who(r), f"department={d!r}")
        elif not d:
            yield V("F9_department_blank", WARN, _who(r), f"evidence={r.get('evidence_url', '')[:60]}")


def check_columns(cols: list[str], which: str) -> Iterable[V]:
    for c in cols:
        if FORBIDDEN_COL.search(c):
            yield V("F0_forbidden_column", ERROR, which, c)


# ------------------------------------------------------------------ unconfirmed + cross-file + history

def _pkey(r: dict) -> tuple[str, str]:
    return name_key(r.get("name")), (r.get("institution") or "").lower()


def check_unconfirmed(rows: list[dict], faculty: list[dict]) -> Iterable[V]:
    fac = {_pkey(r) for r in faculty}
    for r in rows:
        reason, verdict = (r.get("reason") or "").split(":")[0].strip(), r.get("verdict")
        if reason not in UNCONFIRMED_REASONS:
            yield V("U1_unknown_reason", ERROR, _who(r), f"reason={r.get('reason')!r}")
        if verdict not in ("bd_origin", "insufficient"):
            yield V("U1_verdict", ERROR, _who(r), f"verdict={verdict!r}")
        if (verdict == "insufficient") != (reason == "insufficient_evidence"):
            yield V("U1_reason_vs_verdict", ERROR, _who(r), f"{verdict}/{reason}")
        t = r.get("title") or ""
        if reason == "excluded_title" and not EXCLUDED_TITLE.search(t) and FACULTY_TITLE.search(t):
            yield V("U1_excluded_but_faculty_title", ERROR, _who(r), f"title={t!r} role_type={r.get('role_type')!r}")
        if reason == "role_unknown" and FACULTY_TITLE.search(t) and not EXCLUDED_TITLE.search(t):
            yield V("U1_role_unknown_but_faculty_title", ERROR, _who(r), f"title={t!r}")
        if verdict == "bd_origin" and reason in ("excluded_title", "role_unknown") and r.get("confidence") in (
                "High", "Medium") and not t:
            yield V("U1_bd_origin_no_title", WARN, _who(r), f"{reason}: needs a title lookup (fill-roles)")
        if _pkey(r) in fac:
            yield V("X1_in_both_files", ERROR, _who(r), f"reason={reason}")


def _same_person_loose(a: dict, b: dict) -> bool:
    """Rename between exports ("Abul B. M. Baki" -> "Abul Basar Baki", "KMA Solaiman" -> 'Khaled "KMA" Solaiman')."""
    if (a.get("institution") or "").lower() != (b.get("institution") or "").lower():
        return False
    if _identity_urls(a) & _identity_urls(b):
        return True
    ta, tb = name_tokens(a.get("name")), name_tokens(b.get("name"))
    if not ta or not tb or ta[-1] != tb[-1]:
        return False
    if bool(set(ta[:-1]) & set(tb[:-1])) or ta[0][0] == tb[0][0] or len(ta) == 1 or len(tb) == 1:
        return True
    # initials vs full given names: "AKM R. Bashar" ~ "A K M Raquibul Bashar" (R. = Raquibul)
    ia, ib = _given_initials(a.get("name")), _given_initials(b.get("name"))
    return bool(ia & {t[0] for t in tb[:-1]}) and bool(ib & {t[0] for t in ta[:-1]}) or bool(ia & ib - {"m"})


def _given_initials(name: str | None) -> set[str]:
    """First letters of every given-name token, initials included ("AKM R. Bashar" -> {a, r})."""
    toks = re.findall(r"[a-z]+", fold(name or ""))[:-1]
    return {t[0] for t in toks if t not in HONORIFICS}


def check_lost(faculty: list[dict], unconfirmed: list[dict], ctx: Ctx) -> Iterable[V]:
    """No verified bd_origin person disappears between exports. Moved to unconfirmed = WARN (with reason);
    gone from both files = ERROR. Renames and rehomes (same name, new institution) are not losses."""
    if not ctx.prev_faculty:
        return
    cur = {_pkey(r) for r in faculty}
    cur_names = {_pkey(r)[0] for r in faculty}
    by_inst = defaultdict(list)
    for r in faculty:
        by_inst[(r.get("institution") or "").lower()].append(r)
    unc = {_pkey(r): r for r in unconfirmed}
    unc_names = {_pkey(r)[0]: r for r in unconfirmed}
    for r in ctx.prev_faculty:
        k = _pkey(r)
        if k in cur or k[0] in cur_names:
            continue
        if any(_same_person_loose(r, c) for c in by_inst[k[1]]):
            continue
        if k[0] in ctx.removed_names:
            yield V("L1_removed_on_purpose", WARN, _who(r), f"in an archive of deliberately removed candidates "
                                                             f"(data/work/*_removed.json) since {ctx.prev_label}")
            continue
        u = unc.get(k) or unc_names.get(k[0])
        if u:
            yield V("L1_moved_to_unconfirmed", WARN, _who(r), f"reason={u.get('reason')} (since {ctx.prev_label})")
        else:
            yield V("L1_lost", ERROR, _who(r), f"in faculty.csv at {ctx.prev_label}, now in neither file")


# ------------------------------------------------------------------ driver

def read_csv(path: Path) -> tuple[list[str], list[dict]]:
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        return list(rd.fieldnames or []), list(rd)


def run(faculty: list[dict], unconfirmed: list[dict], ctx: Ctx, cols: dict[str, list[str]] | None = None) -> list[V]:
    out: list[V] = []
    for which, cs in (cols or {}).items():
        out += check_columns(cs, which)
    out += check_titles(faculty)
    out += check_quotes(faculty, ctx)
    out += check_basis(faculty)
    out += check_institutions(faculty, ctx)
    out += check_identity(faculty, ctx)
    out += check_timeline(faculty)
    out += check_bd_hosted(faculty)
    out += check_departments(faculty)
    out += check_inst_link(faculty, ctx)
    out += check_duplicates(faculty)
    out += check_unconfirmed(unconfirmed, faculty)
    out += check_lost(faculty, unconfirmed, ctx)
    return out


def report(vs: list[V], n_fac: int, n_unc: int, max_examples: int = 15) -> str:
    by = defaultdict(list)
    for v in vs:
        by[(v.check, v.severity)].append(v)
    lines = [f"# QA invariants", "", f"faculty.csv rows: {n_fac} · candidates_unconfirmed.csv rows: {n_unc}", "",
             "| check | severity | count |", "|---|---|---|"]
    for (c, s), l in sorted(by.items(), key=lambda kv: (kv[0][1] != ERROR, kv[0][0])):
        lines.append(f"| {c} | {s} | {len(l)} |")
    if not vs:
        lines.append("| (none) | | 0 |")
    for (c, s), l in sorted(by.items(), key=lambda kv: (kv[0][1] != ERROR, kv[0][0])):
        lines += ["", f"## {c} ({s}, {len(l)})", ""]
        lines += [f"- {v.who} :: {v.detail}" for v in l[:max_examples]]
        if len(l) > max_examples:
            lines.append(f"- … {len(l) - max_examples} more")
    return "\n".join(lines) + "\n"


def _ro_connect(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=60)
    con.row_factory = sqlite3.Row
    return con


def live_ctx(con: sqlite3.Connection, home: Path, faculty: list[dict], prev_ref: str | None) -> Ctx:
    from ..crawler import read_text
    from ..merge.export import note_sources, _norm_url    # locating the stored record copies only

    want = {_norm_url(r["evidence_url"]) for r in faculty if r.get("evidence_url")}
    api: dict[str, list[str]] = defaultdict(list)
    for m in con.execute("SELECT cand_id, orcid, openalex_id, source_note FROM candidates "
                         "WHERE source_note IS NOT NULL AND source_note != ''"):
        for src, texts in note_sources(m):
            if (k := _norm_url(src)) in want:
                api[k] += texts
    def page_text(url: str) -> str | None:
        t = read_text(url)
        if t is None and not is_api_url(url):     # evidence recorded under the post-redirect URL
            # pages.final_url has no index: a full scan, so only for the few misses
            row = con.execute("SELECT url FROM pages WHERE final_url = ? AND status='ok' LIMIT 1", (url,)).fetchone()
            t = read_text(row["url"]) if row else None
        return t

    insts, doms = set(), {}
    for r in con.execute("SELECT name, country, primary_domain, extra_domains FROM institutions"):
        insts.add((r["name"], r["country"]))
        try:
            extra = json.loads(r["extra_domains"] or "[]")
        except ValueError:
            extra = []
        doms.setdefault((r["name"], r["country"]), []).extend(d.lower() for d in [r["primary_domain"], *extra] if d)
    prev, label = _prev_faculty(home, faculty, prev_ref)
    removed = set()
    for f in (home / "data" / "work").glob("*_removed.json"):   # Agent 4's namesake/foreign-only archives
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        for c in (d.get("candidates", []) if isinstance(d, dict) else d):
            if isinstance(c, dict) and c.get("name"):
                removed.add(name_key(c["name"]))
    return Ctx(page_text=page_text, api_texts=lambda u: api.get(_norm_url(u), []), institutions=insts, inst_domains=doms,
               prev_faculty=prev, prev_label=label, removed_names=removed)


def _prev_faculty(home: Path, faculty: list[dict], ref: str | None) -> tuple[list[dict] | None, str]:
    """The newest committed faculty.csv that differs from the current one (or `ref`)."""
    git = ["git", "-C", str(home)]
    try:
        refs = [ref] if ref else subprocess.run(git + ["log", "--format=%h", "-n", "20", "--", "data/out/faculty.csv"],
                                                capture_output=True, text=True, check=True).stdout.split()
        cur = {tuple(sorted(r.items())) for r in faculty}
        for h in refs:
            body = subprocess.run(git + ["show", f"{h}:data/out/faculty.csv"], capture_output=True, text=True,
                                  check=True).stdout
            rows = list(csv.DictReader(io.StringIO(body)))
            if ref or {tuple(sorted(r.items())) for r in rows} != cur:
                return rows, h
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return None, ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bdfc.qa.invariants")
    home = Path(os.environ.get("BDFC_HOME", Path(__file__).resolve().parents[2]))
    ap.add_argument("--out", type=Path, default=home / "data" / "out")
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("BDFC_DB", home / "data" / "census.db")))
    ap.add_argument("--prev-ref", help="git ref of the previous export (default: newest differing commit)")
    ap.add_argument("--report", type=Path, help="write the markdown report here (default: stdout)")
    ap.add_argument("--json", action="store_true", help="print violations as JSON lines")
    ap.add_argument("--errors", action="store_true", help="also print one 'errors: check=n, ...' line")
    a = ap.parse_args(argv)
    fcols, fac = read_csv(a.out / "faculty.csv")
    ucols, unc = read_csv(a.out / "candidates_unconfirmed.csv")
    con = _ro_connect(a.db)
    vs = run(fac, unc, live_ctx(con, home, fac, a.prev_ref), {"faculty.csv": fcols, "candidates_unconfirmed.csv": ucols})
    if a.json:
        for v in vs:
            print(json.dumps(v.__dict__, ensure_ascii=False))
    else:
        md = report(vs, len(fac), len(unc))
        if a.report:
            a.report.write_text(md)
            print(f"wrote {a.report}: " + ", ".join(f"{c}={n}" for c, n in Counter(v.check for v in vs).most_common()))
        else:
            sys.stdout.write(md)
    if a.errors:
        errs = Counter(v.check for v in vs if v.severity == ERROR)
        print("errors: " + (", ".join(f"{c}={n}" for c, n in errs.most_common()) or "none"))
    return 1 if any(v.severity == ERROR for v in vs) else 0


if __name__ == "__main__":
    sys.exit(main())
