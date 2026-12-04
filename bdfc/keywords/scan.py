"""Keyword scanner: finds Bangladesh signals in page text (SPEC §5, criterion 19b). No AI, no network.

Rules
  * Multi-pattern Aho-Corasick over the normalized text; matches must sit on word boundaries.
  * Abbreviations (BUET, KUET, IBA, DU ...) are case-sensitive, names case-insensitive; places, schools
    and "Bengali" need an initial capital letter.
  * DU / CU / RU are never matched on their own (only the full names are in the lists).
  * Ambiguous abbreviations (NSU, IUB, IUT, SUST, JU, DMC ...) count only with a bachelor-type degree
    word or a Bangladesh signal within WINDOW chars.
  * SSC / HSC count only with exam wording or a Bangladesh signal within WINDOW chars.
  * Strength: country, university/college and school hits are `strong`; ambiguous districts,
    ambiguous names, "Bengali" and exam terms are `weak`. An ambiguous name or district with a
    Bangladesh signal within WINDOW chars is upgraded to `strong`.
  * Overlapping matches keep the longest one ("University of Dhaka" wins over "Dhaka").
"""
from __future__ import annotations

import re
from bisect import bisect_left
from functools import lru_cache
from typing import NamedTuple

import ahocorasick

from .. import db, util
from . import ref
from .ref import Pattern, normalize

WINDOW = 150
SNIPPET_RADIUS = 100
MAX_PER_TERM = 3
MAX_HITS = 60


class Hit(NamedTuple):
    kw_group: str
    strength: str
    term: str
    matched: str
    snippet: str


_DEGREE_CTX = re.compile(
    r"(?<![A-Za-z])(?:B\.?\s?Sc|M\.?\s?Sc|B\.S\.?|M\.S\.?|BS|MS|B\.?A\.|BA|BBA|B\.B\.A|MBA|MBBS|M\.B\.B\.S|BDS|B\.D\.S"
    r"|B\.?\s?Eng|M\.?\s?Eng|B\.?\s?Tech|B\.?\s?Pharm|B\.?\s?Arch|EEE|CSE)(?![A-Za-z])"
    r"|\b(?:[Bb]achelor|[Uu]ndergrad|[Gg]raduated|[Aa]lumn|[Dd]egree|[Bb]accalaur|[Dd]iplôm)", re.UNICODE)
_EXAM_CTX = re.compile(
    r"\b(?:[Ee]xam|[Ee]xamination|GPA|[Gg]rade [Pp]oint|[Pp]assed|[Ss]econdary|[Cc]ertificate|[Mm]atriculation"
    r"|[Ii]ntermediate|[Mm]adras+ah?|[Ss]chool and [Cc]ollege|Education Board|Dhaka Board|Board [Ss]cholarship"
    r"|[Tt]alent [Pp]ool|[Gg]olden A\+|A\+)")


class _Matcher:
    def __init__(self, pats: tuple[Pattern, ...]):
        self.pats = pats
        self.ci = ahocorasick.Automaton()
        self.cs = ahocorasick.Automaton()
        ci_map: dict[str, list[int]] = {}
        cs_map: dict[str, list[int]] = {}
        for i, p in enumerate(pats):
            if p.cs:
                cs_map.setdefault(p.text, []).append(i)
            else:
                ci_map.setdefault(p.text.lower(), []).append(i)
        for k, v in ci_map.items():
            self.ci.add_word(k, (len(k), tuple(v)))
        for k, v in cs_map.items():
            self.cs.add_word(k, (len(k), tuple(v)))
        self.ci.make_automaton()
        self.cs.make_automaton()

    def raw(self, text: str):
        """Yield (start, end, pattern) for every boundary-respecting match in normalized text."""
        low = text.lower()
        if len(low) != len(text):  # rare: chars whose lowercase changes length (e.g. 'İ')
            low = "".join(c.lower() if len(c.lower()) == 1 else c for c in text)
        n = len(text)
        for hay, auto in ((low, self.ci), (text, self.cs)):
            if not len(auto):
                continue
            for end, (ln, idxs) in auto.iter(hay):
                start = end - ln + 1
                stop = end + 1
                before = text[start - 1] if start > 0 else " "
                after = text[stop] if stop < n else " "
                for i in idxs:
                    p = self.pats[i]
                    if not p.bengali and (_wordch(before) or _wordch(after)):
                        continue
                    if p.cap and not text[start].isupper():
                        continue
                    yield start, stop, p


def _wordch(c: str) -> bool:
    return c.isalnum() or c == "_"


@lru_cache(maxsize=1)
def _matcher() -> _Matcher:
    return _Matcher(ref.patterns())


def _near(positions: list[tuple[int, int]], starts: list[int], s: int, e: int) -> bool:
    """Is any (start, end) span in `positions` (sorted by start) within WINDOW of [s, e) without overlapping it?"""
    i = bisect_left(starts, s - WINDOW - 200)
    while i < len(positions) and positions[i][0] <= e + WINDOW:
        ps, pe = positions[i]
        if (pe <= s and s - pe <= WINDOW) or (ps >= e and ps - e <= WINDOW):
            return True
        i += 1
    return False


def _snippet(text: str, s: int, e: int) -> str:
    a, b = max(0, s - SNIPPET_RADIUS), min(len(text), e + SNIPPET_RADIUS)
    return ("…" if a > 0 else "") + text[a:b].strip() + ("…" if b < len(text) else "")


def _resolve(text: str, raw: list[tuple[int, int, Pattern]]) -> list[tuple[int, int, Pattern, str]]:
    """Apply context rules; return accepted (start, end, pattern, strength)."""
    ctx = sorted({(s, e) for s, e, p in raw if p.bd_context})
    ctx_starts = [s for s, _ in ctx]
    low = text.lower()
    out = []
    weak_abbrev = []   # ambiguous-abbreviation hits accepted only through a degree word nearby
    for s, e, p in raw:
        bd_near = _near(ctx, ctx_starts, s, e)
        win = text[max(0, s - WINDOW): e + WINDOW]
        if p.mode == "strong":
            out.append((s, e, p, "strong"))
        elif p.mode == "fixed_weak":
            out.append((s, e, p, "weak"))
        elif p.mode == "weak":
            out.append((s, e, p, "strong" if bd_near else "weak"))
        elif p.mode == "ctx":
            # (a) the abbreviation is a US/CA institution's own short form named on the page ("KU School of
            # Medicine", "Nova Southeastern University (NSU)"): not Bangladesh, even next to a Bangladeshi place
            if any(x in low for x in ref.OTHER_EXPANSIONS.get(p.text, ())):
                continue
            if bd_near:
                out.append((s, e, p, "strong"))
            elif _DEGREE_CTX.search(text[max(0, s - 80): e + 80]):
                weak_abbrev.append((s, e, p, "weak"))
        elif p.mode == "exam":
            if bd_near or _EXAM_CTX.search(win):
                out.append((s, e, p, "weak"))
    # (b) a bare abbreviation counts only when the page has some other Bangladesh signal (strong hit, place, exam)
    if any(t[3] == "strong" or t[2].kw_group in ("exam", "place") for t in out):
        out += weak_abbrev
    # Longest match wins on overlaps; ties prefer strong.
    out.sort(key=lambda t: (-(t[1] - t[0]), t[3] != "strong", t[0]))
    taken: list[tuple[int, int]] = []
    kept = []
    for s, e, p, st in out:
        if any(s < te and ts < e for ts, te in taken):
            continue
        taken.append((s, e))
        kept.append((s, e, p, st))
    kept.sort(key=lambda t: t[0])
    return kept


def scan(text: str | None) -> list[Hit]:
    """All Bangladesh keyword hits in `text` (at most MAX_PER_TERM per term, MAX_HITS in total)."""
    if not text:
        return []
    text = normalize(text)
    raw = list(_matcher().raw(text))
    if not raw:
        return []
    hits: list[Hit] = []
    per_term: dict[tuple[str, str], int] = {}
    # Strong hits first so the cap never drops them in favour of weak ones.
    accepted = sorted(_resolve(text, raw), key=lambda t: (t[3] != "strong", t[0]))
    for s, e, p, strength in accepted:
        k = (p.kw_group, p.term)
        if per_term.get(k, 0) >= MAX_PER_TERM:
            continue
        per_term[k] = per_term.get(k, 0) + 1
        hits.append(Hit(p.kw_group, strength, p.term, text[s:e], _snippet(text, s, e)))
        if len(hits) >= MAX_HITS:
            break
    return hits


def _read_text(url: str) -> str | None:
    """Cached page text via the crawler (which owns the cache format). Tests monkeypatch this."""
    try:
        from ..crawler import read_text
    except ImportError:
        from ..crawler.fetch import read_text
    return read_text(url)


def scan_page(con, url: str) -> int:
    """Scan one cached page (`url` exactly as stored in `pages`); write `keyword_hits` + `scanned`. Returns the number of hits.

    Idempotent: a page already in `scanned` is not rescanned (criterion 18); its stored count is returned.
    A page with no cached text is not marked scanned and returns 0.
    """
    row = con.execute("SELECT n_hits FROM scanned WHERE url=?", (url,)).fetchone()
    if row is not None:
        return row[0]
    text = _read_text(url)
    if text is None:
        return 0
    hits = scan(text)
    with db.tx(con):
        con.execute("DELETE FROM keyword_hits WHERE url=?", (url,))
        con.executemany(
            "INSERT INTO keyword_hits(url, kw_group, strength, term, matched, snippet) VALUES (?,?,?,?,?,?)",
            [(url, *h) for h in hits])
        con.execute("INSERT OR REPLACE INTO scanned(url, scanned_at, n_hits) VALUES (?,?,?)",
                    (url, util.now_iso(), len(hits)))
    return len(hits)
