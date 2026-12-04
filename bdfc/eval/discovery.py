"""Turn seed names that are new to us into pipeline leads.

batch(): names in diaspora.csv / search_leads.csv whose institution resolves and that match no candidate there
         -> data/work/eval/discovery_batch.csv (input for the OpenAlex name lookup, Agent 4).
match_listings(): batch names with an exact normalized full-name match in a directory listing at the same
         institution -> keyword candidate (listing's profile URL) with source_note {discovery, source_url}.
Names are leads, never evidence: the verifier decides from the fetched page."""
from __future__ import annotations

import csv
import sys
from pathlib import Path

from .. import paths
from . import score

SOURCES = (("diaspora.csv", "diaspora", "source_url"), ("search_leads.csv", "search_lead", "result_url"))
COLS = ["name", "institution", "inst_id", "discovery", "source_url"]


def default_batch() -> Path:
    return paths.HOME / "data" / "work" / "eval" / "discovery_batch.csv"


def batch(con, out: Path | None = None, seed_dir: Path | None = None) -> tuple[list[dict], dict]:
    seed_dir = Path(seed_dir or paths.SEED_DIR)
    idx = score._candidate_index(con)
    rows, stat = [], {}
    for fname, disc, urlcol in SOURCES:
        p = seed_dir / fname
        n = known = unres = 0
        for r in (csv.DictReader(p.open(encoding="utf-8")) if p.exists() else []):
            n += 1
            iid = score.resolve_institution(con, r["institution"], r.get("inst_id") or None, None)
            if not iid:
                unres += 1
            elif any(c["inst_id"] == iid and score.name_match(r["name"], c["name"]) for c in idx.lookup(r["name"])):
                known += 1
            else:
                rows.append({"name": r["name"], "institution": r["institution"], "inst_id": iid,
                             "discovery": disc, "source_url": r.get(urlcol, "")})
        stat[disc] = {"seeds": n, "known": known, "unresolved": unres}
    out = Path(out or default_batch())
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, COLS)
        w.writeheader()
        w.writerows(rows)
    return rows, stat


def match_listings(con, rows: list[dict], apply: bool = False) -> dict:
    from ..directories.profiles import add_candidate
    hits = nolink = new = 0
    matches = []
    for r in rows:
        want = score.name_tokens(r["name"])
        if len(want) < 2:
            continue
        for l in score._listing_index(con, r["inst_id"]).lookup(r["name"]):
            if score.name_tokens(l["name"]) != want:
                continue
            hits += 1
            url = l["profile_url"]
            if not url or "email/decode" in url:
                nolink += 1
                continue
            matches.append((r["name"], r["inst_id"], url))
            if apply:
                new += add_candidate(con, l["listing_id"], l["name"], r["inst_id"], [url],
                                     {"discovery": r["discovery"], "source_url": r["source_url"]})
    if apply:
        con.commit()
    return {"batch": len(rows), "listing_matches": hits, "no_profile_url": nolink,
            "new_candidates": new if apply else None, "matches": matches}


def read_batch(path: Path) -> list[dict]:
    with Path(path).open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def main(args) -> None:
    from .. import db
    con = db.connect()
    if args.eval_cmd == "discovery-batch":
        rows, stat = batch(con, args.out)
        print(stat, "batch rows:", len(rows), "->", args.out or default_batch())
    else:
        res = match_listings(con, read_batch(args.batch or default_batch()), apply=args.apply)
        for m in res.pop("matches"):
            print(*m, sep=" | ", file=sys.stderr)
        print(res)
