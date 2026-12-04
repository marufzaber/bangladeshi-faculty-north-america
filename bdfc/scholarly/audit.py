"""Identity-consistency audit for scholarly candidates (SQL + cached notes only, no network).

(a) persons whose member candidates carry different ORCID ids;
(b) openalex/wikidata/dblp candidates whose ORCID's current US/CA employer is another in-scope institution;
(c) common names (same normalized name at 3+ institutions);
(d) bd_origin verifications whose evidence_url is an ORCID / Wikidata / OpenAlex record that is not the
    candidate's own (nor a member of the same person).
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict

from .instmatch import InstitutionMatcher
from .names import name_tokens


def _oid(v):
    m = re.search(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dX])", v or "")
    return m.group(1) if m else None


def cand_ids(r) -> dict:
    n = json.loads(r["source_note"] or "{}")
    return {"orcid": _oid(r["orcid"]) or _oid(n.get("orcid")),
            "qid": n.get("wikidata"),
            "openalex": (r["openalex_id"] or (n.get("openalex") or "").rsplit("/", 1)[-1] or None),
            "dup_oa": [d.get("openalex_id", "").rsplit("/", 1)[-1] for d in n.get("duplicates") or []],
            "note": n}


def audit(con: sqlite3.Connection) -> dict:
    rows = {r["cand_id"]: r for r in con.execute(
        "SELECT cand_id, source, name, inst_id, orcid, openalex_id, source_note FROM candidates")}
    ids = {c: cand_ids(r) for c, r in rows.items()}
    m = InstitutionMatcher(con)
    inst_name = {r[0]: r[1] for r in con.execute("SELECT inst_id, name FROM institutions")}
    out = {"a": [], "b": [], "c": [], "d": []}
    person_of = {}
    for p in con.execute("SELECT person_id, member_cand_ids FROM persons"):
        mem = json.loads(p[1])
        for c in mem:
            person_of[c] = (p[0], mem)
        orcids = {ids[c]["orcid"] for c in mem if c in ids and ids[c]["orcid"]}
        if len(orcids) > 1:
            out["a"].append({"person": p[0], "members": [(c, rows[c]["source"], rows[c]["name"], rows[c]["inst_id"],
                                                          ids[c]["orcid"]) for c in mem if c in rows]})
    for c, r in rows.items():
        if r["source"] not in ("openalex", "wikidata", "dblp"):
            continue
        cur = ids[c]["note"].get("orcid_current_us_ca") or []
        if not cur or not r["inst_id"]:
            continue
        here = [a for a in cur if m.same_inst(r["inst_id"], ror=a.get("org_id") if a.get("org_id_source") == "ROR"
                                              else None, name=a.get("org"), country=a.get("country"))]
        if here:
            continue
        other = {m.match(ror=a.get("org_id") if a.get("org_id_source") == "ROR" else None, name=a.get("org"),
                         country=a.get("country"))[0] for a in cur} - {None}
        if other:
            out["b"].append((c, r["source"], r["name"], inst_name.get(r["inst_id"]),
                             "; ".join(f"{a.get('org')} | {a.get('role') or '-'}" for a in cur)))
    by_name = defaultdict(set)
    for c, r in rows.items():
        t = name_tokens(r["name"] or "")
        if t:
            by_name[" ".join(t)].add(r["inst_id"])
    common = {n: s for n, s in by_name.items() if len(s - {None}) >= 3}
    for c, r in rows.items():
        if " ".join(name_tokens(r["name"] or "")) in common:
            out["c"].append(c)
    for v in con.execute("SELECT cand_id, evidence_url FROM verifications WHERE verdict='bd_origin'"):
        c, url = v[0], v[1] or ""
        if c not in rows:
            continue
        group = person_of.get(c, (None, [c]))[1]
        own = {"orcid": set(), "qid": set(), "openalex": set()}
        for g in group:
            if g in ids:
                own["orcid"].add(ids[g]["orcid"]); own["qid"].add(ids[g]["qid"])
                own["openalex"] |= {ids[g]["openalex"], *ids[g]["dup_oa"]}
        kind = val = None
        if "orcid.org/" in url:
            kind, val = "orcid", _oid(url)
        elif "wikidata.org/wiki/" in url:
            kind, val = "qid", url.rsplit("/", 1)[-1]
        elif "openalex.org/" in url:
            kind, val = "openalex", url.rsplit("/", 1)[-1]
        if kind and val not in own[kind]:
            out["d"].append((c, rows[c]["source"], rows[c]["name"], inst_name.get(rows[c]["inst_id"]), url,
                             sorted(x for x in own[kind] if x)))
    out["common_names"] = {n: sorted(s - {None}) for n, s in common.items()}
    return out
