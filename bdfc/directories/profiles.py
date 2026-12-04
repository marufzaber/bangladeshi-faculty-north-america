"""fetch_profiles(con, inst_id) -> dict : fetch EVERY tenure/rct/unknown listing's profile, keyword-scan
it, record has_degree_info, do the thin-profile CV/homepage follow-up, and queue keyword candidates.

Thin-profile follow-up (SPEC §5, criterion 19a): only when the profile has no degree info AND
(name_score(name) >= NAME_THRESHOLD or an OpenAlex/ORCID candidate names this person). name_score is
used in memory only and never stored.

Fetching streams through Crawler.crawl (one worker per host, per-host delay/lock); DB work stays on
this thread. Follow-ups are a second streamed pass, so no sync fetch ever runs inside the loop.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from urllib.parse import urlsplit

from ..crawler.fetch import canon_key
from ..util import domain_of, normalize_url, now_iso
from . import net
from .parse import unwrap
from .titles import EXCLUDED, UNKNOWN, classify_title

_CV_TEXT = re.compile(r"\b(cv|c\.v\.|curriculum vit(a|ae)|r[ée]sum[ée]|vita)\b", re.I)
_HOME_STRICT = re.compile(r"\b(personal (web ?site|web ?page|page|home ?page|site)|home ?page|lab (web ?site|page|site)|"
                          r"research (group|lab|site|web ?site)|my (site|page|web ?site)|faculty (web ?site|home ?page))\b",
                          re.I)
_TITLE_LINE = re.compile(r"\b(professor|professeure?|lecturer|instructor|postdoc\w*|chargée? de cours|emerit\w*)\b", re.I)


def _norm(u: str | None) -> str | None:
    """canon_key (the key the crawler stores and returns as Page.url), or None for a malformed URL
    ('http://doi.org:10.1214/...': bad port). Every dict here is joined against Page.url, so keys must be canon."""
    try:
        return canon_key(u) if u else None
    except ValueError:
        return None


def _kw():
    """Agent 3's keywords module (late import; tests replace this function)."""
    from bdfc import keywords

    return keywords


def refine_title(text: str | None, name: str) -> str | None:
    """Find the person's title near their name at the top of a profile page."""
    if not text:
        return None
    lines = [l.strip() for l in text.splitlines() if l.strip()][:150]
    last = name.split()[-1].lower() if name.split() else ""
    for i, l in enumerate(lines):
        if last and last in l.lower() and len(l) < 120:
            for cand in lines[i: i + 6]:
                if _TITLE_LINE.search(cand) and len(cand) < 160:
                    return cand
            break
    return None


_JUNK_LINK = re.compile(r"\b(web ?site|web) (support|requests?|feedback|services|policy|accessibility|privacy|"
                        r"map|help|team|editor|login)\b|\b(edit (this )?(page|webpage)|report a)\b", re.I)
_LAB_URL = re.compile(r"(//(lab|labs|group)[.\-]|[\w\-]+lab\.[a-z]|/(lab|labs|group|research-?group)s?(/|$))", re.I)
_LAB_TEXT = re.compile(r"\b(lab|laboratory|group|research site|homepage|web ?site)\b", re.I)
_ABOUT_TEXT = re.compile(r"^\W*(about( me| us)?|bio(graphy)?|cv|vita|curriculum vit\w*|r[ée]sum[ée]|education|"
                         r"short bio|people|team|members|director|pi)\W*$", re.I)
_PERSONAL_HOST = re.compile(r"(github\.io|sites\.google\.com|/~|wordpress\.com|weebly\.com|wixsite\.com|"
                            r"squarespace\.com|netlify\.app|gitlab\.io|about\.me)", re.I)


def _followups(links: list | None, profile_url: str, name: str = "") -> list[tuple[str, str]]:
    """Pick at most one CV and one personal homepage linked from a profile (never site-chrome links such as
    'Website Support', and never service hosts such as learn.x.edu)."""
    from .discover import NON_ACADEMIC_HOST

    cv = home = None
    pdom = domain_of(profile_url)
    toks = [t for t in re.split(r"[^a-z]+", name.lower()) if len(t) >= 3]
    for l in links or []:
        href, text = unwrap(l.get("href") or ""), (l.get("text") or "").strip()
        try:
            urlsplit(href)
        except ValueError:   # 'http://[...': Invalid IPv6 URL
            continue
        if not href.startswith("http") or net.is_blocked(href) or _JUNK_LINK.search(text):
            continue
        host = (urlsplit(href).hostname or "").lower().removeprefix("www.")
        if NON_ACADEMIC_HOST.match(host) or _norm(href) == _norm(profile_url):
            continue
        path = urlsplit(href).path
        if cv is None and (_CV_TEXT.search(text) or re.search(r"(^|[/_\-])(cv|vita|resume)[\w\-]*\.pdf$", path, re.I)):
            cv = href
            continue
        if home is not None:
            continue
        low = text.lower()
        named = any(t in low for t in toks)
        phost = (urlsplit(profile_url).hostname or "").lower().removeprefix("www.")
        if (_HOME_STRICT.search(text)
                or (host != phost and len(text) <= 60 and _LAB_TEXT.search(text))
                or (host != phost and _LAB_URL.search(href))
                or (re.search(r"\bweb ?site\b", low) and (named or re.search(r"personal|lab|group|my\b", low)))
                or (domain_of(href) != pdom and (_PERSONAL_HOST.search(href) or named
                                                 or re.fullmatch(r"(https?://)?[\w.\-]+\.[a-z]{2,}(/\S*)?", low)))):
            home = href
    out = []
    if cv:
        out.append((cv, "cv"))
    if home:
        out.append((home, "homepage"))
    return out


def needs_followup(con, inst_id: str, kw, name: str, text: str | None, profile_has_hit: bool) -> bool:
    """SPEC 19a CV/homepage follow-up, as refined by Connsier: the profile has no BD keyword hit, it doesn't
    state an undergraduate degree (so PhD-only profiles still qualify), and the name passes the lexicon
    (or OpenAlex/ORCID flagged the person). Falls back to has_degree_info until has_undergrad_info exists."""
    if profile_has_hit:
        return False
    undergrad = getattr(kw, "has_undergrad_info", None) or kw.has_degree_info
    if undergrad(text):
        return False
    # SPEC §3 (Owner): Bangladesh evidence first, names only ORDER the work: every profile without a BD hit
    # and without an undergraduate degree gets the one-hop lab/CV follow-up, whatever the name
    # (_run_followups fetches lexicon / scholarly names first).
    return True


def _flagged_by_scholarly(con, inst_id: str, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM candidates WHERE source != 'keyword' AND inst_id=? AND lower(name)=lower(?) LIMIT 1",
        (inst_id, name)).fetchone() is not None


def fetch_profiles(con, inst_id: str, *, limit: int | None = None) -> dict:
    return asyncio.run(afetch_profiles(con, inst_id, limit=limit))


async def afetch_profiles(con, inst_id: str, *, limit: int | None = None) -> dict:
    kw = _kw()
    rows = con.execute(
        "SELECT listing_id, name, title_class, profile_url, department, dir_url, title FROM listings "
        "WHERE inst_id=? AND title_class!='excluded' AND profile_fetched=0 AND profile_url IS NOT NULL "
        "ORDER BY listing_id" + (f" LIMIT {int(limit)}" if limit else ""), (inst_id,)).fetchall()
    from .titles import dept_rank   # engineering, health, sciences, business, then the rest

    rows = sorted(rows, key=lambda r: (dept_rank(r["department"], r["dir_url"], r["title"], r["profile_url"]),
                                       r["listing_id"]))
    stats: dict = defaultdict(int)
    by_url: dict[str, list] = defaultdict(list)
    for r in rows:
        u = _norm(unwrap(r["profile_url"]))
        if u is None or net.is_blocked(u):
            con.execute("UPDATE listings SET profile_fetched=1 WHERE listing_id=?", (r["listing_id"],))
            stats["blocked_domain"] += 1
            continue
        by_url[u].append(r)

    hits: dict[int, list[str]] = defaultdict(list)    # listing_id -> page URLs with keyword hits
    cls_of: dict[int, str] = {}
    followups: dict[str, list] = defaultdict(list)    # cv/homepage url -> [(listing row, page_type)]

    # pass 1: every profile
    async for p in net.astream((u, "profile", inst_id) for u in by_url):
        if net.tripped(p):   # host circuit breaker: left unfetched, retried once after release_tripped
            stats["profile_tripped"] += 1
            continue
        stats[f"profile_{p.status}"] += 1
        for r in by_url.get(p.url, []):
            lid, cls, hdi = r["listing_id"], r["title_class"], None
            if p.ok:
                text = net.read_text(p.url)
                if kw.scan_page(con, p.url) > 0:
                    hits[lid].append(p.url)
                hdi = bool(kw.has_degree_info(text))
                if cls == UNKNOWN:
                    t = refine_title(text, r["name"])
                    c2 = classify_title(t) if t else UNKNOWN
                    if c2 != UNKNOWN:
                        cls = c2
                        con.execute("UPDATE listings SET title=COALESCE(title, ?), title_class=? WHERE listing_id=?",
                                    (t[:500], c2, lid))
                        stats[f"refined_{c2}"] += 1
                if cls != EXCLUDED and needs_followup(con, inst_id, kw, r["name"], text, bool(hits.get(lid))):
                    for fu, ptype in _followups(net.read_links(p.url), p.url, r["name"]):
                        if _norm(fu):
                            followups[_norm(fu)].append((r, ptype))
            cls_of[lid] = cls
            if hits.get(lid) and cls != EXCLUDED:
                # record the candidate with the page, not at the end of the pass: a run stopped mid-fetch
                # (relaunch, wall cap) used to leave fetched profiles with hits but no candidate
                stats["candidates"] += add_candidate(con, lid, r["name"], inst_id, list(hits[lid]))
            con.execute("UPDATE listings SET profile_fetched=1, has_degree_info=? WHERE listing_id=?",
                        (None if hdi is None else int(hdi), lid))
    if by_url:
        stats["profiles_fetched"] = stats.get("profile_ok", 0)

    # pass 2: CV / homepage follow-ups of thin profiles
    await _run_followups(con, inst_id, kw, followups, hits, stats)

    names = {r["listing_id"]: r["name"] for refs in by_url.values() for r in refs}
    for lid, urls in hits.items():
        if cls_of.get(lid) == EXCLUDED:
            continue
        stats["candidates"] += add_candidate(con, lid, names[lid], inst_id, urls)
    # people whose degrees sit in the directory text itself (catalogs, listings without a profile URL)
    for k, v in scan_directory_blocks(con, inst_id).items():
        stats[k] += v
    if n_link := link_scholarly(con, inst_id):
        stats["scholarly_linked"] = n_link
    return dict(stats)


async def _run_followups(con, inst_id, kw, followups: dict, hits: dict, stats: dict) -> None:
    if not followups:
        return
    def prio(u):
        try:
            return -max(kw.name_score(r["name"]) for r, _ in followups[u])
        except (AttributeError, KeyError, TypeError, ValueError):
            return 0.0
    items = [(u, followups[u][0][1], inst_id) for u in sorted(followups, key=prio)]
    undergrad = getattr(kw, "has_undergrad_info", None) or kw.has_degree_info
    second: dict = defaultdict(list)
    async for p in net.astream(items):
        ptype = followups[p.url][0][1] if p.url in followups else "cv"
        stats[f"{ptype}_{p.status}"] += 1
        if not p.ok:
            continue
        if kw.scan_page(con, p.url) > 0:
            for r, _ in followups.get(p.url, []):
                hits[r["listing_id"]].append(p.url)
                add_candidate(con, r["listing_id"], r["name"], inst_id, [p.url])   # at once (see pass 1)
        elif ptype == "homepage" and not undergrad(net.read_text(p.url) or ""):
            # one more hop on the personal/lab site: its About / Bio / CV / People page (Chanchal Roy's degrees
            # are on clones.usask.ca/about, not on the lab home page)
            nxt = _about_link(net.read_links(p.url), p.url)
            if nxt and nxt not in followups:
                second[nxt] += followups.get(p.url, [])
    if second:
        async for p in net.astream((u, "homepage", inst_id) for u in second):
            stats[f"about_{p.status}"] += 1
            if p.ok and kw.scan_page(con, p.url) > 0:
                for r, _ in second.get(p.url, []):
                    hits[r["listing_id"]].append(p.url)
                    add_candidate(con, r["listing_id"], r["name"], inst_id, [p.url])


def _about_link(links: list | None, home: str) -> str | None:
    """The About / Bio / CV / People page of a personal or lab site (same host), if linked."""
    host = (urlsplit(home).hostname or "").lower()
    for l in links or []:
        href, text = unwrap(l.get("href") or ""), (l.get("text") or "").strip()
        if (href.startswith("http") and (urlsplit(href).hostname or "").lower() == host and _ABOUT_TEXT.match(text)
                and _norm(href) != _norm(home)):
            return _norm(href)
    return None


def add_candidate(con, listing_id: int, name: str, inst_id: str, urls: list[str], note: dict | None = None) -> int:
    """Insert a keyword candidate for a listing, or merge new evidence URLs into its existing one.
    Returns 1 if a new candidate was created."""
    row = con.execute("SELECT cand_id, urls, source_note, status FROM candidates WHERE source='keyword' AND listing_id=?",
                      (listing_id,)).fetchone()
    if row is None:
        con.execute("INSERT INTO candidates(source, listing_id, name, inst_id, urls, source_note, created_at) "
                    "VALUES ('keyword', ?, ?, ?, ?, ?, ?)",
                    (listing_id, name, inst_id, json.dumps(urls), json.dumps(note) if note else None, now_iso()))
        return 1
    old = json.loads(row["urls"] or "[]")
    merged = old + [u for u in urls if u not in old]
    if merged != old or (note and not row["source_note"]):
        # new evidence for an already-verified candidate: send it back to the verifier
        status = "pending" if row["status"] in ("verified", "error") and merged != old else row["status"]
        con.execute("UPDATE candidates SET urls=?, source_note=COALESCE(source_note, ?), status=? WHERE cand_id=?",
                    (json.dumps(merged), json.dumps(note) if note else None, status, row["cand_id"]))
    return 0


def _name_variants(name: str) -> list[str]:
    toks = name.split()
    out = [name]
    if len(toks) >= 2:
        out.append(f"{toks[-1]}, {' '.join(toks[:-1])}")       # "Chand, Masud"
        out.append(f"{toks[-1]}, {toks[0]}")                   # "Rahman, Mohammad" for "Mohammad A. Rahman"
    return list(dict.fromkeys(v.lower() for v in out if len(v) >= 6))


def scan_directory_blocks(con, inst_id: str, *, min_people: int = 3) -> dict:
    """Keyword-scan each person's own block of text on the institution's directory pages.

    Course-catalog appendices and many departmental pages print each person's degrees right under the name
    ("Md Ali Haider (2021) Assistant Professor ... B.S., Bangladesh University of Engineering & Technology").
    Those blocks are scanned as the person's evidence, which also covers listings with no profile URL.
    A block runs from the person's name to the next listed person's name (capped at 1500 chars).
    Candidates point at the directory page (whose cached text holds the evidence) with the block in
    source_note so the verifier knows which part of the page is about whom."""
    kw = _kw()
    stats: dict = defaultdict(int)
    people = con.execute("SELECT listing_id, name, title_class, has_degree_info FROM listings WHERE inst_id=?",
                         (inst_id,)).fetchall()
    if not people:
        return {}
    A = _name_automaton(people)
    info = {r["listing_id"]: r for r in people}
    from .discover import STUDENT_DIR

    pages = [r[0] for r in con.execute(
        "SELECT url FROM pages WHERE inst_id=? AND page_type='directory' AND status='ok'", (inst_id,))
        if not STUDENT_DIR.search(urlsplit(r[0]).path)]   # student rosters name advisors: not evidence about them
    for url in pages:
        text = net.read_text(url)
        kept = _person_blocks(A, text)
        if kept is None or len({lid for _, _, ids in kept for lid in ids}) < min_people:
            continue
        stats["dir_pages_scanned"] += 1
        page_hit = False
        for st, en, ids in kept:
            block = text[st:en]
            hits = kw.scan(block)
            for lid in ids:
                r = info[lid]
                if r["has_degree_info"] is None and kw.has_degree_info(block):
                    con.execute("UPDATE listings SET has_degree_info=1 WHERE listing_id=? AND has_degree_info IS NULL",
                                (lid,))
                if hits and r["title_class"] != EXCLUDED:
                    page_hit = True
                    stats["block_hits"] += 1
                    stats["candidates"] += add_candidate(
                        con, lid, r["name"], inst_id, [url],
                        {"directory_block": block.strip(), "block_text": block.strip(), "page": url})
        if page_hit:
            kw.scan_page(con, url)  # keyword_hits rows for the page, for tracing and evaluation
    if n_bt := attach_block_text(con, inst_id):
        stats["block_text_attached"] = n_bt
    return dict(stats)


def _name_automaton(people):
    import ahocorasick

    variants: dict[str, list[int]] = defaultdict(list)
    for r in people:
        for v in _name_variants(r["name"]):
            variants[v].append(r["listing_id"])
    A = ahocorasick.Automaton()
    for v, ids in variants.items():
        A.add_word(v, (len(v), ids))
    A.make_automaton()
    return A


def _person_blocks(A, text: str | None, cap: int = 1500) -> list[tuple[int, int, list[int]]] | None:
    """[(start, end, listing_ids)]: each listed person's block of `text`, from the name to the next listed
    person's name (at most `cap` chars). None if the text is unusable."""
    if not text or len(text) > 3_000_000:
        return None
    low = text.lower()  # same length as text for the scripts we match (names are ASCII/Latin)
    if len(low) != len(text):
        return None
    found = []  # (start, end, listing_ids)
    for end, (n, ids) in A.iter(low):
        start = end - n + 1
        if start > 0 and low[start - 1].isalnum():
            continue
        # a name glued to the next field ("Akbar, MohammadClinical Associate ...") still ends at a case change
        if end + 1 < len(low) and low[end + 1].isalnum() and not (text[end].islower() and text[end + 1].isupper()):
            continue
        found.append((start, end + 1, ids))
    found.sort()
    # drop matches nested inside a longer one ("Chand, Masud" inside "Chand, Masud A.")
    kept = []
    for f in found:
        if kept and f[0] < kept[-1][1]:
            if f[1] - f[0] > kept[-1][1] - kept[-1][0]:
                kept[-1] = f
            continue
        kept.append(f)
    out = []
    for i, (st, _en, ids) in enumerate(kept):
        nxt = kept[i + 1][0] if i + 1 < len(kept) else len(text)
        out.append((st, min(nxt, st + cap), ids))
    return out


def attach_block_text(con, inst_id: str) -> int:
    """Give keyword candidates found on a directory line source_note.block_text: the person's block exactly as
    it appears in read_text(page), for verbatim quoting (source_note.listing_line is rebuilt from the parsed
    fields and is for display only). Cached pages only. Returns the number of candidates updated."""
    rows = con.execute(
        "SELECT cand_id, listing_id, source_note FROM candidates WHERE source='keyword' AND inst_id=? "
        "AND source_note IS NOT NULL AND json_extract(source_note,'$.block_text') IS NULL "
        "AND (json_extract(source_note,'$.listing_line') IS NOT NULL "
        "OR json_extract(source_note,'$.directory_block') IS NOT NULL)", (inst_id,)).fetchall()
    if not rows:
        return 0
    people = con.execute("SELECT listing_id, name FROM listings WHERE inst_id=?", (inst_id,)).fetchall()
    A = _name_automaton(people)
    kw = _kw()
    by_page: dict[str, list] = defaultdict(list)
    n = 0
    for r in rows:
        note = json.loads(r["source_note"])
        if note.get("directory_block"):  # already verbatim (stripped block of read_text(page))
            note["block_text"] = note["directory_block"]
            con.execute("UPDATE candidates SET source_note=? WHERE cand_id=?", (json.dumps(note), r["cand_id"]))
            n += 1
        elif note.get("page"):
            by_page[note["page"]].append((r, note))
    for url, items in by_page.items():
        text = net.read_text(url)
        blocks = _person_blocks(A, text) or []
        for r, note in items:
            mine = [(st, en) for st, en, ids in blocks if r["listing_id"] in ids]
            if not mine:
                continue
            # several sightings on one page: prefer one whose block has the keyword hit
            st, en = next(((s, e) for s, e in mine if kw.scan(text[s:e])), mine[0])
            block = text[st:en].strip()
            if block:
                note["block_text"] = block
                con.execute("UPDATE candidates SET source_note=? WHERE cand_id=?",
                            (json.dumps(note), r["cand_id"]))
                n += 1
    return n


def rescan(con, inst_id: str) -> dict:
    """Re-run the cheap evidence steps for listings already processed (no profile is refetched):
    the directory-block scan and the thin-profile CV/homepage follow-up with the current rules."""
    return asyncio.run(_arescan(con, inst_id))


async def _arescan(con, inst_id: str) -> dict:
    from .listings import normalize_fields, repair_truncated_names, scan_stored_lines

    kw = _kw()
    stats: dict = defaultdict(int)
    stats["line_candidates"] = scan_stored_lines(con, inst_id)   # before titles are trimmed
    stats["fields_normalized"] = normalize_fields(con, inst_id)
    if n_rep := repair_truncated_names(con, inst_id):
        stats["names_repaired"] = n_rep
    hits: dict = defaultdict(list)
    followups: dict = defaultdict(list)
    rows = con.execute(
        "SELECT listing_id, name, title_class, profile_url FROM listings WHERE inst_id=? AND profile_fetched=1 "
        "AND title_class!='excluded' AND profile_url IS NOT NULL", (inst_id,)).fetchall()
    thin = []
    for r in rows:
        u = _norm(unwrap(r["profile_url"]))
        if u is None:
            continue
        has_hit = (con.execute("SELECT n_hits FROM scanned WHERE url=?", (u,)).fetchone() or [0])[0] > 0
        if has_hit:
            continue
        text = net.read_text(u)  # cached copy; nothing is refetched
        if text is None or not needs_followup(con, inst_id, kw, r["name"], text, False):
            continue
        thin.append(r)
        for fu, ptype in _followups(net.read_links(u), u, r["name"]):
            if _norm(fu):
                followups[_norm(fu)].append((r, ptype))
    rows = thin
    stats["thin_profiles"] = len(rows)
    await _run_followups(con, inst_id, kw, followups, hits, stats)
    names = {r["listing_id"]: r["name"] for r in rows}
    for lid, urls in hits.items():
        stats["candidates"] += add_candidate(con, lid, names[lid], inst_id, urls)
    for k, v in scan_directory_blocks(con, inst_id).items():
        stats[k] += v
    if n_link := link_scholarly(con, inst_id):
        stats["scholarly_linked"] = n_link
    return dict(stats)


_NOT_HOMEPAGE = re.compile(r"(^|\.)(orcid\.org|openalex\.org|doi\.org|dx\.doi\.org|crossref\.org|ror\.org|"
                           r"researchgate\.net|semanticscholar\.org|dblp\.org|pubmed\.ncbi\.nlm\.nih\.gov|"
                           r"ncbi\.nlm\.nih\.gov|scopus\.com|webofscience\.com|wikidata\.org)$", re.I)


def fetch_candidate_urls(con, inst_ids: list[str] | None = None, *, gate: bool = True) -> dict:
    """gate=False: every non-keyword candidate (any source, verified ones included), not only gate-passing."""
    return asyncio.run(_afetch_candidate_urls(con, inst_ids, gate))


async def _afetch_candidate_urls(con, inst_ids, gate: bool = True):
    """Fetch (page_type 'homepage') the URLs listed on gate-passing OpenAlex/ORCID candidates that have no
    cached page yet, keyword-scan them, and send a candidate back to the verifier when a new page carries
    evidence (a keyword hit or an undergraduate degree). Robots/pacing via the crawler as always."""
    from bdfc.scholarly.gate import decide_many

    kw = _kw()
    stats: dict = defaultdict(int)
    q = ("SELECT cand_id, inst_id, urls, status FROM candidates WHERE "
         + ("source IN ('openalex','orcid')" if gate else "source != 'keyword' AND urls IS NOT NULL AND urls != '[]'"))
    args: tuple = ()
    if inst_ids:
        q += f" AND inst_id IN ({','.join('?' * len(inst_ids))})"
        args = tuple(inst_ids)
    rows = {r["cand_id"]: r for r in con.execute(q, args).fetchall()}
    if not rows:
        return {}
    ok = ({cid for cid, (passed, _) in decide_many(con, list(rows), record=False).items() if passed}
          if gate else set(rows))
    stats["gate_passing"] = len(ok)
    want: dict[str, list[int]] = defaultdict(list)
    cached_home: dict[str, list[int]] = defaultdict(list)
    inst_of: dict[str, str | None] = {}
    for cid in ok:
        r = rows[cid]
        for u in json.loads(r["urls"] or "[]"):
            if not isinstance(u, str) or not u.startswith("http"):
                continue
            u = _norm(unwrap(u))
            if u is None:
                continue
            host = (urlsplit(u).hostname or "").lower().removeprefix("www.")
            if net.is_blocked(u) or _NOT_HOMEPAGE.search(host):
                stats["skipped_not_homepage"] += 1
                continue
            if con.execute("SELECT 1 FROM pages WHERE url=?", (u,)).fetchone():
                stats["already_cached"] += 1
                cached_home[u].append(cid)
                continue
            want[u].append(cid)
            inst_of.setdefault(u, r["inst_id"])
    async for p in net.astream((u, "homepage", inst_of[u]) for u in want):
        stats[f"homepage_{p.status}"] += 1
        if not p.ok:
            continue
        n_hits = kw.scan_page(con, p.url)
        undergrad = getattr(kw, "has_undergrad_info", kw.has_degree_info)
        if n_hits or undergrad(net.read_text(p.url)):
            for cid in want.get(p.url, []):
                cur = con.execute("UPDATE candidates SET status='pending' WHERE cand_id=? AND status IN ('verified','error')",
                                  (cid,))
                stats["candidates_reset"] += cur.rowcount
                stats["candidates_with_new_evidence"] += 1
    # one hop further: the CV / About page of a candidate homepage that states no undergraduate degree
    names = {r["cand_id"]: r["name"] for r in con.execute(
        f"SELECT cand_id, name FROM candidates WHERE cand_id IN ({','.join('?' * len(ok))})", tuple(ok))} if ok else {}
    hop: dict[str, list[int]] = defaultdict(list)
    for u, cids in list(want.items()) + list(cached_home.items()):
        text = net.read_text(u)
        if not text or undergrad_fn(kw)(text):
            continue
        links = net.read_links(u)
        nxt = [fu for fu, _ in _followups(links, u, names.get(cids[0], ""))] + [_about_link(links, u)]
        for fu in nxt:
            if fu and _norm(fu) and not con.execute("SELECT 1 FROM pages WHERE url=?", (_norm(fu),)).fetchone():
                hop[_norm(fu)] += cids
                inst_of.setdefault(_norm(fu), inst_of.get(u) or rows[cids[0]]["inst_id"])
    async for p in net.astream((u, "homepage", inst_of[u]) for u in hop):
        stats[f"hop_{p.status}"] += 1
        if p.ok and (kw.scan_page(con, p.url) or undergrad_fn(kw)(net.read_text(p.url) or "")):
            for cid in hop.get(p.url, []):
                r = con.execute("SELECT urls FROM candidates WHERE cand_id=?", (cid,)).fetchone()
                old = json.loads(r["urls"] or "[]")
                if p.url not in old:
                    con.execute("UPDATE candidates SET urls=?, status='pending' WHERE cand_id=?",
                                (json.dumps(old + [p.url]), cid))
                    stats["hop_candidates_reset"] += 1
    return dict(stats)


def fetch_await_profile(con, *, cooldown_h: float = 24.0, limit: int | None = None) -> dict:
    """Standing job: candidates the verifier parked as `insufficient` + raw_json.await_profile=1 (no readable profile)
    whose listed URLs are not cached yet. Fetch each uncached URL (page_type homepage, robots-respecting, walls never
    bypassed) and keyword-scan it; reverify-stale then picks the candidate up once a page is readable. A URL whose
    last attempt failed (non-final) is retried only after `cooldown_h`, so dead hosts are not hammered every cycle."""
    return asyncio.run(_afetch_await_profile(con, cooldown_h, limit))


async def _afetch_await_profile(con, cooldown_h: float, limit: int | None):
    import datetime as dt

    kw = _kw()
    stats: dict = defaultdict(int)
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=cooldown_h)).isoformat(timespec="seconds")
    rows = con.execute(
        "SELECT c.cand_id, c.inst_id, c.urls FROM candidates c JOIN verifications v USING(cand_id) "
        "WHERE v.verdict='insufficient' AND json_extract(v.raw_json,'$.await_profile')=1 AND c.urls IS NOT NULL").fetchall()
    want: dict[str, list[int]] = defaultdict(list)
    inst_of: dict[str, str | None] = {}
    for r in rows:
        for u in json.loads(r["urls"] or "[]"):
            if not isinstance(u, str) or not u.startswith("http"):
                continue
            n = _norm(unwrap(u))
            if n is None:
                continue
            host = (urlsplit(n).hostname or "").lower().removeprefix("www.")
            if net.is_blocked(n) or _NOT_HOMEPAGE.search(host):
                continue
            row = con.execute("SELECT status, http_status, fetched_at FROM pages WHERE url=?", (n,)).fetchone()
            if row is not None:
                final = row["status"] in ("ok", "robots_disallowed", "not_text") or (
                    row["status"] == "http_error" and row["http_status"] and 400 <= row["http_status"] < 500
                    and row["http_status"] not in (408, 429))
                if final or (row["fetched_at"] or "") > cutoff:
                    stats["cached_or_cooling"] += 1
                    continue
            want[n].append(r["cand_id"])
            inst_of.setdefault(n, r["inst_id"])
    stats["awaiting_candidates"] = len(rows)
    urls = list(want)[:limit] if limit else list(want)
    stats["urls_to_fetch"] = len(urls)
    async for p in net.astream((u, "homepage", inst_of[u]) for u in urls):
        stats[f"fetch_{p.status}"] += 1
        if p.ok:
            kw.scan_page(con, p.url)
    return dict(stats)


def undergrad_fn(kw):
    return getattr(kw, "has_undergrad_info", None) or kw.has_degree_info


def followup_insufficient(con, inst_ids: list[str] | None = None) -> dict:
    """Scholarly candidates (OpenAlex/ORCID/Wikidata/DBLP) verified 'insufficient' who hold a tenure/rct
    listing at their institution: fetch their homepages (candidates.urls, the listing's profile) and the
    CV / personal homepage linked from those pages. When a page carries evidence (keyword hit or an
    undergraduate degree), append it to candidates.urls and set the candidate back to pending, so the
    verifier re-checks it with that page (its note fingerprint changes too)."""
    return asyncio.run(_afollowup_insufficient(con, inst_ids))


async def _afollowup_insufficient(con, inst_ids):
    from bdfc.scholarly.names import same_person_name

    kw = _kw()
    undergrad = getattr(kw, "has_undergrad_info", kw.has_degree_info)
    stats: dict = defaultdict(int)
    q = ("SELECT c.cand_id, c.inst_id, c.name, c.urls FROM candidates c JOIN verifications v USING(cand_id) "
         "WHERE c.source != 'keyword' AND v.verdict='insufficient' AND c.inst_id IS NOT NULL")
    rows = con.execute(q).fetchall()
    if inst_ids:
        rows = [r for r in rows if r["inst_id"] in set(inst_ids)]
    todo: dict[int, list[str]] = {}
    names: dict[int, str] = {}
    for r in rows:
        lst = [l for l in con.execute(
            "SELECT name, profile_url FROM listings WHERE inst_id=? AND title_class IN ('tenure','rct') AND name LIKE ?",
            (r["inst_id"], "%" + r["name"].split()[-1] + "%")) if same_person_name(l["name"], r["name"])]
        if not lst:
            continue
        stats["with_listing"] += 1
        urls = [u for u in json.loads(r["urls"] or "[]") if isinstance(u, str) and u.startswith("http")]
        urls += [l["profile_url"] for l in lst if l["profile_url"]]
        keep = []
        for u in urls:
            n = _norm(unwrap(u))
            host = (urlsplit(n).hostname or "").lower().removeprefix("www.") if n else ""
            if n and not net.is_blocked(n) and not _NOT_HOMEPAGE.search(host) and n not in keep:
                keep.append(n)
        if keep:
            todo[r["cand_id"]], names[r["cand_id"]] = keep, r["name"]
    inst_of = {cid: r["inst_id"] for r in rows for cid in [r["cand_id"]]}
    # round 1: the homepages/profiles themselves; round 2: CV / homepage linked from them
    found: dict[int, list[str]] = defaultdict(list)
    for rnd in (1, 2):
        want: dict[str, list[int]] = defaultdict(list)
        for cid, us in todo.items():
            for u in us:
                want[u].append(cid)
        pages: dict[str, net.Page] = {}
        cached = {u for u in want if (con.execute("SELECT status FROM pages WHERE url=?", (u,)).fetchone() or [None])[0] == "ok"}
        async for p in net.astream((u, "homepage", inst_of[want[u][0]]) for u in want if u not in cached):
            stats[f"r{rnd}_{p.status}"] += 1
            pages[p.url] = p
        nxt: dict[int, list[str]] = defaultdict(list)
        for u, cids in want.items():
            if u not in cached and not (pages.get(u) and pages[u].ok):
                continue
            text = net.read_text(u) or ""
            if kw.scan_page(con, u) > 0 or undergrad(text):
                for cid in cids:
                    found[cid].append(u)
            if rnd == 1:
                for cid in cids:
                    for fu, _ in _followups(net.read_links(u), u, names[cid]):
                        n = _norm(fu)
                        if n and n not in todo[cid] and not net.is_blocked(n):
                            nxt[cid].append(n)
        todo = nxt
    for cid, us in found.items():
        r = con.execute("SELECT urls, status FROM candidates WHERE cand_id=?", (cid,)).fetchone()
        old = json.loads(r["urls"] or "[]")
        new = old + [u for u in dict.fromkeys(us) if u not in old]
        con.execute("UPDATE candidates SET urls=?, status='pending' WHERE cand_id=?", (json.dumps(new), cid))
        stats["candidates_reset"] += 1
    return dict(stats)


def link_scholarly(con, inst_id: str) -> int:
    """Listing <-> scholarly candidate join. Every OpenAlex/ORCID/Wikidata/DBLP candidate at this institution
    that is pending (incl. gate-deferred) or verified 'insufficient', and whose name matches a listing with a
    fetched profile, gets that profile URL in candidates.urls and goes (back) to pending, so the verifier
    reads the institution's own page. Returns the number of candidates changed."""
    from bdfc.scholarly.names import same_person_name

    lst = con.execute("SELECT name, profile_url FROM listings WHERE inst_id=? AND title_class!='excluded' "
                      "AND profile_url IS NOT NULL AND profile_fetched=1", (inst_id,)).fetchall()
    if not lst:
        return 0
    by_last: dict[str, list] = defaultdict(list)
    for l in lst:
        if l["name"].split():
            by_last[l["name"].split()[-1].lower()].append(l)
    rows = con.execute(
        "SELECT c.cand_id, c.name, c.urls, c.status, c.source_note, v.verdict FROM candidates c "
        "LEFT JOIN verifications v USING(cand_id) WHERE c.inst_id=? AND c.source != 'keyword' "
        "AND (c.status='pending' OR (c.status IN ('verified','error') AND v.verdict='insufficient'))",
        (inst_id,)).fetchall()
    n = 0
    for r in rows:
        names = [r["name"]]
        try:
            names += json.loads(r["source_note"] or "{}").get("name_alternatives") or []
        except (ValueError, AttributeError):
            pass
        hits = []
        for nm in names:
            toks = (nm or "").split()
            if not toks:
                continue
            for l in by_last.get(toks[-1].lower().strip(".,"), []):
                if same_person_name(l["name"], nm) and l["profile_url"] not in hits:
                    hits.append(l["profile_url"])
        if not hits:
            continue
        old = json.loads(r["urls"] or "[]")
        new = old + [u for u in hits if u not in old and _norm(u) not in {_norm(o) for o in old if isinstance(o, str)}]
        if new == old and r["status"] == "pending":
            continue
        con.execute("UPDATE candidates SET urls=?, status='pending' WHERE cand_id=?", (json.dumps(new), r["cand_id"]))
        n += 1
    return n


def backfill_hit_candidates(con, inst_ids: list[str] | None = None) -> int:
    """Fetched, non-excluded listings whose profile page has keyword hits but no keyword candidate (runs
    stopped mid-fetch before the per-page add): create the candidates. Commits per institution."""
    q = ("SELECT l.listing_id, l.inst_id, l.name, l.profile_url FROM listings l WHERE l.profile_fetched=1 "
         "AND l.title_class!='excluded' AND l.profile_url IS NOT NULL AND NOT EXISTS "
         "(SELECT 1 FROM candidates c WHERE c.source='keyword' AND c.listing_id=l.listing_id)")
    rows = con.execute(q).fetchall()
    n = 0
    for r in rows:
        if inst_ids and r["inst_id"] not in inst_ids:
            continue
        u = _norm(unwrap(r["profile_url"]))
        if u and (con.execute("SELECT n_hits FROM scanned WHERE url=?", (u,)).fetchone() or [0])[0] > 0:
            n += add_candidate(con, r["listing_id"], r["name"], r["inst_id"], [u])
    return n
