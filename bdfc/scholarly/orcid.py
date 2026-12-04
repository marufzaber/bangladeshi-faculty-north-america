"""ORCID harvest: public records with a Bangladeshi education entry and current US/CA employment.

ORCID search has no country field, so we (1) search for records with any Bangladeshi affiliation
(org name contains Bangladesh / a BD city, or a BD ROR id), (2) keep hits whose `institution-name`
list contains an in-scope institution name, (3) read each kept record and check the structured
education (country BD) and employment (country US/CA, current) entries.
Anonymous public API: no credentials, `start` <= 10,000, so big queries are split by profile date.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import date, datetime, timezone

from ..db import tx
from ..util import now_iso
from .client import ApiClient
from .instmatch import InstitutionMatcher, norm_name

API = "https://pub.orcid.org/v3.0"
ROWS = 1000
MAX_START = 10_000
NAME_QUERIES = ["Bangladesh", "Dhaka", "Dacca", "Chittagong", "Chattogram", "Rajshahi", "Khulna", "Sylhet",
                "Mymensingh", "Barisal", "Barishal", "Rangpur", "Comilla", "Cumilla", "Jahangirnagar",
                "Shahjalal", "Gazipur", "Savar", "Noakhali", "Jessore", "Jashore", "Bogra", "Dinajpur",
                '"East Pakistan"']
# "Professor", "Prof.", and (scope change 2026-12-01) "Research Faculty" / "Teaching Faculty" incl. Senior/Assistant/Associate
# Scope change 2026-12-01: full-time Lecturer titles count too. Past BD lecturer posts are never judged here:
# faculty_role is applied to the CURRENT US/CA employment entries only.
PROFESSOR = re.compile(r"\bprof(essor|\.)?\b|\b(research|teaching)\s+faculty\b|\blecturer\b", re.I)
EXCLUDED = re.compile(r"\b(emerit\w*|adjunct|visiting|part[- ]?time|sessional|guest|affiliate|instructor|"
                      r"postdoc\w*|post-doc\w*)\b", re.I)


def faculty_role(role: str | None) -> bool | None:
    """True = a counted Professor title, False = anything else, None = no title given (keep for the verifier)."""
    if not role or not role.strip():
        return None
    return bool(PROFESSOR.search(role)) and not EXCLUDED.search(role)


def client(**kw) -> ApiClient:
    return ApiClient("orcid", API, min_interval=kw.pop("min_interval", 0.5),
                     headers={"Accept": "application/json"}, **kw)


def seed_queries(bd_rors: list[str], chunk: int = 40) -> list[str]:
    qs = [f"affiliation-org-name:{n}" for n in NAME_QUERIES]
    rors = sorted({r for r in bd_rors if r})
    for k in range(0, len(rors), chunk):
        qs.append("ror-org-id:(" + " OR ".join(f'"{r}"' for r in rors[k:k + chunk]) + ")")
    return qs


def _iso(d: date) -> str:
    return d.strftime("%Y-%m-%dT00:00:00Z")


def search(c: ApiClient, q: str, lo: date = date(2010, 1, 1), hi: date | None = None):
    """Yield expanded-search hits for q, bisecting profile-submission-date while > 10k hits."""
    hi = hi or date(date.today().year + 1, 1, 1)
    rng = f"profile-submission-date:[{_iso(lo)} TO {_iso(hi)}}}"
    fq = f"({q}) AND {rng}"
    d = c.get("expanded-search/", {"q": fq, "rows": ROWS, "start": 0})
    n = d.get("num-found") or 0
    if n > MAX_START + ROWS and (hi - lo).days > 1:
        mid = lo + (hi - lo) / 2
        yield from search(c, q, lo, mid)
        yield from search(c, q, mid, hi)
        return
    yield from d.get("expanded-result") or []
    for start in range(ROWS, min(n, MAX_START + ROWS), ROWS):
        yield from c.get("expanded-search/", {"q": fq, "rows": ROWS, "start": start}).get("expanded-result") or []


class NamePrefilter:
    """Does any institution name on an ORCID hit look like one of our in-scope institutions?"""

    def __init__(self, matcher: InstitutionMatcher):
        self.m, self.memo = matcher, {}

    def __call__(self, names: list[str]) -> bool:
        for n in names or []:
            k = norm_name(n)
            if k not in self.memo:
                self.memo[k] = self.m.match_name(n) is not None
            if self.memo[k]:
                return True
        return False


def trim_record(rec: dict) -> dict:
    """Keep only what we use (drop works/peer-reviews/fundings, which can be megabytes)."""
    a = rec.get("activities-summary") or {}
    p = rec.get("person") or {}
    return {"orcid-identifier": rec.get("orcid-identifier"),
            "person": {"name": p.get("name"), "researcher-urls": p.get("researcher-urls")},
            "activities-summary": {k: a.get(k) for k in ("educations", "qualifications", "employments",
                                                         "invited-positions")}}


def _year(d) -> int | None:
    try:
        return int(d["year"]["value"])
    except (TypeError, KeyError, ValueError):
        return None


def affiliations(rec: dict, section: str) -> list[dict]:
    kind = section.rstrip("s")
    out = []
    groups = ((rec.get("activities-summary") or {}).get(section) or {}).get("affiliation-group") or []
    for g in groups:
        for s in g.get("summaries") or []:
            e = next(iter(s.values()))
            org = e.get("organization") or {}
            addr = org.get("address") or {}
            dis = org.get("disambiguated-organization") or {}
            out.append({"kind": kind, "org": (org.get("name") or "").strip(), "country": addr.get("country"),
                        "city": addr.get("city"), "region": addr.get("region"),
                        "department": (e.get("department-name") or "").strip() or None,
                        "role": (e.get("role-title") or "").strip() or None,
                        "start": _year(e.get("start-date")), "end": _year(e.get("end-date")),
                        "org_id": dis.get("disambiguated-organization-identifier"),
                        "org_id_source": dis.get("disambiguation-source")})
    return out


def person_name(rec: dict) -> str:
    n = (rec.get("person") or {}).get("name") or {}
    credit = ((n.get("credit-name") or {}).get("value") or "").strip()
    given = ((n.get("given-names") or {}).get("value") or "").strip()
    fam = ((n.get("family-name") or {}).get("value") or "").strip()
    return " ".join(x for x in (given, fam) if x) or credit


def researcher_urls(rec: dict) -> list[str]:
    ru = ((rec.get("person") or {}).get("researcher-urls") or {}).get("researcher-url") or []
    return [u["url"]["value"] for u in ru if (u.get("url") or {}).get("value")]


def fmt_aff(a: dict) -> str:
    """One human-readable line; also used as the verifiable evidence text for an ORCID record."""
    where = ", ".join(x for x in (a["city"], a["region"], a["country"]) if x)
    what = "; ".join(x for x in (a["role"], a["department"]) if x)
    yrs = f"{a['start'] or '?'}-{a['end'] or 'present'}" if (a["start"] or a["end"]) else ""
    return " | ".join(x for x in (a["org"] + (f" ({where})" if where else ""), what, yrs) if x)


def assess(rec: dict, matcher: InstitutionMatcher, this_year: int | None = None, ror_resolver=None):
    """-> (status, details). status: 'ok' | 'no_bd_affiliation' | 'no_current_us_ca' | 'no_inst_match' | 'non_faculty'.

    BD basis: 'education' (a BD education/qualification entry) or 'employment_only' (only BD employment,
    e.g. a BUET/DU lecturer before the PhD who never listed their degrees; the verifier must confirm).
    """
    this_year = this_year or datetime.now(timezone.utc).year
    edu = affiliations(rec, "educations") + affiliations(rec, "qualifications")
    emp = affiliations(rec, "employments")   # invited positions are visiting roles: out of scope
    bd_edu = [a for a in edu if a["country"] == "BD"]
    bd_emp = [a for a in emp if a["country"] == "BD"]
    if not bd_edu and not bd_emp:
        return ("no_bd_affiliation", {})
    bd_basis = "education" if bd_edu else "employment_only"
    cur = [a for a in emp if a["country"] in ("US", "CA") and (a["end"] is None or a["end"] >= this_year - 1)]
    if not cur:
        return ("no_current_us_ca", {})
    matched = []
    for a in cur:
        iid = matcher.match_name(a["org"], a["country"])
        if not iid and ror_resolver and a["org_id_source"] == "ROR" and a["org_id"]:
            iid = ror_resolver(a["org_id"])
        if iid:
            matched.append((a, iid))
    if not matched:
        return ("no_inst_match", {"current": cur})
    faculty = [(a, i) for a, i in matched if faculty_role(a["role"]) is not False]
    if not faculty:
        return ("non_faculty", {"current": [a for a, _ in matched]})
    # prefer a professor title, then the most recent start
    faculty.sort(key=lambda ai: (faculty_role(ai[0]["role"]) is True, ai[0]["start"] or 0), reverse=True)
    return ("ok", {"current": faculty[0][0], "inst_id": faculty[0][1], "education": edu, "employment": emp,
                   "other_current": [{"aff": a, "inst_id": i} for a, i in faculty[1:]],
                   "bd_education": bd_edu, "bd_employment": bd_emp, "bd_basis": bd_basis})


def record_text(orcid_id: str, name: str, d: dict) -> str:
    """Plain-text rendering of the ORCID record: the quotable 'cached copy' (SPEC criterion 4)."""
    lines = [f"ORCID record https://orcid.org/{orcid_id}: {name}"]
    lines += [f"{a['kind'].capitalize()}: {fmt_aff(a)}" for a in d.get("education", [])]
    lines += [f"Employment: {fmt_aff(a)}" for a in d.get("employment", [])]
    return "\n".join(lines)


def source_note(orcid_id: str, d: dict, name: str = "") -> dict:
    cur = d["current"]
    return {"source": "orcid", "orcid": orcid_id, "evidence_url": f"https://orcid.org/{orcid_id}",
            "record_text": record_text(orcid_id, name, d),
            "bd_basis": d.get("bd_basis", "education"),
            "bd_education": d["bd_education"], "bd_employment": d["bd_employment"],
            "current": cur, "other_current": d["other_current"],
            "first_year_at_current": cur["start"],          # 'stated' by the person in ORCID
            "summary": (("ORCID education: " + "; ".join(fmt_aff(a) for a in d["bd_education"]))
                        if d["bd_education"] else
                        ("ORCID (BD employment only, no BD education listed): "
                         + "; ".join(fmt_aff(a) for a in d["bd_employment"])))
                       + f" -> employment: {fmt_aff(cur)}"}


def _progress(msg: str):
    print(f"[{now_iso()}] orcid {msg}", file=sys.stderr, flush=True)


def harvest(con: sqlite3.Connection, c: ApiClient | None = None, *, bd_rors: list[str] | None = None,
            queries: list[str] | None = None, limit: int | None = None, oa_client: ApiClient | None = None,
            ror_resolver=None, refresh: bool = False) -> dict:
    """refresh=True: existing ORCID rows still `pending` get the new inst_id/name/source_note/urls."""
    c = c or client()
    matcher = InstitutionMatcher(con)
    if ror_resolver is None:
        from . import openalex
        imap = openalex.OpenAlexInstMap(oa_client or openalex.client(), matcher)
        ror_resolver = lambda ror: imap.match_ror(ror)[0]  # noqa: E731
    pre = NamePrefilter(matcher)
    qs = queries or seed_queries(bd_rors or [])
    stats = {"hits": 0, "unique": 0, "prefilter_kept": 0, "inserted": 0, "already": 0}
    seen: set[str] = set()
    keep: list[str] = []
    for qi, q in enumerate(qs):
        _progress(f"search {qi + 1}/{len(qs)}: {q[:60]} | unique so far {len(seen)}, kept {len(keep)}")
        for h in search(c, q):
            stats["hits"] += 1
            oid = h.get("orcid-id")
            if not oid or oid in seen:
                continue
            seen.add(oid)
            if pre(h.get("institution-name")):
                keep.append(oid)
    stats["unique"], stats["prefilter_kept"] = len(seen), len(keep)
    for k, oid in enumerate(keep[:limit] if limit else keep):
        if k % 500 == 0:
            _progress(f"records {k}/{len(keep)} | {stats}")
        rec = c.get(f"{oid}/record", trim=trim_record)
        status, d = assess(rec, matcher, ror_resolver=ror_resolver)
        stats[status] = stats.get(status, 0) + 1
        if status != "ok":
            continue
        urls = [f"https://orcid.org/{oid}"] + researcher_urls(rec)
        name, note, urls_j = person_name(rec), json.dumps(source_note(oid, d, person_name(rec))), json.dumps(urls)
        stats["bd_" + d["bd_basis"]] = stats.get("bd_" + d["bd_basis"], 0) + 1
        cur = con.execute(
            "INSERT OR IGNORE INTO candidates(source,name,inst_id,orcid,source_note,urls,created_at)"
            " VALUES('orcid',?,?,?,?,?,?)", (name, d["inst_id"], oid, note, urls_j, now_iso()))
        if refresh and not cur.rowcount:
            u = con.execute("UPDATE candidates SET name=?, inst_id=?, source_note=?, urls=? WHERE orcid=?"
                            " AND status='pending' AND (name IS NOT ? OR inst_id IS NOT ? OR source_note IS NOT ?"
                            " OR urls IS NOT ?)", (name, d["inst_id"], note, urls_j, oid,
                                                   name, d["inst_id"], note, urls_j))
            stats["updated"] = stats.get("updated", 0) + u.rowcount
        stats["inserted" if cur.rowcount else "already"] += 1
    from .rehome import rehome
    stats["rehome"] = rehome(con)
    stats["live_calls"], stats["cache_hits"] = c.live_calls, c.cache_hits
    return stats


def enrich_openalex(con: sqlite3.Connection, c: ApiClient | None = None, *, limit: int | None = None,
                    this_year: int | None = None, sources: tuple[str, ...] = ("openalex", "wikidata", "dblp", "openalex_name")) -> dict:
    """For OpenAlex / Wikidata / DBLP candidates with an ORCID: read the ORCID record (cached) and add its
    researcher URLs (personal homepage, lab site, ...) to candidates.urls, plus source_note.orcid_urls,
    orcid_current_us_ca (employment entries with role titles) and orcid_record_text (quotable).
    OpenAlex has no homepage field; this lets the crawler fetch homepages for people at walled
    institutions and lets the verifier read a title. Idempotent; writes only rows that change."""
    from .client import ApiError
    c = c or client()
    this_year = this_year or datetime.now(timezone.utc).year
    rows = con.execute(f"SELECT cand_id, name, urls, source_note FROM candidates WHERE source IN"
                       f" ({','.join('?' * len(sources))}) AND json_extract(source_note, '$.orcid') IS NOT NULL"
                       " ORDER BY cand_id", sources).fetchall()
    stats = {"with_orcid": len(rows), "updated": 0, "with_urls": 0, "errors": 0}
    for k, r in enumerate(rows[:limit] if limit else rows):
        if k % 500 == 0:
            _progress(f"enrich {k}/{len(rows)} | {stats}")
        note = json.loads(r["source_note"])
        oid = note["orcid"].rstrip("/").rsplit("/", 1)[-1]
        try:
            rec = c.get(f"{oid}/record", trim=trim_record)
        except (ApiError, LookupError):
            stats["errors"] += 1
            continue
        rurls = researcher_urls(rec)
        edu, emp = (affiliations(rec, "educations") + affiliations(rec, "qualifications"),
                    affiliations(rec, "employments"))
        cur = [a for a in emp if a["country"] in ("US", "CA") and (a["end"] is None or a["end"] >= this_year - 1)]
        new_note = dict(note, orcid_urls=rurls, orcid_current_us_ca=cur,
                        orcid_record_text=record_text(oid, person_name(rec) or r["name"],
                                                      {"education": edu, "employment": emp}))
        urls = list(dict.fromkeys(json.loads(r["urls"] or "[]") + [f"https://orcid.org/{oid}"] + rurls))
        stats["with_urls"] += bool(rurls)
        if new_note != note or urls != json.loads(r["urls"] or "[]"):
            con.execute("UPDATE candidates SET urls=?, source_note=? WHERE cand_id=?",
                        (json.dumps(urls), json.dumps(new_note), r["cand_id"]))
            stats["updated"] += 1
    from .rehome import rehome
    stats["rehome"] = rehome(con)
    stats["live_calls"], stats["cache_hits"] = c.live_calls, c.cache_hits
    return stats
