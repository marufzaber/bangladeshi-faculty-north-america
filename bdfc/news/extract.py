"""Per-person blocks from a news article's cached text. Pure functions, no I/O."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..directories.parse import clean_name, looks_like_name

_RANK = (r"(?:(?:Distinguished|Associate|Assistant|Clinical|Research|Teaching|Visiting|Adjunct|Endowed|Full)[ \t]+)*"
         r"(?:Professor|Lecturer|Instructor)(?:[ \t]+of[ \t]+(?:the[ \t]+)?(?:Practice|[A-Z][\w&-]+(?:[ \t]+(?:and[ \t]+|&[ \t]+)?[A-Z][\w&-]+){0,4}))?")
RANK_RE = re.compile(_RANK)
_NAME = r"[A-Z][\w'’.-]+(?:\s+(?:[A-Z][\w'’.-]*|de|van|von|bin|al|el|ibn|ud|ul)){1,3}"
TITLE_NAME = [
    re.compile(rf"(?:Spotlight|Meet|Welcome|Welcoming|Introducing|Profile)\s*[:,-]?\s*(?:{_RANK}\s+)?(?P<n>{_NAME})"),
    re.compile(rf"{_RANK}\s+(?P<n>{_NAME})"),
    re.compile(rf"(?P<n>{_NAME})\s+(?:joins|joined|named|appointed|arrives)\b"),
]
DEGREE_LINE = re.compile(r"\b(?:Ph\.?\s?D|B\.?\s?Sc|M\.?\s?Sc|B\.?\s?S\.?|M\.?\s?S\.?|MBBS|M\.?D\.?|B\.?Tech|M\.?Tech|B\.?Eng|"
                         r"M\.?Eng|bachelor|master|doctorate|degree|graduated|received his|received her|earned (?:his|her|a))", re.I)
YEAR_RE = re.compile(r"\b(20[12]\d)\b")


@dataclass
class Person:
    name: str
    rank: str | None = None
    department: str | None = None
    degrees: str | None = None
    text: str = ""
    kind: str = "spotlight"          # spotlight | roundup


def article_title(text: str) -> str:
    """Page text starts with the <title>: 'Faculty Spotlight: X | School of Y'."""
    first = text.split("\n", 1)[0]
    return first.split(" | ")[0].strip()


def published_year(text: str) -> int | None:
    head = text[:6000]
    m = re.search(r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December|"
                  r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s+(20[12]\d)\b", head)
    if m:
        return int(m.group(1))
    m = YEAR_RE.search(head)
    return int(m.group(1)) if m else None


def _degrees(block: str) -> str | None:
    lines = [l.strip() for l in re.split(r"(?<=[.!?])\s+|\n", block) if DEGREE_LINE.search(l)]
    return " ".join(lines)[:600] or None


def _dept(block: str) -> str | None:
    m = re.search(r"(?:Department|School|Division|College|Institute|Center) of [A-Z][\w&,\- ]{3,60}", block)
    if m:
        return m.group(0).strip(" ,")
    m = re.search(r"[A-Z][\w&\- ]{3,50} (?:Department|School|Division)\b", block)
    return m.group(0) if m else None


def title_person(title: str) -> str | None:
    for rx in TITLE_NAME:
        m = rx.search(title)
        if m:
            n = clean_name(m.group("n"))
            if looks_like_name(n):
                return n
    return None


def people(text: str, max_block: int = 1800) -> list[Person]:
    """Spotlight articles: one person named in the title (block = whole article). Roundups: a short line that
    looks like a name followed within 2 lines by a rank, one block per person."""
    title = article_title(text)
    n = title_person(title)
    if n and not re.search(r"\b(new|incoming)\s+(faculty|professors|hires)\b|welcomes", title, re.I):
        rank = RANK_RE.search(title) or RANK_RE.search(text[:3000])
        return [Person(n, rank.group(0) if rank else None, _dept(text[:4000]), _degrees(text), text[:max_block])]
    lines = [l.strip() for l in text.split("\n")]
    heads = []
    for i, l in enumerate(lines):
        if not l or len(l) > 90:
            continue
        cand = clean_name(l.split(",")[0].split(" - ")[0].split(" – ")[0])
        if not looks_like_name(cand) or len(cand.split()) < 2:
            continue
        nxt = " ".join(lines[i:i + 3])
        if RANK_RE.search(nxt) and not re.search(r"\b(University|School|College|Department|News|Events)\b", cand):
            heads.append((i, cand))
    out = []
    namelike = [j for j, l in enumerate(lines)
                if l and len(l) < 60 and len(l.split()) <= 4 and looks_like_name(clean_name(l)) and not RANK_RE.search(l)]
    for k, (i, nm) in enumerate(heads):
        nxt_head = heads[k + 1][0] if k + 1 < len(heads) else len(lines)
        # a bare name line (a person without a rank line) also ends the block: its text is not this person's
        stop = next((j for j in namelike if j > i + 2 and j < nxt_head), nxt_head)
        end = min(stop, i + 25)
        block = "\n".join(lines[i:end])[:max_block]
        rank = RANK_RE.search(block)
        out.append(Person(nm, rank.group(0) if rank else None, _dept(block), _degrees(block), block, "roundup"))
    return out
