"""Resolve named leads (diaspora self-registrations, web-search leads) to OpenAlex authors and insert them as
source='openalex_name' candidates (source_note.discovery = the lead's kind, source_url = where the name was seen).

Input CSV: name,institution,inst_id,discovery,source_url. A row resolves only on a CONFIDENT match: exactly one OpenAlex
author whose display name (or an alternative) matches the lead's name (strict same_person_name) and whose last-known or
latest US/CA affiliation maps to the lead's inst_id. Titles and BD origin stay UNVERIFIED: the gate/verifier decide.
Output: <input>_result.csv (every row + status, openalex_id, note)."""
from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from . import oaname
from . import openalex as OA
from .client import ApiClient, BudgetExhausted
from .dbutil import write_batches
from .instmatch import InstitutionMatcher
from .names import _core, any_same


def _inst_ids(a: dict, imap) -> set[str]:
    """Our inst_ids for the author's last-known institutions and US/CA affiliations of the last 3 years on record."""
    ids = [i for i in a.get("last_known_institutions") or []]
    yrs = [max(x.get("years") or [0]) for x in a.get("affiliations") or []]
    latest = max(yrs) if yrs else 0
    ids += [x["institution"] for x in a.get("affiliations") or [] if max(x.get("years") or [0]) >= latest - 2]
    out = set()
    for i in ids:
        if i.get("country_code") in ("US", "CA") and i.get("id"):
            iid = imap.match(OA.short_id(i["id"]))[0]
            if iid:
                out.add(iid)
    return out


def resolve(con: sqlite3.Connection, csv_path: str | Path, c: ApiClient | None = None, *, reserve: int = 100) -> dict:
    c = c or OA.client()
    if c.min_remaining is None:
        c.min_remaining = reserve
    imap = OA.OpenAlexInstMap(c, InstitutionMatcher(con))
    rows = list(csv.DictReader(open(csv_path, newline="", encoding="utf-8")))
    existing = {r[0]: r[1] for r in con.execute("SELECT openalex_id, cand_id FROM candidates WHERE openalex_id IS NOT NULL")}
    out, ins = [], []
    st = {"rows": len(rows), "resolved_inserted": 0, "resolved_already_candidate": 0, "ambiguous": 0, "no_match": 0, "not_run": 0}
    for r in rows:
        res = dict(r, status="", openalex_id="", note="")
        out.append(res)
        toks = _core(r["name"])
        if len(toks) < 2:
            res.update(status="no_match", note="name too short")
            st["no_match"] += 1
            continue
        try:
            d = c.get("authors", {"filter": "last_known_institutions.country_code:US|CA,display_name.search:" + " ".join(t for t in toks if len(t) > 1),
                                  "select": oaname.FIELDS + ",display_name_alternatives", "per-page": 25})
            cands = [a for a in d.get("results", []) if any_same([r["name"]], [a["display_name"]] + (a.get("display_name_alternatives") or [])[:10])]
            imap.prefetch({OA.short_id(i["id"]) for a in cands for i in (a.get("last_known_institutions") or [])
                           if i.get("country_code") in ("US", "CA")} | {OA.short_id(x["institution"]["id"]) for a in cands
                           for x in a.get("affiliations") or [] if x["institution"].get("country_code") in ("US", "CA")})
        except (BudgetExhausted, LookupError):
            res.update(status="not_run", note="API budget")
            st["not_run"] += 1
            continue
        here = [a for a in cands if r["inst_id"] in _inst_ids(a, imap)]
        if not here:
            res.update(status="no_match", note=f"{len(cands)} name matches, none at {r['inst_id']}")
            st["no_match"] += 1
        elif len(here) > 1:
            res.update(status="ambiguous", note="; ".join(OA.short_id(a["id"]) for a in here))
            st["ambiguous"] += 1
        else:
            a = here[0]
            oid = OA.short_id(a["id"])
            res["openalex_id"] = oid
            if oid in existing:
                res.update(status="resolved_already_candidate", note=f"cand {existing[oid]}")
                st["resolved_already_candidate"] += 1
                continue
            cur_inst = next((i for i in a.get("last_known_institutions") or [] if i.get("country_code") in ("US", "CA")), None) or {}
            row, why = oaname.build_row(a, imap, discovery=r["discovery"], extra={"source_url": r["source_url"], "lead_name": r["name"]})
            if row is None:
                res.update(status="no_match", note=why)
                st["no_match"] += 1
                continue
            row = (row[0], r["inst_id"], *row[2:])        # the lead's institution, which we just matched
            ins.append(row)
            existing[oid] = -1
            res.update(status="resolved_inserted")
            st["resolved_inserted"] += 1
    before = con.total_changes
    write_batches(con, f"INSERT OR IGNORE INTO candidates(source,name,inst_id,openalex_id,source_note,urls,created_at) VALUES('{oaname.SOURCE}',?,?,?,?,?,?)", ins)
    st["inserted_rows"] = con.total_changes - before
    out_path = Path(csv_path).with_name(Path(csv_path).stem + "_result.csv")
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys()) if out else ["name"])
        w.writeheader()
        w.writerows(out)
    st["result_csv"] = str(out_path)
    st["live_calls"], st["rate_remaining"] = c.live_calls, c.rate_remaining
    return st


def web_leads(con: sqlite3.Connection, csv_path: str | Path) -> dict:
    """Leads with no OpenAlex author: name + inst_id + the faculty/profile page URL (columns name,inst_id,url[,institution,source_url]).
    Inserted as source='openalex_name' with no openalex_id and discovery='web_lead', urls=[url]. The page is the evidence
    source: the candidate passes the gate once that page is fetched and has a Bangladesh keyword hit (same rule as every
    name-discovery candidate), and the verifier reads it. A lead whose person already is a candidate at that institution
    only gets the URL added. Output: <input>_result.csv with status inserted | url_added | already_candidate | bad_row."""
    from .names import same_person_name
    from ..util import now_iso
    rows = list(csv.DictReader(open(csv_path, newline="", encoding="utf-8")))
    by_inst: dict[str, list] = {}
    for cid, name, iid, urls in con.execute("SELECT cand_id, name, inst_id, urls FROM candidates WHERE inst_id IS NOT NULL"):
        by_inst.setdefault(iid, []).append([cid, name, urls])
    valid = {r[0] for r in con.execute("SELECT inst_id FROM institutions")}
    out, ins, upd = [], [], []
    st = {"rows": len(rows), "inserted": 0, "url_added": 0, "already_candidate": 0, "bad_row": 0}
    for r in rows:
        res = dict(r, status="")
        out.append(res)
        url, iid, name = (r.get("url") or "").strip(), (r.get("inst_id") or "").strip(), (r.get("name") or "").strip()
        if not (url.startswith("http") and iid in valid and len(_core(name)) >= 2):
            res["status"] = "bad_row"
            st["bad_row"] += 1
            continue
        hit = next((x for x in by_inst.get(iid, []) if same_person_name(x[1], name)), None)
        if hit:
            urls = json.loads(hit[2] or "[]")
            if url in urls:
                res["status"] = "already_candidate"
                st["already_candidate"] += 1
            else:
                upd.append((json.dumps(urls + [url]), hit[0]))
                hit[2] = json.dumps(urls + [url])
                res["status"] = "url_added"
                st["url_added"] += 1
            continue
        note = {"source": oaname.SOURCE, "discovery": "web_lead", "source_url": r.get("source_url") or url, "lead_name": name,
                "evidence_url": url}
        ins.append((name, iid, None, json.dumps(note), json.dumps([url]), now_iso()))
        by_inst.setdefault(iid, []).append([-1, name, json.dumps([url])])
        res["status"] = "inserted"
        st["inserted"] += 1
    write_batches(con, f"INSERT INTO candidates(source,name,inst_id,openalex_id,source_note,urls,created_at) VALUES('{oaname.SOURCE}',?,?,?,?,?,?)", ins)
    write_batches(con, "UPDATE candidates SET urls=? WHERE cand_id=?", upd)
    p = Path(csv_path)
    with open(p.with_name(p.stem + "_result.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys()) if out else ["name"])
        w.writeheader()
        w.writerows(out)
    return st
