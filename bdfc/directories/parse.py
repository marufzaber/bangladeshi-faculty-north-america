"""Generic, site-agnostic parsing of faculty directory HTML.

parse_listing(html, base_url) -> list[Entry]   people on the page (name, title, profile URL, section)
more_pages(html, base_url)    -> list[str]     pagination / A–Z / "view all" pages of the same directory
page_links(html, base_url)    -> list[(url, text)]

Listing detection finds *repeated records*: sibling elements with the same tag/class signature
(cards, table rows, list items, Drupal views-rows, WordPress/Cascade/OmniUpdate blocks) of which
most contain a person-like name. JSON-LD Person objects and plain "name link" lists are fallbacks.
"""
from __future__ import annotations

import copy
import json
import re
import threading
from collections import OrderedDict
from bisect import bisect_left
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

import lxml.html
from lxml import etree

from .net import is_blocked


@dataclass
class Entry:
    name: str
    title: str | None = None
    profile_url: str | None = None
    department: str | None = None
    context: str | None = None   # nearest section heading, e.g. "Emeriti"
    education: str | None = None # raw degree text when the directory prints it (course catalogs)


# ------------------------------------------------------------------------------------------ names
_HONORIFIC = re.compile(r"^(?:dr\.?|prof\.?|professor|mr\.?|mrs\.?|ms\.?|mx\.?|professeure?|pr\.?)\s+", re.I)
_DEGREES = (r"ph\.?\s?d\.?|m\.?\s?d\.?|d\.?\s?phil\.?|m\.?s\.?|m\.?a\.?|m\.?sc\.?|b\.?sc\.?|mba|mph|msc|ms|"
            r"m\.?p\.?h\.?|d\.?d\.?s\.?|dmd|d\.?m\.?d\.?|pharm\.?\s?d\.?|dnp|rn|faan|facp|facs|frcpc|frcsc|"
            r"p\.?\s?eng\.?|p\.?e\.?|jd|j\.?d\.?|llm|ll\.?m\.?|ed\.?d\.?|psy\.?d\.?|dvm|d\.?v\.?m\.?|mbbs|"
            r"m\.?b\.?b\.?s\.?|fcps|frcp|frcs|mrcp|cpa|cfa|abpp|lcsw|aprn|np|pa-c|otr|dpt|ccc-slp|mfa|dma|"
            r"jr\.?|sr\.?|ii|iii|iv")
_DEG_TAIL = re.compile(rf"(?:(?:\s*,\s*|\s+)(?:{_DEGREES}))+\s*$", re.I)  # needs a separator: "Adams" stays
_DEG_TAIL_BUGGY = re.compile(rf"(?:\s*,?\s*(?:{_DEGREES}))+\s*$", re.I)  # pre-fix rule, used only to repair stored names
_PARTICLES = {"de", "da", "das", "do", "dos", "del", "della", "der", "den", "van", "von", "la", "le",
              "du", "di", "bin", "binti", "al", "el", "ibn", "e", "y", "st.", "ter", "ten", "zu", "abu"}
_NOT_NAME = set("""
faculty staff people directory department departments school college university home about contact
research news events event more read view profile profiles email phone office search menu apply give
giving admissions admission program programs center centre hours course courses login library
services student students alumni careers calendar resources our all back next previous page map visit
website lab labs group cv publications teaching overview welcome information info emeriti emeritus
adjunct affiliated affiliate administration leadership graduate undergraduate degree degrees
department's areas area interests award awards spotlight story stories video gallery skip content
main navigation toggle close open share print subscribe donate support help privacy policy accessibility
copyright terms jobs employment directions campus division institute science sciences engineering
medicine health arts studies professor professors lecturer lecturers instructor chair director
assistant clinical tenure track postdoctoral postdocs fellows fellowship scholars visitors
location locations mission vision history team members member committee board council council's
twitter facebook linkedin instagram youtube biography bio full list a-z az filter sort reset show
hide click here learn find select submit today week month year spring fall summer winter
the my your this that these what how why who where when welcome happiness great best new
""".split())


_NONNAME = frozenset(
    w for line in (Path(__file__).parent / "data" / "nonname_words.txt").read_text().splitlines()
    if not line.startswith("#") for w in line.split())


def is_wordy(name: str) -> bool:
    """True if every token of `name` is a common program/page word ("Business Analytics")."""
    toks = [t.lower().strip(".,()'\"") for t in name.split()]
    toks = [t for t in toks if t and t not in _PARTICLES]
    return bool(toks) and all(t in _NONNAME or t in _NOT_NAME for t in toks)


def _wordy_group(entries) -> bool:
    return sum(1 for e in entries if is_wordy(e.name)) >= 0.4 * len(entries)


@lru_cache(maxsize=65_536)  # pure; called ~150x per directory page
def clean_name(s: str) -> str:
    s = re.sub(r"\s+", " ", s or "").strip(" \t\n,;:|•·-–—")
    s = _HONORIFIC.sub("", s)
    s = _DEG_TAIL.sub("", s).strip(" ,")
    # "Last, First M." -> "First M. Last"
    m = re.fullmatch(r"([^,]+),\s*([^,]+)", s)
    if m and len(m.group(1).split()) <= 3 and len(m.group(2).split()) <= 3:
        second = m.group(2).strip()
        if TITLE_WORDS.search(second) and not TITLE_WORDS.search(m.group(1)):
            s = _HONORIFIC.sub("", m.group(1)).strip()  # "Dr. Hossain Ahmed, Assistant Professor"
        elif re.fullmatch(r"[A-Z][A-Za-z]{0,3}\.(?:[A-Za-z]{1,3}\.?)*|[A-Z]{2,6}", second):
            s = m.group(1)  # "Kelsey R. Wilson, D.O." / ", FRCSC": a credential we don't know, not a first name
        else:
            s = f"{second} {m.group(1)}"
    return s.strip()


@lru_cache(maxsize=65_536)  # pure; called ~150x per directory page
def looks_like_name(raw: str) -> bool:
    if not raw or len(raw) > 70 or any(ch.isdigit() for ch in raw) or "@" in raw:
        return False
    s = clean_name(raw)
    toks = s.split()
    if not 2 <= len(toks) <= 6:
        return False
    caps = 0
    for t in toks:
        tl = t.lower().strip(".,()\"'")
        if tl in _NOT_NAME:
            return False
        if tl in _PARTICLES:
            continue
        core = t.strip("()\"'“”")
        if not core or not re.fullmatch(r"[^\W\d_](?:[^\W\d_]|[.'’\-])*", core):
            return False
        if core[0].isupper():
            caps += 1
        else:
            return False
    return caps >= 2


# ------------------------------------------------------------------------------------------ titles
TITLE_WORDS = re.compile(
    r"\b(professor|prof\.|professeure?|lecturer|instructor|chair|dean|director|emerit\w*|fellow|"
    r"scientist|researcher|research associate|postdoc\w*|post-doctoral|student|candidate|staff|"
    r"coordinator|manager|administrator|specialist|advisor|adviser|librarian|scholar|physician|"
    r"faculty|chargée? de cours|chercheur\w*|head|provost|president|investigator|clinician|"
    r"assistant|associate|technician|engineer)\b", re.I)
_TITLE_CLASS = re.compile(r"title|position|job|rank|role|appointment|designation|faculty-type|subtitle|"
                          r"field--name-field-(?:title|position|rank)", re.I)
_NAME_CLASS = re.compile(r"(?:^|[-_ ])(?:name|fullname|full-name|person-name|title-name|people-name|"
                         r"profile-name|faculty-name|staff-name|card-title|card__title|listitem-title|listitem-name)(?:$|[-_ ])", re.I)
_DEPT_CLASS = re.compile(r"department|dept|unit|division|program|affiliation", re.I)

BLOCK_TAGS = {"p", "div", "li", "tr", "td", "th", "dd", "dt", "h1", "h2", "h3", "h4", "h5", "h6", "br",
              "section", "article", "header", "footer", "ul", "ol", "table", "figure", "figcaption",
              "address", "blockquote", "span_block"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_DROP = ("//script|//style|//noscript|//template|//svg|//iframe|//form//select|"
         "//*[contains(concat(' ',normalize-space(@class),' '),' field__label ')]|"
         "//*[contains(concat(' ',normalize-space(@class),' '),' field-label ')]|"
         "//*[contains(concat(' ',normalize-space(@class),' '),' sr-only ')]|"
         "//*[contains(concat(' ',normalize-space(@class),' '),' visually-hidden ')]|"
         "//*[contains(concat(' ',normalize-space(@class),' '),' screen-reader-text ')]|"
         "//*[contains(concat(' ',normalize-space(@class),' '),' element-invisible ')]")
_CHROME = ("//nav|//*[@role='navigation']|//*[@role='banner']|//footer|//*[@role='contentinfo']|"
           "//*[contains(concat(' ',normalize-space(@class),' '),' breadcrumb')]")

PROFILE_LINK_TEXT = re.compile(r"^\s*(view|full|see|read)?\s*(full\s*)?(profile|bio|biography|more|details|"
                               r"faculty page|homepage|website|page)\b", re.I)
_BAD_HREF = re.compile(r"^(mailto:|tel:|javascript:|#|data:|sms:)", re.I)
_BAD_EXT = re.compile(r"\.(jpe?g|png|gif|svg|webp|ics|vcf|zip|docx?|pptx?|xlsx?|mp4|mp3)(\?|$)", re.I)


def _lines(el) -> list[str]:
    """Visible text of an element split into lines at block boundaries."""
    out, buf = [], []

    def flush():
        t = re.sub(r"\s+", " ", "".join(buf)).strip()
        if t:
            out.append(t)
        buf.clear()

    def walk(e):
        tag = e.tag if isinstance(e.tag, str) else ""
        if tag in BLOCK_TAGS:
            flush()
        if e.text and tag:
            buf.append(e.text)
        for c in e:
            walk(c)
            if c.tail:
                buf.append(c.tail)
        if tag in BLOCK_TAGS:
            flush()

    walk(el)
    flush()
    return out


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.text_content() or "").strip()


def unwrap(u: str) -> str:
    """Undo e-mail link wrappers so we never send requests to the wrapper or past it to a blocked site:
    Outlook SafeLinks (?url=...), Proofpoint URL Defense v2 (?u=...) and v3 (/v3/__URL__;...)."""
    for _ in range(3):
        try:
            s = urlsplit(u)
            host = (s.hostname or "").lower()
        except ValueError:   # malformed href ('http://[...': Invalid IPv6 URL): leave it, callers skip it
            break
        q = dict(parse_qsl(s.query))
        if host.endswith("safelinks.protection.outlook.com") and q.get("url"):
            u = q["url"]
        elif host.endswith("urldefense.proofpoint.com") and q.get("u"):
            u = q["u"].replace("-", "%").replace("_", "/")
            from urllib.parse import unquote
            u = unquote(u)
        elif host.endswith("urldefense.com") and s.path.startswith("/v3/__"):
            u = s.path[len("/v3/__"):].split("__;")[0] + (("?" + s.query) if s.query and "__;" not in s.path else "")
        else:
            break
    return u


def _abs(href: str | None, base: str) -> str | None:
    if not href:
        return None
    return _abs_cached(href, base)


# Known per-site link quirks: a relative href that urljoin resolves one segment too high. USM's directory prints
# 'index.php/SPECIAL_LINK<First.Last>FREEMississippi' links on /faculty-directory/index.php pages; resolved against the
# page URL they lose 'index.php/' and 404 (711 listings, found by the 404 class check 2026-12-03).
_SITE_FIXES = [(re.compile(r"^(https?://www\.usm\.edu/faculty-directory)/(SPECIAL_LINK)"), r"\1/index.php/\2")]


def fix_site_url(u: str) -> str:
    for rx, repl in _SITE_FIXES:
        u = rx.sub(repl, u)
    return u


@lru_cache(maxsize=50_000)
def _abs_cached(href: str, base: str) -> str | None:
    if _BAD_HREF.match(href.strip()):
        return None
    try:
        u = unwrap(urljoin(base, href.strip()))
        urlsplit(u)
    except ValueError:   # 'http://[...': Invalid IPv6 URL. A bad link is skipped, never fails the institution
        return None
    if not u.startswith(("http://", "https://")) or _BAD_EXT.search(u) or is_blocked(u):
        return None
    s = urlsplit(u)
    u2 = fix_site_url(u)
    if u2 != u:
        s = urlsplit(u2)
    if "/cdn-cgi/" in s.path:   # Cloudflare e-mail obfuscation (/cdn-cgi/l/email-protection): never a profile
        return None
    return urlunsplit((s.scheme, s.netloc.lower(), s.path or "/", s.query, ""))


def _load(html: str):
    if not html or not html.strip():
        return None
    try:
        doc = lxml.html.fromstring(html.encode("utf-8", "replace") if isinstance(html, str) else html)
    except (etree.ParserError, ValueError):
        return None
    for e in doc.xpath(_DROP):
        e.drop_tree()
    return doc


def _cls(el) -> str:
    return (el.get("class") or "") + " " + (el.get("id") or "")


# ------------------------------------------------------------------------------------------ records
_CARD_NOISE = re.compile(r"^\W*(show|view|see|read|more|click|email|e-mail|phone|office|photo|image|picture|headshot|skip|contact|"
                         r"profile|website|link|expand|open|close)\b", re.I)


def _record(el, base: str) -> Entry | None:
    """Extract one person from a record element, or None."""
    txt = _text(el)
    if not txt or len(txt) > 2500:
        return None
    links = [a for a in (el.xpath("self::a|.//a[@href]") or [])]
    name_el = None
    # 1. explicit name element (class), 2. headings, 3. strong/b, 4. name-like link, 5. first line
    for cand in el.xpath(".//*[@class]"):
        if _NAME_CLASS.search(cand.get("class") or "") and looks_like_name(_text(cand)):
            name_el = cand
            break
    if name_el is None:
        for cand in el.xpath(".//h1|.//h2|.//h3|.//h4|.//h5|.//h6|.//strong|.//b|.//a[@href]"):
            if looks_like_name(_text(cand)):
                name_el = cand
                break
    name = None
    if name_el is not None:
        name = clean_name(_text(name_el))
    else:
        ls = _lines(el)
        if ls and looks_like_name(ls[0]):
            name = clean_name(ls[0])
        else:   # widget cards open with button/screen-reader text ("Show more about Dr. X"): first name-like of a few lines
            for l in ls[1:5]:
                if not _CARD_NOISE.match(l) and looks_like_name(l):
                    name = clean_name(l)
                    break
    if not name:
        return None
    # names that link to several people's names are lists, not records
    if sum(1 for a in links if looks_like_name(_text(a)) and clean_name(_text(a)) != name) >= 2:
        return None

    # profile URL: the name's own link, unless another link in the record is clearly the person's page
    url = None
    if name_el is not None:
        a = name_el if name_el.tag == "a" else (name_el.xpath(".//a[@href]") or name_el.xpath("ancestor::a[@href]") or [None])[0]
        if a is not None:
            url = _abs(a.get("href"), base)
    best = max(((_person_url_score(u, name), u) for u in (_abs(a.get("href"), base) for a in links) if u),
               default=(None, None))
    if best[1] and (url is None or best[0] > _person_url_score(url, name)):
        url = best[1]
    if url is None:
        for a in links:
            if PROFILE_LINK_TEXT.match(_text(a) or a.get("title") or a.get("aria-label") or ""):
                url = _abs(a.get("href"), base)
                if url:
                    break
    if url is None:
        for a in links:
            u = _abs(a.get("href"), base)
            if u and not u.lower().endswith(".pdf") and urlsplit(u).netloc == urlsplit(base).netloc:
                url = u
                break

    # title: classed element first, else title-ish lines after the name
    title = None
    for cand in el.xpath(".//*[@class]"):
        c = cand.get("class") or ""
        if _TITLE_CLASS.search(c) and not _NAME_CLASS.search(c) and cand is not name_el:
            t = _text(cand)
            if t and t != name and len(t) < 300 and not looks_like_name(t):
                title = t
                break
    if title is None:
        ls = _lines(el)
        tl = [l for l in ls if l != name and len(l) < 200 and TITLE_WORDS.search(l)
              and (clean_name(l) != name or "," in l) and "@" not in l]
        if tl:
            title = "; ".join(tl[:3])
    dept = None
    for cand in el.xpath(".//*[@class]"):
        if _DEPT_CLASS.search(cand.get("class") or "") and cand is not name_el:
            t = _text(cand)
            if t and len(t) < 200 and t != title and t != name:
                dept = t
                break
    return Entry(name=name, title=title, profile_url=url, department=dept)


_PROGRAM_URL = re.compile(r"(residency|fellowship|program|programs|department|course|courses|news|event|"
                          r"apply|admission|degree|research-areas?|labs?/?$)", re.I)


def _person_url_score(u: str, name: str) -> int:
    """How much `u` looks like this person's own page (name tokens in the path, profile-ish path)."""
    path = urlsplit(u).path.lower()
    toks = [t for t in re.split(r"[^a-z]+", name.lower()) if len(t) >= 3]
    sc = 2 * sum(1 for t in toks if t in path)
    if _PROFILE_PATH.search(path):
        sc += 1
    if _PROGRAM_URL.search(path):
        sc -= 3
    if path.endswith(".pdf"):
        sc -= 2
    return sc


_EDU_START = re.compile(
    r"[;,.]?\s*\b(?:B\.?\s?S\.?|B\.?\s?A\.?|B\.?\s?Sc\.?|B\.?\s?E\.?|B\.?\s?Tech\.?|BBA|MBBS|BDS|"
    r"M\.?\s?S\.?|M\.?\s?A\.?|M\.?\s?Sc\.?|M\.?\s?Ed\.?|MBA|MPH|MFA|M\.?\s?Phil\.?|Ph\.?\s?D\.?|Ed\.?\s?D\.?|"
    r"D\.?\s?Phil\.?|J\.?\s?D\.?|D\.?\s?M\.?\s?A\.?|Pharm\.?\s?D\.?|DNP|DPT|M\.?\s?D\.?|BSN|MSN|B\.?\s?F\.?\s?A\.?|"
    r"B\.?\s?Ed\.?|B\.?\s?Mus\.?|M\.?\s?Mus\.?|D\.?\s?M\.?\s?D\.?|D\.?\s?D\.?\s?S\.?|LL\.?\s?[BM]\.?|M\.?\s?P\.?\s?H\.?|"
    r"M\.?\s?S\.?\s?W\.?|M\.?\s?B\.?\s?A\.?|Psy\.?\s?D\.?|D\.?\s?B\.?\s?A\.?|Ed\.?\s?S\.?)\s*[,(:]\s*[A-Z]")
_FIELD_LABEL = re.compile(r"^\s*(title|position|rank|role|appointment|job title|department|dept\.?|unit|program)\s*:\s*", re.I)
GENERIC_DEPT = re.compile(r"^\s*(all( profiles| people| faculty)?|profiles?|faculty|faculty (&|and) staff|staff|people|"
                          r"directory|faculty directory|people directory|a-z|a ?- ?z|a to z|contacts?|our people|"
                          r"our faculty|home|search|results?|filter by:?|view all)\s*$", re.I)


def split_title(title: str | None, name: str) -> tuple[str | None, str | None]:
    """Split a raw catalog line into (title, education):
    'KUDDUS, Ruhul H. (2003); Professor, B.S., Rajendra College ...' -> ('Professor', 'B.S., Rajendra College ...')."""
    if not title:
        return title, None
    t = re.sub(r"\s+", " ", title).strip()
    toks = name.split()
    if toks:
        last, first = re.escape(toks[-1]), re.escape(toks[0])
        t = re.sub(rf"^\s*(?:{last},\s*{first}[^;,()]*|{re.escape(name)})\s*", "", t, flags=re.I)
        t = re.sub(re.escape(name), " ", t, flags=re.I)  # "Cisterna GoldMaria Cisterna Gold, Associate ..."
        # leading leftovers made only of the person's name tokens ("Cisterna Gold, Associate Professor")
        name_toks = {x.lower().strip(".,") for x in toks}
        lead = re.match(r"^\s*((?:[\w.'\-]+\s*){1,4}),\s*", t)
        if lead and all(w.lower().strip(".,") in name_toks for w in lead.group(1).split()):
            t = t[lead.end():]
    t = _FIELD_LABEL.sub("", t)
    t = re.sub(r"\(\s*(?:19|20)\d\d\s*\)", "", t)
    edu = None
    m = _EDU_START.search(t)
    if m:
        edu, t = t[m.start():].lstrip(";,. "), t[: m.start()]
    t = re.sub(r"\s+", " ", t).strip(" ;,.-–—:")
    return (t or None), edu


# A navigation / directory label, not a unit name ("Department Website", "Faculty and Staff Directory", "UTEP Faculty
# Profiles", "Explore EECS"). Kept identical to bdfc.qa.invariants.JUNK_DEPT (a test asserts it).
JUNK_UNIT = re.compile(r"(?i)\b(website|directory|directories|profiles?|faculty\s*(?:and|&|/)\s*staff|staff|people of|"
                       r"our people|our team|members|employee|login|contact|news|events|search|menu|listing|learn about|"
                       r"explore|visit|click|home ?page)\b|^\s*(about|home|people|faculty|certificate|index|overview)\s*$")

# Generic link labels that are no unit either (not in qa's JUNK_DEPT): "Learn More", "Leadership", "Faculty List", our own
# catalog marker, "Departments, Institutes, Centres and Other Units".
GENERIC_UNIT = re.compile(r"(?i)^\s*(search|learn more|read more|view (all|more)|more|details?|leadership|resources|"
                          r"faculty list|course catalog faculty|our faculty|find (a )?(faculty|experts?)|"
                          r"departments?,? .*units?|departments and (programs|centers)|academic (units|departments))\s*$")

_URL_STOP = {"search", "learn", "more", "leadership", "resources", "list", "all", "people", "person", "faculty", "staff", "directory", "directories", "profiles", "profile", "our",
             "the", "meet", "and", "of", "list", "listing", "members", "employees", "about", "contact", "connect",
             "academics", "academic", "department", "departments", "home", "index", "php", "html", "htm", "aspx",
             "who", "we", "are", "view", "find", "an", "expert", "experts", "core", "emeriti", "emeritus", "full", "time"}


def unit_from_url(url: str | None) -> str | None:
    """'.../connect/all-architectural-studies-people/' -> 'Architectural Studies': the nearest path segment that still
    has a real word after dropping directory words. None when nothing is left."""
    try:
        segs = [x for x in urlsplit(url or "").path.split("/") if x]
    except ValueError:
        return None
    for seg in reversed(segs[-3:]):
        words = [w for w in re.split(r"[-_+.%\s]+", seg.lower()) if w and not w.isdigit()]
        words = [w for w in words if w not in _URL_STOP]
        if words and sum(map(len, words)) >= 4 and all(w.isalpha() for w in words):
            return " ".join(w.capitalize() for w in words)[:80]
    return None


def clean_unit(unit: str | None, url: str | None = None) -> str | None:
    """The unit name to store for a directory: the link text when it looks like a unit, else derived from the URL
    path, else None."""
    u = re.sub(r"\s+", " ", unit or "").strip()
    if u and not JUNK_UNIT.search(u) and not GENERIC_UNIT.match(u) and len(u) <= 200:
        return u
    return unit_from_url(url) if url else None


def clean_department(dept: str | None) -> str | None:
    if not dept:
        return None
    d = _FIELD_LABEL.sub("", re.sub(r"\s+", " ", dept)).strip(" ,;:|-–—")
    if d and (JUNK_UNIT.search(d) or GENERIC_UNIT.match(d)):
        return None
    if not d or GENERIC_DEPT.match(d) or len(d) > 150 or re.search(r"\b(title|e-?mail|phone|expertise)\s*:", d, re.I) \
            or "@" in d:
        return None
    return d


def _sig(el) -> str:
    cls = re.sub(r"\d+", "", el.get("class") or "")
    toks = sorted(t for t in cls.split() if not re.search(r"(odd|even|first|last|active|row-?$|item-?$)", t))
    return el.tag + "." + ".".join(toks[:4])


def _groups(doc):
    """Yield (container, [record elements]) for repeated sibling structures."""
    for parent in doc.iter():
        if not isinstance(parent.tag, str):
            continue
        kids = [k for k in parent if isinstance(k.tag, str)]
        if len(kids) < 2:
            continue
        by: dict[str, list] = {}
        for k in kids:
            by.setdefault(_sig(k), []).append(k)
        for sig, members in by.items():
            if len(members) >= 2:
                yield parent, members


class _LRU:
    """Small thread-safe LRU. Discovery and listing extraction parse the same directory pages, and
    more_pages / page_links / page_title each re-parsed the same HTML: profiling showed ~half the crawl
    CPU in repeated lxml parses of identical pages."""

    def __init__(self, size: int):
        self.size, self.d, self.lock = size, OrderedDict(), threading.Lock()

    def get(self, k):
        with self.lock:
            v = self.d.get(k, _MISS)
            if v is not _MISS:
                self.d.move_to_end(k)
            return v

    def put(self, k, v) -> None:
        with self.lock:
            self.d[k] = v
            self.d.move_to_end(k)
            while len(self.d) > self.size:
                self.d.popitem(last=False)


_MISS = object()
_LISTINGS = _LRU(2048)   # parse_listing results (small: Entry lists)
_DOCS = _LRU(16)         # read-only DOMs for more_pages / page_links / page_title


def _load_ro(html: str):
    """Cached _load for callers that never mutate the tree."""
    if not html:
        return _load(html)
    k = (hash(html), len(html))
    doc = _DOCS.get(k)
    if doc is _MISS:
        doc = _load(html)
        _DOCS.put(k, doc)
    return doc


def parse_listing(html: str, base_url: str) -> list[Entry]:
    if not html:
        return _parse_listing(html, base_url)
    k = (hash(html), len(html), base_url)
    v = _LISTINGS.get(k)
    if v is _MISS:
        v = _parse_listing(html, base_url)
        _LISTINGS.put(k, v)
    return [copy.copy(e) for e in v]


def _parse_listing(html: str, base_url: str) -> list[Entry]:
    doc = _load(html)
    if doc is None:
        return []
    out = _jsonld(html, base_url)
    for e in doc.xpath(_CHROME):
        e.drop_tree()

    order = {el: i for i, el in enumerate(doc.iter()) if isinstance(el.tag, str)}
    best: list[tuple[float, list, list[Entry]]] = []
    for parent, members in _groups(doc):
        recs = [(m, _record(m, base_url)) for m in members]
        good = [(m, r) for m, r in recs if r]
        if len(good) < 2 or len(good) < 0.5 * len(members) or _wordy_group([r for _, r in good]):
            continue
        n_title = sum(1 for _, r in good if r.title)
        n_url = sum(1 for _, r in good if r.profile_url)
        if n_title < 0.3 * len(good) and n_url < 0.5 * len(good) and len(good) < 5:
            continue
        score = len(good) * (1 + n_title / len(good))
        best.append((score, [m for m, _ in good], [r for _, r in good]))

    # keep non-overlapping groups, finest/strongest first
    best.sort(key=lambda t: -t[0])
    taken: set = set()
    chosen: list[tuple[list, list[Entry]]] = []
    for score, els, entries in best:
        if any(_overlaps(e, taken) for e in els):
            continue
        for e in els:
            taken.add(e)
        chosen.append((els, entries))

    if chosen:
        rec_set = {e for els, _ in chosen for e in els}
        heads = sorted(
            (order[h], _text(h)) for h in doc.xpath("//h1|//h2|//h3|//h4|//*[@role='heading']|//caption")
            if h in order and not any(a in rec_set for a in h.iterancestors()) and h not in rec_set
        )
        hpos = [p for p, _ in heads]
        for els, entries in chosen:
            for el, ent in zip(els, entries):
                i = bisect_left(hpos, order.get(el, 0)) - 1
                if i >= 0 and len(heads[i][1]) < 120:
                    ent.context = heads[i][1]
                out.append(ent)
    else:
        out.extend(_link_fallback(doc, base_url))
    return _dedupe(out)


def _overlaps(el, taken: set) -> bool:
    if el in taken:
        return True
    for a in el.iterancestors():
        if a in taken:
            return True
    for d in el.iterdescendants():
        if d in taken:
            return True
    return False


_PROFILE_PATH = re.compile(r"/(people|person|faculty|profiles?|directory|staff|bios?|experts?|our-people|"
                           r"faculty-staff|team|personnel|professeurs?|repertoire|~)[/\-_]?", re.I)


def _link_fallback(doc, base: str) -> list[Entry]:
    out = []
    for a in doc.xpath("//a[@href]"):
        t = _text(a)
        u = _abs(a.get("href"), base)
        if u and looks_like_name(t) and _PROFILE_PATH.search(urlsplit(u).path):
            out.append(Entry(name=clean_name(t), profile_url=u))
    return out if len(out) >= 3 and not _wordy_group(out) else []


_LD = re.compile(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", re.I | re.S)


def _jsonld(html: str, base: str) -> list[Entry]:
    out = []
    for block in _LD.findall(html):
        try:
            data = json.loads(block)
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                if d.get("@type") == "Person" and isinstance(d.get("name"), str) and looks_like_name(d["name"]):
                    out.append(Entry(name=clean_name(d["name"]),
                                     title=d.get("jobTitle") if isinstance(d.get("jobTitle"), str) else None,
                                     profile_url=_abs(d.get("url"), base) if isinstance(d.get("url"), str) else None))
                stack.extend(v for v in d.values() if isinstance(v, (dict, list)))
    return out


def _dedupe(entries: list[Entry]) -> list[Entry]:
    seen, out = {}, []
    for e in entries:
        k = (e.name.lower(), e.profile_url)
        if k in seen:
            prev = seen[k]
            prev.title = prev.title or e.title
            continue
        seen[k] = e
        out.append(e)
    return out


# ------------------------------------------------------------------------------------------ paging
_NEXT = re.compile(r"^\s*(next|next page|more|load more|›|»|>|>>|→|suivant|older)\s*[›»>→]?\s*$", re.I)
_VIEW_ALL = re.compile(r"^\s*(view|show|see|list)\s+all\b", re.I)
_PAGE_PARAM = re.compile(r"^(page|p|pg|paged|start|offset|pagenum|page_num|currentpage|letter|alpha|"
                         r"lastname|last_name|initial|char|l|az|filter_letter)$", re.I)


def _same_dir(u: str, base: str) -> bool:
    a, b = urlsplit(u), urlsplit(base)
    if a.netloc != b.netloc:
        return False
    if a.path.rstrip("/") == b.path.rstrip("/"):
        return True
    # /people/page/2, /faculty/a, /directory?letter=B
    bp = b.path.rstrip("/")
    rest = a.path[len(bp):] if a.path.startswith(bp) else ""
    return bool(re.fullmatch(r"/(page/\d+|[a-z]|letter/[a-z]|\d+)/?", rest, re.I))


_PAGER_CLS = re.compile(r"pag(er|ination|ing)|page-numbers|wp-pagenavi|alpha|letters?|a-?z", re.I)
_MORE = _LRU(2048)


def more_pages(html: str, base_url: str) -> list[str]:
    if not html:
        return []
    k = (hash(html), len(html), base_url)
    v = _MORE.get(k)
    if v is _MISS:
        v = _more_pages(html, base_url)
        _MORE.put(k, v)
    return list(v)


def _more_pages(html: str, base_url: str) -> list[str]:
    doc = _load_ro(html)
    if doc is None:
        return []
    found: list[str] = []
    for a in doc.xpath("//a[@href]|//link[@rel='next']"):
        u = _abs(a.get("href"), base_url)
        if not u or u == base_url:
            continue
        t = _text(a) or a.get("aria-label") or a.get("title") or ""
        rel = (a.get("rel") or "").lower()
        memo: dict = {}

        def in_pager() -> bool:   # ancestor walk is the costly part: only when a rule needs it
            if "p" not in memo:
                memo["p"] = any(_PAGER_CLS.search(_cls(p)) for p in a.iterancestors())
            return memo["p"]

        qs = dict(parse_qsl(urlsplit(u).query))
        paged = any(_PAGE_PARAM.match(k) for k in qs)
        ts = t.strip()
        if rel == "next" or _NEXT.match(t) or re.fullmatch(r"\d{1,3}", ts) and (paged or in_pager()):
            pass
        elif re.fullmatch(r"[A-Za-z]", ts) and (paged or _same_dir(u, base_url) or in_pager()):
            pass
        elif (paged or _same_dir(u, base_url)) and in_pager():
            pass
        elif (_VIEW_ALL.match(t) and re.search(r"facult|people|professor|staff|member|director", t, re.I)
              and urlsplit(u).netloc == urlsplit(base_url).netloc):
            pass
        else:
            continue
        if (paged or _same_dir(u, base_url) or _VIEW_ALL.match(t)) and u not in found and u != base_url:
            found.append(u)
    return found


def page_links(html: str, base_url: str) -> list[tuple[str, str]]:
    doc = _load_ro(html)
    if doc is None:
        return []
    out, seen = [], set()
    for a in doc.xpath("//a[@href]"):
        u = _abs(a.get("href"), base_url)
        if u and u not in seen:
            seen.add(u)
            out.append((u, _text(a) or a.get("title") or a.get("aria-label") or ""))
    return out


def page_title(html: str) -> str | None:
    doc = _load_ro(html)
    if doc is None:
        return None
    t = doc.xpath("//title")
    return _text(t[0])[:200] if t else None


# ------------------------------------------------------------------------------------------ catalogs
# Course-catalog faculty appendices (Acalog, CourseLeaf, PDF) print one person per entry:
#   "Abbas, James, Ph.D., M.S. (Case Western Reserve University), Sc.B. (Brown University), Professor, ..."
#   "Abbas, WaseemAssistant Professor, Systems EngineeringBS, University of Engineering ..., 2007MS, ..."
#   "Allen, Austin Associate Professor of Practice PhD - The Ohio University, 1992; MA - ..."
#   "KUDDUS, Ruhul H. (2003); Professor, B.S., Rajendra College of the University of Dhaka"
_CAT_TITLEWORD = (r"(?:Distinguished|University|Regents|Clinical|Research|Teaching|Assistant|Associate|Adjunct|Visiting|"
                  r"Senior|Full|Emerit\w*|Instructional|Affiliate|Lecturer|Instructor|Professor|Dean|Librarian|Provost|"
                  r"President|Chair|Director)")
_CAT_DEGREE = r"(?:B\.?S\.?c?|B\.?A|B\.?E|BBA|BSN|M\.?S\.?c?|M\.?A|MBA|MSN|MFA|MPH|Ph\.?D|M\.?D|J\.?D|Ed\.?D|D\.?M\.?A|DNP|MBBS)"
_GLUE = re.compile(rf"(?<=[a-zß-öø-ÿ.)\d])(?=(?:{_CAT_TITLEWORD}|{_CAT_DEGREE})\b)")
_UP = r"[A-ZÀ-ÖØ-Þ]"
_LET = r"(?:[^\W\d_]|['’\-])"
_CAT_START = re.compile(
    rf"^(?P<last>{_UP}{_LET}+(?:\s{_UP}{_LET}+){{0,2}}),\s*"
    rf"(?P<first>{_UP}{_LET}*\.?(?:\s(?:{_UP}{_LET}*\.?|[a-z]{{1,3}}\s{_UP}{_LET}+)){{0,3}}?)"
    r"(?=\s*(?:\(\d{4}\))?\s*(?:[,;.]|$)|\s+" + _CAT_TITLEWORD + r"\b|\s+" + _CAT_DEGREE + r"\b)")
_CAT_TITLE = re.compile(
    r"(?:(?:Distinguished|University|Regents|Clinical|Research|Teaching|Assistant|Associate|Adjunct|Visiting|Senior|"
    r"Instructional|Affiliate|Courtesy|Emerit\w*)\s+)*(?:Professor|Lecturer|Instructor|Librarian)"
    r"(?:\s+(?:of|in)\s+(?:the\s+)?[A-Z][\w&\-]*(?:\s+(?:and\s+|&\s+)?[A-Z][\w&\-]*){0,5})?"
    r"(?:,?\s*(?:Emerit\w*|Teaching Stream))?")


# Institution / place words: a catalog "name" made of these is a wrapped degree line ("...University of Engineering and\n
# Technology, Bangladesh; ..."), not a person.
_INSTITUTION_WORD = {
    "university", "universite", "université", "institute", "institution", "technology", "technologies", "college", "colleges",
    "school", "schools", "hospital", "hospitals", "department", "departments", "academy", "polytechnic", "engineering",
    "sciences", "science", "medical", "medicine", "centre", "center", "bangladesh", "dhaka", "pakistan",
    "canada", "srilanka",
    "usa", "uk", "campus", "foundation", "council", "ministry", "faculty"}
_WRAP_END = re.compile(r"(?:\b(?:and|of|the|for|in|at|on|to|de|du|des|la|le)|&|,)$", re.I)


def _institution_only(name: str) -> bool:
    return any(t.lower().strip(".,") in _INSTITUTION_WORD for t in name.split())


def parse_catalog_text(text: str) -> list[Entry]:
    """People from a course-catalog faculty appendix given as plain text (HTML text or PDF text)."""
    if not text:
        return []
    out: list[Entry] = []
    cur: list[str] = []

    def flush():
        if not cur:
            return
        blob = re.sub(r"\s+", " ", " ".join(cur)).strip()
        cur.clear()
        m = _CAT_START.match(blob)
        if not m:
            return
        first_ = m.group('first').title() if m.group('first').isupper() and len(m.group('first')) > 2 else m.group('first')
        name = clean_name(f"{first_} {m.group('last').title() if m.group('last').isupper() else m.group('last')}")
        if not looks_like_name(name) or _institution_only(name):
            return
        rest = blob[m.end():].strip(" ,;.")
        rest = re.sub(r"^\(\d{4}\)\s*[;,.]?\s*", "", rest)
        if not re.search(_CAT_TITLEWORD + r"|" + _CAT_DEGREE, rest):
            return
        t = _CAT_TITLE.search(rest)
        out.append(Entry(name=name, title=t.group(0).strip() if t else None, education=rest[:1500]))

    lines = [_cat_line(raw) for raw in text.splitlines()]
    prev = ""
    for line in lines:
        if not line:
            continue
        # a line that starts mid-sentence after a wrap ("...University of Engineering and" / "Technology, Bangladesh;")
        # continues the entry, it is not a new person
        wrapped = bool(cur) and bool(_WRAP_END.search(prev))
        prev = line
        if _CAT_START.match(line) and not wrapped:
            flush()
        if cur or (_CAT_START.match(line) and not wrapped):
            cur.append(line)
    flush()
    if len(out) < 5:   # only when the one-line-per-person layout found nothing
        out = _parse_stacked([l for l in lines if l])
    return out if len(out) >= 5 else []


_CAT_LABEL = re.compile(r"^(?:Faculty Name|Name)\s*:?\s+", re.I)


def _cat_line(raw: str) -> str:
    """Normalize one catalog text line: bullets/asterisks off, 'Adkins , Tracy' -> 'Adkins, Tracy'."""
    line = re.sub(r"^[*•·\u2022\-–]+\s*", "", raw.strip())
    line = re.sub(r"\s+,", ",", line)
    return _GLUE.sub(" ", line)


def _stacked_name(line: str) -> str | None:
    """A line holding only a person's name ('Dr. Corey E. Andrews', 'BENJAMIN ABBOTT', 'Wendy Wilson-Fall 2012',
    'Faculty Name Abegaz, Samuel M.'), as 'First Last'; else None."""
    t = _CAT_LABEL.sub("", line)
    t = re.sub(r"\s+\(?\d{4}\)?$", "", t).strip()          # appointment year
    t = re.sub(r"^(?:Dr|Prof)\.?\s+", "", t)
    if not t or len(t) > 60 or re.search(r"\d|[;:()/]", t) or re.search(r"\b" + _CAT_TITLEWORD + r"\b", t):
        return None
    m = re.fullmatch(r"([^,]+),\s*([^,]+)", t)
    if m:
        t = f"{m.group(2)} {m.group(1)}"
    elif "," in t:
        return None
    if t.isupper():
        t = t.title()
    toks = t.split()
    if (re.match(_CAT_DEGREE + r"\b", t) or {x.lower().strip(".,") for x in toks} & _STACK_STOP):
        return None
    if not 2 <= len(toks) <= 5 or not all(x[0].isupper() for x in toks if len(x) > 3):
        return None
    name = clean_name(t)
    return name if looks_like_name(name) else None


_STACK_STOP = set("""table contents minor major academic academics requirements requirement program programs studies
center centre university college school office policies policy catalog bulletin general information index faculty
staff administration department division life opportunities enrollment registration learning outcomes hotline
compliance credentials title titles name appointed and of the for in with services handbook regulations""".split())
_STACK_SKIP = re.compile(r"^(?:Year Appointed|Appointed|Graduate Faculty Member)\b", re.I)


def _parse_stacked(lines: list[str]) -> list[Entry]:
    """Catalogs that put the name on its own line and the title/degrees on the next lines (CourseLeaf at
    Northeastern/Skidmore/YSU, SmartCatalog, 'Faculty Name … / Title(s) … / Credentials …' tables)."""
    out: list[Entry] = []
    i = 0
    while i < len(lines):
        name = _stacked_name(lines[i])
        if not name:
            i += 1
            continue
        j = i + 1
        block: list[str] = []
        while j < len(lines) and len(block) < 8 and not _stacked_name(lines[j]):
            block.append(lines[j])
            j += 1
        rest = re.sub(r"\s+", " ", " ".join(block)).strip()
        first = next((b for b in block if not _STACK_SKIP.match(b)), "")
        has_title = re.compile(r"\b(?:Professor|Lecturer|Instructor|Librarian|Coordinator|Dean)\b")
        if first and (has_title.search(first) or (re.search(r"\b" + _CAT_DEGREE + r"\b", first)
                                                  and has_title.search(" ".join(block[:3])))):
            t = next((m for m in (_CAT_TITLE.search(b) for b in block) if m), None)   # per line: no run-ons
            out.append(Entry(name=name, title=t.group(0).strip() if t else None, education=rest[:1500]))
        i = j
    return out
