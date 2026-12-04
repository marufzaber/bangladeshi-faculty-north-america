"""OpenAlex harvest: authors with any Bangladeshi affiliation whose latest affiliation is in scope.

Query: /authors?filter=affiliations.institution.country_code:BD,last_known_institutions.country_code:US|CA
(about 22k authors in Nov 2026, ~115 pages of 200). Locally we then keep authors whose most recent
affiliation year is at a US/CA institution that matches an `institutions` row, and record the BD
affiliation(s) with years in source_note.
"""
from __future__ import annotations

import gzip
import json
import math
import os
import re
import sqlite3
from dataclasses import dataclass, field

from ..db import tx
from ..util import now_iso
from .client import ApiClient
from .instmatch import InstitutionMatcher, norm_name
from .dbutil import write_batches
from .names import any_same
from .rehome import preserve, rehome
from rapidfuzz import fuzz

API = "https://api.openalex.org"
AUTHOR_FIELDS = "id,display_name,display_name_alternatives,orcid,works_count,affiliations,last_known_institutions"
INST_FIELDS = "id,display_name,ror,country_code,type,homepage_url,lineage"


MAX_RESULTS = 10_000   # without an API key, page=N paging reaches only the first 10,000 results (no cursor)
PER_PAGE = 200


def client(**kw) -> ApiClient:
    """Optional free key from env OPENALEX_API_KEY (Owner's secret), sent as `Authorization: Bearer <key>`
    (the office proxy injects it as a header only). Keyless is the fallback; everything works without it."""
    key = os.environ.get("OPENALEX_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return ApiClient("openalex", API, min_interval=kw.pop("min_interval", 0.2), headers=headers, **kw)


def short_id(oa_id: str | None) -> str:
    return (oa_id or "").rstrip("/").rsplit("/", 1)[-1]


def _pages(c: ApiClient, path: str, params: dict, limit: int | None = None):
    """Page through a list endpoint with page=N (keyless). Over 10k results: split by works_count range."""
    yield from _pages_split(c, path, params, limit, [0], None)


def _pages_split(c, path, params, limit, n, wc):
    f = params.get("filter", "")
    m = re.search(r"(?:^|,)works_count:>(\d+)", f)            # a lower bound is kept as the split's floor
    base_lo = int(m.group(1)) + 1 if m else 0
    f_split = re.sub(r"(?:^|,)works_count:>\d+", "", f).lstrip(",")
    p = dict(params, filter=(f_split + "," if f_split else "") + f"works_count:{wc[0]}-{wc[1]}") if wc else params
    d = c.get(path, {**p, "per-page": PER_PAGE, "page": 1})
    count = d.get("meta", {}).get("count") or 0
    if count > MAX_RESULTS and path == "authors" and (wc is None or wc[0] < wc[1]):
        lo, hi = wc or (base_lo, 10_000_000)
        mid = max(lo, min(hi - 1, int(math.sqrt((lo + 1) * (hi + 1))) - 1))
        for part in ((lo, mid), (mid + 1, hi)):
            yield from _pages_split(c, path, params, limit, n, part)
            if limit and n[0] >= limit:
                return
        return
    page = 1
    while True:
        for r in d.get("results", []):
            yield r
            n[0] += 1
            if limit and n[0] >= limit:
                return
        page += 1
        if not d.get("results") or (page - 1) * PER_PAGE >= min(count, MAX_RESULTS):
            return
        d = c.get(path, {**p, "per-page": PER_PAGE, "page": page})


def bd_institutions(c: ApiClient) -> dict[str, dict]:
    """All OpenAlex institutions with country_code BD -> {short_id: {name, ror}}."""
    return {short_id(r["id"]): {"name": r["display_name"], "ror": r.get("ror")}
            for r in _pages(c, "institutions", {"filter": "country_code:BD", "select": "id,display_name,ror"})}


def iter_authors(c: ApiClient, *, bd_inst_ids: list[str] | None = None, current_inst_ids: list[str] | None = None,
                 limit: int | None = None):
    f = ["affiliations.institution.country_code:BD" if not bd_inst_ids
         else "affiliations.institution.id:" + "|".join(bd_inst_ids),
         # OpenAlex's last_known_institutions can lag or differ from the affiliation list (an author with a current US
         # affiliation but last_known elsewhere: 12.6k extra authors in Dec 2026); assess() decides on the latest
         # paper-year affiliation, so ask for BD + US/CA affiliations anywhere
         "affiliations.institution.country_code:US|CA"]
    if current_inst_ids:
        f.append("last_known_institutions.id:" + "|".join(current_inst_ids))
    yield from _pages(c, "authors", {"filter": ",".join(f), "select": AUTHOR_FIELDS}, limit)


def _squash(name: str | None) -> str:
    return norm_name(name or "").replace(" ", "")


def _name_twin(inst: dict, years: list[int], foreign: list) -> bool:
    """OpenAlex mis-resolution: a 'BD' institution that is really a same-named foreign one the author
    was at in the same years (Queen's University CA -> 'Queens University' BD, Eastern University US/BD)."""
    n = _squash(inst.get("display_name"))
    return any(set(years) & set(y) and fuzz.ratio(n, _squash(i.get("display_name"))) >= 92 for i, y in foreign)


def bd_affiliations(author: dict) -> list[dict]:
    """BD affiliations of an OpenAlex author (name-twin mis-resolutions removed), any career stage."""
    affs = [(a.get("institution") or {}, sorted(a.get("years") or [])) for a in author.get("affiliations") or []]
    affs = [(i, y) for i, y in affs if i.get("id") and y]
    foreign = [(i, y) for i, y in affs if i.get("country_code") != "BD"]
    return [{"openalex_id": short_id(i["id"]), "name": i.get("display_name"), "ror": i.get("ror"), "years": y}
            for i, y in affs if i.get("country_code") == "BD" and not _name_twin(i, y, foreign)]


@dataclass
class Assessment:
    current_oa_id: str            # OpenAlex institution id of the latest US/CA affiliation
    current_name: str
    current_years: list[int]
    bd: list[dict] = field(default_factory=list)   # [{openalex_id, name, ror, years:[...]}]
    latest_year: int = 0
    bd_before_current: bool = False


def assess(author: dict) -> Assessment | None:
    """Pick the latest US/CA affiliation and the BD affiliations; None if the latest year is not US/CA."""
    affs = []
    for a in author.get("affiliations") or []:
        inst, years = a.get("institution") or {}, sorted(a.get("years") or [])
        if inst.get("id") and years:
            affs.append((inst, years))
    if not affs:
        return None
    latest = max(y[-1] for _, y in affs)
    lki = {short_id(i.get("id")) for i in author.get("last_known_institutions") or []}
    # US/CA institutions active in the latest year (or within one year of it), preferring last_known + education
    cur = [(i, y) for i, y in affs if i.get("country_code") in ("US", "CA") and y[-1] >= latest - 1]
    if not cur:
        return None
    cur.sort(key=lambda iy: (iy[1][-1], short_id(iy[0]["id"]) in lki, iy[0].get("type") == "education",
                             len(iy[1])), reverse=True)
    inst, years = cur[0]
    foreign = [(i, y) for i, y in affs if i.get("country_code") != "BD"]
    bd = [{"openalex_id": short_id(i["id"]), "name": i.get("display_name"), "ror": i.get("ror"), "years": y}
          for i, y in affs if i.get("country_code") == "BD" and not _name_twin(i, y, foreign)]
    if not bd:
        return None
    return Assessment(short_id(inst["id"]), inst.get("display_name") or "", years, bd, latest,
                      min(b["years"][0] for b in bd) <= years[0])


def assess_relaxed(author: dict, imap=None) -> Assessment | None:
    """Like assess(), but trusts last_known_institutions (US/CA) when the latest paper-year affiliation is elsewhere
    (dual or foreign affiliation). Used for co-authors of verified people who do have a real BD affiliation."""
    bd = bd_affiliations(author)
    cur = [i for i in author.get("last_known_institutions") or [] if i.get("country_code") in ("US", "CA")]
    if not bd or not cur:
        return None
    inst = next((i for i in cur if imap is None or imap.match(short_id(i["id"]))[0]), cur[0])
    years = next((sorted(a.get("years") or []) for a in author.get("affiliations") or []
                  if (a.get("institution") or {}).get("id") == inst.get("id")), [])
    if not years:
        yrs = [y.get("year") for y in author.get("counts_by_year") or [] if y.get("year")]
        years = [max(yrs)] if yrs else [0]
    return Assessment(short_id(inst["id"]), inst.get("display_name") or "", years, bd, max(years),
                      min(b["years"][0] for b in bd) <= years[0])


def resolve_institutions(c: ApiClient, oa_ids: set[str]) -> dict[str, dict]:
    """Fetch homepage/ror/lineage for OpenAlex institution ids (50 per call, cached)."""
    out: dict[str, dict] = {}
    ids = sorted(oa_ids)
    for k in range(0, len(ids), 50):
        chunk = ids[k:k + 50]
        d = c.get("institutions", {"filter": "openalex:" + "|".join(chunk), "select": INST_FIELDS, "per-page": 50})
        for r in d.get("results", []):
            out[short_id(r["id"])] = r
    return out


class OpenAlexInstMap:
    """OpenAlex institution id -> our inst_id, via ROR / homepage domain / name, then lineage parents.

    Institution metadata is kept in one index file (cache/openalex/inst_index.json.gz) so re-runs
    never refetch an institution, whatever batches the authors arrive in.
    """

    def __init__(self, c: ApiClient, matcher: InstitutionMatcher):
        self.c, self.m = c, matcher
        self.index_path = c.cache_dir / "inst_index.json.gz"
        self.meta: dict[str, dict] = {}
        if self.index_path.exists():
            with gzip.open(self.index_path, "rt", encoding="utf-8") as f:
                self.meta = json.load(f)
        self.cache: dict[str, tuple[str | None, str | None]] = {}

    def _resolve(self, ids: set[str]) -> bool:
        missing = {i for i in ids if i and i not in self.meta}
        if not missing:
            return False
        got = resolve_institutions(self.c, missing)
        for i in missing:
            self.meta[i] = got.get(i) or {}      # {} = unknown to OpenAlex; don't ask again
        return True

    def prefetch(self, oa_ids: set[str]):
        changed = self._resolve(set(oa_ids))
        parents = {short_id(p) for i in oa_ids for p in (self.meta.get(i) or {}).get("lineage") or []}
        changed |= self._resolve(parents)
        if changed:
            self.index_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.index_path.with_suffix(".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8") as f:
                json.dump(self.meta, f)
            tmp.replace(self.index_path)

    def _one(self, oa_id: str):
        r = self.meta.get(oa_id)
        if not r:
            return None, None
        return self.m.match(ror=r.get("ror"), homepage=r.get("homepage_url"), name=r.get("display_name"),
                            country=r.get("country_code"))

    def match_ror(self, ror: str) -> tuple[str | None, str | None]:
        """ROR id (e.g. from an ORCID affiliation) -> our inst_id, via the OpenAlex institution record."""
        ror = ror.rstrip("/").rsplit("/", 1)[-1]
        key = f"ror:{ror}"
        if key not in self.meta:
            d = self.c.get("institutions", {"filter": f"ror:{ror}", "select": INST_FIELDS})
            r = (d.get("results") or [{}])[0]
            self.meta[key] = {"openalex_id": short_id(r.get("id"))} if r else {}
            if r:
                self.meta[short_id(r["id"])] = r
            self.prefetch({short_id(r["id"])} if r else set())
        oa_id = self.meta[key].get("openalex_id")
        return self.match(oa_id) if oa_id else (None, None)

    def match(self, oa_id: str) -> tuple[str | None, str | None]:
        """Own ROR/domain/name first. Lineage parents only for education-type units (e.g. a medical school)
        and only when exactly one in-scope parent matches: OpenAlex lineage of hospitals, labs and
        consortia is unreliable (Brigham and Women's -> Tufts, RTI -> NC State + Duke)."""
        if oa_id not in self.cache:
            iid, how = self._one(oa_id)
            me = self.meta.get(oa_id) or {}
            if not iid and me.get("type") == "education":
                hits = {self._one(short_id(p))[0] for p in me.get("lineage") or [] if short_id(p) != oa_id} - {None}
                if len(hits) == 1:
                    iid, how = hits.pop(), "parent"
            self.cache[oa_id] = (iid, how)
        return self.cache[oa_id]


def record_text(author: dict) -> str:
    """Plain-text rendering of the OpenAlex author record: the quotable 'cached copy' (SPEC criterion 4)."""
    lines = [f"OpenAlex author {author['id']}: {author.get('display_name')}"]
    rows = []
    for a in author.get("affiliations") or []:
        inst, ys = a.get("institution") or {}, sorted(a.get("years") or [])
        if inst.get("display_name") and ys:
            rows.append((ys[0], f"Affiliation: {inst['display_name']} ({inst.get('country_code') or '?'}), "
                                f"{ys[0]}-{ys[-1]} (years with papers: {', '.join(map(str, ys))})"))
    return "\n".join(lines + [r for _, r in sorted(rows)])


def source_note(author: dict, a: Assessment, how: str) -> dict:
    return {
        "source": "openalex",
        "openalex_author": author["id"],
        "orcid": author.get("orcid"),
        "works_count": author.get("works_count"),
        "name_alternatives": [n for n in (author.get("display_name_alternatives") or [])
                              if n and n != author.get("display_name")][:25],
        "bd_affiliations": a.bd,
        "current": {"openalex_id": a.current_oa_id, "name": a.current_name, "years": a.current_years,
                    "matched_by": how},
        "bd_before_current": a.bd_before_current,
        "first_year_at_current": a.current_years[0],   # hint for an *estimated* joining year
        "summary": "OpenAlex: " + "; ".join(f"{b['name']} {b['years'][0]}-{b['years'][-1]}" for b in a.bd)
                   + f" -> {a.current_name} {a.current_years[0]}-{a.current_years[-1]}",
        "evidence_url": author["id"],
        "record_text": record_text(author),
    }


def harvest(con: sqlite3.Connection, c: ApiClient | None = None, *, bd_inst_ids: list[str] | None = None,
            current_inst_ids: list[str] | None = None, limit: int | None = None, batch: int = 200,
            refresh: bool = False, prune: bool = False) -> dict:
    """Harvest OpenAlex candidates into `candidates`. Idempotent (unique openalex_id). Returns stats.

    refresh=True: existing rows still `pending` get the new inst_id/name/source_note (e.g. after better
    institution matching); rows past pending are never touched. prune=True (full runs only): delete
    pending openalex rows this run no longer produces (and their scholarly_gate rows).
    """
    c = c or client()
    imap = OpenAlexInstMap(c, InstitutionMatcher(con))
    stats = {"authors": 0, "latest_not_us_ca": 0, "no_inst_match": 0, "inserted": 0, "already": 0}
    if refresh:
        stats.update(updated=0, inst_changed=0)
    produced: set[str] = set()
    buf: list[tuple[dict, Assessment]] = []

    def flush():
        imap.prefetch({a.current_oa_id for _, a in buf})
        with tx(con):
            for au, a in buf:
                iid, how = imap.match(a.current_oa_id)
                if not iid:
                    stats["no_inst_match"] += 1
                    continue
                oid, note = short_id(au["id"]), json.dumps(source_note(au, a, how))
                urls = json.dumps([au["orcid"]] if au.get("orcid") else [])
                produced.add(oid)
                cur = con.execute(
                    "INSERT OR IGNORE INTO candidates(source,name,inst_id,openalex_id,source_note,urls,created_at)"
                    " VALUES('openalex',?,?,?,?,?,?)", (au["display_name"], iid, oid, note, urls, now_iso()))
                if cur.rowcount:
                    stats["inserted"] += 1
                    continue
                stats["already"] += 1
                if refresh:
                    prev = con.execute("SELECT source_note FROM candidates WHERE openalex_id=?", (oid,)).fetchone()
                    note = json.dumps(preserve(prev[0] if prev else None, json.loads(note)))
                    old = con.execute("SELECT inst_id FROM candidates WHERE openalex_id=? AND status='pending'"
                                      " AND (inst_id IS NOT ? OR name IS NOT ? OR source_note IS NOT ? OR urls IS NOT ?)",
                                      (oid, iid, au["display_name"], note, urls)).fetchone()
                    if old:
                        con.execute("UPDATE candidates SET inst_id=?, name=?, source_note=?, urls=? WHERE openalex_id=?",
                                    (iid, au["display_name"], note, urls, oid))
                        stats["updated"] += 1
                        stats["inst_changed"] += old[0] != iid
        buf.clear()

    for au in iter_authors(c, bd_inst_ids=bd_inst_ids, current_inst_ids=current_inst_ids, limit=limit):
        stats["authors"] += 1
        a = assess(au)
        if not a:
            # last_known_institutions says US/CA but the latest paper-year affiliation is elsewhere (dual or foreign
            # affiliation, stale data): BD evidence first, so keep them; the gate and the verifier decide
            a = assess_relaxed(au)
            if a is None:
                stats["latest_not_us_ca"] += 1
                continue
            stats["relaxed"] = stats.get("relaxed", 0) + 1
        buf.append((au, a))
        if len(buf) >= batch:
            flush()
    if buf:
        flush()
    if refresh:
        stats["rehome"] = rehome(con)        # re-apply ORCID re-homing after rows were rewritten
    stats["dup_groups"], stats["dup_members"] = dedupe(con)
    if prune and not (bd_inst_ids or current_inst_ids or limit):
        stale = [r[0] for r in con.execute("SELECT cand_id, openalex_id FROM candidates WHERE source='openalex'"
                                           " AND status='pending'") if r[1] not in produced]
        has_gate = con.execute("SELECT 1 FROM sqlite_master WHERE name='scholarly_gate'").fetchone()
        for k in range(0, len(stale), 500):
            ch = stale[k:k + 500]
            q = ",".join("?" * len(ch))
            with tx(con):
                if has_gate:
                    con.execute(f"DELETE FROM scholarly_gate WHERE cand_id IN ({q})", ch)
                con.execute(f"DELETE FROM candidates WHERE cand_id IN ({q})"
                            " AND cand_id NOT IN (SELECT cand_id FROM verifications)", ch)
        stats["pruned"] = len(stale)
    stats["live_calls"], stats["cache_hits"] = c.live_calls, c.cache_hits
    return stats


def dedupe(con: sqlite3.Connection) -> tuple[int, int]:
    """Group OpenAlex candidates that are one person split over several OpenAlex author ids
    (same institution + compatible display names + a shared BD institution, no conflicting ORCID).
    The primary (most works) gets source_note.duplicates=[{cand_id, openalex_id, evidence_url, record_text}];
    the others get source_note.dup_primary_cand_id, and the gate skips them. Returns (groups, members)."""
    rows = con.execute("SELECT cand_id, inst_id, name, source_note FROM candidates WHERE source='openalex'"
                       " AND inst_id IS NOT NULL ORDER BY inst_id, cand_id").fetchall()
    info = {}
    by_inst: dict[str, list[int]] = {}
    for r in rows:
        n = json.loads(r["source_note"] or "{}")
        info[r["cand_id"]] = (r["name"], n)
        by_inst.setdefault(r["inst_id"], []).append(r["cand_id"])
    parent = {c: c for c in info}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for ids in by_inst.values():
        if len(ids) < 2:
            continue
        feats = []
        for c in ids:
            name, n = info[c]
            # display names only: OpenAlex name alternatives carry other people's names after author merges
            feats.append((c, [name],
                          {b.get("openalex_id") for b in n.get("bd_affiliations") or []}, n.get("orcid")))
        for i, (c1, n1, b1, o1) in enumerate(feats):
            for c2, n2, b2, o2 in feats[i + 1:]:
                if (b1 & b2) and not (o1 and o2 and o1 != o2) and any_same(n1, n2):
                    parent[find(c1)] = find(c2)
    groups: dict[int, list[int]] = {}
    for c in info:
        groups.setdefault(find(c), []).append(c)
    n_groups = n_members = 0
    updates = []
    for members in groups.values():
        if len(members) == 1:
            want = {c: {} for c in members}
        else:
            n_groups += 1
            n_members += len(members)
            prim = max(members, key=lambda c: ((info[c][1].get("works_count") or 0), -c))
            want = {c: {"dup_primary_cand_id": prim} for c in members if c != prim}
            want[prim] = {"duplicates": [{"cand_id": c, "openalex_id": info[c][1].get("openalex_author"),
                                          "evidence_url": info[c][1].get("evidence_url"),
                                          "record_text": info[c][1].get("record_text")}
                                         for c in sorted(members) if c != prim]}
        for c, extra in want.items():
            n = info[c][1]
            cur = {k: n[k] for k in ("dup_primary_cand_id", "duplicates") if k in n}
            if cur != extra:
                n2 = {k: v for k, v in n.items() if k not in ("dup_primary_cand_id", "duplicates")} | extra
                updates.append((json.dumps(n2), c))
    write_batches(con, "UPDATE candidates SET source_note=? WHERE cand_id=?", updates)
    return n_groups, n_members
