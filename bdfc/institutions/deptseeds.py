"""Find department sites (cs.<domain>, www.ece.<domain>, ...) that directory discovery never reached.

For each institution x core department: guess hostnames under the institution's registrable domains,
keep those that resolve in DNS, fetch the host root through bdfc.crawler (robots, UA, pacing, cache; page_type
'directory'), and accept it only if (a) it was not redirected to another host and (b) the start of its
text names the department. Then look for the department's own faculty/people page and keep it too.
Results append to data/ref/directory_seeds.csv (inst_id,url,unit,is_med,note,checked_at); an institution x
department already present (note 'dept:<key>') is skipped, so reruns resume.
"""
from __future__ import annotations

import asyncio
import csv
import json
import re
import socket
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .. import db, paths
from ..crawler.fetch import Crawler, read_links, read_text
from ..crawler.locks import registrable_domain
from ..util import now_iso
from .deptgaps import DEPTS, _RX, MIN_LISTINGS, coverage

SEED_COLS = ["inst_id", "url", "unit", "is_med", "note", "checked_at"]
PEOPLE_RX = re.compile(r"^\W*(our |meet (the |our )?)?(faculty|people|directory|faculty (&|and) staff|"
                       r"faculty (directory|profiles?|members)|people directory|professors)\W*$", re.I)
PEOPLE_PATH = re.compile(r"/(faculty|people|directory|our-people|faculty-staff)(/|\.\w+)?$", re.I)
MED_KEYS = {"Medicine", "Pharmacy", "PublicHealth"}


def seeds_path() -> Path:
    return paths.REF_DIR / "directory_seeds.csv"


async def resolves(host: str) -> bool:
    try:
        await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, 443), 8)
        return True
    except (OSError, socket.gaierror, asyncio.TimeoutError):
        return False


def same_site(a: str, b: str) -> bool:
    n = lambda h: (h or "").lower().removeprefix("www.")
    return n(urlsplit(a).hostname) == n(urlsplit(b).hostname)


async def find_dept(c: Crawler, inst: dict, key: str, parents: list[str], wildcard: set[str]) -> list[dict]:
    iid, rx = inst["inst_id"], _RX[key]
    cands = []
    for reg in parents:
        for lab in DEPTS[key][1]:
            cands += [f"{lab}.{reg}", f"www.{lab}.{reg}"]
    out = []
    for host in cands:
        reg = registrable_domain(host)
        if reg not in wildcard and not await resolves(host):
            continue
        r = await c.afetch(f"https://{host}/", "directory", iid)
        if r.status == "failed":  # often a transient robots.txt/connect timeout under load: retry once
            await asyncio.sleep(3)
            r = await c.afetch(f"https://{host}/", "directory", iid, force=True)
        if not r.ok or not same_site(r.url, f"https://{host}/"):
            continue
        txt = (read_text(r.requested_url) or "")[:1200]
        if not rx.search(txt):
            continue
        ts = now_iso()
        note = f"dept:{key} (Agent 2 deptseeds)"
        out.append({"inst_id": iid, "url": r.url, "unit": f"{key} department", "is_med": int(key in MED_KEYS),
                    "note": note, "checked_at": ts})
        best = None
        for l in read_links(r.requested_url) or []:
            href, text = l.get("href", ""), (l.get("text") or "").strip()
            if not href.startswith("http") or not same_site(href, r.url):
                continue
            score = 2 if PEOPLE_RX.match(text) else 1 if PEOPLE_PATH.search(urlsplit(href).path) else 0
            if score and (best is None or score > best[0]):
                best = (score, href.split("#")[0])
        if best and best[1] != r.url:
            p = await c.afetch(best[1], "directory", iid)
            if p.ok:
                out.append({**out[0], "url": p.url, "unit": f"{key} faculty/people"})
        break  # first host that validates is the department's site
    return out


async def run(con, inst_ids: list[str], keys: list[str] | None = None, only_gaps: bool = True, parallel: int = 10):
    sp = seeds_path()
    have = set()
    if sp.exists():
        with open(sp, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                m = re.search(r"dept:(\w+)", r["note"])
                if m:
                    have.add((r["inst_id"], m.group(1)))
    new = not sp.exists()
    fh = open(sp, "a", encoding="utf-8", newline="")
    w = csv.DictWriter(fh, SEED_COLS)
    if new:
        w.writeheader()
    sem = asyncio.Semaphore(parallel)
    stats = {"hosts": 0, "inst": 0}
    async with Crawler(concurrency=24) as c:
        async def one(iid):
            row = con.execute("SELECT inst_id, primary_domain, extra_domains FROM institutions WHERE inst_id=?", (iid,)).fetchone()
            inst = dict(row)
            parents = list(dict.fromkeys(registrable_domain(d) for d in
                                         [inst["primary_domain"], *json.loads(inst["extra_domains"] or "[]")]))
            cov = coverage(con, iid) if only_gaps else {}
            want = [k for k in (keys or DEPTS) if (iid, k) not in have and cov.get(k, 0) < MIN_LISTINGS]
            wildcard = set()
            for reg in parents:
                if await resolves(f"{uuid.uuid4().hex[:12]}.{reg}"):
                    wildcard.add(reg)
            async with sem:
                for k in want:
                    try:
                        rows = await find_dept(c, inst, k, parents, wildcard)
                    except Exception as e:  # noqa: BLE001
                        print(iid, k, "error", type(e).__name__, e, file=sys.stderr, flush=True)
                        continue
                    if rows:
                        w.writerows(rows)
                        fh.flush()
                        stats["hosts"] += 1
            stats["inst"] += 1
            print(iid, f"{stats['inst']}/{len(inst_ids)}", "hosts so far", stats["hosts"], flush=True)
        await asyncio.gather(*(one(i) for i in inst_ids))
    fh.close()
    return stats


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--tiers", nargs="*", default=["R1"])
    ap.add_argument("--min-est", type=int, default=300)
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--all-depts", action="store_true", help="ignore existing listings coverage")
    ap.add_argument("--parallel", type=int, default=10)
    a = ap.parse_args(argv)
    con = db.connect()
    if a.only:
        ids = a.only
    else:
        ids = [r[0] for r in con.execute(
            f"SELECT inst_id FROM institutions WHERE est_faculty>=? AND tier IN ({','.join('?' * len(a.tiers))}) "
            "ORDER BY est_faculty DESC", (a.min_est, *a.tiers))]
    print(asyncio.run(run(con, ids, only_gaps=not a.all_depts, parallel=a.parallel)))


if __name__ == "__main__":
    main()
