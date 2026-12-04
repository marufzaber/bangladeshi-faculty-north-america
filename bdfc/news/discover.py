"""Find new-faculty announcement URLs for one institution within a page budget (sitemap-first)."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .. import crawler
from ..directories.parse import more_pages as parse_more
from ..util import domain_of

_STRONG = re.compile(
    r"(\bnew(?:est)?\b.*\b(faculty|professors?)\b|\b(faculty|professors?)\b.*\bnew(?:est)?\b.*\b(join|welcom|hire)|"
    r"\b(welcom\w*|meet|introduc\w*)\b.*\b(faculty|professors?)\b|\bfaculty spotlight\b|\bprofessor spotlight\b|"
    r"\bspotlight\b.*\b(assistant|associate) professor\b|\b(assistant|associate|clinical|teaching|research) professors? "
    r"\w+ \w+ (joins?|joined|arrives?)\b|\bjoins?\b.*\bas (an? )?(assistant|associate|clinical|teaching|research)?\s*professor\b|"
    r"\bjoin(?:s|ed)?\b.*\b(assistant|associate|clinical|teaching|research) professor\b|"
    r"\bincoming faculty\b|\bfaculty (hires|arrivals|additions)\b)", re.I)
_NOT = re.compile(r"(secretary|student|alumn|undergrad|\bstaff\b|commencement|retire|emerit|in memoriam|obituar|\baward|grant\b|"
                  r"organization|\bclub\b|lizard|\bfund\b|fellowship|\bcohort\b|secretary of the faculty)", re.I)


class _Slug:
    @staticmethod
    def search(path: str):
        slug = path.rsplit("/", 1)[-1].replace("-", " ").replace("_", " ")
        return slug if _STRONG.search(slug) and not _NOT.search(slug) else None


SLUG = _Slug()
NEWSISH = re.compile(r"/(news|stories|story|articles?|blog|posts?|press|updates|announcements|magazine|spotlight|"
                     r"faculty-news|department-news)\b", re.I)
MAX_HOSTS = 6
INDEX_PATHS = ("/news", "/news/", "/news-events", "/news/faculty", "/news/tag/faculty", "/tag/faculty",
               "/news/category/faculty", "/about/news", "/stories")
MAX_INDEX_PAGES = 4
MIN_YEAR = 2024


def _year_ok(url: str, lastmod: str | None = None) -> bool:
    ys = [int(y) for y in re.findall(r"/(20[12]\d)(?:/|-)", urlsplit(url).path)]
    if ys:                      # the URL's own year beats lastmod (sitemaps get touched in bulk)
        return max(ys) >= MIN_YEAR
    if lastmod and lastmod[:4].isdigit():
        return int(lastmod[:4]) >= MIN_YEAR
    return True


def wanted(url: str, lastmod: str | None = None) -> bool:
    p = urlsplit(url)
    return bool(SLUG.search(p.path)) and _year_ok(url, lastmod) and not p.path.lower().endswith((".pdf", ".jpg", ".png"))


def hosts_for(con, inst_id: str, primary: str) -> list[str]:
    """Central site plus the department hosts with the most directory listings (they run their own news)."""
    seen = [primary if primary.startswith("www.") else f"www.{primary}"]
    by_host: dict[str, int] = {}
    for url, n in con.execute("SELECT d.dir_url, count(l.listing_id) FROM directories d "
                              "LEFT JOIN listings l ON l.dir_url=d.dir_url WHERE d.inst_id=? GROUP BY d.dir_url", (inst_id,)):
        h = (urlsplit(url).hostname or "").lower()
        by_host[h] = by_host.get(h, 0) + (n or 0)
    for h, n in sorted(by_host.items(), key=lambda kv: -kv[1]):
        if n >= 5 and h not in seen and h.removeprefix("www.") != primary and len(seen) < MAX_HOSTS:
            seen.append(h)
    return seen


def parse_sitemap(xml: str) -> tuple[list[tuple[str, str | None]], list[str]]:
    """(urls with lastmod, child sitemap urls)."""
    urls, kids = [], []
    for m in re.finditer(r"<(url|sitemap)>(.*?)</\1>", xml, re.S | re.I):
        loc = re.search(r"<loc>\s*(.*?)\s*</loc>", m.group(2), re.S)
        if not loc:
            continue
        lm = re.search(r"<lastmod>\s*(.*?)\s*</lastmod>", m.group(2), re.S)
        (kids if m.group(1).lower() == "sitemap" else urls).append(
            loc.group(1).replace("&amp;", "&") if m.group(1).lower() == "sitemap" else
            (loc.group(1).replace("&amp;", "&"), lm.group(1) if lm else None))
    return urls, kids


def discover(con, inst_id: str, primary: str, budget: int = 30, fetch=None) -> list[str]:
    """Returns up to `budget` URLs worth fetching as news. Sitemap/index fetches count toward the budget:
    at most a third of it is spent on discovery."""
    fetch = fetch or (lambda u, t="directory": crawler.fetch(u, t, inst_id, con=con))
    spent, found = 0, []
    disc_cap = max(3, budget // 2)

    def get(u):
        nonlocal spent
        spent += 1
        return fetch(u)

    for host in hosts_for(con, inst_id, primary):
        if spent >= disc_cap or len(found) >= budget - disc_cap:
            break
        base = f"https://{host}"
        try:
            maps = crawler.robots_sitemaps(base + "/")[:2] or [base + "/sitemap.xml"]
        except Exception:  # noqa: BLE001 - robots unreachable: skip host
            continue
        queue, hit = list(maps), False
        while queue and spent < disc_cap:
            r = get(queue.pop(0))
            xml = (r.html or crawler.read_html(r.requested_url) or "") if r.ok else ""
            urls, kids = parse_sitemap(xml)
            for u, lm in urls:
                if wanted(u, lm):
                    found.append(u)
                    hit = True
            queue += [k for k in kids if NEWSISH.search(k) or re.search(r"(news|post|page|article|stor)", k, re.I)][:2]
        if len(found) < 3 and spent < disc_cap:               # thin sitemap: walk the news index + tag pages
            for path in INDEX_PATHS:
                if spent >= disc_cap:
                    break
                r = get(base + path)
                if not r.ok:
                    continue
                pages, queue = [r], []
                try:
                    queue = list(parse_more(r.html or crawler.read_html(r.requested_url) or "", r.url))[:MAX_INDEX_PAGES]
                except Exception:  # noqa: BLE001 - odd markup must not stop discovery
                    pass
                for q in queue:
                    if spent >= disc_cap:
                        break
                    rq = get(q)
                    if rq.ok:
                        pages.append(rq)
                for pg in pages:
                    for l in (crawler.read_links(pg.requested_url) or []):
                        if wanted(l["href"]) and domain_of(l["href"]).endswith(primary):
                            found.append(l["href"])
                if len(found) >= 3:
                    break
    out, seen = [], set()
    for u in found:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out[: budget - spent]
