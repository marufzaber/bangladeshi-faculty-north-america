#!/usr/bin/env python3
"""Build the static website for the Bangladeshi faculty list from data/faculty.csv.

Output: _site/ (index with client-side search, one page per university, undergrad school, field and US state,
sitemap.xml, robots.txt). Standard library only; GitHub Actions runs it on every push.
Usage: python3 web/build.py [output_dir]
"""
from __future__ import annotations

import csv
import html
import json
import re
import shutil
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "_site"
CFG = json.loads((WEB / "config.json").read_text())
BASE = CFG["base_path"].rstrip("/")          # e.g. /bangladeshi-faculty-north-america
SITE = CFG["site_url"].rstrip("/")           # absolute origin + base, for canonical links and sitemap
REPO = CFG["repo_url"]

FIELD_SLUGS = {
    "Engineering": "engineering", "Computer Science": "computer-science", "Natural Sciences": "natural-sciences",
    "Medicine & Health": "medicine-and-health", "Social Sciences": "social-sciences", "Business": "business",
    "Humanities": "humanities", "Education": "education", "Law": "law", "Other": "other-fields",
}
FIELD_TITLES = {"Medicine & Health": "Medicine and Health", "Other": "Other Fields"}
SHORT = {  # common short names Bangladeshi students search with
    "Bangladesh University of Engineering and Technology": "BUET",
    "Khulna University of Engineering and Technology": "KUET",
    "Rajshahi University of Engineering and Technology": "RUET",
    "Chittagong University of Engineering and Technology": "CUET",
    "Dhaka University of Engineering and Technology": "DUET",
    "Shahjalal University of Science and Technology": "SUST",
    "Islamic University of Technology": "IUT",
    "Bangladesh Agricultural University": "BAU",
    "North South University": "NSU",
    "BRAC University": "BRACU",
    "University of Dhaka": "DU",
    "Jahangirnagar University": "JU",
    "University of Rajshahi": "RU",
    "University of Chittagong": "CU",
    "Military Institute of Science and Technology": "MIST",
    "Ahsanullah University of Science and Technology": "AUST",
    "American International University-Bangladesh": "AIUB",
    "East West University": "EWU",
    "Independent University, Bangladesh": "IUB",
    "Dhaka Medical College": "DMC",
}


def slug(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower().replace("&", "and")).strip("-")
    return s or "x"


def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def field_rules():
    with open(ROOT / "data/ref/field_taxonomy.csv", newline="", encoding="utf-8") as f:
        rows = sorted(csv.DictReader(f), key=lambda r: int(r["order"]))
    return [(r["field"], re.compile(r["pattern"], re.IGNORECASE)) for r in rows]


RULES = field_rules()


def field_of(*texts) -> str:
    for t in texts:
        if t and t.strip():
            t = t.replace("’", "'")
            for field, rx in RULES:
                if rx.search(t):
                    return field
    return "Other"


def load():
    states = {}
    rtype = {}
    with open(ROOT / "data/us_universities.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            states[r["institution"]] = r["state"]
            rtype[r["institution"]] = r["type"]
    rows = []
    with open(ROOT / "data/faculty.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            r = {k: " ".join((v or "").split()) for k, v in r.items()}
            r["field"] = field_of(r["department"], r["title"])
            r["state"] = states.get(r["institution"], "") if r["country"] == "US" else ""
            r["rtype"] = rtype.get(r["institution"], "")
            r["url"] = r["profile_url"] or r["evidence_url"]
            rows.append(r)
    rows.sort(key=lambda r: (r["institution"], r["name"]))
    return rows


# ---------- HTML ----------

CSS_V = "1"


def page(title, desc, path, body, *, h1=None, crumbs=None, jsonld=None) -> str:
    canon = f"{SITE}{path}"
    crumbs_html = ""
    if crumbs:
        parts = [f'<a href="{BASE}/">Home</a>'] + [f'<a href="{BASE}{u}">{esc(t)}</a>' if u else esc(t) for t, u in crumbs]
        crumbs_html = f'<nav class="crumbs">{" › ".join(parts)}</nav>'
    ld = f'<script type="application/ld+json">{json.dumps(jsonld)}</script>' if jsonld else ""
    ga = ""
    if CFG.get("goatcounter"):
        ga = (f'<script data-goatcounter="https://{esc(CFG["goatcounter"])}.goatcounter.com/count" '
              'async src="//gc.zgo.at/count.js"></script>')
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
<link rel="canonical" href="{esc(canon)}">
<meta property="og:title" content="{esc(title)}"><meta property="og:description" content="{esc(desc)}">
<meta property="og:type" content="website"><meta property="og:url" content="{esc(canon)}">
<meta name="twitter:card" content="summary">
<link rel="stylesheet" href="{BASE}/style.css?v={CSS_V}">
{ld}{ga}
</head><body>
<header class="top"><a class="brand" href="{BASE}/">🇧🇩 Bangladeshi Professors <span>in the USA &amp; Canada</span></a>
<nav><a href="{BASE}/#search">Search</a><a href="{BASE}/universities/">Universities</a><a href="{BASE}/from/">By BD alma mater</a><a href="{BASE}/states/">By state</a>{pack_nav()}</nav></header>
<main>{crumbs_html}{f"<h1>{esc(h1)}</h1>" if h1 else ""}
{body}
</main>
<footer><p>Compiled from public university web pages; every entry links to its source.
<a href="{REPO}">Data and code on GitHub</a> · <a href="{REPO}/blob/main/METHODOLOGY.md">Methodology</a> ·
<a href="{REPO}/blob/main/CORRECTIONS.md">Request a correction or removal</a> ·
<a href="{BASE}/data/faculty.csv">Download CSV</a></p>
<p>Updated {date.today():%B %-d, %Y}.</p></footer>
</body></html>"""


def pack_nav() -> str:
    return f'<a class="navcta" href="{BASE}/outreach-pack/">Outreach Pack</a>' if CFG.get("pack_url") else ""


def pack_box(context: str = "") -> str:
    if not CFG.get("pack_url"):
        return ""
    return f"""<aside class="cta"><div><strong>Applying for an MS or PhD{esc(context)}?</strong>
<p>The <b>Professor Outreach Pack</b> adds each professor's research areas, Google Scholar and lab links,
and who says they are recruiting students. It comes with cold-email templates written for Bangladeshi applicants
and a spreadsheet to track replies. {esc(CFG.get("pack_price", ""))}, one-time.</p></div>
<a class="btn" href="{BASE}/outreach-pack/">See what's inside →</a></aside>"""


def table(rows, show_inst=True, show_ug=True) -> str:
    head = "<tr><th>Name</th>" + ("<th>University</th>" if show_inst else "") + \
           "<th>Department</th><th>Title</th>" + ("<th>Undergrad in Bangladesh</th>" if show_ug else "") + "</tr>"
    out = []
    for r in rows:
        name = f'<a href="{esc(r["url"])}" rel="nofollow noopener" target="_blank">{esc(r["name"])}</a>' if r["url"] else esc(r["name"])
        inst = f'<td><a href="{BASE}/university/{slug(r["institution"])}/">{esc(r["institution"])}</a></td>' if show_inst else ""
        ug = r["undergrad_institution"]
        ugc = f'<a href="{BASE}/from/{slug(ug)}/">{esc(ug)}</a>' if ug else ""
        ugcell = f"<td>{ugc}</td>" if show_ug else ""
        out.append(f"<tr><td>{name}</td>{inst}<td>{esc(r['department'])}</td><td>{esc(r['title'])}</td>{ugcell}</tr>")
    return f'<div class="tw"><table>{head}{"".join(out)}</table></div>'


def link_list(items, prefix) -> str:
    return '<ul class="cols">' + "".join(
        f'<li><a href="{BASE}/{prefix}/{slug(k)}/">{esc(k)}</a> <span>{n}</span></li>' for k, n in items) + "</ul>"


def write(path: str, content: str):
    p = OUT / path.strip("/") / "index.html" if not path.endswith(".html") else OUT / path.strip("/")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def fmt_list(names, n=3):
    names = list(names)[:n]
    return ", ".join(names[:-1]) + (" and " if len(names) > 1 else "") + names[-1] if names else ""


def build():
    rows = load()
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    shutil.copy(WEB / "style.css", OUT / "style.css")
    (OUT / "data").mkdir()
    shutil.copy(ROOT / "data/faculty.csv", OUT / "data/faculty.csv")
    (OUT / ".nojekyll").write_text("")

    total = len(rows)
    n_inst = len({r["institution"] for r in rows})
    n_us = sum(r["country"] == "US" for r in rows)
    by_inst = defaultdict(list)
    by_ug = defaultdict(list)
    by_field = defaultdict(list)
    by_state = defaultdict(list)
    for r in rows:
        by_inst[r["institution"]].append(r)
        if r["undergrad_institution"]:
            by_ug[r["undergrad_institution"]].append(r)
        by_field[r["field"]].append(r)
        if r["state"]:
            by_state[r["state"]].append(r)
    paths = ["/"]

    # search index (compact arrays)
    idx = [[r["name"], r["institution"], r["department"], r["title"], r["undergrad_institution"],
            r["country"], r["state"], r["field"], r["url"], slug(r["institution"])] for r in rows]
    (OUT / "faculty.json").write_text(json.dumps(idx, separators=(",", ":")), encoding="utf-8")

    # ---- home
    top_ug = Counter({k: len(v) for k, v in by_ug.items()}).most_common(12)
    top_inst = Counter({k: len(v) for k, v in by_inst.items()}).most_common(12)
    fields = sorted(by_field.items(), key=lambda kv: -len(kv[1]))
    field_opts = "".join(f'<option value="{esc(f)}">{esc(FIELD_TITLES.get(f, f))} ({len(v)})</option>' for f, v in fields)
    ug_opts = "".join(f'<option value="{esc(k)}">{esc(SHORT.get(k, k))} ({n})</option>'
                      for k, n in Counter({k: len(v) for k, v in by_ug.items()}).most_common() if n >= 3)
    st_opts = "".join(f'<option value="{esc(s)}">{esc(s)} ({len(v)})</option>' for s, v in sorted(by_state.items()))
    field_cards = "".join(
        f'<a class="card" href="{BASE}/field/{FIELD_SLUGS[f]}/"><b>{len(v)}</b><span>{esc(FIELD_TITLES.get(f, f))}</span></a>'
        for f, v in fields)
    home = f"""
<section class="hero"><h1>Find Bangladeshi professors at universities in the USA and Canada</h1>
<p>{total:,} Bangladeshi-origin faculty at {n_inst} universities ({n_us:,} in the US, {total - n_us} in Canada).
Search by name, university, department, state or where they studied in Bangladesh. Useful for MS and PhD applicants
looking for an advisor, and for anyone looking for mentors.</p></section>
<section id="search" class="search">
<input id="q" type="search" placeholder="Try: BUET computer science Texas, or a name, or a university" autocomplete="off" autofocus>
<div class="filters">
<select id="f-field"><option value="">All fields</option>{field_opts}</select>
<select id="f-ug"><option value="">Any BD alma mater</option>{ug_opts}</select>
<select id="f-state"><option value="">Any US state / Canada</option><option value="__CA">Canada</option>{st_opts}</select>
<select id="f-title"><option value="">Any title</option><option value="assistant">Assistant Professor</option><option value="associate">Associate Professor</option><option value="full">Professor (full)</option></select>
</div>
<p id="count" class="muted"></p>
<div class="tw"><table id="res"><thead><tr><th>Name</th><th>University</th><th>Department</th><th>Title</th><th>Undergrad in Bangladesh</th></tr></thead><tbody></tbody></table></div>
<button id="more" class="btn ghost" hidden>Show more</button>
</section>
{pack_box()}
<section><h2>Browse by field</h2><div class="cards">{field_cards}</div></section>
<section><h2>Where they did their undergrad in Bangladesh</h2>{link_list(top_ug, "from")}
<p><a href="{BASE}/from/">All Bangladeshi universities →</a></p></section>
<section><h2>Universities with the most Bangladeshi faculty</h2>{link_list(top_inst, "university")}
<p><a href="{BASE}/universities/">All {n_inst} universities →</a> · <a href="{BASE}/states/">By US state →</a></p></section>
<section class="faq"><h2>Questions</h2>
<details><summary>How was this list made?</summary><p>An automated census read public faculty directories and profile pages
at US and Canadian universities and kept people whose pages show Bangladeshi origin, for example a degree from a
Bangladeshi university. Each row links to the page that supports it. See the <a href="{REPO}/blob/main/METHODOLOGY.md">methodology</a>.</p></details>
<details><summary>I'm applying for a PhD. How should I contact a professor?</summary><p>Read two or three of their recent papers first,
then send a short email (under 150 words): who you are, which of their projects you want to work on and why, and one
concrete result of yours. Attach a CV. Don't send the same email to everyone; professors notice.</p></details>
<details><summary>Someone is missing or listed wrongly</summary><p>Please <a href="{REPO}/blob/main/CORRECTIONS.md">request an addition, correction or removal</a>.
Removals are honored without questions.</p></details>
</section>
<script>window.BASE={json.dumps(BASE)};</script>
<script src="{BASE}/search.js?v={CSS_V}" defer></script>"""
    write("/", page(f"Bangladeshi Professors in the USA and Canada: {total:,} Faculty, Searchable",
                    f"Search {total:,} Bangladeshi-origin professors at {n_inst} US and Canadian universities by university, "
                    f"field, state or Bangladeshi alma mater (BUET, DU, KUET, SUST...). For MS/PhD applicants seeking advisors.",
                    "/", home,
                    jsonld={"@context": "https://schema.org", "@type": "Dataset",
                            "name": "Bangladeshi-origin professors in the USA and Canada",
                            "description": f"{total} Bangladeshi-origin faculty at {n_inst} universities, with source links.",
                            "url": SITE + "/", "license": f"{REPO}/blob/main/DATA-LICENSE"}))
    shutil.copy(WEB / "search.js", OUT / "search.js")

    # ---- universities
    for inst, rs in by_inst.items():
        s = slug(inst)
        where = rs[0]["state"] or ("Canada" if rs[0]["country"] == "CA" else "")
        fc = Counter(r["field"] for r in rs).most_common(3)
        fdesc = fmt_list([FIELD_TITLES.get(f, f).lower() for f, _ in fc])
        n = len(rs)
        intro = (f"<p>{n} Bangladeshi-origin {'professor' if n == 1 else 'faculty members'} at {esc(inst)}"
                 f"{', ' + esc(where) if where else ''}{', mostly in ' + esc(fdesc) if n > 2 else ''}.</p>")
        sib = ""
        if rs[0]["state"]:
            others = sorted({r["institution"] for r in by_state[rs[0]["state"]]} - {inst})[:12]
            if others:
                sib = (f'<h2>Other universities in {esc(rs[0]["state"])}</h2><ul class="cols">' +
                       "".join(f'<li><a href="{BASE}/university/{slug(o)}/">{esc(o)}</a></li>' for o in others) + "</ul>")
        body = intro + table(rs, show_inst=False) + pack_box(f" at {inst}") + sib
        crumbs = [("Universities", "/universities/")] + ([(rs[0]["state"], f"/state/{slug(rs[0]['state'])}/")] if rs[0]["state"] else []) + [(inst, None)]
        write(f"/university/{s}/", page(f"Bangladeshi Professors at {inst} ({n})",
                                         f"{n} Bangladeshi-origin faculty at {inst}{', ' + where if where else ''}: names, departments, "
                                         f"titles and where they studied in Bangladesh, with links to their profiles.",
                                         f"/university/{s}/", body, h1=f"Bangladeshi professors at {inst}", crumbs=crumbs))
        paths.append(f"/university/{s}/")
    inst_sorted = sorted(by_inst.items(), key=lambda kv: kv[0])
    body = "<p>Every university with at least one Bangladeshi-origin faculty member, alphabetically.</p>" + \
           link_list([(k, len(v)) for k, v in inst_sorted], "university")
    write("/universities/", page(f"US and Canadian Universities with Bangladeshi Professors ({n_inst})",
                                 f"All {n_inst} US and Canadian universities with Bangladeshi-origin faculty, with counts.",
                                 "/universities/", body, h1="Universities with Bangladeshi faculty", crumbs=[("Universities", None)]))
    paths.append("/universities/")

    # ---- undergrad institutions
    for ug, rs in by_ug.items():
        s = slug(ug)
        short = SHORT.get(ug)
        label = f"{ug} ({short})" if short else ug
        n = len(rs)
        fc = Counter(r["field"] for r in rs).most_common(3)
        tops = Counter(r["institution"] for r in rs).most_common(3)
        intro = (f"<p>{n} {'professor' if n == 1 else 'professors'} at US and Canadian universities did their undergraduate degree at "
                 f"{esc(label)}. Fields: {esc(fmt_list([FIELD_TITLES.get(f, f).lower() for f, _ in fc]))}."
                 + (f" Most at {esc(fmt_list([t for t, _ in tops]))}." if n > 3 else "") + "</p>")
        rs2 = sorted(rs, key=lambda r: (r["field"], r["institution"]))
        body = intro + table(rs2, show_ug=False) + pack_box()
        kw = f"{short} alumni" if short else f"{ug} alumni"
        write(f"/from/{s}/", page(f"{kw.title() if not short else kw} Professors in the USA and Canada ({n})",
                                  f"{n} professors in the USA and Canada who studied at {label}: universities, departments and titles, "
                                  f"with links to profiles. Find {short or ug} alumni faculty to contact for MS/PhD admission.",
                                  f"/from/{s}/", body, h1=f"{label} alumni who are professors in the USA and Canada",
                                  crumbs=[("By BD alma mater", "/from/"), (short or ug, None)]))
        paths.append(f"/from/{s}/")
    ug_sorted = Counter({k: len(v) for k, v in by_ug.items()}).most_common()
    body ="<p>Bangladeshi universities and colleges where the faculty did their undergraduate degree.</p><ul class=\"cols\">" + "".join(
        f'<li><a href="{BASE}/from/{slug(k)}/">{esc(k)}{" (" + SHORT[k] + ")" if k in SHORT else ""}</a> <span>{n}</span></li>'
        for k, n in ug_sorted) + "</ul>"
    write("/from/", page("Bangladeshi University Alumni Who Are Professors in the USA and Canada",
                         "BUET, Dhaka University, KUET, SUST, IUT and other Bangladeshi university alumni teaching at US and Canadian universities.",
                         "/from/", body, h1="Professors by Bangladeshi alma mater", crumbs=[("By BD alma mater", None)]))
    paths.append("/from/")

    # ---- fields
    for f, rs in by_field.items():
        s = FIELD_SLUGS[f]
        t = FIELD_TITLES.get(f, f)
        n = len(rs)
        tops = Counter(r["institution"] for r in rs).most_common(3)
        intro = f"<p>{n} Bangladeshi-origin faculty in {esc(t.lower())} at US and Canadian universities. Most at {esc(fmt_list([x for x, _ in tops]))}.</p>"
        write(f"/field/{s}/", page(f"Bangladeshi {t} Professors in the USA and Canada ({n})",
                                   f"{n} Bangladeshi-origin {t.lower()} professors at US and Canadian universities, with departments, "
                                   f"titles and Bangladeshi alma maters.", f"/field/{s}/",
                                   intro + pack_box() + table(rs), h1=f"Bangladeshi {t.lower()} professors in the USA and Canada",
                                   crumbs=[(t, None)]))
        paths.append(f"/field/{s}/")

    # ---- states
    for st, rs in by_state.items():
        s = slug(st)
        n = len(rs)
        ni = len({r["institution"] for r in rs})
        intro = f"<p>{n} Bangladeshi-origin faculty at {ni} {'university' if ni == 1 else 'universities'} in {esc(st)}.</p>"
        write(f"/state/{s}/", page(f"Bangladeshi Professors in {st} ({n})",
                                   f"{n} Bangladeshi-origin professors at {ni} universities in {st}, by university and department.",
                                   f"/state/{s}/", intro + table(rs) + pack_box(f" in {st}"),
                                   h1=f"Bangladeshi professors in {st}", crumbs=[("By state", "/states/"), (st, None)]))
        paths.append(f"/state/{s}/")
    body = "<p>US states, by number of Bangladeshi-origin faculty. For Canada, choose Canada in the <a href=\"" + BASE + \
           "/#search\">search</a> filters.</p>" + link_list(sorted(((k, len(v)) for k, v in by_state.items()), key=lambda kv: -kv[1]), "state")
    write("/states/", page("Bangladeshi Professors by US State", "Bangladeshi-origin professors in each US state.",
                           "/states/", body, h1="Bangladeshi professors by US state", crumbs=[("By state", None)]))
    paths.append("/states/")

    # ---- outreach pack landing page
    if CFG.get("pack_url"):
        write("/outreach-pack/", page("Professor Outreach Pack for Bangladeshi MS/PhD Applicants",
                                      "Research areas, Scholar and lab links and recruiting signals for 1,400+ Bangladeshi-origin "
                                      "professors, plus cold-email templates and a tracker.", "/outreach-pack/",
                                      (WEB / "pack.html").read_text().replace("{{PACK_URL}}", esc(CFG["pack_url"]))
                                      .replace("{{PRICE}}", esc(CFG.get("pack_price", ""))).replace("{{TOTAL}}", f"{total:,}"),
                                      crumbs=[("Outreach Pack", None)]))
        paths.append("/outreach-pack/")

    # ---- 404, robots, sitemap
    (OUT / "404.html").write_text(page("Not found", "Page not found.", "/404.html",
                                       f'<h1>Page not found</h1><p><a href="{BASE}/">Search all {total:,} professors →</a></p>'))
    (OUT / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {SITE}/sitemap.xml\n")
    today = date.today().isoformat()
    (OUT / "sitemap.xml").write_text('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' +
                                     "".join(f"<url><loc>{esc(SITE + p)}</loc><lastmod>{today}</lastmod></url>\n" for p in paths) + "</urlset>\n")
    print(f"built {len(paths)} pages into {OUT}")


if __name__ == "__main__":
    build()
