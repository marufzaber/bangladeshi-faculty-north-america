"""Recall and precision scoring against seed lists (SPEC criteria 12-14).

recall(con, seed_csv)        -> RecallResult: for every seed person, found or the furthest pipeline
                                stage they reached and why they stopped there.
precision_sample(con, ...)   -> random High/Medium rows written to a CSV for a hand re-check.
precision_results(path)      -> precision per tier from a filled-in sample CSV.
write_report(...)            -> data/out/recall_report.md

Read-only on the shared DB. Names are only compared, never scored or stored.
"""
from __future__ import annotations

import csv
import json
import random
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from rapidfuzz import fuzz

from .. import paths
from ..util import now_iso

# ----------------------------------------------------------------------------- name matching

_DROP = {
    "dr", "prof", "professor", "mr", "mrs", "ms", "miss", "sir",
    "phd", "mbbs", "mph", "msc", "bsc", "facp", "frcp", "frcpc", "frcsc", "facs", "facc",
    "peng", "pe", "jr", "sr", "ii", "iii", "dds", "bds", "dmd", "mba", "mbbs", "fcps",
}
# Spelling variants common in Bangladeshi names -> one canonical token.
_VARIANTS = {
    **dict.fromkeys(["mohammad", "mohammed", "muhammad", "mohamed", "muhammed", "mohd", "mohammod",
                     "mohamad", "muhammod", "mhd"], "md"),
    **dict.fromkeys(["hussain", "hussein", "hosain", "hossen", "husain", "hosen", "hussian"], "hossain"),
    **dict.fromkeys(["choudhury", "chaudhury", "chowdhuri", "chaudhuri", "choudhuri", "chowdhry",
                     "chaudhry", "choudhry"], "chowdhury"),
    **dict.fromkeys(["rahaman", "rehman", "rahmun"], "rahman"),
    **dict.fromkeys(["hoque", "huq", "haq", "hoq", "huque"], "haque"),
    **dict.fromkeys(["ahmad", "ahamed", "ahmmed", "ahammed"], "ahmed"),
    **dict.fromkeys(["hasan", "hassan"], "hasan"),
    **dict.fromkeys(["shaikh", "sheik", "shiekh"], "sheikh"),
    **dict.fromkeys(["mahmood", "mahmud", "mahmood"], "mahmud"),
    **dict.fromkeys(["abdul", "abdool"], "abdul"),
}


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def name_tokens(name: str) -> list[str]:
    """Normalized tokens; 'Last, First' is reordered; titles/degrees dropped; variants unified."""
    s = _ascii(name or "").lower().strip()
    s = re.sub(r"\(.*?\)", " ", s)
    if s.count(",") == 1:
        last, first = s.split(",")
        # 'Smith, John' -> 'john smith', but 'John Smith, PhD' stays
        if not set(re.findall(r"[a-z]+", first)) <= _DROP:
            s = f"{first} {last}"
    toks = re.findall(r"[a-z]+", s.replace("'", ""))
    out = []
    for t in toks:
        t = _VARIANTS.get(t, t)
        if t in _DROP:
            continue
        out.append(t)
    return out


def _tok_strong(a: str, b: str) -> bool:
    """Exact or close spelling match of two full tokens (not an initial, not a prefix)."""
    return len(a) > 1 and len(b) > 1 and (a == b or (min(len(a), len(b)) >= 4 and fuzz.ratio(a, b) >= 85))


def _tok_eq(a: str, b: str) -> bool:
    if len(a) == 1 or len(b) == 1:
        return a[0] == b[0]
    if a == b:
        return True
    if min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)):   # Erfan / Erfanul, Ikram / Ikramuddin
        return True
    return min(len(a), len(b)) >= 4 and fuzz.ratio(a, b) >= 85


def name_match(a: str, b: str) -> bool:
    """True if two person names plausibly denote the same person.

    Every token of the shorter name must match a distinct token of the longer one (initials match
    any token with that first letter), except that one middle token may go unmatched when the
    shorter name has 3+ tokens and its first and last tokens both match. At least two tokens must
    match and at least one must be an exact or close spelling match (not an initial or a prefix).
    """
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return False
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(short) == 1:
        return len(long_) == 1 and short[0] == long_[0]
    used: set[int] = set()
    matched: list[int] = []
    strong = 0
    # full tokens first so initials don't steal their partners
    order = sorted(range(len(short)), key=lambda i: len(short[i]) == 1)
    for i in order:
        for j, t in enumerate(long_):
            if j not in used and _tok_eq(short[i], t):
                used.add(j)
                matched.append(i)
                strong += _tok_strong(short[i], t)
                break
    # at least one exact/close full-token match; initials and prefixes alone are too weak
    if not strong or len(matched) < 2:
        return False
    if len(matched) == len(short):
        return True
    return (len(short) >= 3 and len(matched) == len(short) - 1
            and 0 in matched and len(short) - 1 in matched)


def _full_name_match(a: str, b: str) -> bool:
    """Stricter match for cross-institution hints: no initials on either side."""
    return (name_match(a, b) and all(len(t) > 1 for t in name_tokens(a))
            and all(len(t) > 1 for t in name_tokens(b)))


# ----------------------------------------------------------------------------- institution matching

_INST_DROP = {"the", "of", "at", "and", "in", "campus", "main"}


def _inst_key(s: str) -> str:
    s = re.sub(r" \([A-Z]{2}\)$", "", s or "")   # export label of a shared name: "York University (ON)"
    s = _ascii(s).lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return " ".join(t for t in s.split() if t not in _INST_DROP)


_ALIASES: dict[str, str] = {}


def _aliases() -> dict[str, str]:
    """data/ref/inst_aliases.csv: alias text -> inst_id (flagship campus for bare system names)."""
    if not _ALIASES:
        p = paths.REF_DIR / "inst_aliases.csv"
        if p.exists():
            with p.open(newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    _ALIASES[_inst_key(r["alias"])] = r["inst_id"]
        _ALIASES.setdefault("", "")
    return _ALIASES


def resolve_institution(con, institution: str, inst_id: str | None = None,
                        domain: str | None = None) -> str | None:
    """Seed institution text (or explicit inst_id / domain) -> institutions.inst_id, or None."""
    if inst_id:
        row = con.execute("select inst_id from institutions where inst_id=?", (inst_id,)).fetchone()
        if row:
            return row[0]
    rows = con.execute("select inst_id, name, primary_domain, extra_domains from institutions").fetchall()
    if domain:
        d = domain.lower().removeprefix("www.")
        for r in rows:
            doms = [r["primary_domain"], *json.loads(r["extra_domains"] or "[]")]
            if any(d == x or d.endswith("." + x) for x in doms if x):
                return r["inst_id"]
    key = _inst_key(institution or "")
    if not key:
        return None
    ali = _aliases().get(key)
    if ali and any(r["inst_id"] == ali for r in rows):
        return ali
    for r in rows:
        if _inst_key(r["name"]) == key:
            return r["inst_id"]
    best, best_score = None, 0.0
    for r in rows:
        sc = fuzz.token_sort_ratio(key, _inst_key(r["name"]))
        if sc > best_score:
            best, best_score = r["inst_id"], sc
    return best if best_score >= 93 else None


# ----------------------------------------------------------------------------- seed lists


@dataclass
class SeedPerson:
    name: str
    institution: str
    source_url: str = ""
    notes: str = ""
    extra: dict = field(default_factory=dict)


def load_seed(path: Path | str) -> list[SeedPerson]:
    """Read a seed CSV (name,institution,source_url,notes + optional extra columns such as
    inst_id, domain, field, medical, tier, country). Blank lines and rows starting with '#' are
    skipped. A missing file yields an empty list (placeholder for a list not yet supplied)."""
    p = Path(path)
    if not p.exists():
        return []
    out = []
    with p.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            name = (row.get("name") or "").strip()
            if not name or name.startswith("#"):
                continue
            extra = {k: (v or "").strip() for k, v in row.items()
                     if k and k not in ("name", "institution", "source_url", "notes")}
            out.append(SeedPerson(name, (row.get("institution") or "").strip(),
                                  (row.get("source_url") or "").strip(),
                                  (row.get("notes") or "").strip(), extra))
    return out


# ----------------------------------------------------------------------------- recall tracing

# Pipeline stages, ordered by progress. The reason reported for a miss is the furthest stage reached.
STAGES = [
    "institution_unresolved",   # seed institution not in institutions table
    "institution_not_crawled",  # crawl_status != done
    "no_listing",               # crawled, but no directory listing with this name
    "title_excluded",           # listed, but title classified excluded
    "profile_not_fetched",      # listing exists, profile page not fetched
    "profile_not_scanned",      # fetched but not keyword-scanned
    "no_keyword_hit",           # scanned, no Bangladesh keyword on any page
    "no_candidate",             # keyword hit, but no candidate row
    "not_verified_yet",         # candidate exists, verifier has not produced a verdict
    "verifier_rejected",        # verdict not_bd / topic_only / insufficient
    "low_confidence",           # bd_origin but confidence Low (goes to candidates_unconfirmed)
    "quote_not_verified",       # evidence quote not found verbatim in cached page
    "role_unknown",             # verified, but no title/role_type (e.g. OpenAlex/ORCID candidate never matched to a listing)
    "role_excluded",            # verifier says the title is excluded
    "not_exported",             # passes all DB checks but missing from faculty.csv
    "found",
]
_RANK = {s: i for i, s in enumerate(STAGES)}

STAGE_LABEL = {
    "institution_unresolved": "institution not in list / name not resolved",
    "institution_not_crawled": "institution not crawled",
    "no_listing": "no directory listing (directory missed them)",
    "title_excluded": "title classified as excluded",
    "profile_not_fetched": "profile not fetched",
    "profile_not_scanned": "profile not keyword-scanned",
    "no_keyword_hit": "no Bangladesh keyword on profile/CV (no evidence found)",
    "no_candidate": "keyword hit but no candidate created",
    "not_verified_yet": "candidate awaiting verification",
    "verifier_rejected": "verifier rejected",
    "low_confidence": "verifier confidence Low (unconfirmed)",
    "quote_not_verified": "evidence quote not verified verbatim",
    "role_unknown": "verified but role/title unknown",
    "role_excluded": "verifier classified role as excluded",
    "not_exported": "verified but missing from faculty.csv",
    "found": "found",
}


@dataclass
class Trace:
    person: SeedPerson
    stage: str
    detail: str = ""
    inst_id: str | None = None
    via: str = ""             # 'keyword' / 'openalex' / 'orcid' for the best path
    elsewhere: str = ""       # same-name person found at another institution

    @property
    def found(self) -> bool:
        return self.stage == "found"


def _is_final(v) -> bool:
    return (v is not None and v["verdict"] == "bd_origin" and v["confidence"] in ("High", "Medium")
            and v["quote_verified"] == 1
            and v["role_type"] in ("tenure-track/tenured", "research/clinical/teaching"))


def _cand_stage(con, cand) -> tuple[str, str]:
    v = con.execute("select * from verifications where cand_id=?", (cand["cand_id"],)).fetchone()
    if v is None:
        return "not_verified_yet", f"candidate {cand['cand_id']} status={cand['status']}"
    if v["verdict"] != "bd_origin":
        return "verifier_rejected", f"verdict={v['verdict']}"
    if v["confidence"] not in ("High", "Medium"):
        return "low_confidence", f"confidence={v['confidence']}"
    if v["quote_verified"] != 1:
        return "quote_not_verified", f"evidence_url={v['evidence_url'] or ''}"
    if v["role_type"] is None:
        return "role_unknown", f"{v['confidence']} via {cand['source']}; no title"
    if v["role_type"] not in ("tenure-track/tenured", "research/clinical/teaching"):
        try:   # the Owner named this person (rule:owner_seed, owner_include=1): kept whatever the title says
            if json.loads(v["raw_json"] or "{}").get("owner_include") in (1, True):
                return "found", f"{v['confidence']}, {v['origin_basis'] or ''} (owner_include; title={v['title'] or ''})"
        except (KeyError, ValueError, TypeError):
            pass
        return "role_excluded", f"title={v['title'] or ''}"
    return "found", f"{v['confidence']}, {v['origin_basis'] or ''}"


def _page_status(con, url: str | None) -> str:
    if not url:
        return "no profile URL"
    r = con.execute("select status, error from pages where url=?", (url,)).fetchone()
    if r is None:
        return "never requested"
    return r["status"] + (f" ({r['error']})" if r["error"] else "")


def _listing_stage(con, lst) -> tuple[str, str]:
    if lst["title_class"] == "excluded":
        return "title_excluded", f"title={lst['title'] or ''}"
    url = lst["profile_url"]
    page = con.execute("select status from pages where url=?", (url,)).fetchone() if url else None
    if not lst["profile_fetched"] and not (page and page["status"] == "ok"):
        return "profile_not_fetched", _page_status(con, url)
    if not con.execute("select 1 from scanned where url=?", (url,)).fetchone():
        return "profile_not_scanned", url or ""
    # pages known for this listing: profile + any candidate URLs (CV/homepage follow-ups)
    urls = {url}
    for c in con.execute("select urls from candidates where listing_id=?", (lst["listing_id"],)):
        urls.update(json.loads(c["urls"] or "[]"))
    q = ",".join("?" * len(urls))
    n = con.execute(f"select count(*) from keyword_hits where url in ({q})", list(urls)).fetchone()[0]
    if n == 0:
        deg = {None: "degree info unknown", 0: "no degree info on profile",
               1: "profile lists degrees"}[lst["has_degree_info"]]
        return "no_keyword_hit", deg
    return "no_candidate", f"{n} hit(s)"


def _faculty_csv_names(out_dir: Path) -> list[dict] | None:
    p = out_dir / "faculty.csv"
    if not p.exists():
        return None
    with p.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


class _CandIndex:
    """Token index over candidates: a name_match needs one exact/close full token in common, so only
    candidates sharing a strong token with the query can match (keeps recall() fast on 10k+ candidates)."""

    def __init__(self, rows, idkey="cand_id"):
        self.idkey = idkey
        self.post: dict[str, list] = {}
        for r in rows:
            for t in set(name_tokens(r["name"])):
                if len(t) > 1:
                    self.post.setdefault(t, []).append(r)
        self.vocab = list(self.post)
        self._close: dict[str, list[str]] = {}

    def lookup(self, name: str) -> list:
        out: dict[int, object] = {}
        for t in set(name_tokens(name)):
            if len(t) < 2:
                continue
            if t not in self._close:
                self._close[t] = [v for v in self.vocab if _tok_strong(t, v)]
            for v in self._close[t]:
                for r in self.post[v]:
                    out[r[self.idkey]] = r
        return [out[k] for k in sorted(out)]


_CAND_IDX: dict = {}


def _candidate_index(con) -> _CandIndex:
    key = (id(con), tuple(con.execute("select count(*), coalesce(max(cand_id),0), coalesce(sum(length(name)),0) from candidates").fetchone()))
    hit = _CAND_IDX.get("k")
    if hit is None or hit[0] != key or hit[2] is not con:
        _CAND_IDX["k"] = hit = (key, _CandIndex(list(con.execute("select * from candidates"))), con)
    return hit[1]


_LST_IDX: dict = {}


def _listing_index(con, inst_id: str) -> _CandIndex:
    """Per-institution token index over listings, rebuilt when that institution's listing set changes."""
    key = (id(con), inst_id, tuple(con.execute(
        "select count(*), coalesce(max(listing_id),0) from listings where inst_id=?", (inst_id,)).fetchone()))
    hit = _LST_IDX.get((id(con), inst_id))
    if hit is None or hit[0] != key or hit[2] is not con:
        if len(_LST_IDX) > 300:
            _LST_IDX.clear()
        _LST_IDX[(id(con), inst_id)] = hit = (key, _CandIndex(
            list(con.execute("select * from listings where inst_id=?", (inst_id,))), "listing_id"), con)
    return hit[1]


def trace_person(con, sp: SeedPerson, faculty_rows: list[dict] | None = None) -> Trace:
    inst_id = resolve_institution(con, sp.institution, sp.extra.get("inst_id"),
                                  sp.extra.get("domain"))
    best = Trace(sp, "institution_unresolved", sp.institution, inst_id)
    # candidates by name anywhere (OpenAlex/ORCID can find people whose directory was missed)
    all_cands = [c for c in _candidate_index(con).lookup(sp.name) if name_match(sp.name, c["name"])]
    if inst_id is not None:
        inst = con.execute("select * from institutions where inst_id=?", (inst_id,)).fetchone()
        if inst["crawl_status"] != "done":
            best = Trace(sp, "institution_not_crawled",
                         inst["crawl_status"] + (f": {inst['status_reason']}" if inst["status_reason"] else ""),
                         inst_id)
        else:
            best = Trace(sp, "no_listing", "", inst_id)
        listings = [l for l in _listing_index(con, inst_id).lookup(sp.name) if name_match(sp.name, l["name"])]
        cand_ids_seen = set()
        for lst in listings:
            stage, detail = _listing_stage(con, lst)
            for c in con.execute("select * from candidates where listing_id=?", (lst["listing_id"],)):
                cand_ids_seen.add(c["cand_id"])
                stage, detail = max((stage, detail), _cand_stage(con, c), key=lambda x: _RANK[x[0]])
            if _RANK[stage] > _RANK[best.stage]:
                best = Trace(sp, stage, detail, inst_id, "keyword")
        for c in all_cands:
            if c["inst_id"] == inst_id and c["cand_id"] not in cand_ids_seen:
                stage, detail = _cand_stage(con, c)
                # a scholarly candidate at the right institution beats an uncrawled institution
                if _RANK[stage] > _RANK[best.stage] or (best.stage in ("institution_not_crawled", "no_listing")
                                                        and _RANK[stage] >= _RANK["not_verified_yet"]):
                    best = Trace(sp, stage, detail, inst_id, c["source"])
    # same-name person verified at a different institution: reported, not counted
    if not best.found:
        for c in all_cands:
            if (c["inst_id"] != inst_id and _full_name_match(sp.name, c["name"])
                    and _cand_stage(con, c)[0] == "found"):
                best.elsewhere = f"{c['inst_id'] or 'unknown institution'} ({c['name']})"
                break
    if faculty_rows is not None and inst_id is not None:
        # the exported row is the ground truth for the person (re-homed or merged candidates may carry
        # an older title/institution): in the export at the seed institution -> found
        inst_name = con.execute("select name from institutions where inst_id=?", (inst_id,)).fetchone()
        hits = [r for r in faculty_rows if name_match(sp.name, r.get("name", ""))
                and (inst_name is None or _inst_key(r.get("institution", "")) == _inst_key(inst_name[0])
                     or r.get("inst_id") == inst_id)]
        if hits and not best.found:
            best = Trace(sp, "found", f"in faculty.csv: {hits[0].get('title', '')}", inst_id, "export")
        elif best.found and not hits:
            best = Trace(sp, "not_exported", best.detail, inst_id, best.via)
    return best


@dataclass
class RecallResult:
    label: str
    seed_path: str
    traces: list[Trace]

    @property
    def n(self) -> int:
        return len(self.traces)

    @property
    def n_found(self) -> int:
        return sum(t.found for t in self.traces)

    @property
    def recall(self) -> float | None:
        return self.n_found / self.n if self.n else None

    def by_stage(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for t in self.traces:
            out[t.stage] = out.get(t.stage, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: _RANK[kv[0]]))


def recall(con, seed_csv: Path | str, label: str | None = None,
           out_dir: Path | None = None) -> RecallResult:
    out_dir = Path(out_dir or paths.OUT_DIR)
    fac = _faculty_csv_names(out_dir)
    seeds = load_seed(seed_csv)
    return RecallResult(label or Path(seed_csv).stem, str(seed_csv),
                        [trace_person(con, sp, fac) for sp in seeds])


# ----------------------------------------------------------------------------- precision

SAMPLE_COLUMNS = ["sample_id", "cand_id", "confidence", "name", "institution", "title", "origin_basis",
                  "undergrad_institution", "evidence_url", "evidence_quote", "auto_quote_in_cache",
                  "judgment", "judge_notes"]
JUDGMENTS = ("correct", "incorrect", "unsure")


def final_rows(con) -> list:
    """Verified rows that qualify for faculty.csv; one per merged person when persons exist."""
    rows = con.execute("""
        select v.*, c.inst_id, i.name as inst_name from verifications v
        join candidates c using (cand_id) left join institutions i on i.inst_id = c.inst_id
        order by v.cand_id""").fetchall()
    rows = [r for r in rows if _is_final(r)]
    primaries = {r[0] for r in con.execute("select primary_cand_id from persons")}
    if primaries:
        rows = [r for r in rows if r["cand_id"] in primaries]
    return rows


def _quote_in_cache(url: str | None, quote: str | None) -> str:
    """'yes'/'no' if the crawler cache can be read, '' otherwise."""
    if not url or not quote:
        return "no"
    try:
        from ..crawler import read_text  # type: ignore[attr-defined]
    except ImportError:
        return ""
    text = read_text(url)
    if text is None:
        return "no"
    norm = lambda s: " ".join(s.split())
    return "yes" if norm(quote) in norm(text) else "no"


def precision_sample(con, n_high: int = 50, n_medium: int = 50, seed: int = 20261130,
                     out_path: Path | None = None, model_prefix: str | None = None) -> Path:
    """Draw a reproducible random sample of final High and Medium rows into a CSV for hand checking.
    An existing sample file is never overwritten (judgments may already be filled in)."""
    out_path = Path(out_path or paths.OUT_DIR / "precision_sample.csv")
    if out_path.exists():
        raise FileExistsError(f"{out_path} exists; delete it to draw a new sample")
    rows = final_rows(con)
    if model_prefix is not None:   # e.g. 'rule:' = rows decided without a model call
        rows = [r for r in rows if (r["model"] or "").startswith(model_prefix)]
    rng = random.Random(seed)
    picked = []
    for tier, n in (("High", n_high), ("Medium", n_medium)):
        pool = [r for r in rows if r["confidence"] == tier]
        picked += rng.sample(pool, min(n, len(pool)))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, SAMPLE_COLUMNS)
        w.writeheader()
        for i, r in enumerate(picked, 1):
            w.writerow({"sample_id": i, "cand_id": r["cand_id"], "confidence": r["confidence"],
                        "name": r["name"], "institution": r["inst_name"] or r["inst_id"],
                        "title": r["title"], "origin_basis": r["origin_basis"],
                        "undergrad_institution": r["undergrad_institution"],
                        "evidence_url": r["evidence_url"], "evidence_quote": r["evidence_quote"],
                        "auto_quote_in_cache": _quote_in_cache(r["evidence_url"], r["evidence_quote"]),
                        "judgment": "", "judge_notes": ""})
    return out_path


def precision_sample_csv(faculty_csv: Path | str, out_path: Path | str,
                         institutions: set[str] | None = None, n_high: int = 50, n_medium: int = 50,
                         seed: int = 20261130) -> Path:
    """Same as precision_sample, but drawn from an exported faculty.csv (optionally only rows whose
    `institution` is in `institutions`, compared by normalized name). Takes all rows of a tier when
    fewer than n exist. Never overwrites an existing sample."""
    out_path = Path(out_path)
    if out_path.exists():
        raise FileExistsError(f"{out_path} exists; delete it to draw a new sample")
    with open(faculty_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if institutions is not None:
        keys = {_inst_key(i) for i in institutions}
        rows = [r for r in rows if _inst_key(r.get("institution", "")) in keys]
    rng = random.Random(seed)
    picked = []
    for tier, n in (("High", n_high), ("Medium", n_medium)):
        pool = [r for r in rows if r.get("confidence") == tier]
        picked += rng.sample(pool, min(n, len(pool)))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, SAMPLE_COLUMNS)
        w.writeheader()
        for i, r in enumerate(picked, 1):
            w.writerow({"sample_id": i, "cand_id": "", "confidence": r.get("confidence"),
                        "name": r.get("name"), "institution": r.get("institution"),
                        "title": r.get("title"), "origin_basis": r.get("origin_basis"),
                        "undergrad_institution": r.get("undergrad_institution"),
                        "evidence_url": r.get("evidence_url"), "evidence_quote": r.get("evidence_quote"),
                        "auto_quote_in_cache": _quote_in_cache(r.get("evidence_url"), r.get("evidence_quote")),
                        "judgment": "", "judge_notes": ""})
    return out_path


@dataclass
class PrecisionResult:
    tier: str
    n_sampled: int
    n_judged: int
    n_correct: int
    n_unsure: int
    target: float

    @property
    def precision(self) -> float | None:
        denom = self.n_judged - self.n_unsure
        return self.n_correct / denom if denom else None

    @property
    def passed(self) -> bool | None:
        if self.n_judged < self.n_sampled or self.precision is None:
            return None
        return self.precision >= self.target


TARGETS = {"High": 0.95, "Medium": 0.75}


def precision_results(sample_csv: Path | str | None = None) -> list[PrecisionResult] | None:
    p = Path(sample_csv or paths.OUT_DIR / "precision_sample.csv")
    if not p.exists():
        return None
    with p.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    out = []
    for tier in ("High", "Medium"):
        tr = [r for r in rows if r["confidence"] == tier]
        judged = [r for r in tr if (r.get("judgment") or "").strip().lower() in JUDGMENTS]
        out.append(PrecisionResult(
            tier, len(tr), len(judged),
            sum(r["judgment"].strip().lower() == "correct" for r in judged),
            sum(r["judgment"].strip().lower() == "unsure" for r in judged),
            TARGETS[tier]))
    return out


# ----------------------------------------------------------------------------- report

def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def _md(s: str) -> str:
    return (s or "").replace("|", "\\|").replace("\n", " ")


def render_report(results: list[RecallResult], precision: list[PrecisionResult] | None,
                  pass_bar: dict[str, float] | None = None) -> str:
    pass_bar = pass_bar or {"owner": 0.80}
    L = [f"# Recall and precision report", "", f"Generated {now_iso()}.", ""]
    L += ["## Recall summary", "", "| Seed list | People | Found | Recall | Bar | Pass |",
          "|---|---|---|---|---|---|"]
    for r in results:
        bar = pass_bar.get(r.label)
        ok = "—" if bar is None or r.recall is None else ("yes" if r.recall >= bar else "**no**")
        L.append(f"| {r.label} | {r.n} | {r.n_found} | {_pct(r.recall)} | "
                 f"{_pct(bar) if bar else 'reported only'} | {ok} |")
    L.append("")
    for r in results:
        L += [f"## Seed list `{r.label}`", "", f"Source: `{r.seed_path}`", ""]
        if not r.n:
            L += ["_Not provided yet (placeholder)._", ""]
            continue
        L += ["Where each person stopped in the pipeline:", "", "| Stage | People |", "|---|---|"]
        L += [f"| {STAGE_LABEL[s]} | {n} |" for s, n in r.by_stage().items()]
        L += ["", "### Missed people", ""]
        missed = [t for t in r.traces if not t.found]
        if missed:
            L += ["| Name | Institution | Why missed | Detail |", "|---|---|---|---|"]
            for t in missed:
                det = t.detail + (f"; similar name verified at {t.elsewhere}" if t.elsewhere else "")
                L.append(f"| {_md(t.person.name)} | {_md(t.person.institution)} | "
                         f"{STAGE_LABEL[t.stage]} | {_md(det)} |")
        else:
            L.append("_None._")
        L += ["", "### Found", ""]
        found = [t for t in r.traces if t.found]
        L += [", ".join(f"{t.person.name} ({t.via})" for t in found) or "_None._", ""]
    L += ["## Precision (criterion 14)", ""]
    if precision is None:
        L += ["_No sample drawn yet (`bdfc eval precision-sample`)._", ""]
    else:
        L += ["| Tier | Sampled | Judged | Correct | Unsure | Precision | Target | Pass |",
              "|---|---|---|---|---|---|---|---|"]
        for p in precision:
            ok = {None: "pending", True: "yes", False: "**no**"}[p.passed]
            L.append(f"| {p.tier} | {p.n_sampled} | {p.n_judged} | {p.n_correct} | {p.n_unsure} | "
                     f"{_pct(p.precision)} | {_pct(p.target)} | {ok} |")
        L += ["", "Precision = correct / (judged − unsure).", ""]
    return "\n".join(L)


def write_report(results: list[RecallResult], precision: list[PrecisionResult] | None = None,
                 out_path: Path | None = None) -> Path:
    out_path = Path(out_path or paths.OUT_DIR / "recall_report.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_report(results, precision), encoding="utf-8")
    return out_path


def run_all(con, out_dir: Path | None = None, seeds: dict[str, Path] | None = None) -> Path:
    """Score every seed list and write recall_report.md (CLI: `bdfc eval recall`)."""
    out_dir = Path(out_dir or paths.OUT_DIR)
    seeds = seeds or {"owner": paths.SEED_DIR / "owner.csv", "self": paths.SEED_DIR / "self.csv"}
    results = [recall(con, p, label, out_dir) for label, p in seeds.items()]
    return write_report(results, precision_results(out_dir / "precision_sample.csv"),
                        out_dir / "recall_report.md")
