"""Build the `institutions` table and data/ref/institutions.csv; assign phase-3 shards."""
from __future__ import annotations

import csv
import json
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from .. import paths
from ..db import tx
from ..util import now_iso
from . import canada, ipeds, ror, sources

SHARDS = tuple(range(2, 8))
MED_WEIGHT = 3
DATA_COLS = ["name", "country", "state_prov", "city", "tier", "carnegie", "has_med_school",
             "primary_domain", "extra_domains", "est_faculty"]
OPTIONAL_COLS = ["homepage_url", "source", "ror"]  # written only if schema has them


def csv_path() -> Path:
    return paths.REF_DIR / "institutions.csv"


def load_rows() -> list[dict]:
    """Download (once) and parse all sources -> list of institution dicts (not yet in the DB)."""
    hd = sources.ipeds_csv(f"HD{sources.HD_YEAR}")
    comp = sources.ipeds_csv(f"C{sources.C_YEAR}_A")
    sis = sources.ipeds_csv(f"S{sources.SIS_YEAR}_SIS")
    us_src = (f"IPEDS HD{sources.HD_YEAR}; tier=Carnegie 2025 research designation; "
              f"has_med_school=MD/DO program in IPEDS Completions C{sources.C_YEAR}_A; "
              f"est_faculty=FT instructional staff S{sources.SIS_YEAR}_SIS")
    html = sources.univcan_html()
    ca_src = (f"Universities Canada members page ({date.fromtimestamp(html.stat().st_mtime).isoformat()}); "
              "tier=U15 membership; has_med_school=AFMC faculty of medicine (+TMU, SFU)")
    rows = ipeds.load_us(hd, comp, sis, us_src) + canada.load_ca(html, ca_src)
    add_ror(rows, sources.ror_csv())
    return rows


def add_ror(rows: list[dict], ror_csv: Path) -> dict[str, int]:
    """Set row['ror'] (https://ror.org/...) where matched; append the match method to row['source']."""
    hits = ror.match(rows, ror.load_ror(ror_csv))
    for r in rows:
        rid, method = hits.get(r["inst_id"], (None, None))
        r["ror"] = rid
        if rid:
            r["source"] = f"{r['source']}; ror={ror_csv.name.split('-ror-data')[0]} by {method}"
    return dict(Counter(m for _, m in hits.values()))


def _cols(con) -> set[str]:
    return {r[1] for r in con.execute("PRAGMA table_info(institutions)")}


def upsert(con: sqlite3.Connection, rows: list[dict]) -> int:
    """Insert/refresh rows; keeps shard and crawl_status/status_reason of existing rows."""
    cols = DATA_COLS + [c for c in OPTIONAL_COLS if c in _cols(con)]
    names = ["inst_id", *cols, "updated_at"]
    sql = (f"INSERT INTO institutions ({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) "
           f"ON CONFLICT(inst_id) DO UPDATE SET " + ", ".join(f"{c}=excluded.{c}" for c in names[1:]))
    ts = now_iso()
    with tx(con):
        for r in rows:
            vals = [r["inst_id"]] + [json.dumps(r[c]) if c == "extra_domains" else r.get(c) for c in cols] + [ts]
            con.execute(sql, vals)
    return len(rows)


def write_csv(con: sqlite3.Connection, path: Path | None = None) -> Path:
    path = Path(path or csv_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    cur = con.execute("SELECT * FROM institutions ORDER BY country DESC, inst_id")
    header = [d[0] for d in cur.description]
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for row in cur:
            w.writerow(["" if v is None else v for v in row])
    return path


def build(con: sqlite3.Connection, csv_out: Path | None = None, rows: list[dict] | None = None) -> int:
    """Fill `institutions` from IPEDS + Universities Canada and write the CSV. Returns row count."""
    rows = load_rows() if rows is None else rows
    ids = [r["inst_id"] for r in rows]
    dup = [i for i, n in Counter(ids).items() if n > 1]
    if dup:
        raise ValueError(f"duplicate inst_id: {dup[:5]}")
    missing = [r["inst_id"] for r in rows if not r["primary_domain"]]
    if missing:
        raise ValueError(f"institutions without a domain: {missing[:5]}")
    n = upsert(con, rows)
    write_csv(con, csv_out)
    return n


# ---------------------------------------------------------------------------------- shards

def _weights(rows) -> dict[str, float]:
    """Crawl-effort weight per institution: est_faculty (or its tier's stand-in median) x3 for med schools."""
    by_tier = defaultdict(list)
    for r in rows:
        if r["est_faculty"]:
            by_tier[r["tier"]].append(r["est_faculty"])
    med = {t: statistics.median(v) for t, v in by_tier.items()}
    overall = statistics.median([x for v in by_tier.values() for x in v]) if by_tier else 50
    stand_in = {"U15": med.get("R1"), "CA-other": med.get("US-other")}
    out = {}
    for r in rows:
        base = r["est_faculty"] or med.get(r["tier"]) or stand_in.get(r["tier"]) or overall
        out[r["inst_id"]] = max(1.0, float(base)) * (MED_WEIGHT if r["has_med_school"] else 1)
    return out


def plan_shards(rows: list[dict], shards=SHARDS) -> dict[str, int]:
    """Balanced, tier-mixed, deterministic assignment.

    Institutions sharing a primary_domain move as one unit (same shard), so one worker owns a domain.
    Units go biggest-first; each goes to the least-loaded shard among those holding the fewest units of
    its tier (+1 slack), so every shard gets a fair share of each tier and loads stay close.
    """
    w = _weights(rows)
    units: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        units[r["primary_domain"] or r["inst_id"]].append(r)
    order = []
    for members in units.values():
        lead = max(members, key=lambda r: (w[r["inst_id"]], r["inst_id"]))
        order.append((sum(w[r["inst_id"]] for r in members), lead["tier"], min(r["inst_id"] for r in members), members))
    order.sort(key=lambda t: (-t[0], t[2]))
    load = {s: 0.0 for s in shards}
    tier_n = {s: Counter() for s in shards}
    out = {}
    for weight, tier, _, members in order:
        least = min(tier_n[s][tier] for s in shards)
        cand = [s for s in shards if tier_n[s][tier] <= least + 1]
        s = min(cand, key=lambda s: (load[s], s))
        load[s] += weight
        tier_n[s][tier] += 1
        for r in members:
            out[r["inst_id"]] = s
    return out


def assign_shards(con: sqlite3.Connection, csv_out: Path | None = None) -> dict[int, dict]:
    rows = [dict(r) for r in con.execute(
        "SELECT inst_id, tier, est_faculty, has_med_school, primary_domain FROM institutions")]
    plan = plan_shards(rows)
    with tx(con):
        con.executemany("UPDATE institutions SET shard=? WHERE inst_id=?", [(s, i) for i, s in plan.items()])
    write_csv(con, csv_out)
    return shard_summary(con)


def shard_summary(con) -> dict[int, dict]:
    rows = [dict(r) for r in con.execute(
        "SELECT inst_id, tier, est_faculty, has_med_school, primary_domain, shard FROM institutions")]
    w = _weights(rows)
    out: dict[int, dict] = {}
    for r in rows:
        d = out.setdefault(r["shard"], {"n": 0, "weight": 0.0, "med": 0, "tiers": Counter()})
        d["n"] += 1
        d["weight"] += w[r["inst_id"]]
        d["med"] += r["has_med_school"]
        d["tiers"][r["tier"]] += 1
    return out


def summary(con) -> str:
    has_ror = "ror" in _cols(con)
    lines = ["tier       n  med  no_domain  no_est_faculty" + ("  ror" if has_ror else "")]
    for t, n, med, nod, noe, nror in con.execute(
            "SELECT tier, COUNT(*), SUM(has_med_school), SUM(primary_domain=''), SUM(est_faculty IS NULL), "
            + ("SUM(ror IS NOT NULL) " if has_ror else "0 ") + "FROM institutions GROUP BY tier ORDER BY tier"):
        lines.append(f"{t:<9}{n:>5}{med:>5}{nod:>11}{noe:>16}" + (f"{nror:>5}" if has_ror else ""))
    tot = con.execute("SELECT COUNT(*), SUM(country='US'), SUM(country='CA') FROM institutions").fetchone()
    lines.append(f"total {tot[0]} (US {tot[1]}, CA {tot[2]})")
    return "\n".join(lines)


def write_shards_md(con: sqlite3.Connection, path: Path | None = None) -> Path:
    """data/ref/shards.md: per shard, counts by tier, med schools, weight, and its R1/R2/U15 list."""
    path = Path(path or paths.REF_DIR / "shards.md")
    summ = shard_summary(con)
    lines = ["# Phase-3 shards", "",
             "Generated by `bdfc institutions shards` from `institutions.csv`. Shard N = Agent N. "
             "Weight = est. full-time faculty (tier median if unknown), x3 for medical schools. "
             "Institutions sharing a primary_domain are always in the same shard.", "",
             "| Shard | Institutions | R1 | R2 | U15 | US-other | CA-other | Med schools | Weight |",
             "|---|---|---|---|---|---|---|---|---|"]
    for s, d in sorted(summ.items(), key=lambda kv: (kv[0] is None, kv[0])):
        t = d["tiers"]
        lines.append(f"| {s} | {d['n']} | {t['R1']} | {t['R2']} | {t['U15']} | {t['US-other']} | "
                     f"{t['CA-other']} | {d['med']} | {d['weight']:,.0f} |")
    for s in sorted(k for k in summ if k is not None):
        lines += ["", f"## Shard {s} (Agent {s})"]
        for tier in ("R1", "U15", "R2"):
            rows = con.execute("SELECT name, state_prov, has_med_school FROM institutions "
                               "WHERE shard=? AND tier=? ORDER BY name", (s, tier)).fetchall()
            if rows:
                names = "; ".join(f"{n} ({sp}){' [med]' if m else ''}" for n, sp, m in rows)
                lines += ["", f"**{tier} ({len(rows)}):** {names}"]
    lines += ["", "US-other and CA-other members: filter `institutions.csv` by `shard`.", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
