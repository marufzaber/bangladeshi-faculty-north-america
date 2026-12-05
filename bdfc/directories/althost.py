"""Walled or failed main host (stfx.ca is behind Akamai and answers 403 to every client): never bypass it, but the
same domain often has reachable personal-site hosts (people.stfx.ca, faculty., personal., sites., users., www2., ...).

`fetch_alt_host_pages(con)`: for every institution whose homepage failed or was walled,
  1. probe the alternate hosts' roots (own robots.txt; a 404 root still means the host is alive; walls are skipped);
  2. for each non-keyword candidate at the institution, probe the obvious personal-site paths on the reachable hosts
     (/{first initial}{last}/, /{first}{last}/, /{first}.{last}/, /~slug/ ...); a page counts only when it names the person;
  3. keyword-scan accepted pages, follow one hop (CV / About), attach every accepted page to the candidate's urls and
     send it back to the verifier (status pending) when a page carries evidence.
"""
from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections import defaultdict
from urllib.parse import urlsplit

from . import net
from .parse import unwrap
from .profiles import _about_link, _followups, _kw, _norm, undergrad_fn

ALT_HOSTS = ["people", "faculty", "personal", "sites", "users", "www2", "home", "webpages", "homepages", "pages", "web"]
_TILDE_HOSTS = {"users", "www2", "home", "webpages", "homepages", "pages", "web"}
SCHOLARLY = ("openalex", "openalex_name", "orcid", "wikidata", "dblp")


def _fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).lower()


def slugs(name: str) -> list[str]:
    """Obvious personal-site folder names for 'First [Middle] Last'."""
    toks = [t for t in re.split(r"[^a-z]+", _fold(name)) if t]
    if len(toks) < 2:
        return []
    f, l = toks[0], toks[-1]
    out = [f[0] + l, f + l, f + "." + l, f + "_" + l, l, f + "-" + l]
    return list(dict.fromkeys(x for x in out if len(x) >= 3))


def names_person(text: str | None, name: str) -> bool:
    """The page names the person: surname and first name (or its initial followed by a dot/space) are in the text."""
    toks = [t for t in re.split(r"[^a-z]+", _fold(name)) if t]
    if len(toks) < 2 or not text:
        return False
    t = _fold(text)
    return toks[-1] in t and (toks[0] in t)


def is_listing(text: str | None) -> bool:
    """A web-server folder listing (IIS 'To Parent Directory', Apache 'Index of /')."""
    return bool(text) and bool(re.search(r"\[To Parent Directory\]|^Index of /|Parent Directory", text[:2000], re.M))


def fetch_alt_host_pages(con, inst_ids: list[str] | None = None, *, limit_candidates: int | None = None) -> dict:
    return asyncio.run(_afetch(con, inst_ids, limit_candidates))


async def _afetch(con, inst_ids, limit_candidates):
    from bdfc.scholarly.gate import decide_many

    kw = _kw()
    undergrad = undergrad_fn(kw)
    stats: dict = defaultdict(int)
    q = ("SELECT inst_id, primary_domain FROM institutions WHERE crawl_status IN ('failed','blocked') "
         "AND status_reason LIKE 'homepage%'")
    insts = {r["inst_id"]: r["primary_domain"] for r in con.execute(q) if not inst_ids or r["inst_id"] in inst_ids}
    stats["walled_or_failed_institutions"] = len(insts)
    cands: dict[str, list] = defaultdict(list)
    for r in con.execute(f"SELECT cand_id, inst_id, name, urls FROM candidates WHERE source IN "
                         f"({','.join('?' * len(SCHOLARLY))}) AND inst_id IS NOT NULL", SCHOLARLY):
        if r["inst_id"] in insts:
            cands[r["inst_id"]].append(r)
    insts = {i: d for i, d in insts.items() if cands.get(i)}
    stats["with_candidates"] = len(insts)
    # 1. probe alternate host roots
    probe_inst = {_norm(f"https://{h}.{d}/"): i for i, d in insts.items() for h in ALT_HOSTS}
    alive: dict[str, list[str]] = defaultdict(list)       # inst -> reachable hosts
    async for p in net.astream((u, "directory", i) for u, i in probe_inst.items()):
        if p.ok or (p.http_status in (404, 410) and p.status != "robots_disallowed"):
            alive[probe_inst[p.url]].append(urlsplit(p.url).hostname)
    stats["institutions_with_alt_host"] = len(alive)
    stats["alt_hosts_reachable"] = sum(len(v) for v in alive.values())
    # 2. candidate probes
    before = {c["cand_id"] for i in alive for c in cands[i]
              if decide_many(con, [c["cand_id"]], record=False).get(c["cand_id"], (False,))[0]}
    want: dict[str, list] = {}
    n = 0
    for i, hosts in alive.items():
        for c in cands[i]:
            if limit_candidates and n >= limit_candidates:
                break
            n += 1
            have = set(json.loads(c["urls"] or "[]"))
            for h in hosts:
                for s in slugs(c["name"]):
                    for pre in (("", "~") if h.split(".")[0] in _TILDE_HOSTS else ("",)):
                        u = f"https://{h}/{pre}{s}/"
                        if u not in have:
                            want[u] = [c, i]
    stats["candidates_probed"] = n
    stats["probe_urls"] = len(want)
    accepted: dict[str, dict] = {}
    todo = {u: want[u] for u in want}
    seen = set(todo)
    for rnd in range(3):   # round 0: the slug folders; rounds 1-2: inside folder listings ("[To Parent Directory]")
        nxt: dict[str, list] = {}
        async for p in net.astream((u, "homepage", todo[u][1]) for u in todo):
            stats[f"probe_{p.status}"] += 1
            if not p.ok:
                continue
            c = todo[p.url][0]
            text = net.read_text(p.url)
            if names_person(text, c["name"]):
                accepted[p.url] = {"cand": c, "inst": todo[p.url][1],
                                   "hit": kw.scan_page(con, p.url) or undergrad(text or "")}
            elif is_listing(text) and rnd < 2:   # a bare folder listing of the person's own site: look inside
                stats["folder_listings"] += 1
                base = p.url if p.url.endswith("/") else p.url + "/"
                n_added = 0
                for l in net.read_links(p.url) or []:
                    h = _norm(l.get("href") or "")
                    if (h and h.startswith(base) and h != base and h not in seen and n_added < 25
                            and (h.endswith("/") or re.search(r"\.(html?|php|aspx?|pdf)$", h, re.I))):
                        seen.add(h)
                        nxt[h] = todo[p.url]
                        n_added += 1
            else:
                stats["probe_not_the_person"] += 1
        todo = nxt
        if not todo:
            break
    stats["person_pages_found"] = len(accepted)
    # 3. one hop: CV / About on the person's own site
    hop: dict[str, dict] = {}
    for u, a in accepted.items():
        links = net.read_links(u)
        for fu in [x for x, _ in _followups(links, u, a["cand"]["name"])] + [_about_link(links, u)]:
            n_ = _norm(fu) if fu else None
            if n_ and n_ not in accepted and not con.execute("SELECT 1 FROM pages WHERE url=?", (n_,)).fetchone():
                hop[n_] = a
    async for p in net.astream((u, "homepage", a["inst"]) for u, a in hop.items()):
        stats[f"hop_{p.status}"] += 1
        if p.ok:
            hit = kw.scan_page(con, p.url) or undergrad(net.read_text(p.url) or "")
            accepted[p.url] = {"cand": hop[p.url]["cand"], "inst": hop[p.url]["inst"], "hit": hit}
    # attach + reset
    ev = set()
    for u, a in accepted.items():
        cid = a["cand"]["cand_id"]
        r = con.execute("SELECT urls FROM candidates WHERE cand_id=?", (cid,)).fetchone()
        old = json.loads(r["urls"] or "[]")
        if u not in old:
            con.execute("UPDATE candidates SET urls=? WHERE cand_id=?", (json.dumps(old + [u]), cid))
            stats["pages_attached"] += 1
        stats["bd_hit_pages"] += bool(a["hit"])
        if a["hit"]:
            ev.add(cid)
    for cid in ev:
        con.execute("UPDATE candidates SET status='pending' WHERE cand_id=? AND status IN ('verified','error','insufficient')", (cid,))
    stats["candidates_with_evidence"] = len(ev)
    con.commit()
    if ev:
        after = decide_many(con, list(ev), record=False)
        stats["candidates_newly_passing_gate"] = sum(1 for c in ev if after.get(c, (False,))[0] and c not in before)
    return dict(stats)
