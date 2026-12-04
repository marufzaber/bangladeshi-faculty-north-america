"""Co-author expansion (Owner-approved): OpenAlex co-authors of verified bd_origin people.

Owner principle: Bangladesh evidence first. A co-author with a real BD affiliation is a candidate whatever the name; one without
needs the lexicon (name_score >= 0.5) as the extra signal that decides whether a record is worth creating (not whether it is looked at);
a co-author must have shared works with >= 2 DISTINCT verified bd_origin people, works >= 5, a paper in 2023+, a last-known
institution in our list, and not already be a candidate. Inserted as source='openalex_name' with
source_note.discovery='coauthor' + the co-author list; the gate and the rule-first check are the same as for name discovery.
Cost: one group_by call (1 credit) per verified person, then single/batch author lookups (<= 100 ids per call).
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from ..keywords.names import name_score
from ..util import now_iso
from . import openalex as OA
from . import oaname
from .client import ApiClient
from .dbutil import write_batches
from .instmatch import InstitutionMatcher

MIN_SCORE = 0.5
SINCE = "2020-01-01"      # shared works since then (co-authors active recently); 2023+ activity is checked on the author


def verified_people(con: sqlite3.Connection) -> dict[str, str]:
    """openalex short id -> name, for candidates verified bd_origin."""
    return {r[0]: r[1] for r in con.execute(
        "SELECT DISTINCT c.openalex_id, c.name FROM candidates c JOIN verifications v USING(cand_id)"
        " WHERE v.verdict='bd_origin' AND c.openalex_id IS NOT NULL")}


def coauthors_of(c: ApiClient, oid: str) -> dict[str, tuple[str, int]]:
    """{coauthor short id: (display name, shared works)} for works since SINCE (group_by authorships.author.id)."""
    out: dict[str, tuple[str, int]] = {}
    d = c.get("works", {"filter": f"author.id:{oid},from_publication_date:{SINCE}", "group_by": "author.id"})
    for g in d.get("group_by") or []:             # OpenAlex group_by returns only the top 200 groups (by shared works)
        k = OA.short_id(g["key"])
        if k != oid:           # no name filter here: names only prioritise, BD evidence decides (checked after lookup)
            out[k] = (g["key_display_name"], g["count"])
    coauthors_of.truncated += (d.get("meta") or {}).get("groups_count", 0) >= 200
    return out


coauthors_of.truncated = 0


def collect(c: ApiClient, people: dict[str, str], limit: int | None = None) -> dict[str, dict[str, int]]:
    """{coauthor id: {verified person id: shared works}} (names in a side dict on the function)."""
    co: dict[str, dict[str, int]] = defaultdict(dict)
    names: dict[str, str] = {}
    for i, p in enumerate(people):
        if limit and i >= limit:
            break
        for k, (nm, n) in coauthors_of(c, p).items():
            co[k][p] = n
            names[k] = nm
    collect.names = names
    return co


def sample_report(con: sqlite3.Connection, c: ApiClient, n: int = 150, seed: int = 7) -> dict:
    import random
    people = verified_people(con)
    existing = {r[0] for r in con.execute("SELECT openalex_id FROM candidates WHERE openalex_id IS NOT NULL")}
    sample = dict(random.Random(seed).sample(sorted(people.items()), min(n, len(people))))
    co = collect(c, sample)
    new = {k: v for k, v in co.items() if k not in existing}
    two = {k: v for k, v in new.items() if len(v) >= 2}
    return {"verified_people": len(people), "sampled": len(sample), "coauthors_name_ok": len(co), "not_candidates": len(new),
            "with_2plus_sampled_verified": len(two), "persons_truncated_at_200": coauthors_of.truncated, "live_calls": c.live_calls, "cache_hits": c.cache_hits}


STATE = "coauthor_checked.json"      # under data/work: author ids already evaluated (accepted or rejected)


def _state_path():
    from .. import paths
    return paths.HOME / "data" / "work" / STATE


def run(con: sqlite3.Connection, c: ApiClient | None = None, *, reserve: int = 100, min_shared_people: int = 2) -> dict:
    """One resumable slice. Cached calls are free; live calls stop when X-RateLimit-Remaining <= reserve. Rerun daily
    (or any time): the cache makes finished work free, and new verified people / newly >=2 co-authors are picked up."""
    c = c or OA.client()
    people = verified_people(con)
    existing = {r[0] for r in con.execute("SELECT openalex_id FROM candidates WHERE openalex_id IS NOT NULL")}
    sp = _state_path()
    checked: set[str] = set(json.loads(sp.read_text())) if sp.exists() else set()
    st = {"verified_people": len(people), "people_done": 0, "people_pending": 0, "ge2": 0, "looked_up": 0, "inserted": 0,
          "rejected": {}, "budget_stopped": False}

    def out_of_budget(path, params, floor: int) -> bool:
        return (not c.cached(path, params)) and c.rate_remaining is not None and c.rate_remaining <= floor

    co: dict[str, dict[str, int]] = defaultdict(dict)
    for p in people:
        params = {"filter": f"author.id:{p},from_publication_date:{SINCE}", "group_by": "author.id"}
        if out_of_budget("works", params, reserve + 20):     # leave room for the author lookups below
            st["people_pending"] += 1
            st["budget_stopped"] = True
            continue
        for k, (nm, n) in coauthors_of(c, p).items():
            co[k][p] = n
        st["people_done"] += 1
    todo = sorted(k for k, v in co.items() if len(v) >= min_shared_people and k not in existing and k not in checked)
    st["ge2"] = len(todo)
    imap = OA.OpenAlexInstMap(c, InstitutionMatcher(con))
    for i in range(0, len(todo), 100):
        ids = todo[i:i + 100]
        params = {"filter": "openalex:" + "|".join(ids), "select": oaname.FIELDS, "per-page": 100}
        if out_of_budget("authors", params, reserve // 2):
            st["budget_stopped"] = True
            break
        got = {OA.short_id(a["id"]): a for a in c.get("authors", params).get("results", [])}
        imap.prefetch({OA.short_id(x["id"]) for a in got.values() for x in a.get("last_known_institutions") or []
                       if x.get("country_code") in ("US", "CA")})
        rows, bd_rows = [], []
        for k in ids:
            checked.add(k)
            a = got.get(k)
            why = None
            if a is None:
                why = "missing"
            elif (a.get("works_count") or 0) < 5:
                why = "works<5"
            elif not oaname.recent(a):
                why = "not_recent"
            elif not OA.bd_affiliations(a) and name_score(a.get("display_name") or "") < MIN_SCORE:
                why = "no_bd_evidence_and_name_not_in_lexicon"      # co-authorship alone is not evidence; BD-affiliated ones skip this
            elif OA.bd_affiliations(a):
                # a real BD affiliation + co-authors who are verified BD people, but the main harvest did not take them
                # (latest paper-year affiliation elsewhere, or newer OpenAlex data): insert as a normal 'openalex'
                # candidate (BD evidence in the record; usual gate), not as a name-discovery one
                asmt = OA.assess(a) or OA.assess_relaxed(a, imap)
                iid, how = imap.match(asmt.current_oa_id) if asmt else (None, None)
                if not iid:
                    why = "has_bd_affiliation:institution_not_in_list"
                else:
                    note = OA.source_note(a, asmt, how) | {"discovery": "coauthor_bd_affiliated", "coauthors": [
                        {"openalex_id": p, "name": people[p], "shared_works": n} for p, n in sorted(co[k].items())]}
                    bd_rows.append((a["display_name"], iid, k, json.dumps(note), json.dumps([a["orcid"]] if a.get("orcid") else []), now_iso()))
            else:
                extra = {"coauthors": [{"openalex_id": p, "name": people[p], "shared_works": n} for p, n in sorted(co[k].items())]}
                row, why = oaname.build_row(a, imap, discovery="coauthor", extra=extra)
                if row:
                    rows.append(row)
            st["looked_up"] += 1
            if why:
                st["rejected"][why] = st["rejected"].get(why, 0) + 1
        before = con.total_changes
        write_batches(con, "INSERT OR IGNORE INTO candidates(source,name,inst_id,openalex_id,source_note,urls,created_at)"
                           f" VALUES('{oaname.SOURCE}',?,?,?,?,?,?)", rows)
        st["inserted"] += con.total_changes - before
        before = con.total_changes
        write_batches(con, "INSERT OR IGNORE INTO candidates(source,name,inst_id,openalex_id,source_note,urls,created_at)"
                           " VALUES('openalex',?,?,?,?,?,?)", bd_rows)
        st["inserted_bd_affiliated"] = st.get("inserted_bd_affiliated", 0) + con.total_changes - before
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(sorted(checked)))          # persist after each batch: resumable
    st["attached_profiles"] = oaname.attach_profiles(con)
    st["rate_remaining"], st["live_calls"], st["cache_hits"] = c.rate_remaining, c.live_calls, c.cache_hits
    return st
