"""classify_title(title) -> 'tenure' | 'rct' | 'excluded' | 'unknown'  (SPEC §3, INTERFACES › directories).

- tenure:   Assistant / Associate / Full Professor, Distinguished/Regents/University Professor,
            endowed or named chairs (incl. Canada Research Chair).
- rct:      Research / Clinical / Teaching Professor, Professor of Practice, Professor of Instruction,
            Professor of Teaching, teaching-stream, clinician-educator, in-residence, non-tenure-track
            professors, and their Assistant/Associate variants.
- rct also: full-time lecturers (Lecturer, Senior/Principal/Teaching/Continuing Lecturer, LSOE) and
  Research/Teaching Faculty (SPEC §3, 2026-12-01)
- excluded: emeritus, adjunct/visiting/part-time/sessional/guest lecturers, instructors, adjuncts, visiting,
  postdocs, staff, students
            (+ adjunct-equivalents: affiliate, courtesy, honorary, volunteer, guest professors).
- unknown:  no usable title (empty, "Chair", "Director", "MD", ...). Profiles are still fetched.

A title can hold several appointments ("Professor and Chair; Adjunct Professor of Biology").
Each appointment is classified on its own and the best one wins: tenure > rct > excluded > unknown.
French (Québec) titles are handled: professeur adjoint = assistant (NOT adjunct), agrégé = associate,
titulaire = full, associé/invité/émérite = excluded, de clinique / sous octroi = rct.
"""
from __future__ import annotations

import re
import unicodedata

TENURE, RCT, EXCLUDED, UNKNOWN = "tenure", "rct", "excluded", "unknown"
_RANK = {TENURE: 3, RCT: 2, EXCLUDED: 1, UNKNOWN: 0}

_PROF = re.compile(r"\bprof(?:essor|esseure?|\.)?s?\b")

# Phrases that contain a track word but are NOT a non-tenure track; neutralised before matching.
_CARVE_OUTS = [
    (re.compile(r"\bclinical (psychology|psychological|science|sciences|neuropsychology)\b"), r"clinicalfield \1"),
    (re.compile(r"\bclinical and translational\b"), "clinicalfield translational"),
    (re.compile(r"\bteaching (and|&) learning\b"), "teachingfield learning"),
    (re.compile(r"\bresearch (methods|methodology|design)\b"), r"researchfield \1"),
    (re.compile(r"\bclinical (laboratory|lab) science"), "clinicalfield laboratory science"),
]

# Inside a professor appointment: any of these makes it excluded.
_EXCL_MOD = re.compile(
    r"\b(emerit(?:us|a|i|ae)|[ée]m[ée]rite|retired|former|late|"
    r"adjunct|adj\.|visiting|invit[ée]e?|guest|"
    r"affiliate|affiliated|courtesy|honorary|honoris|volunteer|voluntary|"
    r"associ[ée]e?|"  # Québec 'professeur associé' = affiliate/adjunct (English 'associate' is a different word)
    r"post-?doc(?:toral)?|postdoc|part-?time|sessional|"
    r"extraordinary|consulting)\b"
)
# Inside a professor appointment: any of these makes it rct (checked after exclusions).
_RCT_MOD = re.compile(
    r"\b(research|clinical|clinique|clinicien(?:ne)?|teaching|instruction|instructional|"
    r"practice|pratique|"
    r"clinician[- ]educator|educator track|in[- ]residence|"
    r"sous octroi|chercheur|chercheure|non[- ]?tenure|nontenure|non[- ]tenure[- ]track|"
    r"teaching[- ]stream|education[- ]stream)\b"
)
# Non-professor appointments that are explicitly out of scope.
_EXCL_PLAIN = re.compile(
    r"\b(lecturer|lectr|instructor|instructeur|ma[iî]tre de langue|stagiaire|charg[ée]e? de cours|charg[ée]e? d'enseignement|"
    r"teaching fellow|teaching assistant|"
    r"post-?doc(?:toral)?|postdoc|fellow|resident|"
    r"emerit(?:us|a|i|ae)|retired|"
    r"adjunct|visiting|"
    r"staff|administrator|administrative|coordinator|manager|assistant to|specialist|technician|"
    r"technologist|secretary|receptionist|advisor|adviser|counselor|librarian|archivist|accountant|"
    r"housekeeper|custodian|coach|treasurer|controller|bursar|cashier|clerk|recruiter|police|officer|"
    r"program associate|extension associate|extension agent|talent|payroll|budget|facilities|maintenance|"
    r"groundskeeper|chef|cook|driver|mechanic|electrician|plumber|carpenter|painter|security guard|"
    r"lab assistant|office assistant|program assistant|executive assistant|associate director of|"
    r"assistant director|associate registrar|registrar|"
    r"analyst|programmer|developer|software engineer|nurse practitioner|registered nurse|"
    r"student|graduate student|graduate research assistant|ph\.?d\.? candidate|doctoral candidate|alumn\w*|"
    r"research associate|research assistant|research scientist|research fellow|scientist|"
    r"intern|trainee|scholar in residence)\b"
)
_RCT_PLAIN = re.compile(
    r"\b(lecturers?|lsoe|lecturer with (?:potential )?security of employment|"
    r"(?:senior |principal |associate |assistant )?(?:research|teaching) faculty)\b")
# Named / endowed chairs count as tenure even without the word 'professor'.
_CHAIR = re.compile(
    r"\b(endowed chair|named chair|research chair|canada research chair|cerc|"
    r"chaire de recherche|distinguished chair|chair professor|eminent scholar)\b"
)

_SPLIT_HARD = re.compile(r"\s*(?:;|\||\n|•|·|/|<br>)\s*")
# A fragment naming another role is its own appointment, not a modifier of the professor before it
# ("Professor and Director of Research" must not become a research professor).
_ROLE_NOUN = re.compile(
    r"\b(director|co-director|chair|chairs?person|dean|head|provost|president|chancellor|coordinator|"
    r"program|programs|center|centre|institute|department|dept|school|college|faculty of|division|section|"
    r"vice|lead|leader|founder|member|editor|fellow|scholar|investigator|physician|surgeon|"
    r"attending|chief|officer|holder|laboratory|lab)\b"
)
_SPLIT_SOFT = re.compile(r"\s*(?:,|\band\b|&|\s-\s|–|—)\s*")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).replace(" ", " ").lower()
    s = re.sub(r"[()\[\]{}]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    for pat, rep in _CARVE_OUTS:
        s = pat.sub(rep, s)
    return s


def _appointments(s: str) -> list[str]:
    """Split a title into appointments. Fragments without 'professor' are modifiers of the
    preceding professor fragment ("Professor, Emeritus" / "Associate Professor, Teaching Stream")."""
    out: list[str] = []
    for hard in _SPLIT_HARD.split(s):
        if not hard:
            continue
        frags = [f for f in _SPLIT_SOFT.split(hard) if f]
        group: list[str] = []
        for f in frags:
            standalone = _PROF.search(f) or _ROLE_NOUN.search(f) or _CHAIR.search(f)
            if standalone and group:
                out.append(" ".join(group))
                group = []
            group.append(f)
            if _ROLE_NOUN.search(f) and not _PROF.search(f):
                out.append(" ".join(group))
                group = []
        if group:
            out.append(" ".join(group))
    return out


def _classify_one(a: str) -> str:
    if _PROF.search(a) or "professeur" in a or "professeure" in a:
        if _EXCL_MOD.search(a):  # 'associ[ée]' never matches English 'associate'
            return EXCLUDED
        if _RCT_MOD.search(a):
            return RCT
        return TENURE
    if _CHAIR.search(a):
        return TENURE
    # SPEC §3 (Owner, 2026-12-01): full-time lecturers and research/teaching faculty are rct;
    # adjunct/visiting/part-time/sessional/guest/affiliate/emeritus ones stay excluded.
    if _RCT_PLAIN.search(a):
        return EXCLUDED if (_EXCL_MOD.search(a) or re.search(r"\binstructor\b", a)) else RCT
    if _EXCL_PLAIN.search(a):
        return EXCLUDED
    return UNKNOWN


def classify_title(title: str | None, context: str | None = None) -> str:
    """Classify a raw directory title. `context` is an optional section heading the listing sat
    under (e.g. "Emeriti Faculty", "Clinical Faculty", "Staff"); it only refines the result."""
    t = _norm(title or "")
    best = UNKNOWN
    for a in _appointments(t):
        c = _classify_one(a)
        if _RANK[c] > _RANK[best]:
            best = c
    if context:
        best = _apply_context(best, _norm(context))
    return best


_CTX_EXCL_ALL = re.compile(r"\b(emerit\w*|retired|adjunct|visiting|affiliated?|courtesy|honorary|volunteer|in memoriam)\b")
_CTX_EXCL_NONPROF = re.compile(
    r"\b(staff|students?|graduate|postdoc\w*|post-doctoral|instructors?|fellows|alumni|"
    r"administration|administrative|researchers|research associates|scientists)\b"
)
_CTX_RCT = re.compile(r"\b(research|clinical|teaching|practice|instructional)\b.*\b(faculty|professors?|track|stream)\b")


def _apply_context(cls: str, ctx: str) -> str:
    if _CTX_EXCL_ALL.search(ctx) and cls in (TENURE, RCT, UNKNOWN):
        return EXCLUDED
    if cls == UNKNOWN and _CTX_EXCL_NONPROF.search(ctx) and not re.search(r"\bfaculty\b", ctx):
        return EXCLUDED
    if cls == TENURE and _CTX_RCT.search(ctx):
        return RCT
    return cls


# Owner-approved crawl ORDER within an institution (nothing is skipped): engineering, then health sciences,
# then natural sciences / math, then business / economics, then everything else.
_DEPT_TIERS = [
    re.compile(r"engineer|\bcs\b|comput|informatic|electrical|\bece\b|\beecs\b|mechanical|\bmech\b|civil|"
               r"chemical eng|chem-?eng|cheme|industrial|biomedical|\bbme\b|materials|aerospace|robotic|"
               r"data science|cyber|software", re.I),
    re.compile(r"medic|\bmed\b|health|pharm|nursing|clinical|dent|surg|pediatric|psychiatr|oncolog|cardio|"
               r"neurolog|radiolog|patholog|\bsom\b|public-?health|epidemiolog|biostat", re.I),
    re.compile(r"physic|chemi|biolog|bioscien|math|statist|geolog|earth|environment|ecolog|astronom|"
               r"neurosci|science", re.I),
    re.compile(r"business|econom|financ|accounting|management|marketing|\bmba\b|commerce", re.I),
]


def dept_rank(*texts: str | None) -> int:
    """0 = engineering/CS ... 3 = business/economics, 4 = everything else (arts, athletics, admin...)."""
    t = " ".join(x for x in texts if x)
    for i, rx in enumerate(_DEPT_TIERS):
        if rx.search(t):
            return i
    return len(_DEPT_TIERS)
