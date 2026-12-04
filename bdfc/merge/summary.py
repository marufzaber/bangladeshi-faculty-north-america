"""data/out/summary.md (SPEC criteria 2, 3, 11, 17, 19a, 19c, 20)."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path

from .. import paths

TIERS = ["R1", "R2", "US-other", "U15", "CA-other"]
STATUSES = ["done", "no_directory_found", "blocked", "failed", "in_progress", "pending"]
BLOCKED = ("linkedin.com", "facebook.com", "x.com", "twitter.com", "instagram.com", "scholar.google.com")


def _table(head: list[str], rows: list[list]) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return out + [""]


def _counts(title: str, c: Counter, order: list[str] | None = None, keep_zero: tuple = ()) -> list[str]:
    keys = order or sorted(c)
    keys = [k for k in keys if c.get(k) or k in keep_zero] + [k for k in sorted(c) if k not in keys]
    return [f"### {title}", ""] + _table([title.split(" by ")[-1], "count"],
                                         [[k or "(blank)", c[k]] for k in keys] + [["**total**", sum(c.values())]])


def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.1f}%" if b else "n/a"


def _column_coverage(faculty: list[dict]) -> list[str]:
    """Fill rate of every faculty.csv column; for the columns the no-AI enrichment fills, also the rate before it
    (verifier + listing values only)."""
    from .enrich import ENRICHED
    from .export import FACULTY_COLS
    n = len(faculty)
    rows = []
    for c in FACULTY_COLS:
        after = sum(1 for r in faculty if str(r.get(c, "")).strip())
        before = sum(1 for r in faculty if c in r.get("_pre", ())) if c in ENRICHED else after
        rows.append([c, f"{before} ({_pct(before, n)})", f"{after} ({_pct(after, n)})", after - before])
    return ["### Column coverage (faculty.csv)", "",
            "Rows with a non-empty value. `before` = verifier and directory values only; `after` adds the no-AI "
            "enrichment (stored ORCID / Wikidata / candidate URLs and degree lines on cached profile and CV pages). "
            "Columns outside the enrichment have the same before and after.", ""] \
        + _table(["column", "before", "after", "gained"], rows)


def _scan_log(f: Path) -> tuple[int, int]:
    total = bad = 0
    with open(f, encoding="utf-8") as fh:
        for line in fh:
            try:
                url = json.loads(line).get("url", "")
            except ValueError:
                continue
            total += 1
            host = url.split("/")[2].lower() if "://" in url else ""
            host = host.split(":")[0].removeprefix("www.")
            if any(host == b or host.endswith("." + b) for b in BLOCKED):
                bad += 1
    return total, bad


def _blocked_requests() -> tuple[int, int]:
    """(requests in the crawler log, of which to blocked domains). Criterion 11. The daily logs are append-only, so
    each file's counts are cached by (size, mtime): only the file still being written is re-read (the whole log is
    ~330 MB and a full re-read took ~2 min on a busy disk)."""
    d = paths.CACHE_DIR / "logs"
    side = d / "blocked_counts.cache.json"
    try:
        cache = json.loads(side.read_text())
    except (OSError, ValueError):
        cache = {}
    total = bad = 0
    for f in sorted(d.glob("requests-*.jsonl")) if d.exists() else []:
        stt = f.stat()
        key = [stt.st_size, int(stt.st_mtime)]
        c = cache.get(f.name)
        if not c or c["key"] != key:
            c = cache[f.name] = {"key": key, "counts": list(_scan_log(f))}
        total += c["counts"][0]
        bad += c["counts"][1]
    try:
        side.write_text(json.dumps(cache))
    except OSError:
        pass
    return total, bad


PAGE_STATS: dict[int, dict] = {}   # id(connection) -> stats gathered by the export's pages pass (consumed once)


def _mark(msg: str) -> None:
    try:
        from .export import phase
        phase("summary: " + msg)
    except ImportError:   # pragma: no cover
        pass


def _page_stats(con: sqlite3.Connection, on_row=None) -> dict:
    """Every pages/scanned statistic of the summary from ONE sequential pass over each table (the per-statistic SQL
    GROUP BYs and the scanned-pages join re-read the 800k-row table five times and probed it ~500k times by URL:
    ~8 min on a busy disk). Counts equal the SQL they replace."""
    scanned: set[int] = set()
    hit: set[int] = set()
    for url, n in con.execute("SELECT url, n_hits FROM scanned"):
        h = hash(url)
        scanned.add(h)
        if n is not None and n > 0:
            hit.add(h)
    ok, allrows, scan_c, hit_c = Counter(), Counter(), Counter(), Counter()
    robots = bad_pages = 0
    for url, ptype, status, domain, fetched in con.execute(
            "SELECT url, page_type, status, domain, fetched_at FROM pages"):
        if on_row:
            on_row(url, ptype, fetched)
        allrows[ptype] += 1
        if status == "ok":
            ok[ptype] += 1
        elif status == "robots_disallowed":
            robots += 1
        h = hash(url)
        if h in scanned:
            scan_c[ptype] += 1
            if h in hit:
                hit_c[ptype] += 1
        dm = (domain or "").lower()
        if any(dm == b or dm.endswith("." + b) for b in BLOCKED):
            bad_pages += 1
    return {"pt": ok, "st": allrows, "scanned": scan_c, "hit_pages": hit_c, "robots": robots, "bad_pages": bad_pages}


def write_summary(con: sqlite3.Connection, path: Path, faculty: list[dict], stats: dict, snapshot: str) -> str:
    q = lambda sql, *a: con.execute(sql, a).fetchall()  # noqa: E731
    tier_of = {r["inst_id"]: r["tier"] for r in q("SELECT inst_id, tier FROM institutions")}
    L = [f"# BD-origin faculty census: summary", "", f"Snapshot date: **{snapshot}**", "",
         "> The data names identifiable people next to an inferred origin. Do not share it publicly "
         "without an opt-out and corrections process (SPEC §3).", "",
         f"- faculty.csv: **{stats['faculty']}** people",
         f"- candidates_unconfirmed.csv: **{stats['unconfirmed']}** people",
         f"- persons after dedupe (all verified candidates): {stats['persons']}", ""]

    # ---- criterion 20: totals
    L += ["## Totals (faculty.csv)", ""]
    L += _counts("Faculty by role_type", Counter(r["role_type"] for r in faculty))
    L += _counts("Faculty by country", Counter(r["country"] for r in faculty), ["US", "CA"])
    L += _counts("Faculty by confidence", Counter(r["confidence"] for r in faculty), ["High", "Medium"])
    L += _counts("Faculty by tier", Counter(tier_of.get(r.get("_inst_id"), "") for r in faculty), TIERS)
    L += _counts("Faculty by origin_basis", Counter(r["origin_basis"] for r in faculty),
                 ["bd_undergrad", "bd_masters", "born_raised_bd", "both", "indirect"])
    from .fields import FIELDS
    L += _counts("Faculty by field", Counter(r.get("field", "") for r in faculty), list(FIELDS))
    L += _column_coverage(faculty)
    if stats.get("unconfirmed_reasons"):
        reasons = Counter(stats["unconfirmed_reasons"])
        L += _counts("Unconfirmed by reason", reasons, sorted(reasons, key=lambda k: -reasons[k]),
                     keep_zero=("news_only", "catalog_only"))
        if stats.get("abbrev_only_removed"):
            L += [f"{stats['abbrev_only_removed']} abbreviation-only keyword candidates (e.g. 'KU' on a Kansas page) "
                  "were closed by rule and are left out of candidates_unconfirmed.csv: they were never Bangladesh "
                  "candidates.", ""]
        if stats.get("faculty_namesakes_dropped"):
            L += [f"{stats['faculty_namesakes_dropped']} unconfirmed records are left out because their name matches a "
                  "faculty.csv person at the same institution (an unmerged record of the same person, or a namesake).", ""]
        L += ["`news_only` = rests only on a news/announcement page; `catalog_only` = only on a course-catalog roster; "
              "both need a directory/profile listing or a current ORCID faculty entry to count.", ""]

    if stats.get("failed_sites"):
        L += ["## Sites we could not crawl", "", stats["failed_sites"], ""]
    if stats.get("dropped"):
        d = stats["dropped"]
        L += [f"## WARNING: faculty.csv shrank {stats['previous_faculty']} -> {stats['faculty']}", "",
              f"{len(d)} rows of the previous export are gone (limit {2}%). State of each in the DB:", ""]
        L += [f"- {x['name']} ({x['institution']}): {x['state']}" for x in d[:300]] + [""]

    # ---- criteria 1-2: coverage
    L += ["## Crawl coverage (criteria 1-2)", ""]
    by = {(t, s): n for t, s, n in q("SELECT tier, crawl_status, count(*) FROM institutions GROUP BY 1, 2")}
    tiers = [t for t in TIERS if any(k[0] == t for k in by)] + sorted({k[0] for k in by} - set(TIERS))
    rows = []
    for t in tiers:
        tot = sum(n for (tt, _), n in by.items() if tt == t)
        rows.append([t] + [by.get((t, s), 0) for s in STATUSES] + [tot, _pct(by.get((t, "done"), 0), tot)])
    L += _table(["tier", *STATUSES, "total", "done rate"], rows)
    for label, group in (("R1 + R2", ("R1", "R2")), ("U15", ("U15",))):
        tot = sum(n for (t, _), n in by.items() if t in group)
        done = sum(n for (t, s), n in by.items() if t in group and s == "done")
        ok = tot and done / tot >= 0.9
        L.append(f"- {label}: {done}/{tot} done = {_pct(done, tot)} (target ≥ 90%: **{'PASS' if ok else 'FAIL'}**)")
    L.append("")
    reasons = q("SELECT crawl_status, status_reason, count(*) FROM institutions WHERE crawl_status IN "
                "('blocked','failed') GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20")
    if reasons:
        L += ["Top blocked/failed reasons:", ""] + _table(["status", "reason", "count"], [list(r) for r in reasons])

    # ---- criterion 3: medical schools
    med = q("""SELECT i.crawl_status, count(*) AS n,
                      sum(EXISTS(SELECT 1 FROM directories d WHERE d.inst_id=i.inst_id AND d.is_med=1)) AS med_dirs,
                      sum(EXISTS(SELECT 1 FROM directories d WHERE d.inst_id=i.inst_id AND d.is_med=1
                                 AND d.status='done')) AS med_done
               FROM institutions i WHERE has_med_school=1 GROUP BY 1""")
    L += ["## Medical schools (criterion 3)", ""]
    L += _table(["institution crawl_status", "institutions", "with med directory", "med directory done"],
                [[r[0], r[1], r[2] or 0, r[3] or 0] for r in med])

    # ---- criteria 19a / 19c: pages and AI calls
    ps = PAGE_STATS.pop(id(con), None) or _page_stats(con)
    _mark("page statistics")
    pt, st, scanned, hit_pages, robots = ps["pt"], ps["st"], ps["scanned"], ps["hit_pages"], ps["robots"]
    ai_calls = q("SELECT count(*) FROM verifications WHERE model != 'none'")[0][0]
    cands = dict(q("SELECT source, count(*) FROM candidates GROUP BY 1"))
    L += ["## Pages, keyword scan and AI calls (criteria 19a, 19c)", ""]
    L += _table(["page_type", "fetched ok", "all rows", "scanned", "with keyword hit"],
                [[t, pt.get(t, 0), st.get(t, 0), scanned.get(t, 0), hit_pages.get(t, 0)]
                 for t in ("directory", "profile", "cv", "homepage")])
    L += [f"- **AI calls: {ai_calls}** vs **profiles scanned: {scanned.get('profile', 0)}** "
          f"(+ {scanned.get('cv', 0)} CVs, {scanned.get('homepage', 0)} homepages)",
          "- Candidates by source: " + (", ".join(f"{k} {v}" for k, v in sorted(cands.items())) or "none"),
          f"- Pages logged robots_disallowed: {robots}", ""]

    # ---- criterion 11 / 17
    total_req, bad_req = _blocked_requests()
    _mark("request log")
    bad_pages = ps["bad_pages"]
    li = sum(1 for r in faculty if r["linkedin_url"])
    pauses = dict(q("SELECT event, count(*) FROM throttle_log GROUP BY 1"))
    L += ["## Operations (criteria 11, 17)", "",
          f"- Requests in crawler log: {total_req}; to linkedin/facebook/x/twitter/instagram/scholar.google: "
          f"**{bad_req}**; pages rows on those domains: **{bad_pages}**",
          f"- faculty.csv rows with a LinkedIn URL (recorded from public pages, never fetched): {li}",
          f"- Throttle pauses: {pauses.get('pause', 0)}, resumes: {pauses.get('resume', 0)}", ""]

    _mark("operations")
    # ---- criterion 19a: profiles per institution
    per = q("""SELECT i.name, i.tier, i.crawl_status,
                      (SELECT count(*) FROM pages p WHERE p.inst_id=i.inst_id AND p.page_type='profile'
                       AND p.status='ok') AS profiles
               FROM institutions i WHERE i.crawl_status != 'pending' ORDER BY i.name""")
    L += ["## Profiles fetched per institution (criterion 19a)", "",
          f"Total profiles fetched: **{pt.get('profile', 0)}** across {len(per)} attempted institutions.", ""]
    L += _table(["institution", "tier", "crawl_status", "profiles fetched"], [list(r) for r in per])
    text = "\n".join(L)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text
