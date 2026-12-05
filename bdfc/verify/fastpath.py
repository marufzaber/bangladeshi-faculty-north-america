"""Rule fast path: decide High / bd_undergrad without the model when the evidence is conclusive (Owner's rule,
2026-12-01). Anything not clearly conclusive returns None and goes to the AI as before.

Keyword candidates: the person's OWN text (a directory/catalog block, or a profile/CV/homepage page fetched
for that listing) has a bachelor-level degree token whose nearest degree token on the same line is followed or
preceded, within MAX_GAP chars, by a STRONG Bangladeshi institution match (pattern mode 'strong', group
'institution'; never DU/CU-style context abbreviations or places).

ORCID/OpenAlex candidates: a BD education line in the record labelled as a bachelor's (verify.UNDERGRAD_LABEL),
at a recognizable BD institution.

Guards (fall through to AI): page not person-specific (many bachelor tokens; words like students/advisees/
alumni near the match); the candidate's surname not on the page; the quote cannot be mapped verbatim.
"""
from __future__ import annotations

import json
import re

from ..keywords import canonical_bd_institution
from ..keywords.ref import normalize
from ..keywords.scan import _matcher, _resolve
from . import verify as V

MODEL = "rule:bd_bachelor"
MODEL_MASTERS = "rule:bd_masters"
MAX_GAP = 120
PERSON_PAGE_TYPES = ("profile", "cv", "homepage")

# Degree tokens: case-sensitive abbreviations, case-insensitive words.
BACHELOR = re.compile(
    r"(?<![A-Za-z])(?:B\.?\s?Sc\.?(?:\s?Engg?\.?)?|B\.\s?S\.?|BS|BSc|B\.?\s?A\.|BA|B\.?\s?E\.|BE|B\.?\s?Eng\.?|"
    r"B\.?\s?Tech\.?|BBA|B\.B\.A\.?|B\.?\s?Pharm\.?|B\.?\s?Arch\.?|LL\.?\s?B\.?|MBBS|M\.B\.B\.S\.?|BDS|B\.D\.S\.?|"
    r"DVM|D\.V\.M\.?|BSS|B\.S\.S\.?|BURP)(?![A-Za-z])"
    r"|(?i:\bbachelor(?:'s)?\b|\bbaccalaur[ée]at\b)")
# Master's-level, incl. Bangladeshi postgraduate medical degrees (Owner 2026-12-01: a BD master's is High).
MASTERS = re.compile(
    r"(?<![A-Za-z])(?:M\.?\s?B\.?\s?A\.?|M\.?\s?Sc\.?|M\.\s?S\.?|MS|MSc|M\.?\s?A\.|MA|MSS|M\.S\.S\.?|MPH|M\.P\.H\.?|"
    r"M\.?\s?Phil\.?|M\.?\s?Pharm\.?|M\.?\s?Eng\.?|M\.?\s?Tech\.?|M\.?\s?D\.|MD|FCPS)(?![A-Za-z])"
    r"|(?i:\bmaster(?:'s)?\b|\bma[îi]trise\b)")
OTHER_DEGREE = re.compile(
    r"(?<![A-Za-z])(?:Ph\.?\s?D\.?|PhD|D\.?\s?Phil\.?|DrPH|Sc\.?\s?D\.?|FRCS|MRCP|FRCP)(?![A-Za-z])"
    r"|(?i:\bdoctor(?:ate|al)?\b|\bdoctorat\b|\bpost-?doc)")
ANY_DEGREE = re.compile("|".join(f"(?:{r.pattern})" for r in (BACHELOR, MASTERS, OTHER_DEGREE)))
ENTRY = re.compile(r"[^;|•·\t]+")   # list entries within a line ("B.Sc., BUET, 2004; Ph.D., Purdue")
MAX_DEGREE_LINES = 5             # distinct lines with bachelor/master tokens above this: probably several people
OTHER_PEOPLE = re.compile(
    r"(?i)\b(students?|advisees?|mentees?|supervisees?|co-?authors?|alumni|alumnus|alumnae|graduates|"
    r"current members|former members|lab members|group members|our team|trainees?)\b")
YEAR = re.compile(r"\b(19[4-9]\d|20[0-3]\d)\b")
# A section listing other people: degree lines after such a heading are theirs (e.g. "Lab Personnel").
OTHERS_HEADING = re.compile(      # multi-word only: one-word nav items ("People", "Students") are on every page
    r"(?i)^\s*(lab (personnel|members|team)|research (group|team|staff) members|(current|former|our) "
    r"(lab |group |team )?members|group members|team members|(current|former|graduate|ph\.?d\.?|undergraduate|"
    r"master'?s) students|(current|former) (post-?docs?|postdoctoral (fellows|researchers))|lab alumni)\s*:?\s*$")
# Between a degree token and a LATER institution: no sentence break and no other institution.
BETWEEN_BREAK = re.compile(r"[.!?]\s+[A-Z]|(?i:\b(universit\w*|college|institute|school)\b)")


OTHER_SUBJECT = re.compile(     # "Earlier, Sazadur received the B.Sc....": a capitalised subject right before the verb
    r"((?:[A-Z][\w.'’-]*\s+)*[A-Z][\w'’-]*)\s+(?:(?:also|later|then|subsequently|previously|first)\s+)?"
    r"(?:received|earned|holds?|obtained|completed|graduated|got|attained|pursued|did)\b")
SENT_BREAK = re.compile(r"(?<=[a-z0-9)])[.!?]\s+(?=[A-Z])")
SUBJECT_STOP = {"he", "she", "they", "his", "her", "earlier", "later", "after", "before", "then", "in", "dr", "prof",
                "professor", "mr", "mrs", "ms", "who", "and", "also", "he", "currently", "originally", "initially"}


def _name_words(name: str) -> set[str]:
    return {w.lower() for w in re.split(r"[^\w'’-]+", name or "") if len(w) >= 2}


def _degree_is_someone_elses(line_n: str, deg_start: int, name: str | None) -> bool:
    """The degree sentence has a different named person as its subject (a colleague/student bio inside the
    candidate's directory block). Pronouns and the candidate's own name words are fine."""
    if not name:
        return False
    pre = line_n[:deg_start]
    starts = [m.end() for m in SENT_BREAK.finditer(pre)]
    sent = pre[starts[-1]:] if starts else pre
    subj = None
    for subj in OTHER_SUBJECT.finditer(sent):
        pass
    if subj is None:
        return False
    words = {w.lower().strip(".,") for w in re.split(r"\s+", subj.group(1))} - SUBJECT_STOP
    words = {w for w in words if len(w) >= 2}
    return bool(words) and not (words & _name_words(name))


def _surname(name: str) -> str | None:
    toks = [t for t in re.split(r"[^A-Za-zÀ-ÿ'-]+", name or "") if len(t) >= 3]
    return toks[-1] if toks else None


def _surname_on_page(name: str, text: str) -> bool:
    toks = [t for t in re.split(r"[^A-Za-zÀ-ÿ'-]+", name or "") if len(t) >= 3]
    low = text.lower()
    return bool(toks) and any(t.lower() in low for t in toks[-2:])


def _strong_bd_institutions(line_n: str):
    raw = list(_matcher().raw(line_n))
    for s, e, p, strength in _resolve(line_n, raw) if raw else []:
        if p.kw_group == "institution" and strength == "strong" and p.mode == "strong" \
                and not V.INTL_BODY_RE.search(p.term) and not V.INTL_BODY_RE.search(line_n[s:e]):
            yield s, e, p


WRAPPED_BUET = re.compile(r"(?i)Bangladesh\s+Univ(?:ersity|\.)?[\s,;]*$")
WRAPPED_NEXT = re.compile(r"(?i)^\s*(?:of\s+)?Eng")
PUNCT_GAP = re.compile(r"[\s,;:(\[\-–—]*")
BARE = re.compile(r"[A-Z]{2}")                 # BA, BS, BE, MA, MS, MD: also US state codes
CITY_COMMA = re.compile(r"[A-Z][a-z]+,\s*$")


def _degree_tokens(line_n: str):
    for m in ANY_DEGREE.finditer(line_n):
        tok = m.group(0)
        if BARE.fullmatch(tok) and CITY_COMMA.search(line_n[max(0, m.start() - 30): m.start()]):
            continue                            # "Beverly, MA" is a place, not a degree
        yield m.start(), m.end(), tok


def find_degree(text: str, line_must_contain: str | None = None, name: str | None = None) -> dict | None:
    """A bachelor's- or master's-level degree whose nearest degree token on the same line sits within MAX_GAP
    chars of a strong BD institution match. A bachelor's wins over a master's.
    Returns {quote (verbatim from text), institution (canonical), degree, year, level} or None."""
    if not text:
        return None
    deg_lines = {normalize(l) for l in text.splitlines() if BACHELOR.search(l) or MASTERS.search(l)}
    if len(deg_lines) > MAX_DEGREE_LINES:     # a name header repeated, or "Bachelor of Medicine and Bachelor of
        return None                           # Surgery (MBBS)" on one line, counts once

    found = {}
    prev = ""
    src_lines = text.splitlines()
    skip_next = False
    for k, line in enumerate(src_lines):
        if skip_next:
            skip_next = False
            continue
        wrapped = False
        # a PDF/catalog line break inside the name: "... Bangladesh University" / "of Engineering and Technology"
        if WRAPPED_BUET.search(line) and k + 1 < len(src_lines) and WRAPPED_NEXT.match(src_lines[k + 1]):
            line = line.rstrip() + " " + src_lines[k + 1].lstrip()
            wrapped = skip_next = True
        line_n = normalize(line)
        if OTHERS_HEADING.match(line_n):
            break                               # the rest of the page is about other people
        degs = list(_degree_tokens(line_n))
        if line_must_contain and line_must_contain.lower() not in line_n.lower():
            degs = []                           # directory/catalog: the degree line must name the person
        if not degs:
            prev = line_n
            continue
        entries = [(m.start(), m.end()) for m in ENTRY.finditer(line_n)]
        for s, e, p in _strong_bd_institutions(line_n):
            # nearest degree token in the same list entry (split on ; | • ·), within MAX_GAP
            seg = next(((a0, b0) for a0, b0 in entries if a0 <= s < b0), (0, len(line_n)))
            best = None
            for ds, de, tok in degs:
                if not (seg[0] <= ds < seg[1]):
                    continue
                if ds >= e and not PUNCT_GAP.fullmatch(line_n[e:ds]):
                    continue        # degree AFTER the institution only as "Univ X (B.Sc., 1999)" / "Univ X, B.Sc."
                if de <= s and BETWEEN_BREAK.search(line_n[de:s]):
                    continue        # "M.Sc. at <Univ X> ... Before that, ... at <BD Univ>": not the same entry
                gap = s - de if de <= s else (ds - e if ds >= e else None)
                if gap is None or gap > MAX_GAP:
                    continue
                if best is None or gap < best[0]:
                    best = (gap, ds, de, tok)
            if best is None:
                continue
            _, ds, de, tok = best
            level = "bachelor" if BACHELOR.fullmatch(tok) else "masters" if MASTERS.fullmatch(tok) else None
            if level is None or level in found:
                continue
            a, b = min(ds, s), max(de, e)
            if _degree_is_someone_elses(line_n, a, name):
                continue
            tail = YEAR.search(line_n[b: b + 40])
            if tail:
                b = b + tail.end()
            span = line_n[a:b]
            ctx = prev[-200:] + " " + line_n[max(0, a - 200): b + 80]
            if OTHER_PEOPLE.search(ctx):
                return None                        # degree may belong to someone else: let the AI read it
            quote = V.find_verbatim(span, line) if len(span) >= 15 else None
            if not quote and wrapped and len(span) >= 15:
                quote = V.find_verbatim(span, text)   # the joined line is verbatim only across the line break
            if not quote:
                continue
            years = YEAR.findall(span)
            found[level] = {"quote": quote, "institution": canonical_bd_institution(p.term) or p.term,
                            "degree": tok.strip(), "year": int(years[-1]) if years else None, "level": level}
        prev = line_n
    return found.get("bachelor") or found.get("masters")


find_bachelor = find_degree   # backward-compatible name


def _role(title: str | None) -> tuple[str | None, str | None]:
    return title, V.role_from_title(title) if title else None


def _page_hit(b: V.Bundle, name: str) -> tuple[dict | None, str | None]:
    """The person's own pages (profile/CV/homepage, or their directory block) with their name on them."""
    for p in b.pages:
        own = p["page_type"] in PERSON_PAGE_TYPES or (p["page_type"] == "directory" and "full_text" in p)
        if not own or not _surname_on_page(name, p["text"]):
            continue
        block = p["page_type"] == "directory"
        if (hit := find_degree(p["text"], line_must_contain=_surname(name) if block else None, name=name)):
            return hit, p["url"]
    return None, None


def decide(b: V.Bundle, source: str, name: str) -> dict | None:
    """A complete `verifications` row (minus cand_id/created_at) when the rule is conclusive, else None."""
    hit, url, title = None, None, None
    if source == "keyword":
        hit, url = _page_hit(b, name)
        title = b.person.get("listing_title")
        why = "degree next to a strong BD institution match in the person's own text"
    elif source == "wikidata":
        # "Educated at: University of Dhaka (Bachelor of Science), ?-2005": the record is the person's own
        rec = b.meta.get("record_text") or ""
        if (hit := find_degree(rec)):
            url = next((src for src, text in b.notes if V.find_verbatim(hit["quote"], text)), None)
            if url is None:
                hit = None
        cur = b.meta.get("current")
        title = cur.get("role") if isinstance(cur, dict) else None
        why = f"{source} record names a degree from a strong BD institution"
    elif source in ("orcid", "openalex", "openalex_name", "dblp"):
        edu = [r for r in V.parse_record_text(V.record_texts(b.meta))
               if r["kind"] in ("education", "qualification") and r["country"] == "BD" and V.recognizably_bd(r["org"])]
        rows = [(r, "bachelor") for r in edu if V.is_bachelor_label(r["role"])]
        # SPEC 5: an unlabelled BD education entry is an undergrad degree if it spans 4+ years (5+ medical/dental)
        rows += [(r, "bachelor") for r in edu if not V.is_bachelor_label(r["role"])
                 and not V.DEGREE_LABEL.search(r["role"] or "") and r["start"] and r["end"]
                 and r["end"] - r["start"] >= (5 if V.MEDICAL_SCHOOL.search(r["org"]) else 4)]
        rows += [(r, "masters") for r in edu if not V.is_bachelor_label(r["role"])
                 and V.MASTERS_LABEL.search(r["role"] or "")]
        for r, level in rows:
            for src, text in b.notes:
                if (q := V.find_verbatim(r["line"], text)):
                    hit = {"quote": q, "institution": canonical_bd_institution(r["org"], assume_bd=True) or r["org"],
                           "degree": r["role"], "year": r["end"], "level": level}
                    url = src
                    break
            if hit:
                break
        cur = b.meta.get("current") if source == "orcid" else None
        if source in ("openalex", "openalex_name", "dblp"):
            cur = next(iter(b.meta.get("orcid_current_us_ca") or []), None)
        title = (cur or {}).get("role") if isinstance(cur, dict) else None
        why = "ORCID/OpenAlex record has a BD education line labelled as a bachelor's or master's"
    if source != "keyword" and (not hit or hit["level"] != "bachelor"):
        # Owner audit 2026-12-01: scholarly candidates' own profile/CV/homepage pages (cached urls) were never read
        # by the rule, so ~380 BD bachelor's went to the AI. A bachelor's on the page beats a record master's.
        phit, purl = _page_hit(b, name)
        if phit and (not hit or phit["level"] == "bachelor"):
            hit, url = phit, purl
            why = "degree next to a strong BD institution match on the person's own page"
    if not hit:
        return None
    title, role = _role(title)
    row = {k: None for k in V.COLS}
    bach = hit["level"] == "bachelor"
    row.update(verdict="bd_origin", confidence="High", origin_basis="bd_undergrad" if bach else "bd_masters",
               name=name, title=title, role_type=role, department=b.person.get("department"),
               evidence_url=url, evidence_quote=hit["quote"], quote_verified=1,
               model=MODEL if bach else MODEL_MASTERS)
    if bach:
        row.update(undergrad_institution=hit["institution"], undergrad_country="Bangladesh",
                   undergrad_degree=hit["degree"], undergrad_year=hit["year"])
    else:
        row["ms_institution"] = hit["institution"]
    if not row["title"] and (t := V.orcid_title(b.meta)):
        row["title"] = t
    row["rule_note"] = f"{row['model']}: {why}: {hit['degree']} / {hit['institution']}"
    return row


def raw_json(row: dict, note_sha: str) -> str:
    return json.dumps({"rule_note": row["rule_note"], "note_sha": note_sha}, ensure_ascii=False)
