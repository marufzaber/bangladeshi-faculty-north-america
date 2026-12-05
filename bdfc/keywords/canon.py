"""canonical_bd_institution(text): normalize a free-text institution name to the canonical Bangladeshi
institution in data/ref/bd_institutions.csv, or None. Used by A7 (verify) and the merge step."""
from __future__ import annotations

import re
from functools import lru_cache

from rapidfuzz import fuzz, process

from . import ref
from .ref import normalize
from .scan import _DEGREE_CTX, _matcher

_ABBR = [(r"\bUn[iv]v?\b\.?", "University"), (r"\bEngrng\b\.?", "Engineering"), (r"\bTec\b\.?", "Technology"),
         (r"\bUniv\b\.?", "University"), (r"\bEngg\b\.?", "Engineering"), (r"\bEngr\b\.?", "Engineering"),
         (r"\bEng\b\.(?= ?(?:and|&|Tech))", "Engineering"), (r"\bTech\b\.?", "Technology"),
         (r"\bSci\b\.?", "Science"), (r"\bAgri\b\.?", "Agricultural"), (r"\bAgric\b\.?", "Agricultural"),
         (r"\bMed\b\.?", "Medical"), (r"\bColl\b\.?", "College"), (r"\bInst\b\.?", "Institute"),
         (r"\bInt'?l\b\.?", "International"), (r"\s&\s", " and "), (r"\bS ?& ?T\b", "Science and Technology")]


_BUET = re.compile(r"(?i)\bBangladesh\s+University\s+(?:of\s+)?Eng(?:ineering|g|r)?\.?(?:\s+(?:and\s+)?Tech(?:nology)?\.?)?")


def _expand(text: str) -> str:
    t = normalize(text)
    for pat, rep in _ABBR:
        t = re.sub(pat, rep, t)
    # "Bangladesh Univ. Eng. & Technology", "Bangladesh University of Engineering Technology": BUET, not the
    # private "Bangladesh University"
    return _BUET.sub("Bangladesh University of Engineering and Technology", t)


@lru_cache(maxsize=1)
def _fuzzy_choices() -> tuple[list[str], list[str], list[str], list[str]]:
    """(strong alias texts, their terms, all alias texts, their terms) for institution names, lowercased."""
    st, stt, al, alt = [], [], [], []
    for p in ref.patterns():
        if p.kw_group != "institution" or p.cs:
            continue
        al.append(p.text.lower()); alt.append(p.term)
        if p.mode == "strong":
            st.append(p.text.lower()); stt.append(p.term)
    return st, stt, al, alt


_STATES = ("Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Georgia|Hawaii|Idaho|"
           "Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|"
           "Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|"
           "North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|"
           "Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|Ontario|Quebec|Québec|British Columbia|"
           "Alberta|Manitoba|Saskatchewan|Nova Scotia|New Brunswick|Newfoundland")
_CODES = ("AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|"
          "OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC|ON|QC|BC|AB|MB|SK|NS|NB|NL")
_NORTH_AMERICA = re.compile(rf"\b(?:{_STATES})\b|[,(]\s*(?:{_CODES})\s*(?:[,.);]|$|\d)|\bU\.?S\.?A\b|\bUnited States\b"
                            r"|\bCanada\b")
_CAP = re.compile(r"[A-Z][A-Za-z.'&-]*|of|the|and|at|in")


def _expands_in_text(alias: str, text: str) -> bool:
    """Some capitalised phrase in `text` has the alias as its initials ('NSU' in 'Nova Southeastern University',
    'IUB' in 'Indiana University Bloomington'): the abbreviation is that other institution."""
    letters = re.sub(r"[^A-Za-z]", "", alias).upper()
    if len(letters) < 2:
        return False
    toks = _CAP.findall(text)
    for i in range(len(toks)):
        ini = ""
        for j in range(i, min(i + 8, len(toks))):
            w = toks[j]
            if w[0].islower():
                if not ini:
                    break
                continue
            ini += w[0].upper()
            if ini == letters and j > i:
                return True
            if not letters.startswith(ini):
                break
    return False


def north_american_context(text: str, alias: str | None = None) -> bool:
    """The text places an ambiguous abbreviation in the US/Canada: a state/province name or code, USA/Canada, or
    an institution name that the abbreviation expands to. QA 2026-12-02: 'B.S., KU, 2005; Ph.D., Kansas State'."""
    return bool(_NORTH_AMERICA.search(text) or (alias and _expands_in_text(alias, text)))


def canonical_bd_institution(text: str | None, assume_bd: bool = False) -> str | None:
    """Canonical Bangladeshi institution named in `text`, else None.

    Ambiguous aliases (NSU, IUB, "East West University" ...) are accepted only when the text itself has a
    Bangladesh signal or a degree word, or when the caller already knows the institution is Bangladeshi
    (`assume_bd=True`, e.g. the verifier extracted undergrad_country = Bangladesh).
    """
    if not text or not text.strip():
        return None
    t = _expand(text)
    raw = [(s, e, p) for s, e, p in _matcher().raw(t)]
    bd = assume_bd or any(p.bd_context for _, _, p in raw)
    na = {}   # per alias: does the text place it in North America (only asked for ambiguous aliases)
    best = None
    for s, e, p in raw:
        if p.kw_group != "institution":
            continue
        if p.mode == "ctx" and not (bd or _DEGREE_CTX.search(t)):
            continue
        if p.mode == "weak" and not bd:
            continue
        if p.mode in ("ctx", "weak") and not bd:   # a degree word alone is not a Bangladesh signal
            if na.setdefault(p.text, north_american_context(text, t[s:e])):
                continue
        if best is None or (e - s) > (best[1] - best[0]):
            best = (s, e, p)
    if best:
        return best[2].term
    st, stt, al, alt = _fuzzy_choices()
    choices, terms = (al, alt) if bd else (st, stt)
    for seg in re.split(r"[,;()/]| - ", t):
        seg = seg.strip().lower()
        if len(seg) < 10:
            continue
        m = process.extractOne(seg, choices, scorer=fuzz.ratio, score_cutoff=92)
        if m:
            return terms[m[2]]
    return None
