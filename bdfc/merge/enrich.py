"""Fill empty faculty.csv columns from stored evidence, with no AI and no new fetches (task 352c484f).

Sources, strongest first; a value already set by the verifier or a listing is never replaced:
  * profile_url   - a listing of any merged candidate (done in export.person_row), else a stored candidate URL on
                    the institution's own domain.
  * homepage_url  - a URL the person lists themselves (ORCID researcher-urls / OpenAlex / Wikidata homepages, all
                    stored in candidates.urls), minus identifier, social and publisher hosts.
  * degrees       - ORCID education lines (source_note.record_text / orcid_record_text), Wikidata "Educated at"
                    lines, then degree lines on the cached profile / CV / homepage pages of the person
                    (the same pages the crawler already fetched).
  * undergrad_year- also the year in the BD degree line the verifier quoted (fastpath.find_degree).
  * joining_year  - ORCID employment start at this institution (faculty-role chain), source 'stated'.
Everything is a pure function of the DB + page cache, so it is rerun on every export.
"""
from __future__ import annotations

import json
import re
from datetime import date
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlparse

from . import dedupe

# ---------------------------------------------------------------- URLs

_NOT_HOMEPAGE_HOSTS = re.compile(
    r"(?i)(^|\.)(orcid\.org|wikidata\.org|wikipedia\.org|openalex\.org|scholar\.google\.[a-z.]+|linkedin\.com|"
    r"facebook\.com|fb\.com|twitter\.com|x\.com|instagram\.com|youtube\.com|youtu\.be|researchgate\.net|"
    r"webofscience\.com|publons\.com|scopus\.com|semanticscholar\.org|dblp\.org|ieee\.org|acm\.org|"
    r"ncbi\.nlm\.nih\.gov|pubmed\.gov|doi\.org|sciencedirect\.com|springer\.com|wiley\.com|mathgenealogy\.org|"
    r"github\.com|gitlab\.com|bitbucket\.org|medium\.com|kaggle\.com|academia\.edu|ssrn\.com|arxiv\.org|"
    r"clarivate\.com|researcherid\.com|loop\.frontiersin\.org|authorea\.com|zenodo\.org|figshare\.com|"
    r"osf\.io|scienceopen\.com|mendeley\.com|researcher\.life|scival\.com|elsevier\.com|tiktok\.com|"
    r"pinterest\.com|vimeo\.com|soundcloud\.com|goo\.gl|bit\.ly|t\.co|archive\.org|web\.archive\.org|"
    r"sciprofiles\.com|amazon\.[a-z.]+|google\.com|apple\.com|mailto)$")
_FILE_EXT = re.compile(r"(?i)\.(pdf|docx?|pptx?|jpe?g|png|zip)(\?|$)")


_ROSTER_URL = re.compile(r"(?i)(//(?:catalogs?|bulletins?)\.|/(?:catalogs?|bulletins?|calendar)(?:/|$)|faculty-roster)")


_ROSTER_PATH = re.compile(r"(?i)/(?:directory|candidate_directory|search|listing|personnel)\b|/(?:people|faculty|staff)/?$")


def is_roster_url(u: str | None) -> bool:
    """A course-catalog / calendar / directory page that lists many people: never one person's homepage."""
    if not u:
        return False
    path = urlparse(u).path or "/"
    return bool(_ROSTER_URL.search(u) or _ROSTER_PATH.search(path))


def _host(u: str) -> str:
    try:
        return (urlparse(u).hostname or "").lower()
    except ValueError:
        return ""


def member_urls(m) -> list[str]:
    """Every stored URL of a candidate: candidates.urls, source_note.orcid_urls and Wikidata homepages."""
    out = []
    try:
        v = json.loads(m["urls"] or "[]")
        out += [x for x in v if isinstance(x, str)] if isinstance(v, list) else []
    except (ValueError, TypeError):
        pass
    note = dedupe._note(m)
    for k in ("orcid_urls", "homepages"):
        v = note.get(k)
        if isinstance(v, list):
            out += [x for x in v if isinstance(x, str)]
    seen, res = set(), []
    for u in out:
        u = u.strip()
        if re.match(r"(?i)https?://", u) and u not in seen:
            seen.add(u)
            res.append(u)
    return res


def _inst_domains(con, inst_id: str | None) -> list[str]:
    if not inst_id:
        return []
    r = con.execute("SELECT primary_domain, extra_domains FROM institutions WHERE inst_id=?", (inst_id,)).fetchone()
    if not r:
        return []
    doms = [r[0]] if r[0] else []
    try:
        doms += [d for d in json.loads(r[1] or "[]") if isinstance(d, str)]
    except (ValueError, TypeError):
        pass
    return [d.lower().lstrip(".").removeprefix("www.") for d in doms if d]


def _on_domain(host: str, doms: list[str]) -> bool:
    host = host.removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in doms)


_COMMON = {"md", "mohammad", "muhammad", "mohammed", "mohd", "abdul", "abdur", "islam", "rahman", "hossain", "hussain",
           "ahmed", "ahmad", "khan", "hasan", "hassan", "begum", "akter", "akhter", "uddin", "alam", "ali", "kumar",
           "chowdhury", "sarker", "sultana", "khatun", "mia", "miah", "bhuiyan", "hoque", "haque", "mahmud", "mamun"}
_PERSONAL_HOSTS = re.compile(r"(?i)(^|\.)(sites\.google\.com|github\.io|wordpress\.com|wixsite\.com|weebly\.com|"
                             r"blogspot\.com|netlify\.app|vercel\.app|notion\.site|about\.me|carrd\.co|webs\.com)$")
_DIRECTORY_PATH = re.compile(r"(?i)/(?:directory|candidate_directory|search|catalogs?|listing|personnel|email-protection)\b|"
                             r"/(?:people|faculty|staff|about|research|labs?)/?$|/index\.(?:php|html?)$")
_BAD_HOSTS = re.compile(r"(?i)(^|\.)(lens\.org|skype\.com|uni-trier\.de|trier\.de|ruc\.dk|orcid-eu\.org)$|\.bd$")


def name_in_url(name_tokens: set[str], url: str) -> bool:
    """The URL names the person: two name tokens, or one token that is not a very common Bangladeshi name part."""
    u = unicodedata.normalize("NFKD", url).encode("ascii", "ignore").decode().lower()
    hit = {t for t in name_tokens if len(t) >= 4 and t in u}
    return len(hit) >= 2 or bool(hit - _COMMON)


_OTHER_DOMAINS: dict[int, set[str]] = {}


def _other_institution_domains(con) -> set[str]:
    """Web domains of every institution in the census (one query per connection)."""
    if id(con) not in _OTHER_DOMAINS:
        _OTHER_DOMAINS.clear()
        out: set[str] = set()
        for iid in (r[0] for r in con.execute("SELECT inst_id FROM institutions")):
            out.update(_inst_domains(con, iid))
        _OTHER_DOMAINS[id(con)] = out
    return _OTHER_DOMAINS[id(con)]


def _is_other_institution(con, host: str) -> bool:
    parts = host.removeprefix("www.").split(".")
    doms = _other_institution_domains(con)
    return any(".".join(parts[i:]) in doms for i in range(len(parts) - 1))


def find_urls(con, p: dedupe.Person, inst_id: str | None, toks: set[str]) -> dict:
    """{'profile_url', 'homepage_url', 'linkedin_url'} from stored candidate URLs (each key only if found).
    A URL the person listed in their own ORCID/OpenAlex/Wikidata record is used only when it is plainly theirs:
    an institutional page that names them, a personal-hosting site,
    or a page whose address names them. Directory/search pages, BD-hosted pages and identifier sites never."""
    doms = _inst_domains(con, inst_id)
    out: dict[str, str] = {}
    for m in p.members:
        for u in member_urls(m):
            h = _host(u)
            if not h or _FILE_EXT.search(u):
                continue
            if h.endswith("linkedin.com"):
                if re.search(r"(?i)linkedin\.com/in/[^/?#]+", u):
                    out.setdefault("linkedin_url", u.split("?")[0])
                continue
            if _NOT_HOMEPAGE_HOSTS.search(h) or _BAD_HOSTS.search(h):
                continue
            path = urlparse(u).path or "/"
            named = name_in_url(toks, u)
            if _DIRECTORY_PATH.search(path):
                continue
            if _on_domain(h, doms):
                if len(path) > 1 and named:   # an unnamed institutional page may be a group or office page: skipped
                    out.setdefault("profile_url", u)
            elif _is_other_institution(con, h):
                continue   # a page of ANOTHER institution is that institution's profile (a namesake or a former post)
            elif named or _PERSONAL_HOSTS.search(h):
                out.setdefault("homepage_url", u)
    return out


# ---------------------------------------------------------------- degrees

_PHD = re.compile(r"(?i)(?<![a-z])(?:ph\.?\s?d\.?|d\.?\s?phil\.?|sc\.?\s?d\.?|doctor of philosophy|doctorate|"
                  r"doctoral degree|dr\.?\s?ing\.?|dr\.?\s?rer\.?\s?nat\.?)(?![a-z])")
_MS = re.compile(r"(?<![A-Za-z])(?:M\.?\s?Sc\.?|M\.\s?S\.?|MS|MSc|M\.?\s?A\.|MA|M\.?\s?Eng\.?|M\.?\s?Tech\.?|MBA|M\.B\.A\.?|"
                 r"M\.?\s?Phil\.?|MPH|M\.P\.H\.?|MFA|MSW|MSN|M\.?\s?Arch\.?|M\.?\s?Pharm\.?|MPA|MPP|MSS|MURP|M\.?\s?Ed\.?|"
                 r"MEng|MSE|MSEE|SM|S\.M\.|MCS|M\.?\s?Comp\.?|LL\.?M\.?)(?![A-Za-z])"
                 r"|(?i:\bmaster(?:'?s)?\b|\bma[iî]trise\b)")
_UG = re.compile(r"(?<![A-Za-z])(?:B\.?\s?Sc\.?|B\.\s?S\.?|BS|BSc|B\.?\s?A\.|BA|B\.?\s?E\.|BE|B\.?\s?Eng\.?|B\.?\s?Tech\.?|"
                 r"BBA|B\.B\.A\.?|B\.?\s?Pharm\.?|B\.?\s?Arch\.?|LL\.?\s?B\.?|MBBS|M\.B\.B\.S\.?|BDS|B\.D\.S\.?|BSS|"
                 r"B\.S\.S\.?|BSE|BSEE|BSME|BSCE|B\.?\s?Com\.?|BFA|BSN|ScB|SB|AB|S\.B\.|B\.?\s?Ed\.?|BURP|BCS)(?![A-Za-z])"
                 r"|(?i:\bbachelor(?:'?s)?\b|\bbaccalaur[ée]at\b|\bundergraduate degree\b)")
_BAD_ROLE = re.compile(r"(?i)\b(student|candidate|postdoc|post-doc|fellow|visiting|exchange|diploma|certificate|"
                       r"non-degree|short course|training|summer school|HSC|SSC|A[- ]level|O[- ]level|high school)\b")


def level_of(degree: str | None) -> str | None:
    """'phd' | 'ms' | 'ug' for a degree label like 'B.Sc in Chemical Engineering' or 'Master of Science'."""
    if not degree or _BAD_ROLE.search(degree):
        return None
    d = degree.strip()
    if _PHD.search(d):
        return "phd"
    if re.search(r"(?i)\b(doctor of (medicine|dental|veterinary|pharmacy|public health)|M\.?D\.?\b|D\.?D\.?S\.?|DMD|DVM|J\.?D\.?\b)", d) \
            and not _UG.search(d):
        return None   # professional doctorates are neither a PhD nor a master's here
    if _UG.search(d):
        # "Master of Science" never matches _UG, but "MBBS"/"BS" inside "MS/BS" lists would: keep only if no master's token first
        mm, um = _MS.search(d), _UG.search(d)
        if mm and mm.start() < um.start():
            return "ms"
        return "ug"
    if _MS.search(d):
        return "ms"
    return None


@dataclass
class Edu:
    org: str
    country: str | None
    level: str
    year: int | None      # end year when stated
    source: str


MAX_YEAR = 2026   # the census snapshot year; a later end year is a plan, not a degree
_AFF = re.compile(r"^(?P<kind>Education|Qualification|Employment|Invited-position):\s*(?P<rest>.+)$")
_ORG_WHERE = re.compile(r"^(?P<org>.*?)(?:\s+\((?P<where>[^()]*)\))?$")
_YRS = re.compile(r"^(?P<a>\d{4}|\?)-(?P<b>\d{4}|present)$")


def parse_orcid_lines(text: str | None) -> list[dict]:
    """The quotable ORCID record text -> [{'kind','org','country','role','dept','start','end'}]. Matches
    scholarly.orcid.fmt_aff: 'Kind: Org (City, Region, CC) | Role; Dept | 2014-2015'."""
    out = []
    for line in (text or "").splitlines():
        m = _AFF.match(line.strip())
        if not m:
            continue
        parts = [x.strip() for x in m["rest"].split(" | ")]
        start = end = None
        dated = False
        if len(parts) > 1 and (y := _YRS.match(parts[-1])):
            dated = True
            start = int(y["a"]) if y["a"] != "?" else None
            end = int(y["b"]) if y["b"] != "present" else None
            parts = parts[:-1]
        ow = _ORG_WHERE.match(parts[0])
        org = (ow["org"] if ow else parts[0]).strip()
        where = (ow["where"] if ow and ow["where"] else "")
        country = where.split(",")[-1].strip() if where else None
        role = dept = None
        if len(parts) > 1:
            role, _, dept = parts[1].partition(";")
            role, dept = role.strip() or None, dept.strip() or None
        out.append({"kind": m["kind"].lower(), "org": org, "country": country if country and len(country) == 2 else None,
                    "role": role, "dept": dept, "start": start, "end": end,
                    "ongoing": dated and end is None})
    return out


def orcid_texts(p: dedupe.Person) -> list[tuple[str | None, str]]:
    """[(orcid id, record text)] of the person's ORCID-backed members. The two keys are mutually informative:
    ORCID candidates carry record_text, enriched OpenAlex/Wikidata/DBLP candidates carry orcid_record_text."""
    out = []
    for m in p.members:
        n = dedupe._note(m)
        oid = dedupe.orcid_of(m)
        t = n.get("orcid_record_text") or (n.get("record_text") if m["source"] == "orcid" else None)
        if isinstance(t, str) and t.strip():
            out.append((oid, t))
    return out


def _distinct_orcids(p: dedupe.Person) -> set[str]:
    return {o for o in (dedupe.orcid_of(m) for m in p.members) if o}


def orcid_education(p: dedupe.Person) -> list[Edu]:
    """Education entries from the person's ORCID record. Skipped when the merged person holds several ORCIDs
    (a profile-page merge across IDs): it is then unclear whose record a line is."""
    if len(_distinct_orcids(p)) > 1:
        return []
    out, seen = [], set()
    for _, t in orcid_texts(p):
        for a in parse_orcid_lines(t):
            if a["kind"] not in ("education", "qualification"):
                continue
            lv = level_of(a["role"])
            key = (a["org"], a["role"], a["end"])
            if a["ongoing"] or (a["end"] or 0) > MAX_YEAR:   # '2019-present': not finished, not a held degree
                continue
            if lv and a["org"] and key not in seen:
                seen.add(key)
                out.append(Edu(a["org"], a["country"], lv, a["end"], "orcid"))
    return out


_WD_EDU = re.compile(r"^Educated at:\s*(?P<org>[^()]+?)\s*(?:\((?P<deg>[^()]*)\))?\s*(?:,\s*(?P<y>.*))?$")


def wikidata_education(p: dedupe.Person) -> list[Edu]:
    """'Educated at: Org (Degree)[, 2008-2012]' lines of Wikidata candidates (P69)."""
    out = []
    for m in p.members:
        if m["source"] != "wikidata":
            continue
        for line in (dedupe._note(m).get("record_text") or "").splitlines():
            w = _WD_EDU.match(line.strip())
            if not w or not w["deg"]:
                continue
            lv = level_of(w["deg"])
            ys = re.findall(r"\b(19[4-9]\d|20[0-3]\d)\b", w["y"] or "")
            if lv:
                out.append(Edu(w["org"].strip(), None, lv, int(ys[-1]) if ys else None, "wikidata"))
    return out


# ------------------------------------------------ degree lines on cached person pages

_YEAR = re.compile(r"\b(19[4-9]\d|20[0-3]\d)\b")
_ENTRY = re.compile(r"[^;|•·\t]+")
_CONN = {"of", "at", "and", "the", "de", "du", "des", "di", "da", "in", "for", "on", "&", "la", "le", "y"}
_INST_KW = re.compile(r"^(University|Universities|Universit[éàáäa]t?|Universidad|Università|Institute|Institut|College|"
                      r"Polytechnic|Polytechnique|École|Ecole|Academy|Hochschule|Universitas)$")
_FIELD_WORDS = {"engineering", "science", "sciences", "physics", "chemistry", "mathematics", "biology", "medicine",
                "computer", "electrical", "mechanical", "civil", "economics", "statistics", "management", "business",
                "studies", "department", "dept", "school", "dissertation", "thesis", "advisor", "adviser", "supervisor",
                "research", "laboratory", "lab", "ph", "phd", "bachelor", "master", "masters", "degree", "degrees",
                "received", "earned", "obtained", "completed", "from", "joined", "graduated", "he", "she", "his", "her",
                "dr", "prof", "professor", "and", "or", "the", "in", "with", "then", "a", "an", "mathematical", "applied",
                "information", "technology", "materials", "environmental", "chemical", "industrial", "systems", "data",
                "accounting", "finance", "marketing", "health", "public", "nursing", "pharmacy", "education", "psychology",
                "sociology", "political", "geography", "geology", "agriculture", "agricultural", "biomedical",
                "biochemistry", "microbiology", "genetics", "neuroscience", "architecture", "design", "law", "history",
                "english", "literature", "philosophy", "language", "languages", "robotics", "software", "communication",
                "communications", "automation", "control", "power", "energy", "electronics", "ecology", "forestry"}
# words that may begin an institution name even though they look like field words
_NAME_OK_FIRST = {"school"}
_TOK = re.compile(r"[A-Za-zÀ-ÿ][\w'’.&\-]*|[,;()]")
_MULTI_CAMPUS = re.compile(r"(?i)^(?:the )?university of (?:california|illinois|wisconsin|texas|maryland|michigan|minnesota|"
                           r"missouri|north carolina|massachusetts|colorado|nebraska|tennessee|washington|arkansas|"
                           r"alabama|oklahoma|connecticut)$|^(?:state|city) university of new york$")
_CAMPUS = re.compile(r"(?i)^,\s*(berkeley|davis|irvine|los angeles|san diego|san francisco|santa barbara|santa cruz|"
                     r"riverside|merced|urbana[- ]champaign|urbana|chicago|madison|milwaukee|austin|dallas|arlington|"
                     r"san antonio|college park|baltimore|ann arbor|dearborn|twin cities|minneapolis|columbia|"
                     r"chapel hill|charlotte|greensboro|amherst|boston|lowell|dartmouth|boulder|denver|colorado springs|"
                     r"lincoln|omaha|knoxville|seattle|fayetteville|birmingham|huntsville|norman|storrs|el paso|"
                     r"houston|buffalo|stony brook|albany|binghamton|rolla|kansas city|st\.? louis)\b")


def _inst_in(segment: str) -> list[tuple[int, int, str]]:
    """Institution names in a text segment: maximal runs of capitalised words / connectors around a keyword,
    cut at punctuation, with leading field words ('Electrical Engineering Purdue University') removed."""
    toks = [(m.start(), m.end(), m.group()) for m in _TOK.finditer(segment)]
    out = []
    i = 0
    while i < len(toks):
        # run of name-like tokens
        j = i
        while j < len(toks):
            w = toks[j][2]
            if w in ",;()":
                break
            if not (w[0].isupper() or w.lower() in _CONN or w == "&"):
                break
            j += 1
        run = toks[i:j]
        words = [w for _, _, w in run]
        kw = [k for k, w in enumerate(words) if _INST_KW.match(w.rstrip("."))]
        if kw:
            k0 = kw[0]
            # "University of X": name continues after the keyword; "X University": name precedes it
            start = 0
            for k in range(k0 - 1, -1, -1):
                if words[k].lower() in _FIELD_WORDS and words[k].lower() not in _NAME_OK_FIRST:
                    start = k + 1
                    break
            end = len(words)
            for k in range(k0 + 1, len(words)):
                lw = words[k].lower()
                if lw in _FIELD_WORDS and lw not in _CONN and not (lw in ("engineering", "technology", "science",
                                                                          "sciences", "medicine", "health", "management")
                                                                   and k > 0 and words[k - 1].lower() in ("of", "and", "&")):
                    end = k
                    break
            while start < end and words[start].lower() in _CONN:
                start += 1
            while end > start and words[end - 1].lower() in _CONN:
                end -= 1
            if end - start >= 2 or (end - start == 1 and not _INST_KW.match(words[start])):
                s0, e0 = run[start][0], run[end - 1][1]
                name = segment[s0:e0].strip().rstrip(".")
                if end == len(words) and _MULTI_CAMPUS.match(name) and (c := _CAMPUS.match(segment[e0:])):
                    name += ", " + c.group(1).title().replace("Urbana-Champaign", "Urbana-Champaign")
                    e0 += c.end()
                out.append((s0, e0, name))
        i = j + 1 if j == i else j
    return out


_STUDENTISH = re.compile(r"(?i)\b(students?|advisees?|mentees?|supervisees?|co-?authors?|alumni|alumnus|alumnae|"
                         r"trainees?|postdocs?|post-?doctoral|visiting|expected|candidate|ongoing|currently|"
                         r"joined|appointed|assistant professor|associate professor|professor of)\b")
_PAGE_MAX_DEGREE_LINES = 8


def page_education(text: str, surname_ok: bool = True) -> list[Edu]:
    """Degree entries of ONE person's cached profile/CV/homepage: a degree token and exactly one institution in
    the same list entry. Pages with many degree lines (several people) and entries about students/jobs are skipped."""
    from ..verify.fastpath import OTHERS_HEADING
    if not text or not surname_ok:
        return []
    lines = text.splitlines()
    n_deg = sum(1 for l in lines if (_PHD.search(l) or _MS.search(l) or _UG.search(l)) and len(l) < 400)
    if n_deg > _PAGE_MAX_DEGREE_LINES * 3:
        return []
    out: list[Edu] = []
    for line in lines:
        if OTHERS_HEADING.match(line):
            break
        if not line.strip() or len(line) > 700:
            continue
        for seg in (x for e in _ENTRY.findall(line) for x in re.split(r"(?<=\b(?:19|20)\d\d)\.\s+(?=[A-Z])", e)):
            seg = seg.strip()
            if len(seg) < 8 or _STUDENTISH.search(seg):
                continue
            # a sentence like "He received his B.Sc. from X in 2001 and Ph.D. from Y in 2007" -> split at 'and'
            for part in re.split(r"(?i)\b(?:and then|and|then|followed by)\b(?=[^.]{0,40}(?:ph\.?d|m\.?s|b\.?s|master|bachelor|doctor))", seg):
                lv = None
                # nearest degree token level in this part (first token wins)
                toks = [(m.start(), "phd") for m in _PHD.finditer(part)] + [(m.start(), "ms") for m in _MS.finditer(part)] \
                    + [(m.start(), "ug") for m in _UG.finditer(part)]
                if not toks:
                    continue
                toks.sort()
                lv = toks[0][1]
                if lv == "ms" and re.search(r"(?i)\bmaster'?s? (?:thesis|student)", part):
                    continue
                insts = _inst_in(part)
                if len(insts) != 1:
                    continue
                ys = _YEAR.findall(part)
                out.append(Edu(insts[0][2], None, lv, int(ys[-1]) if len(set(ys)) == 1 or ys else None, "page"))
    return out


# ------------------------------------------------ choosing values

SOURCES = ("orcid", "wikidata", "quote", "page")   # strongest first
_STOP = {"of", "the", "and", "at", "in", "for", "de", "du", "la", "le", "university", "college", "institute",
         "school", "universite", "universidad", "universitat", "polytechnic", "technology"}


def _toks(s: str) -> set[str]:
    t = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return {w for w in re.split(r"[^a-z0-9]+", t) if w and w not in _STOP}


def same_org(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    from ..keywords import canonical_bd_institution
    ca, cb = canonical_bd_institution(a, assume_bd=True), canonical_bd_institution(b, assume_bd=True)
    if ca and cb:
        return ca == cb
    ta, tb = _toks(a), _toks(b)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    inter = len(ta & tb)
    return inter >= 2 and inter / min(len(ta), len(tb)) >= 0.8 or (inter >= 1 and inter == len(ta) == len(tb))


def _pick(entries: list[Edu], level: str) -> Edu | None:
    """One entry of a level: ORCID/Wikidata before page text; among them an unambiguous one. Several entries at
    different organisations are ambiguous unless dated: then the earliest (bachelor/master) or latest (PhD) wins."""
    for src in SOURCES:
        es = [e for e in entries if e.level == level and e.source == src]
        if not es:
            continue
        orgs = []
        for e in es:
            if not any(same_org(e.org, o.org) for o in orgs):
                orgs.append(e)
        if len(orgs) == 1:
            ys = [e.year for e in es if e.year and same_org(e.org, orgs[0].org)]
            return Edu(orgs[0].org, orgs[0].country, level, (max(ys) if level == "phd" else min(ys)) if ys else None, src)
        dated = [e for e in es if e.year]
        if len(dated) == len(es):
            return (max if level == "phd" else min)(dated, key=lambda e: e.year)
        if src != "page":
            return None   # ambiguous record: do not guess
        return None
    return None


def fill_degrees(row: dict, entries: list[Edu]) -> list[str]:
    """Fill empty degree columns of `row` in place from `entries`; fill a missing year only from an entry at the
    same organisation as the existing institution. Returns the names of the columns filled."""
    filled = []
    cols = {"ug": ("undergrad_institution", "undergrad_year"), "ms": ("ms_institution", None),
            "phd": ("phd_institution", "phd_year")}
    for lv, (ic, yc) in cols.items():
        if row.get(ic):
            if yc and not row.get(yc):
                same = [e for e in entries if e.level == lv and e.year and same_org(row[ic], e.org)]
                same.sort(key=lambda e: SOURCES.index(e.source))
                if same:
                    row[yc] = same[0].year
                    filled.append(yc)
            continue
        e = _pick(entries, lv)
        if e:
            row[ic] = e.org
            filled.append(ic)
            if yc and e.year:
                row[yc] = e.year
                filled.append(yc)
    return filled


# ------------------------------------------------ joining year

def joining_year_from_orcid(con, p: dedupe.Person, inst_id: str | None, same_inst) -> int | None:
    """Start year of the faculty-role employment chain at `inst_id` that is still open ('2018-present'), from
    the person's ORCID record. None when the record has no open faculty entry there, or several ORCIDs."""
    from ..scholarly.orcid import faculty_role
    if not inst_id or len(_distinct_orcids(p)) > 1:
        return None
    best = None
    for _, t in orcid_texts(p):
        ents = [a for a in parse_orcid_lines(t) if a["kind"] == "employment" and a["org"]
                and faculty_role(a["role"]) is True and a["start"]
                and same_inst(inst_id, name=a["org"], country=a["country"])]
        cur = [a for a in ents if a["end"] is None]
        if not cur:
            continue
        start = min(a["start"] for a in cur)
        done = [a for a in ents if a["end"] is not None]
        grew = True
        while grew:   # extend backwards over faculty entries that ended when (or after) the chain began
            grew = False
            for a in done:
                if a["end"] >= start - 1 and a["start"] < start:
                    start, grew = a["start"], True
        best = start if best is None else min(best, start)
    return best


ENRICHED = ("profile_url", "homepage_url", "linkedin_url", "joining_year", "joining_year_source",
            "undergrad_institution", "undergrad_year", "ms_institution", "phd_institution", "phd_year")


def mentions_person(text: str, names) -> bool:
    """The page names the person (a surname of one of their names appears): guards against a stale URL."""
    from ..verify.fastpath import _surname_on_page
    return any(_surname_on_page(n, text) for n in names if n)


def bd_degrees(text: str, source: str = "page") -> list[Edu]:
    """The bachelor's / master's at a Bangladeshi institution found by the verifier's own rule parser."""
    from ..verify.fastpath import find_degree
    d = find_degree(text) if text else None
    if not d or not d.get("institution"):
        return []
    return [Edu(d["institution"], "BD", "ug" if d["level"] == "bachelor" else "ms", d.get("year"), source)]


def orcid_department(p: dedupe.Person, inst_id: str | None, same_inst) -> str | None:
    """Department of the person's current ORCID employment at `inst_id` (a faculty-role entry preferred, then the
    latest start); None when the record gives none or the person holds several ORCIDs."""
    from ..scholarly.orcid import faculty_role
    if not inst_id or len(_distinct_orcids(p)) > 1:
        return None
    best = None
    for _, t in orcid_texts(p):
        for a in parse_orcid_lines(t):
            if (a["kind"] != "employment" or not a["dept"] or (a["end"] is not None and a["end"] < date.today().year)
                    or not same_inst(inst_id, name=a["org"], country=a["country"])):
                continue
            key = (faculty_role(a["role"]) is True, a["start"] or 0)
            if best is None or key > best[0]:
                best = (key, a["dept"])
    return best[1] if best else None
