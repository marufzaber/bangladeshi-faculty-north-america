"""Wikidata harvest (free SPARQL, no key): people with a Bangladeshi basis and a US/CA employer.

Basis 'education': educated at (P69) an institution in Bangladesh (country Q902).
Basis 'citizenship' / 'birthplace': citizen of Bangladesh (P27) or born (P19) in a place in Bangladesh.
Employer: employer (P108) or affiliation (P1416) with country US (Q30) / CA (Q16), matched to `institutions`
via ROR (P6782), official website (P856) or label, then the employer's parent organisation (P749/P361).
Two SPARQL queries against QLever's Wikidata endpoint, cached under cache/wikidata/.
"""
from __future__ import annotations

import json
import sqlite3

from ..util import now_iso
from .client import ApiClient
from .instmatch import InstitutionMatcher
from .rehome import preserve, rehome

# QLever's public Wikidata endpoint (qlever.dev): same data, answers these joins in seconds. The official
# WDQS (query.wikidata.org) timed out (504/503) and rate-limited to 1 req/min during its Nov 2026 outage.
API = "https://qlever.dev/api"
COUNTRY = {"Q30": "US", "Q16": "CA"}

_BASIS = {
    "education": "?p p:P69 ?es . ?es ps:P69 ?school . ?school wdt:P17 wd:Q902 .",
    "citizen_or_born": "{ ?p wdt:P27 wd:Q902 . BIND(1 AS ?cit) } UNION { ?p wdt:P19 ?birth . ?birth wdt:P17 wd:Q902 . }",
}
_EXTRA = {
    "education": "OPTIONAL { ?es pq:P512 ?degree } OPTIONAL { ?es pq:P580 ?eduStart } OPTIONAL { ?es pq:P582 ?eduEnd }",
    "citizen_or_born": "OPTIONAL { ?p wdt:P19 ?birth2 . ?birth2 wdt:P17 wd:Q902 . }",
}


PREFIXES = """PREFIX wd: <http://www.wikidata.org/entity/> PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX p: <http://www.wikidata.org/prop/> PREFIX ps: <http://www.wikidata.org/prop/statement/>
PREFIX pq: <http://www.wikidata.org/prop/qualifier/> PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
"""


def _lab(v: str) -> str:
    return f'OPTIONAL {{ ?{v} rdfs:label ?{v}Label . FILTER(LANG(?{v}Label) = "en") }}'


def query(basis: str) -> str:
    return PREFIXES + f"""SELECT ?p ?orcid ?oa ?site ?school ?degree ?eduStart ?eduEnd ?cit
  ?birth ?birth2 ?rel ?emp ?empCountry ?empRor ?empSite ?empStart ?empEnd
  ?parent ?parentRor ?parentSite WHERE {{
  {_BASIS[basis]}
  {{ ?p p:P108 ?st . ?st ps:P108 ?emp . BIND("employer" AS ?rel) }}
  UNION {{ ?p p:P1416 ?st . ?st ps:P1416 ?emp . BIND("affiliation" AS ?rel) }}
  ?emp wdt:P17 ?empCountry . VALUES ?empCountry {{ wd:Q30 wd:Q16 }}
  {_EXTRA[basis]}
  OPTIONAL {{ ?st pq:P580 ?empStart }} OPTIONAL {{ ?st pq:P582 ?empEnd }}
  OPTIONAL {{ ?emp wdt:P6782 ?empRor }} OPTIONAL {{ ?emp wdt:P856 ?empSite }}
  OPTIONAL {{ ?emp wdt:P749|wdt:P361 ?parent . OPTIONAL {{ ?parent wdt:P6782 ?parentRor }}
             OPTIONAL {{ ?parent wdt:P856 ?parentSite }} }}
  OPTIONAL {{ ?p wdt:P496 ?orcid }} OPTIONAL {{ ?p wdt:P10283 ?oa }} OPTIONAL {{ ?p wdt:P856 ?site }}
}}"""


def labels(c: ApiClient, qids: list[str], chunk: int = 300) -> dict[str, str]:
    """English labels for QIDs (separate small queries: label joins inside the main query time out)."""
    out: dict[str, str] = {}
    qids = sorted(set(qids))
    for k in range(0, len(qids), chunk):
        vals = " ".join(f"wd:{q}" for q in qids[k:k + chunk])
        q = PREFIXES + f"""SELECT ?x ?l WHERE {{ VALUES ?x {{ {vals} }} ?x rdfs:label ?l . FILTER(LANG(?l) = "en") }}"""
        for b in c.get("wikidata", {"query": q}).get("results", {}).get("bindings", []):
            out[_qid(b["x"]["value"])] = b["l"]["value"]
    return out


def client(**kw) -> ApiClient:
    return ApiClient("wikidata", API, min_interval=kw.pop("min_interval", 5),
                     headers={"Accept": "application/sparql-results+json"}, **kw)


def _qid(uri: str | None) -> str | None:
    return uri.rsplit("/", 1)[-1] if uri else None


def _year(v: str | None) -> int | None:
    try:
        return int(v.lstrip("+")[:4]) if v else None
    except ValueError:
        return None


_ENT = ("p", "school", "degree", "birth", "birth2", "emp", "parent")


def rows(c: ApiClient, basis: str) -> list[dict]:
    d = c.get("wikidata", {"query": query(basis)})
    return [{k: v.get("value") for k, v in b.items()} for b in d.get("results", {}).get("bindings", [])]


def add_labels(c: ApiClient, rs: list[dict]) -> None:
    """Fill <var>Label for every entity column in place."""
    lab = labels(c, [_qid(r[k]) for r in rs for k in _ENT if r.get(k)])
    for r in rs:
        for k in _ENT:
            if r.get(k) and _qid(r[k]) in lab:
                r[k + "Label"] = lab[_qid(r[k])]


def _label(r, key):   # WDQS returns the QID as label when no English label exists
    v = r.get(key + "Label")
    return None if not v or v == _qid(r.get(key)) else v


def people(all_rows: list[tuple[str, dict]], matcher: InstitutionMatcher) -> dict[str, dict]:
    """Group SPARQL rows per person; match employers; keep people with an in-scope employer."""
    out: dict[str, dict] = {}
    for basis, r in all_rows:
        q = _qid(r["p"])
        p = out.setdefault(q, {"qid": q, "name": r.get("pLabel") if r.get("pLabel") != q else None,
                               "orcid": None, "openalex": None, "sites": [], "bases": set(),
                               "bd_education": {}, "birthplace": None, "employment": {}})
        p["orcid"] = p["orcid"] or r.get("orcid")
        p["openalex"] = p["openalex"] or r.get("oa")
        if r.get("site") and r["site"] not in p["sites"]:
            p["sites"].append(r["site"])
        if basis == "education" and r.get("school"):
            p["bases"].add("education")
            e = p["bd_education"].setdefault(_qid(r["school"]), {"institution": _label(r, "school"), "degree": None,
                                                                  "start": None, "end": None})
            e["degree"] = e["degree"] or _label(r, "degree")
            e["start"] = e["start"] or _year(r.get("eduStart"))
            e["end"] = e["end"] or _year(r.get("eduEnd"))
        if basis == "citizen_or_born":
            if r.get("cit"):
                p["bases"].add("citizenship")
            for k in ("birth", "birth2"):
                if r.get(k):
                    p["bases"].add("birthplace")
                    p["birthplace"] = p["birthplace"] or _label(r, k)
        ek = (_qid(r["emp"]), r.get("rel"), _year(r.get("empStart")))
        e = p["employment"].setdefault(ek, {"org": _label(r, "emp"), "org_qid": _qid(r["emp"]), "relation": r.get("rel"),
                                            "country": COUNTRY.get(_qid(r.get("empCountry"))),
                                            "start": _year(r.get("empStart")), "end": _year(r.get("empEnd")),
                                            "ror": r.get("empRor"), "site": r.get("empSite"), "parents": []})
        if r.get("parent") and (r.get("parentRor") or r.get("parentSite")):
            par = {"org": _label(r, "parent"), "ror": r.get("parentRor"), "site": r.get("parentSite")}
            if par not in e["parents"]:
                e["parents"].append(par)
    for p in out.values():
        for e in p["employment"].values():
            iid, how = matcher.match(ror=e["ror"], homepage=e["site"], name=e["org"], country=e["country"])
            for par in ([] if iid else e["parents"]):
                iid, how = matcher.match(ror=par["ror"], homepage=par["site"], name=par["org"], country=e["country"])
                if iid:
                    how = f"{how}:parent"
                    break
            e["inst_id"], e["matched_by"] = iid, how
    return out


def record_text(p: dict) -> str:
    lines = [f"Wikidata item https://www.wikidata.org/wiki/{p['qid']}: {p['name']}"]
    for e in p["bd_education"].values():
        yrs = f", {e['start'] or '?'}-{e['end'] or '?'}" if (e["start"] or e["end"]) else ""
        lines.append(f"Educated at: {e['institution']}" + (f" ({e['degree']})" if e["degree"] else "") + yrs)
    if "citizenship" in p["bases"]:
        lines.append("Country of citizenship: Bangladesh")
    if p["birthplace"]:
        lines.append(f"Place of birth: {p['birthplace']} (Bangladesh)")
    for e in p["employment"].values():
        yrs = f", {e['start'] or '?'}-{e['end'] or 'present'}" if (e["start"] or e["end"]) else ""
        lines.append(f"{'Employer' if e['relation'] == 'employer' else 'Affiliation'}: {e['org']}{yrs}")
    return "\n".join(lines)


def assess(p: dict) -> tuple[str, dict | None]:
    """-> ('ok', chosen employment) | ('no_name'|'no_inst_match', None). Prefers a current employment."""
    if not p["name"]:
        return "no_name", None
    ins = [e for e in p["employment"].values() if e["inst_id"]]
    if not ins:
        return "no_inst_match", None
    ins.sort(key=lambda e: (e["end"] is None, e["relation"] == "employer", e["start"] or 0), reverse=True)
    return "ok", ins[0]


def source_note(p: dict, cur: dict) -> dict:
    basis = ("education" if "education" in p["bases"] else
             "citizenship" if "citizenship" in p["bases"] else "birthplace")
    url = f"https://www.wikidata.org/wiki/{p['qid']}"
    return {"source": "wikidata", "wikidata": p["qid"], "evidence_url": url, "bd_basis": basis,
            "bd_bases": sorted(p["bases"]), "bd_education": list(p["bd_education"].values()),
            "birthplace": p["birthplace"], "orcid": p["orcid"] and f"https://orcid.org/{p['orcid']}",
            "openalex": p["openalex"], "homepages": p["sites"],
            "current": {k: cur[k] for k in ("org", "org_qid", "relation", "country", "start", "end", "matched_by")},
            "current_is_ongoing": cur["end"] is None,
            "first_year_at_current": cur["start"],
            "record_text": record_text(p),
            "summary": f"Wikidata ({basis}): " + "; ".join(
                f"{e['institution']}" for e in p["bd_education"].values()) + f" -> {cur['org']}"}


def harvest(con: sqlite3.Connection, c: ApiClient | None = None, *, refresh: bool = False) -> dict:
    """Insert/refresh candidates(source='wikidata'). Idempotent by source_note.wikidata (QID)."""
    c = c or client()
    matcher = InstitutionMatcher(con)
    all_rows = [(b, r) for b in ("education", "citizen_or_born") for r in rows(c, b)]
    add_labels(c, [r for _, r in all_rows])
    ppl = people(all_rows, matcher)
    stats = {"rows": len(all_rows), "people": len(ppl), "inserted": 0, "already": 0, "updated": 0}
    for p in ppl.values():
        status, cur = assess(p)
        stats[status] = stats.get(status, 0) + 1
        if status != "ok":
            continue
        note = source_note(p, cur)
        urls = list(dict.fromkeys([note["evidence_url"]] + p["sites"] + ([note["orcid"]] if note["orcid"] else [])))
        old = con.execute("SELECT cand_id, status, source_note FROM candidates WHERE source='wikidata'"
                          " AND json_extract(source_note, '$.wikidata')=?", (p["qid"],)).fetchone()
        if old is None:
            con.execute("INSERT INTO candidates(source,name,inst_id,source_note,urls,created_at)"
                        " VALUES('wikidata',?,?,?,?,?)",
                        (p["name"], cur["inst_id"], json.dumps(note), json.dumps(urls), now_iso()))
            stats["inserted"] += 1
        else:
            stats["already"] += 1
            note = preserve(old["source_note"], note)
            if refresh and old["status"] == "pending" and old["source_note"] != json.dumps(note):
                con.execute("UPDATE candidates SET name=?, inst_id=?, source_note=?, urls=? WHERE cand_id=?",
                            (p["name"], cur["inst_id"], json.dumps(note), json.dumps(urls), old["cand_id"]))
                stats["updated"] += 1
    if refresh:
        stats["rehome"] = rehome(con)
    stats["live_calls"], stats["cache_hits"] = c.live_calls, c.cache_hits
    return stats


Q_ORCID_ENWIKI = PREFIXES + """PREFIX schema: <http://schema.org/>
SELECT ?orcid ?article WHERE { ?p wdt:P496 ?orcid . ?article schema:about ?p ; schema:isPartOf <https://en.wikipedia.org/> . }"""


def link_wikipedia(con: sqlite3.Connection, c: ApiClient | None = None) -> dict:
    """Add the English Wikipedia article (via the ORCID -> Wikidata item -> enwiki sitelink) to candidates.urls and
    source_note.wikipedia for every scholarly candidate with an ORCID. Wikipedia biographies often state the
    birthplace ("born in Chittagong") that structured sources lack. One cached query (~40k ORCID holders)."""
    from .dbutil import write_batches
    c = c or client()
    d = c.get("wikidata", {"query": Q_ORCID_ENWIKI})
    wp = {b["orcid"]["value"]: b["article"]["value"] for b in d.get("results", {}).get("bindings", [])}
    rows = con.execute("SELECT cand_id, orcid, urls, source_note FROM candidates WHERE source IN"
                       " ('openalex','orcid','wikidata','dblp')").fetchall()
    updates = []
    for r in rows:
        note = json.loads(r["source_note"] or "{}")
        o = r["orcid"] or (note.get("orcid") or "").rsplit("/", 1)[-1]
        art = wp.get(o)
        if not art or note.get("wikipedia") == art:
            continue
        urls = list(dict.fromkeys(json.loads(r["urls"] or "[]") + [art]))
        updates.append((json.dumps(urls), json.dumps(note | {"wikipedia": art}), r["cand_id"]))
    write_batches(con, "UPDATE candidates SET urls=?, source_note=? WHERE cand_id=?", updates)
    return {"orcid_with_enwiki": len(wp), "candidates_linked": len(updates), "live_calls": c.live_calls}
