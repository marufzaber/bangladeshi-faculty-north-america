"""Person-name compatibility for OpenAlex/ORCID <-> listings and OpenAlex duplicate grouping.

Surname must agree; given names must be compatible in order, where an initial matches any name starting
with it. "AH Baqui" == "Abdullah Hel Baqui" == "Abdullah H. Baqui" == "Baqui, Abdullah H.".
Honorific-like tokens (Md, Mohammad, Dr, ...) are ignored. A surname alone, or a surname with a single
initial ("R. Chowdhury"), never matches, except identical full names ("Mohammad Saquib" twice).
Common transliteration variants are folded first (Hussain/Hossain, Hassan/Hasan, Choudhury/Chowdhury, ...).
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from rapidfuzz import fuzz

HONORIFIC = {"syed", "sayed", "sk", "md", "mohammad", "mohammed", "muhammad", "mohd", "dr", "prof", "professor", "mr", "ms", "mrs",
             "phd", "jr", "sr", "ii", "iii"}


_VARIANTS = {}
for canon, alts in {
    "hossain": "hussain hosain hossen husain hossian hosen hussian",
    "hasan": "hassan",
    "rahman": "rahaman rahmaan",
    "chowdhury": "choudhury chowdhuri chaudhury choudhuri chowdhary chaudhuri choudhary chowdhry chodhury",
    "haque": "hoque huq hoq haq",
    "ahmed": "ahmad",
    "sarkar": "sarker",
    "bhuiyan": "bhuiya bhuyan bhuyian vhuiyan bhuiyain",
    "talukder": "talukdar",
    "miah": "mia mian",
    "mahmud": "mahmood",
    # Md is the standard Bangladeshi abbreviation of Mohammad (Connsier, 2026-11-30): one token
    "mohammad": "md mohd mohammed muhammad mohammod muhammed mohamed",   # all also honorific-dropped
}.items():
    for a in alts.split():
        _VARIANTS[a] = canon
_SUFFIX = re.compile(r",\s*(ph\.?\s?d|m\.?d|jr|sr|ii|iii|iv|mph|msc|ms|mba|dds|dmd|dvm|pe|facp|faha|frcpc)\.?\s*$", re.I)


_TITLES = {"dr", "prof", "professor", "mr", "ms", "mrs", "phd", "jr", "sr", "ii", "iii",
           "scd", "dsc", "dds", "dmd", "dvm", "mph", "msc", "mba"}   # degree prefixes/suffixes in listing names ("ScD Molly Kile")


@lru_cache(maxsize=200_000)
def _core_t(name: str) -> tuple[str, ...]:
    return tuple(_canon(t.lower()) for t in _raw(name) if t.lower() not in _TITLES)


def _core(name: str) -> list[str]:
    """Tokens with titles removed but name-like honorifics (Md, Mohammad) kept, variants folded."""
    return list(_core_t(name))


def _canon(t: str) -> str:
    return _VARIANTS.get(t, t)


_DASHES = {c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe63\uff0d"}   # Unicode hyphens/dashes/minus


def _ascii(s: str) -> str:
    """ASCII fold; Unicode hyphens become "-" first (else "Bin\u2010Shafique" would lose the hyphen and fuse into one token)."""
    return unicodedata.normalize("NFKD", (s or "").translate(str.maketrans(_DASHES))).encode("ascii", "ignore").decode()


def name_parts(name: str, keep_honorific: bool = False) -> tuple[list[str], str] | None:
    """-> (given tokens lowercase, initials as 1-char tokens; surname) or None if fewer than 2 parts.
    keep_honorific=True keeps Md/Mohammad (folded to 'mohammad') but still drops titles (Dr, PhD)."""
    r = _parts_t(name, keep_honorific)
    return None if r is None else (list(r[0]), r[1])


@lru_cache(maxsize=200_000)
def _parts_t(name: str, keep_honorific: bool = False) -> tuple[tuple[str, ...], str] | None:
    """name_parts, memoised and immutable: the dedupe step compares millions of name pairs of ~15k names."""
    toks: list[str] = []
    for raw in _raw(name):
        low = raw.lower()
        if low in _TITLES or (low in HONORIFIC and not keep_honorific):
            continue
        if keep_honorific and _canon(low) == "mohammad":
            toks.append("mohammad")
            continue
        if 2 <= len(raw) <= 3 and raw.isupper():     # "AH", "AKM" = run-together initials
            toks += list(raw.lower())
        else:
            toks.append(_canon(raw.lower()))
    if len(toks) < 2:
        return None
    return tuple(toks[:-1]), toks[-1]


def _raw(name: str) -> list[str]:
    """Letter tokens in given-first order, degree suffixes ("…, PhD") removed, original case kept."""
    s = _ascii(name).strip()
    while (m := _SUFFIX.search(s)):
        s = s[:m.start()]
    if "," in s:                                     # "Baqui, Abdullah H." -> "Abdullah H. Baqui"
        last, _, first = s.partition(",")
        s = f"{first} {last}"
    return [t for t in re.split(r"[^A-Za-z]+", s) if t]


def name_tokens(name: str) -> list[str]:
    p = name_parts(name)
    return p[0] + [p[1]] if p else []


OPTIONAL_MIDDLE = {"nurul"}                         # often dropped: "Mohammad (Nurul) Hasan"
_PAIRS = {frozenset(("al", "ali"))}                  # "Md Al Masum Bhuiyan" = "Md Ali Masum Bhuiyan"


BENGALI_SUFFIXES = ("ul", "uddin", "uddeen", "ur", "un", "ullah", "i")
LEAD_HONORIFIC = {"mohammad", "syed", "sayed", "sk"}


def tok_eq(a: str, b: str, prefix_min: int = 4) -> bool:
    """Initial vs name: same first letter. Names: equal, a known pair, or the longer is the shorter plus a
    Bengali suffix (Erfan/Erfanul, Ikram/Ikramuddin, Rahman/Rahmani; not Shah/Shahin).
    prefix_min < 4 (scholarly gate only) also accepts truncations ("Nai" for "Naima")."""
    if len(a) == 1 or len(b) == 1:
        return a[0] == b[0]
    if a == b or frozenset((a, b)) in _PAIRS:
        return True
    short, long_ = sorted((a, b), key=len)
    if not long_.startswith(short):
        return False
    if prefix_min < 4:
        return len(short) >= prefix_min
    return len(short) >= 4 and long_[len(short):] in BENGALI_SUFFIXES


def _given_compatible(a: list[str], b: list[str], prefix_min: int = 4, hon_a: str | None = None,
                      hon_b: str | None = None) -> bool:
    """In-order alignment of the shorter given-name list into the longer one.
    - strong enough only with a full-name match or >= 2 aligned tokens ("Mansoor Khan" !~ "M.M.H. Khan");
    - the longer list may have extra tokens only as middle names or as leading initials, i.e. its first
      full given name must be aligned ("Mohammad Hasan" ~ "Mohammad Nurul Hasan", not "Hasan Khan" ~
      "Mahmud Hasan Khan"; "Rahmatullah Imon" ~ "A. H. M. Rahmatullah Imon")."""
    (short, hon_s), (long_, _) = sorted(((a, hon_a), (b, hon_b)), key=lambda x: len(x[0]))
    if len(short) == 1 and len(short[0]) == 1:       # "R. Chowdhury" is too weak to identify anyone
        return False
    j, full, n, first_aligned = 0, False, 0, None
    for t in short:
        while j < len(long_):
            u = long_[j]
            j += 1
            if tok_eq(t, u, prefix_min):
                full |= len(t) > 1 and len(u) > 1
                n += 1
                first_aligned = j - 1 if first_aligned is None else first_aligned
                break
        else:
            return False
    lead = long_[:first_aligned]
    if any(len(u) > 1 for u in lead):
        return False
    # Md/Mohammad/Syed is ignorable only when the other side has nothing in its place: a leading initial
    # facing it must be its initial ("M. Emdad Haque" ~ "Md Emdadul Haque", not "C. Emdad Haque").
    if lead and hon_s and hon_b != hon_a and (len(lead) > 1 or lead[0] != hon_s[0]):
        return False
    return full or n >= 2


@lru_cache(maxsize=200_000)
def _lead_hon(name: str) -> str | None:
    core = _core_t(name)
    return core[0] if core and core[0] in LEAD_HONORIFIC else None


def same_person_name(a: str, b: str, prefix_min: int = 4) -> bool:
    """Project-wide person-name matcher. prefix_min=3 also accepts truncated given names ("Nai" ~ "Naima");
    the scholarly gate uses that, since passing there only means 'verify'."""
    ra = _core_t(a)
    if len(ra) >= 2 and ra == _core_t(b):
        return True     # identical full names, e.g. "Mohammad Saquib" twice, "Dr. Mohammad Saquib, PhD"
    pa, pb = _parts_t(a), _parts_t(b)
    if not pa or not pb or not (pa[0] and pb[0]):
        # a given name that is only Md/Mohammad: compare with it kept ("Mohammad Hasan")
        # Then only optional particles may differ: "Mohammad Hasan" ~ "Mohammad Nurul Hasan",
        # but "Md Islam" !~ "Md Rafiqul Islam".
        pa, pb = _parts_t(a, True), _parts_t(b, True)
        if not pa or not pb or pa[1] != pb[1]:
            return False
        ga, gb = [t for t in pa[0] if t not in OPTIONAL_MIDDLE], [t for t in pb[0] if t not in OPTIONAL_MIDDLE]
        return len(ga) == len(gb) and all(tok_eq(x, y, prefix_min) for x, y in zip(ga, gb)) and any(
            len(x) > 1 for x in ga)
    if pa[1] != pb[1]:
        # tolerate a small spelling difference only when everything else is spelled out identically
        full_a, full_b = " ".join((*pa[0], pa[1])), " ".join((*pb[0], pb[1]))
        return (pa[0] == pb[0] and all(len(t) > 1 for t in pa[0]) and min(len(pa[1]), len(pb[1])) >= 4
                and fuzz.ratio(full_a, full_b) >= 92)
    return _given_compatible(pa[0], pb[0], prefix_min, _lead_hon(a), _lead_hon(b))


def any_same(names_a, names_b, prefix_min: int = 4) -> bool:
    return any(same_person_name(x, y, prefix_min) for x in names_a if x for y in names_b if y)
