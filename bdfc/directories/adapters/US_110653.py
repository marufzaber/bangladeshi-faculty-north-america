"""University of California-Irvine (R1). Generic discovery finds nothing (no /faculty pages; the
UCI directories are a search form).

1. The CourseLeaf catalogue appendix https://catalogue.uci.edu/faculty/ lists every faculty member
   with degree + title (about 3k people) -> names, titles and the catalogue degree line.
2. The Faculty Profile System (faculty.uci.edu) has the full profiles (education history), but only
   a slow search form (10-30 s per query, results capped at 60). We search it by surname for EVERY
   catalogue surname (Bangladesh first: name patterns only set the order, lexicon matches first) and keep
   every hit with its profile URL.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urljoin

import lxml.html

from .. import net
from .. import parse as P
from ._courseleaf import parse_faculty_divs

REPLACE_DISCOVER = True
CATALOGUE = "https://catalogue.uci.edu/faculty/"
FPS_SEARCH = "https://faculty.uci.edu/search?search_type=nameorucinetid&search_term="


def _surname(name: str) -> str | None:
    parts = [p for p in re.split(r"\s+", name.strip()) if len(p.strip(".")) > 1]
    return parts[-1] if parts else None


def fps_queries(names: list[str]) -> list[str]:
    """One surname search per distinct surname, ALL of them (names only set the order: lexicon matches first,
    so they are fetched first; nothing is excluded). The score is used in memory only."""
    from bdfc.keywords.names import NAME_THRESHOLD, name_score

    first, rest, seen = [], [], set()
    for n in names:
        s = _surname(n)
        if not s or s.lower() in seen:
            continue
        seen.add(s.lower())
        (first if name_score(n) >= NAME_THRESHOLD else rest).append(s)
    return [FPS_SEARCH + quote(t) for t in first + rest]


def discover(con, inst) -> list[dict]:
    out = [{"dir_url": CATALOGUE, "unit": "Catalogue faculty list"}]
    p = net.get(CATALOGUE, "directory", inst.inst_id)
    if p.ok and p.html:
        names = [e.name for e in parse_faculty_divs(p.html)]
        out += [{"dir_url": u, "unit": "Faculty Profile System"} for u in fps_queries(names)]
    return out


def parse_fps(html: str, url: str) -> list[P.Entry]:
    doc = lxml.html.document_fromstring(html.encode("utf-8", "replace"))
    out = []
    for a in doc.xpath('//div[@id="result_top"]//a[contains(@href, "profile/?facultyId=")]'):
        name = P.clean_name(a.text_content().strip())
        if not name or not P.looks_like_name(name):
            continue
        span = a.getparent().getparent()   # <span><span><a/></span><br/>Title, DEPT -- email</span>
        rest = re.sub(r"\s+", " ", span.text_content()).replace(a.text_content(), "", 1).strip()
        rest = rest.split("--")[0].strip(" ,\xa0")
        title, _, dept = rest.partition(", ")
        dept = re.sub(r"^[A-Z]{2}\d{4}\s*-\s*", "", dept).replace("[...]", "").strip() or None
        out.append(P.Entry(name=name, title=title or None, department=dept,
                               profile_url=urljoin(url, a.get("href"))))
    return out


def parse(html: str, url: str) -> list[P.Entry]:
    if "faculty.uci.edu/search" in url:
        return parse_fps(html, url)
    return parse_faculty_divs(html)


def more_pages(html: str, url: str) -> list[str]:
    return []   # catalogue is one page; FPS has no pagination
