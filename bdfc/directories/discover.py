"""discover(con, inst_id) -> int : find an institution's faculty directory pages, write `directories`.

Sources (all fetched as page_type='directory' through the crawler):
  1. URL patterns at the homepage root (/faculty, /people, /directory, ... ; /repertoire for Québec).
  2. sitemap.xml (and child sitemaps) URLs whose last path segment is directory-like.
  3. A bounded best-first walk from homepage_url: hubs (Academics, Departments, Schools & Colleges,
     Faculties, School of Medicine) -> department sites -> their Faculty / People pages.
A page is recorded as a directory only if it actually parses as a people listing.
Never follows news/events/courses/admissions/etc. Stays on the institution's domains.
"""
from __future__ import annotations

import asyncio
import heapq
import json
import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from lxml import etree

from . import adapters, net, parse
from .titles import EXCLUDED, classify_title

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------------- link scoring
DIR_SEG = re.compile(
    r"^(faculty|people|directory|faculty-?staff|faculty-and-staff|faculty-directory|our-faculty|"
    r"our-people|profiles|personnel|professeurs|professeur-e-s|corps-professoral|repertoire|"
    r"faculty-members|meet-(?:the|our)-faculty|faculty-list|faculty-profiles|faculty_staff|"
    r"facultystaff|faculty-research|contacts|core-faculty|primary-faculty|regular-faculty|"
    r"faculty-and-researchers|full-time-faculty|faculty-and-instructors|experts|people-directory|"
    r"team|our-team|nos-professeurs|equipe|membres|faculty-a-z|a-z-faculty|"
    r"(current[-_])?(full[-_]time[-_])?faculty([-_](directory|list|listing|profiles|members))?|faculty_directory)"
    r"(?:\.(?:html?|php|aspx?))?$",
    re.I)
DIR_TEXT = re.compile(
    r"^\s*(our\s+|meet\s+(the\s+|our\s+)?|full[- ]time\s+|core\s+|primary\s+|all\s+)?"
    r"(faculty|people|directory|faculty\s*(&|and)\s*staff|faculty\s+directory|faculty\s+members|"
    r"faculty\s+profiles|faculty\s+list|personnel|professors|professeur[\w\-·.]*|corps\s+professoral|"
    r"r[ée]pertoire(\s+des\s+professeur\w*)?|faculty\s+&\s+research(ers)?|faculty\s+and\s+researchers|"
    r"faculty\s+a-z|find\s+(a\s+)?faculty(\s+member)?|nos\s+professeur\w*|people\s+directory|"
    r"browse(\s+all)?(\s+(faculty|profiles|people|experts|researchers))?)\s*$",
    re.I)
HUB_TEXT = re.compile(
    r"^\s*(academics?|directories|academic\s+(departments|units|programs|divisions)|departments(\s+(&|and)\s+programs)?|"
    r"schools?(\s*(&|and)\s*colleges)?|colleges?(\s*(&|and)\s*schools)?|faculties|faculties\s+(&|and)\s+schools|"
    r"departments\s+(&|and)\s+(centers|units|schools)|academic\s+affairs|units|divisions|research\s+units|"
    r"facult[ée]s(\s+et\s+[ée]coles)?|d[ée]partements|unit[ée]s)\s*$", re.I)
HUB_SEG = re.compile(r"^(academics?|departments|schools(-and-colleges)?|colleges(-and-schools)?|faculties|"
                     r"academic-departments|academic-units|units|facultes|departements|"
                     r"(faculties|schools|colleges|departments)-(and-)?(academics|departments|schools|colleges|programs)|"
                     r"academics-(and-)?(research|departments))$", re.I)
_HUB_WORD = re.compile(r"\b(academics|departments|faculties|schools|colleges|facult[ée]s|d[ée]partements)\b", re.I)
UNIT_TEXT = re.compile(
    r"^\s*(.*\b(department|dept\.|school|college|faculty|division|institute)\s+(of|for|in)\b.*|"
    r"\S.*\s+(department|school|college|faculty)|"
    r"(d[ée]partement|[ée]cole|facult[ée])\s+(de|d'|des|du)\s*\S.*)\s*$", re.I)
MED_RX = re.compile(r"\b(medicine|medical|health sciences?|m[ée]decine|osteopathic|dentistry|nursing|"
                    r"pharmacy|public health|somm?|som)\b", re.I)
DENY = re.compile(
    r"(news|events?|calendar|courses?|catalog|admissions?|apply|giving|give|donate|alumni|athletics|"
    r"library|libraries|jobs|careers|employment|hiring|login|signin|sign-in|shop|store|tickets|polic(y|ies)|"
    r"privacy|covid|maps?|visit|tours?|housing|dining|parking|bookstore|magazine|stories|press|media|blog|"
    r"podcasts?|videos?|webinars?|student-life|financial-aid|tuition|registrar|human-resources|emergency|"
    r"search|weather|accessibility|contact-us|newsletter|feed|rss|wp-login|cart|subscribe|seminars?|"
    r"colloqui(um|a)|lectures?|conference|symposium|awards?|spotlights?|announcements?|students?|"
    r"undergraduate|graduate-programs?|prospective|future-students|current-students|majors?|minors?|"
    r"degrees?|programs-of-study|nouvelles|evenements|actualites|admission|etudiants?)", re.I)
# student rosters: a graduate-student directory is not a faculty directory (MTU /physics/graduate/directory/)
STUDENT_DIR = re.compile(r"/(grad(uate)?[-_ ]?|phd[-_ ]|doctoral[-_ ])students?(/|$)|/grad(uate)?/directory/?$", re.I)
_SKIP_EXT = re.compile(r"\.(pdf|xml|json|rss|ics|docx?|xlsx?|pptx?|zip|jpe?g|png|gif)(\?|$)", re.I)

ROOT_GUESSES = ["/faculty", "/people", "/directory", "/faculty-directory", "/faculty-staff",
                "/academics/faculty", "/about/people"]
ROOT_GUESSES_FR = ["/repertoire", "/professeurs", "/corps-professoral"]
UNIT_GUESSES = ["/people", "/faculty"]


def catalog_guesses(year: int | None = None) -> list[str]:
    """Where course catalogs keep their faculty appendix (CourseLeaf, UT-style rosters, archived PDFs)."""
    import datetime

    y = year or datetime.date.today().year
    g = ["/faculty/", "/faculty/faculty.pdf", "/graduatecatalog/faculty/", "/undergraduatecatalog/faculty/",
         "/graduate/faculty/", "/undergraduate/faculty/", "/faculty-staff/"]
    for a in (y, y - 1, y - 2):
        g.append(f"/archives/{a}-{a + 1}/faculty/faculty.pdf")
    for a in (y, y + 1):
        g += [f"/{a}/graduate/home/faculty-roster", f"/{a}/undergraduate/home/faculty-roster"]
    return g
# Common school/department hosts, tried only when the institution's main homepage refuses or fails.
DEPT_SUBDOMAINS = ["engineering", "engr", "engin", "coe", "cs", "eecs", "ece", "ee", "me", "cse", "med", "medicine",
                   "som", "pharmacy", "nursing", "publichealth", "sph", "math", "physics", "chem", "chemistry",
                   "bio", "biology", "stat", "statistics", "business", "econ", "economics", "cas", "las", "lsa",
                   "artsci", "sas", "science", "sciences", "faculty", "people", "personal"]
_MED_SUBS = {"med", "medicine", "som", "pharmacy", "nursing", "publichealth", "sph"}
# Faculty profile systems often live on their own host (profiles.utdallas.edu, vivo.brown.edu, experts.x.edu).
PROFILE_HOSTS = ["profiles", "experts", "scholars", "vivo", "facultyprofiles"]
BUDGET = {"R1": 1500, "R2": 900, "U15": 1500, "CA-other": 400, "US-other": 300}
MAX_DEPTH = 6  # homepage > academics > colleges > college site > its departments > department > faculty
DEAD_AFTER = 4  # consecutive network failures before a host is skipped
CONCURRENCY = 24  # pages in flight, at most one per host
MAX_SECONDS = {"R1": 3600, "R2": 2400, "U15": 3600, "CA-other": 1500, "US-other": 1200}


@dataclass
class Inst:
    inst_id: str
    tier: str
    domains: list[str]
    homepage: str
    has_med: bool
    prefix: str  # path prefix for branch campuses sharing a host ('' = whole host)
    host: str
    fr: bool
    parents: list[str] = None      # registrable parents this institution owns (e.g. umn.edu for Twin Cities)
    foreign: list[str] = None      # other institutions' domains under our domains/parents (e.g. d.umn.edu)


_TIER_RANK = {"R1": 4, "U15": 4, "R2": 3, "CA-other": 1, "US-other": 1}
_index_cache: dict = {}


def _domains_of(r) -> list[str]:
    doms = [(r["primary_domain"] or "").lower().removeprefix("www.")]
    try:
        doms += [d.lower().removeprefix("www.") for d in json.loads(r["extra_domains"] or "[]")]
    except ValueError:
        pass
    return [d for d in doms if d]


def _registrable(host: str) -> str:
    from bdfc.crawler.locks import registrable_domain

    return registrable_domain(host)


def _domain_index(con):
    """(all (domain, inst_id) claims, owner of each registrable parent). The owner of a parent such as
    umn.edu is the highest-tier, largest institution with a domain under it (Twin Cities, not Crookston)."""
    key = (id(con), con.execute("SELECT count(*), max(rowid) FROM institutions").fetchone()[:])
    if key not in _index_cache:
        claims, best = [], {}
        for r in con.execute("SELECT inst_id, tier, est_faculty, primary_domain, extra_domains FROM institutions"):
            rank = (_TIER_RANK.get(r["tier"], 0), r["est_faculty"] or 0)
            for d in _domains_of(r):
                claims.append((d, r["inst_id"]))
                par = _registrable(d)
                if par not in best or rank > best[par][0]:
                    best[par] = (rank, r["inst_id"])
        _index_cache.clear()
        _index_cache[key] = (claims, {p: v[1] for p, v in best.items()})
    return _index_cache[key]


def load_inst(con, inst_id: str) -> Inst:
    r = con.execute("SELECT * FROM institutions WHERE inst_id=?", (inst_id,)).fetchone()
    if r is None:
        raise KeyError(inst_id)
    keys = r.keys()
    doms = _domains_of(r)
    claims, owner = _domain_index(con)
    parents = sorted({_registrable(d) for d in doms if owner.get(_registrable(d)) == inst_id} - set(doms))
    mine = set(doms) | set(parents) | {_registrable(d) for d in doms}
    foreign = sorted({d for d, iid in claims if iid != inst_id
                      and any(d == m or d.endswith("." + m) for m in mine)})
    hp = (r["homepage_url"] if "homepage_url" in keys else None) or f"https://www.{doms[0]}/"
    if not hp.startswith("http"):
        hp = "https://" + hp
    s = urlsplit(hp)
    prefix = s.path.rstrip("/") if s.path not in ("", "/") and not re.search(r"\.\w{2,5}$", s.path) else ""
    fr = r["country"] == "CA" and (r["state_prov"] or "").upper() in ("QC", "QUEBEC", "QUÉBEC")
    return Inst(inst_id, r["tier"], doms, hp, bool(r["has_med_school"]), prefix, (s.hostname or "").lower(), fr,
                parents, foreign)


def in_scope(inst: Inst, url: str) -> bool:
    s = urlsplit(url)
    host = (s.hostname or "").lower()
    bare = host.removeprefix("www.")
    mine = max((len(d) for d in inst.domains + (inst.parents or []) if bare == d or bare.endswith("." + d)), default=0)
    if not mine:
        return False
    # another institution claims this host more specifically (d.umn.edu = Duluth, newark.rutgers.edu)
    if any(len(d) > mine and (bare == d or bare.endswith("." + d)) for d in inst.foreign or []):
        return False
    if inst.prefix and host.removeprefix("www.") == inst.host.removeprefix("www."):
        return s.path.startswith(inst.prefix)
    return True


def strip_paging(url: str) -> str:
    s = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(s.query, keep_blank_values=True) if not parse._PAGE_PARAM.match(k)]
    path = re.sub(r"/page/\d+/?$", "/", s.path)
    return urlunsplit((s.scheme, s.netloc, path, urlencode(q), ""))


def _last_seg(url: str) -> str:
    """Last meaningful path segment: '/a/current_faculty/index.php' -> 'current_faculty'."""
    segs = [x for x in urlsplit(url).path.split("/") if x]
    if segs and re.fullmatch(r"(index|default|home)\.(php|html?|aspx?|cfm|jsp)", segs[-1], re.I):
        segs = segs[:-1]
    return segs[-1] if segs else ""


def is_directory(entries: list[parse.Entry]) -> bool:
    if len(entries) < 3:
        return False
    n_fac = sum(1 for e in entries if e.title and re.search(r"prof|lectur|instruct|chair|dean|facult", e.title, re.I))
    n_url = sum(1 for e in entries if e.profile_url)
    n_ok = sum(1 for e in entries if classify_title(e.title, e.context) != EXCLUDED)
    return n_ok >= 1 and (n_fac >= 2 or n_url >= 5)


def _is_med(url: str, text: str) -> bool:
    s = urlsplit(url)
    return bool(MED_RX.search(text or "") or re.search(r"(^|[./-])(med|medicine|som|health|medschool|medical)([./-]|$)",
                                                       (s.hostname or "") + s.path, re.I))


_TITLE_JUNK = re.compile(r"^(faculty|people|directory|staff|faculty\s*(&|and)\s*staff|our\s+\w+|home|contacts?|"
                         r"meet\s+.*|.*\b(university|college|institute of technology|universit[ée])\b.*)$", re.I)


def unit_from_title(title: str | None) -> str | None:
    for part in re.split(r"\s+[|–—:»·-]\s+|\s*\|\s*", title or ""):
        part = part.strip()
        if part and len(part) < 120 and not _TITLE_JUNK.match(part):
            return part
    return None


def _wants_render(html: str, entries) -> bool:
    """A directory-named page with (almost) no people: probably filled in by JavaScript."""
    return len(entries) < 3 and len(html or "") < 400_000


def _put_dir(con, inst: Inst, url: str, unit: str | None, is_med: bool, by: str) -> bool:
    if STUDENT_DIR.search(urlsplit(url).path):
        return False
    unit = parse.clean_unit(unit, url)   # navigation labels ("Department Website") are not unit names
    cur = con.execute(
        "INSERT OR IGNORE INTO directories(dir_url, inst_id, unit, is_med, discovered_by) VALUES (?,?,?,?,?)",
        (url, inst.inst_id, (unit or None) and unit[:200], int(is_med), by))
    return cur.rowcount > 0


# Course catalogs on the institution's own site (www.x.edu/academics/catalog/university-personnel/faculty/,
# /bulletin/2026/faculty/), not only on catalog.<domain>.
_CATALOG_SEG = re.compile(r"(catalogs?|bulletins?)", re.I)
_CATALOG_FACULTY_SEG = re.compile(
    r"^((university|college|teaching|full-?time|regular|instructional)-)?faculty"
    r"(-(and|&)-(administration|staff|administrators|officers))?(-(roster|list(ing)?|directory))?$|"
    r"^faculty-roster$|^administration-(and-)?faculty$", re.I)
_CATALOG_HUB_SEG = re.compile(r"^((university|college)-)?(personnel|people|directory|faculty-and-administration)$", re.I)


def catalog_link(url: str) -> str | None:
    """'catalog_list' for a faculty page inside a course catalog path (/academics/catalog/**/faculty/),
    'catalog' for a catalog root (/academics/catalog/) or its personnel hub (/catalog/university-personnel/),
    else None. Library catalogs (catalog.<domain>/cgi-bin/koha) are left to the catalog.<domain> seeds."""
    s = urlsplit(url)
    if s.query or (s.hostname or "").lower().startswith("catalog."):
        return None
    segs = [x for x in s.path.split("/") if x]
    if not segs:
        return None
    i = next((k for k, x in enumerate(segs) if _CATALOG_SEG.search(x)), None)
    if any(re.fullmatch(r"archives?", x, re.I) for x in segs):
        return None  # past years' catalogs list people who have left
    if i is None or _SKIP_EXT.search(s.path) and not s.path.lower().endswith(".pdf"):
        return None
    last = re.sub(r"\.(html?|php|aspx?|pdf)$", "", segs[-1], flags=re.I)
    if i == len(segs) - 1:
        return "catalog" if re.fullmatch(r"[\w-]{0,20}(catalogs?|bulletins?)[\w-]{0,20}", last, re.I) else None
    if _CATALOG_FACULTY_SEG.match(last):
        return "catalog_list"
    if _CATALOG_HUB_SEG.match(last):
        return "catalog"
    return None


# ---------------------------------------------------------------------------------- sitemap
_LOC = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.I | re.S)


def _sitemap_urls(inst: Inst, root: str, budget: list[int], catalog_out: list | None = None) -> list[str]:
    """Directory-like URLs of the site's sitemaps; course-catalog faculty pages go to `catalog_out`."""
    out: list[str] = []
    todo = net.robots_sitemaps(root + "/") or [f"{root}/sitemap.xml"]
    seen: set[str] = set()
    while todo and budget[0] > 0 and len(seen) < 12:
        sm = todo.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        budget[0] -= 1
        p = net.get(sm, "directory", inst.inst_id)
        if not p.ok or not p.html or "<loc" not in p.html[:20000].lower():
            continue
        base = p.final_url or sm
        locs = [urljoin(base, l.replace("&amp;", "&").strip()) for l in _LOC.findall(p.html)]   # <loc> may be relative
        if "<sitemapindex" in p.html[:3000].lower():
            locs.sort(key=lambda u: 0 if re.search(r"people|faculty|profile|person|directory|page", u, re.I) else 1)
            todo.extend(locs[:10])
        else:
            out.extend(u for u in locs if in_scope(inst, u) and DIR_SEG.match(_last_seg(u))
                       and not DENY.search(urlsplit(u).path))
            if catalog_out is not None:
                catalog_out.extend(u for u in locs if in_scope(inst, u) and catalog_link(u) == "catalog_list")
    return list(dict.fromkeys(strip_paging(u) for u in out))


# Subdomains that are services, not academic units.
SERVICE_HOST = re.compile(
    r"^(www\d*|my|login|sso|cas|idp|auth|portal|mail|webmail|email|outlook|calendar|events?|news|newsroom|today|"
    r"apply|admissions?|go|give|giving|donate|alumni|athletics|sports|shop|store|bookstore|careers?|jobs|hr|"
    r"it|its|oit|help|helpdesk|support|status|canvas|blackboard|bb|d2l|moodle|brightspace|lms|libraries|library|lib|"
    r"libguides|guides|map|maps|tour|visit|policy|policies|registrar|bursar|finaid|financialaid|pay|billing|"
    r"housing|dining|parking|police|safety|wiki|confluence|jira|git|gitlab|github|cdn|static|assets|media|"
    r"video|photos?|smugmug|webapp\d*|apps?|forms?|survey|qualtrics|box|drive|files|ftp|vpn|search|"
    r"directory|directories|ldap|ph|whitepages|catalogs?|bulletin|courses?|schedule|class|classes|"
    r"pilot|wings|banner|ssb|self-?service|workday|peoplesoft|ps|erp|oracle|sis|degreeworks|"
    r"giveto|foundation|magazine|stories|blog|blogs|sites|web|wp|cms|online|ce|extension|summer|"
    r"tickets|events|conference|conferences|wellness|health-?center|studenthealth|counseling|recsports|rec)$",
    re.I)


# Subdomains never holding faculty directories (alumni councils, athletics staff, library staff ...).
NON_ACADEMIC_HOST = re.compile(
    r"^(alumni|athletics|sports|go\w*sports|giving|give|giveto|donate|foundation|advancement|admissions?|apply|"
    r"news|newsroom|events?|calendar|shop|store|bookstore|careers?|jobs|employment|hr|library|libraries|lib|"
    r"libguides|archives?|housing|dining|tickets|travel|magazine|stories|parents|families|social|studentlife|"
    r"student-?affairs|recsports|rec|classifieds|weeklyclassifieds|tripod|learn|lms|canvas|moodle|blackboard|"
    r"d2l|brightspace|service|services|servicedesk|helpdesk|support|campaign|careercenter|career-?services|"
    r"handshake|webmail|mail|my|portal|login|sso|cas)\.", re.I)


def _subdomain_root(inst: Inst, url: str, cur_host: str) -> str | None:
    s = urlsplit(url)
    host = (s.hostname or "").lower()
    if not host or host == cur_host or host.removeprefix("www.") == inst.host.removeprefix("www."):
        return None
    for d in inst.domains + (inst.parents or []):
        if host.endswith("." + d):
            first = host[: -len(d) - 1].split(".")[-1]
            if SERVICE_HOST.match(first) or SERVICE_HOST.match(host[: -len(d) - 1].split(".")[0]):
                return None
            return f"{s.scheme}://{host}/"
    return None


# ---------------------------------------------------------------------------------- main
def discover(con, inst_id: str, *, budget: int | None = None, max_seconds: float | None = None,
             dead_hosts: set[str] | None = None, walls: dict[str, str] | None = None,
             homepage_status: list | None = None, catalog_only: bool = False) -> int:
    """`dead_hosts` / `walls` (optional, filled in place): hosts skipped as unreachable, and hosts that
    refused us ({host: 'http_403'|'bot_challenge'|...}). Refusals are never retried another way."""
    dead_hosts = set() if dead_hosts is None else dead_hosts
    walls = {} if walls is None else walls
    homepage_status = [None] if homepage_status is None else homepage_status
    inst = load_inst(con, inst_id)
    ad = adapters.get(inst_id)
    n = 0
    if ad and hasattr(ad, "discover"):
        for d in ad.discover(con, inst):
            n += _put_dir(con, inst, d["dir_url"], d.get("unit"), d.get("is_med", False), "adapter")
        if getattr(ad, "REPLACE_DISCOVER", False):
            # the adapter replaces the walk, but Agent 2's verified roots still count as directories
            for u, unit, is_med in directory_seeds(inst_id):
                n += _put_dir(con, inst, strip_paging(u), unit, is_med, "seed")
            return n
    left = [budget or BUDGET.get(inst.tier, 150)]
    if catalog_only:
        return _catalog_walk(con, inst, left, max_seconds or 900)
    hp = net.get(inst.homepage, "directory", inst_id)
    left[0] -= 1
    hp_ok = hp.ok and bool(hp.html)
    if hp_ok:
        homepage_status[0] = "ok"
    else:
        homepage_status[0] = net.wall_reason(hp) or hp.status
    # follow a cross-host redirect of the homepage (e.g. bare domain -> www, or a new domain)
    s = urlsplit(hp.final_url if hp_ok else inst.homepage)
    host = (s.hostname or "").lower()
    if host and not any(host.removeprefix("www.") == d or host.endswith("." + d) for d in inst.domains):
        inst.domains.append(host.removeprefix("www."))
    inst.host = host or inst.host
    root = f"{s.scheme}://{s.netloc}{inst.prefix}"

    heap: list = []
    seen: set[str] = set()
    counter = [0]
    fails: dict[str, int] = {}  # host -> consecutive network failures

    def push(prio: float, url: str, depth: int, unit: str | None, med: bool, by: str, kind: str):
        u = strip_paging(url)
        if unit and (parse.JUNK_UNIT.search(unit) or parse.GENERIC_UNIT.match(unit)):
            unit = None
        h = urlsplit(u).hostname or ""
        if h in dead_hosts or NON_ACADEMIC_HOST.match(h.removeprefix("www.")):
            return
        if u in seen or depth > MAX_DEPTH or not in_scope(inst, u):
            return
        if _SKIP_EXT.search(u) and not (kind == "catalog_list" and u.lower().endswith(".pdf")):
            return
        if kind in ("dir", "unit"):   # department order (Owner): engineering first ... arts/admin last
            from .titles import dept_rank
            prio += 0.05 * dept_rank(u, unit)
        if ADMIN_HOST.match(h.removeprefix("www.")):
            prio += 3.0   # administrative offices: walked only after school/department sites (Rutgers budget)
        seen.add(u)
        counter[0] += 1
        heapq.heappush(heap, (prio, depth, counter[0], u, unit, med, by, kind))

    if hp_ok:
        for g in ROOT_GUESSES + (ROOT_GUESSES_FR if inst.fr else []):
            push(0.5, root + g, 1, None, False, "url_pattern", "dir")
        sm_catalog: list[str] = []
        for u in _sitemap_urls(inst, f"{s.scheme}://{s.netloc}", left, sm_catalog):
            push(0.4, u, 1, None, _is_med(u, ""), "sitemap", "dir")
        for u in sm_catalog:
            push(0.7, u, 1, None, False, "catalog", "catalog_list")
    else:
        dead_hosts.add(urlsplit(inst.homepage).hostname or "")  # a refused/unreachable homepage is not retried
        # the main site refused or failed: departments usually live on their own hosts, each judged by its own
        # response (walled ones stay skipped). Try the common school/department subdomains and their sitemaps.
        if not inst.prefix:
            for sub in DEPT_SUBDOMAINS:
                push(1.2, f"https://{sub}.{inst.domains[0]}/", 1, None, sub in _MED_SUBS, "url_pattern", "unit")
    # school/college roots verified by Agent 2 for low-coverage institutions (data/ref/directory_seeds.csv)
    for u, unit, is_med in directory_seeds(inst_id):
        push(0.8, u, 1, unit, is_med, "seed", "unit")
    # seeds that don't depend on the homepage: faculty profile systems, catalog, other domains (med schools)
    if not inst.prefix:
        d0 = inst.domains[0]
        for sub in PROFILE_HOSTS:
            push(0.6, f"https://{sub}.{d0}/", 1, None, False, "url_pattern", "hub")
        push(1.8, f"https://catalog.{d0}/", 1, None, False, "link", "catalog")
        for u, kind in mapped_catalogs(inst_id):
            push(0.7, u, 1, None, False, "catalog", kind)
        for g in catalog_guesses():
            push(0.7, f"https://catalog.{d0}{g}", 1, None, False, "catalog", "catalog_list")
        for d in inst.domains[1:]:
            push(1.6, f"https://www.{d}/" if d.count(".") == 1 else f"https://{d}/", 1, None,
                 _is_med(d, ""), "link", "unit")
    if hp_ok:
        seen.add(strip_paging(hp.final_url))
        _expand(hp, inst, 0, None, False, push, "home")

    t_end = time.monotonic() + (max_seconds or MAX_SECONDS.get(inst.tier, 1200))
    n_box = [n]

    def process(item, p: net.Page) -> net.Page | None:
        """Handle one fetched page. Returns the page if it should be retried rendered, else None."""
        prio, depth, _, url, unit, med, by, kind = item
        log.debug("got %.1f d%d %s/%s %s -> %s", prio, depth, by, kind, url, p.status)
        h = urlsplit(url).hostname or ""
        wall = net.wall_reason(p)
        if wall and kind == "dir":
            u = strip_paging(url)
            _put_dir(con, inst, u, unit, med or _is_med(url, unit or ""), by if by != "link" else "dept_index")
            con.execute("UPDATE directories SET status='failed' WHERE dir_url=? AND inst_id=?", (u, inst_id))
        if p.status == "failed" and (p.error or "").startswith("too_many_redirects"):
            return None  # a redirect loop on one guessed URL (soft-404 pattern) says nothing about the host's health
        if p.status == "failed" or wall:
            fails[h] = fails.get(h, 0) + 1
            if wall:
                walls[h] = wall
            if fails[h] >= DEAD_AFTER and h not in dead_hosts:
                dead_hosts.add(h)
                log.warning("%s: host %s %s, skipped", inst_id, h, wall or "unreachable")
            return None
        fails[h] = 0
        if not p.ok or (not p.html and not p.final_url.lower().endswith(".pdf")):
            return None
        final = strip_paging(p.final_url)
        if final != url and not in_scope(inst, final):
            return None
        entries = _safe_parse(p)
        if kind in ("catalog_list", "catalog") or final.lower().endswith(".pdf"):
            cat = parse.parse_catalog_text(net.read_text(p.url) or "")
            if len(cat) >= max(5, len(entries)):
                u = strip_paging(final)
                n_box[0] += _put_dir(con, inst, u, unit or "Course catalog faculty", med, "catalog")
                return None
            if kind == "catalog_list":
                return None
        if (not is_directory(entries) and kind == "dir" and DIR_SEG.match(_last_seg(final))
                and _wants_render(p.html, entries) and net.may_render(p)):
            if not net.render_deferred():
                return p
            # no Chrome in this run: remember the page for the render pass, keep walking its plain links
            if _put_dir(con, inst, final, unit or unit_from_title(parse.page_title(p.html)),
                        med or _is_med(final, unit or ""), by if by != "link" else "dept_index"):
                con.execute("UPDATE directories SET status='needs_render' WHERE dir_url=?", (final,))
                n_box[0] += 1
        _accept(item, p, entries)
        return None

    def _accept(item, p: net.Page, entries):
        prio, depth, _, url, unit, med, by, kind = item
        final = strip_paging(p.final_url)
        if is_directory(entries):
            unit = unit or unit_from_title(parse.page_title(p.html))
            n_box[0] += _put_dir(con, inst, final, unit, med or _is_med(final, unit or ""),
                                 by if by != "link" else "dept_index")
            if kind in ("dir", "catalog"):
                return  # a real directory: its links are people, not more directories
            # a college/department homepage with a few leadership cards: keep walking it
        if kind == "unit" and depth <= MAX_DEPTH - 1:
            # a department site: also try /people and /faculty under it (cheap; 404s are cached)
            base = p.final_url.split("?")[0].rstrip("/")
            for g in UNIT_GUESSES:
                push(2.5 + 0.1 * depth, base + g, depth + 1, unit, med, "url_pattern", "dir")
        _expand(p, inst, depth, unit, med, push, kind)

    async def walk():
        inflight: dict = {}          # task -> heap item
        busy: set[str] = set()       # hosts with a request in flight (one per host: slow hosts don't block others)
        async with net.Session() as sess:
            try:
                while (heap or inflight) and time.monotonic() < t_end:
                    held = []
                    while heap and len(inflight) < CONCURRENCY and left[0] > 0 and len(held) < 500:
                        item = heapq.heappop(heap)
                        h = urlsplit(item[3]).hostname or ""
                        if h in dead_hosts:
                            continue
                        if h in busy:
                            held.append(item)
                            continue
                        busy.add(h)
                        left[0] -= 1
                        inflight[asyncio.ensure_future(sess.get(item[3], "directory", inst_id))] = (item, None)
                    for it in held:
                        heapq.heappush(heap, it)
                    if not inflight:
                        break
                    done, _ = await asyncio.wait(list(inflight), timeout=max(1.0, t_end - time.monotonic()),
                                                 return_when=asyncio.FIRST_COMPLETED)
                    for t in done:
                        item, plain = inflight.pop(t)
                        h = urlsplit(item[3]).hostname or ""
                        busy.discard(h)
                        try:
                            p = t.result()
                        except Exception as e:  # noqa: BLE001
                            p = net.Page(url=item[3], final_url=item[3], status="failed", content_type=type(e).__name__)
                        if plain is not None:  # result of a render retry
                            e2 = _safe_parse(p) if p.ok and p.html and not net.wall_reason(p) else []
                            _accept(item, p if is_directory(e2) else plain, e2 if is_directory(e2) else _safe_parse(plain))
                            continue
                        retry = process(item, p)
                        if retry is not None:  # 200 page built by JavaScript: render once, as an in-flight task
                            busy.add(h)
                            fut = asyncio.ensure_future(sess.get(item[3], "directory", inst_id, render=True))
                            inflight[fut] = (item, retry)
            finally:
                log.info("%s: walk ended: heap=%d inflight=%d budget_left=%d time_left=%.0fs dead=%d",
                         inst_id, len(heap), len(inflight), left[0], t_end - time.monotonic(), len(dead_hosts))
                for t in inflight:
                    t.cancel()
                if inflight:
                    await asyncio.gather(*inflight, return_exceptions=True)

    asyncio.run(walk())
    return n_box[0]


def _safe_parse(p: net.Page) -> list:
    try:
        return parse.parse_listing(p.html, p.final_url)
    except (etree.LxmlError, ValueError, RecursionError):
        return []


CATALOG_TEXT = re.compile(r"^\s*((university|graduate|undergraduate|teaching|full[- ]time)\s+)?faculty"
                          r"(\s+(and|&)\s+(administration|staff|administrators|officers))?(\s+(roster|listing|list|directory))?\s*$"
                          r"|^\s*faculty\s+roster\s*$|^\s*administration\s+(and|&)\s+faculty\s*$", re.I)
_DIR_TAIL = re.compile(r"^[\w&,\-.' ]{0,40}\b(faculty|people|directory|professors|professeur\w*|r[ée]pertoire)\s*$", re.I)
_DIR_PREFIX_DENY = re.compile(r"\b(for|resources?|news|handbook|senate|governance|development|affairs|"
                              r"awards?|positions?|openings?|search|hiring|benefits?|portal)\b", re.I)


def _expand(p: net.Page, inst: Inst, depth: int, unit, med, push, kind: str):
    cur_host = (urlsplit(p.final_url).hostname or "").lower()
    for u, text in parse.page_links(p.html, p.final_url):
        t = (text or "").strip()
        if len(t) > 90:
            continue
        ck = catalog_link(u)
        if ck == "catalog_list" or (ck == "catalog" and kind in ("home", "hub", "unit", "catalog")):
            # course catalog on the institution's own site (DENY would drop it for its 'catalog' segment)
            push(0.9 if ck == "catalog_list" else 1.4, u, depth + 1, None, med, "catalog", ck)
            continue
        path = urlsplit(u).path
        if DENY.search(path) or (t and DENY.fullmatch(t.lower().strip())):
            continue
        seg = _last_seg(u)
        m = med or _is_med(u, t)
        dir_text = DIR_TEXT.match(t) or (_DIR_TAIL.match(t) and len(t.split()) <= 5 and not _DIR_PREFIX_DENY.search(t))
        if kind == "catalog" and cur_host.startswith("catalog.") and (dir_text or CATALOG_TEXT.match(t)
                                                                      or DIR_SEG.match(seg)):
            push(0.9, u, depth + 1, None, m, "catalog", "catalog_list")
            continue
        if dir_text or DIR_SEG.match(seg):
            push(1.0 if dir_text else 1.2, u, depth + 1, unit, m, "link", "dir")
            continue
        if kind in ("dir", "catalog", "catalog_list"):
            continue  # directory landing pages and course catalogs: only follow directory links
        if HUB_TEXT.match(t) or HUB_SEG.match(seg) or (_HUB_WORD.search(t) and len(t.split()) <= 4):
            push(1.5, u, depth + 1, unit, m, "link", "hub")
        elif inst.has_med and MED_RX.search(t) and len(t.split()) <= 6 and kind in ("home", "hub"):
            push(1.6, u, depth + 1, t, True, "link", "unit")
        elif UNIT_TEXT.match(t) and len(t.split()) <= 10:
            push(2.0 + 0.1 * depth, u, depth + 1, t, m, "link", "unit")
        elif (r := _subdomain_root(inst, u, cur_host)) and kind in ("home", "hub", "unit"):
            push(2.0 + 0.1 * depth, r, depth + 1, t or None, m, "link", "unit")
        elif kind == "hub" and t and parse.is_wordy(t) and len(t.split()) <= 6:
            push(2.2 + 0.1 * depth, u, depth + 1, t, m, "link", "unit")


def _catalog_walk(con, inst: Inst, left: list[int], max_seconds: float) -> int:
    """Only the course catalog: catalog.<domain>/ and the usual faculty-appendix paths (for rescans)."""
    if inst.prefix:
        return 0
    d0 = inst.domains[0]
    scheme = "https"
    root = net.get(f"https://catalog.{d0}/", "directory", inst.inst_id)
    left[0] -= 1
    if root.status == "failed":  # unreachable over HTTPS (some catalogs are http-only)
        root = net.get(f"http://catalog.{d0}/", "directory", inst.inst_id)
        left[0] -= 1
        scheme = None if root.status == "failed" else "http"
    seeds = [] if scheme is None else (
        [(f"{scheme}://catalog.{d0}/", "catalog")] + [(f"{scheme}://catalog.{d0}{g}", "catalog_list")
                                                     for g in catalog_guesses()])
    seeds = mapped_catalogs(inst.inst_id) + _own_site_catalog_seeds(con, inst) + seeds
    n = 0
    seen: set[str] = set()
    todo = list(seeds)
    t_end = time.monotonic() + max_seconds
    while todo and left[0] > 0 and time.monotonic() < t_end:
        url, kind = todo.pop(0)
        if url in seen:
            continue
        seen.add(url)
        left[0] -= 1
        p = net.get(url, "directory", inst.inst_id)
        if not p.ok or net.wall_reason(p):
            continue
        cat = parse.parse_catalog_text(net.read_text(p.url) or "")
        if len(cat) >= 5:
            n += _put_dir(con, inst, strip_paging(p.final_url), "Course catalog faculty", False, "catalog")
            continue
        if kind == "catalog" and p.html:
            for u, t in parse.page_links(p.html, p.final_url):
                if not in_scope(inst, u):
                    continue
                if ck := catalog_link(u):
                    todo.append((strip_paging(u), ck))
                elif urlsplit(u).hostname == urlsplit(p.final_url).hostname and (CATALOG_TEXT.match(t or "")
                                                                                 or DIR_TEXT.match(t or "")):
                    todo.append((strip_paging(u), "catalog_list"))
    return n


# Administrative-office hosts: never a faculty directory, but big sites that can eat the walk budget.
ADMIN_HOST = re.compile(
    r"^(finance|procurement|purchasing|ipo|it|its|oit|uhr|hr|humanresources|calendar|events?|budget|controller|"
    r"treasury|payroll|benefits|facilities|compliance|audit|policies|policy|ethics|risk|legal|counsel|"
    r"president|provost|research-?admin|grants|sponsored|osp|ora|registrar|bursar|parking|police|"
    r"transportation|security|emergency|communications|marketing|brand|ucm|news)\.", re.I)


def directory_seeds(inst_id: str) -> list[tuple[str, str | None, bool]]:
    """Agent 2's verified unit roots for this institution: [(url, unit, is_med)]."""
    import csv

    from .. import paths

    global _SEEDS
    if _SEEDS is None:
        m: dict[str, list] = {}
        f = paths.REF_DIR / "directory_seeds.csv"
        if f.exists():
            with open(f, newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    if r.get("url"):
                        m.setdefault(r["inst_id"], []).append(
                            (r["url"], r.get("unit") or None, (r.get("is_med") or "0").strip() in ("1", "true")))
        _SEEDS = m
    return list(_SEEDS.get(inst_id, []))


_SEEDS: dict | None = None


def mapped_catalogs(inst_id: str) -> list[tuple[str, str]]:
    """Catalog faculty URLs found for this institution by Agent 2's map (data/ref/catalogs.csv)."""
    import csv

    from .. import paths

    f = paths.REF_DIR / "catalogs.csv"
    if not f.exists():
        return []
    global _CATALOG_MAP
    if _CATALOG_MAP is None:
        m: dict[str, list] = {}
        with open(f, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("catalog_faculty_url") and r.get("kind") != "none":
                    m.setdefault(r["inst_id"], []).append((r["catalog_faculty_url"], "catalog_list"))
        _CATALOG_MAP = m
    return list(_CATALOG_MAP.get(inst_id, []))


_CATALOG_MAP: dict | None = None


def _own_site_catalog_seeds(con, inst: Inst) -> list[tuple[str, str]]:
    """Course-catalog links (catalog_link) on the institution's already-cached pages; faculty pages first."""
    found: dict[str, str] = {}
    for (url,) in con.execute("SELECT url FROM pages WHERE inst_id=? AND status='ok'", (inst.inst_id,)):
        for l in net.read_links(url) or []:
            u = l.get("href") if isinstance(l, dict) else (l[0] if isinstance(l, (list, tuple)) else l)
            if u and in_scope(inst, u) and (ck := catalog_link(u)):
                found.setdefault(strip_paging(u), ck)
    return sorted(found.items(), key=lambda x: x[1] != "catalog_list")
