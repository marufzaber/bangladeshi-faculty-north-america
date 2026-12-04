"""Data quality for faculty.csv: deterministic clean-ups applied in the export, plus a report of what is
left (dq.md) for the owning agents, and the interim export used while the full crawl runs."""
from __future__ import annotations

import csv
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .. import paths

# ------------------------------------------------------------------ deterministic clean-ups (used by export)
PLACEHOLDER_DEPT = re.compile(r"(?i)^\s*(all profiles|course catalog faculty|faculty|faculty directory|directory|"
                              r"people|staff|our people|faculty (and|&) staff|profiles?|home|n/?a|none|-)\s*$")
_PROF = re.compile(r"(?i)\b((?:(?:distinguished|university|regents'?|endowed|full|assistant|associate|research|"
                   r"clinical|teaching|visiting|adjunct|emerit\w*)\s+)*professor(?:\s+emerit\w*)?"
                   r"(?:\s+of\s+(?:the\s+)?(?:practice|instruction|[A-Z][\w&,\- ]{2,60}?))?)(?=\s*(?:[;,.(]|$|\s-\s|\s[A-Z]\.))")
JUNK_TITLE = re.compile(r";|\(\d{4}\)|\b(?:B\.S\.|B\.Sc|M\.S\.|Ph\.D\.)|^[A-Z'\-]{2,}, ")


# page furniture glued to a title by a scraper: an e-mail, a phone number, "Login ...", "Contact ...", "'s Website"
_TITLE_TAIL = re.compile(r"(?:(?<=rofessor)\s+Department\b|\s+(?:\S+@\S+|\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}|Login\b|Contact\b|[\'’]s\s+(?:Website|Research|Profile|Home)|"
                         r"Website\b|This email address is being protected|\[?email[\s_]*protected\]?|\[at\]|JavaScript\b))")
# a student/assistant position, not a professorship ("Research Assistant Professor" is fine)
NONFACULTY_TITLE = re.compile(r"(?i)\b(?:graduate|research|teaching)\s+assistant\b(?!\s+professor)|\b(?:ph\.?d\.?|doctoral)\s+"
                              r"(?:student|candidate)\b|\bgraduate\s+student\b")
_SENTENCE = re.compile(r"(?i)^(?:a|an|the|how|why|when|what|from)\s+\w+.*\s(?:\w+ed|opened|made|helped|led|is|was|are|were)\s")


def is_sentence_title(title: str | None) -> bool:
    """A news headline or sentence scraped as a title ('A Professor's Guidance Opened the Door to ...')."""
    t = (title or "").strip()
    return bool(t) and len(t.split()) >= 6 and bool(_SENTENCE.match(t)) and not re.match(r"(?i)^(the\s+)?[\w .,'-]*professor\s+of\b", t)


def clean_title(title: str | None) -> str | None:
    """A catalog line pasted as the title ("KUDDUS, Ruhul H. (2003); Professor, B.S., Rajendra College ...")
    -> the professor title in it ("Professor"). Other titles are returned unchanged."""
    if not title:
        return title
    t = re.sub(r"\s+", " ", title).strip()
    cut = _TITLE_TAIL.split(t, maxsplit=1)[0].strip(" ,;-")
    if cut and not (re.search(r"(?i)professor", t) and not re.search(r"(?i)professor", cut)):
        t = cut   # never cut a title down to a fragment without its professor word ("Acting Department Head, Professor")
    # "Dr. Md. Ali Haider, Assistant Professor" -> "Assistant Professor"
    if m := re.match(r"(?i)^(?:dr|prof)\.?\s+[^,;]+,\s*(.*\bprofess.*)$", t):
        t = m.group(1).strip()
    if len(t) <= 80 and not JUNK_TITLE.search(t):
        return t
    m = _PROF.search(t)
    return m.group(1).strip() if m else t


# A navigation / directory label, not a department ("Department Website", "Faculty and Staff Directory",
# "UTEP Faculty Profiles", "About", "Visit X's website"): the link text that led the crawler to a directory page.
JUNK_DEPT = re.compile(r"(?i)\b(website|directory|directories|profiles?|faculty\s*(?:and|&|/)\s*staff|staff|people of|"
                       r"our people|our team|members|employee|login|contact|news|events|search|menu|listing|learn about|"
                       r"explore|visit|click|home ?page)\b|^\s*(about|home|people|faculty|certificate|index|overview)\s*$")


def clean_department(dept: str | None) -> str | None:
    if not dept:
        return dept
    d = re.sub(r"\s+", " ", dept).strip()
    if PLACEHOLDER_DEPT.match(d):   # before the suffix strip: "Course catalog faculty" is no "Course catalog"
        return None
    # "Mathematics and Statistics Faculty and Staff" -> "Mathematics and Statistics"
    stripped = re.sub(r"(?i)\s+(?:faculty\s*(?:and|&|/)\s*staff|faculty members|faculty|staff)$", "", d).strip()
    if stripped != d and len(stripped) >= 3:
        d = stripped
    return None if PLACEHOLDER_DEPT.match(d) or JUNK_DEPT.search(d) else d


_TITLE_DEPT = re.compile(r"(?i)\b(?:professor|lecturer|instructor)\s+of\s+(?!(?:the\s+)?(?:practice|instruction|teaching|"
                         r"clinical practice|professional practice)\b)([A-Z][\w&,'/ -]*?)\s*(?:\(|$|;|\||,\s*(?:and\s+)?(?:director|chair|head|dean|associate|assistant))")


_COMMA_DEPT = re.compile(r"^(?:[A-Za-z]+\s+){0,3}(?:professor|lecturer|instructor)\s*,\s*(?:the\s+)?(?:department|dept\.?|school|division)?"
                         r"(?:\s+of)?\s*([A-Z][\w&'/ -]*?)\s*$", re.I)
_ROLE_WORD = re.compile(r"(?i)\b(director|chair|head|dean|coordinator|program|center|centre|institute|faculty|practice|"
                        r"emerit\w*|visiting|adjunct|clinical|research|teaching|affiliate|joint|courtesy|tenure\w*|"
                        r"track|retired|full|part|time|professor|lecturer|instructor|associate|assistant|senior|"
                        r"distinguished|endowed|chaired|fellow|vice|provost|president|and\s+(?:director|chair|head))\b")


def dept_from_title(title: str | None) -> str | None:
    """'Professor of Surgery (Research)' -> 'Surgery'; 'Assistant Professor, Engineering Technology' -> 'Engineering
    Technology'; None for 'Professor of Practice', 'Professor, Emeritus' and titles without a department."""
    t = re.sub(r"\s+", " ", title or "")
    m = _TITLE_DEPT.search(t)
    d = m.group(1).strip(" ,;-") if m else ""
    if not d and (m2 := _COMMA_DEPT.match(t)) and not _ROLE_WORD.search(m2.group(1)):
        d = m2.group(1).strip(" ,;-")
    return d if len(d) >= 3 and not JUNK_DEPT.search(d) else None


# ------------------------------------------------------------------ report
SUSPICIOUS_TITLE = re.compile(r"(?i)^(?!.*\bprofess(or|eur)).*$")


def dq_report(faculty: list[dict]) -> tuple[str, dict]:
    """Markdown report + counts of issues still in faculty.csv after the clean-ups."""
    from ..scholarly.gate import name_tokens, same_person_name
    issues: dict[str, list[str]] = {"title": [], "department": [], "missing_undergrad_high": [], "cross_inst_names": []}
    for r in faculty:
        who = f"{r['name']} ({r['institution']})"
        if SUSPICIOUS_TITLE.match(r["title"] or ""):
            issues["title"].append(f"{who}: title {r['title']!r}")
        d = r["department"] or ""
        if re.search(r"(?i)professor|\b(19|20)\d\d\b|;", d) or PLACEHOLDER_DEPT.match(d or "x"):
            issues["department"].append(f"{who}: department {d!r}")
        if r["confidence"] == "High" and r["origin_basis"] in ("bd_undergrad", "both") and not r["undergrad_institution"]:
            issues["missing_undergrad_high"].append(f"{who}: basis {r['origin_basis']}, quote {r['evidence_quote'][:90]!r}")
    by_sur: dict[str, list[dict]] = {}
    for r in faculty:
        toks = name_tokens(r["name"])
        if toks:
            by_sur.setdefault(toks[-1], []).append(r)
    for rows in by_sur.values():
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                a, b = rows[i], rows[j]
                if (a["institution"] != b["institution"] and a.get("field") == b.get("field")
                        and same_person_name(a["name"], b["name"])):
                    issues["cross_inst_names"].append(
                        f"{a['name']} ({a['institution']}, {a['department']}) ~ {b['name']} ({b['institution']}, "
                        f"{b['department']})")
    owners = {"title": "Agent 6 (listing titles) / Agent 7 (verifier title)",
              "department": "Agent 6 (listing departments)",
              "missing_undergrad_high": "Agent 7 (undergrad_institution not extracted)",
              "cross_inst_names": "check by hand (same name + same field, 2 institutions): one person or two?"}
    L = ["# faculty.csv data-quality report", ""]
    for k, v in issues.items():
        L += [f"## {k}: {len(v)}  (owner: {owners[k]})", ""] + [f"- {x}" for x in v[:200]] + [""]
    return "\n".join(L), {k: len(v) for k, v in issues.items()}


# ------------------------------------------------------------------ interim export (every ~6 h during the crawl)
def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def interim(con, out_dir: Path | None = None, work_dir: Path | None = None) -> str:
    """Export into data/out/ (the Owner wants the latest result in the repo; commit only data/out), write
    data/work/dq.md, and return a 5-line delta summary vs the previous interim (state in data/work/)."""
    from .export import export
    out = Path(out_dir or paths.OUT_DIR)
    work = Path(work_dir or (paths.REPO / "data" / "work"))
    work.mkdir(parents=True, exist_ok=True)
    state_p = work / "interim_state.json"
    prev = json.loads(state_p.read_text()) if state_p.exists() else {}
    stats = export(con, out)
    fac = _read(out / "faculty.csv")
    report, dq = dq_report(fac)
    (work / "dq.md").write_text(report, encoding="utf-8")
    conf = Counter(r["confidence"] for r in fac)
    ctry = Counter(r["country"] for r in fac)
    top = Counter(r["institution"] for r in fac).most_common(10)
    done = con.execute("SELECT count(*) FROM institutions WHERE crawl_status='done'").fetchone()[0]
    now = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%MZ"), "persons": stats["persons"],
           "faculty": len(fac), "High": conf.get("High", 0), "Medium": conf.get("Medium", 0),
           "US": ctry.get("US", 0), "CA": ctry.get("CA", 0), "done_insts": done}

    def d(k):
        return f"{now[k]} ({now[k] - prev[k]:+d})" if k in prev else str(now[k])
    lines = [
        f"Interim export {now['ts']} (prev {prev.get('ts', 'none')}): persons {d('persons')}, faculty {d('faculty')}, "
        f"institutions done {d('done_insts')}",
        f"faculty by confidence: High {d('High')}, Medium {d('Medium')}",
        f"faculty by country: US {d('US')}, CA {d('CA')}",
        "top 10: " + "; ".join(f"{n} {c}" for n, c in top),
        "dq: " + ", ".join(f"{k} {v}" for k, v in dq.items()) + f" | unconfirmed {stats['unconfirmed']} "
        + json.dumps(stats["unconfirmed_reasons"], sort_keys=True),
    ]
    state_p.write_text(json.dumps(now), encoding="utf-8")
    (work / "interim_delta.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return "\n".join(lines)
