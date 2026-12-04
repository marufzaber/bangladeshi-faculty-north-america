"""has_degree_info(text): does a profile name at least one degree together with where it was earned?
has_undergrad_info(text): the same, for a bachelor-level degree only (BS/BSc/BA/BE/B.Tech/MBBS/BDS/
baccalauréat/"undergraduate"). Many profiles list only the PhD, which says nothing about the undergrad.

Used by A6 for the thin-profile follow-up: profiles WITHOUT degree info (and a lexicon-matching name) get
their CV / homepage fetched. "Jane Doe, PhD" alone does not count: it tells us nothing about the
undergrad institution. English and French (Québec) wording are both handled.
"""
from __future__ import annotations

import re

from .ref import normalize

_DEG = (r"(?<![A-Za-z])(?:Ph\.?\s?D\.?|D\.?\s?Phil\.?|Sc\.?\s?D\.?|Ed\.?\s?D\.?|Dr\.?\s?P\.?\s?H\.?|Pharm\.?\s?D\.?"
        r"|M\.\s?D\.|MD(?!\s*\d)|M\.?\s?B\.?\s?B\.?\s?S\.?|B\.?D\.?S\.?|D\.D\.S\.?|DDS|D\.M\.D\.?|DMD|D\.V\.M\.?|DVM"
        r"|J\.D\.|LL\.?\s?[BM]\.?|B\.?\s?Sc\.?|M\.?\s?Sc\.?|B\.\s?S\.|M\.\s?S\.|B\.\s?A\.|M\.\s?A\.|BS|MS|BA|MA(?!\s*\d)"
        r"|BSEE|MSEE|BSc|MSc|BSE|MSE|B\.?\s?Eng\.?|M\.?\s?Eng\.?|B\.?\s?Tech\.?|M\.?\s?Tech\.?|B\.?\s?Pharm\.?"
        r"|M\.?\s?Pharm\.?|B\.?\s?Arch\.?|M\.?\s?Arch\.?|M\.?\s?Phil\.?|MBA|M\.B\.A\.?|BBA|B\.B\.A\.?|MPH|M\.P\.H\.?"
        r"|MFA|M\.F\.A\.?|MSW|M\.S\.W\.?|MSN|DNP|PsyD|Psy\.D\.?|B\.?Ed\.?|M\.?Ed\.?|DrPH|ScB|AB(?!\s*[A-Z]\d)|SB|SM)(?![A-Za-z])"
        r"|\b(?:[Bb]achelor(?:'s)?|[Mm]aster(?:'s|s)?(?= of| degree|'s| in)|[Dd]octorate|[Dd]octor of|[Dd]octoral degree"
        r"|[Bb]accalaur[ée]at|[Mm]a[iî]trise|[Dd]octorat|[Dd]ipl[ôo]m[ée]e?)")
_INST = (r"\b(?:Universit(?:y|é|e|ät|at|à|a|eit|ade|ad|ies)|College|Institute|Institut|Polytechnic|Polytechnique"
         r"|[ÉE]cole|Medical School|School of Medicine|Hochschule|Academy|Conservatory|Seminary|Faculty of"
         r"|MIT|UCLA|USC|NYU|CMU|ETH|EPFL|KAIST|IISc|IIT|BUET|KUET|CUET|RUET|SUST|IUT|NSU|UC\s[A-Z][a-z]+|Caltech)\b")
_VERB = (r"\b(?:received|earned|obtained|completed|graduated|holds|was awarded|got|attended|studied"
         r"|diplôm[ée]e?|a obtenu|obtenu|titulaire)\b")
_HEAD = r"(?:^|\s)(?:Education|EDUCATION|Formation|FORMATION|Degrees|DEGREES|Academic Background|Études|Diplômes)\b"
_STOP = re.compile(r"\b(?:Professor|Professeur|Chair|Director|Department|Dept|Office|Phone|Tel|Email|E-mail|Fax|Room"
                   r"|Suite|Street|Avenue|Ave|Blvd|Hall|Building)\b")

_UG = (r"(?<![A-Za-z])(?:B\.?\s?Sc\.?|B\.\s?S\.?|BS|BSc|BSE|BSEE|BSME|BSCE|B\.\s?A\.|BA|B\.\s?E\.|BE"
       r"|B\.?\s?Eng\.?|B\.?\s?Tech\.?|B\.?\s?Pharm\.?|B\.?\s?Arch\.?|BBA|B\.B\.A\.?|B\.?\s?Com\.?|B\.?Ed\.?"
       r"|M\.?\s?B\.?\s?B\.?\s?S\.?|B\.?D\.?S\.?|LL\.?\s?B\.?|ScB|AB(?!\s*[A-Z]\d)|SB|BSN|B\.S\.N\.?|BFA|B\.F\.A\.?"
       r"|B\.?\s?Sc\.?\s?\(?Hons?\.?\)?)(?![A-Za-z])"
       r"|\b(?:[Bb]achelor(?:'s)?|[Uu]ndergraduate (?:degree|studies|education)|[Bb]accalaur[ée]at"
       r"|[Bb]ac\.)")

_DEG_RE = re.compile(_DEG)
_UG_RE = re.compile(_UG)
_INST_RE = re.compile(_INST)
_VERB_RE = re.compile(_VERB, re.IGNORECASE)
_HEAD_RE = re.compile(_HEAD)


def _gap_ok(gap: str) -> bool:
    return not _STOP.search(gap)


def _check(text: str | None, deg_re: re.Pattern, word: str) -> bool:
    if not text:
        return False
    t = normalize(text)
    for m in deg_re.finditer(t):
        after = t[m.end(): m.end() + 120]
        i = _INST_RE.search(after)
        if i and _gap_ok(after[: i.start()]):
            return True
        before = t[max(0, m.start() - 80): m.start()]
        for j in _INST_RE.finditer(before):
            if _gap_ok(before[j.end():]):
                return True
    for m in _VERB_RE.finditer(t):
        win = t[m.end(): m.end() + 160]
        if _INST_RE.search(win) and (deg_re.search(win) or re.search(word, win)):
            return True
    for m in _HEAD_RE.finditer(t):
        win = t[m.end(): m.end() + 250]
        if deg_re.search(win) and (_INST_RE.search(win) or re.search(r"\b(?:19|20)\d\d\b", win)):
            return True
    return False


def has_degree_info(text: str | None) -> bool:
    """A degree of any level named together with an institution."""
    return _check(text, _DEG_RE, r"\b(?:degree|diplôme|grade)\b")


def has_undergrad_info(text: str | None) -> bool:
    """A bachelor-level degree named together with an institution."""
    return _check(text, _UG_RE, r"\b(?:undergraduate degree|bachelor|baccalaur[ée]at)")
