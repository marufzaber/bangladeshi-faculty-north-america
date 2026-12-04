"""extract(con, inst_id) -> int : parse every pending directory (with pagination / A–Z pages) into
`listings`, classifying titles. Directory pages come from the crawler cache when discovery already
fetched them, so nothing is fetched twice."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from lxml import etree

from . import adapters, net, parse
from .discover import STUDENT_DIR, in_scope, load_inst
from .titles import _RANK, classify_title

MAX_PAGES_PER_DIR = 300
_JS_HINT = re.compile(r"(id=\"(root|app|__next)\"|ng-app|data-reactroot|__NUXT__|window\.__INITIAL_STATE__|"
                      r"enable javascript|requires javascript)", re.I)


def _looks_js(html: str) -> bool:
    return bool(_JS_HINT.search(html or "")) and len(re.sub(r"<[^>]+>", "", html or "")) < 20000


def _match_by_name(con, inst_id: str, name: str):
    """The institution's listing that is this person by the shared name matcher with truncated given names
    accepted (prefix_min=3: catalog "Naima Shifa" ~ directory "Nai Shifa"), or None if none or ambiguous."""
    from bdfc.scholarly.names import name_parts, same_person_name

    parts = name_parts(name)
    if not parts or not parts[1]:
        return None
    rows = [r for r in con.execute(
        "SELECT listing_id, title_class, name, profile_url FROM listings WHERE inst_id=? AND name LIKE ? "
        "ORDER BY profile_url IS NULL, listing_id", (inst_id, f"%{parts[1]}%")).fetchall()
        if same_person_name(r["name"], name, prefix_min=3)]
    if len({r["name"] for r in rows}) != 1:
        return None
    return rows[0]


def _upsert(con, inst_id: str, e: parse.Entry, dir_url: str, unit: str | None, *, by_name: bool = False) -> int:
    """Insert or update the listing for entry `e`. by_name (course catalogs): an entry not found by exact
    name + profile URL attaches to the same person's existing listing (see _match_by_name), and its
    education line is keyword-scanned for that listing."""
    ctx = e.context if e.context and not parse.looks_like_name(e.context) else None
    title, _edu = parse.split_title(e.title, e.name)   # education stays in the page text (block scan)
    cls = classify_title(title, ctx)
    dept = parse.clean_department(e.department) or parse.clean_department(unit)
    title = (title or None) and title[:500]
    if e.profile_url is None:
        row = con.execute("SELECT listing_id, title_class FROM listings WHERE inst_id=? AND name=? AND profile_url IS NULL",
                          (inst_id, e.name)).fetchone()
    else:
        row = con.execute("SELECT listing_id, title_class FROM listings WHERE inst_id=? AND name=? AND profile_url=?",
                          (inst_id, e.name, e.profile_url)).fetchone()
    if row is None and by_name:
        m = _match_by_name(con, inst_id, e.name)
        if m is not None:
            edu = e.education or _edu
            if edu and m["title_class"] != "excluded":
                if e.education:
                    con.execute("UPDATE listings SET has_degree_info=1 WHERE listing_id=?", (m["listing_id"],))
                scan_line(con, m["listing_id"], max(m["name"], e.name, key=len), inst_id,
                          " ".join(x for x in (e.name, e.title, e.department, e.education) if x), dir_url)
            row = m
    if row is None:
        cur = con.execute(
            "INSERT INTO listings(inst_id,name,title,department,profile_url,dir_url,title_class) VALUES (?,?,?,?,?,?,?)",
            (inst_id, e.name, title, dept, e.profile_url, dir_url, cls))
        edu = e.education or _edu
        if edu and cls != "excluded":
            if e.education:
                con.execute("UPDATE listings SET has_degree_info=1 WHERE listing_id=?", (cur.lastrowid,))
            scan_line(con, cur.lastrowid, e.name, inst_id,
                      " ".join(x for x in (e.name, e.title, e.department, e.education) if x), dir_url)
        return 1
    if _RANK[cls] > _RANK[row["title_class"]]:  # a better-informed sighting wins (e.g. 'Professor' over no title)
        con.execute("UPDATE listings SET title=?, title_class=?, department=COALESCE(department, ?) WHERE listing_id=?",
                    (title, cls, dept, row["listing_id"]))
    return 0


def extract_directory(con, inst, d, ad=None, *, force_render: bool = False) -> tuple[int, str]:
    """Returns (#new listings, directory status). With rendering deferred (net.set_no_render), a directory
    that needs Chrome gets status 'needs_render' instead (see crawl.render_pass)."""
    if STUDENT_DIR.search(urlsplit(d["dir_url"]).path):
        return 0, "student_directory"   # a graduate-student roster is not a faculty directory
    render = force_render or bool(getattr(ad, "RENDER", False))
    if render and net.render_deferred():
        return 0, "needs_render"
    js_suspect = False
    parse_fn = getattr(ad, "parse", None) or parse.parse_listing
    more_fn = getattr(ad, "more_pages", None) or parse.more_pages
    queue, seen = [d["dir_url"]], {d["dir_url"]}
    n_new = n_entries = n_ok_pages = 0
    status = "empty"
    while queue and len(seen) <= MAX_PAGES_PER_DIR:
        url = queue.pop(0)
        p = net.get(url, "directory", inst.inst_id, render=render)
        if net.tripped(p) and url == d["dir_url"]:
            return 0, "pending"   # host circuit breaker: retried after release_tripped
        if p.status == "robots_disallowed":
            if url == d["dir_url"]:
                return 0, "robots_disallowed"
            continue
        if not p.ok or (not p.html and not url.lower().endswith(".pdf")) or net.wall_reason(p):
            if url == d["dir_url"]:
                return 0, "failed"
            continue
        n_ok_pages += 1
        if d["discovered_by"] == "catalog" or url.lower().endswith(".pdf"):
            entries = parse.parse_catalog_text(net.read_text(url) or "")
            n_entries += len(entries)
            for e in entries:
                n_new += _upsert(con, inst.inst_id, e, d["dir_url"], d["unit"], by_name=True)
            continue
        try:
            entries = parse_fn(p.html, p.final_url)
            if not entries and parse_fn is not parse.parse_listing:   # adapter parser: other pages of the site
                entries = parse.parse_listing(p.html, p.final_url)
            if not entries and not render and url == d["dir_url"] and _looks_js(p.html) and net.may_render(p):
                if net.render_deferred():
                    js_suspect = True
                else:
                    p2 = net.get(url, "directory", inst.inst_id, render=True)
                    if p2.ok and p2.html:
                        p, entries = p2, parse_fn(p2.html, p2.final_url)
            more = more_fn(p.html, p.final_url)
        except (etree.LxmlError, ValueError, RecursionError):
            continue
        n_entries += len(entries)
        for e in entries:
            if e.profile_url and not in_scope(inst, e.profile_url):
                # external profile (lab site, other host): keep the person, profile fetched later if allowed
                pass
            n_new += _upsert(con, inst.inst_id, e, d["dir_url"], d["unit"])
        for m in more:
            if m not in seen and in_scope(inst, m):
                seen.add(m)
                queue.append(m)
    if n_entries:
        status = "done"
    elif js_suspect:
        status = "needs_render"
    return n_new, status


def extract(con, inst_id: str, *, redo: bool = False) -> int:
    inst = load_inst(con, inst_id)
    ad = adapters.get(inst_id)
    q = "SELECT * FROM directories WHERE inst_id=?" + ("" if redo else " AND status='pending'")
    total = 0
    from .titles import dept_rank

    dirs = sorted(con.execute(q, (inst_id,)).fetchall(), key=lambda d: dept_rank(d["dir_url"], d["unit"]))
    for d in dirs:
        n, status = extract_directory(con, inst, d, ad)
        con.execute("UPDATE directories SET status=? WHERE dir_url=?", (status, d["dir_url"]))
        total += n
    from .profiles import attach_block_text
    attach_block_text(con, inst_id)   # verbatim page text for line-hit candidates (all of the page's people known now)
    return total


def normalize_fields(con, inst_id: str) -> int:
    """Apply split_title / clean_department to listings stored before those rules existed.
    The raw line's education part is dropped from `title` (it stays in the cached directory text)."""
    n = 0
    for r in con.execute("SELECT listing_id, name, title, department, title_class FROM listings WHERE inst_id=?",
                         (inst_id,)).fetchall():
        t, _ = parse.split_title(r["title"], r["name"])
        d = parse.clean_department(r["department"])
        if t != r["title"] or d != r["department"]:
            cls = r["title_class"]
            if t and t != r["title"]:
                c2 = classify_title(t)
                if c2 != "unknown":
                    cls = c2
            con.execute("UPDATE listings SET title=?, department=?, title_class=? WHERE listing_id=?",
                        (t, d, cls, r["listing_id"]))
            n += 1
    return n


def scan_line(con, listing_id: int, name: str, inst_id: str, line: str, dir_url: str | None) -> int:
    """Keyword-scan a listing's own raw line (name; title; education ...) and queue a candidate on a hit."""
    from .profiles import _kw, add_candidate

    if not line or not _kw().scan(line):
        return 0
    return add_candidate(con, listing_id, name, inst_id, [dir_url] if dir_url else [],
                         {"listing_line": line[:1500], "page": dir_url})


def scan_stored_lines(con, inst_id: str) -> int:
    """scan_line over listings whose stored title still holds a raw catalog line (stored before split_title)."""
    n = 0
    for r in con.execute("SELECT listing_id, name, title, department, dir_url, title_class FROM listings "
                         "WHERE inst_id=? AND title_class!='excluded' AND title IS NOT NULL", (inst_id,)).fetchall():
        if parse.split_title(r["title"], r["name"])[1]:
            n += scan_line(con, r["listing_id"], r["name"], inst_id,
                           " ".join(x for x in (r["name"], r["title"], r["department"]) if x), r["dir_url"])
    return n


def _truncation_of(short: str, full: str) -> bool:
    """`short` is `full` with given-name tokens cut short ("Nai Shifa" of "Naima Shifa")."""
    a, b = short.lower().split(), full.lower().split()
    return (len(a) == len(b) >= 2 and a != b and a[-1] == b[-1]
            and all(y.startswith(x) and len(x) >= 2 for x, y in zip(a[:-1], b[:-1])))


def repair_truncated_names(con, inst_id: str) -> int:
    """One-off repair for names stored before the degree-suffix fix ("Adams" had become "Ada").
    Re-parses the institution's cached directory pages (no fetch) and renames rows whose stored name equals
    the old rule applied to the correct name, matching on profile URL."""
    import sqlite3

    fixed = 0
    urls = [r[0] for r in con.execute(
        "SELECT url FROM pages WHERE inst_id=? AND page_type='directory' AND status='ok'", (inst_id,))
        if not STUDENT_DIR.search(urlsplit(r[0]).path)]
    for url in urls:
        try:
            from bdfc import crawler

            html = crawler.read_html(url)
        except Exception:  # noqa: BLE001
            html = None
        if not html:
            continue
        try:
            entries = parse.parse_listing(html, url)
        except Exception:  # noqa: BLE001
            continue
        for e in entries:
            buggy = parse._DEG_TAIL_BUGGY.sub("", e.name).strip(" ,")
            q = ("SELECT listing_id FROM listings WHERE inst_id=? AND name=? AND "
                 + ("profile_url=?" if e.profile_url else "profile_url IS NULL"))
            args = (inst_id, buggy, e.profile_url) if e.profile_url else (inst_id, buggy)
            lids = [] if buggy == e.name or not buggy else [r[0] for r in con.execute(q, args)]
            if e.profile_url:
                # the same profile URL stored under a truncated form of this name ("Shifa, Naima" was cut to
                # "Shifa, Nai", stored as "Nai Shifa")
                lids += [r[0] for r in con.execute(
                    "SELECT listing_id, name FROM listings WHERE inst_id=? AND profile_url=? AND name!=?",
                    (inst_id, e.profile_url, e.name)) if _truncation_of(r[1], e.name)]
            for lid in dict.fromkeys(lids):
                try:
                    con.execute("UPDATE listings SET name=? WHERE listing_id=?", (e.name, lid))
                    con.execute("UPDATE candidates SET name=? WHERE listing_id=?", (e.name, lid))
                    fixed += 1
                except sqlite3.IntegrityError:
                    pass  # the correct row already exists
    return fixed
