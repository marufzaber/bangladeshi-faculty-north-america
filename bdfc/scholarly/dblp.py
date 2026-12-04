"""DBLP (computer science): people whose current DBLP affiliation is an in-scope US/CA institution and whose
ORCID record or OpenAlex profile shows a Bangladeshi affiliation. Catches CS faculty whose OpenAlex
'current institution' is wrong (OpenAlex mis-attribution), and the few DBLP profiles that list a
Bangladeshi affiliation themselves.

DBLP SPARQL (sparql.dblp.org, robots.txt allows /sparql with Crawl-delay 10): two cached queries.
The BD side is checked offline against our cached OpenAlex authors and ORCID search hits, then the ORCID
record (cached; fetched if needed) for structured BD education/employment.
"""
from __future__ import annotations

import json
import re
import sqlite3

from ..util import now_iso
from .client import ApiClient
from .instmatch import InstitutionMatcher
from . import openalex as OA, orcid as O

API = "https://sparql.dblp.org"
PREFIX = "PREFIX dblp: <https://dblp.org/rdf/schema#>\n"
US_CA = r"usa|united states|canada"
BD = r"bangladesh|dhaka|buet|chittagong|chattogram|rajshahi|khulna|sylhet"
Q_US_CA_ORCID = PREFIX + f"""SELECT ?p ?label ?orcid ?pa ?wd WHERE {{
  ?p dblp:orcid ?orcid . ?p dblp:primaryAffiliation ?pa . FILTER(REGEX(?pa, "{US_CA}", "i"))
  OPTIONAL {{ ?p dblp:primaryCreatorName ?label }} OPTIONAL {{ ?p dblp:wikidata ?wd }} }}"""
Q_BD_AFF = PREFIX + f"""SELECT ?p ?label ?orcid ?pa ?a ?wd WHERE {{
  ?p dblp:affiliation ?a . FILTER(REGEX(?a, "{BD}", "i"))
  ?p dblp:primaryAffiliation ?pa . FILTER(REGEX(?pa, "{US_CA}", "i"))
  OPTIONAL {{ ?p dblp:primaryCreatorName ?label }} OPTIONAL {{ ?p dblp:orcid ?orcid }} OPTIONAL {{ ?p dblp:wikidata ?wd }} }}"""


def client(**kw) -> ApiClient:
    return ApiClient("dblp", API, min_interval=kw.pop("min_interval", 10),
                     headers={"Accept": "application/sparql-results+json"}, **kw)


def rows(c: ApiClient, q: str) -> list[dict]:
    d = c.get("sparql", {"query": q})
    return [{k: v.get("value") for k, v in b.items()} for b in d.get("results", {}).get("bindings", [])]


def _orcid_id(v: str | None) -> str | None:
    return v.rstrip("/").rsplit("/", 1)[-1] if v else None


def affiliation_country(text: str) -> str | None:
    t = text.lower()
    if "canada" in t:
        return "CA"
    if re.search(r"\busa\b|united states", t):
        return "US"
    return None


def match_affiliation(text: str, matcher: InstitutionMatcher) -> str | None:
    """'Department of CS, University of Texas at Arlington, TX, USA' -> inst_id. Tries each comma part and
    adjacent pairs, longest first, restricted to the affiliation's country."""
    country = affiliation_country(text)
    parts = [p.strip() for p in text.split(",") if p.strip()]
    cands = [", ".join(parts[i:i + 2]) for i in range(len(parts) - 1)] + parts
    for c in sorted(cands, key=len, reverse=True):
        if len(c) < 6:
            continue
        iid = matcher.match_name(c, country)
        if iid:
            return iid
    return None



def bd_orcid_set(orc: ApiClient, oa: ApiClient) -> set[str]:
    """ORCID ids seen in our cached ORCID searches for Bangladeshi affiliations."""
    rors = [v["ror"] for v in OA.bd_institutions(oa).values()]
    out = set()
    for q in O.seed_queries(rors):
        out |= {h["orcid-id"] for h in O.search(orc, q) if h.get("orcid-id")}
    return out


def harvest(con: sqlite3.Connection, dc: ApiClient | None = None, orc: ApiClient | None = None,
            oa: ApiClient | None = None, *, this_year: int | None = None) -> dict:
    """Insert candidates(source='dblp') for DBLP persons with an in-scope current (primary) affiliation and
    Bangladeshi evidence (ORCID record entry with country BD, OpenAlex BD affiliation, or a BD affiliation on
    DBLP itself), unless an openalex/orcid/wikidata candidate with the same ORCID already sits at that
    institution. Idempotent by DBLP pid."""
    from datetime import datetime, timezone
    from .client import ApiError
    dc, orc, oa = dc or client(), orc or O.client(), oa or OA.client()
    this_year = this_year or datetime.now(timezone.utc).year
    matcher = InstitutionMatcher(con)
    people: dict[str, dict] = {}
    for q, bd_on_dblp in ((Q_BD_AFF, True), (Q_US_CA_ORCID, False)):
        for r in rows(dc, q):
            p = people.setdefault(r["p"], {"pid": r["p"], "name": r.get("label"), "orcid": _orcid_id(r.get("orcid")),
                                           "primary": r["pa"], "dblp_bd": [], "wikidata": r.get("wd")})
            if bd_on_dblp and r.get("a") and r["a"] not in p["dblp_bd"]:
                p["dblp_bd"].append(r["a"])
    bd_orcids = bd_orcid_set(orc, oa)
    oa_by_orcid = {a["orcid"].rsplit("/", 1)[-1]: a for a in OA.iter_authors(oa) if a.get("orcid")}
    existing: dict[str, set] = {}
    for iid, o in con.execute("SELECT inst_id, coalesce(orcid, replace(json_extract(source_note,'$.orcid'),"
                              "'https://orcid.org/','')) FROM candidates WHERE source IN ('openalex','orcid','wikidata')"):
        if o:
            existing.setdefault(o, set()).add(iid)
    stats = {"dblp_people": len(people), "bd_signal": 0, "no_inst_match": 0, "already_covered": 0,
             "no_bd_evidence": 0, "inserted": 0, "already": 0}
    for p in people.values():
        o = p["orcid"]
        if not (p["dblp_bd"] or o in bd_orcids or o in oa_by_orcid):
            continue
        stats["bd_signal"] += 1
        iid = match_affiliation(p["primary"], matcher)
        if not iid:
            stats["no_inst_match"] += 1
            continue
        if o and iid in existing.get(o, ()):
            stats["already_covered"] += 1
            continue
        oa_bd = OA.bd_affiliations(oa_by_orcid[o]) if o in oa_by_orcid else []
        o_edu = o_emp = cur = []
        orcid_text = None
        if o:
            try:
                rec = orc.get(f"{o}/record", trim=O.trim_record)
                edu = O.affiliations(rec, "educations") + O.affiliations(rec, "qualifications")
                emp = O.affiliations(rec, "employments")
                o_edu = [a for a in edu if a["country"] == "BD"]
                o_emp = [a for a in emp if a["country"] == "BD"]
                cur = [a for a in emp if a["country"] in ("US", "CA") and (a["end"] is None or a["end"] >= this_year - 1)]
                orcid_text = O.record_text(o, O.person_name(rec) or p["name"], {"education": edu, "employment": emp})
            except (ApiError, LookupError):
                pass
        if not (p["dblp_bd"] or oa_bd or o_edu or o_emp):
            stats["no_bd_evidence"] += 1
            continue
        url = p["pid"] + ".html"
        lines = [f"DBLP person {url}: {p['name']}", f"Primary affiliation: {p['primary']}"]
        lines += [f"Affiliation: {a}" for a in p["dblp_bd"]]
        note = {"source": "dblp", "dblp": p["pid"], "evidence_url": url, "record_text": "\n".join(lines),
                "primary_affiliation": p["primary"], "dblp_bd_affiliations": p["dblp_bd"],
                "orcid": o and f"https://orcid.org/{o}", "bd_education": o_edu, "bd_employment": o_emp,
                "bd_affiliations": oa_bd, "orcid_current_us_ca": cur, "orcid_record_text": orcid_text,
                "openalex": (oa_by_orcid.get(o) or {}).get("id"),
                "openalex_record_text": OA.record_text(oa_by_orcid[o]) if o in oa_by_orcid else None,
                "bd_basis": ("education" if o_edu else "employment_only" if o_emp else "affiliation"),
                "summary": f"DBLP: {p['primary']}; BD: " + "; ".join(
                    [a["org"] for a in o_edu + o_emp] + [b["name"] for b in oa_bd] + p["dblp_bd"])}
        if con.execute("SELECT 1 FROM candidates WHERE source='dblp' AND json_extract(source_note,'$.dblp')=?",
                       (p["pid"],)).fetchone():
            stats["already"] += 1
            continue
        urls = [url] + ([f"https://orcid.org/{o}"] if o else [])
        con.execute("INSERT INTO candidates(source,name,inst_id,source_note,urls,created_at) VALUES('dblp',?,?,?,?,?)",
                    (p["name"], iid, json.dumps(note), json.dumps(urls), now_iso()))
        stats["inserted"] += 1
    stats["live_calls"] = dc.live_calls + orc.live_calls + oa.live_calls
    return stats
