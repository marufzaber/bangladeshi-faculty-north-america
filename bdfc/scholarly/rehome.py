"""Identity rule 3 (Connsier, 2026-12-01): when ORCID (source_note.orcid_current_us_ca, from orcid-enrich) shows a
counted Professor title at another in-scope institution, the person is there.
- pending openalex/wikidata/dblp candidates move: inst_id := that institution, source_note.inst_from='orcid',
  inst_before=<old>, inst_title=<title>;
- candidates past pending are only flagged: source_note.orcid_inst_flag={inst_id, title, org} for the export.
Idempotent; run after orcid-enrich and after every harvest refresh (harvests call it)."""
from __future__ import annotations

import json
import re
import sqlite3

from .dbutil import write_batches
from .instmatch import InstitutionMatcher
from .orcid import faculty_role

# enrichment / identity keys a harvest refresh must not drop when it rewrites source_note
PRESERVE = ("orcid_urls", "orcid_current_us_ca", "orcid_record_text", "inst_from", "inst_before", "inst_title",
            "orcid_inst_flag")


def preserve(old_note: str | None, new_note: dict) -> dict:
    old = json.loads(old_note or "{}")
    return new_note | {k: old[k] for k in PRESERVE if k in old and k not in new_note}


def orcid_professor_inst(note: dict, inst_id: str | None, m: InstitutionMatcher) -> tuple[str, dict] | None:
    """(inst_id, entry) of a counted Professor title at an in-scope institution other than inst_id; None if the
    ORCID titles include one at inst_id itself (then nothing to do) or none matches.
    Superseded entry (Connsier 2026-12-04, Bashima Islam: OpenAlex said WPI, ORCID has WPI 2021-2026 ended and
    UMass Amherst 2026- open): when every ORCID entry at inst_id has ended, an OPEN counted title elsewhere that
    starts no earlier than the last end wins; otherwise a title at inst_id (ended or not) keeps the person there."""
    hits, own_ends = [], []
    for a in note.get("orcid_current_us_ca") or []:
        if not isinstance(a, dict) or faculty_role(a.get("role")) is not True:
            continue
        ror = a.get("org_id") if (a.get("org_id_source") or "").upper() == "ROR" else None
        if inst_id and m.same_inst(inst_id, ror=ror, name=a.get("org"), country=a.get("country")):
            if a.get("end") is None:
                return None
            own_ends.append(a["end"])
            continue
        iid = m.match(ror=ror, name=a.get("org"), country=a.get("country"))[0]
        if iid and iid != inst_id:      # a second spelling of the same institution is not "elsewhere"
            hits.append((iid, a))
    if own_ends:        # titles at inst_id, all ended: only a later-starting open title elsewhere supersedes them
        last_end = max(own_ends)
        hits = [h for h in hits if h[1].get("end") is None and (h[1].get("start") or 0) >= last_end]
    hits.sort(key=lambda h: h[1].get("start") or 0, reverse=True)      # most recent appointment
    return hits[0] if hits else None


def orcid_own(note: dict, inst_id: str | None, m: InstitutionMatcher) -> bool:
    """Does any current US/CA ORCID employment entry (any title) sit at inst_id?"""
    for a in note.get("orcid_current_us_ca") or []:
        if isinstance(a, dict) and inst_id:
            ror = a.get("org_id") if (a.get("org_id_source") or "").upper() == "ROR" else None
            if m.same_inst(inst_id, ror=ror, name=a.get("org"), country=a.get("country")):
                return True
    return False


def orcid_other_any(note: dict, inst_id: str | None, m: InstitutionMatcher) -> tuple[str, dict] | None:
    """Most recent current US/CA ORCID entry (any title) at an in-scope institution other than inst_id."""
    hits = []
    for a in note.get("orcid_current_us_ca") or []:
        if not isinstance(a, dict):
            continue
        ror = a.get("org_id") if (a.get("org_id_source") or "").upper() == "ROR" else None
        iid = m.match(ror=ror, name=a.get("org"), country=a.get("country"))[0]
        if iid and iid != inst_id:
            hits.append((iid, a))
    hits.sort(key=lambda h: (faculty_role(h[1].get("role")) is True, h[1].get("start") or 0), reverse=True)
    return hits[0] if hits else None


def rehome(con: sqlite3.Connection) -> dict:
    m = InstitutionMatcher(con)
    st = {"moved": 0, "flagged": 0, "unchanged": 0}
    from .gate import _listings, _match_in
    rows = con.execute("SELECT cand_id, source, name, status, inst_id, source_note FROM candidates WHERE source IN"
                       " ('openalex','wikidata','dblp') AND json_extract(source_note, '$.orcid_current_us_ca')"
                       " IS NOT NULL").fetchall()
    updates: list[tuple] = []                       # (inst_id, source_note, cand_id)
    listings = _listings(con, [r["inst_id"] for r in rows if r["source"] == "wikidata"])
    for r in rows:
        note = json.loads(r["source_note"])
        base = note.get("inst_before") or r["inst_id"] if note.get("inst_from") == "orcid" else r["inst_id"]
        hit = orcid_professor_inst(note, base, m)
        if hit is None and r["source"] == "wikidata" and base:
            # A Wikidata employer (P108) is the CURRENT institution only if an ORCID employment entry or a
            # directory listing corroborates it; otherwise ORCID's current institution wins.
            alts = [r["name"]] + (note.get("name_alternatives") or [])
            if not orcid_own(note, base, m) and not _match_in(listings.get(base, []), alts):
                hit = orcid_other_any(note, base, m)
        if r["status"] == "pending":
            if hit:
                new = note | {"inst_from": "orcid", "inst_before": base, "inst_title": hit[1].get("role")}
                new.pop("orcid_inst_flag", None)
                if new != note or r["inst_id"] != hit[0]:
                    updates.append((hit[0], json.dumps(new), r["cand_id"]))
                    st["moved"] += 1
                    continue
            elif note.get("inst_from") == "orcid":          # ORCID changed back: undo the move
                new = {k: v for k, v in note.items() if k not in ("inst_from", "inst_before", "inst_title")}
                updates.append((base, json.dumps(new), r["cand_id"]))
                st["moved"] += 1
                continue
        else:
            flag = {"inst_id": hit[0], "title": hit[1].get("role"), "org": hit[1].get("org")} \
                if hit and hit[0] != r["inst_id"] else None     # no flag for the institution the row already sits at
            if flag != note.get("orcid_inst_flag"):
                new = {k: v for k, v in note.items() if k != "orcid_inst_flag"} | ({"orcid_inst_flag": flag} if flag else {})
                updates.append((r["inst_id"], json.dumps(new), r["cand_id"]))
                st["flagged"] += 1
                continue
        st["unchanged"] += 1
    write_batches(con, "UPDATE candidates SET inst_id=?, source_note=? WHERE cand_id=?", updates)
    return st


# --------------------------------------------------------------------------- listing-name re-homing (stale ORCID)
# very common surnames: a 2-name person with one of them (e.g. "Imtiaz Ahmed") cannot be re-homed on name alone
_COMMON_SURNAMES = {"ahmed", "ahmad", "ahamed", "rahman", "rahaman", "islam", "hossain", "hussain", "hosain", "hasan", "hassan",
                    "khan", "ali", "alam", "uddin", "miah", "mia", "mian", "begum", "akter", "akhter", "sultana", "chowdhury",
                    "choudhury", "sarker", "sarkar", "das", "roy", "saha", "kumar", "barua", "paul", "haque", "hoque", "huq",
                    "mondal", "mahmud", "mahmood", "karim", "rashid", "amin", "siddique", "siddiqui", "sheikh", "shaikh",
                    "bhuiyan", "haider", "mia", "ullah", "ghosh", "biswas", "datta", "dutta", "sen", "paul", "nahar", "jahan",
                    "mamun", "mamoon", "sakib", "shakib", "sayeed", "saeed", "siddik", "siddiq", "talukder", "talukdar", "ahsan",
                    "kabir", "rana", "hasnat", "faisal", "sultan", "iqbal", "azad", "babu", "mridha", "molla", "mollah", "munshi"}
_PARTICLES = {"al", "el", "ul", "ur", "uz", "un", "us", "bin", "binte", "ibn", "bint"}   # not distinctive: "Abdullah Al Mamun"
_COMMON_FIRST = {"md", "mohammad", "mohammed", "muhammad", "mohd", "mohamed", "syed", "sayed", "sk", "abdul", "abu"}


def _key(name: str | None) -> tuple[str, ...]:
    from .names import _TITLES, _raw
    return tuple(t.lower() for t in _raw(name or "") if t.lower() not in _TITLES)


_BACHELOR = re.compile(r"\b(?:B\.?\s?Sc|B\.?\s?S|BBA|B\.?\s?A|B\.?\s?Eng|B\.?\s?Tech|BPharm|B\.?\s?Pharm|MBBS|BDS|B\.?\s?Arch|Bachelor|Honou?rs)\b", re.I)
_WEB_JUNK = {"get", "involved", "contact", "home", "about", "news", "menu", "search", "login", "apply", "give", "visit"}


def _bd_bachelor_end(undergrad_year, note: dict) -> int | None:
    """End year of the candidate's Bangladeshi bachelor's, from the verification or the stored ORCID/OpenAlex education lines."""
    if undergrad_year:
        return int(undergrad_year)
    for line in (note.get("orcid_record_text") or "").splitlines():
        if line.startswith(("Education:", "Qualification:")) and ", BD)" in line and _BACHELOR.search(line):
            ys = [int(y) for y in re.findall(r"\b(19[5-9]\d|20[0-3]\d)\b", line)]
            if ys:
                return max(ys)
    return None


def _implausible_move(undergrad_year, note: dict, l, *names) -> str | None:
    """Reasons not to re-home on an exact name alone: a junk candidate/listing (web page text), or a career that does not fit the
    Bangladeshi bachelor's (>= 5 years before an assistant-level post, >= 9 before associate/full/chair)."""
    from datetime import datetime, timezone
    title = l["title"] or ""
    if len(title) > 100 or len(title.split()) > 14 or any(set(_key(n)) & _WEB_JUNK for n in names if n):
        return "junk candidate name or listing title (web page text, not a person/title)"
    end = _bd_bachelor_end(undergrad_year, note)
    if end:
        age = datetime.now(timezone.utc).year - end
        senior = re.search(r"\b(associate|full|chair|head|director|distinguished|endowed)\b|^professor\b|\bprofessor of\b", title, re.I) \
            and not re.search(r"\bassistant\b", title, re.I)
        need = 9 if senior else 5
        if age < need:
            return f"timeline: bachelor's ended {end} ({age} y ago), too recent for {title[:50]!r} (needs >= {need})"
    return None


def rehome_by_listing(con: sqlite3.Connection, *, dry_run: bool = False, report_path=None) -> dict:
    """Cross-institution re-homing for stale ORCID / old affiliation (new hires). A candidate verified bd_origin whose
    verification role is 'excluded' (student / postdoc / RA / ...) is moved to the institution of a tenure/rct listing whose
    name equals the candidate's full name (all tokens, normalized) when that is the ONLY such listing in the whole table and
    the name is not common (2 tokens, one of them Md/Mohammad/Syed/...) and the candidate group has one ORCID at most.
    Moved: candidates.inst_id (+ listing_id if free), source_note.rehome_basis='listing_name', rehome_listing_id,
    rehome_before; verifications title/department/role_type from the listing. Ambiguous cases go to the report only."""
    from .. import paths
    from ..verify.verify import role_from_title
    cands = con.execute(
        "SELECT c.cand_id, c.source, c.name, c.inst_id, c.orcid, c.listing_id, c.source_note, v.name AS vname, v.title AS vtitle, "
        "v.evidence_url, v.evidence_quote, v.confidence, v.undergrad_year, v.role_type AS vrole "
        "FROM candidates c JOIN verifications v USING(cand_id) WHERE v.verdict='bd_origin' AND v.role_type='excluded'").fetchall()
    by_key: dict[tuple, list] = {}
    for r in cands:
        note = json.loads(r["source_note"] or "{}")
        orc = (r["orcid"] or (note.get("orcid") or "").rsplit("/", 1)[-1]) or None
        for nm in {r["name"], r["vname"]}:
            k = _key(nm)
            if len(k) >= 2 and all(len(t) > 1 for t in k):
                by_key.setdefault(k, []).append((r, note, orc))
    listings: dict[tuple, list] = {}
    for l in con.execute("SELECT listing_id, inst_id, name, title, department, profile_url FROM listings "
                         "WHERE title_class IN ('tenure','rct')"):
        k = _key(l["name"])
        if k in by_key:
            listings.setdefault(k, []).append(l)
    # an exact-name listing of ANY class (even title-less 'unknown') at the candidate's own institution means the name is
    # already accounted for there: the person is "already there", and a same-name listing elsewhere is a namesake
    here: set[tuple] = set()
    for l in con.execute("SELECT inst_id, name FROM listings WHERE title_class != 'excluded'"):
        k = _key(l["name"])
        if k in by_key:
            here.add((l["inst_id"], k))
    st = {"excluded_bd_origin": len(cands), "moved": 0, "ambiguous": 0, "already_there": 0, "no_listing": 0}
    report, moves, updates_c, updates_v = [], [], [], []
    done: set[int] = set()
    for k, rows in by_key.items():
        ls = listings.get(k)
        if not ls:
            continue
        orcids = {o for _, _, o in rows if o}
        why = None
        if len(ls) > 1:
            why = f"{len(ls)} tenure/rct listings with this exact name"
        elif len(orcids) > 1:
            why = "candidates with this name carry different ORCIDs (namesakes)"
        elif len([t for t in k if t not in _COMMON_FIRST and t not in _PARTICLES]) < 3 and (
                k[-1] in _COMMON_SURNAMES or any(t in _COMMON_FIRST for t in k) and len(k) == 2):
            why = "common name (fewer than 3 distinctive name parts with a very common surname)"
        l = ls[0]
        for r, note, _ in rows:
            if r["cand_id"] in done:
                continue
            done.add(r["cand_id"])
            if r["inst_id"] == l["inst_id"] or (r["inst_id"], k) in here:
                st["already_there"] += 1
                continue
            why_l = why or _implausible_move(r["undergrad_year"], note, l, r["name"], r["vname"])
            if why_l:
                st["ambiguous"] += 1
                report.append((r["cand_id"], r["name"], r["inst_id"], l["inst_id"], l["title"], why_l))
                continue
            new = note | {"rehome_basis": "listing_name", "rehome_listing_id": l["listing_id"], "rehome_before": r["inst_id"],
                          "rehome_title": l["title"], "rehome_before_listing_id": r["listing_id"],
                          "rehome_before_verification": {"title": r["vtitle"], "role_type": r["vrole"]}}
            lid = l["listing_id"] if con.execute("SELECT 1 FROM candidates WHERE source=? AND listing_id=?",
                                                 (r["source"], l["listing_id"])).fetchone() is None else r["listing_id"]
            updates_c.append((l["inst_id"], lid, json.dumps(new), r["cand_id"]))
            updates_v.append((l["title"], l["department"], role_from_title(l["title"]), r["cand_id"]))
            st["moved"] += 1
            moves.append((r["cand_id"], r["name"], r["inst_id"], l["inst_id"], l["title"], l["profile_url"],
                          r["evidence_url"], (r["evidence_quote"] or "")[:160].replace("|", "/").replace("\n", " "), r["confidence"]))
    st["no_listing"] = sum(1 for k, rows in by_key.items() if k not in listings for _ in rows)
    if not dry_run:
        write_batches(con, "UPDATE candidates SET inst_id=?, listing_id=?, source_note=? WHERE cand_id=?", updates_c)
        write_batches(con, "UPDATE verifications SET title=?, department=?, role_type=? WHERE cand_id=?", updates_v)
    from pathlib import Path
    from ..util import now_iso
    base = Path(report_path) if report_path else paths.HOME / "data" / "work" / "rehome_listing_report.md"
    base.parent.mkdir(parents=True, exist_ok=True)
    amb = base.with_name(base.stem + "_ambiguous.md")
    amb.write_text("\n".join(["# Listing-name re-homing: ambiguous (not moved), latest run", "",
                              "| cand | name | inst | listing inst | listing title | why |", "|---|---|---|---|---|---|"]
                             + [f"| {a} | {b} | {c} | {d} | {e} | {f} |" for a, b, c, d, e, f in report]) + "\n")
    if moves and not dry_run:      # append-only log of moves with their evidence, for spot checks
        with open(base, "a") as f:
            if base.stat().st_size == 0:
                f.write("# Listing-name re-homing: moves (append-only)\n")
            f.write(f"\n## {now_iso()}: {len(moves)} moved\n\n| cand | name | from | to | listing title | listing profile | BD evidence url | BD evidence quote | conf |\n"
                    "|---|---|---|---|---|---|---|---|---|\n")
            f.writelines(f"| {' | '.join(str(x) for x in m)} |\n" for m in moves)
    return st


# --------------------------------------------------------------------------- role filling for verified people
def _loose_match(a: str, b: str) -> bool:
    """Same surname and compatible given names, allowing extra or missing given names and initials
    ("Mushfiq Mobarak" ~ "Ahmed Mushfiq Mobarak"; "A. Mushtaque R. Chowdhury" ~ "Ahmed Mushtaque Raza Chowdhury").
    Every given token of the shorter name must match a distinct given token of the longer one, at least one as a full name."""
    from .names import name_parts, tok_eq
    pa, pb = name_parts(a, True), name_parts(b, True)
    if not pa or not pb or pa[1] != pb[1]:
        return False
    (sg, _), (lg, _) = sorted(((pa[0], 0), (pb[0], 0)), key=lambda x: len(x[0]))
    sg = [t for t in sg if t != "mohammad"] or sg
    lg = [t for t in lg if t != "mohammad"] or lg
    if not sg:
        return False
    rest, full = list(lg), False
    for t in sorted(sg, key=lambda t: len(t) == 1):            # full names first
        hit = next((u for u in rest if tok_eq(t, u)), None)
        if hit is None:
            return False
        rest.remove(hit)
        full |= len(t) > 1 and len(hit) > 1
    return full


def fill_roles(con: sqlite3.Connection, *, dry_run: bool = False, report_path=None) -> dict:
    """Role filling for verified bd_origin candidates whose role is unknown (NULL) or excluded: join to a tenure/rct listing at
    the SAME institution by a looser name match (extra/missing given names, initials). Only when all matching listings carry the
    same person name (one person may have several listings), no namesake candidate with another ORCID matches the same listing
    name, and the name is not 'common' (very common surname with < 3 distinctive parts). Title / department / role_type come
    from the best listing (tenure over rct, longest title); candidates.listing_id is set when free;
    source_note.role_basis='listing_name_loose' marks the evidence. Excluded roles only accept the strict matcher."""
    from pathlib import Path
    from .. import paths
    from ..verify.verify import role_from_title
    from .names import same_person_name
    rows = con.execute(
        "SELECT c.cand_id, c.source, c.name, c.inst_id, c.orcid, c.listing_id, c.source_note, v.role_type, v.name AS vname "
        "FROM candidates c JOIN verifications v USING(cand_id) WHERE v.verdict='bd_origin' AND (v.role_type IS NULL OR v.role_type='excluded')"
        " AND c.inst_id IS NOT NULL").fetchall()
    by_inst: dict[str, list] = {}
    for r in rows:
        by_inst.setdefault(r["inst_id"], []).append(r)
    st = {"candidates": len(rows), "filled": 0, "ambiguous": 0, "common_name": 0, "no_listing": 0, "faculty_role": 0}
    updates_c, updates_v, report = [], [], []
    for iid, group in by_inst.items():
        ls = con.execute("SELECT listing_id, name, title, department, title_class, profile_url FROM listings WHERE inst_id=? "
                         "AND title_class IN ('tenure','rct')", (iid,)).fetchall()
        if not ls:
            st["no_listing"] += len(group)
            continue
        by_sur: dict[str, list] = {}
        for l in ls:
            k = _key(l["name"])
            if k:
                by_sur.setdefault(k[-1], []).append(l)
        orcids_by_listing_name: dict[tuple, set] = {}
        for r in group:
            note = json.loads(r["source_note"] or "{}")
            r_orc = (r["orcid"] or (note.get("orcid") or "").rsplit("/", 1)[-1]) or None
            names = [n for n in {r["name"], r["vname"]} if n]
            k = _key(r["name"])
            if not k:
                continue
            cand_ls = [l for l in by_sur.get(k[-1], []) if any(
                (same_person_name(n, l["name"]) if r["role_type"] == "excluded" else (_loose_match(n, l["name"]) or same_person_name(n, l["name"])))
                for n in names)]
            if not cand_ls:
                st["no_listing"] += 1
                continue
            distinct: list[str] = []                       # clusters of listing names that are one person
            for l in cand_ls:
                if not any(_loose_match(l["name"], d) or _key(l["name"]) == _key(d) for d in distinct):
                    distinct.append(l["name"])
            kk = min(_key(n) for n in names if _key(n))
            thin = len([t for t in kk if t not in _COMMON_FIRST]) < 3 and kk[-1] in _COMMON_SURNAMES
            why = None
            if thin and len(kk) <= 2:
                why = "common name"
                st["common_name"] += 1
            elif len(distinct) > 1:
                why = f"{len(distinct)} different listing names match"
                st["ambiguous"] += 1
            else:
                same = {(rr["orcid"] or "") or ((json.loads(rr["source_note"] or "{}").get("orcid") or "").rsplit("/", 1)[-1])
                        for rr in group if rr is not r and any(_loose_match(rr["name"], l["name"]) for l in cand_ls)}
                if {o for o in same if o} - {r_orc or ""} and r_orc:
                    why = "namesake candidates with different ORCIDs"
                    st["ambiguous"] += 1
            if why:
                report.append((r["cand_id"], r["name"], iid, cand_ls[0]["name"], cand_ls[0]["title"], why))
                continue
            best = sorted(cand_ls, key=lambda l: (l["title_class"] == "tenure", len(l["title"] or "")), reverse=True)[0]
            role = role_from_title(best["title"])
            new = note | {"role_basis": "listing_name_loose", "role_listing_id": best["listing_id"], "role_listing_name": best["name"]}
            lid = best["listing_id"] if con.execute("SELECT 1 FROM candidates WHERE source=? AND listing_id=?", (r["source"], best["listing_id"])).fetchone() is None else r["listing_id"]
            updates_c.append((lid, json.dumps(new), r["cand_id"]))
            updates_v.append((best["title"], best["department"], role, r["cand_id"]))
            st["filled"] += 1
            st["faculty_role"] += role in ("tenure-track/tenured", "research/clinical/teaching")
    if not dry_run:
        write_batches(con, "UPDATE candidates SET listing_id=?, source_note=? WHERE cand_id=?", updates_c)
        write_batches(con, "UPDATE verifications SET title=?, department=?, role_type=? WHERE cand_id=?", updates_v)
    base = Path(report_path) if report_path else paths.HOME / "data" / "work" / "fill_roles_ambiguous.md"
    base.parent.mkdir(parents=True, exist_ok=True)
    base.write_text("\n".join(["# fill-roles: not joined", "", "| cand | name | inst | listing name | listing title | why |", "|---|---|---|---|---|---|"]
                              + [f"| {' | '.join(str(x) for x in row)} |" for row in report]) + "\n")
    return st


def prune_foreign_verified(con: sqlite3.Connection, *, dry_run: bool = False) -> dict:
    """Verified bd_origin candidates whose ONLY evidence is an ORCID/OpenAlex API record (verification evidence_url), whose
    stored ORCID employment is entirely outside the US/Canada, AND whose evidence_url is currently exported in
    data/out/faculty.csv: the record belongs to a namesake (or a stale mapping) yet is published as a US/CA professor's
    evidence. (Unexported ones, e.g. students or new hires with a stale ORCID, are left alone: the gate keeps them from
    being verified, and they may still be real.) They are archived to data/work/foreign_only_removed.json (appended
    by cand_id) and deleted with their verification, gate row and persons row (persons is rebuilt on each export)."""
    from .. import paths
    from ..db import tx
    from .gate import foreign_only_employment
    rows = con.execute(
        "SELECT c.cand_id, v.evidence_url AS ev, json_extract(c.source_note, '$.orcid_record_text') AS t FROM candidates c JOIN verifications v USING(cand_id)"
        " WHERE c.status='verified' AND v.verdict='bd_origin' AND json_extract(c.source_note, '$.orcid_record_text') LIKE '%Employment:%'"
        " AND (v.evidence_url LIKE 'https://orcid.org/%' OR v.evidence_url LIKE 'https://openalex.org/%'"
        "      OR v.evidence_url LIKE 'https://api.openalex.org/%')").fetchall()
    import csv
    try:
        with open(paths.HOME / "data" / "out" / "faculty.csv", newline="", encoding="utf-8") as f:
            exported = {r["evidence_url"] for r in csv.DictReader(f)}
    except OSError:
        exported = set()
    bad = [r["cand_id"] for r in rows if foreign_only_employment(r["t"]) and r["ev"] in exported]
    st = {"checked": len(rows), "foreign_only": len(bad), "removed": 0}
    if dry_run or not bad:
        return st
    tables = [(t, col) for t, col in (("candidates", "cand_id"), ("verifications", "cand_id"), ("scholarly_gate", "cand_id"),
                                      ("persons", "primary_cand_id"))
              if con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (t,)).fetchone()]
    p = paths.HOME / "data" / "work" / "foreign_only_removed.json"
    arc = json.loads(p.read_text()) if p.exists() else {}
    for k in range(0, len(bad), 500):
        chunk = bad[k:k + 500]
        q = ",".join("?" * len(chunk))
        for t, col in tables:
            arc.setdefault(t, []).extend(dict(r) for r in con.execute(f"SELECT * FROM {t} WHERE {col} IN ({q})", chunk))
        with tx(con):
            for t, col in reversed(tables):
                con.execute(f"DELETE FROM {t} WHERE {col} IN ({q})", chunk)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(arc, default=str))
    st["removed"] = len(bad)
    return st
