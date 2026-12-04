"""Load the Bangladesh reference lists (data/ref/*.csv) and expand them into scan patterns.

Alias syntax used in bd_institutions.csv, bd_schools.csv and the `variants` column of bd_places.csv
(`|`-separated):
  * an alias with no lowercase letters (``BUET``, ``IBA, DU``) or a single token with two or more
    capitals (``BracU``, ``JnU``) is an abbreviation and is matched case-sensitively;
    everything else is matched case-insensitively.
  * a leading ``?`` marks an ambiguous alias:
      - ambiguous abbreviation (``?NSU``: Nova Southeastern; ``?IUB``: Indiana Bloomington) is only
        matched when a degree word or a Bangladesh signal is nearby;
      - ambiguous name (``?East West University``) is matched as ``weak`` and upgraded to ``strong``
        when a Bangladesh signal is nearby.
In bd_places.csv the `ambiguous` column (1 = also an Indian place name or a common word) makes the
place and all its variants ambiguous.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .. import paths

# Text normalization shared by scanner and patterns: curly quotes, dashes, nbsp, whitespace runs.
_TRANS = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "“": '"', "”": '"',
                        "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-",
                        " ": " ", "​": "", "­": ""})
_WS = re.compile(r"\s+")


def normalize(text: str) -> str:
    return _WS.sub(" ", text.translate(_TRANS))


@dataclass(frozen=True)
class Pattern:
    kw_group: str        # country | place | institution | school | exam
    term: str            # canonical term
    text: str            # variant as written (normalized)
    cs: bool             # case-sensitive
    mode: str            # 'strong' | 'weak' (upgradeable) | 'fixed_weak' | 'ctx' (needs context) | 'exam'
    cap: bool = False    # require an initial capital letter in the matched text (places, schools)
    bengali: bool = False  # Bengali script: no word-boundary check
    bd_context: bool = False  # counts as a Bangladesh signal for nearby ambiguous matches


def is_abbrev(alias: str) -> bool:
    if not any(c.islower() for c in alias):
        return True
    return " " not in alias and sum(c.isupper() for c in alias) >= 2


# Spelling pairs applied to every alias (both directions).
_SPELL = [("Dhaka", "Dacca"), ("Chittagong", "Chattogram"), ("Comilla", "Cumilla"), ("Barisal", "Barishal"),
          ("Jessore", "Jashore"), ("Bogra", "Bogura"), ("Government", "Govt."), ("Govt.", "Govt"),
          (" and ", " & "), ("St. ", "St "), ("St. ", "Saint "), ("Women's", "Womens"), ("Girls'", "Girls"),
          ("Boys'", "Boys"), ("University", "Univ."), ("Engineering", "Engg."), ("Technology", "Tech.")]


def variants(alias: str) -> list[str]:
    """Spelling/punctuation variants of a name (not used for abbreviations)."""
    out = {alias}
    for a, b in _SPELL:
        for v in list(out):
            if a in v:
                out.add(v.replace(a, b))
            if b in v and b.strip() not in ("Govt",):  # only expand Govt -> Govt. one way
                out.add(v.replace(b, a))
    for v in list(out):
        if "-" in v:
            out.add(v.replace("-", " "))
            out.add(v.replace("-", " - "))
        if ", " in v:
            head, _, tail = v.partition(", ")
            out.add(f"{head} {tail}")
            out.add(f"{head} ({tail})")
            out.add(f"{head} - {tail}")
        if v.startswith("University of ") and " " not in v[len("University of "):]:
            place = v[len("University of "):]
            out.add(f"Université de {place}")
            out.add(f"Universite de {place}")
            out.add(f"{place} University")
    return sorted(out)


def _split(aliases: str) -> list[str]:
    return [a.strip() for a in (aliases or "").split("|") if a.strip()]


def _alias_patterns(group: str, term: str, alias: str, *, ambiguous: bool = False, cap: bool = False):
    amb = ambiguous or alias.startswith("?")
    alias = normalize(alias.lstrip("?").strip())
    if is_abbrev(alias):
        yield Pattern(group, term, alias, True, "ctx" if amb else "strong", bd_context=not amb)
        return
    for v in variants(alias):
        yield Pattern(group, term, v, False, "weak" if amb else "strong", cap=cap, bd_context=not amb)


def _read(name: str) -> list[dict]:
    p = Path(paths.REF_DIR) / name
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


@lru_cache(maxsize=1)
def institutions() -> list[dict]:
    return _read("bd_institutions.csv")


@lru_cache(maxsize=1)
def schools() -> list[dict]:
    return _read("bd_schools.csv")


@lru_cache(maxsize=1)
def places() -> list[dict]:
    return _read("bd_places.csv")


COUNTRY_STRONG = ["Bangladesh", "Bangladeshi", "Bangladeshis", "Bangla", "East Pakistan", "East Pakistani",
                  "Bangladais", "Bangladaise", "Bangladaises", "Bengladesh", "Bangldesh"]
COUNTRY_WEAK = ["Bengali", "Bengalis", "Bangali", "Bangalee", "Bengalee", "East Bengal"]
BENGALI_SCRIPT = [("country", "Bangladesh", "বাংলাদেশ"), ("place", "Dhaka", "ঢাকা")]
EXAM_ABBREV = ["SSC", "HSC", "S.S.C.", "H.S.C.", "S.S.C", "H.S.C"]
EXAM_FULL = ["Secondary School Certificate", "Higher Secondary Certificate", "Higher Secondary School Certificate",
             "Dakhil"]
EXAM_TERM = {"SSC": "SSC", "S.S.C.": "SSC", "S.S.C": "SSC", "HSC": "HSC", "H.S.C.": "HSC", "H.S.C": "HSC",
             "Secondary School Certificate": "SSC", "Higher Secondary Certificate": "HSC",
             "Higher Secondary School Certificate": "HSC", "Dakhil": "Dakhil"}


@lru_cache(maxsize=1)
def patterns() -> tuple[Pattern, ...]:
    pats: list[Pattern] = []
    for t in COUNTRY_STRONG:
        pats.append(Pattern("country", "Bangladesh", t, False, "strong", bd_context=True))
    for t in COUNTRY_WEAK:
        pats.append(Pattern("country", "Bengali", t, False, "fixed_weak", cap=True))
    for g, term, t in BENGALI_SCRIPT:
        pats.append(Pattern(g, term, t, False, "strong", bengali=True, bd_context=True))
    for t in EXAM_ABBREV:
        pats.append(Pattern("exam", EXAM_TERM[t], t, True, "exam"))
    for t in EXAM_FULL:
        pats.append(Pattern("exam", EXAM_TERM[t], t, False, "fixed_weak", cap=True))
    for r in places():
        amb = r["ambiguous"].strip() == "1"
        for a in [r["name"], *_split(r["variants"])]:
            pats.extend(_alias_patterns("place", r["name"], a, ambiguous=amb, cap=True))
    for group, rows in (("institution", institutions()), ("school", schools())):
        for r in rows:
            aliases = _split(r["aliases"])
            canon = r["canonical_name"]
            # A canonical name that is also listed as "?<name>" is ambiguous itself.
            if "?" + canon in aliases:
                canon_alias = []
            else:
                canon_alias = [canon]
            for a in [*canon_alias, *aliases]:
                pats.extend(_alias_patterns(group, r["canonical_name"], a, cap=(group == "school")))
    # Same text may come from several rows (e.g. a canonical name also listed as an alias): keep first.
    seen, out = set(), []
    for p in pats:
        k = (p.text if p.cs else p.text.lower(), p.kw_group, p.term)
        if k not in seen:
            seen.add(k)
            out.append(p)
    return tuple(out)


def list_sizes() -> dict[str, int]:
    inst = institutions()
    by_type: dict[str, int] = {}
    for r in inst:
        by_type[r["type"]] = by_type.get(r["type"], 0) + 1
    pl = places()
    return {
        **{f"institutions.{k}": v for k, v in sorted(by_type.items())},
        "institutions.total": len(inst),
        "institution_aliases": sum(len(_split(r["aliases"])) for r in inst),
        "schools": len(schools()),
        "divisions": sum("division" in r["kind"] for r in pl),
        "districts": sum("district" in r["kind"] for r in pl),
        "places_ambiguous": sum(r["ambiguous"] == "1" for r in pl),
        "scan_patterns": len(patterns()),
    }


# US/Canadian (and other non-BD) institutions that share an ambiguous Bangladeshi abbreviation. When a page
# names one of these, a bare abbreviation hit is that institution's own short form, not Bangladesh.
OTHER_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "KU": ("university of kansas", "kansas university", "ku school of", "ku medical", "ku leuven", "kyoto university",
           "kuwait university", "korea university", "kentucky"),
    "NSU": ("nova southeastern", "northeastern state", "norfolk state", "northwestern state", "northern state",
            "nicholls state", "nsu university", "nova university"),
    "IUB": ("indiana university bloomington", "indiana university, bloomington", "jacobs university", "iub bloomington"),
    "IUT": ("institut universitaire de technologie", "iut de ", "iut of "),
    "SUST": ("southern university of science and technology", "sustech", "sustainab"),
    "JU": ("jadavpur university", "jacksonville university", "jilin university", "jinan university", "judson",
           "john brown", "juniata"),
    "JUST": ("jordan university of science", "just-in-time", "just in time"),
    "BAU": ("bau university", "bahcesehir", "baylor", "bethel"),
    "DMC": ("detroit medical center", "dmc detroit", "duke medical", "dallas medical", "denver medical"),
    "EWU": ("eastern washington university", "east west university in chicago", "ewu eagles"),
    "AUST": ("australian university", "aust. ", "austin"),
    "BUP": ("brigham", "bup ", "buprenorphine"),
    "MIST": ("mist ", "mistletoe"),
    "UAP": ("universidad ", "uap "),
    "SAU": ("southern arkansas", "saint augustine", "south asian university", "sau ", "southern adventist"),
    "RMC": ("rutgers medical", "rocky mountain", "regional medical center"),
    "CMC": ("christian medical college", "carolinas medical", "claremont mckenna", "charlotte"),
    "BMA": ("british medical", "bma "),
    "MMC": ("maine medical", "mayo", "memorial medical", "mercy medical"),
    "BOU": ("bou "),
    "DUET": ("duet ",),
    "UIU": ("universidad", "uiu "),
}
